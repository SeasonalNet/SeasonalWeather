"""Emit a durable machine-readable receipt for the disposable P6 gate."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

CRITERION_SCENARIOS = {
    "schema-stability": ("portable-p6-tests",),
    "archive-rebuild-allowance": ("portable-p6-tests",),
    "default-feature-state": ("portable-p6-tests",),
    "recovery-development-state": ("portable-p6-tests",),
    "forward-migrations": ("archive-migration", "migration-idempotence"),
    "outbox-replay": ("postgres-outage", "outbox-replay"),
    "bounded-backfill": ("portable-p6-tests",),
    "stable-deduplication": ("portable-p6-tests", "long-running-soak"),
    "postgis-import-validation": ("geographic-rollback",),
    "recurring-outage-tests": ("postgres-outage", "runtime-wide-interruption"),
    "restore-procedure": ("portable-p6-tests", "full-restore"),
    "long-running-no-corruption": ("long-running-soak",),
    "broadcast-continuity": (
        "broadcast-before-faults",
        "postgres-outage",
        "runtime-wide-interruption",
        "long-running-soak",
    ),
    "reconnect-catch-up": ("runtime-wide-interruption", "replication-interruption"),
    "point-in-time-recovery": ("wal-pitr",),
    "full-restore": ("full-restore",),
    "realistic-migration-upgrade": (
        "realistic-archive-migration",
        "restore-based-migration-rollback",
    ),
    "rollback-strategy": ("restore-based-migration-rollback",),
    "postgis-rollback": ("geographic-rollback",),
    "forecast-alert-comparisons": (
        "forecast-alert-computation",
        "forecast-alert-comparison",
    ),
    "no-historical-warning-replay": ("wal-pitr", "no-historical-warning-replay"),
    "monitoring-alerting": ("portable-p6-tests",),
    "operational-runbooks": ("portable-p6-tests",),
    "quality-and-architecture": ("quality-and-architecture",),
    "known-limitations": ("portable-p6-tests",),
}


def _parse_events(path: Path) -> list[dict[str, str]]:
    events: list[dict[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        name, status, detail = line.split("\t", 2)
        events.append({"name": name, "status": status, "detail": detail})
    return events


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _criterion_status(events: list[dict[str, str]], names: tuple[str, ...]) -> str:
    by_name = {event["name"]: event["status"] for event in events}
    statuses = [by_name.get(name, "not_run") for name in names]
    if "failed" in statuses:
        return "failed"
    if "not_run" in statuses:
        return "not_assessed"
    return "passed" if all(status == "passed" for status in statuses) else "not_assessed"


def build_receipt(
    *, run_id: str, project: str, events: list[dict[str, str]], result: int, receipt_dir: Path
) -> dict[str, object]:
    criteria = {
        criterion: {"status": _criterion_status(events, scenarios), "scenarios": list(scenarios)}
        for criterion, scenarios in CRITERION_SCENARIOS.items()
    }
    eligible = result == 0 and all(item["status"] == "passed" for item in criteria.values())
    return {
        "schema": "seasonalweather.p6-live-gate.v2",
        "run_id": run_id,
        "project": project,
        "generated_at": datetime.now(UTC).isoformat(),
        "gate_result": "passed" if result == 0 else "failed",
        "software_gate_status": "passed" if result == 0 and eligible else "failed",
        "eligible_for_stable_review": eligible,
        "stable_claim": False,
        "scenarios": events,
        "stable_criteria": criteria,
        "artifacts": {
            path.name: _sha256(path)
            for path in sorted(receipt_dir.iterdir())
            if path.is_file() and path.name not in {"receipt.json", "events.tsv"}
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--output", type=Path, required=True)
    _ = parser.add_argument("--run-id", required=True)
    _ = parser.add_argument("--project", required=True)
    _ = parser.add_argument("--events", type=Path, required=True)
    _ = parser.add_argument("--result", type=int, choices=(0, 1), required=True)
    _ = parser.add_argument("--receipt-dir", type=Path, required=True)
    args = parser.parse_args()
    output = cast(Path, args.output)
    receipt = build_receipt(
        run_id=cast(str, args.run_id),
        project=cast(str, args.project),
        events=_parse_events(cast(Path, args.events)),
        result=cast(int, args.result),
        receipt_dir=cast(Path, args.receipt_dir),
    )
    _ = output.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
