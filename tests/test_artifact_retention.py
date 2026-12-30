import datetime as dt
import os
from pathlib import Path

import pytest

from seasonalweather.artifacts.copy_claims import CopyClaimRegistry
from seasonalweather.artifacts.retention import WorkerArtifactRetentionService
from seasonalweather.artifacts.transport import ArtifactStoragePaths
from seasonalweather.job_store.core import JobDatabase
from seasonalweather.job_store.models import JobStoreConflictError, ResultCommitReceipt
from seasonalweather.job_store.repository import JobRepository
from seasonalweather.job_store.scheduler import JobScheduler
from seasonalweather.job_store.service import DurableJobService
from seasonalweather.jobs.contracts import AttemptOutcome, JobType
from seasonalweather.lifecycle import Lifecycle

NOW = dt.datetime(2026, 12, 29, 12, 0, 0, tzinfo=dt.UTC)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> dt.datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += dt.timedelta(seconds=seconds)


def _setup(tmp_path: Path) -> tuple[Clock, Lifecycle, JobRepository, DurableJobService, JobScheduler]:
    clock = Clock()
    lifecycle = Lifecycle()
    lifecycle.mark_running()
    repository = JobRepository(
        JobDatabase(path=str(tmp_path / "jobs.sqlite3"), busy_timeout_ms=2000),
        payload_max_bytes=4096,
        result_max_bytes=4096,
        progress_retention=3,
        event_retention=10,
    )
    service = DurableJobService(repository, lifecycle, reconciliation_batch_size=20, clock=clock)
    _ = service.initialize()
    scheduler = JobScheduler(repository, lifecycle, lease_seconds=30, acknowledgment_seconds=5, clock=clock)
    return clock, lifecycle, repository, service, scheduler


def _paths(tmp_path: Path) -> ArtifactStoragePaths:
    root = tmp_path / "worker-artifacts"
    return ArtifactStoragePaths(
        staging=root / "staging",
        blobs=root / "blobs",
        active=root / "active",
    )


def _age(path: Path, seconds: int) -> None:
    stamp = (NOW - dt.timedelta(seconds=seconds)).timestamp()
    os.utime(path, (stamp, stamp))


def _committed(
    tmp_path: Path,
    *,
    dedupe_key: str = "tts:forecast_0001",
    committed_at: dt.datetime,
    target_key: str = "artifact-deadbeef.wav",
    digest_hex: str = "a" * 64,
) -> tuple[Clock, JobRepository, str, str]:
    clock, _lifecycle, repository, service, scheduler = _setup(tmp_path)
    admitted = service.admit(
        job_type=JobType.TTS_SYNTHESIZE,
        payload={
            "content_ref": "content_forecast_0001",
            "voice_profile_ref": "profile_default_0001",
            "engine": "espeak-ng",
            "voice": "en-us",
            "output_format": "wav",
            "config_generation": 7,
        },
        dedupe_key=dedupe_key,
        config_generation=7,
    )
    assignment = scheduler.assign(owner="worker_test_0001", capabilities={"tts.synthesis.v1"})
    assert assignment is not None
    assert assignment.job.job_id == admitted.job.job_id
    scheduler.acknowledge(assignment)
    commit = scheduler.outcome(
        assignment,
        outcome=AttemptOutcome.SUCCEEDED,
        result_payload={
            "artifact_ref": "artifact_forecast_0001",
            "content_identity": "content_forecast_0001",
        },
    )
    assert isinstance(commit, ResultCommitReceipt)
    assert commit.result_hash
    repository.record_artifact_receipt(
        job_id=admitted.job.job_id,
        attempt_id=assignment.attempt_id,
        artifact_digest=f"sha256:{digest_hex}",
        artifact_size_bytes=12,
        artifact_class="wav",
        target_key=target_key,
        disposition="committed",
        metadata={"schema_version": 1},
        committed_at=committed_at,
        result_hash=commit.result_hash,
    )
    return clock, repository, admitted.job.job_id, assignment.attempt_id


