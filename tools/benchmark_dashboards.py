"""Read-only Grafana dashboard definitions for benchmark comparisons."""

from __future__ import annotations

_Panel = tuple[str, str, tuple[tuple[str, str], ...]]
_TARGET_LABELS = ("job", "instance")


def _metric(name: str) -> str:
    return f'seasonalweather_{name}{{job=~"${{scrape_job:regex}}",job!=""}}'


def _legend(labels: tuple[str, ...]) -> str:
    return " / ".join(f"{{{{{label}}}}}" for label in (*_TARGET_LABELS, *labels))


def _gauge(name: str, *labels: str) -> tuple[str, str]:
    return _metric(name), _legend(labels)


def _rate(name: str, *labels: str) -> tuple[str, str]:
    group = ", ".join((*_TARGET_LABELS, *labels))
    return f"sum by ({group}) (rate({_metric(name)}[$__rate_interval]))", _legend(labels)


def _p95(name: str, *labels: str) -> tuple[str, str]:
    buckets, legend = _rate(f"{name}_bucket", *labels, "le")
    return f"histogram_quantile(0.95, {buckets})", legend.removesuffix(" / {{le}}")


def _overview() -> tuple[_Panel, ...]:
    return (
        ("API requests", "reqps", (_rate("api_requests_total", "route", "status"),)),
        ("API latency p95", "s", (_p95("api_request_duration_seconds", "route"),)),
        ("Outbound attempts", "reqps", (_rate("outbound_requests_total", "client", "mode", "operation", "status"),)),
        ("Outbound latency p95", "s", (_p95("outbound_request_duration_seconds", "client", "mode", "operation"),)),
        ("PostgreSQL query outcomes", "reqps", (_rate("postgresql_queries_total", "workload", "result"),)),
        ("PostgreSQL query latency p95", "s", (_p95("postgresql_query_duration_seconds", "workload"),)),
        ("PostGIS query latency p95", "s", (_p95("postgis_query_duration_seconds", "operation"),)),
        ("PostgreSQL transaction failures", "ops", (_rate("postgresql_transaction_failures_total", "failure_class"),)),
        ("PostgreSQL rows read", "ops", (_rate("postgresql_rows_read_total", "workload"),)),
        ("PostgreSQL rows written", "ops", (_rate("postgresql_rows_written_total", "workload"),)),
        ("Archive outbox backlog", "short", (_gauge("postgresql_outbox_backlog"),)),
        ("Archive oldest pending age", "s", (_gauge("postgresql_outbox_backlog_age_seconds"),)),
        ("Event fanout proxy: active SSE sessions", "short", (_gauge("api_sse_sessions_active"),)),
        ("Event fanout proxy: SSE session lifecycle", "ops", (_rate("api_sse_sessions_total", "result"),)),
    )


def _execution() -> tuple[_Panel, ...]:
    return (
        ("TTS synthesis outcomes", "ops", (_rate("tts_results_total", "backend", "purpose", "disposition"),)),
        ("TTS synthesis latency p95", "s", (_p95("tts_synthesis_duration_seconds", "backend", "purpose"),)),
        ("TTS admission wait p95", "s", (_p95("tts_admission_wait_seconds", "backend", "purpose"),)),
        ("SWWP sessions", "short", (_gauge("swwp_sessions_active"),)),
        ("SWWP registration outcomes", "ops", (_rate("swwp_registrations_total", "result"),)),
        ("SWWP protocol errors", "ops", (_rate("swwp_protocol_errors_total", "stage", "category"),)),
        ("Reload outcomes", "ops", (_rate("reload_outcomes_total", "mode", "outcome"),)),
        ("Reload latency p95", "s", (_p95("reload_duration_seconds", "mode", "outcome"),)),
        ("Job transitions", "ops", (_rate("job_transitions_total", "job_type", "status"),)),
        ("Job execution latency p95", "s", (_p95("job_execution_seconds", "job_type", "outcome"),)),
        ("Job queue wait p95", "s", (_p95("job_queue_wait_seconds", "job_type"),)),
        ("Job queue depth", "short", (_gauge("job_queue_depth", "queue"),)),
        ("Job queue oldest pending age", "s", (_gauge("job_queue_oldest_pending_age_seconds", "queue"),)),
        ("Job queue snapshot available (1=yes)", "short", (_gauge("job_queue_snapshot_available"),)),
        ("API in-flight requests", "short", (_gauge("api_concurrent_requests"),)),
        ("API rate-limit decisions", "ops", (_rate("api_rate_limit_total", "route", "result"),)),
        ("Capability scheduling rejections", "ops", (_rate("capability_scheduling_rejections_total", "reason"),)),
        ("Observability sink drops", "ops", (_rate("observability_sink_dropped_total", "sink"),)),
    )


def _dashboard(uid: str, title: str, description: str, panels: tuple[_Panel, ...]) -> dict[str, object]:
    datasource = {"type": "prometheus", "uid": "${prometheus}"}
    job_query = "label_values(seasonalweather_build_info, job)"
    return {
        "id": None,
        "uid": uid,
        "title": title,
        "description": description,
        "tags": ["seasonalweather", "benchmark"],
        "schemaVersion": 39,
        "editable": True,
        "time": {"from": "now-1h", "to": "now"},
        "templating": {
            "list": [
                {"name": "prometheus", "label": "Prometheus", "type": "datasource", "query": "prometheus"},
                {
                    "name": "scrape_job",
                    "label": "Scrape job (topology)",
                    "type": "query",
                    "datasource": datasource,
                    "definition": job_query,
                    "query": {"query": job_query, "refId": "PrometheusVariableQueryEditor-VariableQuery"},
                    "refresh": 2,
                    "multi": False,
                    "includeAll": False,
                },
            ],
        },
        "panels": [
            {
                "id": index + 1,
                "type": "timeseries",
                "title": panel_title,
                "datasource": datasource,
                "gridPos": {"x": 12 * (index % 2), "y": 8 * (index // 2), "w": 12, "h": 8},
                "fieldConfig": {"defaults": {"unit": unit}, "overrides": []},
                "targets": [
                    {"refId": chr(65 + i), "expr": expr, "legendFormat": legend, "range": True, "instant": False}
                    for i, (expr, legend) in enumerate(targets)
                ],
            }
            for index, (panel_title, unit, targets) in enumerate(panels)
        ],
    }


def dashboards() -> dict[str, dict[str, object]]:
    """Return standalone dashboards keyed by stable filename stem and Grafana UID."""
    overview = "seasonalweather-benchmark-overview"
    execution = "seasonalweather-benchmark-execution"
    return {
        overview: _dashboard(
            overview,
            "SeasonalWeather Benchmark Overview",
            "Read-only scrape telemetry. Select the job for the topology under test; series stay per instance. "
            + "SSE sessions proxy fanout load, not event deliveries or latency. Broker timing is receipt-only.",
            _overview(),
        ),
        execution: _dashboard(
            execution,
            "SeasonalWeather Benchmark Execution",
            "Read-only scrape telemetry, not durable state. Select the job for the topology under test; "
            + "series stay per instance. Interpret queue gauges alongside snapshot availability.",
            _execution(),
        ),
    }
