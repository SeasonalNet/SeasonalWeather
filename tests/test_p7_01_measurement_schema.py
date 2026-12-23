from __future__ import annotations

import pytest

from seasonalweather.observability import (
    ACTIVE_DIAGNOSTIC_NAMESPACES,
    DIAGNOSTIC_LABELS,
    MeasurementPolicyError,
    MetricsRegistry,
    TelemetryAllowlist,
    WorkerTelemetryMetricsPort,
    bind_correlation,
    diagnostic_labels,
    validate_diagnostic_dimensions,
    validate_metric_schema,
)
from seasonalweather.observability.telemetry import TelemetryRule
from seasonalweather.swwp.messages import TelemetryKind, WorkerTelemetry, WorkerTelemetrySample


def test_metric_schema_defines_bounded_series_retention_and_sampling() -> None:
    schema = validate_metric_schema(
        "seasonalweather_test_latency_seconds",
        "histogram",
        ("route",),
        buckets=(0.1, 1.0),
        max_series=4,
        retention_seconds=3600,
        sample_rate=0.25,
    )

    assert schema.buckets == (0.1, 1.0)
    assert schema.max_series == 4
    assert schema.retention_seconds == 3600
    assert schema.sample_rate == 0.25


def test_metrics_registry_rejects_new_series_after_cardinality_limit() -> None:
    registry = MetricsRegistry()
    registry.register_counter(
        "seasonalweather_test_events_total", "Bounded test events.", labels=("kind",), max_series=2
    )

    registry.inc("seasonalweather_test_events_total", labels={"kind": "accepted"})
    registry.inc("seasonalweather_test_events_total", labels={"kind": "rejected"})

    with pytest.raises(ValueError, match="cardinality"):
        registry.inc("seasonalweather_test_events_total", labels={"kind": "deferred"})


def test_metric_schema_rejects_content_and_unbounded_label_values() -> None:
    with pytest.raises(MeasurementPolicyError):
        _ = validate_metric_schema("seasonalweather_alert_text_total", "counter", ())

    registry = MetricsRegistry()
    registry.register_counter("seasonalweather_test_events_total", "Bounded test events.", labels=("kind",))
    with pytest.raises(ValueError):
        registry.inc("seasonalweather_test_events_total", labels={"kind": "raw synthesis text"})


def test_metric_schema_rejects_ambiguous_or_reserved_shapes() -> None:
    with pytest.raises(MeasurementPolicyError, match="unique"):
        _ = validate_metric_schema("seasonalweather_test_total", "counter", ("kind", "kind"))
    with pytest.raises(MeasurementPolicyError, match="unique"):
        _ = validate_metric_schema("seasonalweather_test_total", "counter", "kind")
    with pytest.raises(MeasurementPolicyError, match="reserved"):
        _ = validate_metric_schema("seasonalweather_test_total", "counter", ("__name__",))
    with pytest.raises(MeasurementPolicyError, match="bucket boundaries"):
        _ = validate_metric_schema("seasonalweather_test_seconds", "histogram", ("le",), buckets=(1.0,))


def test_metric_schema_rejects_boolean_policy_metadata_and_buckets() -> None:
    with pytest.raises(MeasurementPolicyError, match="positive integer"):
        _ = validate_metric_schema("seasonalweather_test_total", "counter", (), max_series=True)
    with pytest.raises(MeasurementPolicyError, match="integer seconds"):
        _ = validate_metric_schema("seasonalweather_test_total", "counter", (), retention_seconds=True)
    with pytest.raises(MeasurementPolicyError, match="between zero and one"):
        _ = validate_metric_schema("seasonalweather_test_total", "counter", (), sample_rate=True)
    with pytest.raises(MeasurementPolicyError, match="buckets"):
        _ = validate_metric_schema("seasonalweather_test_seconds", "histogram", (), buckets=(True,))


def test_sensitive_terms_use_semantic_boundaries_instead_of_substrings() -> None:
    schema = validate_metric_schema("seasonalweather_context_total", "counter", ("context",))
    assert schema.labels == ("context",)

    registry = MetricsRegistry()
    registry.register_counter("seasonalweather_context_total", "Bounded contexts.", labels=("context",))
    registry.inc("seasonalweather_context_total", labels={"context": "request_context"})
    with pytest.raises(ValueError, match="non-sensitive"):
        registry.inc("seasonalweather_context_total", labels={"context": "api_key=secret-value"})

    allowlist = TelemetryAllowlist((TelemetryRule("worker_context_state", "gauge", ("context",)),))
    allowlist.validate(
        WorkerTelemetrySample(
            name="worker_context_state",
            kind=TelemetryKind.GAUGE,
            value=1,
            labels={"context": "request_context"},
        )
    )


