# P7-06 benchmark methodology

The benchmark measures a deterministic **synthetic** SeasonalWeather workload.
Use it to compare application paths across releases, not to estimate capacity
or claim production validation. P7-07 separately owns production evidence.

## Rerun and compare

From a source checkout with the repository's locked controller and development
dependencies installed, activate `.venv`. Use a quiet machine and keep the CPU
allocation, power settings, memory limits, filesystem and Python environment
fixed across runs. Record any differences in placement, limits or storage that
are not reflected in the receipt. For a release comparison, use clean checkouts
and save the receipts outside the checkout being changed.

```bash
mkdir -p build/p7-06/dashboards
python -m tools.benchmark run build/p7-06/baseline.json
python -m tools.benchmark run build/p7-06/candidate.json
python -m tools.benchmark report build/p7-06/baseline.json
python -m tools.benchmark compare build/p7-06/baseline.json build/p7-06/candidate.json
python -m tools.benchmark dashboards build/p7-06/dashboards
```

The command never overwrites an output. Keep the full baseline receipt with
its build, profile, hardware, software, reload generations and UTC time window.
The [checked-in synthetic reference](evidence/p7-06-synthetic-reference.md) is
an example report, not a required target or threshold. A run from a dirty tree
is useful for local review, but is not a signed release baseline.

The default is eight warmup operations and five measured windows of 16
operations **per scenario**. For shorter smoke runs or larger samples, set
`--warmup`, `--windows` and `--operations`; repeat the same parameters on both
sides. API requests are scheduled in batches of up to eight tasks
(`--api-concurrency`); this is a bounded closed-loop workload, not a target
arrival rate or a claim that all requests overlap. The other paths are serial.

- A scenario's operation count, start time and monotonic elapsed duration are
  recorded at each window. All fixture setup outside the operation and all
  metric scrapes are excluded from the measurement. Setup explicitly included
  in the operation (for example, scratch staging in the worker) is timed.
- The runner takes one in-process metric snapshot after warmup and after each
  measured window. These are cumulative samples, not interval values. Subtract
  counters and histogram buckets at consecutive boundaries; read gauges as
  point-in-time snapshots. Scenarios that share a registry may show earlier
  series in both snapshots. The event broker has no direct metric in this
  profile; use its validated completed operations and latencies instead.
- Throughput divides completed operations by total measured window time. p50
  and p95 use nearest rank across all measured per-operation samples, excluding
  warmup, queuing before dispatch, and metrics collection. With small windows,
  percentiles are coarse. Any incorrect fixture result aborts the run.
- `compare` rejects incomplete receipts, schema or workload-kind mismatches,
  and differences in fixture fingerprint, workload settings, hardware
  fingerprint fields or configuration generations. It reports software field
  changes separately so an upgrade can still be measured. Hardware fields do
  not prove two runs had the same resource allocation. Use the same machine,
  repeat independent runs, compare the spread (and alternate release order),
  and investigate only differences larger than run-to-run noise. Do not apply
  an automatic regression threshold to this profile.

## Dataset and measurement boundaries

The receipt fingerprints the fixture source and example configuration. The
same indexes, subscriber count, profile, archive records, and grid repeat on
each run. Only temporary SQLite files, configuration candidates and a silent
WAV fixture are written; the harness does not start a service or use a live
source, station, database, credential, provider or broadcast output.

| Scenario | One completed operation | What this does not measure |
| --- | --- | --- |
| API load | ASGI `GET /healthz`, including API middleware and response validation | HTTP network/TLS, authenticated API mixes, expensive endpoints |
| External requests | NWS recovery client parses a fixed empty feature collection from a local ASGI upstream and records a 200 | DNS/TLS, provider capacity, throttling/backoff, real payload diversity |
| Archive writes | Real archive adapter binds a 16-record batch (one parent and 15 deliveries) and commits through a recording connection | PostgreSQL execution, disk I/O, outbox replay, archive growth |
| Spatial queries | Geographic adapter requests eight point IDs from a 64-point WKT grid; the fixture returns the first four ordered features | PostgreSQL/PostGIS evaluation, index scans, planner latency |
| TTS workers | Routine job executes the worker handler and validates, hashes and stages a 480-frame silent WAV at 48 kHz | Engine/provider time, controller admission or on-air publication |
| Event fan-out | Publish one event through the application broker and verify all 32 subscriber queues | Slow-consumer overload, SSE encoding or network delivery |
| Configuration reload | Alternate dedupe TTL 900/901; await a real durable reload and verify the committed generation | Live dependency probes, blocked safe points, rollout or restarts |
| SWWP | Controller/worker registration, heartbeat and drain through the SWWP codec and state machines | WebSocket/TLS network cost, assignment throughput, reconnect storms |

The reload starts at generation 0; each successful operation increments it
once, including warmup. The example YAML is copied to disposable candidates,
not used as live service configuration. The archive and geographic measurements
are Python adapter-path timings, even when their samples have PostgreSQL or
PostGIS metric names. To study the servers themselves, use an isolated topology
with a real disposable dataset, server statistics and an explicitly separate
receipt. The existing [P6 gate](p6-06-monitoring-runbooks-stable-gate.md) shows
how to provision and verify such a topology; its functional timings are not a
substitute for this baseline or for a server benchmark.

## Dashboards and longer collection windows

Import the two generated Grafana JSON files into a Grafana instance backed by a
Prometheus-compatible collector. Select the data source and **one** scrape job
for the topology under test. For longer, separately labelled integration or
production runs, set a fixed controller scrape interval (start with 15 s),
record the actual interval, and select the absolute measured window in Grafana.
Allow multiple scrapes within each rate window; a missing series, unavailable
snapshot or undersampled rate is not a measured zero. The offline runner can
finish a window before a Prometheus scrape; its own snapshots are the source
for that run and are not uploaded by this command.

- **Overview:** correlate API/egress request rates and p95s with database
  timings, rows written and outbox pressure. SSE sessions show connection
  activity, not event loss or delivery time.
- **Execution:** correlate TTS/admission durations, job wait or queue age,
  SWWP registrations and errors, and reload outcomes. Read queue gauges with
  snapshot availability. Look across adjacent windows and instances rather
  than treating a tail-latency spike as a root cause.

Rates handle counter resets, and histogram p95s are bucket-based approximations
(not the runner's exact nearest-rank samples). Before comparing dashboard
windows, align scrape intervals, warmup and workload rates; verify any inferred
bottleneck against traces or owner data. Metrics and dashboards neither replace
durable state nor justify Redis, caching, replica or scheduling changes by
themselves. See [measurement policy](p7-01-measurement-schema.md) and
[collector integration](p2-07-observability.md).
