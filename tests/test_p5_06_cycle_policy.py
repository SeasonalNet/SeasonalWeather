from __future__ import annotations

import datetime as dt
import math
from types import SimpleNamespace
from typing import Any, cast

import pytest

from seasonalweather.api.models import CyclePlanResponse, SegmentListResponse
from seasonalweather.broadcast.conductor import CycleConductor
from seasonalweather.broadcast.cycle import CycleSegment
from seasonalweather.broadcast.cycle_policy import (
    GeographicProfile,
    PriorityClass,
    SegmentCandidateMetadata,
    compose_cycle,
    metadata_from_registry_definition,
    select_geographic_profile,
)
from seasonalweather.broadcast.segment_builders import SegmentCandidate
from seasonalweather.broadcast.segment_registry import DEFAULT_SEGMENT_REGISTRY

_NOW = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.UTC)


def _candidate(key: str, **kwargs: Any) -> SegmentCandidateMetadata:
    return SegmentCandidateMetadata(segment_key=key, **kwargs)


def test_safety_tiers_cannot_be_crossed_by_relevance_or_change() -> None:
    composition = compose_cycle(
        (
            _candidate(
                "routine",
                priority_class=PriorityClass.OPTIONAL,
                geographic_relevance=1.0,
                change_magnitude=1.0,
            ),
            _candidate("warning", priority_class=PriorityClass.SAFETY_CRITICAL),
            _candidate("id", priority_class=PriorityClass.MANDATORY),
        ),
        now=_NOW,
    )

    assert composition.selected_keys == ("id", "warning", "routine")
    assert composition.trace[0]["tier"] == 0


def test_due_optional_content_is_promoted_only_to_due_tier() -> None:
    composition = compose_cycle(
        (
            _candidate("routine", priority_class=PriorityClass.OPTIONAL, geographic_relevance=1.0),
            _candidate(
                "due",
                priority_class=PriorityClass.OPTIONAL,
                maximum_air_interval=300,
                last_aired_at="2026-01-01T11:00:00Z",
            ),
            _candidate("urgent", priority_class=PriorityClass.OPERATIONAL_URGENT),
        ),
        now=_NOW,
    )

    assert composition.selected_keys == ("urgent", "due", "routine")
    due_trace = next(item for item in composition.trace if item["key"] == "due")
    assert due_trace["tier"] == 3


def test_invalid_focus_and_expired_candidates_are_omitted() -> None:
    composition = compose_cycle(
        (
            _candidate("expired", valid_until="2026-01-01T11:59:59Z"),
            _candidate("deferred", focus_mode_eligible=False),
            _candidate("kept"),
        ),
        now=_NOW,
        focus=True,
    )

    assert composition.selected_keys == ("kept",)
    assert {item["reason"] for item in composition.trace if item["decision"] == "omitted"} == {
        "expired",
        "focus_ineligible",
    }


def test_repetition_reduction_keeps_distinct_hazards() -> None:
    composition = compose_cycle(
        (
            _candidate("first", repetition_key="forecast", distinct_hazard_key="none"),
            _candidate("second", repetition_key="forecast", distinct_hazard_key="none"),
            _candidate("hazard", repetition_key="forecast", distinct_hazard_key="tornado"),
        ),
        now=_NOW,
    )

    assert composition.selected_keys == ("first", "hazard")
    assert "second" in composition.selected_keys or any(
        item["key"] == "second" and item["reason"] == "repetition" for item in composition.trace
    )


def test_repetition_feature_is_disabled_without_history() -> None:
    composition = compose_cycle(
        (
            _candidate("first", repetition_key="forecast"),
            _candidate("second", repetition_key="forecast"),
        ),
        now=_NOW,
        history_available=False,
    )

    assert composition.selected_keys == ("first", "second")


def test_profile_override_changes_only_same_tier_order() -> None:
    profile = GeographicProfile(
        key="coastal",
        title="Coastal profile",
        service_area="coastal counties",
        relevance_overrides={"marine": 1.0, "inland": 0.1},
        default=True,
    )
    composition = compose_cycle(
        (
            _candidate("inland", geographic_relevance=1.0),
            _candidate("marine", geographic_relevance=0.0),
            _candidate("warning", priority_class=PriorityClass.SAFETY_CRITICAL, geographic_relevance=0.0),
        ),
        now=_NOW,
        profile=profile,
    )

    assert composition.selected_keys == ("warning", "marine", "inland")
    assert composition.profile is profile


def test_profile_selection_is_explicit_and_deterministic() -> None:
    disabled = GeographicProfile("disabled", "Disabled", "area", enabled=False)
    inland = GeographicProfile("inland", "Inland", "area", default=True)
    coastal = GeographicProfile("coastal", "Coastal", "area")

    assert select_geographic_profile((disabled, inland, coastal)) is inland
    assert select_geographic_profile((inland, coastal), "coastal") is coastal
    assert select_geographic_profile((inland,), "missing") is None


