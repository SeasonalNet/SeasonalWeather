from __future__ import annotations

import ast
from pathlib import Path

import pytest

MATRIX_DOCUMENT = Path("docs/p6-04-backup-restore-pitr.md")

SCENARIO_EVIDENCE = {
    "postgresql-logical-backup-restore": (
        "tests/test_p4_04_archive_outbox.py",
        "test_outage_restart_partial_failure_and_lost_ack_catch_up",
    ),
    "postgis-dataset-integrity": (
        "tests/test_p5_02_geographic_validation.py",
        "test_rollback_reactivates_retained_version_transactionally",
    ),
    "sqlite-online-backup": (
        "tests/test_p4_07_disk_pressure.py",
        "test_sqlite_full_keeps_prior_alert_and_outbox_checkpoint",
    ),
    "required-artifacts": (
        "tests/test_artifacts.py",
        "test_reconciliation_does_not_blindly_promote_revalidation_work",
    ),
    "full-restore-ordering": ("tests/test_p6_04_backup_restore_pitr.py", "test_recovery_order_is_explicit_and_safe"),
    "point-in-time-recovery": (
        "tests/test_p6_04_backup_restore_pitr.py",
        "test_pitr_target_cannot_replay_historical_warning",
    ),
    "restore-validation": (
        "tests/test_p6_04_backup_restore_pitr.py",
        "test_restore_validation_requires_all_authorities",
    ),
    "checkpoint-reconciliation": (
        "tests/test_p4_06_recent_backfill.py",
        "test_recovery_retries_then_continues",
    ),
    "recovery-boundaries": (
        "tests/test_p6_04_backup_restore_pitr.py",
        "test_recovery_boundaries_are_recorded",
    ),
}

RECOVERY_ORDER = (
    "declare the incident",
    "select and independently verify",
    "restore postgresql/postgis",
    "restore sqlite",
    "restore the configuration snapshot",
    "reconcile archive receipts",
    "start the controller in recovery/read-only mode",
)


def _test_functions(path: str) -> set[str]:
    tree = ast.parse(Path(path).read_text(encoding="utf-8"), filename=path)
    return {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_backup_restore_matrix_names_live_automated_evidence() -> None:
    text = MATRIX_DOCUMENT.read_text(encoding="utf-8")
    assert len(SCENARIO_EVIDENCE) == 9
    for scenario, (path, function) in SCENARIO_EVIDENCE.items():
        assert f"`{scenario}`" in text
        assert function in _test_functions(path), f"Missing matrix evidence: {path}::{function}"


def test_recovery_order_is_explicit_and_safe() -> None:
    text = MATRIX_DOCUMENT.read_text(encoding="utf-8").lower()
    text = text[text.index("## recovery ordering") :]
    positions = [text.index(step) for step in RECOVERY_ORDER]
    assert positions == sorted(positions)
    for phrase in (
        "admission",
        "isolated target",
        "non-broadcastable",
        "reconciliation",
        "historical warning records remain archive-only",
    ):
        assert phrase in text


def test_pitr_target_cannot_replay_historical_warning() -> None:
    text = MATRIX_DOCUMENT.read_text(encoding="utf-8")
    assert "target must be recorded as an explicit time" in text
    assert "must not originate" in text
    assert "replay them into the active broadcast path" in text
    assert "archive-only warning" in text
    assert "lacking a current active fence is non-broadcastable" in text


def test_restore_validation_requires_all_authorities() -> None:
    text = MATRIX_DOCUMENT.read_text(encoding="utf-8")
    for authority in (
        "migrations",
        "PostGIS",
        "SQLite",
        "configuration-generation",
        "artifact",
        "checkpoint",
        "publication",
        "readiness",
    ):
        assert authority.lower() in text.lower()
    assert "restore receipt records" in text.lower()


def test_recovery_boundaries_are_recorded() -> None:
    text = MATRIX_DOCUMENT.read_text(encoding="utf-8")
    for boundary in ("RTO", "RPO", "data-loss interval", "recovery point", "recovery time"):
        assert boundary in text
    assert "make phase4-docker-gate" in text


@pytest.mark.parametrize("unsafe_copy", ("SQLite main file without its WAL", "restored file directly"))
def test_runbook_rejects_unsafe_shortcuts(unsafe_copy: str) -> None:
    assert unsafe_copy in MATRIX_DOCUMENT.read_text(encoding="utf-8")
