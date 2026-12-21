"""Deterministic policy for composing broadcast-cycle candidates.

This module owns selection policy only.  It does not create facts, resolve
geographic boundaries, render audio, or publish artifacts.  Callers provide
those inputs as immutable metadata and may inspect the resulting trace.
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any


class PriorityClass(StrEnum):
    """Non-crossable selection tiers for cycle candidates."""

    MANDATORY = "mandatory"
    SAFETY_CRITICAL = "safety_critical"
    OPERATIONAL_URGENT = "operational_urgent"
    DUE = "due"
    GEOGRAPHIC_RELEVANCE = "geographic_relevance"
    CHANGE_MAGNITUDE = "change_magnitude"
    LAST_AIRING = "last_airing"
    OPTIONAL = "optional"


def _default_priority_for_key(key: str, fallback: PriorityClass) -> PriorityClass:
    if key == "id" or key == "time":
        return PriorityClass.MANDATORY
    if key == "status" or key == "hwo" or key == "spc":
        return PriorityClass.SAFETY_CRITICAL
    if key == "health":
        return PriorityClass.OPERATIONAL_URGENT
    if key == "obs" or key == "marine_obs":
        return PriorityClass.GEOGRAPHIC_RELEVANCE
    return fallback


_PRIORITY_RANK = {
    PriorityClass.MANDATORY: 0,
    PriorityClass.SAFETY_CRITICAL: 1,
    PriorityClass.OPERATIONAL_URGENT: 2,
    PriorityClass.DUE: 3,
    PriorityClass.GEOGRAPHIC_RELEVANCE: 4,
    PriorityClass.CHANGE_MAGNITUDE: 5,
    PriorityClass.LAST_AIRING: 6,
    PriorityClass.OPTIONAL: 7,
}


def _bounded_unit(value: float, field_name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be numeric")
    try:
        normalized = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be numeric") from exc
    if not math.isfinite(normalized) or not 0.0 <= normalized <= 1.0:
        raise ValueError(f"{field_name} must be between 0 and 1")
    return normalized


def _timestamp(value: str | None) -> dt.datetime | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("timestamps must be ISO-8601 strings")
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("timestamps must be valid ISO-8601 values") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def _strict_bool(value: object, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be a boolean")
    return value


def _now(value: dt.datetime | None) -> dt.datetime:
    current = value or dt.datetime.now(dt.UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=dt.UTC)
    return current.astimezone(dt.UTC)


def _coerce_priority(value: Any) -> PriorityClass:
    if isinstance(value, PriorityClass):
        return value
    try:
        return PriorityClass(str(value))
    except ValueError as exc:
        raise ValueError("priority_class is invalid") from exc


def _nonnegative(value: float, field_name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be nonnegative")
    try:
        normalized = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be nonnegative") from exc
    if not math.isfinite(normalized) or normalized < 0:
        raise ValueError(f"{field_name} must be finite and nonnegative")
    return normalized


def _normalize_intervals(metadata: Any) -> tuple[float, float, float, float | None]:
    names = ("minimum_air_interval", "repeat_suppression_seconds", "duration_seconds")
    values = tuple(_nonnegative(getattr(metadata, name), name) for name in names)
    maximum = metadata.maximum_air_interval
    normalized_maximum = None if maximum is None else _nonnegative(maximum, "maximum_air_interval")
    return values[0], values[1], values[2], normalized_maximum


def _normalize_scores(metadata: Any) -> tuple[float, float]:
    return (
        _bounded_unit(metadata.geographic_relevance, "geographic_relevance"),
        _bounded_unit(metadata.change_magnitude, "change_magnitude"),
    )


def _normalize_identifier(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned or None


def _normalize_identifiers(metadata: Any) -> tuple[str | None, str | None]:
    return _normalize_identifier(metadata.repetition_key), _normalize_identifier(metadata.distinct_hazard_key)


def _validate_segment_key(value: str) -> None:
    if value and not value.strip():
        raise ValueError("segment_key must be non-empty when provided")


@dataclass(frozen=True)
class SegmentCandidateMetadata:
    """Selection metadata attached to one candidate segment.

    Timestamps are ISO-8601 strings so the metadata remains safe to persist and
    expose through existing JSON projections.  A blank ``segment_key`` is
    filled by ``SegmentCandidate`` when callers use the backwards-compatible
    default metadata value.
    """

    segment_key: str = ""
    priority_class: PriorityClass = PriorityClass.OPTIONAL
    valid_until: str | None = None
    last_changed_at: str | None = None
    last_aired_at: str | None = None
    minimum_air_interval: float = 0.0
    maximum_air_interval: float | None = None
    geographic_relevance: float = 0.0
    change_magnitude: float = 0.0
    duration_seconds: float = 0.0
    focus_mode_eligible: bool = True
    repetition_key: str | None = None
    distinct_hazard_key: str | None = None
    repeat_suppression_seconds: float = 0.0

    def __post_init__(self) -> None:
        _validate_segment_key(self.segment_key)
        object.__setattr__(self, "priority_class", _coerce_priority(self.priority_class))
        for name in ("valid_until", "last_changed_at", "last_aired_at"):
            _ = _timestamp(getattr(self, name))
        object.__setattr__(self, "focus_mode_eligible", _strict_bool(self.focus_mode_eligible, "focus_mode_eligible"))
        minimum, repeat, duration, maximum = _normalize_intervals(self)
        geographic, change = _normalize_scores(self)
        repetition, hazard = _normalize_identifiers(self)
        for name, value in (
            ("minimum_air_interval", minimum),
            ("repeat_suppression_seconds", repeat),
            ("duration_seconds", duration),
            ("maximum_air_interval", maximum),
            ("geographic_relevance", geographic),
            ("change_magnitude", change),
            ("repetition_key", repetition),
            ("distinct_hazard_key", hazard),
        ):
            object.__setattr__(self, name, value)


@dataclass(frozen=True)
class GeographicProfile:
    """A declared, inspectable broadcast profile.

    Geographic relevance inputs are supplied by the geographic subsystem as
    bounded overrides.  The cycle policy only selects the named profile and
    applies those already-derived values.
    """

    key: str
    title: str
    service_area: str
    relevance_overrides: Mapping[str, float] = field(default_factory=dict)
    enabled: bool = True
    default: bool = False

    def __post_init__(self) -> None:
        if not self.key.strip() or not self.title.strip() or not self.service_area.strip():
            raise ValueError("geographic profile identity and service area must be non-empty")
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled must be a boolean")
        if not isinstance(self.default, bool):
            raise ValueError("default must be a boolean")
        overrides = {
            str(key): _bounded_unit(value, "geographic relevance") for key, value in self.relevance_overrides.items()
        }
        object.__setattr__(self, "relevance_overrides", MappingProxyType(overrides))

    def relevance_for(self, candidate: SegmentCandidateMetadata) -> float:
        return self.relevance_overrides.get(candidate.segment_key, candidate.geographic_relevance)


@dataclass(frozen=True)
class CycleComposition:
    """Selected candidates plus bounded trace data for inspection."""

    profile: GeographicProfile | None
    selected: tuple[SegmentCandidateMetadata, ...]
    omitted: tuple[SegmentCandidateMetadata, ...]
    trace: tuple[dict[str, Any], ...]

    @property
    def selected_keys(self) -> tuple[str, ...]:
        return tuple(candidate.segment_key for candidate in self.selected)


def select_geographic_profile(
    profiles: Sequence[GeographicProfile],
    requested_key: str | None = None,
) -> GeographicProfile | None:
    """Select an enabled profile deterministically, or return ``None``."""
    enabled = tuple(profile for profile in profiles if profile.enabled)
    if requested_key:
        return next((profile for profile in enabled if profile.key == requested_key), None)
    return next((profile for profile in enabled if profile.default), enabled[0] if enabled else None)


def _candidate_key(candidate: SegmentCandidateMetadata, profile: GeographicProfile | None) -> tuple[Any, ...]:
    relevance = profile.relevance_for(candidate) if profile is not None else candidate.geographic_relevance
    return (
        _PRIORITY_RANK[candidate.priority_class],
        -relevance,
        -candidate.change_magnitude,
        _timestamp(candidate.last_aired_at) or dt.datetime.min.replace(tzinfo=dt.UTC),
        candidate.segment_key,
    )


def _is_due(candidate: SegmentCandidateMetadata, now: dt.datetime) -> bool:
    last_aired = _timestamp(candidate.last_aired_at)
    if candidate.maximum_air_interval is None:
        return False
    return last_aired is None or (now - last_aired).total_seconds() >= candidate.maximum_air_interval


def _is_eligible(candidate: SegmentCandidateMetadata, *, now: dt.datetime, focus: bool) -> tuple[bool, str]:
    valid_until = _timestamp(candidate.valid_until)
    if valid_until is not None and now > valid_until:
        return False, "expired"
    if focus and not candidate.focus_mode_eligible:
        return False, "focus_ineligible"
    last_aired = _timestamp(candidate.last_aired_at)
    if last_aired is not None and (now - last_aired).total_seconds() < candidate.minimum_air_interval:
        return False, "minimum_interval"
    return True, "eligible"


def _eligible_entries(
    candidates: Iterable[Any],
    metadata: Callable[[Any], SegmentCandidateMetadata] | None,
    *,
    current: dt.datetime,
    focus: bool,
    history_available: bool,
) -> tuple[list[tuple[SegmentCandidateMetadata, int]], list[SegmentCandidateMetadata], list[dict[str, Any]]]:
    entries: list[tuple[SegmentCandidateMetadata, int]] = []
    omitted: list[SegmentCandidateMetadata] = []
    trace: list[dict[str, Any]] = []
    for index, candidate in enumerate(candidates):
        raw_item = metadata(candidate) if metadata is not None else candidate
        if not isinstance(raw_item, SegmentCandidateMetadata):
            raise TypeError("cycle candidates must provide SegmentCandidateMetadata")
        item: SegmentCandidateMetadata = raw_item
        eligible, reason = _is_eligible(item, now=current, focus=focus)
        if eligible and history_available and item.repeat_suppression_seconds > 0:
            last_aired = _timestamp(item.last_aired_at)
            if last_aired is not None and (current - last_aired).total_seconds() < item.repeat_suppression_seconds:
                eligible, reason = False, "repeat_suppression_interval"
        if eligible:
            entries.append((item, index))
            continue
        omitted.append(item)
        trace.append({"key": item.segment_key, "decision": "omitted", "reason": reason})
    return entries, omitted, trace


def _effective_tier(item: SegmentCandidateMetadata, *, now: dt.datetime) -> int:
    priority = _PRIORITY_RANK[item.priority_class]
    if priority >= _PRIORITY_RANK[PriorityClass.DUE] and _is_due(item, now):
        return _PRIORITY_RANK[PriorityClass.DUE]
    return priority


def _select_entries(
    entries: list[tuple[SegmentCandidateMetadata, int]],
    omitted: list[SegmentCandidateMetadata],
    trace: list[dict[str, Any]],
    *,
    now: dt.datetime,
    profile: GeographicProfile | None,
    history_available: bool,
) -> list[SegmentCandidateMetadata]:
    entries.sort(key=lambda entry: (_effective_tier(entry[0], now=now), _candidate_key(entry[0], profile), entry[1]))
    selected: list[SegmentCandidateMetadata] = []
    seen_repetitions: dict[str, set[str | None]] = {}
    for item, _index in entries:
        repetition = item.repetition_key
        hazard_keys = seen_repetitions.setdefault(repetition, set()) if repetition and history_available else None
        if hazard_keys is not None and item.distinct_hazard_key in hazard_keys:
            omitted.append(item)
            trace.append(
                {"key": item.segment_key, "decision": "omitted", "reason": "repetition", "repetition_key": repetition}
            )
            continue
        selected.append(item)
        if hazard_keys is not None:
            hazard_keys.add(item.distinct_hazard_key)
        trace.append({"key": item.segment_key, "decision": "selected", "tier": _effective_tier(item, now=now)})
    return selected


def compose_cycle(
    candidates: Iterable[Any],
    *,
    metadata: Callable[[Any], SegmentCandidateMetadata] | None = None,
    now: dt.datetime | None = None,
    profile: GeographicProfile | None = None,
    focus: bool = False,
    history_available: bool = True,
) -> CycleComposition:
    """Compose candidates using fixed safety tiers and deterministic tie-breaks.

    ``metadata`` maps an arbitrary candidate object to
    :class:`SegmentCandidateMetadata`; when omitted, candidates themselves must
    be metadata instances.  Safety tiers are sorted before any relevance or
    change magnitude.  Repetition suppression is applied only when history is
    available and never merges distinct hazard identities.
    """
    current = _now(now)
    entries, omitted, trace = _eligible_entries(
        candidates,
        metadata,
        current=current,
        focus=focus,
        history_available=history_available,
    )
    selected = _select_entries(
        entries,
        omitted,
        trace,
        now=current,
        profile=profile,
        history_available=history_available,
    )
    return CycleComposition(profile=profile, selected=tuple(selected), omitted=tuple(omitted), trace=tuple(trace))


def metadata_from_registry_definition(
    definition: object, *, fallback_priority: PriorityClass = PriorityClass.OPTIONAL
) -> SegmentCandidateMetadata:
    """Adapt a registry definition without making the registry own selection."""
    raw = getattr(definition, "policy_metadata", {})
    values = dict(raw) if isinstance(raw, Mapping) else {}
    key = str(getattr(definition, "key", ""))
    priority = values.get("priority_class", _default_priority_for_key(key, fallback_priority))
    focus_policy = getattr(getattr(definition, "focus_policy", None), "value", None)
    focus_eligible = values.get("focus_mode_eligible", focus_policy not in {"deferred", "not_airable"})
    return SegmentCandidateMetadata(
        segment_key=key,
        priority_class=priority,
        valid_until=values.get("valid_until"),
        last_changed_at=values.get("last_changed_at"),
        last_aired_at=values.get("last_aired_at"),
        minimum_air_interval=float(getattr(definition, "minimum_air_interval_seconds", 0)),
        maximum_air_interval=values.get("maximum_air_interval", getattr(definition, "max_age_seconds", None)),
        geographic_relevance=values.get(
            "geographic_relevance", 0.8 if key == "marine_obs" else 0.5 if key == "obs" else 0.0
        ),
        change_magnitude=values.get("change_magnitude", 0.0),
        duration_seconds=values.get("duration_seconds", 0.0),
        focus_mode_eligible=focus_eligible,
        repetition_key=values.get("repetition_key"),
        distinct_hazard_key=values.get("distinct_hazard_key"),
        repeat_suppression_seconds=float(values.get("repeat_suppression_seconds", 0.0)),
    )


__all__ = [
    "CycleComposition",
    "GeographicProfile",
    "PriorityClass",
    "SegmentCandidateMetadata",
    "compose_cycle",
    "metadata_from_registry_definition",
    "select_geographic_profile",
]
