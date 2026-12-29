from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
from collections.abc import Callable
from typing import Any

from .policies import JobType
from .schemas import ReconcileResultV1, ReconcileTarget


class MaintenanceJobDelegator:
    """Create controller-authorized maintenance jobs for the maintenance worker."""

    _MAX_DESCRIPTOR_BYTES = 131_072
    _MAX_RECORDS = 10_000

    def __init__(
        self,
        *,
        job_service: Any,
        configuration_generation: int = 0,
        generation_provider: Callable[[], int] | None = None,
        availability_provider: Callable[[], bool] | None = None,
    ) -> None:
        self.job_service = job_service
        self.configuration_generation = int(configuration_generation)
        self._generation_provider = generation_provider
        self._availability_provider = availability_provider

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
        if len(records) > self._MAX_RECORDS:
            raise ValueError("maintenance descriptor records exceed configured bounds")
        descriptor = {"target": target.value, "records": records}
        if len(json.dumps(descriptor, sort_keys=True, separators=(",", ":")).encode()) > self._MAX_DESCRIPTOR_BYTES:
            raise ValueError("maintenance descriptor exceeds configured bounds")
        now = dt.datetime.now(dt.UTC)
        generation = self._current_generation()
        payload = {"target": target.value, "descriptor": descriptor, "config_generation": generation}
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
        deadline_at = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=max(1, deadline_seconds))
        admission = await self.submit(target=target, records=records, deadline_seconds=deadline_seconds)
        result = await self.wait_for_result(admission, deadline_at=deadline_at)
        _ = self.accept_result(result, target=target, records=records)
        return result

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

    def _current_generation(self) -> int:
        if self._generation_provider is None:
            return self.configuration_generation
        return int(self._generation_provider())

    @staticmethod
    def _descriptor_digest(descriptor: dict[str, Any]) -> str:
        return hashlib.sha256(json.dumps(descriptor, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:32]
