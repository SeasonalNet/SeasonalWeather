# P7-07 production evidence collection

This document defines the P7-07 operational measurement period: how a
deployment is observed, what evidence is captured, and how the evidence is
validated and packaged for the P7-08 analysis packet. It is a runbook for
operators running an accepted deployment under real workloads.

Boundaries:

- This packet never runs against a live deployment from the repository.
  All validation described here is portable and offline; the `validate`
  command audits an operator-captured evidence directory.
- Production evidence is not P7-06 benchmark evidence. P7-06 measures a
  deterministic synthetic workload
  ([benchmark methodology](p7-06-benchmark-methodology.md)); P7-07 measures
  an actual deployment. The two must not be mixed in one directory.
- A validated receipt records that a measurement period was collected and
  internally consistent. It never claims production validation by itself;
  the receipt's `production_validation_claim` field is always `false`.
  Representativeness and the §47 architecture decisions remain P7-08's job.

## Approved measurement period

The measurement period is an agreed observation window of live controller
`/metrics` scrape snapshots plus any external resource sources listed in the
manifest.

- Recommended period: **at least 7 consecutive days** so the window covers
  daily and weekly alert/product cycles. The validator's absolute floors are
  lower and always enforced: a span of at least 86,400 seconds (24 hours), a
  maximum inter-snapshot gap of 3,600 seconds, and at least 2 snapshots.
- Fix the controller scrape interval before the period starts (start with
  15 s for continuous scraping, or 15 min for snapshot-per-cron capture) and
  record the actual interval in the manifest. The validator does not guess
  the cadence; it audits declared bounds against observed snapshot
  timestamps.
- Record the deployment identity, workload class (`production`), and any
  known incidents in the manifest anomaly ledger before drawing
  conclusions.

Fail-closed rule (same principle as the P7-06 methodology): a missing
series, an unavailable snapshot, or an undersampled rate is **not** a
measured zero. Validation fails closed when a coverage dimension has no
observed families unless the manifest gap ledger explicitly documents it.

## Evidence directory layout

```text
<evidence-dir>/
  manifest.json            # required; operator-declared metadata
  samples/
    20261201T000000Z.prom  # controller /metrics snapshot per capture
    20261201T001500Z.prom
    ...
  receipt.json             # written by validate; never overwritten
```

Snapshot file names must be UTC timestamps in `YYYYMMDDTHHMMSSZ.prom`
form. Only `.prom` files belong in `samples/`; anything else fails
validation. Duplicate timestamps fail validation.

## Capture recipe

Capture snapshots directly from the controller's metrics endpoint
(port 9080 per [observability](p2-07-observability.md)); no proxy that
rewrites family names may sit in front of the capture:

```sh
curl -fsS http://127.0.0.1:9080/metrics -o "samples/$(date -u +%Y%m%dT%H%M%SZ).prom"
```

A cron entry or systemd timer at the fixed interval performs this
unattended. Host/container resource consumption (CPU, memory, disk) is not
exported by the controller registry; capture it from the external sources
documented for the deployment (for example Node Exporter on port 9100 or
cAdvisor on port 8080, per the P7-06 dashboard methodology) and record
those sources in the manifest `external_sources` list.

### Containerized collector sidecar

The compose stack ships an optional, opt-in `evidence-collector` sidecar
(`evidence` profile) that runs the same capture loop unattended inside a
public `curlimages/curl` container. Enable it with:

```sh
docker compose --profile evidence up -d evidence-collector
```

Behavior and configuration:

- The sidecar starts only after the controller reports ready
  (`depends_on` with `condition: service_healthy`); if the controller
  never becomes ready the sidecar captures nothing, which is an honest
  gap rather than fabricated evidence.
- Every successful scrape is staged in `.collector-staging/` and moved
  atomically into `samples/` only after the full body lands, so the
  validator never observes a partial snapshot.
- A failed scrape (controller down, timeout) writes nothing. Missing
  samples are coverage gaps; the manifest gap ledger documents them.
- The sidecar runs as UID/GID `10001`, holds no credentials, mounts the
  collector script read-only, and writes only to the evidence directory.
  Pre-create the host evidence directory owned by `10001:10001`:

  ```sh
  mkdir -p evidence && sudo chown 10001:10001 evidence
  ```

- Environment overrides:

  | Variable | Default | Meaning |
  | --- | --- | --- |
  | `SEASONALWEATHER_EVIDENCE_DIR` | `./evidence` | Host directory bind-mounted at `/evidence`. |
  | `SEASONALWEATHER_EVIDENCE_COLLECTOR_IMAGE` | `curlimages/curl:8.11.1` | Collector image (public; no SeasonalWeather image). |
  | `SEASONALWEATHER_EVIDENCE_COLLECTOR_INTERVAL_SECONDS` | `900` | Capture interval in seconds; must match the manifest `scrape_interval_seconds`. |

