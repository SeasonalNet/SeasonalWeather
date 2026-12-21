from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from seasonalweather.broadcast.audible_enrichment import build_audible_enrichment
from seasonalweather.broadcast.cycle_policy import (
    GeographicProfile,
    PriorityClass,
    SegmentCandidateMetadata,
    compose_cycle,
)
from seasonalweather.broadcast.environmental_enrichment import (
    EnvironmentalSelection,
    build_environmental_enrichments,
)
from seasonalweather.broadcast.fact_engine import compare_fact
from seasonalweather.broadcast.fact_models import FactKind, FactSample, FactStatus
from seasonalweather.database.geographic import GeographicFeature, GeographicInputError
from seasonalweather.diagnostics.bindings import FOUNDATION_CODES
from seasonalweather.diagnostics.loader import load_catalog

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)
HOUR = timedelta(hours=1)


def _observation_fact(*, current_value: str = "45", previous_value: str = "50"):
    current = FactSample(
        source_id=UUID(int=1),
        identity="station-a",
        measured_at=NOW,
        valid_until=NOW + HOUR,
        areas=("station-a",),
        value=Decimal(current_value),
    )
    previous = FactSample(
        source_id=UUID(int=2),
        identity="station-a",
        measured_at=NOW - HOUR,
        valid_until=NOW,
        areas=("station-a",),
        value=Decimal(previous_value),
    )
    return compare_fact(FactKind.OBS_TEMPERATURE_FALLING, current, previous, as_of=NOW)


def test_phase5_exit_gate_documents_the_complete_optional_dataset_and_boundaries() -> None:
    document = (ROOT / "docs/phase-5-exit-gate.md").read_text()
    for dataset in (
        "counties",
        "forecast_zones",
        "fire_weather_zones",
        "marine_zones",
        "offshore_zones",
        "alert_polygons",
        "service_areas",
        "transmitters",
        "coverage_models",
        "observation_sites",
        "river_gauges",
        "reference_points",
    ):
        assert f"`{dataset}`" in document
    for boundary in (
        "spatial ingestion",
        "derived-fact computation",
        "selection",
        "rendering",
        "publication",
        "SAME/UGC",
    ):
        assert boundary in document


def test_phase5_diagnostic_ownership_and_related_chains_are_catalogued_without_fanout() -> None:
    catalog = load_catalog()
    expected = {
        "SWDB": {"persistence"},
        "SWFACT": {"broadcast facts"},
        "SWGEO": {"geography"},
        "SWSEG": {"segment-registry", "segment-runtime"},
    }
    for namespace, owners in expected.items():
        definitions = [item for item in catalog.definitions if item.namespace == namespace]
        assert definitions
        assert {item.owner for item in definitions} == owners

    database_definition = catalog.definition(FOUNDATION_CODES["database.operation_failed"])
    geography_definition = catalog.definition(FOUNDATION_CODES["geography.invalid_input"])
    facts_definition = catalog.definition(FOUNDATION_CODES["facts.insufficient_history"])
    segment_definition = catalog.definition("SWSEG3001")
    assert database_definition is not None
    assert geography_definition is not None
    assert facts_definition is not None
    assert segment_definition is not None
    assert database_definition.related_codes == ("SWDB8001",)
    assert geography_definition.related_codes == ("SWGEO2001",)
    assert facts_definition.related_codes == ("SWFACT5001",)
    assert segment_definition.related_codes == ("SWSEG4001", "SWSEG8001")

    # One admission failure is owned by its boundary; downstream optional layers
    # do not manufacture one occurrence per omitted fact or segment.
    with_exception = None
    try:
        _ = GeographicFeature(source_feature_id="source-id", geometry_wkt=" ")
    except GeographicInputError as exc:
        with_exception = exc
    assert with_exception is not None
    assert with_exception.diagnostic.code == "SWGEO1001"
    assert with_exception.diagnostic.code not in {"SWDB3001", "SWFACT4001", "SWSEG3001"}


def test_phase5_traceability_survives_fact_rendering_and_cycle_selection() -> None:
    result = _observation_fact()
    assert result.status is FactStatus.READY
    assert result.fact is not None
    fact = result.fact

    audible = build_audible_enrichment((fact,), identity="station-a", as_of=NOW, forecast_period=None)
    assert audible is None

    environmental = build_environmental_enrichments(
        (fact,),
        selection=EnvironmentalSelection(
            capabilities=frozenset({FactKind.OBS_TEMPERATURE_FALLING}),
            observation_kind_order=(FactKind.OBS_TEMPERATURE_FALLING,),
            observation_identities=("station-a",),
        ),
        as_of=NOW,
    )
    assert len(environmental) == 1
    evidence = environmental[0].evidence[0]
    assert evidence.fact_id == fact.id
    assert evidence.current.id == fact.current.source_id
    assert evidence.previous.id == fact.previous.source_id

    metadata = SegmentCandidateMetadata(
        segment_key="observations",
        priority_class=PriorityClass.GEOGRAPHIC_RELEVANCE,
        geographic_relevance=0.8,
        repetition_key="observations",
        distinct_hazard_key="temperature-fall",
    )
    profile = GeographicProfile(
        key="station-a",
        title="Station A",
        service_area="Station A service area",
        relevance_overrides={"observations": 1.0},
        default=True,
    )
    composition = compose_cycle((metadata,), profile=profile, now=NOW)
    assert composition.selected_keys == ("observations",)
    assert composition.profile is profile
    assert composition.trace[-1]["key"] == "observations"
    assert composition.trace[-1]["decision"] == "selected"


def test_phase5_insufficient_history_disables_optional_features_without_segment_diagnostics() -> None:
    current = FactSample(
        source_id=UUID(int=10),
        identity="station-a",
        measured_at=NOW,
        valid_until=NOW + HOUR,
        areas=("station-a",),
        value=Decimal("45"),
    )
    result = compare_fact(FactKind.OBS_TEMPERATURE_FALLING, current, None, as_of=NOW)
    assert result.status is FactStatus.INSUFFICIENT_HISTORY
    assert result.fact is None

    selection = EnvironmentalSelection(
        capabilities=frozenset({FactKind.OBS_TEMPERATURE_FALLING}),
        observation_kind_order=(FactKind.OBS_TEMPERATURE_FALLING,),
        observation_identities=("station-a",),
    )
    assert build_environmental_enrichments((), selection=selection, as_of=NOW) == ()
    assert build_audible_enrichment((), identity="station-a", as_of=NOW) is None

    no_history = compose_cycle(
        (
            SegmentCandidateMetadata(
                segment_key="repeat",
                repetition_key="repeat",
                distinct_hazard_key="same-hazard",
                last_aired_at=(NOW - timedelta(minutes=1)).isoformat(),
                repeat_suppression_seconds=3600,
            ),
        ),
        now=NOW,
        history_available=False,
    )
    assert no_history.selected_keys == ("repeat",)
