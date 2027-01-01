"""Thread-safe, bounded Prometheus text metrics without a runtime dependency."""

from __future__ import annotations

import math
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import final

from seasonalweather.swwp.messages import WorkerTelemetry, WorkerTelemetrySample

from .job_metrics import register_job_metrics
from .lifecycle_metrics import register_lifecycle_metrics
from .schema import (
    DEFAULT_MAX_SERIES,
    DEFAULT_RETENTION_SECONDS,
    DEFAULT_SAMPLE_RATE,
    DIAGNOSTIC_LABELS,
    MeasurementPolicyError,
    validate_diagnostic_dimensions,
    validate_metric_label_value,
    validate_metric_labels,
    validate_metric_schema,
)
from .telemetry import TelemetryAllowlist, TelemetryRejection, default_telemetry_allowlist
from .worker_metrics import register_worker_metrics

EVENT_LOOP_LAG_GAUGE = "seasonalweather_event_loop_lag_seconds"
EVENT_LOOP_LAG_HISTOGRAM = "seasonalweather_event_loop_lag_duration_seconds"


class MetricError(ValueError):
    """Raised when a metric or label violates the bounded registry contract."""


@dataclass(frozen=True)
class MetricDefinition:
    name: str
    help: str
    kind: str
    labels: tuple[str, ...]
    buckets: tuple[float, ...] = ()
    max_series: int = DEFAULT_MAX_SERIES
    retention_seconds: int = DEFAULT_RETENTION_SECONDS
    sample_rate: float = DEFAULT_SAMPLE_RATE


