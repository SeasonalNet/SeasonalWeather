from __future__ import annotations

import ast
import hashlib
from pathlib import Path

from seasonalweather.maturity import default_criteria

ROOT = Path(__file__).resolve().parents[1]
RUNBOOK = ROOT / "docs/p6-06-monitoring-runbooks-stable-gate.md"
TEST_MODULE = Path(__file__)
EVIDENCE = ROOT / "docs/evidence/p6-06-technical-stable"
P6_PG19_EVIDENCE = ROOT / "docs/evidence/p6-06-postgresql-19-20261226T014056Z-144965"
P4_PG19_EVIDENCE = ROOT / "docs/evidence/p4-07-postgresql-19-rerun"


def test_tracked_technical_stable_evidence_bundle_is_complete() -> None:
    expected = {
        "README.md",
        "receipt.json",
        "events.tsv",
        "compose.log",
        "compose-ps.txt",
        "pitr-basebackup.log",
        "pitr-setup.log",
    }
    assert expected <= {path.name for path in EVIDENCE.iterdir()}
    manifest = (EVIDENCE / "manifest.sha256").read_text(encoding="utf-8").splitlines()
    entries = {name: digest for line in manifest if line.strip() for digest, name in (line.split(maxsplit=1),)}
    assert set(entries) == expected
    for name, digest in entries.items():
        actual = hashlib.sha256((EVIDENCE / name).read_bytes()).hexdigest()
        assert actual == digest


def test_postgresql_19_rerun_evidence_bundles_are_complete() -> None:
    bundles = (
        (
            P6_PG19_EVIDENCE,
            {
                "README.md",
                "receipt.json",
                "events.tsv",
                "compose.log",
                "compose-ps.txt",
                "pitr-basebackup.log",
                "pitr-setup.log",
            },
        ),
        (P4_PG19_EVIDENCE, {"README.md"}),
    )
    for evidence, expected in bundles:
        manifest = (evidence / "manifest.sha256").read_text(encoding="utf-8").splitlines()
        entries = {name: digest for line in manifest if line.strip() for digest, name in (line.split(maxsplit=1),)}
        assert set(entries) == expected
        for name, digest in entries.items():
            assert hashlib.sha256((evidence / name).read_bytes()).hexdigest() == digest
    receipt = (P6_PG19_EVIDENCE / "receipt.json").read_text(encoding="utf-8")
    assert '"gate_result": "passed"' in receipt
    assert '"project": "sw-p6-gate-20261226t014056z-144965"' in receipt


def test_runbook_distinguishes_technical_stable_from_production_validation() -> None:
    text = RUNBOOK.read_text(encoding="utf-8")
    assert "**Current classification: Technical Stable. Production validation is not claimed.**" in text
    assert "production-validated" in text
    assert "live upstream inputs" in text
    assert "WAL/PITR" in text


def test_runbook_covers_every_maturity_criterion() -> None:
    text = RUNBOOK.read_text(encoding="utf-8")
    for criterion in default_criteria():
        assert f"`{criterion.key}`" in text
    assert "All software-owned criteria passed" in text
    assert "Technical Stable does not imply production-validated" in text
    assert "selected hosting environment" in text
    assert "software-owned analogue" in text


def test_runbook_preserves_namespace_ownership_and_cause_effect() -> None:
    text = " ".join(RUNBOOK.read_text(encoding="utf-8").split())
    for namespace in ("SWDB", "SWGEO", "SWFACT", "SWSEG"):
        assert namespace in text
    for phrase in (
        "owning namespace",
        "related downstream condition",
        "does not replace its upstream",
        "last validated active geographic version",
        "base broadcast content",
        "last valid controller-owned active output",
    ):
        assert phrase in text


def test_runbook_links_each_prior_phase_six_packet_and_quality_gate() -> None:
    text = RUNBOOK.read_text(encoding="utf-8")
    for packet in range(2, 6):
        assert f"docs/p6-0{packet}-" in text
        assert f"tests/test_p6_0{packet}_" in text
    assert "make quality" in text
    assert "make test" in text
    assert "tests/test_p6_06_monitoring_runbooks_stable_gate.py" in text


def test_runbook_test_functions_are_real() -> None:
    tree = ast.parse(TEST_MODULE.read_text(encoding="utf-8"), filename=str(TEST_MODULE))
    names = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    assert {
        "test_runbook_distinguishes_technical_stable_from_production_validation",
        "test_runbook_covers_every_maturity_criterion",
        "test_runbook_preserves_namespace_ownership_and_cause_effect",
        "test_runbook_links_each_prior_phase_six_packet_and_quality_gate",
    } <= names
