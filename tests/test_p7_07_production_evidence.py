"""Portable, offline validation tests for the P7-07 evidence tooling.

These tests never contact a live deployment. They build synthetic
evidence directories in temporary paths and exercise the validator,
the receipt semantics, the CLI, and the documentation consistency.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from pathlib import Path

import pytest

from tools.p7_07_evidence import (
    COVERAGE_DIMENSIONS,
    EvidenceError,
    Manifest,
    Receipt,
    main,
    matrix_families,
    registered_families,
    validate_evidence_dir,
)

BASE_TIME = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)
REPO_ROOT = Path(__file__).resolve().parents[1]
DOC_PATH = REPO_ROOT / "docs" / "p7-07-production-evidence.md"


def _manifest_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema_version": "seasonalweather.p7-07-evidence.v1",
        "deployment": "test-deployment",
        "workload": "production",
        "scrape_interval_seconds": 1800,
        "policy": {
            "min_duration_seconds": 86_400,
            "max_gap_seconds": 3_600,
            "min_samples": 2,
        },
    }
    payload.update(overrides)
    return payload


def _write_snapshot(
    samples_dir: Path,
    timestamp: dt.datetime,
    families: list[str],
) -> Path:
    samples_dir.mkdir(parents=True, exist_ok=True)
    path = samples_dir / f"{timestamp.strftime('%Y%m%dT%H%M%SZ')}.prom"
    body = "\n".join(f"{family} 0" for family in families)
    _ = path.write_text(body + "\n", encoding="utf-8")
    return path


def _write_manifest(evidence_dir: Path, payload: dict[str, object]) -> None:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    _ = (evidence_dir / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")


def _build_full_period_dir(
    evidence_dir: Path,
    *,
    snapshots: int = 49,
    interval_seconds: int = 1800,
    families: list[str] | None = None,
    manifest_overrides: dict[str, object] | None = None,
) -> Path:
    all_families = families if families is not None else sorted(matrix_families())
    _write_manifest(evidence_dir, _manifest_payload(**(manifest_overrides or {})))
    for index in range(snapshots):
        _ = _write_snapshot(
            evidence_dir / "samples",
            BASE_TIME + dt.timedelta(seconds=index * interval_seconds),
            all_families,
        )
    return evidence_dir


def test_every_matrix_family_is_registered() -> None:
    registry = registered_families()
    missing = sorted(matrix_families() - registry)
    assert missing == []


def test_dimension_names_are_unique() -> None:
    names = [dimension.name for dimension in COVERAGE_DIMENSIONS]
    assert len(names) == len(set(names)) == 11


def test_happy_path_produces_complete_receipt(tmp_path: Path) -> None:
    evidence_dir = _build_full_period_dir(tmp_path / "evidence")
    receipt = validate_evidence_dir(evidence_dir)

    assert receipt.workload == "production"
    assert receipt.deployment == "test-deployment"
    assert receipt.measured_window.sample_count == 49
    assert receipt.measured_window.span_seconds == pytest.approx(86_400.0)
    assert receipt.measured_window.max_observed_gap_seconds == pytest.approx(1800.0)
    assert receipt.production_validation_claim is False
    assert receipt.dimensions_fully_observed is True
    assert all(entry.status == "covered" for entry in receipt.coverage.values())
    assert set(receipt.coverage) == {d.name for d in COVERAGE_DIMENSIONS}

    expected_uncited = registered_families() - matrix_families()
    assert receipt.uncited_registry_families == sorted(expected_uncited)

    manifest_hash = hashlib.sha256((evidence_dir / "manifest.json").read_bytes()).hexdigest()
    assert receipt.artifacts["manifest.json"] == manifest_hash
    for snapshot in (evidence_dir / "samples").iterdir():
        digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()
        assert receipt.artifacts[snapshot.name] == digest


def test_receipt_round_trips_through_json(tmp_path: Path) -> None:
    evidence_dir = _build_full_period_dir(tmp_path / "evidence")
    receipt = validate_evidence_dir(evidence_dir)
    restored = Receipt.model_validate_json(json.dumps(receipt.model_dump(mode="json")))
    assert restored == receipt


def test_manifest_rejects_synthetic_workload(tmp_path: Path) -> None:
    evidence_dir = _build_full_period_dir(tmp_path / "evidence", manifest_overrides={"workload": "synthetic"})
    with pytest.raises(EvidenceError, match="manifest"):
        _ = validate_evidence_dir(evidence_dir)
    with pytest.raises(ValueError):
        _ = Manifest.model_validate(_manifest_payload(workload="synthetic"))


def test_span_shorter_than_policy_fails(tmp_path: Path) -> None:
    evidence_dir = _build_full_period_dir(tmp_path / "evidence", snapshots=3, interval_seconds=1800)
    with pytest.raises(EvidenceError, match="shorter than the policy minimum"):
        _ = validate_evidence_dir(evidence_dir)


def test_snapshot_gap_beyond_policy_fails(tmp_path: Path) -> None:
    evidence_dir = _build_full_period_dir(tmp_path / "evidence", snapshots=2, interval_seconds=3600)
    _ = _write_snapshot(
        evidence_dir / "samples",
        BASE_TIME + dt.timedelta(hours=25),
        sorted(matrix_families()),
    )
    with pytest.raises(EvidenceError, match="exceeds the policy maximum"):
        _ = validate_evidence_dir(evidence_dir)


def test_too_few_samples_fails(tmp_path: Path) -> None:
    policy = {
        "min_duration_seconds": 86_400,
        "max_gap_seconds": 3_600,
        "min_samples": 100,
    }
    evidence_dir = _build_full_period_dir(tmp_path / "evidence", manifest_overrides={"policy": policy})
    with pytest.raises(EvidenceError, match="policy requires at least"):
        _ = validate_evidence_dir(evidence_dir)


def test_uncovered_dimension_without_ledger_gap_fails(tmp_path: Path) -> None:
    outbound = [
        "seasonalweather_outbound_requests_total",
        "seasonalweather_outbound_request_duration_seconds",
    ]
    evidence_dir = _build_full_period_dir(
        tmp_path / "evidence",
        snapshots=49,
        interval_seconds=1800,
        families=outbound,
    )
    with pytest.raises(EvidenceError, match="database_load") as excinfo:
        _ = validate_evidence_dir(evidence_dir)
    assert any("no ledgered gap" in reason for reason in excinfo.value.reasons)


def test_ledgered_gap_marks_dimension_documented(tmp_path: Path) -> None:
    outbound = [
        "seasonalweather_outbound_requests_total",
        "seasonalweather_outbound_request_duration_seconds",
        "seasonalweather_outbound_cacheability_total",
        "seasonalweather_outbound_products_total",
        "seasonalweather_outbound_backoff_seconds",
    ]
    ledgered = [
        {"dimension": d.name, "reason": "no relevant activity during the period"}
        for d in COVERAGE_DIMENSIONS
        if d.name not in {"external_request_rates", "request_repetition"}
    ]
    evidence_dir = _build_full_period_dir(
        tmp_path / "evidence",
        snapshots=49,
        interval_seconds=1800,
        families=outbound,
        manifest_overrides={"gaps": ledgered},
    )
    receipt = validate_evidence_dir(evidence_dir)

    assert receipt.dimensions_fully_observed is False
    assert receipt.coverage["external_request_rates"].status == "partial"
    assert receipt.coverage["request_repetition"].status == "covered"
    assert receipt.coverage["database_load"].status == "gap_documented"
    assert receipt.coverage["database_load"].observed_families == []
    assert len(receipt.documented_gaps) == len(ledgered)
    assert receipt.anomalies == []


def test_unknown_gap_dimension_fails(tmp_path: Path) -> None:
    evidence_dir = _build_full_period_dir(
        tmp_path / "evidence",
        manifest_overrides={"gaps": [{"dimension": "not_a_dimension", "reason": "typo"}]},
    )
    with pytest.raises(EvidenceError, match="unknown dimension"):
        _ = validate_evidence_dir(evidence_dir)


def test_anomalies_are_echoed_into_receipt(tmp_path: Path) -> None:
    anomalies = [
        {
            "description": "NWS API outage",
            "impact": "Outbound rates understate load for the window.",
        }
    ]
    evidence_dir = _build_full_period_dir(tmp_path / "evidence", manifest_overrides={"anomalies": anomalies})
    receipt = validate_evidence_dir(evidence_dir)
    assert len(receipt.anomalies) == 1
    assert receipt.anomalies[0].description == "NWS API outage"


def test_malformed_snapshot_name_fails(tmp_path: Path) -> None:
    evidence_dir = _build_full_period_dir(tmp_path / "evidence")
    _ = (evidence_dir / "samples" / "notatime.prom").write_text("seasonalweather_build_info 1\n", encoding="utf-8")
    with pytest.raises(EvidenceError, match="notatime.prom"):
        _ = validate_evidence_dir(evidence_dir)


def test_unregistered_family_in_snapshot_fails(tmp_path: Path) -> None:
    evidence_dir = _build_full_period_dir(tmp_path / "evidence")
    path = evidence_dir / "samples" / "20261201T000000Z.prom"
    _ = path.write_text(
        path.read_text(encoding="utf-8") + "bogus_family_total 0\n",
        encoding="utf-8",
    )
    with pytest.raises(EvidenceError, match="bogus_family_total"):
        _ = validate_evidence_dir(evidence_dir)


def test_unexpected_file_in_samples_fails(tmp_path: Path) -> None:
    evidence_dir = _build_full_period_dir(tmp_path / "evidence")
    _ = (evidence_dir / "samples" / "notes.txt").write_text("hi", encoding="utf-8")
    with pytest.raises(EvidenceError, match="notes.txt"):
        _ = validate_evidence_dir(evidence_dir)


def test_missing_manifest_fails(tmp_path: Path) -> None:
    evidence_dir = tmp_path / "evidence"
    _ = _write_snapshot(evidence_dir / "samples", BASE_TIME, sorted(matrix_families()))
    with pytest.raises(EvidenceError, match="manifest.json"):
        _ = validate_evidence_dir(evidence_dir)


def test_missing_samples_directory_fails(tmp_path: Path) -> None:
    evidence_dir = tmp_path / "evidence"
    _write_manifest(evidence_dir, _manifest_payload())
    with pytest.raises(EvidenceError, match="samples"):
        _ = validate_evidence_dir(evidence_dir)


def test_cli_validate_writes_receipt_and_refuses_overwrite(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    evidence_dir = _build_full_period_dir(tmp_path / "evidence")
    assert main(["validate", "--evidence-dir", str(evidence_dir)]) == 0
    receipt_path = evidence_dir / "receipt.json"
    assert receipt_path.is_file()
    first = receipt_path.read_text(encoding="utf-8")
    json.loads(first)

    assert main(["validate", "--evidence-dir", str(evidence_dir)]) == 1
    captured = capsys.readouterr()
    assert "refusing to overwrite" in captured.err
    assert receipt_path.read_text(encoding="utf-8") == first


def test_cli_validate_failure_writes_no_receipt(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    evidence_dir = _build_full_period_dir(tmp_path / "evidence", snapshots=3, interval_seconds=1800)
    assert main(["validate", "--evidence-dir", str(evidence_dir)]) == 1
    captured = capsys.readouterr()
    assert "shorter than the policy minimum" in captured.err
    assert not (evidence_dir / "receipt.json").exists()


def test_cli_matrix_prints_coverage_matrix(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["matrix"]) == 0
    captured = capsys.readouterr()
    for dimension in COVERAGE_DIMENSIONS:
        assert dimension.name in captured.out


def test_documentation_table_matches_coverage_matrix() -> None:
    text = DOC_PATH.read_text(encoding="utf-8")
    section = text.split("## Coverage matrix", 1)[1].split("## Validation", 1)[0]
    rows: list[tuple[str, str]] = [
        (str(match.group(1)), str(match.group(2)))
        for match in re.finditer(r"^\| `([a-z_]+)` \| .+? \|(.+)\|$", section, flags=re.MULTILINE)
    ]
    assert len(rows) == len(COVERAGE_DIMENSIONS)
    doc_map = {name: sorted(family.strip(" `") for family in families.split(",")) for name, families in rows}
    assert set(doc_map) == {d.name for d in COVERAGE_DIMENSIONS}
    for dimension in COVERAGE_DIMENSIONS:
        assert doc_map[dimension.name] == sorted(dimension.families), (
            f"documentation table drifts from code for {dimension.name}"
        )
