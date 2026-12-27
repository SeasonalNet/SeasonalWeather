# P6-06 Monitoring, Runbooks, Known Limitations, and Stable Gate

This document is the operational handoff for the Revision 11 §40 maturity
review. It assembles the portable evidence from P6-01 through P6-05, defines
operator ownership for degraded modes, and records the boundary between
portable evidence and live Technical Stable evidence.

## Current classification

**Current classification: Technical Stable. Production validation is not claimed.**
The software-owned contracts, failure boundaries, recovery procedures, quality
checks, and disposable live-gate evidence have been reviewed and accepted for
Technical Stable under the modernization scope. All software-owned criteria passed
in the accepted receipt:
[`docs/evidence/p6-06-technical-stable/receipt.json`](evidence/p6-06-technical-stable/receipt.json),
which preserves the source run at
`build/p6-live-gate/20261222T180243Z-282134/`; the receipt was eligible for
maintainer review and the classification was subsequently accepted. A later
PostgreSQL 19 rerun is preserved separately at
[`docs/evidence/p6-06-postgresql-19-20261226T014056Z-144965/`](evidence/p6-06-postgresql-19-20261226T014056Z-144965/);
it supplements, and does not replace, the accepted original evidence.

Technical Stable means the repository suite and disposable live developer gates
validate the software-owned behavior. **Technical Stable does not imply production-validated.**
Post-modernization operation against live upstream inputs,
real alert/product diversity, real station/deployment environments, and
longer-term production observation remain separate validation work.

The evidence identifies the release/build, schema head, configuration
generation, archive fixture or recovery target, workload duration, and
maintainer approval where applicable. Literal host/kernel/init/filesystem
reboot remains outside the Docker gate and is an accepted limitation, not a
production-validation result.

### Host reboot boundary

A literal host, guest-kernel, init-system, or host-filesystem reboot is
intentionally outside the disposable Docker gate. Such an exercise primarily
validates the selected hosting environment: boot ordering, init/service-manager
behavior, kernel recovery, filesystem persistence, and volume availability. It
cannot cleanly isolate SeasonalWeather behavior from those environment-specific
properties, so it is not treated as a repository test-suite requirement.

The Docker gate instead exercises the software-owned analogue: abrupt
container/process loss, persistent-volume recovery, readiness, worker
reconnect, checkpoint reconciliation, and broadcast continuity. Host reboot may
be assessed separately for a specific accepted deployment environment, but it
is not required to establish Technical Stable for the software-owned scope.

## Monitoring and alerting contract

Dashboards and alerts must use bounded diagnostic code, namespace, severity,
component, lifecycle state, and deployment identity labels. They must not carry
credentials, tokens, raw alert or synthesis text, job payloads, or unbounded
identifiers. The following panels are the minimum operator view:

| Panel | Required signal | Operator action |
|---|---|---|
| readiness and lifecycle | ready/degraded state, startup stage, unclean start, shutdown completion | follow the lifecycle runbook; do not reopen admission from process liveness alone |
| database and outbox (`SWDB`) | connection/preflight state, transaction failures, outbox backlog age, replay rate, checkpoint high-water marks | preserve local broadcast, bound retries, and reconcile archive/outbox/checkpoints |
| geography (`SWGEO`) | candidate validation, active dataset identity, feature-count anomaly, import/rollback state | keep the prior valid dataset active; reject or roll back the candidate |
| derived facts (`SWFACT`) | history sufficiency, fact computation failures, fallback use, affected cycle | disable only the affected enrichment and use the documented base-content fallback |
| segments (`SWSEG`) | candidate rejection, render/build failure, active-cycle identity, staged-file count | retain the last valid controller-owned cycle; never publish an unvalidated segment |
| artifacts and publication | staged bytes/count, WAV/media validation, active hash, promotion/reconciliation result | fence stale or ambiguous artifacts and require controller acceptance |
| jobs, workers, and capabilities | leases, reconnects, epochs, capability freshness/availability/capacity, deadline rejections | stop admission for the affected capability and wait for fresh qualified evidence |
| diagnostics | active, repeated, resolved, and transition counts by bounded code/component | investigate the owning namespace; related downstream conditions do not replace the root |

An alert is actionable only when it names the owning namespace, operational
effect, recovery action, and whether the condition is a root or a related
downstream condition. Repeated observations with the same fingerprint must
coalesce into one active occurrence with bounded transition history.

## Degraded-mode and recovery runbooks

### `SWDB` database or outbox degradation

1. Keep local broadcast authority and already accepted controller-owned artifacts
   available; close only admissions that require the failed durable authority.
2. Preserve the source database, WAL/logs, SQLite state, outbox, checkpoints,
   and active artifact identities. Do not delete or blindly replay state.
