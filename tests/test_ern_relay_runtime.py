import asyncio
import datetime as dt
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from seasonalweather.broadcast.ern_relay_runtime import ErnRelayRuntime
from seasonalweather.broadcast.formatters import FormatterSubsystem
from seasonalweather.main import Orchestrator


class _EventQueue:
    def __init__(self, events):
        self.events = iter(events)

    async def get(self):
        try:
            return next(self.events)
        except StopIteration:
            raise asyncio.CancelledError from None


def _event(code: str, sequence: int):
    return SimpleNamespace(
        kind="header",
        org="W",
        event=code,
        sender="ALPINE",
        confidence=0.95,
        locations=["048001"],
        text=f"event {sequence}",
        jjjhhmm=f"12300{sequence:02d}",
        tttt="1200",
    )


def _host(events):
    host = SimpleNamespace()
    host.cfg = SimpleNamespace(
        ern=SimpleNamespace(
            dryrun=False,
            relay=SimpleNamespace(enabled=True, events=["WSW", "BZW"], min_confidence=0.0, senders=[]),
        ),
        ipaws=SimpleNamespace(ern_dedup_ttl_seconds=360),
        policy=SimpleNamespace(toneout_product_types=()),
    )
    host.ern_queue = _EventQueue(events)
    host._tz = dt.UTC
    host.target_resolver = SimpleNamespace(
        _filter_same_locations_to_service_area=lambda locations, **_kwargs: locations,
        _sf_area_text_from_same_codes=AsyncMock(return_value=""),
    )
    host._dedupe_func_full_key = lambda code, locations: f"{code}:{','.join(locations)}"
    host._sha1_12 = lambda value: str(abs(hash(value)))[:12]
    reserved = set()
    reservation_ttls = []

    async def reserve(keys, *, ttl_seconds):
        reservation_ttls.append(ttl_seconds)
        if any(key in reserved for key in keys):
            return False, "duplicate"
        reserved.update(keys)
        return True, None

    async def release(keys):
        reserved.difference_update(keys)

    host._dedupe_reserve = reserve
    host._dedupe_release = release
    host.reservation_ttls = reservation_ttls
    host._np_alert_title = lambda *_args, **_kwargs: "title"
    host._np_meta = lambda **_kwargs: {}
    host._render_and_push_interrupt_audio = AsyncMock(return_value="relay.wav")
    host._alert_expires_from_ern = lambda _event: dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5)
    host._schedule_cycle_refill = Mock()
    host.alert_tracker = SimpleNamespace(
        has_recent_authoritative_match=Mock(return_value=False),
        add_or_update_async=AsyncMock(),
        mark_aired_async=AsyncMock(),
        update_audio_path_async=AsyncMock(),
    )
    host.discord = SimpleNamespace(alert_aired=Mock())
    host.last_product_desc = ""
    host.ern_last_tone_at = None
    return host


def test_distinct_ern_alerts_are_not_suppressed_by_global_cooldown():
    host = _host([_event("WSW", 1), _event("BZW", 2)])
    formatter = SimpleNamespace(ern_relay_script=Mock(return_value="script"))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ErnRelayRuntime(host, cast(FormatterSubsystem, cast(object, formatter))).run())

    assert host._render_and_push_interrupt_audio.await_count == 2
    assert host.reservation_ttls == [360, 360]
    assert host.last_product_desc == "ERN BZW"


def test_distinct_same_code_and_area_headers_are_not_suppressed():
    host = _host([_event("WSW", 1), _event("WSW", 2)])
    formatter = SimpleNamespace(ern_relay_script=Mock(return_value="script"))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ErnRelayRuntime(host, cast(FormatterSubsystem, cast(object, formatter))).run())

    assert host._render_and_push_interrupt_audio.await_count == 2
    assert host.reservation_ttls == [360, 360]


def test_identical_ern_repeat_remains_suppressed_by_dedupe():
    host = _host([_event("WSW", 1), _event("WSW", 1)])
    formatter = SimpleNamespace(ern_relay_script=Mock(return_value="script"))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ErnRelayRuntime(host, cast(FormatterSubsystem, cast(object, formatter))).run())

    assert host._render_and_push_interrupt_audio.await_count == 1


def test_failed_render_releases_ern_reservation_and_keeps_acceptance():
    event = _event("WSW", 1)
    host = _host([event])
    host._render_and_push_interrupt_audio.side_effect = [RuntimeError("render failed"), "relay.wav"]
    formatter = SimpleNamespace(ern_relay_script=Mock(return_value="script"))
    runtime = ErnRelayRuntime(host, cast(FormatterSubsystem, cast(object, formatter)))

    # Acceptance is persisted before rendering, so the failure is logged
    # (not raised) and the loop moves on; airing is never claimed.
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runtime.run())

    assert host.alert_tracker.add_or_update_async.call_count == 1
    assert host.alert_tracker.mark_aired_async.call_count == 0
    assert host.discord.alert_aired.call_count == 0

    # Dedupe was released, so the same event can air on retry.
    host.ern_queue = _EventQueue([event])
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runtime.run())

    assert host._render_and_push_interrupt_audio.await_count == 2
    assert host.alert_tracker.mark_aired_async.call_count == 1
    assert host.discord.alert_aired.call_count == 1


def test_dedupe_reservations_keep_their_source_specific_ttl():
    orchestrator = object.__new__(Orchestrator)
    orchestrator._tz = ZoneInfo("UTC")
    orchestrator._dedupe_ttl_seconds = 900
    orchestrator._dedupe_lock = asyncio.Lock()
    now = dt.datetime.now(dt.UTC)
    orchestrator._recent_air_keys = {
        "expired": (now - dt.timedelta(seconds=400), 360),
        "retained": (now - dt.timedelta(seconds=400), 600),
    }

    async def check_reservations():
        assert await orchestrator._dedupe_reserve(["expired"], ttl_seconds=360) == (True, "")
        assert await orchestrator._dedupe_reserve(["retained"], ttl_seconds=360) == (False, "retained")
        assert await orchestrator._dedupe_reserve(["new"], ttl_seconds=360) == (True, "")

    asyncio.run(check_reservations())
    assert orchestrator._recent_air_keys["new"][1] == 360


def test_recent_authoritative_match_suppresses_late_ern_echo():
    host = _host([_event("WSW", 1)])
    host.alert_tracker.has_recent_authoritative_match.return_value = True
    formatter = SimpleNamespace(ern_relay_script=Mock(return_value="script"))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ErnRelayRuntime(host, cast(FormatterSubsystem, cast(object, formatter))).run())

    host.alert_tracker.has_recent_authoritative_match.assert_called_once_with(
        code="WSW",
        same_locs=["048001"],
        now=host.alert_tracker.has_recent_authoritative_match.call_args.kwargs["now"],
        within_seconds=360,
    )
    assert host._render_and_push_interrupt_audio.await_count == 0
