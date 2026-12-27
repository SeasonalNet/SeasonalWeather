from __future__ import annotations

import json
from pathlib import Path
from typing import cast

from tools.p6_gate_receipt import CRITERION_SCENARIOS, build_receipt

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "tools/p6_gate.sh"
COMPOSE = ROOT / "tools/p6_gate.compose.yaml"


def test_gate_is_disposable_and_fail_closed() -> None:
    text = GATE.read_text(encoding="utf-8")
    for phrase in (
        "docker compose",
        "--volumes --remove-orphans",
        "mktemp -d",
        "SIGKILL",
        "p4archive",
        "apply_startup_migrations",
        "Waiting up to %s seconds",
        "restore-based-migration-rollback",
        "replication-interruption",
        "wal-pitr",
        "geographic-rollback",
        "forecast-alert-comparison",
        "no-historical-warning-replay",
        "long-running-soak",
        "P6_GATE_REPLICA_WAIT_SECONDS",
        "pitr-basebackup.log",
        "pitr-setup.log",
        "pitr_seed_log",
        "pitr_seed_status=$(timeout",
        "PITR seed container exit status",
        "docker wait",
        "docker logs",
        "dc run --no-deps -T -d",
        "/var/lib/seasonalweather/state/p6-state-backup.sqlite3",
    ):
        assert phrase in text
    assert "p6archive" not in text
    assert "/tmp/p6-state-backup.sqlite3" not in text
    for forbidden in ("systemctl", "sudo ", "/etc/systemd/system"):
        assert forbidden not in text


def test_gate_generates_matching_icecast_and_liquidsoap_credentials() -> None:
    text = GATE.read_text(encoding="utf-8")
    assert 'openssl rand -hex 24 >"$work/$secret"' in text
    assert 'placeholder = "p4gate-disposable-ICECAST_SOURCE_PASSWORD"' in text
    assert "template.replace(placeholder, secret_path.read_text().strip())" in text


def test_compose_overlay_is_disposable_and_isolated() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    for phrase in (
        "postgres-replica:",
        "postgres-restore:",
        "postgres-pitr:",
        "postgres-replica-data:",
        "postgres-restore-data:",
        "postgres-pitr-data:",
        "postgres-wal-archive:",
        "recovery_target_name",
        "archive_mode=on",
        "pg_basebackup -h postgres -U p4gate",
        "--checkpoint=fast --progress --verbose",
        'chmod 0700 "$${PGDATA}"',
    ):
        assert phrase in text
    assert "ports:" not in text


def test_custom_postgres_startup_creates_nested_data_directory() -> None:
    compose = COMPOSE.read_text(encoding="utf-8")
    gate = GATE.read_text(encoding="utf-8")
    assert 'install -d -o postgres -g postgres -m 0700 "$${PGDATA}"' in compose
    assert any(
        "install -d -o postgres -g postgres -m 0700" in line and r"\$PGDATA" in line for line in gate.splitlines()
    )


def test_compose_uses_postgresql_19_data_directory_layout() -> None:
    p4_compose = (ROOT / "tools/p4_gate.compose.yaml").read_text(encoding="utf-8")
    p6_compose = COMPOSE.read_text(encoding="utf-8")
    assert "image: postgis/postgis:19-3.7" in p4_compose
    assert "postgres-data:/var/lib/postgresql" in p4_compose
    assert "image: postgis/postgis:17-3.5" not in p4_compose
    assert p6_compose.count("image: postgis/postgis:19-3.7") == 3
    assert p6_compose.count("PGDATA: /var/lib/postgresql/19/docker") == 2
    for volume in ("postgres-replica-data", "postgres-restore-data", "postgres-pitr-data"):
        assert f"{volume}:/var/lib/postgresql" in p6_compose
    assert "/var/lib/postgresql/data" not in p6_compose


def test_gate_records_software_boundary_without_claiming_host_reboot() -> None:
    text = GATE.read_text(encoding="utf-8")
    assert "runtime-wide-interruption" in text
    assert "host-reboot out_of_scope" in text
    assert "outside the software-owned Docker gate" in text


def test_gate_geographic_fixture_creates_required_import_origins() -> None:
    text = GATE.read_text(encoding="utf-8")
    assert "ArchiveTable.IMPORT_ORIGINS" in text
    assert "PostgresArchiveRepository" in text
    assert "import_id=import_ids[0]" in text
    assert "import_id=import_ids[1]" in text


def test_gate_restore_checks_cover_full_fixtures_and_artifact_backup() -> None:
    text = GATE.read_text(encoding="utf-8")
    assert "/var/lib/seasonalweather/artifacts/worker-artifacts/staging/p6-probe.wav" in text
    assert "/tmp/p6-probe.wav" not in text
    assert text.count("00000000-0000-0000-0000-00000000a002") >= 3
    assert "rollback_digest" in text
    assert '[[ $rollback_digest == "$migration_digest" ]]' in text
    assert "config-artifact-backup.tar" in text
    assert 'tar -C "$work/restored-bundle" -xf' in text


def test_receipt_maps_missing_scenarios_to_unassessed(tmp_path: Path) -> None:
    artifact = tmp_path / "compose.log"
    _ = artifact.write_bytes(b"disposable")
    receipt = build_receipt(
        run_id="test-run",
        project="sw-p6-gate-test",
        events=[
            {"name": "postgres-outage", "status": "passed", "detail": "ok"},
            {"name": "outbox-replay", "status": "passed", "detail": "ok"},
            {"name": "wal-pitr", "status": "not_run", "detail": "fixture absent"},
        ],
        result=1,
        receipt_dir=tmp_path,
    )
    assert receipt["schema"] == "seasonalweather.p6-live-gate.v2"
    assert receipt["gate_result"] == "failed"
    assert receipt["software_gate_status"] == "failed"
    assert receipt["eligible_for_stable_review"] is False
    assert receipt["stable_claim"] is False
    criteria = cast(dict[str, dict[str, object]], receipt["stable_criteria"])
    artifacts = cast(dict[str, str], receipt["artifacts"])
    assert criteria["outbox-replay"]["status"] == "passed"
    assert criteria["point-in-time-recovery"]["status"] == "not_assessed"
    assert json.dumps(receipt)[0] == "{"
    assert artifacts["compose.log"]


def test_complete_receipt_is_eligible_but_does_not_claim_stable(tmp_path: Path) -> None:
    scenarios = {name for names in CRITERION_SCENARIOS.values() for name in names}
    receipt = build_receipt(
        run_id="complete-run",
        project="sw-p6-gate-complete",
        events=[{"name": name, "status": "passed", "detail": "ok"} for name in scenarios],
        result=0,
        receipt_dir=tmp_path,
    )
    assert receipt["software_gate_status"] == "passed"
    assert receipt["eligible_for_stable_review"] is True
    assert receipt["stable_claim"] is False


def test_runbook_documents_live_gate_receipt_and_review_boundary() -> None:
    text = (ROOT / "docs/p6-06-monitoring-runbooks-stable-gate.md").read_text(encoding="utf-8")
    for phrase in (
        "make phase6-live-gate",
        "seasonalweather.p6-live-gate.v2",
        "build/p6-live-gate/<run-id>/",
        "eligible_for_stable_review",
        "stable_claim: false",
    ):
        assert phrase in text
