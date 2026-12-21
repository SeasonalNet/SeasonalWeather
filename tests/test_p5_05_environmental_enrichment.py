from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from seasonalweather.broadcast.environmental_enrichment import (
    EnvironmentalCategory,
    EnvironmentalSelection,
    PostEventState,
    PostEventWindow,
    build_environmental_enrichments,
)
from seasonalweather.broadcast.fact_engine import compare_fact
from seasonalweather.broadcast.fact_models import BroadcastFact, FactKind, FactSample
from seasonalweather.broadcast.fact_sources import source_table
from seasonalweather.database.fact_storage import ArchiveRef

NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)
HOUR = timedelta(hours=1)
EVENT_SOURCE = ArchiveRef(source_table(FactKind.ALERT_EXPIRATION_EXTENDED), UUID(int=900))
ENVIRONMENTAL_KINDS = frozenset(
    {
        FactKind.OBS_TEMPERATURE_FALLING,
        FactKind.OBS_PRESSURE_FALLING,
        FactKind.MARINE_WINDS_INCREASING,
        FactKind.RIVER_RISING,
    }
)


def _fact(
    kind: FactKind,
    identity: str,
    old: str,
    new: str,
    *,
    measured_at: datetime = NOW,
    source: int = 1,
) -> BroadcastFact:
    period = (measured_at - HOUR, measured_at + 8 * HOUR) if kind is FactKind.MARINE_WINDS_INCREASING else None
    areas = (identity,)
    current = FactSample(
        source_id=UUID(int=source),
        identity=identity,
        measured_at=measured_at,
        valid_until=measured_at + 4 * HOUR,
        areas=areas,
        value=Decimal(new),
        forecast_period=period,
    )
    previous = FactSample(
        source_id=UUID(int=source + 100),
        identity=identity,
        measured_at=measured_at - HOUR,
        valid_until=measured_at + 3 * HOUR,
        areas=areas,
        value=Decimal(old),
        forecast_period=period,
    )
    fact = compare_fact(kind, current, previous, as_of=measured_at).fact
    assert fact is not None
    return fact


def _selection(
    *,
    capabilities: frozenset[FactKind] = ENVIRONMENTAL_KINDS,
    observation_kind_order: tuple[FactKind, ...] = (
        FactKind.OBS_PRESSURE_FALLING,
        FactKind.OBS_TEMPERATURE_FALLING,
    ),
    observation_identities: tuple[str, ...] = ("station-a", "station-b"),
    marine_zone_identities: tuple[str, ...] = ("marine-zone", "offshore-zone"),
    river_gauge_identities: tuple[str, ...] = ("gauge-a", "gauge-b"),
    aired_fact_ids: frozenset[UUID] = frozenset(),
) -> EnvironmentalSelection:
    return EnvironmentalSelection(
        capabilities=capabilities,
        observation_kind_order=observation_kind_order,
        observation_identities=observation_identities,
        marine_zone_identities=marine_zone_identities,
        river_gauge_identities=river_gauge_identities,
        aired_fact_ids=aired_fact_ids,
    )


def test_selects_hazard_relevant_observation_marine_and_river_with_provenance() -> None:
    temperature = _fact(FactKind.OBS_TEMPERATURE_FALLING, "station-a", "50", "45", source=1)
    pressure = _fact(FactKind.OBS_PRESSURE_FALLING, "station-b", "1012", "1009", source=2)
    marine = _fact(FactKind.MARINE_WINDS_INCREASING, "marine-zone", "10", "17", source=3)
    river = _fact(FactKind.RIVER_RISING, "gauge-a", "5", "6", source=4)

    result = build_environmental_enrichments((river, temperature, marine, pressure), selection=_selection(), as_of=NOW)

    assert tuple(item.category for item in result) == (
        EnvironmentalCategory.OBSERVATION,
        EnvironmentalCategory.MARINE,
        EnvironmentalCategory.RIVER,
    )
    assert tuple(item.text for item in result) == (
        "Observed pressure fell from 1012 to 1009 hectopascals.",
        "Forecast marine wind speed increased from 10 to 17 knots.",
        "River level rose from 5 to 6 feet.",
    )
    assert tuple(item.identities for item in result) == (("station-b",), ("marine-zone",), ("gauge-a",))
    chosen = (pressure, marine, river)
    assert tuple((item.valid_from, item.expires_at) for item in result) == tuple(
        (fact.valid_from, fact.expires_at) for fact in chosen
    )
    assert tuple(item.evidence[0].fact_id for item in result) == tuple(fact.id for fact in chosen)
    for item, fact in zip(result, chosen, strict=True):
        table = source_table(fact.kind)
        assert (item.evidence[0].current, item.evidence[0].previous) == (
            ArchiveRef(table, fact.current.source_id),
            ArchiveRef(table, fact.previous.source_id),
        )


