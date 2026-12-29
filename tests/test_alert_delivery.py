from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from seasonalweather.alerts.active import ActiveAlert, AlertTracker
from seasonalweather.broadcast.alert_delivery import AlertDelivery, AlertInterrupt
from seasonalweather.database.alerts import AlertStateRepository
from seasonalweather.database.core import SeasonalDatabase


def _alert(script="Original", *, expired=False):
    now = dt.datetime.now(dt.UTC)
    return ActiveAlert(
        id="CAP:KLWX.SV.W.0123",
        source="CAP",
        event="Severe Thunderstorm Warning",
        code="SVR",
        vtec=["/O.NEW.KLWX.SV.W.0123.000000T0000Z-000000T0000Z/"],
        headline=script,
        script_text=script,
        audio_path=None,
        expires=(now + dt.timedelta(minutes=-1 if expired else 30)).isoformat(),
        issued=now.isoformat(),
        same_locs=["024031"],
    )


def _service(tmp_path, render, push, policy=lambda: "current", on_output=None):
    db = SeasonalDatabase(path=str(tmp_path / "state.sqlite"))
    tracker = AlertTracker(tmp_path / "unused.json", database=db)
    tracker.load()
    originator = Mock(render_alert_audio=render, render_voice_only_audio=render)
    return AlertDelivery(AlertStateRepository(db), tracker, originator, push, policy, on_output)


def _intent(key, *, full=True):
    return AlertInterrupt("cap", key, full, {}, event_code="SVR", same_locations=("024031",), dedupe_keys=(key,))


def _snapshot(service):
    return service.repository.load_active_alerts()[0]


def test_acceptance_and_pre_send_failure_recover_after_restart(tmp_path):
    push = AsyncMock()
    broken = AsyncMock(side_effect=TimeoutError("worker unavailable"))
    service = _service(tmp_path, broken, push)
    assert service.accept(_alert(), _intent("nws:new"))
    assert _snapshot(service)["audio_path"] is None
    assert _snapshot(service)["airing_count"] == 0
    broken.assert_not_awaited()

    restored = _service(tmp_path, broken, push)
    revision = _snapshot(restored)["delivery_revision"]
    now = dt.datetime.now(dt.UTC).timestamp()
    assert "nws:new" in restored.repository.recent_delivery_keys(now, 60)
    assert not restored.accept(_alert(), _intent("nws:new"))
    assert asyncio.run(restored.run_one())
    push.assert_not_awaited()
    assert not asyncio.run(restored.run_one())
    assert restored.repository.transition_delivery(revision, "pending", "pending")

    async def submit(_path, *, full, meta, before_push):
        assert full and meta["sw_pub_id"] == revision
        return before_push()

    render = AsyncMock(return_value=tmp_path / "committed.wav")
    recovered = _service(tmp_path, render, submit)
    assert asyncio.run(recovered.run_one())
    render.assert_awaited_once()
    assert _snapshot(recovered)["airing_count"] == 0
    assert not asyncio.run(recovered.run_one())
    assert recovered.observe_output(revision, str(tmp_path / "committed.wav")) is not None
    assert recovered.observe_output(revision, str(tmp_path / "committed.wav")) is None
    assert _snapshot(recovered)["airing_count"] == 1


@pytest.mark.parametrize("change", ["update", "cancel", "policy"])
def test_fence_discards_result_after_lifecycle_or_policy_changes(tmp_path, change):
    async def scenario():
        entered, resume = asyncio.Event(), asyncio.Event()
        policy = "current"

        async def render(*_args, **_kwargs):
            entered.set()
            await resume.wait()
            return Path("late.wav")

        submitted = []

        async def push(_path, *, full, meta, before_push):
            if not before_push():
                return False
            submitted.append((full, meta))
            return True

        service = _service(tmp_path, render, push, lambda: policy)
        alert = _alert()
        assert service.accept(alert, _intent("initial"))
        pending = asyncio.create_task(service.run_one())
        await entered.wait()
        if change == "update":
            assert service.accept(_alert("Correction"), _intent("correction", full=False))
        elif change == "cancel":
            assert service.accept_terminal(
                _alert("Cancellation", expired=True), _intent("cancel", full=False), track_ids={"KLWX.SV.W.0123"}
            )
        else:
            policy = "changed"
        resume.set()
        assert await pending
        assert submitted == []
        if change == "cancel":
            assert service.repository.load_active_alerts() == []
            assert not await service.run_one()
        else:
            assert _snapshot(service)["audio_path"] is None
            assert _snapshot(service)["script_text"] == ("Correction" if change == "update" else "Original")

    asyncio.run(scenario())


def test_malformed_durable_delivery_payload_fails_closed(tmp_path):
    service = _service(tmp_path, AsyncMock(), AsyncMock())
    assert service.accept(_alert(), _intent("nws:new"))
    revision = _snapshot(service)["delivery_revision"]
    with service.repository.db.transaction() as conn:
        _ = conn.execute(
            "UPDATE alert_delivery_intents SET payload_json = ? WHERE revision = ?", ("{invalid", revision)
        )
    assert service.repository.delivery_by_revision(revision) is None


def test_output_callback_runs_once_after_positive_player_evidence(tmp_path):
    outputs = []

    async def submit(_path, *, full, meta, before_push):
        assert before_push()
        return True

    service = _service(
        tmp_path, AsyncMock(return_value=Path("committed.wav")), submit, on_output=lambda *args: outputs.append(args)
    )
    assert service.accept(_alert(), _intent("nws:new"))
    assert asyncio.run(service.run_one())
    revision = _snapshot(service)["delivery_revision"]
    assert service.observe_output(revision, "committed.wav") is not None
    assert service.observe_output(revision, "committed.wav") is None
    assert len(outputs) == 1
    assert outputs[0][0].revision == revision
    assert outputs[0][2] == "committed.wav"


def test_lost_player_reply_does_not_replay_on_restart(tmp_path):
    async def lost_reply(_path, *, full, meta, before_push):
        assert full and meta["sw_pub_id"]
        assert before_push()
        raise ConnectionResetError("reply lost after submission")

    render = AsyncMock(return_value=tmp_path / "committed.wav")
    service = _service(tmp_path, render, lost_reply)
    assert service.accept(_alert(), _intent("nws:new"))
    assert asyncio.run(service.run_one())

    push = AsyncMock()
    restored = _service(tmp_path, render, push)
    assert not asyncio.run(restored.run_one())
    push.assert_not_awaited()
    snapshot = _snapshot(restored)
    assert snapshot["airing_count"] == 0
    assert restored.observe_output(snapshot["delivery_revision"], str(tmp_path / "committed.wav")) is not None
    assert _snapshot(restored)["airing_count"] == 1
