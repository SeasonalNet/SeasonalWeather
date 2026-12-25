from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from typing import cast

import pytest

from seasonalweather.api.worker_sessions import LiveWorkerSession
from seasonalweather.capabilities.manifest import CapabilityManifest, CapabilityUpdate, EpochDisposition
from seasonalweather.capabilities.probes import ProbeMode, ProbeReason
from seasonalweather.capabilities.registry import CapabilityRegistry
from seasonalweather.capabilities.service import CapabilitySchedulerService, declared_capability_names
from seasonalweather.jobs.policies import ExecutorClass, JobType, QueueClass
from seasonalweather.observability.metrics import create_default_metrics
from seasonalweather.swwp.adapter import DurableSwwpPort
from seasonalweather.swwp.auth import StaticRegistrationPolicy
from seasonalweather.swwp.codec import encode
from seasonalweather.swwp.constants import DEFAULT_LIMITS, SUBPROTOCOL
from seasonalweather.swwp.controller import ControllerSession
from seasonalweather.swwp.worker import WorkerSession
from tests.support.swwp_simulation import DeterministicIds, SimulatedClock
from tests.test_capability_scheduler import admit_tts, capability_record, runtime
from tests.test_swwp_state_machines import NOW, FakeDurable, assignment, principal, registration


@pytest.mark.parametrize("expire", (False, True))
def test_swwp_registration_replay_ack_reconciliation_and_heartbeat(*, expire: bool) -> None:
    metrics = create_default_metrics()
    clock = SimulatedClock(NOW)
    ids = DeterministicIds()
    durable = FakeDurable(clock, assignment=assignment())
    controller = ControllerSession(
        controller_epoch=1,
        offered_subprotocols=(SUBPROTOCOL,),
        policy=StaticRegistrationPolicy(principal()),
        durable=cast(DurableSwwpPort, cast(object, durable)),
        id_factory=ids,
        clock=clock,
        metrics=metrics,
        controller_release=("0.18.0", "controller-private-build"),
    )
    worker = WorkerSession(registration=registration(), id_factory=ids, clock=clock)
    connect = worker.connect()
    registered = controller.receive(connect)
    assert controller.receive(connect) == registered
    _ = worker.receive(registered[0])
    job = controller.assign_next()
    assert job is not None
    (ack,) = worker.receive(job)
    assert not controller.receive(ack)
    assert not controller.receive(ack)
    report = worker.reconnect_report(prior_session_id="session_old_00001", prior_controller_epoch=2)
    (decision,) = controller.receive(report)
    _ = worker.receive(decision)
    assert controller.receive(worker.heartbeat())
    if expire:
        clock.advance(46)
        assert controller.timed_out()
        assert not controller.timed_out()
    else:
        heartbeat = worker.heartbeat()
        assert controller.receive(heartbeat.model_copy(update={"worker_epoch": 2}))

    lines = metrics.render().splitlines()
    assert 'seasonalweather_swwp_registrations_total{result="accepted"} 1' in lines
    assert 'seasonalweather_swwp_worker_compatibility_total{result="mixed_release"} 1' in lines
    assert 'seasonalweather_swwp_acknowledgments_total{kind="assignment",result="accepted"} 1' in lines
    assert 'seasonalweather_swwp_reconciliations_total{kind="reconnect"} 1' in lines
    assert 'seasonalweather_swwp_epochs_total{axis="controller",result="changed"} 1' in lines
    assert 'seasonalweather_swwp_reconcile_decisions_total{disposition="resume"} 1' in lines
    if expire:
        assert 'seasonalweather_swwp_heartbeat_failures_total{reason="timeout"} 1' in lines
    else:
        assert 'seasonalweather_swwp_fences_total{reason="worker_epoch"} 1' in lines
        assert 'seasonalweather_swwp_epochs_total{axis="worker",result="mismatch"} 1' in lines
        assert 'seasonalweather_swwp_protocol_errors_total{category="stale_session",stage="session"} 1' in lines
    assert not any("controller-private-build" in line or "worker_00000001" in line for line in lines)


class _Socket:
    headers: Mapping[str, str] = {"sec-websocket-protocol": SUBPROTOCOL}

    def __init__(self, worker: WorkerSession) -> None:
        self._frames = iter((encode(worker.connect()), b"x" * (DEFAULT_LIMITS.max_message_bytes + 1)))
        self.sent: list[bytes] = []
        self.closed: list[int] = []

    async def accept(self, subprotocol: str | None = None) -> None:
        assert subprotocol == SUBPROTOCOL

    async def receive(self) -> dict[str, object]:
        return {"type": "websocket.receive", "bytes": next(self._frames)}

    async def send_bytes(self, data: bytes) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        del reason
        self.closed.append(code)


