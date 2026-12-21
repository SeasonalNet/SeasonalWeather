# P6-02 PostgreSQL and outbox failure matrix

This matrix records the portable evidence and recovery contract for PostgreSQL
archive integration and the local outbox. It extends, rather than replaces,
the Phase 4 contracts for optional PostgreSQL preflight, transactional
migrations, atomic archive batches, and outbox replay.

## Scenario evidence

| Scenario | Automated evidence |
|---|---|
| `postgresql-unavailable-startup` | `tests/test_p4_01_postgresql_preflight.py::test_connection_failure_is_bounded_and_emits_redacted_diagnostic` |
| `write-disconnect` | `tests/test_p4_04_archive_outbox.py::test_outage_restart_partial_failure_and_lost_ack_catch_up` |
| `postgresql-restart` | `tests/test_p4_04_archive_outbox.py::test_outage_restart_partial_failure_and_lost_ack_catch_up` |
| `tls-failure` | `tests/test_p4_01_postgresql_preflight.py::test_transport_and_clock_failures_degrade_optional_archive` |
| `authentication-failure` | `tests/test_p4_01_postgresql_preflight.py::test_connection_failure_is_bounded_and_emits_redacted_diagnostic` |
| `privilege-failure` | `tests/test_p4_01_postgresql_preflight.py::test_preflight_authorization_probes` |
| `migration-lock-contention` | `tests/test_p4_02_postgresql_migrations.py::test_advisory_lock_serializes_concurrent_attempts` |
| `interrupted-migration` | `tests/test_p4_02_postgresql_migrations.py::test_interrupted_migration_rolls_back_and_can_be_retried` |
| `outbox-backlog-growth` | `tests/test_p4_04_archive_outbox.py::test_outage_restart_partial_failure_and_lost_ack_catch_up` |
| `extended-outage-replay` | `tests/test_p4_04_archive_outbox.py::test_outage_restart_partial_failure_and_lost_ack_catch_up` |
| `duplicate-delivery` | `tests/test_p4_05_product_reconciliation.py::test_repeated_cross_source_and_conflicting_deliveries` |
| `conflicting-product-versions` | `tests/test_p4_05_product_reconciliation.py::test_repeated_cross_source_and_conflicting_deliveries` |
| `clock-skew` | `tests/test_p4_01_postgresql_preflight.py::test_transport_and_clock_failures_degrade_optional_archive` |
| `disk-full` | `tests/test_p4_07_disk_pressure.py::test_sqlite_full_keeps_prior_alert_and_outbox_checkpoint` |
| `partial-archive-write` | `tests/test_p4_03_postgresql_archive.py::test_repository_rolls_back_entire_batch_on_failure` |

The matrix test verifies that each referenced function remains present, so the
inventory cannot silently become documentary-only.

## Expected outcomes

### Service behavior

PostgreSQL archive persistence is optional. A PostgreSQL failure does not stop
the local controller or local broadcast authority. Active alert state and its
outbox snapshot are committed together locally; an unsuccessful archive batch
leaves the complete batch queued.

### Readiness

A failed PostgreSQL preflight reports the optional component as `unavailable`
while the service remains capable of local operation. Health exposes the
PostgreSQL state and outbox backlog; it must not claim that a disconnected
archive is required for local broadcast readiness.

### Diagnostic

Relational connectivity, authentication, authorization, transaction,
migration, archive, and persistence failures originate in `SWDB`. Authentication
and privilege failures use `SWDB6001`; other PostgreSQL failures use `SWDB3001`.
`SWGEO` or `SWFACT` may be emitted only when those capabilities independently
degrade; a PostgreSQL outage alone must not fan out into either namespace.
Repeated observations of one continuous outage are coalesced and must not create
an occurrence storm.

### Retry and backlog

Replication drains oldest-first batches of 32. Failures retain the local rows
and retry with bounded exponential delays from 1 through 60 seconds. Recovery
resets the delay. The backlog count and oldest timestamp are the recovery
signals; backlog growth is permitted during an outage and must drain after
reconnection.

### Recovery

PostgreSQL replay is idempotent by stable outbox UUID. A lost commit
acknowledgement or controller restart may replay a batch without duplicating
remote rows. Partial archive writes roll back as a batch, and interrupted
migrations roll back before a later retry. Local broadcasting continues before,
during, and after archive recovery.

## Live-infrastructure boundary

Portable tests exercise transaction boundaries, failure classification, retry,
backlog retention, replay, and diagnostic ownership. They do not replace a live
PostgreSQL fault-injection run for TLS certificates, backend termination,
filesystem exhaustion, or network partition timing. The repository-provided
live gate is:

```text
make phase4-docker-gate
```

The complete focused evidence set is the matrix test plus the referenced P4
pytest nodes. A deployment operator should also run the live gate when changing
PostgreSQL, Compose, storage, TLS, or service-supervision configuration.