def test_same_revision_observation_trends_combine_and_partial_repetition_is_removed() -> None:
    temperature = _fact(FactKind.OBS_TEMPERATURE_FALLING, "station-a", "50", "45", source=1)
    pressure = _fact(FactKind.OBS_PRESSURE_FALLING, "station-a", "1012", "1009", source=1)

    combined = build_environmental_enrichments((temperature, pressure), selection=_selection(), as_of=NOW)

    assert len(combined) == 1
    assert combined[0].text == (
        "Observed pressure fell from 1012 to 1009 hectopascals. "
        "Observed temperature fell from 50 to 45 degrees Fahrenheit."
    )
    assert tuple(evidence.fact_id for evidence in combined[0].evidence) == (pressure.id, temperature.id)

    partial = build_environmental_enrichments(
        (temperature, pressure), selection=_selection(aired_fact_ids=frozenset({pressure.id})), as_of=NOW
    )
    assert len(partial) == 1
    assert partial[0].text == "Observed temperature fell from 50 to 45 degrees Fahrenheit."


def test_observation_trends_do_not_combine_across_revision_pairs() -> None:
    temperature = _fact(FactKind.OBS_TEMPERATURE_FALLING, "station-a", "50", "45", source=1)
    pressure = _fact(FactKind.OBS_PRESSURE_FALLING, "station-a", "1012", "1009", source=2)

    current_mismatch = build_environmental_enrichments((temperature, pressure), selection=_selection(), as_of=NOW)

    assert len(current_mismatch) == 1
    assert tuple(evidence.fact_id for evidence in current_mismatch[0].evidence) == (pressure.id,)

    matching_pressure = _fact(FactKind.OBS_PRESSURE_FALLING, "station-a", "1012", "1009", source=1)
    changed_previous = replace(
        matching_pressure.previous,
        source_id=UUID(int=999),
    )
    previous_mismatch = compare_fact(
        matching_pressure.kind,
        matching_pressure.current,
        changed_previous,
        as_of=NOW,
    ).fact
    assert previous_mismatch is not None

    result = build_environmental_enrichments((temperature, previous_mismatch), selection=_selection(), as_of=NOW)

    assert len(result) == 1
    assert tuple(evidence.fact_id for evidence in result[0].evidence) == (previous_mismatch.id,)


def test_observation_order_is_explicit_and_capability_falls_back_safely() -> None:
    temperature = _fact(FactKind.OBS_TEMPERATURE_FALLING, "station-a", "50", "45")
    pressure = _fact(FactKind.OBS_PRESSURE_FALLING, "station-b", "1012", "1009", source=2)
    temperature_only = _selection(capabilities=frozenset({FactKind.OBS_TEMPERATURE_FALLING}))

    result = build_environmental_enrichments((pressure, temperature), selection=temperature_only, as_of=NOW)

    assert len(result) == 1
    assert result[0].category is EnvironmentalCategory.OBSERVATION
    assert result[0].identities == ("station-a",)
    assert build_environmental_enrichments((pressure,), selection=temperature_only, as_of=NOW) == ()


def test_exact_zone_and_gauge_scope_omits_unresolved_candidates() -> None:
    marine = _fact(FactKind.MARINE_WINDS_INCREASING, "other-zone", "10", "17")
    river = _fact(FactKind.RIVER_RISING, "other-gauge", "5", "6", source=2)

    assert build_environmental_enrichments((marine, river), selection=_selection(), as_of=NOW) == ()


def test_suppression_uses_stable_fact_ids_and_allows_distinct_fallback() -> None:
    preferred = _fact(FactKind.OBS_PRESSURE_FALLING, "station-a", "1012", "1009")
    fallback = _fact(FactKind.OBS_PRESSURE_FALLING, "station-b", "1011", "1008", source=2)
    selection = _selection(aired_fact_ids=frozenset({preferred.id}))

    result = build_environmental_enrichments((preferred, fallback), selection=selection, as_of=NOW)

    assert len(result) == 1
    assert result[0].identities == ("station-b",)
    assert result[0].evidence[0].fact_id == fallback.id
    assert (
        build_environmental_enrichments(
            (preferred, fallback),
            selection=_selection(aired_fact_ids=frozenset({preferred.id, fallback.id})),
            as_of=NOW,
        )
        == ()
    )


def test_stale_tampered_and_ambiguous_facts_are_omitted() -> None:
    fact = _fact(FactKind.RIVER_RISING, "gauge-a", "5", "6")
    assert build_environmental_enrichments((fact,), selection=_selection(), as_of=NOW + HOUR) == ()
    assert build_environmental_enrichments((replace(fact, id=UUID(int=999)),), selection=_selection(), as_of=NOW) == ()

    competing = _fact(FactKind.RIVER_RISING, "gauge-a", "4", "5", source=2)
    assert build_environmental_enrichments((fact, competing), selection=_selection(), as_of=NOW) == ()