def _write_active(paths: ArtifactStoragePaths, target_key: str, *, age_seconds: int) -> Path:
    paths.active.mkdir(parents=True, exist_ok=True)
    path = paths.active / target_key
    path.write_bytes(b"RIFF" + b"x" * 8)
    _age(path, age_seconds)
    return path


def _retention(
    paths: ArtifactStoragePaths,
    repository: JobRepository,
    clock: Clock,
    *,
    retention_seconds: int = 1800,
    max_bytes: int = 10_737_418_240,
    copy_claims: CopyClaimRegistry | None = None,
) -> WorkerArtifactRetentionService:
    return WorkerArtifactRetentionService(
        paths,
        repository,
        clock=clock,
        retention_seconds=retention_seconds,
        scan_batch=10,
        max_bytes=max_bytes,
        copy_claims=copy_claims,
    )


def test_retention_evicts_old_committed_and_retires(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    clock, repository, job_id, attempt_id = _committed(tmp_path, committed_at=NOW - dt.timedelta(seconds=3600))
    active_file = _write_active(paths, "artifact-deadbeef.wav", age_seconds=3600)
    service = _retention(paths, repository, clock)

    stats = service.run(protected_paths=set())

    assert stats["artifact_retention_deleted_files"] == 1
    assert stats["artifact_retention_retired"] == 1
    assert not active_file.exists()
    receipt = repository.artifact_receipt(job_id, attempt_id)
    assert receipt is not None
    assert receipt.disposition == "retired"
    # Regeneration contract: retired receipts are excluded from replay.
    assert repository.find_committed_synthesis(JobType.TTS_SYNTHESIZE, "tts:forecast_0001", 7) is None
    # Idempotent second pass.
    stats = service.run(protected_paths=set())
    assert stats["artifact_retention_deleted_files"] == 0


def test_retention_keeps_recent_committed(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    clock, repository, job_id, attempt_id = _committed(tmp_path, committed_at=NOW - dt.timedelta(seconds=60))
    active_file = _write_active(paths, "artifact-deadbeef.wav", age_seconds=60)
    service = _retention(paths, repository, clock)

    stats = service.run(protected_paths=set())

    assert stats["artifact_retention_deleted_files"] == 0
    assert stats["artifact_retention_retired"] == 0
    assert active_file.exists()
    receipt = repository.artifact_receipt(job_id, attempt_id)
    assert receipt is not None and receipt.disposition == "committed"
    assert repository.find_committed_synthesis(JobType.TTS_SYNTHESIZE, "tts:forecast_0001", 7) is not None


def test_retention_skips_pending_copy_claim(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    clock, repository, job_id, attempt_id = _committed(tmp_path, committed_at=NOW - dt.timedelta(seconds=3600))
    active_file = _write_active(paths, "artifact-deadbeef.wav", age_seconds=3600)
    claims = CopyClaimRegistry()
    claims.begin(job_id, tmp_path / "dest.wav")
    service = _retention(paths, repository, clock, copy_claims=claims)

    stats = service.run(protected_paths=set())

    assert stats["artifact_retention_deleted_files"] == 0
    assert stats["artifact_retention_retired"] == 0
    assert active_file.exists()
    receipt = repository.artifact_receipt(job_id, attempt_id)
    assert receipt is not None and receipt.disposition == "committed"

    claims.complete(job_id)
    stats = service.run(protected_paths=set())
    assert stats["artifact_retention_deleted_files"] == 1
    assert not active_file.exists()


def test_retention_blocked_without_inventory(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    clock, repository, _job_id, _attempt_id = _committed(tmp_path, committed_at=NOW - dt.timedelta(seconds=3600))
    active_file = _write_active(paths, "artifact-deadbeef.wav", age_seconds=3600)
    service = _retention(paths, repository, clock)

    stats = service.run(protected_paths=None)

    assert all(value == 0 for value in stats.values())
    assert active_file.exists()
    assert service.health_snapshot()["last_success"] == "never"


def test_retention_keeps_protected_path(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    clock, repository, _job_id, _attempt_id = _committed(tmp_path, committed_at=NOW - dt.timedelta(seconds=3600))
    active_file = _write_active(paths, "artifact-deadbeef.wav", age_seconds=3600)
    service = _retention(paths, repository, clock)

    stats = service.run(protected_paths={str(active_file)})

    assert stats["artifact_retention_deleted_files"] == 0
    assert active_file.exists()


def test_retention_reclaims_unreferenced_blob_but_keeps_live(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    clock, repository, _job_id, _attempt_id = _committed(tmp_path, committed_at=NOW - dt.timedelta(seconds=3600))
    # A recent (not retired) receipt keeps its blob referenced.
    _clock2, _repository2, _job2, _attempt2 = _committed(
        tmp_path,
        dedupe_key="tts:forecast_0002",
        committed_at=NOW - dt.timedelta(seconds=60),
        target_key="artifact-cafebeef.wav",
        digest_hex="a" * 64,
    )
    _write_active(paths, "artifact-deadbeef.wav", age_seconds=3600)
    live_dir = paths.blobs / "sha256" / "aa" / "aa"
    live_dir.mkdir(parents=True, exist_ok=True)
    live_blob = live_dir / ("a" * 64)
    live_blob.write_bytes(b"blob")
    _age(live_blob, 3600)
    dead_dir = paths.blobs / "sha256" / "bb" / "bb"
    dead_dir.mkdir(parents=True, exist_ok=True)
    dead_blob = dead_dir / ("b" * 64)
    dead_blob.write_bytes(b"blob")
    _age(dead_blob, 3600)
    service = _retention(paths, repository, clock)

    stats = service.run(protected_paths=set())

    assert stats["artifact_retention_blobs_deleted"] == 1
    assert live_blob.exists()
    assert not dead_blob.exists()
    # The recent receipt is untouched.
    receipt = repository.artifact_receipt(_job2, _attempt2)
    assert receipt is not None and receipt.disposition == "committed"


def test_retention_sweeps_stale_staging_when_idle(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    clock, _lifecycle, repository, _service, _scheduler = _setup(tmp_path)
    stale = paths.staging / "worker_0001" / "stale.bin"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"stale")
    _age(stale, 3600)
    service = _retention(paths, repository, clock)

    stats = service.run(protected_paths=set())

    assert stats["artifact_retention_staging_deleted"] == 1
    assert not stale.exists()


def test_retention_skips_staging_while_job_in_flight(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    clock, _lifecycle, repository, service, _scheduler = _setup(tmp_path)
    _ = service.admit(
        job_type=JobType.TTS_SYNTHESIZE,
        payload={
            "content_ref": "content_forecast_0001",
            "voice_profile_ref": "profile_default_0001",
            "engine": "espeak-ng",
            "voice": "en-us",
            "output_format": "wav",
            "config_generation": 7,
        },
        dedupe_key="tts:forecast_0001",
        config_generation=7,
    )
    stale = paths.staging / "worker_0001" / "stale.bin"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"stale")
    _age(stale, 3600)
    retention = _retention(paths, repository, clock)

    stats = retention.run(protected_paths=set())

    assert stats["artifact_retention_staging_deleted"] == 0
    assert stale.exists()


def test_retention_byte_budget_blocks_oversized_file(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    clock, repository, job_id, attempt_id = _committed(tmp_path, committed_at=NOW - dt.timedelta(seconds=3600))
    active_file = _write_active(paths, "artifact-deadbeef.wav", age_seconds=3600)  # 12 bytes
    service = _retention(paths, repository, clock, max_bytes=4)

    stats = service.run(protected_paths=set())

    assert stats["artifact_retention_deleted_files"] == 0
    assert stats["artifact_retention_retired"] == 0
    assert stats["artifact_retention_blocked"] == 1
    assert active_file.exists()
    receipt = repository.artifact_receipt(job_id, attempt_id)
    assert receipt is not None and receipt.disposition == "committed"


def test_retention_byte_budget_shared_across_phases(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    clock, repository, _job_id, _attempt_id = _committed(tmp_path, committed_at=NOW - dt.timedelta(seconds=3600))
    active_file = _write_active(paths, "artifact-deadbeef.wav", age_seconds=3600)  # 12 bytes
    stale = paths.staging / "worker_0001" / "stale.bin"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"stale")  # 5 bytes
    _age(stale, 3600)
    # Budget covers the receipt file exactly, leaving 0 for staging.
    service = _retention(paths, repository, clock, max_bytes=12)

    stats = service.run(protected_paths=set())

    assert stats["artifact_retention_deleted_files"] == 1
    assert not active_file.exists()
    assert stats["artifact_retention_staging_deleted"] == 0
    assert stale.exists()


def test_retention_zero_max_bytes_is_unlimited(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    clock, repository, _job_id, _attempt_id = _committed(tmp_path, committed_at=NOW - dt.timedelta(seconds=3600))
    active_file = _write_active(paths, "artifact-deadbeef.wav", age_seconds=3600)
    service = _retention(paths, repository, clock, max_bytes=0)

    stats = service.run(protected_paths=set())

    assert stats["artifact_retention_deleted_files"] == 1
    assert not active_file.exists()


def test_housekeeper_runs_bound_retention(tmp_path: Path) -> None:
    # Regression: housekeeping accessed retention.paths, which the service
    # stored privately, so every pass raised AttributeError and returned
    # zero stats instead of evicting stale artifacts.
    from types import SimpleNamespace

    from seasonalweather.database.core import SeasonalDatabase
    from seasonalweather.database.housekeeping import DatabaseHousekeeper

    paths = _paths(tmp_path)
    clock, repository, _job_id, _attempt_id = _committed(tmp_path, committed_at=NOW - dt.timedelta(seconds=3600))
    active_file = _write_active(paths, "artifact-deadbeef.wav", age_seconds=3600)
    retention = _retention(paths, repository, clock)
    cfg = SimpleNamespace(
        paths=SimpleNamespace(
            work_dir=str(tmp_path),
            audio_dir=str(tmp_path / "audio"),
        ),
        database=SimpleNamespace(
            housekeeping=SimpleNamespace(
                generated_audio_retention_seconds=3600,
                generated_audio_max_bytes=0,
            )
        ),
    )
    housekeeper = DatabaseHousekeeper(cfg, SeasonalDatabase(path=str(tmp_path / "state.sqlite3")))
    housekeeper.bind_retention(retention)

    assert retention.paths.active == paths.active
    stats = housekeeper._run_artifact_retention(NOW)

    assert stats["artifact_retention_deleted_files"] == 1
    assert not active_file.exists()


def test_retire_rejects_non_committed_receipt(tmp_path: Path) -> None:
    _clock, _lifecycle, repository, service, _scheduler = _setup(tmp_path)
    admitted = service.admit(
        job_type=JobType.TTS_SYNTHESIZE,
        payload={
            "content_ref": "content_forecast_0001",
            "voice_profile_ref": "profile_default_0001",
            "engine": "espeak-ng",
            "voice": "en-us",
            "output_format": "wav",
            "config_generation": 7,
        },
        dedupe_key="tts:forecast_0001",
        config_generation=7,
    )
    repository.record_artifact_receipt(
        job_id=admitted.job.job_id,
        attempt_id="attempt_00000001",
        artifact_digest="sha256:" + "a" * 64,
        artifact_size_bytes=12,
        artifact_class="blob",
        target_key="current.bin",
        disposition="rejected",
        metadata={"schema_version": 1},
        committed_at=None,
    )
    with pytest.raises(JobStoreConflictError):
        repository.retire_artifact_receipt(admitted.job.job_id, "attempt_00000001", at=NOW)
