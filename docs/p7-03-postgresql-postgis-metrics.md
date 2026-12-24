# P7-03 PostgreSQL and PostGIS metrics

PostgreSQL/PostGIS measurements are owned by the database adapters. The
`PostgresMetricsCollector` records bounded workload classes (`archive`,
`geographic`, `migration`, and `other`) and never exports SQL text, parameters,
credentials, payloads, UUIDs, or arbitrary query identifiers.

## Metrics

The default registry declares query latency and outcomes, rows read/written,
PostGIS latency, transaction failures, connections, waiting locks, database
size, cumulative write activity, and bounded `pg_stat_statements` groups. The
collector also exposes outbox backlog/drain state, materialized-view refresh
duration, and backup/restore duration hooks.

`collect_server_stats()` treats `pg_stat_statements` and the PostgreSQL server
views as optional telemetry. Missing extensions, permissions, or unavailable
views set the availability gauge to zero where applicable and never alter the
observed database operation or cause broadcasting to fail. Query groups are
limited to four ranked, static classes; the query text is used only inside the
server-side classification query and is not exported.

Call `timed_call()` from a PostgreSQL/PostGIS adapter when a complete operation
needs duration and failure accounting. Archive replication accepts an optional
`PostgresMetricsCollector` and records backlog age and drain count without
changing its retry or outbox semantics.

Retention and sampling remain declarative in the P7-01 measurement schema;
exporter configuration is responsible for enforcing deployment retention.
