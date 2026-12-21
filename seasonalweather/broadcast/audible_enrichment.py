"""Controller handoff for optional, pre-synthesis forecast and alert narration."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from ..database.fact_storage import ArchiveRef
from .fact_engine import FactInvariantError, compare_fact
from .fact_models import ALERT_KINDS, AREA_KINDS, BroadcastFact, FactKind, aware
from .fact_sources import source_table
from .fact_speech import render_fact

_FORECAST_NARRATION = frozenset({FactKind.FORECAST_PRECIP_START_CHANGED, FactKind.FORECAST_WIND_INCREASED})
_MAX_FACTS = 8
_MAX_TEXT = 512


@dataclass(frozen=True)
class NarrationEvidence:
    kind: FactKind
    fact_id: UUID
    current: ArchiveRef
    previous: ArchiveRef


@dataclass(frozen=True)
class AudibleEnrichment:
    text: str
    identity: str
    forecast_period: tuple[datetime, datetime] | None
    valid_from: datetime
    expires_at: datetime
    evidence: tuple[NarrationEvidence, ...]


def _spoken_minute(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(second=0, microsecond=0)


def _applicable(fact: BroadcastFact, identity: str, period: tuple[datetime, datetime] | None, as_of: datetime) -> bool:
    if fact.kind not in (ALERT_KINDS if period is None else _FORECAST_NARRATION):
        return False
    if (fact.current.identity, fact.current.forecast_period) != (identity, period):
        return False
    if fact.kind is FactKind.ALERT_EXPIRATION_EXTENDED:
        new, old = fact.current.value, fact.previous.value
        if isinstance(new, datetime) and isinstance(old, datetime) and _spoken_minute(new) == _spoken_minute(old):
            return False
    try:
        return compare_fact(fact.kind, fact.current, fact.previous, as_of=as_of).fact == fact
    except FactInvariantError:
        return False


def _consistent(facts: tuple[BroadcastFact, ...]) -> bool:
    # Combine only facts derived from the same exact archived revision pair.
    revision_pairs = {(f.current.source_id, f.previous.source_id) for f in facts}
    current_revisions = {(f.current.measured_at, f.current.valid_until, f.current.areas) for f in facts}
    kinds = {f.kind for f in facts}
    return (
        len(revision_pairs) == 1
        and len(current_revisions) == 1
        and len(kinds) == len(facts)
        and len(kinds & AREA_KINDS) <= 1
    )


def _valid_scope(identity: str, as_of: datetime) -> bool:
    return aware(as_of) and 0 < len(identity) <= 128 and identity.isprintable()


def build_audible_enrichment(
    facts: tuple[BroadcastFact, ...],
    *,
    identity: str,
    as_of: datetime,
    forecast_period: tuple[datetime, datetime] | None = None,
) -> AudibleEnrichment | None:
    """Build optional text from explicitly supplied P5-03 results without I/O.

    Omit the forecast period for a single alert identity. A forecast requires
    its exact period. Output validity is the intersection of all spoken facts.
    """
    if len(facts) > _MAX_FACTS or not _valid_scope(identity, as_of):
        return None
    eligible = tuple(
        sorted({f for f in facts if _applicable(f, identity, forecast_period, as_of)}, key=lambda f: f.kind.value)
    )
    if not _consistent(eligible):
        return None
    text = " ".join(map(render_fact, eligible))
    if len(text) > _MAX_TEXT:
        return None
    return AudibleEnrichment(
        text,
        identity,
        forecast_period,
        max(f.valid_from for f in eligible),
        min(f.expires_at for f in eligible),
        tuple(_evidence(f) for f in eligible),
    )


def _evidence(fact: BroadcastFact) -> NarrationEvidence:
    table = source_table(fact.kind)
    return NarrationEvidence(
        fact.kind, fact.id, ArchiveRef(table, fact.current.source_id), ArchiveRef(table, fact.previous.source_id)
    )