3. Retry according to the existing bounded retry policy and record backlog age.
4. On recovery, reconcile archive identity, outbox delivery, checkpoints, jobs,
   leases, and publication evidence. Reopen admission only after validation.
5. Emit one `SWDB` root occurrence. A downstream capability consequence may be
   related, but must not become a duplicate database root or a catch-all.

### `SWGEO` geographic dataset degradation

1. Keep the last validated active geographic version; do not activate malformed,
   stale, incomplete, or implausible candidates.
2. Stop the affected import/promotion and preserve the candidate and validation
   receipt for diagnosis.
3. Roll back transactionally to the retained prior version when the rollback
   procedure is approved; verify version identity and feature counts.
4. Re-run validation before reopening geographic admission. Source-malformed
   input remains source-owned; storage/extension failures remain `SWDB`-owned.

### `SWFACT` derived-fact insufficiency

1. Mark the affected history or enrichment capability insufficient and retain
   the upstream `SWDB`/`SWGEO` occurrence when one exists.
2. Disable only the optional derived enrichment; use the documented base
   broadcast content rather than inventing a fact or silently widening scope.
3. Recompute only after fresh, qualified upstream evidence is available and
   record the comparison against the prior accepted result.

### `SWSEG` segment or cycle degradation

1. Reject the candidate segment/cycle and retain the last valid controller-owned
   active output.
2. Keep staged files non-publishable until content, source/event, configuration,
   WAV/media, and result fences pass the existing acceptance boundary.
3. Reconcile active-cycle identity and staged-file housekeeping before retrying.
   A segment failure does not replace its upstream database, geography, or fact
   root occurrence.

### Backup, restore, migration, rollback, and corruption

Use the P6-04 recovery ordering and the P6-05 upgrade/rollback procedure:
restore into an isolated target, select an explicit timestamp/LSN, validate all
authorities, reconcile checkpoints, and reopen admission only after readiness
and controller-owned artifact acceptance. Never downgrade over the source
database, replay historical warnings, or publish a restored artifact without a
current fence. For suspected corruption, preserve evidence first and prefer a
verified recovery point over in-place repair.

## Evidence ledger

| Evidence | Scope | Boundary |
|---|---|---|
| `docs/maturity-classification.md` and `tests/test_p6_01_maturity.py` | reviewable §40 checklist and evidence-linked assessment | does not create live evidence |
| `docs/p6-02-postgresql-outbox-failure-matrix.md` and `tests/test_p6_02_postgresql_outbox_failure_matrix.py` | database/outbox failure ownership and recovery contract | portable failure tests do not prove a live PostgreSQL outage |
| `docs/p6-03-backfill-gis-upstream-failure-matrix.md` and `tests/test_p6_03_backfill_gis_upstream_failure_matrix.py` | backfill, GIS, source, and derived-fact boundaries | portable tests do not prove a live PostGIS rollback |
| `docs/p6-04-backup-restore-pitr.md` and `tests/test_p6_04_backup_restore_pitr.py` | backup, restore, PITR, checkpoint, and historical-warning fences | disposable WAL/PITR exercise remains required |
| `docs/p6-05-upgrade-rollback-soak.md` and `tests/test_p6_05_upgrade_rollback_soak.py` | upgrade, rollback, restart, reconnect, soak, and diagnostic coalescing | live migration, reboot, worker, and duration receipts remain required |
| `tests/test_p6_06_monitoring_runbooks_stable_gate.py` | this document's coverage and Technical Stable/production-validation boundary | verifies documentation, not infrastructure |
| `make quality` and the full test suite | quality baselines and architecture ownership | a green run is not restore, outage, or soak evidence |
| `docs/evidence/p6-06-technical-stable/` | curated tracked receipt, event ledger, Compose/PITR logs, and manifest for the original accepted run | excludes large generated databases, WAVs, and environment-specific copies |
| `docs/evidence/p6-06-postgresql-19-20261226T014056Z-144965/` | supplementary PostgreSQL 19 receipt, event ledger, Compose/PITR logs, and manifest | confirms the PG19 replica/PITR paths and full software-owned gate; not a new maturity decision |

## Stable gate assessment

The status values below are intentionally explicit. `passed` requires a durable
receipt. The accepted P6 receipt records every software-owned criterion as
`passed`; production validation is tracked separately and is not implied by
Technical Stable.

