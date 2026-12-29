from __future__ import annotations

import asyncio
import textwrap
from types import SimpleNamespace
from typing import Any, cast

import pytest

from seasonalweather.alerts.ipaws_cap import IpawsCapPoller
from seasonalweather.broadcast.ern_gwes import ErnGwesMonitor
from seasonalweather.broadcast.formatters import FormatterSubsystem
from seasonalweather.broadcast.ipaws_runtime import IpawsRuntime


def test_ipaws_render_failure_keeps_acceptance_and_releases_dedupe() -> None:
    import datetime as dt
    from unittest.mock import AsyncMock, Mock

    ev = SimpleNamespace(
        event_code="EAT",
        event="Evacuation",
        identifier="eat-1",
        sent="2026-08-27T12:00:00Z",
        expires="2026-08-27T14:00:00Z",
        headline="Evacuation",
        same_fips=["024033"],
        sender_name_clean="FEMA",
        sender_name_raw="FEMA",
    )
    reserved: set[str] = set()

    async def reserve(keys, *, ttl_seconds=60):
        if any(k in reserved for k in keys):
            return False, "duplicate"
        reserved.update(keys)
        return True, None

    async def release(keys):
        reserved.difference_update(keys)

    host = SimpleNamespace(
        _tz=dt.UTC,
        target_resolver=SimpleNamespace(
            _filter_same_locations_to_service_area=lambda locations, **_kw: locations,
        ),
        _sha1_12=lambda v: "abc123",
        _dedupe_func_full_key=lambda code, locs: "",
        _dedupe_reserve=reserve,
        _dedupe_release=release,
        _np_alert_title=lambda *_a, **_k: "title",
        _np_meta=lambda **_k: {},
        _render_and_push_interrupt_audio=AsyncMock(side_effect=RuntimeError("push failed")),
        _schedule_cycle_refill=Mock(),
        _remove_shadowed_ern_state=AsyncMock(),
        alert_tracker=SimpleNamespace(add_or_update_async=AsyncMock(), mark_aired_async=AsyncMock()),
        discord=SimpleNamespace(alert_aired=Mock()),
        cfg=SimpleNamespace(
            policy=SimpleNamespace(toneout_product_types=()),
            cycle=SimpleNamespace(min_heightened_seconds=60),
        ),
    )
    formatter = SimpleNamespace(ipaws_script=Mock(return_value="script"))
    runtime = IpawsRuntime(host, cast(FormatterSubsystem, cast(object, formatter)))

    with pytest.raises(RuntimeError, match="push failed"):
        asyncio.run(runtime.air_full(ev))

    # Accepted before rendering; never claimed aired.
    assert host.alert_tracker.add_or_update_async.call_count == 1
    assert host.alert_tracker.add_or_update_async.call_args.args[0].audio_path is None
    assert host.alert_tracker.mark_aired_async.call_count == 0
    assert host.discord.alert_aired.call_count == 0
    # Dedupe released so a retry can air.
    assert asyncio.run(reserve(["IPAWSFULL:abc123"], ttl_seconds=60)) == (True, None)


@pytest.mark.parametrize("event_code", ["DMO", "RWT", "RMT"])
def test_ipaws_poller_emits_product_types_for_controller_policy(event_code: str) -> None:
    xml = textwrap.dedent(
        f"""
        <alerts xmlns="urn:oasis:names:tc:emergency:cap:1.2">
          <alert>
            <identifier>test-{event_code}</identifier>
            <sender>test@example.invalid</sender>
            <sent>2026-08-27T12:00:00-04:00</sent>
            <status>Actual</status>
            <msgType>Alert</msgType>
            <info>
              <language>en-US</language>
              <event>{event_code} test</event>
              <eventCode><valueName>SAME</valueName><value>{event_code}</value></eventCode>
              <senderName>Test Authority</senderName>
              <headline>{event_code} test alert</headline>
              <description>Controller policy decides whether this is aired.</description>
              <area>
                <areaDesc>Test area</areaDesc>
                <geocode><valueName>SAME</valueName><value>024033</value></geocode>
              </area>
            </info>
          </alert>
        </alerts>
        """
    ).strip()
    poller = IpawsCapPoller(
        out_queue=asyncio.Queue(),
        same_fips_allow=["024033"],
    )

    events = poller._parse_alerts(xml)

    assert [event.event_code for event in events] == [event_code]


def test_national_scope_bypasses_local_service_area_for_ipaws_and_ern() -> None:
    ipaws = IpawsCapPoller(
        out_queue=asyncio.Queue(),
        same_fips_allow=[],
    )
    ern = ErnGwesMonitor(
        out_queue=asyncio.Queue(),
        same_fips_allow=["024033"],
        url="https://example.invalid/stream",
    )

    assert ipaws._matches_service_area(["000000"], "NPT")
    assert ern._service_area_hit(["000000"], "NPT")
    assert not ipaws._matches_service_area(["000000"], "TOR")
    assert not ern._service_area_hit(["000000"], "TOR")


@pytest.mark.parametrize(
    ("event_code", "should_air"),
    [("EAN", True), ("EAT", True), ("NPT", True), ("TOR", False), ("RWT", False), ("RMT", False)],
)
def test_national_ipaws_event_bypasses_event_allowlist(event_code: str, should_air: bool) -> None:
    aired = []

    class _Runtime(IpawsRuntime):
        async def air_full(self, event: Any) -> None:
            aired.append(event)

    host = SimpleNamespace(
        ipaws_queue=asyncio.Queue(),
        cfg=SimpleNamespace(
            ipaws=SimpleNamespace(
                full_events=[],
                voice_events=[],
                dryrun=False,
            )
        ),
    )
    event = SimpleNamespace(
        event_code=event_code,
        event="National Periodic Test",
        message_type="Alert",
        identifier="npt-test",
        sender="IPAWS@fema.dhs.gov",
        sender_name_clean="FEMA",
        sender_name_raw="FEMA",
        same_fips=["000000"],
    )
    runtime = _Runtime(host, cast(FormatterSubsystem, object()))

    async def _run() -> None:
        task = asyncio.create_task(runtime.run())
        try:
            await host.ipaws_queue.put(event)
            await asyncio.sleep(0)
            assert aired == ([event] if should_air else [])
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(_run())
