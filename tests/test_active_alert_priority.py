import datetime as dt

import pytest

from seasonalweather.alerts.active import ActiveAlert, AlertTracker
from seasonalweather.database.core import SeasonalDatabase


def _alert(id_, source, event, code, vtec=None, issued="2026-06-06T00:00:00+00:00", same_locs=None):
    return ActiveAlert(
        id=id_,
        source=source,
        event=event,
        code=code,
        vtec=list(vtec or []),
        headline=event,
        script_text=event,
        audio_path=None,
        expires="2026-06-06T12:00:00+00:00",
        issued=issued,
        same_locs=list(same_locs or ["024003"]),
        cycle_only=True,
    )


@pytest.mark.anyio
async def test_active_alerts_sort_by_significance_not_arrival_order(tmp_path):
    tracker = AlertTracker(tmp_path / "ignored.json", database=None)
    await tracker.add_or_update_async(
        _alert("pns", "PNS_CYCLE", "Severe Weather Safety Rules", "PNS", issued="2026-06-06T00:00:00+00:00")
    )
    await tracker.add_or_update_async(
        _alert("advisory", "CAP", "Special Weather Statement", "SPS", issued="2026-06-06T00:01:00+00:00")
    )
    await tracker.add_or_update_async(
        _alert("watch", "CAP", "Severe Thunderstorm Watch", "SVA", issued="2026-06-06T00:02:00+00:00")
    )
    await tracker.add_or_update_async(
        _alert("warning", "CAP", "Severe Thunderstorm Warning", "SVR", issued="2026-06-06T00:03:00+00:00")
    )

    assert [a.id for a in tracker.get_cycle_alerts(dt.datetime(2026, 6, 6, 1, tzinfo=dt.UTC))] == [
        "warning",
        "watch",
        "advisory",
        "pns",
    ]


@pytest.mark.anyio
async def test_recent_authoritative_alert_matches_ern_code_and_coverage(tmp_path):
    tracker = AlertTracker(tmp_path / "ignored.json", database=None)
    now = dt.datetime(2026, 6, 6, 1, 0, tzinfo=dt.UTC)
    authoritative = _alert(
        "cap-tor",
        "CAP",
        "Tornado Warning",
        "TOR",
        issued="2026-06-06T00:54:00+00:00",
        same_locs=["024003", "024031"],
    )
    authoritative.expires = "2026-06-06T02:00:00+00:00"
    authoritative.created_at = "2026-06-06T00:55:00+00:00"
    await tracker.add_or_update_async(authoritative)

    assert tracker.has_recent_authoritative_match(code="tor", same_locs=["024003"], now=now, within_seconds=360)
    assert not tracker.has_recent_authoritative_match(code="SVR", same_locs=["024003"], now=now, within_seconds=360)
    assert not tracker.has_recent_authoritative_match(
        code="TOR", same_locs=["024003", "024005"], now=now, within_seconds=360
    )
    assert not tracker.has_recent_authoritative_match(code="TOR", same_locs=["024003"], now=now, within_seconds=240)


@pytest.mark.anyio
async def test_recent_authoritative_match_includes_six_minute_boundary(tmp_path):
    tracker = AlertTracker(tmp_path / "ignored.json", database=None)
    alert = _alert("cap-tor", "CAP", "Tornado Warning", "TOR", same_locs=["024003"])
    alert.expires = "2026-06-06T02:00:00+00:00"
    alert.created_at = "2026-06-06T00:54:00+00:00"
    await tracker.add_or_update_async(alert)
    now = dt.datetime(2026, 6, 6, 1, 0, tzinfo=dt.UTC)

    assert tracker.has_recent_authoritative_match(code="TOR", same_locs=["024003"], now=now, within_seconds=360)
    assert not tracker.has_recent_authoritative_match(code="TOR", same_locs=["024003"], now=now, within_seconds=359)


@pytest.mark.anyio
async def test_recent_authoritative_tracker_add_survives_database_reload(tmp_path):
    db = SeasonalDatabase(path=str(tmp_path / "state.sqlite"))
    tracker = AlertTracker(tmp_path / "ignored.json", database=db)
    authoritative = _alert("cap-tor", "CAP", "Tornado Warning", "TOR")
    authoritative.expires = "2026-06-06T02:00:00+00:00"
    authoritative.created_at = "2026-06-06T00:55:00+00:00"
    await tracker.add_or_update_async(authoritative)

    restored = AlertTracker(tmp_path / "ignored.json", database=db)
    assert restored.load() == 1
    assert restored.has_recent_authoritative_match(
        code="TOR",
        same_locs=["024003"],
        now=dt.datetime(2026, 6, 6, 1, 0, tzinfo=dt.UTC),
        within_seconds=360,
    )


@pytest.mark.anyio
async def test_authoritative_alert_removes_shadowed_ern_relay(tmp_path):
    tracker = AlertTracker(tmp_path / "ignored.json", database=None)
    await tracker.add_or_update_async(_alert("ern", "ERN", "Severe Thunderstorm Watch", "SVA", same_locs=["024003"]))
    await tracker.add_or_update_async(
        _alert("cap", "CAP", "Severe Thunderstorm Watch", "SVA", same_locs=["024003", "024031"])
    )

    assert [a.id for a in tracker.get_cycle_alerts(dt.datetime(2026, 6, 6, 1, tzinfo=dt.UTC))] == ["cap"]
