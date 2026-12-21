from __future__ import annotations

import ast
import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import pytest

from seasonalweather.database import SeasonalDatabase
from seasonalweather.database.alerts import AlertStateRepository
from seasonalweather.database.archive_replication import ArchiveReplication
from seasonalweather.database.postgresql_archive import ArchiveRecord, PostgresArchiveRepository
from seasonalweather.diagnostics.bindings import FOUNDATION_CODES
from seasonalweather.runtime_diagnostics.models import CorrelationContext, DiagnosticRole
from seasonalweather.runtime_diagnostics.repository import OccurrenceRepository
from seasonalweather.runtime_diagnostics.service import RuntimeDiagnosticService
from seasonalweather.runtime_diagnostics.sink import RuntimeDiagnosticSink

MATRIX_DOCUMENT = Path("docs/p6-02-postgresql-outbox-failure-matrix.md")
SCENARIO_EVIDENCE = {
    "postgresql-unavailable-startup": (
        "tests/test_p4_01_postgresql_preflight.py",
        "test_connection_failure_is_bounded_and_emits_redacted_diagnostic",
    ),
    "write-disconnect": (
        "tests/test_p4_04_archive_outbox.py",
        "test_outage_restart_partial_failure_and_lost_ack_catch_up",
    ),
    "postgresql-restart": (
        "tests/test_p4_04_archive_outbox.py",
        "test_outage_restart_partial_failure_and_lost_ack_catch_up",
    ),
    "tls-failure": (
        "tests/test_p4_01_postgresql_preflight.py",
        "test_transport_and_clock_failures_degrade_optional_archive",
    ),
    "authentication-failure": (
        "tests/test_p4_01_postgresql_preflight.py",
        "test_connection_failure_is_bounded_and_emits_redacted_diagnostic",
    ),
    "privilege-failure": (
        "tests/test_p4_01_postgresql_preflight.py",
        "test_preflight_authorization_probes",
    ),
    "migration-lock-contention": (
        "tests/test_p4_02_postgresql_migrations.py",
        "test_advisory_lock_serializes_concurrent_attempts",
    ),
    "interrupted-migration": (
        "tests/test_p4_02_postgresql_migrations.py",
        "test_interrupted_migration_rolls_back_and_can_be_retried",
    ),
    "outbox-backlog-growth": (
        "tests/test_p4_04_archive_outbox.py",
        "test_outage_restart_partial_failure_and_lost_ack_catch_up",
    ),
    "extended-outage-replay": (
        "tests/test_p4_04_archive_outbox.py",
        "test_outage_restart_partial_failure_and_lost_ack_catch_up",
    ),
    "duplicate-delivery": (
        "tests/test_p4_05_product_reconciliation.py",
        "test_repeated_cross_source_and_conflicting_deliveries",
    ),
    "conflicting-product-versions": (
        "tests/test_p4_05_product_reconciliation.py",
        "test_repeated_cross_source_and_conflicting_deliveries",
    ),
    "clock-skew": (
        "tests/test_p4_01_postgresql_preflight.py",
        "test_transport_and_clock_failures_degrade_optional_archive",
    ),
    "disk-full": (
        "tests/test_p4_07_disk_pressure.py",
        "test_sqlite_full_keeps_prior_alert_and_outbox_checkpoint",
    ),
    "partial-archive-write": (
        "tests/test_p4_03_postgresql_archive.py",
        "test_repository_rolls_back_entire_batch_on_failure",
    ),
}


class _RecoveringArchive:
    def __init__(self, *, failures: int) -> None:
        self.failures = failures
        self.attempts = 0
        self.committed: dict[object, ArchiveRecord] = {}

    def replay_many(self, records: Sequence[ArchiveRecord]) -> None:
        self.attempts += 1
        if self.attempts <= self.failures:
            raise OSError("postgresql unavailable")
        for record in records:
            _ = self.committed.setdefault(record.id, record)


def _test_functions(path: str) -> set[str]:
    tree = ast.parse(Path(path).read_text(encoding="utf-8"), filename=path)
    return {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_failure_matrix_names_live_automated_evidence() -> None:
    assert len(SCENARIO_EVIDENCE) == 15
    for path, function in SCENARIO_EVIDENCE.values():
        assert function in _test_functions(path), f"Missing matrix evidence: {path}::{function}"


def test_failure_matrix_document_declares_outcomes_and_live_boundary() -> None:
    text = MATRIX_DOCUMENT.read_text(encoding="utf-8")
    for scenario, (path, function) in SCENARIO_EVIDENCE.items():
        assert f"`{scenario}`" in text
        assert f"{path}::{function}" in text
    for contract in (
        "Service behavior",
        "Readiness",
        "Diagnostic",
        "Retry and backlog",
        "Recovery",
        "make phase4-docker-gate",
        "SWDB",
        "SWGEO",
        "SWFACT",
    ):
        assert contract in text


def test_continuous_outage_has_one_swdb_root_and_idempotent_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = SeasonalDatabase(path=str(tmp_path / "state.sqlite3"))
    state.archive_outbox_enabled = True
    alerts = AlertStateRepository(state)
    alerts.replace_active_alerts([{"id": "during-outage"}])

    diagnostic_database = SeasonalDatabase(path=str(tmp_path / "diagnostics.sqlite3"))
    diagnostic_database.bootstrap()
    occurrences = OccurrenceRepository(diagnostic_database)
    service = RuntimeDiagnosticService(occurrences)
    service.initialize()
    sink = RuntimeDiagnosticSink(
        service,
        CorrelationContext(
            role=DiagnosticRole.CONTROLLER,
            instance_id="p6-02-matrix",
            component="test",
            build_identity="test-build",
        ),
        codes={key: code for key, code in FOUNDATION_CODES.items() if key.startswith("database.")},
    )
    archive = _RecoveringArchive(failures=4)
    replication = ArchiveReplication(state, cast(PostgresArchiveRepository, cast(object, archive)))
    delays: list[float] = []

    async def sleep(delay: float) -> None:
        delays.append(delay)
        if not replication.retrying:
            raise asyncio.CancelledError

    monkeypatch.setattr("seasonalweather.database.archive_replication.asyncio.sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(replication.run(diagnostic_sink=sink))

    active = occurrences.active()
    assert delays == [1, 2, 4, 8, 1]
    assert replication.backlog() == {"outbox_pending": 0, "outbox_oldest_at": None}
    assert len(archive.committed) == 1
    assert len(active) == 1
    assert active[0].code == "SWDB3001"
    assert active[0].count == 1
    assert not any(item.code.startswith(("SWGEO", "SWFACT")) for item in active)
