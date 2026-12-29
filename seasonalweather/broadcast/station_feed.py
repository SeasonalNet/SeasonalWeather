from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any, Literal

SenderKind = Literal["relay", "origin", "unknown"]


@dataclass(frozen=True)
class FeedSender:
    name: str
    kind: SenderKind = "unknown"


@dataclass(frozen=True)
class StationFeedAlert:
    id: str
    event: str
    headline: str
    severity: str
    urgency: str
    certainty: str
    area: str
    effective: str | None
    ends: str | None
    expires: str | None
    sent: str | None
    sameCodes: list[str]
    from_: FeedSender | None = None
    links: dict[str, str] | None = None
    delivery_state: Literal["accepted", "delivered"] = "accepted"


def _clamp(s: Any, max_len: int) -> str:
    t = s if isinstance(s, str) else ""
    return t if len(t) <= max_len else t[:max_len]


def _uniq_strs(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    out: list[str] = []
    seen = set()
    for v in values:
        s = str(v).strip()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def build_station_feed_payload(
    *,
    station_id: str,
    source: str,
    generated_at_iso: str,
    alerts: Iterable[StationFeedAlert],
) -> dict[str, Any]:
    out_alerts: list[dict[str, Any]] = []
    for a in alerts:
        d = asdict(a)
        # rename from_ -> from
        sender = d.pop("from_")
        if sender is not None:
            d["from"] = sender
        # hard clamp a few strings to keep payload sane
        d["id"] = _clamp(d.get("id"), 300)
        d["event"] = _clamp(d.get("event"), 120) or "Alert"
        # Keep full headline text for downstream UIs and webhook mirrors.
        # Truncating here makes relay/test entries look broken or bland.
        d["headline"] = str(d.get("headline") or "")
        d["severity"] = _clamp(d.get("severity"), 24) or "Unknown"
        d["urgency"] = _clamp(d.get("urgency"), 24) or "Unknown"
        d["certainty"] = _clamp(d.get("certainty"), 24) or "Unknown"
        d["area"] = d.get("area") or ""
        d["sameCodes"] = _uniq_strs(d.get("sameCodes"))
        out_alerts.append(d)

    return {
        "stationId": station_id,
        "generatedAt": generated_at_iso,
        "source": source,
        "alerts": out_alerts,
    }
