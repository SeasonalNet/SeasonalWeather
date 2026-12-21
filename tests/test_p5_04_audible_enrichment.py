from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from uuid import UUID

import pytest

from seasonalweather.broadcast.audible_enrichment import NarrationEvidence, build_audible_enrichment
from seasonalweather.broadcast.fact_engine import compare_fact
from seasonalweather.broadcast.fact_models import AREA_KINDS, FORECAST_KINDS, BroadcastFact, FactKind, FactValue
from seasonalweather.broadcast.fact_service import BroadcastFactService
from seasonalweather.broadcast.fact_sources import source_table
from seasonalweather.database.fact_storage import ArchiveRef
from seasonalweather.database.postgresql_archive import ArchiveOrigin, ArchiveRecord

NOW = datetime(2026, 11, 24, 12, tzinfo=UTC)
HOUR = timedelta(hours=1)
PERIOD = (NOW, NOW + 4 * HOUR)
TARGET = "raw-label-not-for-speech"


def _archive_fact(kind: FactKind, old: FactValue | str, new: FactValue | str) -> BroadcastFact:
    table = source_table(kind)
    records = {}
    for index, value in enumerate((new, old), start=1):
        at = NOW - (index - 1) * HOUR
        valid_until = value if kind is FactKind.ALERT_EXPIRATION_EXTENDED else NOW + (4 - index) * HOUR
        assert isinstance(valid_until, datetime)
        areas = list(value) if isinstance(value, tuple) else ["opaque-code"]
        encoded = value.isoformat() if isinstance(value, datetime) else str(value)
        evidence = {
            "version": 1,
            "kind": kind.value,
            "identity": TARGET,
            "areas": areas,
            "measured_at": at.isoformat(),
            "valid_until": valid_until.isoformat(),
            "value": areas if isinstance(value, tuple) else encoded,
        }
        if kind in FORECAST_KINDS:
            evidence.update(period_start=PERIOD[0].isoformat(), period_end=PERIOD[1].isoformat())
        record_id = UUID(int=index)
        records[record_id] = ArchiveRecord(
            table=table,
            id=record_id,
            origin=ArchiveOrigin.LOCAL_OUTBOX_REPLAY,
            recorded_at=at,
            payload={"fact_evidence": evidence},
        )
    repo = Mock()
    repo.lookup.side_effect = lambda ref: records[ref.id]
    refs = (ArchiveRef(table, UUID(int=1)), ArchiveRef(table, UUID(int=2)))
    result = BroadcastFactService(repo).compute(kind, TARGET, *refs, as_of=NOW)
    assert result.fact is not None
    repo.store.assert_called_once()
    return result.fact


@pytest.mark.parametrize(
    ("kind", "old", "new", "expected"),
    [
        (
            FactKind.FORECAST_PRECIP_START_CHANGED,
            NOW + 2 * HOUR,
            NOW + HOUR,
            "The forecast start of precipitation changed from 2026-11-24 at 14:00 UTC to 2026-11-24 at 13:00 UTC.",
        ),
        (
            FactKind.FORECAST_PRECIP_START_CHANGED,
            NOW + HOUR,
            NOW + 2 * HOUR,
            "The forecast start of precipitation changed from 2026-11-24 at 13:00 UTC to 2026-11-24 at 14:00 UTC.",
        ),
        (FactKind.FORECAST_WIND_INCREASED, "10", "15", "Forecast wind speed increased from 10 to 15 miles per hour."),
        (
            FactKind.ALERT_EXPIRATION_EXTENDED,
            NOW + 2 * HOUR,
            NOW + 3 * HOUR,
            "The alert expiration was extended from 2026-11-24 at 14:00 UTC to 2026-11-24 at 15:00 UTC.",
        ),
        (FactKind.ALERT_AREA_EXPANDED, ("opaque-code",), ("opaque-code", "other"), "The alert area expanded."),
        (FactKind.ALERT_AREA_CONTRACTED, ("opaque-code", "other"), ("opaque-code",), "The alert area was reduced."),
    ],
)
def test_archive_to_narration(kind: FactKind, old: FactValue | str, new: FactValue | str, expected: str) -> None:
    fact = _archive_fact(kind, old, new)
    period = PERIOD if kind in FORECAST_KINDS else None
    result = build_audible_enrichment((fact,), identity=TARGET, forecast_period=period, as_of=NOW)
    assert result is not None
    assert result.text == expected
    assert (result.identity, result.forecast_period) == (TARGET, period)
    assert (result.valid_from, result.expires_at) == (fact.valid_from, fact.expires_at)
    table = source_table(kind)
    assert result.evidence == (
        NarrationEvidence(kind, fact.id, ArchiveRef(table, UUID(int=1)), ArchiveRef(table, UUID(int=2))),
    )


