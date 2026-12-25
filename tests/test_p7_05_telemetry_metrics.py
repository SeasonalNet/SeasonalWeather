from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from seasonalweather.observability.metrics import WorkerTelemetryMetricsPort, create_default_metrics
from seasonalweather.swwp.messages import TelemetryKind, WorkerTelemetry, WorkerTelemetrySample


def test_controller_accounts_for_concurrent_telemetry_at_series_limit() -> None:
    registry = create_default_metrics()
    port = WorkerTelemetryMetricsPort(registry)
    telemetry = WorkerTelemetry(
        schema_version=1,
        samples=(
            WorkerTelemetrySample(name="worker_heartbeats_total", kind=TelemetryKind.COUNTER, value=1),
            WorkerTelemetrySample(
                name="worker_assignments_active",
                kind=TelemetryKind.GAUGE,
                value=1,
                labels={"queue": "unlisted-value"},
            ),
            WorkerTelemetrySample(name="worker_unlisted_measurement", kind=TelemetryKind.GAUGE, value=1),
        ),
    )

    def submit(index: int) -> tuple[int, int, str]:
        return port.handle(
            telemetry,
            worker_id="worker_a",
            worker_instance_id=f"instance_{index}",
            session_id=f"session_{index}",
            worker_epoch=index + 1,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(submit, range(384)))
    assert sum(accepted for accepted, _, _ in results) == 256
    assert all(accepted + rejected == 3 for accepted, rejected, _ in results)
    assert all(
        "unlisted-value" not in summary and "worker_unlisted_measurement" not in summary for _, _, summary in results
    )
    rendered = registry.render()
    assert len([line for line in rendered.splitlines() if line.startswith("worker_heartbeats_total{")]) == 256
    assert 'telemetry_samples_total{outcome="accepted",reason="allowlisted"} 256' in rendered
    assert 'telemetry_samples_total{outcome="rejected",reason="metric_rejected"} 128' in rendered
    assert 'telemetry_samples_total{outcome="rejected",reason="label_value_not_allowlisted"} 384' in rendered
    assert 'telemetry_samples_total{outcome="rejected",reason="name_not_allowlisted"} 384' in rendered
    assert "unlisted-value" not in rendered
    assert "worker_unlisted_measurement" not in rendered


def test_unsupported_telemetry_schema_drops_batch_before_ingestion() -> None:
    registry = create_default_metrics()
    port = WorkerTelemetryMetricsPort(registry)
    telemetry = WorkerTelemetry(
        schema_version=2,
        samples=(WorkerTelemetrySample(name="worker_heartbeats_total", kind=TelemetryKind.COUNTER, value=1),) * 32,
    )

    assert port.handle(
        telemetry, worker_id="worker_a", worker_instance_id="instance_a", session_id="session_a", worker_epoch=1
    ) == (0, 32, "worker telemetry schema unsupported")
    rendered = registry.render()
    assert 'telemetry_samples_total{outcome="dropped",reason="schema_unsupported"} 32' in rendered
    assert "worker_heartbeats_total{" not in rendered


def test_telemetry_counter_overflow_is_rejected_without_poisoning_series() -> None:
    registry = create_default_metrics()
    port = WorkerTelemetryMetricsPort(registry)
    telemetry = WorkerTelemetry(
        schema_version=1,
        samples=(WorkerTelemetrySample(name="worker_heartbeats_total", kind=TelemetryKind.COUNTER, value=1e308),) * 2,
    )

    assert port.handle(
        telemetry, worker_id="worker_a", worker_instance_id="instance_a", session_id="session_a", worker_epoch=1
    )[:2] == (1, 1)
    rendered = registry.render()
    assert 'telemetry_samples_total{outcome="rejected",reason="metric_rejected"} 1' in rendered
    assert " +Inf\n" not in rendered and " inf\n" not in rendered
