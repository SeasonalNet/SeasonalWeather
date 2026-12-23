"""Evidence-backed maturity classification for the modernization release gate."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class MaturityAssessmentError(ValueError):
    """Raised when a maturity assessment cannot support its requested claim."""


class MaturityLevel(StrEnum):
    EXPERIMENTAL = "experimental"
    BETA = "beta"
    STABLE = "stable"


class CriterionStatus(StrEnum):
    PASSED = "passed"
    FAIL = "fail"
    NOT_ASSESSED = "not_assessed"


_LEVEL_ORDER = {
    MaturityLevel.EXPERIMENTAL: 0,
    MaturityLevel.BETA: 1,
    MaturityLevel.STABLE: 2,
}


@dataclass(frozen=True)
class EvidenceRecord:
    """A durable, reviewable pointer supporting one or more criteria."""

    evidence_id: str
    summary: str
    source: str

    def __post_init__(self) -> None:
        if not self.evidence_id.strip() or not self.summary.strip() or not self.source.strip():
            raise MaturityAssessmentError("evidence_id, summary, and source are required")


@dataclass(frozen=True)
class MaturityCriterion:
    """One §40 criterion and the evidence needed to review it."""

    key: str
    level: MaturityLevel
    description: str
    status: CriterionStatus = CriterionStatus.NOT_ASSESSED
    evidence_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.key.strip() or not self.description.strip():
            raise MaturityAssessmentError("criterion key and description are required")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise MaturityAssessmentError(f"duplicate evidence links for criterion {self.key}")


@dataclass(frozen=True)
class MaturityResult:
    """The review result, including visible unmet criteria."""

    highest_eligible: MaturityLevel | None
    unmet_by_level: tuple[tuple[MaturityLevel, tuple[str, ...]], ...]

    def unmet(self, level: MaturityLevel) -> tuple[str, ...]:
        return dict(self.unmet_by_level).get(level, ())


@dataclass(frozen=True)
class MaturityAssessment:
    """Immutable evidence and criteria used to make a maturity claim."""

    criteria: tuple[MaturityCriterion, ...]
    evidence: tuple[EvidenceRecord, ...]
    known_limitations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        keys = [criterion.key for criterion in self.criteria]
        if len(set(keys)) != len(keys):
            raise MaturityAssessmentError("criterion keys must be unique")
        evidence_ids = [record.evidence_id for record in self.evidence]
        if len(set(evidence_ids)) != len(evidence_ids):
            raise MaturityAssessmentError("evidence IDs must be unique")
        if any(not limitation.strip() for limitation in self.known_limitations):
            raise MaturityAssessmentError("known limitations cannot be blank")
        missing = sorted(
            {evidence_id for criterion in self.criteria for evidence_id in criterion.evidence_ids} - set(evidence_ids)
        )
        if missing:
            raise MaturityAssessmentError(f"criteria link unknown evidence: {', '.join(missing)}")

    def evaluate(self) -> MaturityResult:
        """Return the highest level whose mandatory criteria all pass."""
        unmet_by_level: list[tuple[MaturityLevel, tuple[str, ...]]] = []
        eligible: list[MaturityLevel] = []
        for level in MaturityLevel:
            required = tuple(
                criterion for criterion in self.criteria if _LEVEL_ORDER[criterion.level] <= _LEVEL_ORDER[level]
            )
            unmet = tuple(
                criterion.key
                for criterion in required
                if criterion.status is not CriterionStatus.PASSED or not criterion.evidence_ids
            )
            if not required:
                unmet = ("no-criteria",)
            unmet_by_level.append((level, unmet))
            if not unmet:
                eligible.append(level)
        return MaturityResult(eligible[-1] if eligible else None, tuple(unmet_by_level))

    def assert_level(self, level: MaturityLevel) -> MaturityLevel:
        """Assert a level only when every required criterion has linked evidence."""
        if level in (MaturityLevel.EXPERIMENTAL, MaturityLevel.BETA) and not self.known_limitations:
            raise MaturityAssessmentError(f"{level.value} classification requires visible known limitations")
        unmet = self.evaluate().unmet(level)
        if unmet:
            raise MaturityAssessmentError(
                f"{level.value} classification lacks evidence or passing criteria: {', '.join(unmet)}"
            )
        return level


def default_criteria() -> tuple[MaturityCriterion, ...]:
    """Return the complete Revision 11 §40 checklist with no assertions pre-filled."""
    criteria = (
        ("schema-stability", MaturityLevel.EXPERIMENTAL, "Schema changes frequently"),
        ("archive-rebuild-allowance", MaturityLevel.EXPERIMENTAL, "Archive may be rebuilt"),
        ("default-feature-state", MaturityLevel.EXPERIMENTAL, "Features are disabled by default"),
        (
            "recovery-development-state",
            MaturityLevel.EXPERIMENTAL,
            "Recovery behavior remains under active development",
        ),
        ("forward-migrations", MaturityLevel.BETA, "Forward migrations are tested"),
        ("outbox-replay", MaturityLevel.BETA, "Outbox replay is reliable"),
        ("bounded-backfill", MaturityLevel.BETA, "Backfill is bounded"),
        ("stable-deduplication", MaturityLevel.BETA, "Deduplication is stable"),
        ("postgis-import-validation", MaturityLevel.BETA, "PostGIS imports are validated"),
        ("recurring-outage-tests", MaturityLevel.BETA, "Outage tests recur"),
        ("restore-procedure", MaturityLevel.BETA, "A restore procedure is documented"),
        ("long-running-no-corruption", MaturityLevel.STABLE, "Long-running software-owned operation has no corruption"),
        ("broadcast-continuity", MaturityLevel.STABLE, "A PostgreSQL outage does not silence basic broadcasting"),
        ("reconnect-catch-up", MaturityLevel.STABLE, "Reconnect and outbox catch-up are reliable"),
        ("point-in-time-recovery", MaturityLevel.STABLE, "Point-in-time recovery is tested"),
        ("full-restore", MaturityLevel.STABLE, "Full restore is tested"),
        (
            "realistic-migration-upgrade",
            MaturityLevel.STABLE,
            "Migration upgrades are tested against realistic archive sizes",
        ),
        ("rollback-strategy", MaturityLevel.STABLE, "Rollback strategy is documented"),
        ("postgis-rollback", MaturityLevel.STABLE, "PostGIS dataset rollback is tested"),
        ("forecast-alert-comparisons", MaturityLevel.STABLE, "Forecast and alert comparisons are verified"),
        ("no-historical-warning-replay", MaturityLevel.STABLE, "Historical warnings are not unexpectedly replayed"),
        ("monitoring-alerting", MaturityLevel.STABLE, "Monitoring and alerting are complete"),
        ("operational-runbooks", MaturityLevel.STABLE, "Operational runbooks exist"),
        (
            "quality-and-architecture",
            MaturityLevel.STABLE,
            "Quality baselines, architecture ownership, bypass expiry, and the all-phase architecture suite are acceptable",
        ),
        ("known-limitations", MaturityLevel.STABLE, "Known limitations are documented"),
    )
    return tuple(MaturityCriterion(key, level, description) for key, level, description in criteria)
