from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path

import pytest

from seasonalweather.commands.contracts import CommandType
from seasonalweather.commands.service import CommandStore, IdempotencyConflictError
from seasonalweather.job_store import (
    AdmissionDisposition,
    DurableJobService,
    JobDatabase,
    JobRepository,
    JobScheduler,
    ResultCommitReceipt,
    StaleJobMutationError,
)
from seasonalweather.job_store.models import JobStoreConflictError
from seasonalweather.jobs.contracts import AttemptOutcome, JobError, JobRecord, JobStatus
from seasonalweather.jobs.policies import FailureCategory, JobType
from seasonalweather.lifecycle import AdmissionClosedError, Lifecycle
from seasonalweather.observability.job_metrics import register_job_metrics
from seasonalweather.observability.metrics import MetricsRegistry

_NOW = dt.datetime(2026, 7, 24, 12, tzinfo=dt.UTC)
_TTS = {"job_type": JobType.TTS_SYNTHESIZE.value}
_OWNER = "worker_hidden_id"
_RESULT = {"artifact_ref": "artifact_hidden_id", "content_identity": "content_hidden_id", "duration_seconds": 4.5}


class Clock:
    now = _NOW

    def __call__(self) -> dt.datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += dt.timedelta(seconds=seconds)


def _sample(registry: MetricsRegistry, name: str, **labels: str) -> float:
    rendered_labels = ",".join(f'{key}="{value}"' for key, value in sorted(labels.items()))
    metric = f"seasonalweather_{name}" + ("{" + rendered_labels + "}" if labels else "")
    return next(float(line.split()[1]) for line in registry.render().splitlines() if line.startswith(metric + " "))


@pytest.fixture
def job_runtime(tmp_path: Path) -> tuple[Clock, Lifecycle, DurableJobService, JobScheduler, MetricsRegistry]:
    clock = Clock()
    lifecycle = Lifecycle()
    lifecycle.mark_running()
    metrics = MetricsRegistry()
    register_job_metrics(metrics)
    repository = JobRepository(JobDatabase(path=str(tmp_path / "jobs.sqlite3"), busy_timeout_ms=2000), metrics=metrics)
    jobs = DurableJobService(repository, lifecycle, reconciliation_batch_size=20, clock=clock)
    _ = jobs.initialize()
    scheduler = JobScheduler(repository, lifecycle, lease_seconds=30, acknowledgment_seconds=5, clock=clock)
    return clock, lifecycle, jobs, scheduler, metrics


def _admit_tts(jobs: DurableJobService, *, content: str = "content_hidden_id", deadline: dt.datetime | None = None):
    return jobs.admit(
        job_type=JobType.TTS_SYNTHESIZE,
        payload={
            "content_ref": content,
            "voice_profile_ref": "profile_hidden_id",
            "engine": "espeak-ng",
            "voice": "en-us",
            "output_format": "wav",
            "config_generation": 7,
        },
        dedupe_key="tts:dedupe_hidden_id",
        config_generation=7,
        deadline_at=deadline,
    )


def test_durable_queue_snapshot_ages_and_clears(job_runtime) -> None:
    clock, _, jobs, scheduler, metrics = job_runtime
    first = _admit_tts(jobs)
    assert _admit_tts(jobs).disposition is AdmissionDisposition.REUSED
    assert _admit_tts(jobs, content="content_conflicting_id").disposition is AdmissionDisposition.CONFLICT
    for disposition in ("created", "reused", "conflict"):
        assert _sample(metrics, "job_admission_total", **_TTS, disposition=disposition) == 1

    clock.advance(3)
    jobs.observe_metrics()
    assert _sample(metrics, "job_queue_snapshot_available") == 1
    assert _sample(metrics, "job_queue_depth", queue="routine") == 1
    assert _sample(metrics, "job_queue_oldest_pending_age_seconds", queue="routine") == 3
    assert _sample(metrics, "job_queue_depth", queue="control") == 0
    assert _sample(metrics, "job_active_leases", queue="control") == 0
    clock.advance(4)
    jobs.observe_metrics()
    assert _sample(metrics, "job_queue_oldest_pending_age_seconds", queue="routine") == 7
    leased = scheduler.assign(owner=_OWNER, capabilities={"tts.synthesis.v1"})
    assert leased is not None and leased.job.job_id == first.job.job_id
    jobs.observe_metrics()
    assert _sample(metrics, "job_queue_depth", queue="routine") == 0
    assert _sample(metrics, "job_queue_oldest_pending_age_seconds", queue="routine") == 0
    assert _sample(metrics, "job_queue_wait_seconds_sum", **_TTS) == 7
    assert _sample(metrics, "job_active_leases", queue="routine") == 1
    _ = scheduler.acknowledge(leased)
    jobs.observe_metrics()
    assert _sample(metrics, "job_active_leases", queue="routine") == 1
    _ = scheduler.outcome(leased, outcome=AttemptOutcome.SUCCEEDED, result_payload=_RESULT)
    jobs.observe_metrics()
    assert _sample(metrics, "job_active_leases", queue="routine") == 0