def test_registry_metadata_adapter_preserves_existing_registry_policy() -> None:
    definition = DEFAULT_SEGMENT_REGISTRY.get("fcst")

    metadata = metadata_from_registry_definition(definition)

    assert metadata.segment_key == "fcst"
    assert metadata.priority_class is PriorityClass.OPTIONAL
    assert metadata.minimum_air_interval == 20 * 60
    assert metadata.maximum_air_interval == 1800


def test_metadata_rejects_invalid_bounded_values() -> None:
    with pytest.raises(ValueError, match="between 0 and 1"):
        _ = SegmentCandidateMetadata(segment_key="x", geographic_relevance=1.1)
    with pytest.raises(ValueError, match="nonnegative"):
        _ = SegmentCandidateMetadata(segment_key="x", minimum_air_interval=-1)


def test_metadata_rejects_malformed_timestamps_nonfinite_intervals_and_nonbooleans() -> None:
    with pytest.raises(ValueError, match="valid ISO-8601"):
        _ = SegmentCandidateMetadata(segment_key="x", valid_until="not-a-timestamp")
    for value in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError, match="finite and nonnegative"):
            _ = SegmentCandidateMetadata(segment_key="x", duration_seconds=value)
    with pytest.raises(ValueError, match="focus_mode_eligible must be a boolean"):
        _ = SegmentCandidateMetadata(segment_key="x", focus_mode_eligible=cast(Any, "false"))


def test_repeat_suppression_interval_uses_airing_history() -> None:
    candidate = _candidate(
        "repeat",
        last_aired_at="2026-01-01T11:59:30Z",
        repeat_suppression_seconds=60,
    )
    suppressed = compose_cycle((candidate,), now=_NOW, history_available=True)
    available_without_history = compose_cycle((candidate,), now=_NOW, history_available=False)

    assert suppressed.selected_keys == ()
    assert suppressed.trace[0]["reason"] == "repeat_suppression_interval"
    assert available_without_history.selected_keys == ("repeat",)


def test_geographic_profile_is_strict_and_immutable() -> None:
    with pytest.raises(ValueError, match="enabled must be a boolean"):
        _ = GeographicProfile("profile", "Profile", "area", enabled=cast(Any, "false"))
    profile = GeographicProfile("profile", "Profile", "area", relevance_overrides={"x": 0.5})

    with pytest.raises(TypeError):
        cast(Any, profile.relevance_overrides)["x"] = 1.0


def test_segment_candidate_propagates_policy_metadata() -> None:
    metadata = _candidate("forecast", priority_class=PriorityClass.CHANGE_MAGNITUDE)

    candidate = SegmentCandidate.from_cycle_segment(
        CycleSegment(key="forecast", title="Forecast", text="clear skies"),
        metadata=metadata,
    )

    assert candidate.metadata is metadata


def test_api_models_accept_nested_policy_projections() -> None:
    policy = {
        "segment_key": "forecast",
        "priority_class": "optional",
        "valid_until": None,
        "last_changed_at": None,
        "last_aired_at": None,
        "minimum_air_interval": 0.0,
        "maximum_air_interval": None,
        "geographic_relevance": 0.0,
        "change_magnitude": 0.0,
        "duration_seconds": 0.0,
        "focus_mode_eligible": True,
        "repetition_key": None,
        "distinct_hazard_key": None,
        "repeat_suppression_seconds": 0.0,
    }
    snapshot = {
        "key": "forecast",
        "title": "Forecast",
        "enabled": True,
        "build_role": "worker",
        "builder": "build_fcst_segment",
        "refreshable": True,
        "refresh_cadence_seconds": 60,
        "maximum_age_seconds": 1800,
        "minimum_air_interval_seconds": 1200,
        "policy": policy,
        "freshness": "fresh",
        "stale": False,
        "placeholder": False,
        "ready": True,
        "failure": {"last_error": None, "consecutive_failures": 0},
        "provenance": {},
    }

    response = SegmentListResponse.model_validate({"segments": [snapshot]})
    plan = CyclePlanResponse.model_validate(
        {
            "mode": "normal",
            "normal": [{"key": "forecast", "title": "Forecast", "policy": policy}],
            "focus": [],
            "dynamic": {"alerts": True, "scheduled_inserts": True},
        }
    )

    assert response.segments[0].policy.segment_key == "forecast"
    assert plan.normal[0].policy.priority_class == "optional"


def test_conductor_policy_order_is_live_and_non_crossable() -> None:
    definitions = {
        key: SimpleNamespace(
            key=key,
            policy_metadata={},
            minimum_air_interval_seconds=0,
            max_age_seconds=None,
            focus_policy=SimpleNamespace(value="eligible"),
        )
        for key in ("routine", "status", "id")
    }

    conductor = CycleConductor.__new__(CycleConductor)
    cast(Any, conductor)._registry = SimpleNamespace(get=definitions.get)
    cast(Any, conductor)._last_pushed_at = {}

    assert conductor._policy_static_order(("routine", "status", "id"), now=_NOW.timestamp(), focus=False) == (
        "id",
        "status",
        "routine",
    )