| Criterion key | Status | Required evidence |
|---|---|---|
| `schema-stability` | `passed` | P6-01 assessment |
| `archive-rebuild-allowance` | `passed` | P6-01 assessment |
| `default-feature-state` | `passed` | P6-01 assessment |
| `recovery-development-state` | `passed` | P6-01 assessment |
| `forward-migrations` | `passed` | P6-02/P6-05 portable evidence |
| `outbox-replay` | `passed` | P6-02 portable evidence |
| `bounded-backfill` | `passed` | P6-03 portable evidence |
| `stable-deduplication` | `passed` | P6-01/P6-02 evidence |
| `postgis-import-validation` | `passed` | P6-03 portable evidence |
| `recurring-outage-tests` | `passed` | P6-02 failure matrix |
| `restore-procedure` | `passed` | P6-04 runbook |
| `long-running-no-corruption` | `passed` | [tracked P6 receipt](evidence/p6-06-technical-stable/receipt.json): 5 iterations over 60 seconds |
| `broadcast-continuity` | `passed` | [tracked P6 receipt](evidence/p6-06-technical-stable/receipt.json): decoded audio before, during, and after outage |
| `reconnect-catch-up` | `passed` | [tracked P6 receipt](evidence/p6-06-technical-stable/receipt.json): runtime recovery and physical replica catch-up |
| `point-in-time-recovery` | `passed` | [tracked P6 receipt](evidence/p6-06-technical-stable/receipt.json): named-target WAL/PITR |
| `full-restore` | `passed` | [tracked P6 receipt](evidence/p6-06-technical-stable/receipt.json): PostgreSQL/PostGIS, SQLite, config, and WAV restore |
| `realistic-migration-upgrade` | `passed` | [tracked P6 receipt](evidence/p6-06-technical-stable/receipt.json): 20,000 archive rows through migration and rollback |
| `rollback-strategy` | `passed` | P6-05 rollback runbook |
| `postgis-rollback` | `passed` | [tracked P6 receipt](evidence/p6-06-technical-stable/receipt.json): geographic promotion and transactional rollback |
| `forecast-alert-comparisons` | `passed` | [tracked P6 receipt](evidence/p6-06-technical-stable/receipt.json): source/restored digest comparison |
| `no-historical-warning-replay` | `passed` | P6-04/P6-05 safety contracts |
| `monitoring-alerting` | `passed` | this monitoring contract and maintainer review |
| `operational-runbooks` | `passed` | P6-02 through P6-06 runbooks |
| `quality-and-architecture` | `passed` | `make quality` and architecture suite receipt |
| `known-limitations` | `passed` | this document's Technical Stable and production-validation boundary |

All software-owned criteria passed in the accepted P6 receipt, so the
maintainer-approved current claim is Technical Stable for the modernization
scope. This does not claim production-validated operation: live upstream
inputs, real alert/product diversity, accepted deployment environments, and
longer-term production observation remain separate evidence requirements.

## Disposable live gate

The development-side live gate is intentionally disposable and Docker-only:

```text
make phase6-live-gate
```

The target runs `make quality`, then `tools/p6_gate.sh`. The gate creates an
isolated Compose project, generated secrets, generated configuration, named
volumes, and a receipt directory under `build/p6-live-gate/<run-id>/`. It
exercises PostgreSQL/PostGIS provisioning, worker-local TTS and decoded stream
probes, PostgreSQL outage and outbox replay, repeat-migration idempotence,
realistic archive migration and restore-based rollback, geographic promotion
and rollback, physical-replica interruption and catch-up, named-target WAL/PITR,
runtime-wide participant loss and reconnect, full PostgreSQL/PostGIS and SQLite
restore, forecast/alert digest comparison, historical-warning replay fences,
and a configurable bounded soak. The default migration fixture contains 10,000
forecast and 10,000 alert rows. The default soak is 60 seconds and may be
changed with `P6_GATE_SOAK_SECONDS`; the physical-replica startup wait is
180 seconds by default and may be changed with `P6_GATE_REPLICA_WAIT_SECONDS`
for slower disposable hosts. Every accepted run records its actual fixture size
and duration. P6-06 does not invent a P6-specific database row or
archive schema. The gate removes the Compose project and volumes with
`--volumes --remove-orphans` while retaining receipts, logs, dumps, and hashes.

Each run writes `receipt.json` using schema
`seasonalweather.p6-live-gate.v2`. Required software-owned scenarios must all
pass; missing, `not_run`, or failed evidence fails the gate. A complete receipt
sets `eligible_for_stable_review: true` but always keeps `stable_claim: false`.
The Technical Stable classification is based on maintainer review of the
accepted receipt and release evidence. Production-validated status remains
unclaimed until separate post-modernization operational evidence exists. Literal
host reboot is recorded as nonblocking `out_of_scope`: the host-reboot
boundary is hosting-environment evidence, while Docker interruption covers the
software-owned runtime boundary.

## Validation gate

Before handoff, execute the repository-owned checks:

```text
make quality
make test
```

The Technical Stable gate requires the P6-04 disposable restore/WAL exercise,
the P6-05 migration/rollback/restart/reconnect/soak exercise, and
maintainer-reviewed receipts attached to the release evidence record. No service
restart, deployment, production database mutation, or production broadcast
exercise is part of this repository-only packet.