@final
class MetricsRegistry:
    """A deterministic metric registry with explicit names and label schemas."""

    def __init__(self) -> None:
        self._definitions: dict[str, MetricDefinition] = {}
        self._values: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._histograms: dict[tuple[str, tuple[tuple[str, str], ...]], tuple[list[int], float, int]] = {}
        self._lock: threading.Lock = threading.Lock()

    def register_counter(
        self,
        name: str,
        help: str,
        *,
        labels: Iterable[str] = (),
        max_series: int = DEFAULT_MAX_SERIES,
        retention_seconds: int = DEFAULT_RETENTION_SECONDS,
        sample_rate: float = DEFAULT_SAMPLE_RATE,
    ) -> None:
        self._register(
            MetricDefinition(
                name,
                help,
                "counter",
                self._labels(labels),
                max_series=max_series,
                retention_seconds=retention_seconds,
                sample_rate=sample_rate,
            )
        )

    def register_gauge(
        self,
        name: str,
        help: str,
        *,
        labels: Iterable[str] = (),
        max_series: int = DEFAULT_MAX_SERIES,
        retention_seconds: int = DEFAULT_RETENTION_SECONDS,
        sample_rate: float = DEFAULT_SAMPLE_RATE,
    ) -> None:
        self._register(
            MetricDefinition(
                name,
                help,
                "gauge",
                self._labels(labels),
                max_series=max_series,
                retention_seconds=retention_seconds,
                sample_rate=sample_rate,
            )
        )

    def register_histogram(
        self,
        name: str,
        help: str,
        *,
        labels: Iterable[str] = (),
        buckets: Iterable[float] = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
        max_series: int = DEFAULT_MAX_SERIES,
        retention_seconds: int = DEFAULT_RETENTION_SECONDS,
        sample_rate: float = DEFAULT_SAMPLE_RATE,
    ) -> None:
        self._register(
            MetricDefinition(
                name,
                help,
                "histogram",
                self._labels(labels),
                tuple(buckets),
                max_series,
                retention_seconds,
                sample_rate,
            )
        )

    def inc(self, name: str, value: float = 1.0, *, labels: Mapping[str, object] | None = None) -> None:
        normalized_value = _metric_value(value, allow_negative=False, kind="counter increment")
        definition, key = self._key(name, labels)
        if definition.kind != "counter":
            raise MetricError(f"{name} is not a counter")
        with self._lock:
            self._ensure_series_capacity(definition, key, self._values)
            total = self._values.get(key, 0.0) + normalized_value
            self._values[key] = _metric_value(total, allow_negative=False, kind="counter total")

    def safe_inc(self, name: str, value: float = 1.0, *, labels: Mapping[str, object] | None = None) -> bool:
        """Record optional telemetry without affecting the instrumented work."""
        try:
            self.inc(name, value, labels=labels)
        except MetricError:
            return False
        return True

    def set(self, name: str, value: float, *, labels: Mapping[str, object] | None = None) -> None:
        normalized_value = _metric_value(value, allow_negative=True, kind="gauge value")
        definition, key = self._key(name, labels)
        if definition.kind != "gauge":
            raise MetricError(f"{name} is not a gauge")
        with self._lock:
            self._ensure_series_capacity(definition, key, self._values)
            self._values[key] = normalized_value

    def safe_set(self, name: str, value: float, *, labels: Mapping[str, object] | None = None) -> bool:
        try:
            self.set(name, value, labels=labels)
        except MetricError:
            return False
        return True

    def set_one_hot(self, name: str, label: str, value: str) -> None:
        """Set one labeled gauge state and remove the previously active state."""

        definition = self._definitions.get(name)
        if definition is None or definition.kind != "gauge" or definition.labels != (label,):
            raise MetricError(f"{name} is not a one-label gauge")
        normalized = self._key(name, {label: value})[1]
        with self._lock:
            self._values = {key: current for key, current in self._values.items() if key[0] != name}
            self._values[normalized] = 1.0

    def observe(self, name: str, value: float, *, labels: Mapping[str, object] | None = None) -> None:
        normalized_value = _metric_value(value, allow_negative=False, kind="histogram observation")
        definition, key = self._key(name, labels)
        if definition.kind != "histogram":
            raise MetricError(f"{name} is not a histogram")
        with self._lock:
            self._ensure_series_capacity(definition, key, self._histograms)
            counts, total, observations = self._histograms.get(
                key,
                ([0 for _ in definition.buckets], 0.0, 0),
            )
            for index, bucket in enumerate(definition.buckets):
                if normalized_value <= bucket:
                    counts[index] += 1
            self._histograms[key] = (counts, total + normalized_value, observations + 1)

    def safe_observe(self, name: str, value: float, *, labels: Mapping[str, object] | None = None) -> bool:
        try:
            self.observe(name, value, labels=labels)
        except MetricError:
            return False
        return True

    def render(self) -> str:
        lines: list[str] = []
        with self._lock:
            for name in sorted(self._definitions):
                definition = self._definitions[name]
                lines.extend((f"# HELP {name} {_escape_help(definition.help)}", f"# TYPE {name} {definition.kind}"))
                keys = sorted(key for key in self._values if key[0] == name)
                for key in keys:
                    lines.append(f"{name}{_render_labels(key[1])} {_number(self._values[key])}")
                histogram_keys = sorted(key for key in self._histograms if key[0] == name)
                for key in histogram_keys:
                    labels, total, observations = self._histograms[key]
                    cumulative_labels = dict(key[1])
                    for bucket, count in zip(definition.buckets, labels, strict=True):
                        cumulative_labels["le"] = _number(bucket)
                        lines.append(f"{name}_bucket{_render_labels(tuple(sorted(cumulative_labels.items())))} {count}")
                    cumulative_labels["le"] = "+Inf"
                    lines.append(
                        f"{name}_bucket{_render_labels(tuple(sorted(cumulative_labels.items())))} {observations}"
                    )
                    lines.append(f"{name}_count{_render_labels(key[1])} {observations}")
                    lines.append(f"{name}_sum{_render_labels(key[1])} {_number(total)}")
        return "\n".join(lines) + "\n"

    def accept_worker_sample(
        self,
        sample: WorkerTelemetrySample,
        *,
        labels: Mapping[str, object] | None = None,
    ) -> None:
        """Apply one already-typed allowlisted worker sample."""

        name = sample.name
        kind = sample.kind.value
        value = sample.value
        merged = dict(labels or {})
        merged.update(sample.labels)
        if kind == "counter":
            self.inc(name, value, labels=merged)
        elif kind == "gauge":
            self.set(name, value, labels=merged)
        else:
            raise MetricError("worker telemetry kind is not supported")

    def _register(self, definition: MetricDefinition) -> None:
        try:
            schema = validate_metric_schema(
                definition.name,
                definition.kind,
                definition.labels,
                buckets=definition.buckets,
                max_series=definition.max_series,
                retention_seconds=definition.retention_seconds,
                sample_rate=definition.sample_rate,
            )
        except MeasurementPolicyError as exc:
            raise MetricError(str(exc)) from exc
        _validate_metric_help(definition.help)
        normalized = MetricDefinition(
            schema.name,
            definition.help,
            schema.kind,
            schema.labels,
            schema.buckets,
            schema.max_series,
            schema.retention_seconds,
            schema.sample_rate,
        )
        with self._lock:
            prior = self._definitions.get(normalized.name)
            if prior is not None and prior != normalized:
                raise MetricError(f"metric {normalized.name} was registered with a different schema")
            _ensure_metric_name_compatibility(normalized, self._definitions.values())
            self._definitions[normalized.name] = normalized

    @staticmethod
    def _labels(labels: Iterable[str]) -> tuple[str, ...]:
        try:
            return validate_metric_labels(labels)
        except MeasurementPolicyError as exc:
            raise MetricError(str(exc)) from exc

    @staticmethod
    def _ensure_series_capacity(
        definition: MetricDefinition,
        key: tuple[str, tuple[tuple[str, str], ...]],
        values: Mapping[tuple[str, tuple[tuple[str, str], ...]], object],
    ) -> None:
        if key not in values and sum(item[0] == definition.name for item in values) >= definition.max_series:
            raise MetricError(f"metric {definition.name} exceeded its cardinality limit")

    def _key(
        self, name: str, labels: Mapping[str, object] | None
    ) -> tuple[MetricDefinition, tuple[str, tuple[tuple[str, str], ...]]]:
        with self._lock:
            try:
                definition = self._definitions[name]
            except KeyError as exc:
                raise MetricError(f"metric {name} is not registered") from exc
        normalized = _normalize_metric_label_values(definition, labels or {})
        return definition, (name, normalized)


