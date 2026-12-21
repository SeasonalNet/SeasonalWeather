from __future__ import annotations

import ast
from pathlib import Path

from seasonalweather.database import SeasonalDatabase
from seasonalweather.diagnostics.bindings import RUNTIME_CODES
from seasonalweather.runtime_diagnostics.models import (
    CorrelationContext,
    DiagnosticRole,
    PromotionReason,
    thaw_json,
)
from seasonalweather.runtime_diagnostics.repository import MAX_TRANSITIONS_PER_OCCURRENCE, OccurrenceRepository
from seasonalweather.runtime_diagnostics.service import RuntimeDiagnosticService

RUNBOOK = Path("docs/p6-05-upgrade-rollback-soak.md")
TEST_MODULE = Path("tests/test_p6_05_upgrade_rollback_soak.py")

SCENARIOS = (
    "realistic archive migration",
    "software upgrade",
    "schema rollback",
    "version rollback",
    "container restart during replication",
    "host reboot",
    "backlog accumulation/catch-up",
    "continuous ingest",
    "repeated cycle regeneration",
    "long-running TTS",
    "worker/controller reconnect",
    "capability degradation/recovery",
    "diagnostic occurrence growth",
    "architecture-exception stability",
)


def _service(tmp_path: Path) -> RuntimeDiagnosticService:
    database = SeasonalDatabase(path=str(tmp_path / "diagnostics.sqlite3"))
    database.bootstrap()
    service = RuntimeDiagnosticService(OccurrenceRepository(database))
    service.initialize()
    return service


def _diagnostic(service: RuntimeDiagnosticService, component: str):
    return service.build(
        code=RUNTIME_CODES["optional_task_degraded"],
        context=CorrelationContext(
            role=DiagnosticRole.CONTROLLER,
            instance_id="controller_00000001",
            component=component,
            reason_code="dependency_degraded",
        ),
        message="A dependency-backed task is degraded.",
        operational_effect="The dependent capability is unavailable.",
        recovery_action="Restore the dependency and wait for fresh qualification.",
        promotion_reason=PromotionReason.DEGRADATION,
    )


def test_matrix_covers_upgrade_and_rollback_scenarios() -> None:
    text = RUNBOOK.read_text(encoding="utf-8")
    assert all(scenario in text for scenario in SCENARIOS)
    assert "tests/test_p6_05_upgrade_rollback_soak.py::test_matrix_covers_upgrade_and_rollback_scenarios" in text


def test_upgrade_and_rollback_keep_p6_04_safety_boundaries() -> None:
    text = RUNBOOK.read_text(encoding="utf-8").lower()
    for phrase in (
        "isolated disposable target",
        "never test a downgrade over the source database",
        "historical-warning replay",
        "non-broadcastable",
        "configuration generation",
        "reconcile archive, outbox",
        "rto/rpo",
    ):
        assert phrase in text


def test_cross_namespace_diagnostic_flapping_is_bounded(tmp_path: Path) -> None:
    service = _service(tmp_path)
    database = service.repository.database
    root = _diagnostic(service, "database-recovery")
    downstream = _diagnostic(service, "geographic-capability")

    for _ in range(96):
        _ = service.promote(root)
        _ = service.promote(downstream)

    active = service.repository.active(limit=10)
    assert len(active) == 2
    components = set()
    for item in active:
        context = thaw_json(item.latest_instance["context"])
        assert isinstance(context, dict)
        component = context.get("component")
        assert isinstance(component, str)
        components.add(component)
    assert components == {"database-recovery", "geographic-capability"}
    with database.connect() as connection:
        transition_count = int(connection.execute("SELECT COUNT(*) FROM diagnostic_transitions").fetchone()[0])
    assert transition_count <= 2 * MAX_TRANSITIONS_PER_OCCURRENCE
    assert all(item.count == 96 for item in active)


def test_matrix_documents_quality_and_exception_gate() -> None:
    text = RUNBOOK.read_text(encoding="utf-8").lower()
    assert "make quality" in text
    assert "architecture exceptions" in text
    assert "no new exception" in text
    assert "no same-process bypass" in text
    assert "bounded transition history" in text


def test_runbook_test_functions_are_real() -> None:
    tree = ast.parse(TEST_MODULE.read_text(encoding="utf-8"), filename=str(TEST_MODULE))
    names = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    assert {
        "test_matrix_covers_upgrade_and_rollback_scenarios",
        "test_cross_namespace_diagnostic_flapping_is_bounded",
        "test_matrix_documents_quality_and_exception_gate",
    } <= names
