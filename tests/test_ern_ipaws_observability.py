from __future__ import annotations

import asyncio
from contextlib import suppress
from types import SimpleNamespace

from seasonalweather.alerts.ipaws_cap import IpawsCapPoller
from seasonalweather.broadcast.ern_gwes import ErnGwesMonitor
from seasonalweather.health_state import HealthStateMachine, default_health_sources
from seasonalweather.observability.metrics import create_default_metrics


def _health_state_with_ipaws_ern() -> HealthStateMachine:
    cfg = SimpleNamespace(
        enabled=True,
        check_interval_seconds=30,
        min_hold_seconds=0,
        detached_loop_only=True,
        sources=list(default_health_sources()),
    )
    return HealthStateMachine(cfg)


def test_default_health_sources_include_ipaws_and_ern() -> None:
    sources = {source.name: source for source in default_health_sources()}
    assert sources["ipaws"].role == "alert_redundant"
    assert sources["ern"].role == "alert_redundant"
    assert sources["ern"].stale_after_seconds == 1800


def test_ipaws_and_ern_mark_success_reports_healthy() -> None:
    health = _health_state_with_ipaws_ern()
    health.mark_success("ipaws")
    health.mark_success("ern")
    ipaws = health.source_snapshot("ipaws")
    ern = health.source_snapshot("ern")
    assert ipaws is not None and ipaws["state"] == "healthy"
    assert ern is not None and ern["state"] == "healthy"


def test_ipaws_poll_marks_success_and_failure(monkeypatch) -> None:
    async def run() -> None:
        health = _health_state_with_ipaws_ern()
        metrics = create_default_metrics()
        poller = IpawsCapPoller(
            out_queue=asyncio.Queue(),
            same_fips_allow=["024033"],
            metrics=metrics,
            health_state=health,
        )
        monkeypatch.setattr(poller, "_fetch_xml", lambda: asyncio.sleep(0, result="<alerts/>"))
        monkeypatch.setattr(poller, "_parse_alerts", lambda xml_text: [])
        task = asyncio.create_task(poller.run_forever())
        await asyncio.sleep(0.05)
        _ = task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        ipaws = health.source_snapshot("ipaws")
        assert ipaws is not None and ipaws["state"] == "healthy"
        assert 'seasonalweather_ipaws_polls_total{outcome="success"} 1' in metrics.render()

        failing = IpawsCapPoller(
            out_queue=asyncio.Queue(),
            same_fips_allow=["024033"],
            metrics=metrics,
            health_state=health,
        )

        async def _raise() -> str:
            raise RuntimeError("fetch failed")

        monkeypatch.setattr(failing, "_fetch_xml", _raise)
        task = asyncio.create_task(failing.run_forever())
        await asyncio.sleep(0.05)
        _ = task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        ipaws = health.source_snapshot("ipaws")
        assert ipaws is not None and ipaws["consecutive_failures"] == 1
        assert 'seasonalweather_ipaws_polls_total{outcome="failure"} 1' in metrics.render()

    asyncio.run(run())


def test_ern_monitor_records_dispositions_and_health() -> None:
    health = _health_state_with_ipaws_ern()
    metrics = create_default_metrics()
    monitor = ErnGwesMonitor(
        out_queue=asyncio.Queue(),
        same_fips_allow=["024033"],
        url="https://example.invalid/stream",
        metrics=metrics,
        health_state=health,
    )
    monitor._mark_success()
    monitor._inc("accepted")
    monitor._inc("dropped_out_of_area")
    monitor._inc("parse_rejected")
    monitor._set_active(1.0)
    monitor._mark_failure("decoder stream exited")

    ern = health.source_snapshot("ern")
    assert ern is not None and ern["state"] == "degraded"
    assert ern["consecutive_failures"] == 1
    rendered = metrics.render()
    assert 'seasonalweather_ern_events_total{disposition="accepted"} 1' in rendered
    assert 'seasonalweather_ern_events_total{disposition="dropped_out_of_area"} 1' in rendered
    assert 'seasonalweather_ern_events_total{disposition="parse_rejected"} 1' in rendered
    assert "seasonalweather_ern_decoder_active 1" in rendered


def test_observability_helpers_tolerate_missing_backends() -> None:
    monitor = ErnGwesMonitor(
        out_queue=asyncio.Queue(),
        same_fips_allow=["024033"],
        url="https://example.invalid/stream",
    )
    poller = IpawsCapPoller(out_queue=asyncio.Queue(), same_fips_allow=["024033"])
    monitor._mark_success()
    monitor._mark_failure("x")
    monitor._inc("accepted")
    monitor._set_active(1.0)
    poller._mark_success()
    poller._mark_failure("x")
    poller._poll_outcome("success")
    assert isinstance(monitor, ErnGwesMonitor)
    assert isinstance(poller, IpawsCapPoller)