def test_transport_counts_inbound_rejected_and_outbound_message_bytes() -> None:
    metrics = create_default_metrics()
    clock = SimulatedClock(NOW)
    socket = _Socket(WorkerSession(registration=registration(), id_factory=DeterministicIds(), clock=clock))
    live = LiveWorkerSession(
        socket,
        durable=cast(DurableSwwpPort, cast(object, FakeDurable(clock))),
        policy=StaticRegistrationPolicy(principal()),
        metrics=metrics,
    )
    asyncio.run(live.run())

    assert len(socket.sent) == 1
    assert socket.closed[0] == 1002
    lines = metrics.render().splitlines()
    assert 'seasonalweather_swwp_protocol_errors_total{category="oversized",stage="decode"} 1' in lines
    assert 'seasonalweather_swwp_message_size_bytes_count{direction="inbound"} 2' in lines
    assert f'seasonalweather_swwp_message_size_bytes_sum{{direction="outbound"}} {len(socket.sent[0])}' in lines


def test_capability_flaps_staleness_reconnect_and_probes(tmp_path: Path) -> None:
    metrics = create_default_metrics()
    clock, _, _, _, base, manifest = runtime(tmp_path)
    registry = CapabilityRegistry(allowed_capabilities=declared_capability_names(), metrics=metrics)
    service = CapabilitySchedulerService(
        registry, base.durable, clock=clock, id_factory=DeterministicIds(), metrics=metrics
    )
    worker_id, instance_id, session_id = "worker_00000001", "instance_00000001", "session_00000001"
    register = partial(
        service.register,
        worker_id=worker_id,
        worker_instance_id=instance_id,
        authorized_capabilities=frozenset({"tts.synthesis.v1"}),
        authorized_job_types=frozenset({JobType.TTS_SYNTHESIZE}),
        payload_versions={JobType.TTS_SYNTHESIZE: 1},
        result_versions={JobType.TTS_SYNTHESIZE: 1},
    )
    _ = register(session_id=session_id, manifest=manifest)
    for epoch, accepts in ((2, False), (3, True)):
        clock.advance(1)
        record = capability_record().model_copy(update={"accepting_new_jobs": accepts})
        manifest = CapabilityManifest.create(epoch=epoch, records=(record,))
        update = CapabilityUpdate(epoch, (record,), (), manifest.digest, 60)
        assert (
            service.update(worker_id, session_id=session_id, worker_instance_id=instance_id, update=update)
            is EpochDisposition.ACCEPTED
        )
    _ = service.request_probe(worker_id, mode=ProbeMode.FULL, reason=ProbeReason.RECONNECT)
    clock.advance(65)
    _ = registry.tick(clock())
    _ = registry.tick(clock() + dt.timedelta(seconds=1))
    _ = register(session_id="session_00000002", manifest=manifest)

    lines = metrics.render().splitlines()
    assert 'seasonalweather_swwp_connects_total{kind="initial"} 1' in lines
    assert 'seasonalweather_swwp_connects_total{kind="reconnect"} 1' in lines
    assert 'seasonalweather_swwp_epochs_total{axis="capability_reconnect",result="same"} 1' in lines
    assert 'seasonalweather_capability_manifest_events_total{operation="update",result="accepted"} 2' in lines
    assert "seasonalweather_capability_flaps_total 1" in lines
    assert "seasonalweather_capability_staleness_total 1" in lines
    assert 'seasonalweather_capability_probes_total{mode="full",result="timeout"} 1' in lines


def test_capability_scheduler_observes_capacity_rejection(tmp_path: Path) -> None:
    metrics = create_default_metrics()
    clock, _, jobs, registry, base, _ = runtime(tmp_path)
    service = CapabilitySchedulerService(
        registry, base.durable, clock=clock, id_factory=DeterministicIds(), metrics=metrics
    )
    _ = admit_tts(jobs, "forecast_0001")
    _ = admit_tts(jobs, "forecast_0002")
    acquire = partial(
        service.acquire,
        owner="worker_00000001",
        queues=(QueueClass.ROUTINE,),
        executors=(ExecutorClass.ROUTINE_WORKER,),
        capabilities=(),
    )
    assert acquire() is not None
    assert acquire() is None

    lines = metrics.render().splitlines()
    assert 'seasonalweather_capability_scheduling_rejections_total{reason="no_capacity"} 1' in lines
    assert "seasonalweather_capability_effective_slots_count 2" in lines
    assert "seasonalweather_capability_effective_slots_sum 1" in lines
