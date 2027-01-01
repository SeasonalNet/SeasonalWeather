from __future__ import annotations

import asyncio
import datetime as dt
import logging
import sqlite3
from collections.abc import Callable
from typing import Any

from ..diagnostics.bindings import FOUNDATION_CODES
from ..job_admission import JobAdmissionService
from ..jobs.policies import JobType
from ..lifecycle import AdmissionClosedError, Lifecycle
from ..observability.job_metrics import PREFIX, count_job_metric
from .models import DurableAdmission, JobStoreValidationError, ReconciliationSummary, RepositoryHealth
from .repository import JobRepository

log = logging.getLogger("seasonalweather.job_store.service")


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(microsecond=0)


class DurableJobService:
    """Application boundary composing P1-06 admission with durable commit."""

    def __init__(
        self,
        repository: JobRepository,
        lifecycle: Lifecycle,
        *,
        reconciliation_batch_size: int,
        clock: Callable[[], dt.datetime] = _utc_now,
        diagnostic_sink: object | None = None,
    ) -> None:
        self.repository = repository
        self.lifecycle = lifecycle
        self.clock = clock
        self.reconciliation_batch_size = int(reconciliation_batch_size)
        self._admission = JobAdmissionService(lifecycle, clock=clock)
        self._reconciled = False
        self._diagnostic_sink = diagnostic_sink
        self._reconciliation_stop = asyncio.Event()

    def initialize(self) -> ReconciliationSummary:
        self.repository.initialize()
        summary = self.reconcile()
        self._reconciled = True
        if summary.released_unacknowledged or summary.uncertain_attempts or summary.command_sync_pending:
            self._diagnose(
                FOUNDATION_CODES["job.reconciliation_required"],
                "Job repository startup reconciliation found unfinished or uncertain work.",
            )
        return summary

    def admit(
        self,
        *,
        job_type: JobType,
        payload: dict[str, Any],
        command_id: str | None = None,
        deadline_at: dt.datetime | None = None,
        not_before: dt.datetime | None = None,
        dedupe_key: str | None = None,
        config_generation: int | None = None,
    ) -> DurableAdmission:
        if not self._reconciled:
            self._observe_rejection(job_type, "not_reconciled")
            raise RuntimeError("job repository must reconcile before admission")
        try:
            specification = self._admission.admit(
                job_type=job_type,
                payload=payload,
                command_id=command_id,
                deadline_at=deadline_at,
                not_before=not_before,
                dedupe_key=dedupe_key,
                config_generation=config_generation,
            )
        except AdmissionClosedError:
            self._observe_rejection(job_type, "closed")
            raise
        except (TypeError, ValueError) as exc:
            self._observe_rejection(job_type, "invalid")
            self._diagnose(
                FOUNDATION_CODES["job.contract_incompatible"],
                "A job request did not satisfy the admitted job contract.",
                exc,
            )
            raise
        try:
            return self.repository.admit(specification, at=self.clock())
        except JobStoreValidationError:
            self._observe_rejection(job_type, "invalid")
            raise

    def _observe_rejection(self, job_type: JobType, disposition: str) -> None:
        count_job_metric(
            self.repository.metrics,
            "job_admission_total",
            job_type=job_type if isinstance(job_type, JobType) else "other",
            disposition=disposition,
        )

    def reconcile(self) -> ReconciliationSummary:
        return self.repository.reconcile(
            now=self.clock(),
            batch_size=self.reconciliation_batch_size,
        )

    async def run_reconciliation_forever(self, *, interval_seconds: float) -> None:
        """Continuously reconcile durable leases without blocking the event loop."""
        interval = max(0.1, float(interval_seconds))
        self._reconciliation_stop.clear()
        while not self._reconciliation_stop.is_set():
            try:
                await asyncio.to_thread(self.reconcile)
            except Exception as exc:
                log.exception("job_repository_periodic_reconciliation_failed")
                self._diagnose(
                    FOUNDATION_CODES["job.reconciliation_required"],
                    "Periodic job repository reconciliation failed; the next bounded pass will retry.",
                    exc,
                )
            try:
                await asyncio.wait_for(self._reconciliation_stop.wait(), timeout=interval)
            except TimeoutError:
                continue

    def stop_reconciliation(self) -> None:
        self._reconciliation_stop.set()

    def observe_metrics(self) -> None:
        """Refresh scrape-time job gauges without hiding repository read failures."""
        metrics = self.repository.metrics
        if metrics is None:
            return
        available = 0
        if self._reconciled:
            try:
                self.repository.observe_pending_queues(now=self.clock())
            except sqlite3.Error:
                pass
            else:
                available = 1
        _ = metrics.safe_set(PREFIX + "job_queue_snapshot_available", available)

    def health(self) -> RepositoryHealth:
        return self.repository.health(
            now=self.clock(),
            admission_open=self.lifecycle.ready and self._reconciled,
        )

    def close(self) -> ReconciliationSummary:
        summary = self.repository.reconcile_for_shutdown(
            now=self.clock(),
            batch_size=self.reconciliation_batch_size,
        )
        self.repository.database.close()
        return summary

    def _diagnose(self, code: str, message: str, exception: BaseException | None = None) -> None:
        sink = self._diagnostic_sink
        emit = getattr(sink, "emit", None)
        if not callable(emit):
            return
        emit(
            code,
            component="job-repository",
            message=message,
            operational_effect="Durable job admission or reconciliation requires operator attention.",
            recovery_action="Inspect the bounded job repository state before admitting dependent work.",
            exception=exception,
            source_id="job-store",
        )
