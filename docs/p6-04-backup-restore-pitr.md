# P6-04 Backup, Restore, and Point-in-Time Recovery

This runbook and evidence matrix define the Revision 11 recovery boundary for
PostgreSQL/PostGIS, SQLite operational and job state, configuration, and
controller-owned artifacts. A backup is not accepted merely because a file was
copied: every archive has an integrity manifest, a recovery target, and a
validation receipt.

## Scenario evidence

| Scenario | Portable evidence | Required live evidence / outcome |
|---|---|---|
| `postgresql-logical-backup-restore` | `docs/p4-07-acceptance.md` — PostgreSQL backup and restore row; `tests/test_p4_04_archive_outbox.py::test_outage_restart_partial_failure_and_lost_ack_catch_up` | Restore a logical dump into a disposable PostgreSQL database; migrations, archive rows, outbox replay, and checkpoint links match the source receipt |
| `postgis-dataset-integrity` | `docs/p4-07-acceptance.md` — restored PostGIS SRID 4326 row; `tests/test_p5_02_geographic_validation.py::test_rollback_reactivates_retained_version_transactionally` | Geometry, SRID, feature counts, active-version identity, and retained rollback versions validate before admission |
| `sqlite-online-backup` | `tests/test_p4_07_disk_pressure.py::test_sqlite_full_keeps_prior_alert_and_outbox_checkpoint`; `tests/test_database_housekeeping_audio.py` | Online backup includes the SQLite main database and WAL-consistent state; the source remains usable and the restored copy opens cleanly |
| `configuration-integrity` | `docs/p3-08-production-migration.md` — backed-up configuration and image-env procedure | Restore only a validated, redacted configuration snapshot; secrets are supplied out of band and the configuration generation is fenced |
| `required-artifacts` | `tests/test_artifacts.py::test_reconciliation_does_not_blindly_promote_revalidation_work`; `docs/artifact-staging.md` | Content-addressed required artifacts are complete, independently hashed, and reconciled before any active replacement |
| `full-restore-ordering` | `tests/test_p6_04_backup_restore_pitr.py::test_recovery_order_is_explicit_and_safe` | Restore PostgreSQL/PostGIS, SQLite, configuration, and artifacts in the documented order; admission stays closed until validation succeeds |
| `point-in-time-recovery` | `tests/test_p6_04_backup_restore_pitr.py::test_pitr_target_cannot_replay_historical_warning` | Restore to a timestamp/LSN before the selected incident, reconcile checkpoints and lifecycle state, and prove that historical warning records are archive-only |
| `restore-validation` | `tests/test_p6_04_backup_restore_pitr.py::test_restore_validation_requires_all_authorities` | Validate schema/migrations, archive and outbox identity, geographic active version, SQLite integrity, configuration generation, artifact hashes, and service readiness |
| `checkpoint-reconciliation` | `tests/test_p4_06_recent_backfill.py::test_recovery_retries_then_continues`; `tests/test_p4_07_stream_probe.py::test_silence_and_previous_checkpoint_do_not_pass` | Reconcile durable checkpoints against archive receipts and active publication evidence; ambiguous or missing evidence remains non-broadcastable |
| `broadcast-continuity` | `docs/p4-07-acceptance.md` — outage and stream markers | Local broadcast authority remains available during restore preparation; restored state is not aired until the controller acceptance boundary commits |
| `recovery-boundaries` | `tests/test_p6_04_backup_restore_pitr.py::test_recovery_boundaries_are_recorded` | Record recovery point, recovery time, backup identity, target time/LSN, data-loss interval, validation result, and unresolved limitations |

The matrix test verifies that every referenced test function remains present and
that the runbook retains each ownership and safety requirement.

## Backup contract

1. **PostgreSQL/PostGIS.** Take a consistent logical backup with `pg_dump`
   (custom format) and record the database identity, schema migration head,
   dump checksum, PostGIS extension/version, and backup timestamp. Include all
   archive, outbox, checkpoint, geographic-version, and lifecycle tables. A
   dump is stored separately from the live database and is never restored over
   the source during validation.
2. **SQLite.** Use SQLite's online backup facility while the service is live,
   or stop the owning service before copying a database. Never treat a copied
   SQLite main file without its WAL-consistent state as a valid backup. Record
   `PRAGMA integrity_check`, schema version, active configuration generation,
   and the outbox/job/checkpoint high-water marks.
3. **Configuration.** Save the exact configuration snapshot and image/runtime
   references needed for the recovery target. Redact secrets from the stored
   evidence; credentials are re-provided through the normal deployment secret
   boundary. The snapshot is only admissible when its schema and generation
   validate.
4. **Artifacts.** Enumerate required controller-owned artifacts by stable
   content identity, size, media metadata, and checksum. Do not publish a
   restored file directly: stage it, validate it, reconcile its source/event/
   content fences, and use the existing controller promotion boundary.

## Recovery ordering

1. Declare the incident and close new admission for the affected durable
   authorities. Preserve the source databases, WAL, logs, and artifact trees.
2. Select and independently verify the backup manifest, target timestamp/LSN,
   and expected software/schema versions. Record the recovery point and
   expected data-loss boundary before mutation.
3. Restore PostgreSQL/PostGIS into an isolated target and validate migrations,
   extension availability, archive identity, geographic versions, and outbox /
   checkpoint relationships.
4. Restore SQLite through the online-backup image and validate integrity,
   schema, configuration-generation fencing, jobs, leases, and checkpoints.
5. Restore the configuration snapshot and required artifacts into isolated
   staging. Validate hashes and media before making any active-path change.
6. Reconcile archive receipts, checkpoints, jobs, publication evidence, and
   geographic active-version identity. Ambiguous evidence is marked for
   reconciliation and is never treated as successful replay.
7. Start the controller in recovery/read-only mode, verify readiness and local
   broadcast continuity, then reopen admission only after all validators pass.
   Historical warning records remain archive-only; recovery must not originate
   or replay them into the active broadcast path.

## Point-in-time recovery and validation

PITR requires a base PostgreSQL backup plus a complete, verifiable WAL sequence
through the selected target. The target must be recorded as an explicit time
and/or LSN; “latest available” is not a recovery decision. After replay, the
controller reconciles SQLite and PostgreSQL rather than assuming equal clocks
or file names prove success. Any archive-only warning, local outbox replay, or
restored artifact lacking a current active fence is non-broadcastable.

A restore receipt records:

- backup and software/schema identities;
- PostgreSQL target time/LSN and SQLite backup identity;
- archive, PostGIS, SQLite, configuration, and artifact validation results;
- checkpoint/job/publication reconciliation result;
- recovery time objective (RTO), recovery point objective (RPO), and measured
  data-loss interval;
- broadcast-continuity result and explicit no-historical-warning-replay result;
- remaining limitations, live-gate evidence, and maintainer approval.

Portable tests cover ordering, safety fences, and bounded evidence. They do not
replace a disposable live PostgreSQL/PostGIS restore, WAL archive replay, or
service-level recovery exercise. The existing infrastructure gate is:

```text
make phase4-docker-gate
```

`make phase6-live-gate` implements the disposable logical restore and a named
PostgreSQL restore-point exercise backed by archived WAL. It validates that a
pre-target sentinel exists, a post-target historical sentinel does not exist,
and PostGIS SRID 4326 remains available. The generated receipt remains evidence
for maintainer review; the script does not change the documented maturity class.
