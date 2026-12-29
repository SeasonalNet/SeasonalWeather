from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from seasonalweather.api.server import _maintenance_worker_available
from seasonalweather.database.core import SeasonalDatabase
from seasonalweather.database.housekeeping import DatabaseHousekeeper
from seasonalweather.jobs.maintenance import MaintenanceJobDelegator
from seasonalweather.jobs.schemas import MaintenanceReconcilePayloadV1, ReconcileTarget


class _Admission:
    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = payload


class _JobService:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def admit(self, **kwargs: object) -> _Admission:
        self.calls.append(kwargs)
        return _Admission(kwargs["payload"] if isinstance(kwargs["payload"], dict) else {})


def test_maintenance_delegator_writes_descriptor_and_admits_job(tmp_path: Path) -> None:
    service = _JobService()
    delegator = MaintenanceJobDelegator(job_service=service, configuration_generation=7)

    admission = asyncio.run(
        delegator.submit(
            target=ReconcileTarget.CYCLE_SEGMENTS,
            records=[{"needs_change": True}],
        )
    )

    assert len(service.calls) == 1
    call = service.calls[0]
    assert call["config_generation"] == 7
    assert str(call["dedupe_key"]).startswith("maintenance:cycle_segments:")
    payload = admission.payload
    assert payload["target"] == "cycle_segments"
    assert payload["config_generation"] == 7
    assert payload["descriptor"] == {
        "records": [{"needs_change": True}],
        "target": "cycle_segments",
    }
    assert MaintenanceReconcilePayloadV1.model_validate(payload).target is ReconcileTarget.CYCLE_SEGMENTS


def test_maintenance_delegator_uses_current_configuration_generation() -> None:
    service = _JobService()
    generation = 4
    delegator = MaintenanceJobDelegator(
        job_service=service,
        generation_provider=lambda: generation,
    )

    asyncio.run(
        delegator.submit(
            target=ReconcileTarget.ACTIVE_ALERTS,
            records=[{"record_ref": "alert_1", "changed": True}],
        )
    )

    assert service.calls[0]["config_generation"] == 4
    payload = service.calls[0]["payload"]
    assert isinstance(payload, dict)
    assert payload["config_generation"] == 4


def test_maintenance_delegator_skips_admission_when_worker_is_unavailable() -> None:
    service = _JobService()
    delegator = MaintenanceJobDelegator(
        job_service=service,
        availability_provider=lambda: False,
    )

    result = asyncio.run(
        delegator.reconcile(
            target=ReconcileTarget.AUDIO_HOUSEKEEPING,
            records=[{"record_ref": "audio_1", "changed": True}],
        )
    )

    assert result is None
    assert service.calls == []


def test_maintenance_worker_availability_uses_schedulable_capability() -> None:
    available = SimpleNamespace(
        snapshots=lambda _now: (SimpleNamespace(schedulable_capabilities=frozenset({"maintenance.reconcile.v1"})),)
    )
    unavailable = SimpleNamespace(snapshots=lambda _now: (SimpleNamespace(schedulable_capabilities=frozenset()),))

    assert _maintenance_worker_available(available) is True
    assert _maintenance_worker_available(unavailable) is False


def test_housekeeper_can_bind_maintenance_delegator(tmp_path: Path) -> None:
    cfg = SimpleNamespace(
        paths=SimpleNamespace(
            work_dir=str(tmp_path),
            audio_dir=str(tmp_path / "audio"),
            artifact_dir=str(tmp_path / "artifacts"),
        ),
        database=SimpleNamespace(
            housekeeping=SimpleNamespace(
                enabled=True,
                interval_seconds=60,
                startup_delay_seconds=0,
                api_command_retention_days=14,
                audio_asset_grace_seconds=60,
                generated_audio_retention_seconds=300,
                generated_audio_max_bytes=0,
                tmp_file_grace_seconds=60,
                wal_checkpoint=False,
            )
        ),
    )
    housekeeper = DatabaseHousekeeper(cfg, SeasonalDatabase(path=str(tmp_path / "state.sqlite3")))
    service = _JobService()

    housekeeper.bind_maintenance(service, configuration_generation=3)

    assert housekeeper._maintenance is not None
    assert housekeeper._maintenance.configuration_generation == 3