def test_latest_eligible_revision_wins_and_input_order_does_not_matter() -> None:
    older = _fact(FactKind.RIVER_RISING, "gauge-a", "4", "5", measured_at=NOW - 30 * timedelta(minutes=1))
    newer = _fact(FactKind.RIVER_RISING, "gauge-a", "5", "6", source=2)

    forward = build_environmental_enrichments((older, newer), selection=_selection(), as_of=NOW)
    reverse = build_environmental_enrichments((newer, older, newer), selection=_selection(), as_of=NOW)

    assert forward == reverse
    assert len(forward) == 1
    assert forward[0].evidence[0].fact_id == newer.id


def test_post_event_recap_revalidates_historical_facts_and_has_short_expiration() -> None:
    event = PostEventWindow(
        "event-123",
        NOW - 3 * HOUR,
        NOW - 30 * timedelta(minutes=1),
        NOW - 20 * timedelta(minutes=1),
        PostEventState.EXPIRED,
        EVENT_SOURCE,
    )
    temperature = _fact(
        FactKind.OBS_TEMPERATURE_FALLING,
        "station-a",
        "50",
        "45",
        measured_at=NOW - 2 * HOUR,
    )
    river = _fact(
        FactKind.RIVER_RISING,
        "gauge-a",
        "5",
        "6",
        measured_at=NOW - HOUR,
        source=2,
    )
    marine = _fact(
        FactKind.MARINE_WINDS_INCREASING,
        "marine-zone",
        "10",
        "17",
        measured_at=NOW - HOUR,
        source=3,
    )

    result = build_environmental_enrichments(
        (marine, river, temperature), selection=_selection(), as_of=NOW, post_event=event
    )

    assert len(result) == 1
    recap = result[0]
    assert recap.category is EnvironmentalCategory.POST_EVENT_RECAP
    assert recap.text == (
        "Post-event recap. Observed temperature fell from 50 to 45 degrees Fahrenheit. "
        "River level rose from 5 to 6 feet."
    )
    assert recap.identities == ("station-a", "gauge-a")
    assert (recap.event_identity, recap.event_source) == ("event-123", EVENT_SOURCE)
    assert (recap.valid_from, recap.expires_at) == (event.observed_at, event.observed_at + HOUR)
    assert tuple(evidence.fact_id for evidence in recap.evidence) == (temperature.id, river.id)


def test_post_event_and_request_boundaries_fail_closed() -> None:
    fact = _fact(FactKind.RIVER_RISING, "gauge-a", "5", "6", measured_at=NOW - HOUR)
    before_event = _fact(FactKind.RIVER_RISING, "gauge-a", "4", "5", measured_at=NOW - 3 * HOUR, source=2)
    after_event = _fact(
        FactKind.RIVER_RISING,
        "gauge-a",
        "6",
        "7",
        measured_at=NOW - 15 * timedelta(minutes=1),
        source=3,
    )
    ended = NOW - 30 * timedelta(minutes=1)
    valid = PostEventWindow("event-123", NOW - 2 * HOUR, ended, ended, PostEventState.CANCELLED, EVENT_SOURCE)

    assert build_environmental_enrichments((before_event,), selection=_selection(), as_of=NOW, post_event=valid) == ()
    assert build_environmental_enrichments((after_event,), selection=_selection(), as_of=NOW, post_event=valid) == ()
    assert build_environmental_enrichments((fact,), selection=_selection(), as_of=ended + HOUR, post_event=valid) == ()
    assert (
        build_environmental_enrichments(
            (fact,),
            selection=_selection(),
            as_of=NOW,
            post_event=PostEventWindow("event-123", NOW, NOW - HOUR, NOW, PostEventState.EXPIRED, EVENT_SOURCE),
        )
        == ()
    )
    invalid_source = PostEventWindow(
        "event-123",
        NOW - 2 * HOUR,
        ended,
        ended,
        PostEventState.EXPIRED,
        ArchiveRef(source_table(FactKind.RIVER_RISING), UUID(int=901)),
    )
    assert build_environmental_enrichments((fact,), selection=_selection(), as_of=NOW, post_event=invalid_source) == ()
    assert build_environmental_enrichments((fact,), selection=_selection(), as_of=NOW.replace(tzinfo=None)) == ()
    assert (
        build_environmental_enrichments(
            (fact,), selection=_selection(river_gauge_identities=("bad\nidentity",)), as_of=NOW
        )
        == ()
    )
    assert build_environmental_enrichments((fact,) * 9, selection=_selection(), as_of=NOW) == ()
