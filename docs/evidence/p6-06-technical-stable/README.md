# P6-06 Technical Stable evidence

This is the curated, Git-tracked evidence bundle for the maintainer's
2026-12-23 acceptance of SeasonalWeather as **Technical Stable** within the
software-owned modernization scope.

## Accepted run

- Gate run: `20261222T180243Z-282134`
- Original receipt: `build/p6-live-gate/20261222T180243Z-282134/receipt.json`
- Receipt schema: `seasonalweather.p6-live-gate.v2`
- Generated: `2026-12-22T18:04:55.423059+00:00`
- Result: `gate_result=passed`, `software_gate_status=passed`
- Criteria: all 25 software-owned Stable criteria passed
- Eligibility: `eligible_for_stable_review=true`
- Stable claim in the generated receipt: `stable_claim=false` by design; the
  classification decision is a maintainer decision documented in the P6-06
  runbook and result handoff.

## Scope and limitations

The run exercised the disposable Docker software-owned boundary, including
migration and rollback, outage and outbox replay, TTS and decoded broadcast
continuity, geographic rollback, physical replication interruption and
catch-up, named-target WAL/PITR, runtime-wide interruption and recovery,
PostgreSQL/PostGIS and SQLite/config/artifact restore, historical-warning
fencing, and bounded soak.

This evidence establishes **Technical Stable**, not **production-validated**.
Post-modernization live upstream inputs, real alert/product diversity, an
accepted deployment environment, and longer-term production observation need
separate evidence.

Literal host/kernel/init/filesystem reboot is recorded as `out_of_scope`. That
exercise primarily validates the selected hosting environment rather than an
isolated SeasonalWeather software contract; the Docker gate tests the
software-owned analogue through process/container loss, persistence,
readiness, reconnect, reconciliation, and broadcast continuity.

## Bundle contents

- `receipt.json` — authoritative structured gate receipt.
- `events.tsv` — scenario-level result ledger.
- `compose.log` — retained disposable Compose execution log.
- `compose-ps.txt` — final disposable service status snapshot.
- `pitr-basebackup.log` and `pitr-setup.log` — durable named-target PITR
  setup evidence.
- `manifest.sha256` — hashes of the files in this tracked bundle.

The tracked Compose log normalizes generated `api-backfill` UUIDs to
`synthetic-id`. Those identifiers are disposable correlation values, not part
of the behavior under review; normalization keeps the evidence free of secret
scanner false positives while preserving the logged event and source/WFO/AWIPS
context.

The bundle intentionally excludes generated database dumps, SQLite databases,
WAV files, configuration copies, and other large or environment-specific
artifacts. Their SHA-256 values remain recorded in `receipt.json`; the complete
original run directory is retained separately under `build/p6-live-gate/` when
available.
