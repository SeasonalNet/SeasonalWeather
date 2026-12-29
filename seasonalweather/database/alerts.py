from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, cast

from .core import SeasonalDatabase
from .outbox import append_alert_snapshot


def _decode_delivery_payload(raw: object) -> dict[str, object] | None:
    try:
        decoded = cast(object, json.loads(str(raw)))
    except (TypeError, ValueError):
        return None
    if not isinstance(decoded, dict):
        return None
    payload: dict[str, object] = {}
    for key, value in cast(dict[object, object], decoded).items():
        if not isinstance(key, str):
            return None
        payload[key] = value
    return payload


@dataclass(frozen=True, slots=True)
class AlertDeliveryRow:
    revision: str
    alert_id: str
    expires_at: float
    payload: dict[str, object]


class AlertStateRepository:
    def __init__(self, db: SeasonalDatabase) -> None:
        self.db = db

    def replace_active_alerts(
        self,
        alerts: Iterable[Mapping[str, Any]],
        *,
        delivery: AlertDeliveryRow | None = None,
        active_tracks: Iterable[str] = (),
        aired_revision: str | None = None,
    ) -> bool:
        with self.db.transaction() as conn:
            if aired_revision is not None:
                result = conn.execute(
                    """UPDATE alert_delivery_intents SET state = 'on_air' WHERE revision = ?
                       AND state IN ('submitting', 'submitted')""",
                    (aired_revision,),
                )
                if int(result.rowcount) != 1:
                    return False
            conn.execute("DELETE FROM active_alert_vtec")
            conn.execute("DELETE FROM active_alert_same")
            conn.execute("DELETE FROM active_alerts")
            snapshot: list[dict[str, Any]] = []
            for alert in alerts:
                if self.db.archive_outbox_enabled:
                    snapshot.append(
                        {key: value for key, value in alert.items() if key not in {"audio_path", "delivery_revision"}}
                    )
                conn.execute(
                    """
                    INSERT INTO active_alerts (
                        alert_id, source, event, code, headline, script_text, audio_path,
                        expires_at, issued_at, cycle_only, watch_number,
                        first_aired_at, last_aired_at, airing_count, created_at, updated_at, delivery_revision
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(alert["id"]),
                        str(alert.get("source") or ""),
                        str(alert.get("event") or ""),
                        str(alert.get("code") or ""),
                        str(alert.get("headline") or ""),
                        str(alert.get("script_text") or ""),
                        str(alert.get("audio_path") or "") or None,
                        str(alert.get("expires") or ""),
                        str(alert.get("issued") or ""),
                        1 if bool(alert.get("cycle_only", False)) else 0,
                        int(alert["watch_number"]) if alert.get("watch_number") is not None else None,
                        str(alert.get("first_aired") or "") or None,
                        str(alert.get("last_aired") or "") or None,
                        int(alert.get("airing_count", 0) or 0),
                        str(alert.get("created_at") or alert.get("issued") or ""),
                        str(alert.get("updated_at") or alert.get("last_aired") or alert.get("issued") or ""),
                        alert.get("delivery_revision"),
                    ),
                )
                for vtec in alert.get("vtec") or []:
                    conn.execute(
                        "INSERT INTO active_alert_vtec(alert_id, vtec) VALUES (?, ?)",
                        (str(alert["id"]), str(vtec)),
                    )
                for same_code in alert.get("same_locs") or []:
                    conn.execute(
                        "INSERT INTO active_alert_same(alert_id, same_code) VALUES (?, ?)",
                        (str(alert["id"]), str(same_code)),
                    )

            if delivery is not None:
                conn.execute(
                    """INSERT INTO alert_delivery_intents (revision, alert_id, expires_at, retry_at, payload_json)
                       VALUES (?, ?, ?, 0, ?)""",
                    (delivery.revision, delivery.alert_id, delivery.expires_at, json.dumps(delivery.payload)),
                )
            conn.execute(
                """UPDATE alert_delivery_intents SET state = 'superseded' WHERE state = 'pending'
                   AND json_extract(payload_json, '$.terminal_tracks') IS NULL
                   AND NOT EXISTS (SELECT 1 FROM active_alerts a WHERE a.alert_id = alert_delivery_intents.alert_id
                                   AND a.delivery_revision = alert_delivery_intents.revision)"""
            )
            conn.execute(
                """UPDATE alert_delivery_intents SET state = 'superseded' WHERE state = 'pending'
                   AND EXISTS (SELECT 1 FROM json_each(payload_json, '$.terminal_tracks') t
                               JOIN json_each(?) a ON t.value = a.value)""",
                (json.dumps(sorted(set(active_tracks))),),
            )
            if self.db.archive_outbox_enabled:
                append_alert_snapshot(conn, snapshot)
            return True

    def has_delivery(self, revision: str) -> bool:
        with self.db.connect() as conn:
            return (
                conn.execute("SELECT 1 FROM alert_delivery_intents WHERE revision = ?", (revision,)).fetchone()
                is not None
            )

    def next_delivery(self, now: float) -> AlertDeliveryRow | None:
        with self.db.connect() as conn:
            row = cast(
                sqlite3.Row | None,
                conn.execute(
                    """SELECT revision, alert_id, expires_at, payload_json FROM alert_delivery_intents
                       WHERE state = 'pending' AND retry_at <= ? AND expires_at > ?
                       ORDER BY json_extract(payload_json, '$.full') DESC, retry_at, rowid LIMIT 1""",
                    (now, now),
                ).fetchone(),
            )
        if row is None:
            return None
        payload = _decode_delivery_payload(cast(object, row["payload_json"]))
        if payload is None:
            return None
        return AlertDeliveryRow(
            str(cast(object, row["revision"])),
            str(cast(object, row["alert_id"])),
            float(cast(float, row["expires_at"])),
            payload,
        )

    def delivery_by_revision(self, revision: str) -> AlertDeliveryRow | None:
        with self.db.connect() as conn:
            row = cast(
                sqlite3.Row | None,
                conn.execute(
                    "SELECT revision, alert_id, expires_at, payload_json FROM alert_delivery_intents WHERE revision = ?",
                    (revision,),
                ).fetchone(),
            )
        if row is None:
            return None
        payload = _decode_delivery_payload(cast(object, row["payload_json"]))
        try:
            expires_at = float(cast(float, row["expires_at"]))
        except (TypeError, ValueError):
            return None
        if payload is None:
            return None
        return AlertDeliveryRow(
            str(cast(object, row["revision"])), str(cast(object, row["alert_id"])), expires_at, payload
        )

    def transition_delivery(self, revision: str, expected: str, state: str, *, retry_at: float = 0) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute(
                "UPDATE alert_delivery_intents SET state = ?, retry_at = ? WHERE revision = ? AND state = ?",
                (state, retry_at, revision, expected),
            )
            return int(cur.rowcount) == 1

    def recent_delivery_keys(self, now: float, default_ttl: float) -> dict[str, tuple[float, float]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """SELECT k.value, json_extract(payload_json, '$.accepted_at') AS accepted,
                          COALESCE(json_extract(payload_json, '$.dedupe_ttl'), ?) AS ttl
                   FROM alert_delivery_intents, json_each(payload_json, '$.dedupe_keys') k
                   WHERE accepted + ttl > ? ORDER BY accepted""",
                (default_ttl, now),
            ).fetchall()
        return {str(row[0]): (float(row[1]), float(row[2])) for row in rows}

    def prune_deliveries(self, now: float) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM alert_delivery_intents WHERE expires_at <= ?", (now - 86400,))

    def load_active_alerts(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM active_alerts ORDER BY COALESCE(first_aired_at, issued_at), issued_at, alert_id"
            ).fetchall()
            if not rows:
                return []
            vtec_rows = conn.execute("SELECT alert_id, vtec FROM active_alert_vtec ORDER BY alert_id, vtec").fetchall()
            same_rows = conn.execute(
                "SELECT alert_id, same_code FROM active_alert_same ORDER BY alert_id, same_code"
            ).fetchall()
        vtec_by_alert: dict[str, list[str]] = {}
        same_by_alert: dict[str, list[str]] = {}
        for row in vtec_rows:
            vtec_by_alert.setdefault(str(row["alert_id"]), []).append(str(row["vtec"]))
        for row in same_rows:
            same_by_alert.setdefault(str(row["alert_id"]), []).append(str(row["same_code"]))
        items: list[dict[str, Any]] = []
        for row in rows:
            alert_id = str(row["alert_id"])
            items.append(
                {
                    "id": alert_id,
                    "source": str(row["source"]),
                    "event": str(row["event"]),
                    "code": str(row["code"]),
                    "vtec": vtec_by_alert.get(alert_id, []),
                    "headline": str(row["headline"]),
                    "script_text": str(row["script_text"]),
                    "audio_path": row["audio_path"],
                    "expires": str(row["expires_at"]),
                    "issued": str(row["issued_at"]),
                    "same_locs": same_by_alert.get(alert_id, []),
                    "cycle_only": bool(row["cycle_only"]),
                    "watch_number": row["watch_number"],
                    "first_aired": row["first_aired_at"],
                    "last_aired": row["last_aired_at"],
                    "airing_count": int(row["airing_count"] or 0),
                    "created_at": str(row["created_at"] or "") or None,
                    "delivery_revision": row["delivery_revision"],
                }
            )
        return items


class CapLedgerRepository:
    def __init__(self, db: SeasonalDatabase) -> None:
        self.db = db

    def replace_entries(self, entries: Mapping[str, str]) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM cap_seen_ledger")
            for key, seen_at in entries.items():
                conn.execute(
                    "INSERT INTO cap_seen_ledger(dedupe_key, seen_at) VALUES (?, ?)",
                    (str(key), str(seen_at)),
                )

    def prune_before(self, cutoff_iso: str) -> int:
        with self.db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM cap_seen_ledger WHERE seen_at < ?",
                (cutoff_iso,),
            )
        return int(cur.rowcount or 0)

    def load_entries(self) -> dict[str, str]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT dedupe_key, seen_at FROM cap_seen_ledger").fetchall()
        return {str(row["dedupe_key"]): str(row["seen_at"]) for row in rows}
