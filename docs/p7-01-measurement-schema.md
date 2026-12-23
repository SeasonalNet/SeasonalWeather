# P7-01 measurement schema and cardinality policy

P7-01 establishes the application measurement contract. Instrumentation remains
owned by the subsystem that observes the condition; this policy prevents a
producer from turning request data, credentials, or arbitrary identifiers into
metric series.

## Metric contract

`seasonalweather.observability.schema` validates metric names, types, label
names, histogram buckets, retention metadata, sampling rates, and a maximum
series count. `MetricsRegistry` applies the same validation and rejects a new
label set once that metric reaches its `max_series` limit (256 by default).
Metric label values are printable, whitespace-free, and bounded to 128
characters. Values containing credentials, tokens, API keys, raw/text/content
fields, or payload markers are rejected rather than exported.

Retention is declarative policy metadata for downstream exporter and collector
configuration. The in-process registry does not expire series, and the text
exposition does not configure collector retention. Because many
Prometheus-compatible collectors enforce retention globally rather than per
family, deployment configuration must reconcile these declarations explicitly.
Sampling is declared as a ratio in `(0, 1]`; P7-02 and later instrumentation may
use it without changing the schema contract.

Worker telemetry remains a separate versioned allowlist. The controller
validates the worker name, kind, labels, value, and bounded content before it
enters the registry; rejected samples are counted without copying their raw
contents into a metric or acknowledgment.

## Ownership and lifecycle

The subsystem that owns a condition owns its instrumentation: outbound requests
and API handlers own request measurements; PostgreSQL/PostGIS adapters own DB
and geography measurements; derived-fact and authentication services own their
bounded diagnostic measurements; TTS, command, job, worker, and SWWP services
own their operation measurements; capabilities, diagnostics, reload, build,
and lifecycle code own only their corresponding state transitions. Producers
must use this shared schema and must not export another subsystem's payload or
identifiers.

## Diagnostic dimensions

Diagnostic metric families use only these dimensions:

- `diagnostic_namespace` — an active product namespace from the authoritative
  registry;
- `diagnostic_class` — one allocated condition band `0` through `8`; and
- `diagnostic_code` — a catalog-shaped code whose namespace and class match the
  other two dimensions.

`SWDB`, `SWGEO`, `SWFACT`, `SWAUTH`, and `SWSEG` therefore remain distinguishable
in dashboards without exporting arbitrary rule IDs or occurrence identifiers.
Reserved `SWCACHE` and `SWREDIS`, and developer-only `SWARCH`, are rejected.

No metric or telemetry value may contain credentials, tokens, API keys, raw
synthesis text, alert content, job payloads, or unbounded identifiers. Use
bounded enums, catalog codes, opaque bounded identities with a series limit,
and correlation fields for operational context. Do not use metric labels for
full request paths, product text, synthesis input, job arguments, database
statements, or other arbitrary payloads.
