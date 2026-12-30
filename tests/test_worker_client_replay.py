import asyncio
import datetime as dt
from pathlib import Path
from types import SimpleNamespace

from seasonalweather.jobs.contracts import JobType
from seasonalweather.jobs.worker_client import WorkerSynthesisClient


class _Repo:
    def __init__(self, committed: object, receipt: object) -> None:
        self._committed = committed
        self._receipt = receipt

    def find_committed_synthesis(self, *args: object) -> object:
        return self._committed

    def artifact_receipt(self, *args: object) -> object:
        return self._receipt


class _JobService:
    def __init__(self) -> None:
        self.admit_calls = 0

    def admit(self, **kwargs: object) -> SimpleNamespace:
        self.admit_calls += 1
        return SimpleNamespace(job=SimpleNamespace(job_id="fresh-job"))


def _client(tmp_path: Path, repository: _Repo, job_service: _JobService) -> WorkerSynthesisClient:
    client = WorkerSynthesisClient(configuration=SimpleNamespace(), input_root=tmp_path / "inputs")
    client.bind(
        job_service=job_service,
        repository=repository,
        active_root=tmp_path / "active",
    )
    return client


def _admit(client: WorkerSynthesisClient) -> str:
    return asyncio.run(
        client._admit_synthesis(
            JobType.TTS_SYNTHESIZE,
            {},
            dt.datetime.now(dt.UTC),
            "tts:forecast_0001",
            7,
            "rev-1",
        )
    )


def test_replay_falls_through_when_committed_source_missing(tmp_path: Path) -> None:
    committed = SimpleNamespace(job_id="old-job", attempt_id="attempt-1")
    receipt = SimpleNamespace(disposition="committed", target_key="artifact-deadbeef.wav")
    job_service = _JobService()
    client = _client(tmp_path, _Repo(committed, receipt), job_service)

    assert _admit(client) == "fresh-job"
    assert job_service.admit_calls == 1


def test_replay_returns_committed_when_source_exists(tmp_path: Path) -> None:
    active = tmp_path / "active"
    active.mkdir(parents=True)
    (active / "artifact-deadbeef.wav").write_bytes(b"RIFF")
    committed = SimpleNamespace(job_id="old-job", attempt_id="attempt-1")
    receipt = SimpleNamespace(disposition="committed", target_key="artifact-deadbeef.wav")
    job_service = _JobService()
    client = _client(tmp_path, _Repo(committed, receipt), job_service)

    assert _admit(client) == "old-job"
    assert job_service.admit_calls == 0


def test_replay_falls_through_when_receipt_not_committed(tmp_path: Path) -> None:
    committed = SimpleNamespace(job_id="old-job", attempt_id="attempt-1")
    receipt = SimpleNamespace(disposition="promoted", target_key="artifact-deadbeef.wav")
    job_service = _JobService()
    client = _client(tmp_path, _Repo(committed, receipt), job_service)

    assert _admit(client) == "fresh-job"
    assert job_service.admit_calls == 1
