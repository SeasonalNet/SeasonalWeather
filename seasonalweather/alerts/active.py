"""
active_alerts.py — persistent active-alert registry for the broadcast cycle.

All alert-like audio that should remain in cycle rotation is registered here
while active: CAP, NWWS-OI, IPAWS, ERN relay, and allowed PNS cycle-only
statements.

The SQLite active_alerts tables are authoritative.  Legacy JSON sidecar
compatibility was removed so active state cannot diverge from the database.

Cycle order is operational-priority driven, not arrival-order driven:
warnings/emergencies before watches, watches before advisories, advisories
before statements, then low-priority service/PNS statements.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
from collections.abc import Callable, Collection
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from ..database.alerts import AlertDeliveryRow, AlertStateRepository
from ..database.core import SeasonalDatabase
from ..diagnostics.bindings import FOUNDATION_CODES

log = logging.getLogger("seasonalweather.active_alerts")


def _parse_iso_dt(value: str | None) -> dt.datetime:
    s = (value or "").strip()
    if not s:
        return dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        out = dt.datetime.fromisoformat(s)
        if out.tzinfo is None:
            out = out.replace(tzinfo=dt.UTC)
        return out.astimezone(dt.UTC)
    except Exception:
        return dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


# VTEC track-id parser: OFFICE.PHEN.SIG.ETN
_VTEC_TRACK_RE = re.compile(
    r"/[A-Z]\.(?:[A-Z]{3})\."
    r"(?P<office>[A-Z]{4})\."
    r"(?P<phen>[A-Z0-9]{2})\."
    r"(?P<sig>[A-Z])\."
    r"(?P<etn>\d{4})\.",
)


def _vtec_track_id(vtec_str: str) -> str | None:
    """Extract 'OFFICE.PHEN.SIG.ETN' from a raw VTEC string, or None."""
    s = "".join(vtec_str.split()).strip()
    m = _VTEC_TRACK_RE.search(s)
    if not m:
        return None
    return f"{m.group('office')}.{m.group('phen')}.{m.group('sig')}.{m.group('etn')}"


_SOURCE_RANK: dict[str, int] = {
    "IPAWS": 0,
    "CAP": 1,
    "NWWS": 1,
    "ERN": 4,
    "PNS_CYCLE": 8,
}

_CRITICAL_CODES: frozenset[str] = frozenset(
    {
        "EAN",
        "EVI",
        "CEM",
        "LAE",
        "CDW",
        "NUW",
        "RHW",
        "LEW",
        "TOE",
        "TOR",
        "FFW",
        "SVR",
        "SMW",
        "EWW",
    }
)
_WATCH_CODES: frozenset[str] = frozenset({"TOA", "SVA", "FFA", "HUA", "WSA", "TRA"})
_ADVISORY_CODES: frozenset[str] = frozenset(
    {
        "ADR",
        "CAE",
        "CFW",
        "CFA",
        "EWW",
        "FAW",
        "FLW",
        "FLS",
        "HLS",
        "SPS",
        "SVS",
        "MWS",
        "NPW",
        "WSW",
    }
)


def _vtec_significance_rank(alert: ActiveAlert) -> int | None:
    """Return a severity bucket from VTEC significance when present."""
    best: int | None = None
    for tid in alert.vtec_track_ids():
        parts = tid.split(".")
        if len(parts) != 4:
            continue
        sig = parts[2].upper()
        if sig == "W":
            rank = 0
        elif sig == "A":
            rank = 10
        elif sig == "Y":
            rank = 20
        elif sig == "S":
            rank = 30
        else:
            rank = 40
        best = rank if best is None else min(best, rank)
    return best


def alert_priority_sort_key(alert: ActiveAlert) -> tuple[int, int, dt.datetime, str]:
    """
    Sort key for on-air active-alert rotation.

    Lower buckets are more important.  Chronology is only a tie-breaker inside
    the same operational class; it must never cause a statement to outrank a
    watch or a watch to outrank a warning.
    """
    vtec_rank = _vtec_significance_rank(alert)
    code = (alert.code or "").strip().upper()
    event = (alert.event or alert.headline or "").strip().lower()
    source = (alert.source or "").strip().upper()

    if source == "PNS_CYCLE":
        severity = 60
    elif vtec_rank is not None:
        severity = vtec_rank
    elif code in _CRITICAL_CODES or "emergency" in event or "warning" in event:
        severity = 0
    elif code in _WATCH_CODES or "watch" in event:
        severity = 10
    elif code in _ADVISORY_CODES or "advisory" in event:
        severity = 20
    elif "statement" in event or source == "ERN":
        severity = 30
    else:
        severity = 40

    source_rank = _SOURCE_RANK.get(source, 5)
    first_seen = _parse_iso_dt(alert.first_aired or alert.issued)
    return (severity, source_rank, first_seen, alert.id)


@dataclass
class ActiveAlert:
    # ---- Identity ----
    id: str
    """
    Stable key for this alert slot.
    Prefer VTEC-derived: "CAP:KLWX.TO.A.0045" or "NWWS:KLWX.TO.A.0045".
    Falls back to CAP alert urn or sha1.
    """
    source: str  # "CAP" | "NWWS" | "ERN" | "PNS_CYCLE"
    event: str  # "Tornado Watch", "Severe Thunderstorm Warning", ...
    code: str  # SAME code: "TOA", "SVR", "TOR", ...

    # ---- VTEC ----
    vtec: list[str]  # raw VTEC strings  (may be empty for ERN/PNS)

    # ---- Content ----
    headline: str
    script_text: str  # TTS script that was (or will be) broadcast
    audio_path: str | None  # rendered WAV path on disk (may be stale after restart)

    # ---- Timing ----
    expires: str  # ISO-8601 UTC  (e.g. "2026-03-12T00:00:00+00:00")
    issued: str  # ISO-8601 issued time

    # ---- Targeting ----
    same_locs: list[str]  # in-area FIPS codes used at time of origination

    # ---- Flags ----
    cycle_only: bool = False
    """
    True → voice segment in cycle only; no SAME tones, no 1050 Hz.
    Used for: PNS SEVERE WEATHER SAFETY RULES, advisory-level CAP voice, etc.
    """

    # ---- Watch metadata ----
    watch_number: int | None = None
    """ETN (watch number) from VTEC, populated for TOA/SVA events."""

    # ---- Bookkeeping ----
    first_aired: str | None = None
    last_aired: str | None = None
    airing_count: int = 0
    created_at: str | None = None
    delivery_revision: str | None = None

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def expires_dt(self) -> dt.datetime:
        s = (self.expires or "").strip()
        if not s:
            return dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            return dt.datetime.fromisoformat(s)
        except Exception:
            return dt.datetime(1970, 1, 1, tzinfo=dt.UTC)

    def is_expired(self, now: dt.datetime | None = None) -> bool:
        now = now or dt.datetime.now(dt.UTC)
        try:
            return now >= self.expires_dt()
        except Exception:
            return False

    def audio_exists(self) -> bool:
        if not self.audio_path:
            return False
        try:
            return Path(self.audio_path).exists()
        except Exception:
            return False

    def vtec_track_ids(self) -> list[str]:
        """Return all track IDs present in this alert's VTEC list."""
        out: list[str] = []
        for v in self.vtec or []:
            t = _vtec_track_id(v)
            if t:
                out.append(t)
        return out


