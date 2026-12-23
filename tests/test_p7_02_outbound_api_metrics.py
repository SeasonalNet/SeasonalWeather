from __future__ import annotations

from seasonalweather.alerts.nws_api import NWSApi
from seasonalweather.api.api import _auth_metric_operation
from seasonalweather.observability.metrics import MetricsRegistry, create_default_metrics


def test_p7_02_default_registry_declares_outbound_and_api_families() -> None:
    rendered = create_default_metrics().render()
    for name in (
        "seasonalweather_outbound_requests_total",
        "seasonalweather_outbound_request_duration_seconds",
        "seasonalweather_outbound_response_bytes_total",
        "seasonalweather_outbound_retries_total",
        "seasonalweather_api_request_bytes_total",
        "seasonalweather_api_concurrent_requests",
        "seasonalweather_api_authentication_total",
        "seasonalweather_api_sse_sessions_total",
        "seasonalweather_swwp_sessions_total",
    ):
        assert name in rendered


def test_p7_02_safe_metric_methods_fail_closed_on_cardinality() -> None:
    registry = MetricsRegistry()
    registry.register_counter("seasonalweather_test_bounded_total", "test", labels=("kind",), max_series=1)

    assert registry.safe_inc("seasonalweather_test_bounded_total", labels={"kind": "first"}) is True
    assert registry.safe_inc("seasonalweather_test_bounded_total", labels={"kind": "second"}) is False


def test_p7_02_authentication_operations_are_bounded() -> None:
    assert _auth_metric_operation("/v1/auth/token") == "exchange"
    assert _auth_metric_operation("/v1/auth/revoke") == "revoke"
    assert _auth_metric_operation("/v1/auth/unknown") == "other"


def test_p7_02_nws_records_bounded_request_metrics() -> None:
    api = object.__new__(NWSApi)
    api._metrics = create_default_metrics()

    api._record_request("forecast", "backfill", "2xx", 0.25, 512)
    api._record_retry("forecast", "failure")
    api._record_backoff("forecast", 0.4)
    api._record_cacheability("forecast", "max-age=60")

    rendered = api._metrics.render()
    assert 'client="nws_api"' in rendered
    assert 'mode="backfill"' in rendered
    assert 'operation="forecast"' in rendered
    assert 'status="2xx"' in rendered