@final
class WorkerTelemetryMetricsPort:
    """Controller-side SWWP port that applies only allowlisted worker samples."""

    def __init__(
        self,
        registry: MetricsRegistry,
        *,
        allowlist: TelemetryAllowlist | None = None,
    ) -> None:
        self.registry: MetricsRegistry = registry
        self.allowlist: TelemetryAllowlist = allowlist or default_telemetry_allowlist()

    def handle(
        self,
        telemetry: WorkerTelemetry,
        *,
        worker_id: str,
        worker_instance_id: str,
        session_id: str,
        worker_epoch: int,
    ) -> tuple[int, int, str]:
        if telemetry.schema_version != self.allowlist.schema_version:
            count = len(telemetry.samples)
            record_worker_telemetry(self.registry, "dropped", "schema_unsupported", count)
            return 0, count, "worker telemetry schema unsupported"

        worker_labels = {
            "worker_id": worker_id,
            "worker_instance_id": worker_instance_id,
            "swwp_session": session_id,
            "worker_epoch": str(worker_epoch),
        }
        accepted = 0
        rejected = 0
        reasons: set[str] = set()
        for sample in telemetry.samples:
            try:
                self.allowlist.validate(sample)
                self.registry.accept_worker_sample(
                    sample,
                    labels=worker_labels,
                )
            except (MetricError, TelemetryRejection) as exc:
                rejected += 1
                reason = exc.reason if isinstance(exc, TelemetryRejection) else "metric_rejected"
                reasons.add(reason)
                record_worker_telemetry(self.registry, "rejected", reason, 1)
                if not self.registry.safe_inc(
                    "seasonalweather_worker_telemetry_rejected_total",
                    labels={"reason": reason, **worker_labels},
                ):
                    reasons.add("rejection_metric_unavailable")
            else:
                accepted += 1
        record_worker_telemetry(self.registry, "accepted", "allowlisted", accepted)
        summary = "accepted" if not rejected else f"accepted={accepted};rejected={rejected}"
        if reasons:
            summary += ";reasons=" + ",".join(sorted(reasons))[:128]
        return accepted, rejected, summary