def test_worker_telemetry_allowlist_is_bounded() -> None:
    with pytest.raises(ValueError, match="labels"):
        _ = TelemetryAllowlist(
            (TelemetryRule("worker_metric", "counter", tuple(f"label_{index}" for index in range(9))),)
        )

    rules = tuple(TelemetryRule(f"worker_metric_{index:03d}", "counter", ()) for index in range(129))
    with pytest.raises(ValueError, match="too large"):
        _ = TelemetryAllowlist(rules)


def test_correlation_fields_are_bounded_secret_free_and_space_compatible() -> None:
    with bind_correlation(service="Seasonal Weather") as fields:
        assert fields["service"] == "Seasonal Weather"

    with pytest.raises(ValueError, match="non-sensitive"), bind_correlation(request_id="password=secret"):
        pass

    with (
        pytest.raises(ValueError, match="bounded"),
        bind_correlation(**{f"field_{index}": str(index) for index in range(17)}),
    ):
        pass


def test_diagnostic_dimensions_are_active_bounded_and_catalog_shaped() -> None:
    assert "SWDB" in ACTIVE_DIAGNOSTIC_NAMESPACES
    assert "SWARCH" not in ACTIVE_DIAGNOSTIC_NAMESPACES
    assert DIAGNOSTIC_LABELS == ("diagnostic_namespace", "diagnostic_class", "diagnostic_code")

    validate_diagnostic_dimensions("SWCFG", "0", "SWCFG0001")
    validate_diagnostic_dimensions("SWDB", "3", "SWDB3001")
    assert diagnostic_labels("SWFACT", "4", "SWFACT4001")["diagnostic_namespace"] == "SWFACT"

    for dimensions in (
        ("SWARCH", "3", "SWARCH3001"),
        ("SWCACHE", "3", "SWCACHE3001"),
        ("SWDB", "3", "SWGEO3001"),
        ("SWDB", "9", "SWDB9001"),
        ("SWDB", "3", "SWDB3000"),
    ):
        with pytest.raises(MeasurementPolicyError):
            validate_diagnostic_dimensions(*dimensions)


def test_diagnostic_metric_labels_are_complete_and_internally_consistent() -> None:
    with pytest.raises(MeasurementPolicyError, match="all bounded dimensions"):
        _ = validate_metric_schema("seasonalweather_diagnostic_total", "counter", ("diagnostic_code",))

    registry = MetricsRegistry()
    registry.register_counter(
        "seasonalweather_diagnostic_total",
        "Bounded diagnostic events.",
        labels=DIAGNOSTIC_LABELS,
    )
    with pytest.raises(ValueError, match="match"):
        registry.inc(
            "seasonalweather_diagnostic_total",
            labels={
                "diagnostic_namespace": "SWDB",
                "diagnostic_class": "3",
                "diagnostic_code": "SWGEO3001",
            },
        )


def test_registry_normalizes_numeric_values_and_protects_exposition() -> None:
    registry = MetricsRegistry()
    registry.register_gauge("seasonalweather_test_state", "Path C:\\weather", labels=())
    registry.set("seasonalweather_test_state", 1)

    rendered = registry.render()
    assert "# HELP seasonalweather_test_state Path C:\\\\weather" in rendered
    assert "seasonalweather_test_state 1" in rendered

    with pytest.raises(ValueError, match="finite"):
        registry.set("seasonalweather_test_state", True)
    with pytest.raises(ValueError, match="printable"):
        registry.register_counter("seasonalweather_other_total", "unsafe\nhelp")


def test_registry_rejects_generated_histogram_name_collisions() -> None:
    registry = MetricsRegistry()
    registry.register_histogram("seasonalweather_test_seconds", "Bounded duration.")

    with pytest.raises(ValueError, match="conflicts"):
        registry.register_counter("seasonalweather_test_seconds_bucket", "Conflicting series.")


def test_worker_rejection_accounting_remains_fail_safe_at_cardinality_limit() -> None:
    registry = MetricsRegistry()
    registry.register_counter(
        "seasonalweather_worker_telemetry_rejected_total",
        "Rejected worker telemetry.",
        labels=("reason", "worker_id", "worker_instance_id", "swwp_session", "worker_epoch"),
        max_series=1,
    )
    port = WorkerTelemetryMetricsPort(registry)
    telemetry = WorkerTelemetry(
        schema_version=1,
        samples=(
            WorkerTelemetrySample(
                name="worker_not_allowlisted",
                kind=TelemetryKind.GAUGE,
                value=1,
            ),
        ),
    )

    first = port.handle(
        telemetry,
        worker_id="worker_1",
        worker_instance_id="instance_1",
        session_id="session_1",
        worker_epoch=1,
    )
    second = port.handle(
        telemetry,
        worker_id="worker_2",
        worker_instance_id="instance_2",
        session_id="session_2",
        worker_epoch=1,
    )

    assert first[:2] == (0, 1)
    assert second[:2] == (0, 1)
    assert "rejection_metric_unavailable" in second[2]
