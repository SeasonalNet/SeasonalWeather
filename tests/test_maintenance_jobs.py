from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from seasonalweather.api.server import _maintenance_worker_available
from seasonalweather.database.core import SeasonalDatabase
from seasonalweather.database.housekeeping import DatabaseHousekeeper
from seasonalweather.jobs.maintenance import MaintenanceJobDelegator
from seasonalweather.jobs.schemas import MaintenanceReconcilePayloadV1, ReconcileTarget
from seasonalweather.swwp.codec import decode, encode


class _Admission:
    def __init__(self, payload: dict[str, object], job_id: str) -> None:
        self.payload = payload
        self.job = SimpleNamespace(job_id=job_id)


class _ResultRepository:
    def __init__(self, service: _JobService) -> None:
        self.service = service

    def get(self, job_id: str) -> SimpleNamespace:
        return SimpleNamespace(status=SimpleNamespace(value="succeeded"), job_id=job_id)

    def result_payload(self, job_id: str) -> dict[str, object]:
        payload: dict[str, Any] = self.service.jobs[job_id]
        records = payload["descriptor"]["records"]
        refs = [str(record["record_ref"]) for record in records]
        return {
            "target": payload["target"],
            "inspected_count": len(records),
            "changed_count": len(refs),
            "changed_refs": refs,
        }


class _JobService:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.jobs: dict[str, dict[str, Any]] = {}
        self.repository = _ResultRepository(self)

    def admit(self, **kwargs: object) -> _Admission:
        self.calls.append(kwargs)
        job_id = f"job_{len(self.jobs) + 1}"
        payload = kwargs["payload"] if isinstance(kwargs["payload"], dict) else {}
        self.jobs[job_id] = payload
        return _Admission(payload, job_id)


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
    assert housekeeper._maintenance.payload_max_bytes == 65_536


def test_maintenance_reconcile_chunks_over_64_records() -> None:
    service = _JobService()
    delegator = MaintenanceJobDelegator(job_service=service, configuration_generation=1)
    records = [{"record_ref": f"ref_{index}", "changed": True} for index in range(130)]

    result = asyncio.run(delegator.reconcile(target=ReconcileTarget.CYCLE_SEGMENTS, records=records))

    assert result is not None
    assert result.inspected_count == 130
    assert result.changed_count == 130
    assert len(result.changed_refs) == 130
    # SWWP's shared collection/result bound splits this into 64 + 64 + 2.
    assert [len(cast(dict[str, Any], call["payload"])["descriptor"]["records"]) for call in service.calls] == [
        64,
        64,
        2,
    ]
    for call in service.calls:
        payload = call["payload"]
        assert isinstance(payload, dict)
        assert len(payload["descriptor"]["records"]) <= 1_024
        assert len(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()) <= 65_536


def test_maintenance_reconcile_chunks_by_payload_bytes() -> None:
    service = _JobService()
    delegator = MaintenanceJobDelegator(job_service=service, configuration_generation=1, payload_max_bytes=1_024)
    records = [{"record_ref": f"ref_{index}", "data": "x" * 200} for index in range(20)]

    result = asyncio.run(delegator.reconcile(target=ReconcileTarget.CYCLE_SEGMENTS, records=records))

    assert result is not None
    assert result.inspected_count == 20
    assert len(service.calls) > 1
    for call in service.calls:
        payload = call["payload"]
        assert isinstance(payload, dict)
        assert len(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()) <= 1_024


def test_maintenance_submit_rejects_batch_over_1024_records() -> None:
    service = _JobService()
    delegator = MaintenanceJobDelegator(job_service=service)
    records = [{"record_ref": f"ref_{index}"} for index in range(1_025)]

    with pytest.raises(ValueError, match="shared SWWP record bound"):
        asyncio.run(delegator.submit(target=ReconcileTarget.CYCLE_SEGMENTS, records=records))
    assert service.calls == []


def test_maintenance_wire_round_trip_uses_assignment_and_result_boundaries() -> None:
    service = _JobService()
    delegator = MaintenanceJobDelegator(job_service=service, configuration_generation=1)
    records = [{"record_ref": f"ref_{index}", "changed": True} for index in range(86)]

    result = asyncio.run(delegator.reconcile(target=ReconcileTarget.CYCLE_SEGMENTS, records=records))

    assert result is not None
    assert [len(payload["descriptor"]["records"]) for payload in service.jobs.values()] == [64, 22]
    for job_id, payload in service.jobs.items():
        assert decode(encode(delegator._wire_assignment(payload))).payload.message_type == "job"
        result_payload = service.repository.result_payload(job_id)
        assert decode(encode(delegator._wire_result(result_payload))).payload.message_type == "job_result"