def record_worker_telemetry(registry: MetricsRegistry | None, outcome: str, reason: str, count: int) -> None:
    if registry is not None and count:
        _ = registry.safe_inc(
            "seasonalweather_worker_telemetry_samples_total", count, labels={"outcome": outcome, "reason": reason}
        )


def _validate_metric_help(value: object) -> None:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise MetricError("metric help text is required, printable, and bounded")
    if any(not character.isprintable() for character in value):
        raise MetricError("metric help text is required, printable, and bounded")


def _ensure_metric_name_compatibility(
    definition: MetricDefinition,
    existing: Iterable[MetricDefinition],
) -> None:
    emitted_names = _emitted_metric_names(definition)
    for prior in existing:
        if prior.name != definition.name and emitted_names.intersection(_emitted_metric_names(prior)):
            raise MetricError(f"metric {definition.name} conflicts with emitted metric names")


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _escape_help(value: str) -> str:
    return value.replace("\\", "\\\\")


def _emitted_metric_names(definition: MetricDefinition) -> frozenset[str]:
    if definition.kind == "histogram":
        return frozenset(
            {
                definition.name,
                f"{definition.name}_bucket",
                f"{definition.name}_count",
                f"{definition.name}_sum",
            }
        )
    return frozenset({definition.name})


