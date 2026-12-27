# PostgreSQL 19 P6 live-gate evidence

This is a supplementary PostgreSQL 19 rerun of the software-owned P6 live gate.
It does not replace or alter the earlier accepted evidence in
[`../p6-06-technical-stable/`](../p6-06-technical-stable/).

## Run identity

- Command: `make phase6-live-gate`
- Compose project: `sw-p6-gate-20261226t014056z-144965`
- Run ID: `20261226T014056Z-144965`
- Generated: `2026-12-26T01:43:09.740783+00:00`
- PostgreSQL image: `postgis/postgis:19-3.7` (PostgreSQL 19.0)
- Receipt schema: `seasonalweather.p6-live-gate.v2`
- Result: `gate_result=passed`, `software_gate_status=passed`,
  `eligible_for_stable_review=true`
- Receipt SHA-256:
  `1848307fb572e977d7f3bf2c152098e72917ffe6c183859f00e93314fb45b8ce`

All software-owned P6 scenarios passed, including the PostgreSQL outage and
outbox replay, migration and rollback, physical replica startup/streaming and
catch-up, named-target WAL/PITR, runtime-wide interruption/recovery, full
restore, historical-warning replay fencing, and five workload iterations over
60 seconds. The host/kernel reboot scenario remains `out_of_scope`.

The receipt records `stable_claim=false` by design. This is supplementary
PostgreSQL 19 compatibility evidence for the already accepted Technical Stable
classification, not a new classification decision and not production-validation
evidence. The gate's generic maintainer-review wording was left unchanged.

## Curated artifacts

- `receipt.json` — authoritative structured receipt from the run.
- `events.tsv` — scenario-level result ledger.
- `compose.log` — retained Compose log. Generated `api-backfill` UUIDs are
  normalized to `synthetic-id` in this tracked copy; the receipt retains the
  original run artifact hash.
- `compose-ps.txt` — final disposable service status snapshot.
- `pitr-basebackup.log` and `pitr-setup.log` — named-target PITR setup evidence.
- `manifest.sha256` — hashes of the files in this curated bundle.

Large generated database dumps, SQLite databases, WAVs, and configuration
copies remain in the original ignored `build/p6-live-gate/` run directory when
available; their hashes are recorded in `receipt.json`.