class AlertTracker:
    """
    Registry of currently active alerts for the broadcast cycle.

    Persists to the configured SQLite alert-state repository — service
    restarts do not lose active watches or warnings from the on-air rotation.

    All callers run in the same asyncio event loop so no extra asyncio.Lock
    is required (Python GIL + single-threaded asyncio protect the dict).
    """

    def __init__(
        self,
        state_path: str | Path,
        database: SeasonalDatabase | None = None,
        diagnostic_sink: object | None = None,
    ) -> None:
        self._path = Path(state_path)
        self._alerts: dict[str, ActiveAlert] = {}
        self._db = database
        self._repo = AlertStateRepository(database) if database is not None else None
        self._diagnostic_sink: object | None = diagnostic_sink
        self._on_change: Callable[[str], None] | None = None
        self._warned_no_repo = False

    def set_change_callback(self, callback: Callable[[str], None] | None) -> None:
        """Install a synchronous best-effort callback for tracker mutations."""
        self._on_change = callback

    def _emit_change(self, reason: str) -> None:
        if self._on_change is None:
            return
        try:
            self._on_change(reason)
        except Exception:
            log.debug("AlertTracker: change callback failed reason=%s", reason, exc_info=True)

    @staticmethod
    def _loc_set(values: list[str] | None) -> set[str]:
        return {str(v).strip() for v in (values or []) if str(v).strip()}

    def _remove_shadowed_ern_relays_for(self, alert: ActiveAlert) -> int:
        """
        Drop ERN relay entries once an authoritative CAP/NWWS/IPAWS entry fully
        covers the same SAME-code/location set.
        """
        source = (alert.source or "").strip().upper()
        if source == "ERN":
            return 0
        code = (alert.code or "").strip().upper()
        authoritative_locs = self._loc_set(alert.same_locs)
        if not code or not authoritative_locs:
            return 0

        removed = 0
        for aid, existing in list(self._alerts.items()):
            if (existing.source or "").strip().upper() != "ERN":
                continue
            if (existing.code or "").strip().upper() != code:
                continue
            relay_locs = self._loc_set(existing.same_locs)
            if relay_locs and relay_locs.issubset(authoritative_locs):
                self._alerts.pop(aid, None)
                removed += 1
                log.info(
                    "AlertTracker: removed shadowed ERN relay id=%s code=%s authoritative=%s",
                    aid,
                    code,
                    alert.id,
                )
        return removed

    async def remove_matching_source_async(
        self,
        *,
        source: str,
        code: str | None = None,
        same_locs: list[str] | None = None,
        reason: str = "",
    ) -> int:
        """Remove active alerts from one source matching code and SAME coverage.

        Memory mutation stays on-loop; the SQLite replace is offloaded.
        """
        source_u = (source or "").strip().upper()
        code_u = (code or "").strip().upper()
        wanted_locs = self._loc_set(same_locs)
        removed = 0
        for aid, existing in list(self._alerts.items()):
            if (existing.source or "").strip().upper() != source_u:
                continue
            if code_u and (existing.code or "").strip().upper() != code_u:
                continue
            existing_locs = self._loc_set(existing.same_locs)
            if (
                wanted_locs
                and existing_locs
                and not existing_locs.issubset(wanted_locs)
                and not wanted_locs.issubset(existing_locs)
            ):
                continue
            self._alerts.pop(aid, None)
            removed += 1
            log.info(
                "AlertTracker: removed source=%s id=%s code=%s reason=%s",
                source_u,
                aid,
                existing.code,
                reason,
            )
        if removed:
            await self._persist_async()
            self._emit_change(f"remove-matching:{source_u}:{reason}")
        return removed

    # ------------------------------------------------------------------ #
    #  Mutation                                                            #
    # ------------------------------------------------------------------ #

    def _preserve_chronology(self, prev: ActiveAlert, alert: ActiveAlert) -> None:
        # Preserve original chronology so updates do not jump the queue.
        alert.created_at = prev.created_at or alert.created_at
        alert.issued = prev.issued or alert.issued
        alert.first_aired = prev.first_aired or alert.first_aired
        alert.last_aired = prev.last_aired or alert.last_aired
        alert.airing_count = max(int(prev.airing_count or 0), int(alert.airing_count or 0))
        if alert.watch_number is None:
            alert.watch_number = prev.watch_number

    async def add_or_update_async(self, alert: ActiveAlert, *, delivery: AlertDeliveryRow | None = None) -> None:
        """Loop-side admission with the SQLite replace offloaded off the event loop."""
        previous = self._admit(alert, delivery)
        try:
            await self._persist_async(delivery=delivery)
        except Exception:
            if previous is not None:
                self._alerts = previous
            raise
        self._emit_change(f"add-or-update:{alert.source}:{alert.id}")

    def _admit(self, alert: ActiveAlert, delivery: AlertDeliveryRow | None) -> dict[str, ActiveAlert] | None:
        """Mutate loop-owned memory only; returns the rollback snapshot when delivery is set."""
        prev = self._alerts.get(alert.id)
        if prev is not None:
            self._preserve_chronology(prev, alert)
        alert.created_at = alert.created_at or dt.datetime.now(dt.UTC).isoformat()
        previous = self._alerts.copy() if delivery is not None else None
        self._remove_shadowed_ern_relays_for(alert)
        self._alerts[alert.id] = alert
        return previous

    async def accept_delivery_async(self, alert: ActiveAlert, delivery: AlertDeliveryRow) -> bool:
        """Async-boundary acceptance with the ledger check and SQLite replace offloaded."""
        if self._repo is None or alert.is_expired():
            return False
        if await asyncio.to_thread(self._repo.has_delivery, delivery.revision):
            return False
        await self.add_or_update_async(
            replace(alert, audio_path=None, delivery_revision=delivery.revision), delivery=delivery
        )
        return True

    async def accept_terminal_delivery_async(self, delivery: AlertDeliveryRow, track_ids: set[str]) -> bool:
        """Async-boundary terminal acceptance with the ledger check and SQLite replace offloaded."""
        if self._repo is None:
            return False
        if await asyncio.to_thread(self._repo.has_delivery, delivery.revision):
            return False
        previous = self._alerts
        self._alerts = {
            key: alert
            for key, alert in previous.items()
            if not (track_ids.intersection(alert.vtec_track_ids()) or key == delivery.alert_id)
        }
        try:
            await self._persist_async(delivery=delivery)
        except Exception:
            self._alerts = previous
            raise
        self._emit_change(f"terminal-delivery:{delivery.alert_id}")
        return True

    def terminal_delivery_is_current(self, delivery: AlertDeliveryRow, track_ids: set[str]) -> bool:
        return not any(
            track_ids.intersection(alert.vtec_track_ids()) or alert.id == delivery.alert_id
            for alert in self.get_active()
        )

    def current_delivery(self, delivery: AlertDeliveryRow) -> ActiveAlert | None:
        alert = self._alerts.get(delivery.alert_id)
        if alert is not None and alert.delivery_revision == delivery.revision and not alert.is_expired():
            return alert
        return None

    async def remove_async(self, alert_id: str) -> bool:
        """Async-boundary remove with the SQLite replace offloaded."""
        existed = alert_id in self._alerts
        if existed:
            self._alerts.pop(alert_id)
            await self._persist_async()
            self._emit_change(f"remove:{alert_id}")
        return existed

    async def mark_aired_async(self, alert_id: str) -> None:
        """Async-boundary aired bookkeeping with the SQLite replace offloaded."""
        a = self._alerts.get(alert_id)
        if not a:
            return
        now_iso = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()
        if a.first_aired is None:
            a.first_aired = now_iso
        a.last_aired = now_iso
        a.airing_count += 1
        await self._persist_async()

    def observe_delivery_output(self, revision: str, audio_path: str) -> ActiveAlert | None:
        alert = next((item for item in self._alerts.values() if item.delivery_revision == revision), None)
        if alert is None or alert.is_expired():
            return None
        now = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()
        aired = replace(
            alert,
            first_aired=alert.first_aired or now,
            last_aired=now,
            airing_count=alert.airing_count + 1,
            audio_path=audio_path or alert.audio_path,
        )
        self._alerts[alert.id] = aired
        try:
            if self._persist(aired_revision=revision):
                self._emit_change(f"output:{alert.id}")
                return aired
        except Exception:
            self._alerts[alert.id] = alert
            raise
        self._alerts[alert.id] = alert
        return None

    async def update_audio_path_async(self, alert_id: str, audio_path: str) -> None:
        """Async-boundary audio-path update with the SQLite replace offloaded."""
        a = self._alerts.get(alert_id)
        if a:
            a.audio_path = audio_path
            await self._persist_async()
            self._emit_change(f"update-audio:{alert_id}")

    async def update_script_async(self, alert_id: str, script_text: str) -> None:
        """Async-boundary script update with the SQLite replace offloaded."""
        a = self._alerts.get(alert_id)
        if a:
            a.script_text = script_text
            a.audio_path = None
            a.delivery_revision = None
            await self._persist_async()
            self._emit_change(f"update-script:{alert_id}")

    # ------------------------------------------------------------------ #
    #  Queries                                                             #
    # ------------------------------------------------------------------ #

    def get_active(self, now: dt.datetime | None = None) -> list[ActiveAlert]:
        """Return non-expired alerts sorted by operational priority."""
        now = now or dt.datetime.now(dt.UTC)
        active = [a for a in self._alerts.values() if not a.is_expired(now)]
        active.sort(key=alert_priority_sort_key)
        return active

    def get_cycle_alerts(self, now: dt.datetime | None = None) -> list[ActiveAlert]:
        """All active alerts (for cycle segment injection)."""
        return self.get_active(now)

    def has_active(self, now: dt.datetime | None = None) -> bool:
        return bool(self.get_active(now))

    def has_recent_authoritative_match(
        self,
        *,
        code: str,
        same_locs: list[str],
        now: dt.datetime,
        within_seconds: int,
    ) -> bool:
        """Match a recent authoritative alert that covers this ERN SAME relay."""
        event_code = code.strip().upper()
        relay_locs = self._loc_set(same_locs)
        if not event_code or not relay_locs or within_seconds <= 0:
            return False
        now_utc = now.astimezone(dt.UTC) if now.tzinfo is not None else now.replace(tzinfo=dt.UTC)
        return any(
            self._recent_alert_matches(alert, event_code, relay_locs, now_utc, within_seconds)
            for alert in self.get_active(now_utc)
        )

    def _recent_alert_matches(
        self,
        alert: ActiveAlert,
        event_code: str,
        relay_locs: set[str],
        now_utc: dt.datetime,
        within_seconds: int,
    ) -> bool:
        if (alert.source or "").strip().upper() not in {"CAP", "NWWS", "IPAWS"}:
            return False
        if (alert.code or "").strip().upper() != event_code:
            return False
        if not relay_locs.issubset(self._loc_set(alert.same_locs)):
            return False
        return any(
            timestamp and 0 <= (now_utc - _parse_iso_dt(timestamp)).total_seconds() <= within_seconds
            for timestamp in (alert.created_at, alert.first_aired)
        )

    def is_known(self, alert_id: str) -> bool:
        return alert_id in self._alerts

    def find_by_vtec_track(self, track_id: str) -> ActiveAlert | None:
        """Find first alert whose VTEC list contains the given track id."""
        for a in self._alerts.values():
            if track_id in a.vtec_track_ids():
                return a
        return None

    # ------------------------------------------------------------------ #
    #  Housekeeping                                                        #
    # ------------------------------------------------------------------ #

    def expired_ids(self, now: dt.datetime | None = None) -> list[str]:
        now = now or dt.datetime.now(dt.UTC)
        return [aid for aid, alert in self._alerts.items() if alert.is_expired(now)]

    def purge_expired(
        self,
        now: dt.datetime | None = None,
        *,
        alert_ids: Collection[str] | None = None,
    ) -> int:
        now = now or dt.datetime.now(dt.UTC)
        allowed = set(alert_ids) if alert_ids is not None else None
        dead = [aid for aid, a in self._alerts.items() if a.is_expired(now) and (allowed is None or aid in allowed)]
        for aid in dead:
            self._alerts.pop(aid)
        if dead:
            self._persist()
            self._emit_change(f"purge-expired:{len(dead)}")
        return len(dead)

    async def purge_expired_async(
        self,
        now: dt.datetime | None = None,
        *,
        alert_ids: Collection[str] | None = None,
    ) -> int:
        """Async-boundary expiry purge with the SQLite replace offloaded."""
        now = now or dt.datetime.now(dt.UTC)
        allowed = set(alert_ids) if alert_ids is not None else None
        dead = [aid for aid, a in self._alerts.items() if a.is_expired(now) and (allowed is None or aid in allowed)]
        for aid in dead:
            self._alerts.pop(aid)
        if dead:
            await self._persist_async()
            self._emit_change(f"purge-expired:{len(dead)}")
        return len(dead)

    async def remove_by_vtec_tracks_async(self, track_ids: set[str], reason: str = "") -> int:
        """Async-boundary VTEC-track removal with the SQLite replace offloaded."""
        removed = 0
        for aid in list(self._alerts.keys()):
            a = self._alerts.get(aid)
            if not a:
                continue
            for tid in a.vtec_track_ids():
                if tid in track_ids:
                    self._alerts.pop(aid, None)
                    removed += 1
                    log.info(
                        "AlertTracker: removed id=%s event=%s track=%s reason=%s",
                        aid,
                        a.event,
                        tid,
                        reason,
                    )
                    break
        if removed:
            await self._persist_async()
            self._emit_change(f"remove-by-vtec:{reason}")
        return removed

    # ------------------------------------------------------------------ #
    #  Persistence                                                         #
    # ------------------------------------------------------------------ #

    def load(self) -> int:
        """Load state from SQLite when the database is enabled."""
        self._alerts = {}
        if self._repo is None:
            log.warning("AlertTracker: SQLite repository unavailable; active-alert state is memory-only")
            return 0
        try:
            rows = self._repo.load_active_alerts()
            for raw in rows:
                self._alerts[str(raw["id"])] = ActiveAlert(**raw)
            if self._alerts:
                log.info("AlertTracker: loaded %d entries from SQLite", len(self._alerts))
            return len(self._alerts)
        except Exception as exc:
            log.exception("AlertTracker: SQLite load failed")
            self._diagnose(exc)
            return 0

    async def load_async(self) -> int:
        """Async-boundary load with the SQLite read offloaded; construction stays on-loop."""
        self._alerts = {}
        if self._repo is None:
            log.warning("AlertTracker: SQLite repository unavailable; active-alert state is memory-only")
            return 0
        try:
            rows = await asyncio.to_thread(self._repo.load_active_alerts)
            for raw in rows:
                self._alerts[str(raw["id"])] = ActiveAlert(**raw)
            if self._alerts:
                log.info("AlertTracker: loaded %d entries from SQLite", len(self._alerts))
            return len(self._alerts)
        except Exception as exc:
            log.exception("AlertTracker: SQLite load failed")
            self._diagnose(exc)
            return 0

    def _persist(self, *, delivery: AlertDeliveryRow | None = None, aired_revision: str | None = None) -> bool:
        if self._repo is None:
            if not self._warned_no_repo:
                log.warning("AlertTracker: SQLite repository unavailable; legacy JSON fallback is disabled")
                self._warned_no_repo = True
            return False
        try:
            payload, tracks = self._persist_payload()
            return self._repo.replace_active_alerts(
                payload,
                delivery=delivery,
                active_tracks=tracks,
                aired_revision=aired_revision,
            )
        except Exception as exc:
            log.exception("AlertTracker: SQLite persist failed; legacy JSON fallback is disabled")
            self._diagnose(exc)
            if delivery is not None or aired_revision is not None:
                raise
            return False

    async def _persist_async(
        self, *, delivery: AlertDeliveryRow | None = None, aired_revision: str | None = None
    ) -> bool:
        """Build the snapshot on-loop, then offload the SQLite replace off the event loop.

        Payload construction stays on the loop so a snapshot always reflects
        loop-owned memory at admission time; only the repository write runs in
        the worker thread. Error semantics mirror ``_persist``.
        """
        if self._repo is None:
            if not self._warned_no_repo:
                log.warning("AlertTracker: SQLite repository unavailable; legacy JSON fallback is disabled")
                self._warned_no_repo = True
            return False
        payload, tracks = self._persist_payload()
        try:
            return await asyncio.to_thread(
                self._repo.replace_active_alerts,
                payload,
                delivery=delivery,
                active_tracks=tracks,
                aired_revision=aired_revision,
            )
        except Exception as exc:
            log.exception("AlertTracker: SQLite persist failed; legacy JSON fallback is disabled")
            self._diagnose(exc)
            if delivery is not None or aired_revision is not None:
                raise
            return False

    def _persist_payload(self) -> tuple[list[dict[str, object]], list[str]]:
        """Materialize the full-snapshot payload and VTEC tracks on the loop."""
        now_iso = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()
        payload = []
        for alert in self._alerts.values():
            raw = asdict(alert)
            raw["created_at"] = alert.created_at or now_iso
            raw["updated_at"] = now_iso
            payload.append(raw)
        tracks = [track for alert in self._alerts.values() for track in alert.vtec_track_ids()]
        return payload, tracks

    def _diagnose(self, exception: BaseException) -> None:
        sink = self._diagnostic_sink
        emit = getattr(sink, "emit", None)
        if not callable(emit):
            return
        try:
            _ = emit(
                FOUNDATION_CODES["database.operation_failed"],
                component="alert-tracker",
                message="Active-alert state persistence failed at the SQLite authority boundary.",
                operational_effect="Active-alert continuity across restart or subsequent cycle updates may be degraded.",
                recovery_action="Inspect the bounded database failure and reconcile active-alert state before relying on restart recovery.",
                exception=exception,
                source_id="alert-tracker",
            )
        except Exception:
            return
