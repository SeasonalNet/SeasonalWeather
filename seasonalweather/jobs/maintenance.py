from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
from collections.abc import Callable
from typing import Any

from ..swwp.codec import ProtocolCodecError, encode
from ..swwp.constants import DEFAULT_LIMITS, ProtocolLimits
from ..swwp.messages import Envelope, JobAssignmentPayload, JobResult, LeaseRef
from .policies import ExecutorClass, JobType, QueueClass
from .schemas import ReconcileResultV1, ReconcileTarget


class MaintenanceJobDelegator:
    """Create controller-authorized maintenance jobs for the maintenance worker."""

    # Total records one reconcile() call may cover, across all admitted jobs.
    _MAX_RECORDS = 10_000
    # Records per admitted job.  The job-store validator rejects any JSON
    # sequence longer than 1,024 items, while SWWP applies the stricter shared
    # collection and result bounds below.
    _MAX_BATCH_RECORDS = 1_024
    # Default serialized-payload bound, matching jobs.payload_max_bytes.
    _DEFAULT_PAYLOAD_MAX_BYTES = 65_536

    def __init__(
        self,
        *,
        job_service: Any,
        configuration_generation: int = 0,
        generation_provider: Callable[[], int] | None = None,
        availability_provider: Callable[[], bool] | None = None,
        payload_max_bytes: int = _DEFAULT_PAYLOAD_MAX_BYTES,
        protocol_limits: ProtocolLimits = DEFAULT_LIMITS,
    ) -> None:
        self.job_service = job_service
        self.configuration_generation = int(configuration_generation)
        self._generation_provider = generation_provider
        self._availability_provider = availability_provider
        self.payload_max_bytes: int = max(1, int(payload_max_bytes))
        self.protocol_limits: ProtocolLimits = protocol_limits

    def available(self) -> bool:
        return self._availability_provider is None or bool(self._availability_provider())

    def reconfigure(self, *, configuration_generation: int) -> None:
        self.configuration_generation = int(configuration_generation)

    async def submit(
        self,
        *,
        target: ReconcileTarget,
        records: list[dict[str, Any]],
        deadline_seconds: int = 1800,
    ) -> Any:
        self._validate_record_batch(target, records)
        descriptor = {"target": target.value, "records": records}
        now = dt.datetime.now(dt.UTC)
        generation = self._current_generation()
        payload = {"target": target.value, "descriptor": descriptor, "config_generation": generation}
        if len(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()) > self.payload_max_bytes:
            raise ValueError("maintenance payload exceeds the configured byte bound")
        return await self._admit(
            job_type=JobType.MAINTENANCE_RECONCILE,
            payload=payload,
            deadline_at=now + dt.timedelta(seconds=max(1, deadline_seconds)),
            dedupe_key=f"maintenance:{target.value}:{self._descriptor_digest(descriptor)}",
            config_generation=generation,
        )

    async def reconcile(
        self,
        *,
        target: ReconcileTarget,
        records: list[dict[str, Any]],
        deadline_seconds: int = 1800,
    ) -> ReconcileResultV1 | None:
        """Run a bounded worker check and return only an accepted result.

        Empty candidate sets do not create jobs.  The returned result is still
        advisory: callers remain responsible for applying accepted references
        through their controller-owned repositories.
        """
        if not records or not self.available():
            return None
        if len(records) > self._MAX_RECORDS:
            raise ValueError("maintenance descriptor records exceed configured bounds")
        deadline_at = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=max(1, deadline_seconds))
        # Split into jobs that satisfy both durable admission and the complete
        # SWWP assignment/result wire envelopes.
        chunks = self._chunk_records(target, records)
        merged_inspected = 0
        merged_refs: list[str] = []
        seen_refs: set[str] = set()
        continuation_ref: str | None = None
        for chunk in chunks:
            admission = await self.submit(target=target, records=chunk, deadline_seconds=deadline_seconds)
            result = await self.wait_for_result(admission, deadline_at=deadline_at)
            _ = self.accept_result(result, target=target, records=chunk)
            merged_inspected += result.inspected_count
            if continuation_ref is None:
                continuation_ref = result.continuation_ref
            for ref in result.changed_refs:
                if ref not in seen_refs:
                    seen_refs.add(ref)
                    merged_refs.append(ref)
        return ReconcileResultV1(
            target=target,
            inspected_count=merged_inspected,
            changed_count=len(merged_refs),
            changed_refs=merged_refs,
            continuation_ref=continuation_ref,
        )

    @staticmethod
    def accept_result(
        result: ReconcileResultV1,
        *,
        target: ReconcileTarget,
        records: list[dict[str, Any]],
    ) -> set[str]:
        """Validate that a worker result refers only to this descriptor."""
        expected = {str(record["record_ref"]) for record in records if "record_ref" in record}
        if result.target is not target:
            raise ValueError("maintenance result target does not match the admitted target")
        if result.inspected_count != len(records):
            raise ValueError("maintenance result inspected count does not match the descriptor")
        refs = set(result.changed_refs)
        if not refs.issubset(expected):
            raise ValueError("maintenance result contains an unknown changed reference")
        if len(refs) != len(result.changed_refs) or result.changed_count != len(refs):
            raise ValueError("maintenance result changed references are inconsistent")
        return refs

    async def wait_for_result(self, admission: Any, *, deadline_at: dt.datetime) -> ReconcileResultV1:
        repository = getattr(self.job_service, "repository", None)
        if repository is None:
            raise RuntimeError("maintenance job repository is unavailable")
        while dt.datetime.now(dt.UTC) < deadline_at:
            job = repository.get(admission.job.job_id)
            if job is None:
                raise RuntimeError("maintenance job disappeared")
            if job.status.value == "succeeded":
                payload = repository.result_payload(job.job_id)
                if payload is None:
                    raise RuntimeError("maintenance result payload is unavailable")
                return ReconcileResultV1.model_validate(payload)
            if job.status.value in {"failed", "cancelled", "expired", "superseded"}:
                raise RuntimeError(f"maintenance job did not complete: {job.status.value}")
            await asyncio.sleep(0.05)
        raise TimeoutError("maintenance job deadline expired")

    async def _admit(self, **kwargs: Any) -> Any:
        result = self.job_service.admit(**kwargs)
        if hasattr(result, "__await__"):
            return await result
        return result

    def _chunk_records(self, target: ReconcileTarget, records: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        generation = self._current_generation()
        chunks: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        for index, record in enumerate(records):
            candidate = [*current, record]
            if len(candidate) > self._effective_record_limit:
                if current:
                    chunks.append(current)
                current = [record]
            elif self._fits_wire_constraints(target, candidate, generation):
                current = candidate
            else:
                if not current:
                    raise ValueError(f"maintenance record at index {index} cannot be represented within shared limits")
                chunks.append(current)
                current = [record]
                if not self._fits_wire_constraints(target, current, generation):
                    raise ValueError(f"maintenance record at index {index} cannot be represented within shared limits")
        if current:
            chunks.append(current)
        return chunks

    @property
    def _effective_record_limit(self) -> int:
        return min(
            self._MAX_BATCH_RECORDS,
            self.protocol_limits.max_collection_items,
            self.protocol_limits.max_reconciliation_items,
        )

    def _validate_record_batch(self, target: ReconcileTarget, records: list[dict[str, Any]]) -> None:
        if len(records) > self._MAX_RECORDS:
            raise ValueError("maintenance descriptor records exceed configured bounds")
        if records and not self._fits_wire_constraints(target, records[:1], self._current_generation()):
            raise ValueError("maintenance record cannot be represented within shared SWWP limits")
        if len(records) > self._effective_record_limit:
            raise ValueError("maintenance batch exceeds the shared SWWP record bound")
        if not self._fits_wire_constraints(target, records, self._current_generation()):
            raise ValueError("maintenance payload exceeds the shared SWWP/job-store limits")

    def _fits_wire_constraints(
        self,
        target: ReconcileTarget,
        records: list[dict[str, Any]],
        generation: int,
    ) -> bool:
        if not records or len(records) > self._effective_record_limit:
            return False
        payload = {
            "target": target.value,
            "descriptor": {"target": target.value, "records": records},
            "config_generation": generation,
        }
        if len(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()) > self.payload_max_bytes:
            return False
        refs = [str(record.get("record_ref", "record_unknown")) for record in records]
        result = {
            "target": target.value,
            "inspected_count": len(records),
            "changed_count": len(refs),
            "changed_refs": refs,
        }
        if len(json.dumps(result, sort_keys=True, separators=(",", ":")).encode()) > self._result_max_bytes:
            return False
        try:
            encode(self._wire_assignment(payload), limits=self.protocol_limits)
            encode(self._wire_result(result), limits=self.protocol_limits)
        except (ProtocolCodecError, ValueError, TypeError):
            return False
        return True

    @property
    def _result_max_bytes(self) -> int:
        repository = getattr(self.job_service, "repository", None)
        return max(1, int(getattr(repository, "result_max_bytes", self.payload_max_bytes)))

    @staticmethod
    def _wire_assignment(payload: dict[str, Any]) -> Envelope:
        now = dt.datetime(2027, 1, 1, tzinfo=dt.UTC)
        lease = LeaseRef(
            job_id="job_placeholder", lease_id="lease_placeholder", attempt_id="attempt_placeholder", attempt=1
        )
        return Envelope(
            message_type="job",
            message_id="message_placeholder",
            sent_at=now,
            session_id="session_placeholder",
            worker_id="worker_placeholder",
            worker_instance_id="worker_instance_placeholder",
            controller_epoch=1,
            worker_epoch=1,
            traceparent="00-0123456789abcdef0123456789abcdef-0123456789abcdef-01",
            payload=JobAssignmentPayload(
                lease=lease,
                deadline_at=now + dt.timedelta(minutes=30),
                lease_expires_at=now + dt.timedelta(minutes=1),
                acknowledgment_deadline_at=now + dt.timedelta(seconds=10),
                job_type=JobType.MAINTENANCE_RECONCILE,
                queue=QueueClass.MAINTENANCE,
                executor=ExecutorClass.MAINTENANCE_WORKER,
                payload_schema_version=1,
                result_schema_version=1,
                configuration_generation=1,
                traceparent="00-0123456789abcdef0123456789abcdef-0123456789abcdef-01",
                payload=payload,
                capability_requirements=("maintenance.reconcile.v1",),
            ),
        )

    @staticmethod
    def _wire_result(result: dict[str, Any]) -> Envelope:
        now = dt.datetime(2027, 1, 1, tzinfo=dt.UTC)
        lease = LeaseRef(
            job_id="job_placeholder", lease_id="lease_placeholder", attempt_id="attempt_placeholder", attempt=1
        )
        return Envelope(
            message_type="job_result",
            message_id="message_placeholder",
            sent_at=now,
            session_id="session_placeholder",
            worker_id="worker_placeholder",
            worker_instance_id="worker_instance_placeholder",
            controller_epoch=1,
            worker_epoch=1,
            traceparent="00-0123456789abcdef0123456789abcdef-0123456789abcdef-01",
            payload=JobResult(
                lease=lease,
                result_schema_version=1,
                result=result,
                completion_id="completion_placeholder",
                traceparent="00-0123456789abcdef0123456789abcdef-0123456789abcdef-01",
            ),
        )

    def _current_generation(self) -> int:
        if self._generation_provider is None:
            return self.configuration_generation
        return int(self._generation_provider())

    @staticmethod
    def _descriptor_digest(descriptor: dict[str, Any]) -> str:
        return hashlib.sha256(json.dumps(descriptor, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:32]