The sidecar never writes `manifest.json` or `receipt.json`. The operator
still authors the manifest (including the declared scrape interval, which
must equal `SEASONALWEATHER_EVIDENCE_COLLECTOR_INTERVAL_SECONDS`) and
validation remains the fail-closed step documented below.

## Manifest reference

`manifest.json` fields:

| Field | Required | Meaning |
| --- | --- | --- |
| `schema_version` | yes | Must be `seasonalweather.p7-07-evidence.v1`. |
| `deployment` | yes | Deployment identity (host, cluster, or environment name). |
| `workload` | yes | Must be `production`; synthetic evidence belongs to P7-06. |
| `scrape_interval_seconds` | yes | Declared capture cadence in seconds. |
| `policy.min_duration_seconds` | yes | Declared minimum period; floors at 86,400 s. |
| `policy.max_gap_seconds` | yes | Maximum tolerated inter-snapshot gap; floors at 60 s, ceilings at 3,600 s. |
| `policy.min_samples` | yes | Minimum snapshot count; floors at 2. |
| `external_sources` | no | Resource sources outside the controller registry (e.g. `node-exporter:9100`). |
| `gaps` | no | Ledger of coverage dimensions intentionally absent, each with `dimension` and `reason`. |
| `anomalies` | no | Ledger of incidents observed during the period, each with `description` and `impact`. |

Example:

```json
{
  "schema_version": "seasonalweather.p7-07-evidence.v1",
  "deployment": "wx-studio-primary",
  "workload": "production",
  "scrape_interval_seconds": 900,
  "policy": {
    "min_duration_seconds": 604800,
    "max_gap_seconds": 3600,
    "min_samples": 100
  },
  "external_sources": ["node-exporter:9100"],
  "gaps": [
    {
      "dimension": "event_fanout",
      "reason": "No SSE clients subscribed during the period; command telemetry is the fan-out evidence."
    }
  ],
  "anomalies": [
    {
      "description": "NWS API outage 2026-12-03T14:00Z to 2026-12-03T16:30Z",
      "impact": "Outbound request rates and latency understate normal load for that window."
    }
  ]
}
```

Anomalies are echoed into the receipt; validation never silently
extrapolates around them. Gaps are echoed too, and the receipt marks the
affected dimension `gap_documented` with `dimensions_fully_observed:
false`.

## Coverage matrix

The matrix maps the packet's measurement goals (Revision 11 plan §42 and
the §47 Phase 7 decision questions) onto metric families registered by
`create_default_metrics()`. Tests enforce that every cited family exists in
the runtime registry, so this table cannot drift from the code. The
canonical machine-readable source is `tools/p7_07_evidence.py`;
`.venv/bin/python -m tools.p7_07_evidence matrix` prints it.

