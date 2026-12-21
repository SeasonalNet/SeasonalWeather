from __future__ import annotations

from pathlib import Path

import pytest

from seasonalweather.maturity import (
    CriterionStatus,
    EvidenceRecord,
    MaturityAssessment,
    MaturityAssessmentError,
    MaturityCriterion,
    MaturityLevel,
    default_criteria,
)

ROOT = Path(__file__).resolve().parents[1]


def _criterion(key: str, level: MaturityLevel, status: CriterionStatus, evidence_id: str = "ev-1") -> MaturityCriterion:
    return MaturityCriterion(key, level, key, status, (evidence_id,))


def test_documentation_exposes_reviewable_classification_contract() -> None:
    document = (ROOT / "docs/maturity-classification.md").read_text()
    for phrase in ("linked evidence", "Experimental", "Beta", "Stable", "known limitations", "assert_level()"):
        assert phrase in document


def test_default_checklist_covers_all_revision_11_maturity_levels() -> None:
    criteria = default_criteria()
    assert len(criteria) == 25
    assert {criterion.level for criterion in criteria} == set(MaturityLevel)
    assert criteria[-1].key == "known-limitations"


def test_assessment_rejects_unresolved_evidence_links() -> None:
    with pytest.raises(MaturityAssessmentError, match="unknown evidence"):
        _ = MaturityAssessment(
            (_criterion("outbox-replay", MaturityLevel.BETA, CriterionStatus.PASSED, "missing"),),
            (EvidenceRecord("ev-1", "result", "tests/test_outbox.py"),),
            ("replay is still bounded",),
        )


def test_classification_requires_linked_passing_evidence() -> None:
    assessment = MaturityAssessment(
        (_criterion("outbox-replay", MaturityLevel.BETA, CriterionStatus.NOT_ASSESSED),),
        (EvidenceRecord("ev-1", "result", "tests/test_outbox.py"),),
        ("restore is not yet exercised",),
    )
    assert assessment.evaluate().highest_eligible is None
    with pytest.raises(MaturityAssessmentError, match="lacks evidence"):
        _ = assessment.assert_level(MaturityLevel.BETA)


def test_beta_requires_visible_limitations() -> None:
    assessment = MaturityAssessment(
        (_criterion("outbox-replay", MaturityLevel.BETA, CriterionStatus.PASSED),),
        (EvidenceRecord("ev-1", "replay passed", "tests/test_outbox.py"),),
    )
    with pytest.raises(MaturityAssessmentError, match="known limitations"):
        _ = assessment.assert_level(MaturityLevel.BETA)


def test_stable_requires_every_criterion_at_or_below_stable() -> None:
    criteria = (
        _criterion("forward-migrations", MaturityLevel.BETA, CriterionStatus.PASSED),
        _criterion("full-restore", MaturityLevel.STABLE, CriterionStatus.PASSED, "ev-2"),
        _criterion("monitoring-alerting", MaturityLevel.STABLE, CriterionStatus.FAIL, "ev-3"),
    )
    assessment = MaturityAssessment(
        criteria,
        (
            EvidenceRecord("ev-1", "migration passed", "reports/migrations.md"),
            EvidenceRecord("ev-2", "restore passed", "reports/restore.md"),
            EvidenceRecord("ev-3", "alert gap recorded", "reports/monitoring.md"),
        ),
        ("monitoring alert coverage remains incomplete",),
    )
    assert assessment.evaluate().highest_eligible is MaturityLevel.BETA
    assert assessment.evaluate().unmet(MaturityLevel.STABLE) == ("monitoring-alerting",)
    with pytest.raises(MaturityAssessmentError, match="monitoring-alerting"):
        _ = assessment.assert_level(MaturityLevel.STABLE)
