from __future__ import annotations

import asyncio
import json
import re
import socket
from typing import TypedDict, cast

import pytest
from pydantic import ValidationError

from seasonalweather.observability.metrics import create_default_metrics
from tools.benchmark import benchmark_profile, run_benchmark
from tools.benchmark_dashboards import dashboards
from tools.benchmark_report import SCENARIOS, Receipt, compare, summary


@pytest.fixture(scope="module")
def synthetic_receipt() -> Receipt:
    def forbid_connect(*_args: object, **_kwargs: object) -> None:
        pytest.fail("The portable profile must never open a socket connection")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", forbid_connect)
        patch.setattr(socket.socket, "connect_ex", forbid_connect)
        return asyncio.run(run_benchmark(benchmark_profile(1, 2, 2, 2)))


def test_portable_workloads_measure_successive_windows(synthetic_receipt: Receipt) -> None:
    receipt = synthetic_receipt
    assert receipt.workload == "synthetic"
    assert set(receipt.results) == set(SCENARIOS)
    assert receipt.configuration["reload_initial_generation"] == 0
    assert receipt.configuration["reload_final_generation"] == 5
    assert receipt.started_at < receipt.finished_at
    expected = {
        "api_load": ('seasonalweather_api_requests_total{method="GET",route="/healthz",status="2xx"}', 1),
        "external_requests": (
            'seasonalweather_outbound_requests_total{client="nws_api",mode="backfill",operation="recovery",status="2xx"}',
            1,
        ),
        "archive_writes": ('seasonalweather_postgresql_rows_written_total{workload="archive"}', 16),
        "spatial_queries": ('seasonalweather_postgis_query_duration_seconds_count{operation="geographic"}', 1),
        "configuration_reload": ('seasonalweather_reload_outcomes_total{mode="apply",outcome="committed"}', 1),
        "swwp": ('seasonalweather_swwp_registrations_total{result="accepted"}', 1),
    }
    for name, result in receipt.results.items():
        assert [window.operations for window in result.windows] == [2, 2]
        assert receipt.started_at <= result.windows[0].started_at < result.windows[1].started_at <= receipt.finished_at
        assert 0 < result.p50_ms <= result.p95_ms
        assert result.operations_per_second == pytest.approx(4 / sum(w.elapsed_seconds for w in result.windows))
        if name in expected:
            metric, scale = expected[name]
            assert f"{metric} {scale}" in result.warmup_metrics
            assert f"{metric} {3 * scale}" in result.windows[0].metrics
            assert f"{metric} {5 * scale}" in result.windows[1].metrics


def test_receipt_round_trip_report_and_comparison(synthetic_receipt: Receipt) -> None:
    decoded = Receipt.model_validate_json(synthetic_receipt.model_dump_json())
    assert decoded == synthetic_receipt
    assert "not production evidence" in summary(decoded)
    assert compare(synthetic_receipt, decoded).count("+0.0%") == 2 * len(SCENARIOS)
    with pytest.raises(ValueError, match="profile differs"):
        _ = compare(
            synthetic_receipt, decoded.model_copy(update={"profile": decoded.profile.model_copy(update={"warmup": 2})})
        )
    with pytest.raises(ValueError, match="hardware differs"):
        _ = compare(synthetic_receipt, decoded.model_copy(update={"hardware": {}}))
    with pytest.raises(ValueError, match="Incomplete synthetic receipt"):
        _ = compare(synthetic_receipt, decoded.model_copy(update={"results": {}}))
    with pytest.raises(ValidationError, match="synthetic"):
        _ = Receipt.model_validate(decoded.model_dump() | {"workload": "production"})


class Target(TypedDict):
    expr: str
    legendFormat: str


class Panel(TypedDict):
    datasource: dict[str, str]
    targets: list[Target]


class Dashboard(TypedDict):
    uid: str
    panels: list[Panel]


def test_grafana_queries_follow_actual_registry_and_preserve_targets() -> None:
    rendered = create_default_metrics().render()
    kinds = {match[1]: match[2] for match in re.finditer(r"^# TYPE (\w+) (\w+)$", rendered, re.MULTILINE)}
    encoded = cast(dict[str, Dashboard], json.loads(json.dumps(dashboards())))
    assert len(encoded) == 2
    for uid, dashboard in encoded.items():
        assert uid == dashboard["uid"]
        assert dashboard["panels"]
        for panel in dashboard["panels"]:
            assert panel["datasource"] == {"type": "prometheus", "uid": "${prometheus}"}
            for target in panel["targets"]:
                expression = target["expr"]
                selector = re.search(r"(seasonalweather_\w+)\{", expression)
                assert selector is not None
                metric = selector[1]
                assert 'job=~"${scrape_job:regex}"' in expression
                labels = set(re.findall(r"\{\{(\w+)\}\}", target["legendFormat"]))
                assert {"job", "instance"} <= labels
                kind = kinds[metric.removesuffix("_bucket")]
                if "histogram_quantile(" in expression:
                    assert kind == "histogram" and metric.endswith("_bucket")
                    assert ", le)" in expression
                elif "rate(" in expression:
                    assert kind == "counter"
                else:
                    assert kind == "gauge"