def test_combined_alert_facts_are_ordered_and_deduplicated() -> None:
    area = _archive_fact(FactKind.ALERT_AREA_CONTRACTED, ("opaque-code", "other"), ("opaque-code",))
    expiry = _archive_fact(FactKind.ALERT_EXPIRATION_EXTENDED, NOW + 2 * HOUR, NOW + 3 * HOUR)
    result = build_audible_enrichment((expiry, area, area), identity=TARGET, as_of=NOW)
    assert result == build_audible_enrichment((area, expiry), identity=TARGET, as_of=NOW)
    assert result is not None and tuple(e.kind for e in result.evidence) == (area.kind, expiry.kind)
    assert result.text == (
        "The alert area was reduced. The alert expiration was extended from 2026-11-24 at 14:00 UTC "
        "to 2026-11-24 at 15:00 UTC."
    )
    conflicting = _archive_fact(FactKind.ALERT_EXPIRATION_EXTENDED, NOW + HOUR, NOW + 2 * HOUR)
    assert build_audible_enrichment((area, conflicting), identity=TARGET, as_of=NOW) is None

    different_pair = compare_fact(
        expiry.kind,
        replace(expiry.current, source_id=UUID(int=101)),
        replace(expiry.previous, source_id=UUID(int=102)),
        as_of=NOW,
    ).fact
    assert different_pair is not None
    assert build_audible_enrichment((area, different_pair), identity=TARGET, as_of=NOW) is None


def test_unusable_enrichment_is_omitted() -> None:
    kind = FactKind.FORECAST_WIND_INCREASED
    fact = _archive_fact(kind, "10", "15")
    for unusable in ((), (fact,) * 9, (replace(fact, id=UUID(int=7)),), (replace(fact, areas=()),)):
        assert build_audible_enrichment(unusable, identity=TARGET, forecast_period=PERIOD, as_of=NOW) is None
    for at in (NOW - HOUR, fact.expires_at, NOW.replace(tzinfo=None)):
        assert build_audible_enrichment((fact,), identity=TARGET, forecast_period=PERIOD, as_of=at) is None
    assert build_audible_enrichment((fact,), identity="another-target", forecast_period=PERIOD, as_of=NOW) is None
    assert build_audible_enrichment((fact,), identity=TARGET, forecast_period=(NOW, NOW + HOUR), as_of=NOW) is None
    assert build_audible_enrichment((fact,), identity=TARGET, as_of=NOW) is None
    marine = _archive_fact(FactKind.MARINE_WINDS_INCREASING, "10", "15")
    assert build_audible_enrichment((marine,), identity=TARGET, forecast_period=PERIOD, as_of=NOW) is None
    expiry = _archive_fact(FactKind.ALERT_EXPIRATION_EXTENDED, NOW + HOUR, NOW + HOUR + timedelta(seconds=1))
    assert build_audible_enrichment((expiry,), identity=TARGET, as_of=NOW) is None


def test_changed_coverage_cannot_be_spoken_from_inconsistent_evidence() -> None:
    fact = _archive_fact(FactKind.ALERT_AREA_EXPANDED, ("opaque-code",), ("opaque-code", "other"))
    assert fact.kind in AREA_KINDS
    mixed = replace(fact, previous=replace(fact.previous, areas=("elsewhere",), value=("elsewhere",)))
    assert build_audible_enrichment((mixed,), identity=TARGET, as_of=NOW) is None
    invalid = replace(fact, previous=replace(fact.previous, value=()))
    assert build_audible_enrichment((invalid,), identity=TARGET, as_of=NOW) is None
