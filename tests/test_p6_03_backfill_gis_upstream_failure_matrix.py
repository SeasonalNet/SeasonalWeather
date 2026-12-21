from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from seasonalweather.database.geographic import GeographicFeature, GeographicInputError
from seasonalweather.database.postgresql_archive import ArchiveTable
from seasonalweather.database.recent_backfill import RecoveryResource, recover_recent
from seasonalweather.diagnostics.bindings import FOUNDATION_CODES

MATRIX_DOCUMENT = Path("docs/p6-03-backfill-gis-upstream-failure-matrix.md")
SCENARIO_EVIDENCE = {
    "backfill-api-failure": ("tests/test_p4_06_recent_backfill.py", "test_recovery_retries_then_continues"),
    "backfill-throttling": ("tests/test_p4_06_recent_backfill.py", "test_recovery_retries_then_continues"),
    "malformed-cap-geometry": (
        "tests/test_p5_01_geographic_data.py",
        "test_geographic_import_distinguishes_postgis_parser_rejection_from_other_internal_errors",
    ),
    "invalid-gis-update": (
        "tests/test_p5_02_geographic_validation.py",
        "test_promotion_rejects_invalid_candidate_without_active_mutation",
    ),
    "missing-postgis-extension": (
        "tests/test_p4_01_postgresql_preflight.py",
        "test_postgis_preflight_diagnostic",
    ),
    "stale-dataset": (
        "tests/test_p5_02_geographic_validation.py",
        "test_validation_compares_against_current_active_predecessor",
    ),
    "interrupted-import": (
        "tests/test_p5_01_geographic_data.py",
        "test_geographic_import_rolls_back_all_rows_on_feature_failure",
    ),
    "feature-count-anomaly": (
        "tests/test_p5_02_geographic_validation.py",
        "test_staged_validation_blocks_bad_geometry_srid_and_implausible_counts",
    ),
    "rollback-to-prior-geography": (
        "tests/test_p5_02_geographic_validation.py",
        "test_rollback_reactivates_retained_version_transactionally",
    ),
    "insufficient-enrichment-history": (
        "tests/test_p5_03_broadcast_facts.py",
        "test_archive_computation_replay_and_diagnostic_boundaries",
    ),
    "cap-source-failure": (
        "tests/test_runtime_diagnostic_emission.py",
        "test_cap_poll_failure_promotes_source_diagnostic",
    ),
}


def _test_functions(path: str) -> set[str]:
    tree = ast.parse(Path(path).read_text(encoding="utf-8"), filename=path)
    return {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_failure_matrix_names_live_automated_evidence() -> None:
    assert len(SCENARIO_EVIDENCE) == 11
    for path, function in SCENARIO_EVIDENCE.values():
        assert function in _test_functions(path), f"Missing matrix evidence: {path}::{function}"


def test_failure_matrix_document_declares_ownership_and_recovery() -> None:
    text = MATRIX_DOCUMENT.read_text(encoding="utf-8")
    for scenario, (path, function) in SCENARIO_EVIDENCE.items():
        assert f"`{scenario}`" in text
        assert f"{path}::{function}" in text
    for contract in (
        "Bounded and resumable backfills",
        "Geographic admission and activation",
        "Facts and upstream ownership",
        "Rollback and live boundary",
        "SWCAP3001",
        "SWDB2001",
        "SWDB3001",
        "SWFACT4001",
        "SWFACT5001",
        "SWGEO1001",
        "SWGEO2001",
        "make phase4-docker-gate",
    ):
        assert contract in text


def test_recovery_is_bounded_and_continues_after_an_exhausted_resource(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    failed = AsyncMock(side_effect=RuntimeError("upstream throttled"))
    successful = AsyncMock(return_value={"name": "good"})
    save = Mock()
    monkeypatch.setattr("seasonalweather.database.recent_backfill.archive_snapshot", save)
    resources = [RecoveryResource("failed", ArchiveTable.OBSERVATION_SAMPLES, failed)] + [
        RecoveryResource(f"resource-{index}", ArchiveTable.OBSERVATION_SAMPLES, successful) for index in range(32)
    ]

    asyncio.run(recover_recent(Mock(), resources))

    assert failed.await_count == 2
    assert successful.await_count == 31
    assert save.call_count == 31


def test_malformed_geography_is_rejected_at_admission_with_geo_ownership() -> None:
    with pytest.raises(GeographicInputError) as exc:
        _ = GeographicFeature(source_feature_id="source", geometry_wkt=" ")

    assert exc.value.diagnostic.code == FOUNDATION_CODES["geography.invalid_input"]
    assert exc.value.diagnostic.code == "SWGEO1001"
    assert not any(exc.value.diagnostic.code.startswith(prefix) for prefix in ("SWDB", "SWFACT", "SWCAP"))
