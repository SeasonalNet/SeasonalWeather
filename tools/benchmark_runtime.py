"""Disposable, offline runtimes for the P7 benchmark harness."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import tempfile
import wave
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING, cast

from seasonalweather.artifacts.models import ArtifactResult
from seasonalweather.commands.service import CommandStore
from seasonalweather.config import AppConfig
from seasonalweather.configuration import build_runtime_config, compile_path
from seasonalweather.configuration_reload.candidate_store import CandidateStore
from seasonalweather.configuration_reload.models import ReloadOutcome, ReloadRequest, ReloadResult
from seasonalweather.configuration_reload.resources import OrchestratorResourcePreparer
from seasonalweather.configuration_reload.safe_point import ActivityRegistry, SafePointCoordinator
from seasonalweather.configuration_reload.service import ConfigurationReloadService
from seasonalweather.configuration_reload.validation_job import ValidationJobRunner
from seasonalweather.database.configuration_reload import ReloadRepository
from seasonalweather.database.core import SeasonalDatabase
from seasonalweather.job_store import DurableJobService, JobDatabase, JobRepository, JobScheduler
from seasonalweather.jobs.policies import ExecutorClass, JobType, QueueClass
from seasonalweather.lifecycle import Lifecycle, TaskSupervisor
from seasonalweather.observability.metrics import MetricsRegistry
from seasonalweather.swwp.adapter import JobStoreSwwpAdapter
from seasonalweather.swwp.auth import AuthenticatedPrincipal, StaticRegistrationPolicy
from seasonalweather.swwp.codec import decode, encode
from seasonalweather.swwp.constants import SUBPROTOCOL, ControllerState, WorkerState
from seasonalweather.swwp.controller import ControllerSession
from seasonalweather.swwp.messages import Envelope, HeartbeatAck, JobAssignmentPayload, LeaseRef
from seasonalweather.swwp.worker import WorkerSession
from seasonalweather.validation.preflight import PreflightProbe, ProbeObservation, ProbeStatus
from seasonalweather.worker.handlers import HandlerContext, HandlerRegistry, LocalTtsHandler
from seasonalweather.worker.profiles import WorkerProfile, registration_for_profile

if TYPE_CHECKING:
    from typing_extensions import override
else:
    from typing import override

_NOW = dt.datetime(2026, 8, 1, tzinfo=dt.UTC)
_WORKER_ID = "benchmark-routine-worker"
_CAPABILITY = "tts.synthesis.v1"
_SAMPLE_RATE = 48_000
_FRAMES = 480


class _SilentTtsHandler(LocalTtsHandler):
    """Replace only the provider call; the real handler validates and hashes the silent result."""

    @staticmethod
    @override
    def _synthesize(descriptor: dict[str, object], output_path: Path, context: HandlerContext, alert: bool) -> None:
        context.check()
        if alert or descriptor["engine"] != "espeak-ng":
            raise RuntimeError("unexpected benchmark synthesis profile")
        with wave.open(str(output_path), "wb") as writer:
            writer.setparams((1, 2, _SAMPLE_RATE, 0, "NONE", "not compressed"))
            writer.writeframes(bytes(2 * _FRAMES))


async def _run_tts_worker(scratch: Path, index: int) -> None:
    with tempfile.TemporaryDirectory(prefix="tts-", dir=scratch) as workspace:
        inputs = Path(workspace) / "controller-inputs"
        inputs.mkdir()
        content = "content_benchmark"
        profile = "profile_benchmark"
        _ = (inputs / f"{content}.json").write_text(
            json.dumps(
                {
                    "content_ref": content,
                    "voice_profile_ref": profile,
                    "text": "Synthetic routine benchmark input.",
                    "engine": "espeak-ng",
                    "sample_rate": _SAMPLE_RATE,
                }
            ),
            encoding="utf-8",
        )
        now = dt.datetime.now(dt.UTC)
        assignment = JobAssignmentPayload(
            lease=LeaseRef(job_id=f"job-{index}", lease_id=f"lease-{index}", attempt_id=f"attempt-{index}", attempt=1),
            deadline_at=now + dt.timedelta(minutes=3),
            lease_expires_at=now + dt.timedelta(minutes=1),
            acknowledgment_deadline_at=now + dt.timedelta(seconds=10),
            job_type=JobType.TTS_SYNTHESIZE,
            queue=QueueClass.ROUTINE,
            executor=ExecutorClass.ROUTINE_WORKER,
            payload_schema_version=1,
            result_schema_version=1,
            configuration_generation=1,
            payload={"content_ref": content, "voice_profile_ref": profile, "output_format": "wav"},
        )
        handlers = HandlerRegistry({JobType.TTS_SYNTHESIZE: _SilentTtsHandler(worker_id=_WORKER_ID, input_root=inputs)})
        result = await handlers.execute(assignment, HandlerContext(asyncio.Event(), assignment.deadline_at, _WORKER_ID))
        artifact = ArtifactResult.model_validate(result.result)
        if (
            artifact.job_id != assignment.lease.job_id
            or artifact.attempt_id != assignment.lease.attempt_id
            or artifact.configuration_generation != 1
            or artifact.content_identity != content
            or artifact.artifact.claimed_size_bytes != 44 + 2 * _FRAMES
            or artifact.artifact.media.frame_count != _FRAMES
            or artifact.artifact.media.sample_rate_hz != _SAMPLE_RATE
        ):
            raise RuntimeError("unexpected benchmark synthesis result")


def _clock() -> dt.datetime:
    return _NOW


class _AvailablePreflight:
    async def observe(self, probe: PreflightProbe, monotonic: Callable[[], float]) -> tuple[ProbeObservation, None]:
        del probe, monotonic
        return ProbeObservation(ProbeStatus.AVAILABLE, "synthetic benchmark dependency available"), None


def _job_service(path: Path, lifecycle: Lifecycle, metrics: MetricsRegistry) -> DurableJobService:
    service = DurableJobService(
        JobRepository(JobDatabase(path=str(path), busy_timeout_ms=2000), metrics=metrics),
        lifecycle,
        reconciliation_batch_size=20,
        clock=_clock,
    )
    _ = service.initialize()
    return service


@dataclass
class _ReloadTarget:
    cfg: AppConfig
    configuration_generation: int = 0
    _dedupe_ttl_seconds: int = 900

    @property
    def dedupe_ttl_seconds(self) -> int:
        return self._dedupe_ttl_seconds


def _reload_operation(metrics: MetricsRegistry, root: Path) -> Callable[[int], Awaitable[None]]:
    example = (Path(__file__).resolve().parents[1] / "config" / "config.yaml").read_text(encoding="utf-8")
    original = "dedupe:\n  ttl_seconds: 900"
    if example.count(original) != 1:
        raise RuntimeError("benchmark reload fixture no longer matches the configuration example")
    sources = root / "generation-even.yaml", root / "generation-odd.yaml"
    _ = sources[0].write_text(example, encoding="utf-8")
    _ = sources[1].write_text(example.replace(original, "dedupe:\n  ttl_seconds: 901", 1), encoding="utf-8")
    environ = {"ICECAST_SOURCE_PASSWORD": "benchmark-only", "SEASONAL_API_TOKEN": "benchmark-only"}
    configuration = build_runtime_config(compile_path(sources[0], environ=environ), environ=environ)
    orch = _ReloadTarget(configuration)
    activities = ActivityRegistry()
    lifecycle = Lifecycle(metrics=metrics)
    lifecycle.mark_running()
    database = SeasonalDatabase(path=str(root / "operational.sqlite3"))
    database.bootstrap()
    repository = ReloadRepository(database)
    commands = CommandStore(database=database, lifecycle=lifecycle, clock=_clock)
    jobs = _job_service(root / "jobs.sqlite3", lifecycle, metrics)
    store = CandidateStore(root / "candidates", environ=environ, clock=_clock)
    service = ConfigurationReloadService(
        config_path=str(sources[0]),
        candidate_store=store,
        repository=repository,
        command_store=commands,
        validation_jobs=ValidationJobRunner(
            store, jobs, preflight_executor=_AvailablePreflight(), metrics=metrics, clock=_clock
        ),
        resource_preparer=OrchestratorResourcePreparer(orch, activities),
        safe_points=SafePointCoordinator(activities),
        active_configuration=configuration,
        environ=environ,
        clock=_clock,
        metrics=metrics,
    )
    lock = asyncio.Lock()

    async def reload(index: int) -> None:
        async with lock:
            starting_generation = service.active.generation
            generation = starting_generation + 1
            request = ReloadRequest(actor="benchmark", source_path=str(sources[generation % 2]))
            # A one-command supervisor avoids retaining completed tasks across thousands of samples.
            supervisor = TaskSupervisor(lifecycle)
            service.supervisor = supervisor
            _, replayed = await service.admit(request, idempotency_key=f"benchmark-{generation}-{index}")
            if replayed:
                raise RuntimeError("benchmark reload unexpectedly replayed")
            (registration,) = supervisor.tasks
            result = cast(ReloadResult, await registration.task)
            if (
                result.outcome is not ReloadOutcome.COMMITTED
                or result.old_generation != starting_generation
                or result.final_generation != generation
                or service.active.generation != generation
                or repository.active()["generation"] != generation
                or orch.configuration_generation != generation
                or orch.dedupe_ttl_seconds != 900 + generation % 2
            ):
                raise RuntimeError(f"benchmark reload did not commit generation {generation}: {result.outcome}")

    return reload


def _swwp_operation(metrics: MetricsRegistry, root: Path) -> Callable[[int], Awaitable[None]]:
    lifecycle = Lifecycle()
    lifecycle.mark_running()
    jobs = _job_service(root / "swwp.sqlite3", lifecycle, metrics)
    scheduler = JobScheduler(jobs.repository, lifecycle, lease_seconds=60, acknowledgment_seconds=10, clock=_clock)

    async def swwp(index: int) -> None:
        sequence = count(1)

        def next_id(kind: str) -> str:
            return f"{kind}-{index}-{next(sequence)}"

        registration = registration_for_profile(
            WorkerProfile.ROUTINE,
            worker_id=_WORKER_ID,
            worker_instance_id="benchmark-worker-instance",
            handler_ready=True,
            dependency_probe=lambda _: True,
            now=_NOW,
        )
        principal = AuthenticatedPrincipal(
            principal_id="benchmark-worker",
            worker_id=_WORKER_ID,
            enabled=True,
            revoked=False,
            expires_at=None,
            queues=frozenset({QueueClass.ROUTINE}),
            job_types=frozenset({JobType.TTS_SYNTHESIZE}),
            capabilities=frozenset({_CAPABILITY}),
        )
        controller = ControllerSession(
            controller_epoch=1,
            offered_subprotocols=(SUBPROTOCOL,),
            policy=StaticRegistrationPolicy(principal),
            durable=JobStoreSwwpAdapter(scheduler, jobs.repository),
            id_factory=next_id,
            clock=_clock,
            metrics=metrics,
            controller_release=(registration.software_version, registration.build_identity),
        )
        worker = WorkerSession(registration=registration, id_factory=next_id, clock=_clock)
        (response,) = controller.receive(_wire(worker.connect()))
        replies = worker.receive(_wire(response))
        if replies or worker.state is not WorkerState.ACTIVE or controller.session_id != worker.session_id:
            raise RuntimeError("benchmark SWWP registration did not activate both peers")
        (response,) = controller.receive(_wire(worker.heartbeat()))
        if not isinstance(response.payload, HeartbeatAck) or worker.receive(_wire(response)):
            raise RuntimeError("benchmark SWWP heartbeat was not acknowledged")
        deadline = _NOW + dt.timedelta(seconds=10)
        (drained,) = worker.receive(_wire(controller.request_drain(deadline_at=deadline, reason="benchmark_complete")))
        if controller.receive(_wire(drained)) or controller.state is not ControllerState.CLOSED:
            raise RuntimeError("benchmark SWWP drain did not close the controller session")

    return swwp


def _wire(frame: Envelope) -> Envelope:
    return decode(encode(frame))


def runtime_operations(metrics: MetricsRegistry, scratch: Path) -> dict[str, Callable[[int], Awaitable[None]]]:
    """Prepare fresh state owned by the caller's disposable scratch directory.

    Reload starts at generation zero and every successful call, including warmups,
    increments it once. The final generation is the number of successful calls.
    """
    scratch.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="runtime-", dir=scratch))

    async def tts_workers(index: int) -> None:
        await _run_tts_worker(root, index)

    return {
        "tts_workers": tts_workers,
        "configuration_reload": _reload_operation(metrics, root),
        "swwp": _swwp_operation(metrics, root),
    }