| Dimension | Question | Families |
| --- | --- | --- |
| `external_request_rates` | §42 actual external request rates; §47 whether Redis or caching removes a measured bottleneck | `seasonalweather_outbound_requests_total`, `seasonalweather_outbound_request_duration_seconds`, `seasonalweather_outbound_response_bytes_total`, `seasonalweather_outbound_retries_total`, `seasonalweather_outbound_timeouts_total`, `seasonalweather_outbound_throttled_total` |
| `request_repetition` | §42 repeated request opportunities and cacheability of outbound products | `seasonalweather_outbound_cacheability_total`, `seasonalweather_outbound_products_total`, `seasonalweather_outbound_backoff_seconds` |
| `api_load_concurrency` | §44 API load by client/route; §47 whether multiple API replicas are needed | `seasonalweather_api_requests_total`, `seasonalweather_api_concurrent_requests`, `seasonalweather_api_request_duration_seconds`, `seasonalweather_api_rate_limit_total`, `seasonalweather_api_expensive_requests_total`, `seasonalweather_api_idempotency_total`, `seasonalweather_api_authentication_total` |
| `database_load` | §42 database load: query volume, latency, rows, write rate, connections | `seasonalweather_postgresql_queries_total`, `seasonalweather_postgresql_query_duration_seconds`, `seasonalweather_postgresql_rows_read_total`, `seasonalweather_postgresql_rows_written_total`, `seasonalweather_postgresql_transaction_failures_total`, `seasonalweather_postgresql_write_rate`, `seasonalweather_postgresql_connections`, `seasonalweather_postgresql_connection_limit`, `seasonalweather_postgresql_locks` |
| `spatial_query_reuse` | §47 whether expensive PostgreSQL/PostGIS queries repeat and how they are served | `seasonalweather_postgis_query_duration_seconds`, `seasonalweather_postgresql_query_calls`, `seasonalweather_postgresql_query_time_seconds`, `seasonalweather_postgresql_query_rows`, `seasonalweather_postgresql_sequential_scans`, `seasonalweather_postgresql_index_scans`, `seasonalweather_postgresql_shared_blocks_hit`, `seasonalweather_postgresql_shared_blocks_read` |
| `tts_duplication_contention` | §42 TTS duplication; §47 whether TTS workers contend | `seasonalweather_tts_requests_total`, `seasonalweather_tts_results_total`, `seasonalweather_tts_errors_total`, `seasonalweather_tts_duplicate_total`, `seasonalweather_tts_admission_wait_seconds`, `seasonalweather_tts_synthesis_duration_seconds`, `seasonalweather_tts_fallback_total`, `seasonalweather_tts_lkg_reuse_total` |
| `worker_capacity` | Worker and capability capacity under the measured period | `seasonalweather_capability_effective_slots`, `worker_assignments_active`, `worker_assignments_completed_total`, `worker_capability_state`, `worker_heartbeats_total`, `seasonalweather_swwp_registrations_total`, `seasonalweather_swwp_sessions_active`, `seasonalweather_swwp_heartbeat_failures_total` |
| `event_fanout` | §42 event-fan-out requirements; §47 whether fan-out fails with in-process brokers | `seasonalweather_api_sse_sessions_active`, `seasonalweather_api_sse_sessions_total`, `seasonalweather_command_transitions_total`, `seasonalweather_command_admission_total`, `seasonalweather_command_wait_seconds`, `seasonalweather_command_execution_seconds` |
| `latency_targets` | §47 whether the current architecture meets latency targets | `seasonalweather_api_request_duration_seconds`, `seasonalweather_outbound_request_duration_seconds`, `seasonalweather_tts_synthesis_duration_seconds`, `seasonalweather_job_execution_seconds`, `seasonalweather_command_execution_seconds`, `seasonalweather_postgresql_query_duration_seconds`, `seasonalweather_postgis_query_duration_seconds` |
| `backlog_behavior` | Job queue and outbox backlog growth and drainage under the measured period | `seasonalweather_job_queue_depth`, `seasonalweather_job_queue_oldest_pending_age_seconds`, `seasonalweather_job_queue_snapshot_available`, `seasonalweather_job_queue_wait_seconds`, `seasonalweather_postgresql_outbox_backlog`, `seasonalweather_postgresql_outbox_backlog_age_seconds`, `seasonalweather_postgresql_outbox_drained_total` |
| `resource_consumption` | Resource consumption during the measured period (host/container sources are external) | `seasonalweather_postgresql_database_size_bytes`, `seasonalweather_postgresql_connections`, `seasonalweather_postgresql_connection_limit`, `seasonalweather_postgresql_locks`, `worker_assignments_active` |

Event fan-out note: the in-process event broker exports no direct metric
family. Per the P7-06 methodology, SSE session and command lifecycle
telemetry is the fan-out evidence for this packet.

## Validation and receipt

Validate a completed evidence directory and write its receipt:

```sh
.venv/bin/python -m tools.p7_07_evidence validate --evidence-dir <evidence-dir>
```

The validator fails closed and prints every aggregated reason on any
violation: malformed or missing snapshots, unknown metric families outside
the runtime registry, snapshot gaps beyond the declared policy, a period
shorter than policy, too few snapshots, a coverage dimension with no
observed families and no ledgered gap, or a gap ledger naming an unknown
dimension. A receipt is produced only for a collection that passes every
rule.

The receipt (`receipt.json`) records the measured window, declared policy,
per-dimension coverage status (`covered`, `partial`, or
`gap_documented`), the gap and anomaly ledgers verbatim, the registry
families not cited by the matrix (`uncited_registry_families`), and SHA-256
digests of the manifest and every snapshot. The command refuses to
overwrite an existing receipt; re-run with `--output` to write to a new
path.

## Handoff to P7-08

The receipt is the durable input for the P7-08 analysis packet, which
interprets the evidence against the §47 decision questions (caching/Redis
value, replica needs, latency-target compliance) and judges whether the
measurement period is representative of real operating conditions. P7-08 is
not authorized by this packet. Keep the receipt, manifest, and snapshot
files together; the receipt's digests let P7-08 verify it received the
original evidence unmodified.