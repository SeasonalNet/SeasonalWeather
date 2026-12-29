from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Protocol, cast, final

from ..alerts.active import ActiveAlert, AlertTracker
from ..database.alerts import AlertDeliveryRow, AlertStateRepository
from .audio_origination import AudioOriginator

log = logging.getLogger("seasonalweather")


class PushInterrupt(Protocol):
    async def __call__(
        self, path: Path, *, full: bool, meta: dict[str, str], before_push: Callable[[], bool]
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class AlertInterrupt:
    source: str
    key: str
    full: bool
    meta: dict[str, str]
    event_code: str = ""
    same_locations: tuple[str, ...] = ()
    dedupe_keys: tuple[str, ...] = ()
    dedupe_ttl: float | None = None


@final
class AlertDelivery:
    def __init__(
        self,
        repository: AlertStateRepository,
        tracker: AlertTracker,
        originator: AudioOriginator,
        push: PushInterrupt,
        policy_revision: Callable[[], str],
        on_output: Callable[[AlertDeliveryRow, ActiveAlert | None, str], None] | None = None,
    ) -> None:
        self.repository = repository
        self.tracker = tracker
        self.originator = originator
        self.push = push
        self.policy_revision = policy_revision
        self.on_output = on_output
        self.wake = asyncio.Event()

    async def accept_async(self, alert: ActiveAlert, interrupt: AlertInterrupt) -> bool:
        """Loop-side intent build with the tracker ledger check and persist offloaded."""
        delivery = self._intent(alert, interrupt)
        return self._notice(delivery, await self.tracker.accept_delivery_async(alert, delivery))

    async def accept_terminal_async(
        self, alert: ActiveAlert, interrupt: AlertInterrupt, *, track_ids: set[str]
    ) -> bool:
        """Loop-side intent build with the tracker ledger check and persist offloaded."""
        if interrupt.full:
            raise ValueError("terminal alerts may only use the voice plane")
        delivery = self._intent(alert, interrupt)
        delivery.payload["terminal_tracks"] = sorted(track_ids)
        delivery.payload["terminal_script"] = alert.script_text
        return self._notice(delivery, await self.tracker.accept_terminal_delivery_async(delivery, track_ids))

    def _intent(self, alert: ActiveAlert, interrupt: AlertInterrupt) -> AlertDeliveryRow:
        identity = f"{interrupt.source}:{interrupt.key}:{alert.id}"
        revision = hashlib.sha256(identity.encode()).hexdigest()
        return AlertDeliveryRow(
            revision,
            alert.id,
            alert.expires_dt().timestamp(),
            {
                "source": interrupt.source,
                "full": interrupt.full,
                "meta": interrupt.meta,
                "event_code": interrupt.event_code,
                "same_locations": list(interrupt.same_locations),
                "event": alert.event,
                "code": alert.code,
                "vtec": list(alert.vtec),
                "policy_revision": self.policy_revision(),
                "accepted_at": dt.datetime.now(dt.UTC).timestamp(),
                "dedupe_keys": list(interrupt.dedupe_keys),
                "dedupe_ttl": interrupt.dedupe_ttl,
            },
        )

    def _notice(self, delivery: AlertDeliveryRow, accepted: bool) -> bool:
        if accepted:
            log.info("Accepted alert delivery intent alert=%s revision=%s", delivery.alert_id, delivery.revision)
            self.wake.set()
        return accepted

    def _terminal_script(self, delivery: AlertDeliveryRow, raw_tracks: list[object]) -> str | None:
        tracks = [track for track in raw_tracks if isinstance(track, str)]
        if len(tracks) != len(raw_tracks):
            return None
        terminal_script = delivery.payload.get("terminal_script")
        if self.tracker.terminal_delivery_is_current(delivery, set(tracks)) and isinstance(terminal_script, str):
            return terminal_script
        return None

    def _script(self, delivery: AlertDeliveryRow) -> str | None:
        if delivery.expires_at <= dt.datetime.now(dt.UTC).timestamp():
            return None
        if delivery.payload["policy_revision"] != self.policy_revision():
            return None
        tracks_value: object = delivery.payload.get("terminal_tracks")
        if isinstance(tracks_value, list):
            return self._terminal_script(delivery, cast(list[object], tracks_value))
        if tracks_value is not None:
            return None
        alert = self.tracker.current_delivery(delivery)
        return alert.script_text if alert is not None else None

    async def run(self) -> None:
        while True:
            self.wake.clear()
            if await self.run_one():
                continue
            with suppress(TimeoutError):
                await asyncio.wait_for(self.wake.wait(), timeout=2)

    async def run_one(self) -> bool:
        now = dt.datetime.now(dt.UTC).timestamp()
        await asyncio.to_thread(self.repository.prune_deliveries, now)
        delivery = await asyncio.to_thread(self.repository.next_delivery, now)
        if delivery is None:
            return False
        script = self._script(delivery)
        if script is None:
            _ = await asyncio.to_thread(self.repository.transition_delivery, delivery.revision, "pending", "superseded")
            return True
        await self._deliver(delivery, script)
        return True

    def observe_output(self, revision: str, audio_path: str) -> ActiveAlert | None:
        alert = self.tracker.observe_delivery_output(revision, audio_path)
        confirmed = alert is not None
        if alert is None:
            confirmed = self.repository.transition_delivery(revision, "submitting", "on_air")
            if not confirmed:
                confirmed = self.repository.transition_delivery(revision, "submitted", "on_air")
        if confirmed and self.on_output is not None:
            delivery = self.repository.delivery_by_revision(revision)
            if delivery is not None:
                self.on_output(delivery, alert, audio_path)
        return alert

    async def _render(self, delivery: AlertDeliveryRow, script: str) -> Path:
        payload = delivery.payload
        deadline = dt.datetime.fromtimestamp(delivery.expires_at, dt.UTC)
        source_value: object = payload.get("source")
        if not isinstance(source_value, str):
            raise ValueError("delivery source is invalid")
        if payload.get("full") is True:
            event_code_value: object = payload.get("event_code")
            locations_value: object = payload.get("same_locations")
            if not isinstance(event_code_value, str) or not isinstance(locations_value, list):
                raise ValueError("full delivery targeting is invalid")
            raw_locations = cast(list[object], locations_value)
            locations = [location for location in raw_locations if isinstance(location, str)]
            if len(locations) != len(raw_locations):
                raise ValueError("full delivery targeting is invalid")
            return await self.originator.render_alert_audio(
                SimpleNamespace(product_type=event_code_value, wfo=source_value),
                script,
                same_locations=locations,
                delivery_revision=delivery.revision,
                delivery_deadline=deadline,
            )
        return await self.originator.render_voice_only_audio(
            script, prefix=source_value, delivery_revision=delivery.revision, delivery_deadline=deadline
        )

    async def _deliver(self, delivery: AlertDeliveryRow, script: str) -> None:
        revision = delivery.revision
        submitting = False

        def begin_submission() -> bool:
            nonlocal submitting
            if self._script(delivery) is not None:
                submitting = self.repository.transition_delivery(revision, "pending", "submitting")
            return submitting

        try:
            path = await self._render(delivery, script)
            payload_meta_value: object = delivery.payload.get("meta")
            if not isinstance(payload_meta_value, dict):
                raise ValueError("delivery metadata is invalid")
            meta: dict[str, str] = {}
            for key, value in cast(dict[object, object], payload_meta_value).items():
                if not isinstance(key, str) or not isinstance(value, str):
                    raise ValueError("delivery metadata is invalid")
                meta[key] = value
            meta.update({"sw_pub_id": revision, "sw_alert_revision": revision})
            submitted = await self.push(
                path, full=bool(delivery.payload["full"]), meta=meta, before_push=begin_submission
            )
        except Exception:
            if not submitting:
                _ = await asyncio.to_thread(
                    self.repository.transition_delivery,
                    revision,
                    "pending",
                    "pending",
                    retry_at=dt.datetime.now(dt.UTC).timestamp() + 15,
                )
            log.exception(
                "Alert delivery failed alert=%s revision=%s submission_started=%s",
                delivery.alert_id,
                revision,
                submitting,
            )
            return
        if not submitted:
            _ = await asyncio.to_thread(self.repository.transition_delivery, revision, "pending", "superseded")
            return
        _ = await asyncio.to_thread(self.repository.transition_delivery, revision, "submitting", "submitted")
        if self.tracker.current_delivery(delivery) is not None:
            await self.tracker.update_audio_path_async(delivery.alert_id, str(path))
        log.info("Alert audio submitted alert=%s revision=%s", delivery.alert_id, revision)
