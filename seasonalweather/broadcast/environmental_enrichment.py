"""Pure P5-05 selection for observation, marine, river, and recap narration."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from uuid import UUID

from ..database.fact_storage import ArchiveRef
from ..database.postgresql_archive import ArchiveTable
from .audible_enrichment import NarrationEvidence
from .fact_engine import FactInvariantError, compare_fact
from .fact_models import BroadcastFact, FactKind, aware
from .fact_sources import source_table
from .fact_speech import render_fact

_OBSERVATION_KINDS = (FactKind.OBS_TEMPERATURE_FALLING, FactKind.OBS_PRESSURE_FALLING)
_ENVIRONMENTAL_KINDS = frozenset((*_OBSERVATION_KINDS, FactKind.MARINE_WINDS_INCREASING, FactKind.RIVER_RISING))
_MAX_FACTS = 8
_MAX_IDENTITIES = 32
_MAX_TEXT = 512
_POST_EVENT_LIFETIME = timedelta(hours=1)


class EnvironmentalCategory(StrEnum):
    OBSERVATION = "observation"
    MARINE = "marine"
    RIVER = "river"
    POST_EVENT_RECAP = "post_event_recap"


class PostEventState(StrEnum):
    CANCELLED = "cancelled"
    EXPIRED = "expired"


@dataclass(frozen=True, kw_only=True)
class EnvironmentalSelection:
    """Caller-resolved capability, relevance, scope, and repetition evidence."""

    capabilities: frozenset[FactKind]
    observation_kind_order: tuple[FactKind, ...] = ()
    observation_identities: tuple[str, ...] = ()
    marine_zone_identities: tuple[str, ...] = ()
    river_gauge_identities: tuple[str, ...] = ()
    aired_fact_ids: frozenset[UUID] = frozenset()


@dataclass(frozen=True)
class PostEventWindow:
    identity: str
    started_at: datetime
    ended_at: datetime
    observed_at: datetime
    terminal_state: PostEventState
    source: ArchiveRef


@dataclass(frozen=True)
class EnvironmentalEnrichment:
    category: EnvironmentalCategory
    text: str
    identities: tuple[str, ...]
    valid_from: datetime
    expires_at: datetime
    evidence: tuple[NarrationEvidence, ...]
    event_identity: str | None = None
    event_source: ArchiveRef | None = None


def _valid_identity(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 128 and value.isprintable()


def _valid_identities(values: object) -> bool:
    return (
        isinstance(values, tuple)
        and len(values) <= _MAX_IDENTITIES
        and all(_valid_identity(value) for value in values)
        and len(set(values)) == len(values)
    )


def _valid_capabilities(values: object) -> bool:
    return isinstance(values, frozenset) and all(isinstance(kind, FactKind) for kind in values)


def _valid_observation_order(values: object) -> bool:
    return (
        isinstance(values, tuple)
        and len(values) <= len(_OBSERVATION_KINDS)
        and len(set(values)) == len(values)
        and all(kind in _OBSERVATION_KINDS for kind in values)
    )


def _valid_fact_ids(values: object) -> bool:
    return isinstance(values, frozenset) and all(isinstance(fact_id, UUID) for fact_id in values)


def _valid_selection(selection: EnvironmentalSelection) -> bool:
    return all(
        (
            _valid_capabilities(selection.capabilities),
            _valid_observation_order(selection.observation_kind_order),
            _valid_identities(selection.observation_identities),
            _valid_identities(selection.marine_zone_identities),
            _valid_identities(selection.river_gauge_identities),
            _valid_fact_ids(selection.aired_fact_ids),
        )
    )


def _recap_valid_from(event: PostEventWindow) -> datetime:
    return max(event.ended_at, event.observed_at)


def _valid_time(value: object) -> bool:
    return isinstance(value, datetime) and aware(value)


def _valid_event_source(value: object) -> bool:
    return (
        isinstance(value, ArchiveRef)
        and value.table is ArchiveTable.ALERT_LIFECYCLE_VERSIONS
        and isinstance(value.id, UUID)
    )


def _valid_event_fields(event: PostEventWindow) -> bool:
    return all(
        (
            _valid_identity(event.identity),
            _valid_time(event.started_at),
            _valid_time(event.ended_at),
            _valid_time(event.observed_at),
            isinstance(event.terminal_state, PostEventState),
            _valid_event_source(event.source),
        )
    )


def _within_recap_lifetime(event: PostEventWindow, as_of: datetime) -> bool:
    try:
        return as_of < _recap_valid_from(event) + _POST_EVENT_LIFETIME
    except OverflowError:
        return False


def _valid_event(event: PostEventWindow, as_of: datetime) -> bool:
    return (
        _valid_event_fields(event)
        and event.started_at < event.ended_at <= event.observed_at <= as_of
        and _within_recap_lifetime(event, as_of)
    )


def _scope_rank(fact: BroadcastFact, selection: EnvironmentalSelection) -> tuple[int, int] | None:
    identity = fact.current.identity
    if fact.kind in _OBSERVATION_KINDS:
        if identity not in selection.observation_identities or fact.kind not in selection.observation_kind_order:
            return None
        return selection.observation_kind_order.index(fact.kind), selection.observation_identities.index(identity)
    if fact.kind is FactKind.MARINE_WINDS_INCREASING and identity in selection.marine_zone_identities:
        return 0, selection.marine_zone_identities.index(identity)
    if fact.kind is FactKind.RIVER_RISING and identity in selection.river_gauge_identities:
        return 0, selection.river_gauge_identities.index(identity)
    return None


def _reproduces(fact: BroadcastFact, as_of: datetime) -> bool:
    try:
        return compare_fact(fact.kind, fact.current, fact.previous, as_of=as_of).fact == fact
    except (FactInvariantError, ValueError):
        return False


def _eligible(
    fact: BroadcastFact,
    selection: EnvironmentalSelection,
    *,
    as_of: datetime,
    event: PostEventWindow | None,
) -> bool:
    if (
        fact.kind not in _ENVIRONMENTAL_KINDS
        or fact.kind not in selection.capabilities
        or fact.id in selection.aired_fact_ids
        or _scope_rank(fact, selection) is None
    ):
        return False
    if event is None:
        return _reproduces(fact, as_of)
    return event.started_at <= fact.valid_from <= event.ended_at and _reproduces(fact, fact.valid_from)


def _ranked(
    facts: tuple[BroadcastFact, ...],
    selection: EnvironmentalSelection,
    kinds: frozenset[FactKind],
) -> tuple[tuple[tuple[int, int], BroadcastFact], ...]:
    return tuple(
        (rank, fact) for fact in facts if fact.kind in kinds if (rank := _scope_rank(fact, selection)) is not None
    )


def _unique_latest(facts: tuple[BroadcastFact, ...]) -> BroadcastFact | None:
    if not facts:
        return None
    latest_at = max(fact.current.measured_at for fact in facts)
    latest = tuple(fact for fact in facts if fact.current.measured_at == latest_at)
    return latest[0] if len(latest) == 1 else None


def _preferred(
    facts: tuple[BroadcastFact, ...],
    selection: EnvironmentalSelection,
    kinds: frozenset[FactKind],
) -> BroadcastFact | None:
    ranked = _ranked(facts, selection, kinds)
    if not ranked:
        return None
    best_rank = min(rank for rank, _fact in ranked)
    return _unique_latest(tuple(fact for rank, fact in ranked if rank == best_rank))


def _same_observation_revision(
    observations: tuple[BroadcastFact, ...], anchor: BroadcastFact
) -> tuple[BroadcastFact, ...]:
    pair = anchor.current.source_id, anchor.previous.source_id
    return tuple(
        fact
        for fact in observations
        if fact.current.identity == anchor.current.identity
        and (fact.current.source_id, fact.previous.source_id) == pair
    )


def _consistent_observation_bundle(bundle: tuple[BroadcastFact, ...]) -> bool:
    revisions = {(fact.current.measured_at, fact.current.valid_until, fact.current.areas) for fact in bundle}
    return len(revisions) == 1 and len({fact.kind for fact in bundle}) == len(bundle)


def _select_observations(
    facts: tuple[BroadcastFact, ...], selection: EnvironmentalSelection
) -> tuple[BroadcastFact, ...]:
    observations = tuple(fact for fact in facts if fact.kind in _OBSERVATION_KINDS)
    anchor = _preferred(observations, selection, frozenset(_OBSERVATION_KINDS))
    if anchor is None:
        return ()
    bundle = tuple(
        sorted(
            _same_observation_revision(observations, anchor),
            key=lambda fact: selection.observation_kind_order.index(fact.kind),
        )
    )
    return bundle if _consistent_observation_bundle(bundle) else ()


def _select(
    facts: tuple[BroadcastFact, ...],
    selection: EnvironmentalSelection,
    kinds: frozenset[FactKind],
) -> BroadcastFact | None:
    return _preferred(facts, selection, kinds)


def _evidence(fact: BroadcastFact) -> NarrationEvidence:
    table = source_table(fact.kind)
    return NarrationEvidence(
        fact.kind, fact.id, ArchiveRef(table, fact.current.source_id), ArchiveRef(table, fact.previous.source_id)
    )


def _current_enrichment(
    category: EnvironmentalCategory, facts: tuple[BroadcastFact, ...]
) -> EnvironmentalEnrichment | None:
    text = " ".join(render_fact(fact) for fact in facts)
    if not facts or len(text) > _MAX_TEXT:
        return None
    return EnvironmentalEnrichment(
        category=category,
        text=text,
        identities=(facts[0].current.identity,),
        valid_from=max(fact.valid_from for fact in facts),
        expires_at=min(fact.expires_at for fact in facts),
        evidence=tuple(_evidence(fact) for fact in facts),
    )


def _valid_facts(values: object) -> bool:
    return (
        isinstance(values, tuple)
        and len(values) <= _MAX_FACTS
        and all(isinstance(fact, BroadcastFact) for fact in values)
    )


def _valid_request(
    facts: object,
    selection: EnvironmentalSelection,
    as_of: datetime,
    post_event: PostEventWindow | None,
) -> bool:
    return (
        _valid_time(as_of)
        and _valid_facts(facts)
        and _valid_selection(selection)
        and (post_event is None or _valid_event(post_event, as_of))
    )


def _eligible_facts(
    facts: tuple[BroadcastFact, ...],
    selection: EnvironmentalSelection,
    as_of: datetime,
    post_event: PostEventWindow | None,
) -> tuple[BroadcastFact, ...]:
    return tuple(set(fact for fact in facts if _eligible(fact, selection, as_of=as_of, event=post_event)))


def _optional_fact(fact: BroadcastFact | None) -> tuple[BroadcastFact, ...]:
    return () if fact is None else (fact,)


def _selected_categories(
    facts: tuple[BroadcastFact, ...], selection: EnvironmentalSelection
) -> tuple[tuple[EnvironmentalCategory, tuple[BroadcastFact, ...]], ...]:
    return (
        (EnvironmentalCategory.OBSERVATION, _select_observations(facts, selection)),
        (
            EnvironmentalCategory.MARINE,
            _optional_fact(_select(facts, selection, frozenset({FactKind.MARINE_WINDS_INCREASING}))),
        ),
        (
            EnvironmentalCategory.RIVER,
            _optional_fact(_select(facts, selection, frozenset({FactKind.RIVER_RISING}))),
        ),
    )


def _chosen_categories(
    selected: tuple[tuple[EnvironmentalCategory, tuple[BroadcastFact, ...]], ...],
) -> tuple[tuple[EnvironmentalCategory, tuple[BroadcastFact, ...]], ...]:
    return tuple((category, facts) for category, facts in selected if facts)


def _recap_facts(
    chosen: tuple[tuple[EnvironmentalCategory, tuple[BroadcastFact, ...]], ...],
) -> tuple[BroadcastFact, ...]:
    return tuple(fact for category, facts in chosen if category is not EnvironmentalCategory.MARINE for fact in facts)


def _post_event_enrichment(
    chosen: tuple[tuple[EnvironmentalCategory, tuple[BroadcastFact, ...]], ...],
    event: PostEventWindow,
) -> tuple[EnvironmentalEnrichment, ...]:
    facts = _recap_facts(chosen)
    if not facts:
        return ()
    text = "Post-event recap. " + " ".join(render_fact(fact) for fact in facts)
    if len(text) > _MAX_TEXT:
        return ()
    valid_from = _recap_valid_from(event)
    return (
        EnvironmentalEnrichment(
            category=EnvironmentalCategory.POST_EVENT_RECAP,
            text=text,
            identities=tuple(dict.fromkeys(fact.current.identity for fact in facts)),
            valid_from=valid_from,
            expires_at=valid_from + _POST_EVENT_LIFETIME,
            evidence=tuple(_evidence(fact) for fact in facts),
            event_identity=event.identity,
            event_source=event.source,
        ),
    )


def _current_enrichments(
    chosen: tuple[tuple[EnvironmentalCategory, tuple[BroadcastFact, ...]], ...],
) -> tuple[EnvironmentalEnrichment, ...]:
    return tuple(
        enrichment for category, facts in chosen if (enrichment := _current_enrichment(category, facts)) is not None
    )


def build_environmental_enrichments(
    facts: tuple[BroadcastFact, ...],
    *,
    selection: EnvironmentalSelection,
    as_of: datetime,
    post_event: PostEventWindow | None = None,
) -> tuple[EnvironmentalEnrichment, ...]:
    """Select bounded optional narration from explicit P5-03 facts without I/O.

    Scope and capability are caller-owned. Current results retain fact validity.
    Post-event facts are revalidated at their original effective time and form
    one short-lived recap; this does not imply an all-clear.
    """
    if not _valid_request(facts, selection, as_of, post_event):
        return ()
    chosen = _chosen_categories(_selected_categories(_eligible_facts(facts, selection, as_of, post_event), selection))
    return _post_event_enrichment(chosen, post_event) if post_event is not None else _current_enrichments(chosen)