def _render_labels(labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return ""
    return "{" + ",".join(f'{key}="{_escape(value)}"' for key, value in labels) + "}"


def _normalize_metric_label_values(
    definition: MetricDefinition,
    values: Mapping[str, object],
) -> tuple[tuple[str, str], ...]:
    if set(values) != set(definition.labels):
        raise MetricError(f"labels for {definition.name} must be exactly {definition.labels}")
    normalized: list[tuple[str, str]] = []
    for key in definition.labels:
        try:
            value = validate_metric_label_value(key, values[key])
        except MeasurementPolicyError as exc:
            raise MetricError(str(exc)) from exc
        normalized.append((key, value))
    normalized_values = dict(normalized)
    if set(DIAGNOSTIC_LABELS).issubset(normalized_values):
        try:
            validate_diagnostic_dimensions(
                normalized_values["diagnostic_namespace"],
                normalized_values["diagnostic_class"],
                normalized_values["diagnostic_code"],
            )
        except MeasurementPolicyError as exc:
            raise MetricError(str(exc)) from exc
    return tuple(normalized)


def _metric_value(value: float, *, allow_negative: bool, kind: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MetricError(f"{kind}s must be finite" + ("" if allow_negative else " and non-negative"))
    try:
        normalized = float(value)
    except OverflowError as exc:
        raise MetricError(f"{kind}s must be finite" + ("" if allow_negative else " and non-negative")) from exc
    if not math.isfinite(normalized) or (not allow_negative and normalized < 0):
        raise MetricError(f"{kind}s must be finite" + ("" if allow_negative else " and non-negative"))
    return normalized


def _number(value: float) -> str:
    return str(int(value)) if value.is_integer() else format(value, ".12g")


def create_default_metrics() -> MetricsRegistry:
    registry = MetricsRegistry()
    registry.register_gauge(
        EVENT_LOOP_LAG_GAUGE,
        "Latest controller event-loop scheduling delay in seconds.",
        max_series=1,
    )
    registry.register_histogram(
        EVENT_LOOP_LAG_HISTOGRAM,
        "Distribution of controller event-loop scheduling delays in seconds.",
        max_series=1,
    )
    registry.register_counter(
        "seasonalweather_ern_events_total",
        "ERN decoded events by bounded disposition.",
        labels=("disposition",),
        max_series=8,
    )
    registry.register_counter(
        "seasonalweather_ern_decoder_restarts_total",
        "ERN decoder process restarts.",
        max_series=1,
    )
    registry.register_gauge(
        "seasonalweather_ern_decoder_active",
        "Whether the ERN decoder process is currently running (1) or not (0).",
        max_series=1,
    )
    registry.register_counter(
        "seasonalweather_ipaws_polls_total",
        "IPAWS poll attempts by bounded outcome.",
        labels=("outcome",),
        max_series=2,
    )
    registry.register_counter(
        "seasonalweather_outbound_requests_total",
        "Bounded outbound HTTP request attempts by client and operation.",
        labels=("client", "mode", "operation", "status"),
        max_series=128,
    )
    registry.register_histogram(
        "seasonalweather_outbound_request_duration_seconds",
        "Bounded outbound request latency in seconds.",
        labels=("client", "mode", "operation"),
        max_series=64,
    )
    registry.register_counter(
        "seasonalweather_outbound_response_bytes_total",
        "Bytes received from bounded outbound requests.",
        labels=("client", "mode", "operation"),
        max_series=64,
    )
    registry.register_counter(
        "seasonalweather_outbound_retries_total",
        "Outbound retries by bounded client operation and reason.",
        labels=("client", "operation", "reason"),
        max_series=64,
    )
    registry.register_histogram(
        "seasonalweather_outbound_backoff_seconds",
        "Outbound retry backoff duration in seconds.",
        labels=("client", "operation"),
        max_series=32,
    )
    registry.register_counter(
        "seasonalweather_outbound_throttled_total",
        "Outbound responses classified as throttled.",
        labels=("client", "operation"),
        max_series=32,
    )
    registry.register_counter(
        "seasonalweather_outbound_timeouts_total",
        "Outbound requests that timed out.",
        labels=("client", "operation"),
        max_series=32,
    )
    registry.register_counter(
        "seasonalweather_outbound_cacheability_total",
        "Outbound responses classified by bounded cacheability.",
        labels=("client", "operation", "cacheability"),
        max_series=64,
    )
    registry.register_counter(
        "seasonalweather_outbound_products_total",
        "Outbound product attribution by bounded product and office.",
        labels=("client", "office", "product_type"),
        max_series=64,
    )
    registry.register_counter(
        "seasonalweather_api_requests_total",
        "HTTP requests handled by the controller.",
        labels=("method", "route", "status"),
    )
    registry.register_histogram(
        "seasonalweather_api_request_duration_seconds",
        "Controller HTTP request duration in seconds.",
        labels=("method", "route"),
    )
    registry.register_counter(
        "seasonalweather_api_request_bytes_total",
        "Inbound and outbound API bytes observed at the HTTP boundary.",
        labels=("direction", "method", "route"),
        max_series=128,
    )
    registry.register_gauge(
        "seasonalweather_api_concurrent_requests",
        "Current number of in-flight HTTP requests.",
    )
    registry.register_counter(
        "seasonalweather_api_authentication_total",
        "Authentication exchanges and decisions by bounded operation and result.",
        labels=("operation", "result"),
        max_series=32,
    )
    registry.register_counter(
        "seasonalweather_api_rate_limit_total",
        "API rate-limit decisions by route and bounded result.",
        labels=("route", "result"),
        max_series=64,
    )
    registry.register_counter(
        "seasonalweather_api_sse_sessions_total",
        "SSE session lifecycle events.",
        labels=("result",),
        max_series=8,
    )
    registry.register_gauge(
        "seasonalweather_api_sse_sessions_active",
        "Current number of active SSE sessions.",
    )
    registry.register_counter(
        "seasonalweather_api_upload_bytes_total",
        "Uploaded audio bytes by bounded route and result.",
        labels=("route", "result"),
        max_series=16,
    )
    registry.register_counter(
        "seasonalweather_api_idempotency_total",
        "Idempotency outcomes by bounded route and result.",
        labels=("route", "result"),
        max_series=64,
    )
    registry.register_counter(
        "seasonalweather_api_expensive_requests_total",
        "Requests to bounded expensive API route classes.",
        labels=("route",),
        max_series=64,
    )
    registry.register_gauge(
        "seasonalweather_swwp_sessions_active",
        "Current number of active SWWP worker sessions.",
    )
    registry.register_counter(
        "seasonalweather_swwp_sessions_total",
        "SWWP worker session lifecycle events.",
        labels=("result",),
        max_series=16,
    )
    registry.register_counter(
        "seasonalweather_swwp_messages_total",
        "SWWP messages transferred by bounded direction.",
        labels=("direction",),
        max_series=8,
    )
    registry.register_counter(
        "seasonalweather_swwp_bytes_total",
        "SWWP bytes transferred by bounded direction.",
        labels=("direction",),
        max_series=8,
    )
    registry.register_gauge(
        "seasonalweather_lifecycle_ready",
        "Whether the controller reports broadcast-critical readiness.",
    )
    registry.register_gauge(
        "seasonalweather_lifecycle_state",
        "Current lifecycle state represented by a one-hot state label.",
        labels=("state",),
    )
    registry.register_gauge(
        "seasonalweather_build_info",
        "Build identity and runtime role associated with this metrics registry.",
        labels=("build_id", "role", "instance_id"),
    )
    registry.register_counter(
        "seasonalweather_worker_telemetry_samples_total",
        "Controller worker telemetry sample outcomes without per-session labels.",
        labels=("outcome", "reason"),
        max_series=32,
    )
    registry.register_counter(
        "seasonalweather_worker_telemetry_rejected_total",
        "Worker telemetry samples rejected by the controller allowlist.",
        labels=("reason", "worker_id", "worker_instance_id", "swwp_session", "worker_epoch"),
    )
    registry.register_gauge(
        "worker_assignments_active",
        "Active assignments reported by an allowlisted worker.",
        labels=("queue", "worker_id", "worker_instance_id", "swwp_session", "worker_epoch"),
    )
    registry.register_counter(
        "worker_assignments_completed_total",
        "Completed assignments reported by an allowlisted worker.",
        labels=("outcome", "queue", "worker_id", "worker_instance_id", "swwp_session", "worker_epoch"),
    )
    registry.register_counter(
        "worker_heartbeats_total",
        "Heartbeats reported by an allowlisted worker.",
        labels=("worker_id", "worker_instance_id", "swwp_session", "worker_epoch"),
    )
    registry.register_counter(
        "worker_protocol_errors_total",
        "Protocol errors reported by an allowlisted worker.",
        labels=("category", "worker_id", "worker_instance_id", "swwp_session", "worker_epoch"),
    )
    registry.register_gauge(
        "worker_capability_state",
        "Capability state reported by an allowlisted worker.",
        labels=("capability", "state", "worker_id", "worker_instance_id", "swwp_session", "worker_epoch"),
    )
    registry.register_counter(
        "seasonalweather_observability_sink_dropped_total",
        "Observability records dropped because a bounded sink queue was full.",
        labels=("sink",),
    )
    registry.register_counter(
        "seasonalweather_observability_sink_failed_total",
        "Optional observability sink deliveries that failed without blocking callers.",
        labels=("sink",),
    )
    registry.register_histogram(
        "seasonalweather_postgresql_query_duration_seconds",
        "PostgreSQL query latency by bounded adapter workload.",
        labels=("workload",),
        max_series=16,
    )
    registry.register_counter(
        "seasonalweather_postgresql_queries_total",
        "PostgreSQL query outcomes by bounded adapter workload.",
        labels=("workload", "result"),
        max_series=16,
    )
    registry.register_counter(
        "seasonalweather_postgresql_rows_read_total",
        "Rows read by bounded PostgreSQL adapter workload.",
        labels=("workload",),
        max_series=8,
    )
    registry.register_counter(
        "seasonalweather_postgresql_rows_written_total",
        "Rows written by bounded PostgreSQL adapter workload.",
        labels=("workload",),
        max_series=8,
    )
    registry.register_histogram(
        "seasonalweather_postgis_query_duration_seconds",
        "PostGIS query latency by bounded geographic operation.",
        labels=("operation",),
        max_series=8,
    )
    registry.register_counter(
        "seasonalweather_postgresql_transaction_failures_total",
        "PostgreSQL transaction failures by bounded workload and class.",
        labels=("workload", "failure_class"),
        max_series=32,
    )
    registry.register_gauge(
        "seasonalweather_postgresql_pg_stat_statements_available",
        "Whether the optional pg_stat_statements scrape returned data.",
    )
    for name, help_text in (
        ("seasonalweather_postgresql_query_calls", "Cumulative calls from bounded pg_stat_statements groups."),
        (
            "seasonalweather_postgresql_query_time_seconds",
            "Cumulative execution time from bounded pg_stat_statements groups.",
        ),
        ("seasonalweather_postgresql_query_rows", "Cumulative rows from bounded pg_stat_statements groups."),
        ("seasonalweather_postgresql_sequential_scans", "Cumulative sequential scans from bounded query groups."),
        ("seasonalweather_postgresql_index_scans", "Cumulative index scans from bounded query groups."),
        ("seasonalweather_postgresql_shared_blocks_read", "Shared blocks read from bounded query groups."),
        ("seasonalweather_postgresql_shared_blocks_hit", "Shared blocks hit from bounded query groups."),
    ):
        registry.register_gauge(name, help_text, labels=("rank", "query_class"), max_series=16)
    registry.register_gauge("seasonalweather_postgresql_connections", "Current PostgreSQL connections.")
    registry.register_gauge("seasonalweather_postgresql_connection_limit", "Configured PostgreSQL connection limit.")
    registry.register_gauge("seasonalweather_postgresql_locks", "Current PostgreSQL waiting locks.")
    registry.register_gauge("seasonalweather_postgresql_write_rate", "Cumulative PostgreSQL row writes.")
    registry.register_gauge(
        "seasonalweather_postgresql_database_size_bytes", "Current PostgreSQL database size in bytes."
    )
    registry.register_gauge("seasonalweather_postgresql_outbox_backlog", "Current local archive outbox backlog.")
    registry.register_gauge(
        "seasonalweather_postgresql_outbox_backlog_age_seconds", "Age of the oldest archive outbox item."
    )
    registry.register_counter(
        "seasonalweather_postgresql_outbox_drained_total", "Archive outbox records drained to PostgreSQL."
    )
    registry.register_histogram(
        "seasonalweather_postgresql_materialized_view_refresh_seconds",
        "Materialized-view refresh duration by bounded view class.",
        labels=("view",),
        max_series=8,
    )
    registry.register_histogram(
        "seasonalweather_postgresql_backup_restore_seconds",
        "Backup and restore duration by bounded operation and result.",
        labels=("kind", "result"),
        max_series=8,
    )
    registry.register_counter(
        "seasonalweather_tts_requests_total",
        "TTS synthesis requests by bounded backend, purpose, deadline class, engine, voice, model, and profile.",
        labels=("backend", "purpose", "deadline_class", "engine", "voice", "model", "profile"),
        max_series=256,
    )
    registry.register_counter(
        "seasonalweather_tts_results_total",
        "TTS synthesis outcomes by bounded request dimensions.",
        labels=("backend", "purpose", "deadline_class", "engine", "voice", "model", "profile", "disposition"),
        max_series=512,
    )
    registry.register_histogram(
        "seasonalweather_tts_synthesis_duration_seconds",
        "TTS synthesis latency by bounded request dimensions.",
        labels=("backend", "purpose", "deadline_class", "engine", "voice", "model", "profile"),
        max_series=256,
    )
    registry.register_histogram(
        "seasonalweather_tts_audio_duration_seconds",
        "Generated audio duration by bounded request dimensions.",
        labels=("backend", "purpose", "deadline_class", "engine", "voice", "model", "profile"),
        max_series=256,
    )
    registry.register_counter(
        "seasonalweather_tts_response_bytes_total",
        "Provider response bytes by bounded request dimensions.",
        labels=("backend", "purpose", "deadline_class", "engine", "voice", "model", "profile"),
        max_series=256,
    )
    registry.register_counter(
        "seasonalweather_tts_generated_bytes_total",
        "Finalized generated audio bytes by bounded request dimensions.",
        labels=("backend", "purpose", "deadline_class", "engine", "voice", "model", "profile"),
        max_series=256,
    )
    registry.register_counter(
        "seasonalweather_tts_errors_total",
        "TTS failures by bounded error class and request dimensions.",
        labels=("backend", "purpose", "deadline_class", "engine", "voice", "model", "profile", "error_class"),
        max_series=512,
    )
    registry.register_counter(
        "seasonalweather_tts_duplicate_total",
        "Repeated synthesis content identities without retaining raw text.",
        labels=("backend", "purpose", "deadline_class", "engine", "voice", "model", "profile"),
        max_series=256,
    )
    registry.register_counter(
        "seasonalweather_tts_lkg_reuse_total",
        "Last-known-good TTS artifacts reused by bounded request dimensions.",
        labels=("backend", "purpose", "deadline_class", "engine", "voice", "model", "profile"),
        max_series=256,
    )
    registry.register_counter(
        "seasonalweather_tts_fallback_total",
        "TTS fallback outcomes by bounded reason and request dimensions.",
        labels=("backend", "purpose", "deadline_class", "engine", "voice", "model", "reason", "result"),
        max_series=512,
    )
    registry.register_histogram(
        "seasonalweather_tts_admission_wait_seconds",
        "TTS capacity admission wait by bounded request dimensions.",
        labels=("backend", "purpose", "deadline_class", "engine", "voice", "model", "profile"),
        max_series=256,
    )
    registry.register_counter(
        "seasonalweather_tts_auth_refresh_total",
        "Remote TTS authentication exchanges by bounded backend, result, and reason.",
        labels=("backend", "result", "reason"),
        max_series=16,
    )
    registry.register_counter(
        "seasonalweather_tts_transport_retries_total",
        "Remote TTS transport retries by bounded backend and reason.",
        labels=("backend", "reason"),
        max_series=16,
    )
    registry.register_counter(
        "seasonalweather_tts_validation_failures_total",
        "TTS validation failures by bounded stage and request dimensions.",
        labels=("backend", "purpose", "deadline_class", "engine", "voice", "model", "profile", "stage"),
        max_series=512,
    )
    registry.register_counter(
        "seasonalweather_artifact_result_rejections_total",
        "Artifact results rejected by a controller fence before publication.",
        labels=("stage", "reason"),
        max_series=64,
    )
    registry.register_counter(
        "seasonalweather_artifact_retention_deleted_files_total",
        "Worker artifact files evicted by bounded retention.",
        max_series=1,
    )
    registry.register_counter(
        "seasonalweather_artifact_retention_deleted_bytes_total",
        "Worker artifact bytes evicted by bounded retention.",
        max_series=1,
    )
    registry.register_gauge(
        "seasonalweather_artifact_retention_retained_bytes",
        "Bytes retained during the latest worker artifact retention pass.",
        max_series=1,
    )
    registry.register_counter(
        "seasonalweather_artifact_retention_blocked_total",
        "Worker artifact retention deferrals by bounded reason.",
        labels=("reason",),
        max_series=16,
    )
    register_job_metrics(registry)
    register_lifecycle_metrics(registry)
    register_worker_metrics(registry)
    return registry
