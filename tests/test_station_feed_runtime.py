from __future__ import annotations

import asyncio
import datetime as dt
import inspect
from typing import Any

from seasonalweather.broadcast import station_feed_runtime as sfr
from seasonalweather.broadcast.service_runtime import SeasonalWeatherServiceRuntime
from seasonalweather.config import load_config
from seasonalweather.database.core import SeasonalDatabase
from seasonalweather.database.station_feed import StationFeedRepository
from seasonalweather.jobs.maintenance import MaintenanceJobDelegator
from seasonalweather.jobs.schemas import ReconcileResultV1, ReconcileTarget


def _payload(*, alert_id: str, sender_name: str, sender_kind: str, area: str) -> dict:
    expires = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
    return {
        "id": alert_id,
        "event": "Air Quality Alert",
        "headline": "Air Quality Alert issued July 4 at 4:45PM EDT",
        "severity": "Unknown",
        "urgency": "Unknown",
        "certainty": "Unknown",
        "area": area,
        "effective": expires.isoformat(),
        "ends": expires.isoformat(),
        "expires": expires.isoformat(),
        "sent": expires.isoformat(),
        "sameCodes": [],
        "from": {"name": sender_name, "kind": sender_kind},
        "links": {},
    }


def test_station_feed_cleanup_removes_only_legacy_cap_restore(monkeypatch, tmp_path):
    monkeypatch.setenv("ICECAST_SOURCE_PASSWORD", "test-source")
    cfg = load_config("config/config.yaml")
    db = SeasonalDatabase(path=str(tmp_path / "state.sqlite3"))
    repo = StationFeedRepository(db)
    sfr.set_app_config(cfg)
    sfr.set_repository(repo)
    sfr._STATION_FEED_STATE.clear()

    expires = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
    repo.upsert_alert(
        alert_id="legacy-cap-restore",
        payload=_payload(
            alert_id="legacy-cap-restore",
            sender_name="CAP restore",
            sender_kind="relay",
            area="",
        ),
        expires_at=expires,
    )
    repo.upsert_alert(
        alert_id="real-cap-origin",
        payload=_payload(
            alert_id="real-cap-origin",
            sender_name="NWS CAP",
            sender_kind="origin",
            area="District of Columbia",
        ),
        expires_at=expires,
    )
    repo.upsert_alert(
        alert_id="real-nwws-relay",
        payload=_payload(
            alert_id="real-nwws-relay",
            sender_name="NWWS-OI",
            sender_kind="relay",
            area="Anne Arundel County",
        ),
        expires_at=expires,
    )

    try:
        assert sfr.purge_legacy_synthetic_alerts() == 1
        assert sfr.purge_legacy_synthetic_alerts() == 0
        assert sfr.hydrate_persisted_alerts() == 2
        remaining = {item["id"]: item for item in repo.load_alerts()}
        assert set(remaining) == {"real-cap-origin", "real-nwws-relay"}
        assert remaining["real-cap-origin"]["area"] == "District of Columbia"
        assert remaining["real-cap-origin"]["from"] == {
            "name": "NWS CAP",
            "kind": "origin",
        }
        hydrated = sfr._STATION_FEED_STATE["real-cap-origin"][0]
        assert hydrated.area == "District of Columbia"
        assert hydrated.from_ is not None
        assert hydrated.from_.name == "NWS CAP"
        assert hydrated.from_.kind == "origin"
    finally:
        sfr._STATION_FEED_STATE.clear()
        sfr.set_app_config(None)
        sfr.set_repository(None)


def test_station_feed_housekeeping_delegates_candidates_before_mutation(monkeypatch, tmp_path):
    monkeypatch.setenv("ICECAST_SOURCE_PASSWORD", "test-source")
    cfg = load_config("config/config.yaml")
    db = SeasonalDatabase(path=str(tmp_path / "state.sqlite3"))
    repo = StationFeedRepository(db)
    expired = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)
    repo.upsert_alert(
        alert_id="expired-alert",
        payload=_payload(
            alert_id="expired-alert",
            sender_name="NWS CAP",
            sender_kind="origin",
            area="District of Columbia",
        ),
        expires_at=expired,
    )

    class _Maintenance(MaintenanceJobDelegator):
        def __init__(self) -> None:
            super().__init__(job_service=object())
            self.records: list[dict[str, Any]] = []

        async def reconcile(
            self,
            *,
            target: ReconcileTarget,
            records: list[dict[str, Any]],
            deadline_seconds: int = 1800,
        ) -> ReconcileResultV1 | None:
            _ = deadline_seconds
            assert target is ReconcileTarget.STATION_FEED
            self.records = list(records)
            return ReconcileResultV1(
                target=target,
                inspected_count=len(self.records),
                changed_count=len(self.records),
                changed_refs=[str(record["record_ref"]) for record in self.records],
            )

    maintenance = _Maintenance()
    sfr.set_app_config(cfg)
    sfr.set_repository(repo)
    sfr.set_maintenance(maintenance)
    try:
        asyncio.run(sfr._sf_station_feed_housekeeping_once())
        assert len(maintenance.records) == 1
        assert maintenance.records[0]["changed"] is True
        assert repo.load_alerts() == []
    finally:
        sfr.set_maintenance(None)
        sfr.set_repository(None)
        sfr.set_app_config(None)


def test_service_startup_does_not_rebuild_station_feed_from_alert_tracker() -> None:
    source = inspect.getsource(SeasonalWeatherServiceRuntime.run)
    assert "seed_from_alert_tracker" not in source
    assert "restored %d alerts from AlertTracker" not in source
    assert "purge_legacy_synthetic_alerts" in source
    assert "hydrate_persisted_alerts" in source


def test_station_feed_payload_carries_delivery_state() -> None:
    from seasonalweather.broadcast.station_feed import StationFeedAlert, build_station_feed_payload

    alert = StationFeedAlert(
        id="IPAWS:1",
        event="Test",
        headline="Test",
        severity="Unknown",
        urgency="Unknown",
        certainty="Unknown",
        area="060025",
        effective=None,
        ends=None,
        expires=None,
        sent=None,
        sameCodes=["060025"],
        links={"mode": "FULL", "delivery_state": "accepted"},
        delivery_state="accepted",
    )
    payload = build_station_feed_payload(
        station_id="test", source="test", generated_at_iso="2026-01-01T00:00:00+00:00", alerts=[alert]
    )
    assert payload["alerts"][0]["delivery_state"] == "accepted"