def test_queue_snapshot_read_failure_is_bounded(job_runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, jobs, _, metrics = job_runtime
    _ = _admit_tts(jobs)
    jobs.observe_metrics()

    def unavailable(*, now: dt.datetime) -> None:
        raise sqlite3.OperationalError("sqlite_hidden_id")

    with monkeypatch.context() as patch:
        patch.setattr(jobs.repository, "observe_pending_queues", unavailable)
        jobs.observe_metrics()
        assert _sample(metrics, "job_queue_snapshot_available") == 0
        assert _sample(metrics, "job_queue_depth", queue="routine") == 1
        assert "sqlite_hidden_id" not in metrics.render()
    jobs.observe_metrics()
    assert _sample(metrics, "job_queue_snapshot_available") == 1


def test_attempt_timings_retry_and_result_fences(job_runtime) -> None:
    clock, _, jobs, scheduler, metrics = job_runtime
    _ = _admit_tts(jobs)
    first = scheduler.assign(owner=_OWNER, capabilities={"tts.synthesis.v1"})
    assert first is not None
    _ = scheduler.acknowledge(first)
    clock.advance(2)
    _ = scheduler.renew(first)
    pending = scheduler.outcome(
        first,
        outcome=AttemptOutcome.RETRYABLE_FAILURE,
        error=JobError(
            category=FailureCategory.DEPENDENCY_UNAVAILABLE, code="backend_unavailable", message="Not ready."
        ),
    )
    assert isinstance(pending, JobRecord) and pending.status is JobStatus.PENDING
    assert _sample(metrics, "job_transitions_total", **_TTS, status="pending", cause="retry") == 1
    assert _sample(metrics, "job_execution_seconds_sum", **_TTS, outcome="retryable_failure") == 2
    clock.now = pending.not_before + dt.timedelta(seconds=3)
    second = scheduler.assign(owner=_OWNER, capabilities={"tts.synthesis.v1"})
    assert second is not None
    _ = scheduler.acknowledge(second)
    clock.advance(4)
    with pytest.raises(StaleJobMutationError):
        _ = scheduler.outcome(first, outcome=AttemptOutcome.SUCCEEDED, result_payload=_RESULT)
    receipt = scheduler.outcome(second, outcome=AttemptOutcome.SUCCEEDED, result_payload=_RESULT)
    replay = scheduler.outcome(second, outcome=AttemptOutcome.SUCCEEDED, result_payload=_RESULT)
    assert isinstance(receipt, ResultCommitReceipt) and not receipt.idempotent_replay
    assert isinstance(replay, ResultCommitReceipt) and replay.idempotent_replay
    with pytest.raises(JobStoreConflictError):
        _ = scheduler.outcome(
            second, outcome=AttemptOutcome.SUCCEEDED, result_payload=_RESULT | {"duration_seconds": 5}
        )
    for decision in ("resolved", "stale_lease", "committed", "replayed", "conflict"):
        assert _sample(metrics, "job_result_fences_total", **_TTS, decision=decision) == 1
    assert _sample(metrics, "job_execution_seconds_sum", **_TTS, outcome="succeeded") == 4
    assert _sample(metrics, "job_execution_seconds_count", **_TTS, outcome="succeeded") == 1
    assert _sample(metrics, "job_queue_wait_seconds_sum", **_TTS) == 3
    for action, count in (("acquired", 2), ("acknowledged", 2), ("renewed", 1), ("released", 2)):
        assert _sample(metrics, "job_lease_total", **_TTS, action=action) == count
    assert "hidden_id" not in metrics.render()


def test_recovery_deadline_and_cancellation_metrics(job_runtime) -> None:
    clock, lifecycle, jobs, scheduler, metrics = job_runtime
    admitted = _admit_tts(jobs, deadline=clock() + dt.timedelta(seconds=12))
    assert scheduler.assign(owner=_OWNER, capabilities={"tts.synthesis.v1"}) is not None
    clock.advance(6)
    assert jobs.reconcile().released_unacknowledged == 1
    assert jobs.reconcile().released_unacknowledged == 0
    assert _sample(metrics, "job_lease_total", **_TTS, action="released_unacknowledged") == 1
    lease = scheduler.assign(owner=_OWNER, capabilities={"tts.synthesis.v1"})
    assert lease is not None
    _ = scheduler.acknowledge(lease)
    assert jobs.repository.request_cancellation(admitted.job.job_id, at=clock()).cancel_requested
    assert jobs.repository.request_cancellation(admitted.job.job_id, at=clock()).cancel_requested
    with pytest.raises(StaleJobMutationError, match="cancel-requested"):
        _ = scheduler.outcome(lease, outcome=AttemptOutcome.SUCCEEDED, result_payload=_RESULT)
    clock.advance(6)
    with pytest.raises(StaleJobMutationError, match="deadline"):
        _ = scheduler.outcome(lease, outcome=AttemptOutcome.SUCCEEDED, result_payload=_RESULT)
    assert jobs.reconcile().expired_deadlines == 1
    assert _sample(metrics, "job_transitions_total", **_TTS, status="cancellation_requested", cause="requested") == 1
    assert _sample(metrics, "job_transitions_total", **_TTS, status="expired", cause="expired_deadlines") == 1
    assert _sample(metrics, "job_result_fences_total", **_TTS, decision="deadline") == 1
    assert _sample(metrics, "job_result_fences_total", **_TTS, decision="cancel_requested") == 1
    assert _sample(metrics, "job_execution_seconds_sum", **_TTS, outcome="timed_out") == 6
    _ = lifecycle.request_shutdown()
    with pytest.raises(AdmissionClosedError):
        _ = _admit_tts(jobs)
    assert _sample(metrics, "job_admission_total", **_TTS, disposition="closed") == 1


def test_coalescing_and_supersession_metrics(job_runtime) -> None:
    _, _, jobs, _, metrics = job_runtime
    cycle_payload = {"cycle_ref": "cycle_original_0001", "reason_code": "operator_request", "config_generation": 7}
    fields = {"config_generation": 7, "dedupe_key": "cycle:station_0001"}
    for payload, disposition in (
        (cycle_payload, AdmissionDisposition.CREATED),
        (cycle_payload, AdmissionDisposition.COALESCED),
        (cycle_payload | {"cycle_ref": "cycle_replacement_0001"}, AdmissionDisposition.SUPERSEDED),
    ):
        result = jobs.admit(job_type=JobType.CYCLE_REGENERATE, payload=payload, **fields)
        assert result.disposition is disposition
        assert _sample(metrics, "job_admission_total", job_type=JobType.CYCLE_REGENERATE, disposition=disposition) == 1
    assert (
        _sample(
            metrics, "job_transitions_total", job_type=JobType.CYCLE_REGENERATE, status="superseded", cause="coalesced"
        )
        == 1
    )


@pytest.mark.anyio
async def test_command_admission_idempotency_and_lifecycle_metrics() -> None:
    metrics = MetricsRegistry()
    register_job_metrics(metrics)
    clock = Clock()
    commands = CommandStore(metrics=metrics, clock=clock)
    command_type = CommandType.CYCLE_REBUILD
    request = {"command_type": command_type, "actor": "actor_hidden_id", "idempotency_key": "idem_hidden_id"}
    command, reused = await commands.create_or_replay(**request, payload={})
    assert not reused
    _, reused = await commands.create_or_replay(**request, payload={})
    assert reused
    with pytest.raises(IdempotencyConflictError):
        _ = await commands.create_or_replay(**request, payload={"station": "station_hidden_id"})
    with pytest.raises(ValueError):
        _ = await commands.create_or_replay(**(request | {"command_type": "operation_hidden_id"}), payload={})
    clock.advance(3)
    _ = await commands.mark_running(command.command_id)
    _ = await commands.mark_running(command.command_id)
    clock.advance(4)
    _ = await commands.request_cancellation(command.command_id)
    _ = await commands.request_cancellation(command.command_id)
    _ = await commands.mark_cancelled(command.command_id)
    for disposition in ("accepted", "replayed", "conflict"):
        assert _sample(metrics, "command_admission_total", command_type=command_type, disposition=disposition) == 1
    assert _sample(metrics, "command_admission_total", command_type="other", disposition="invalid") == 1
    for status in ("running", "cancellation_requested", "cancelled"):
        assert _sample(metrics, "command_transitions_total", command_type=command_type, status=status) == 1
    assert _sample(metrics, "command_wait_seconds_sum", command_type=command_type) == 3
    assert _sample(metrics, "command_execution_seconds_sum", command_type=command_type, status="cancelled") == 4
    assert "hidden_id" not in metrics.render()
