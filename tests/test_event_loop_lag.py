from __future__ import annotations

import asyncio
import time

import pytest

from seasonalweather.lifecycle import Lifecycle, TaskSupervisor
from seasonalweather.observability.event_loop_metrics import monitor_event_loop_lag
from seasonalweather.observability.metrics import create_default_metrics

_GAUGE = "seasonalweather_event_loop_lag_seconds"
_HISTOGRAM = "seasonalweather_event_loop_lag_duration_seconds"


def test_default_metrics_register_lag_without_fabricating_a_sample() -> None:
    lines = create_default_metrics().render().splitlines()

    assert f"# TYPE {_GAUGE} gauge" in lines
    assert f"# TYPE {_HISTOGRAM} histogram" in lines
    assert not any(line.startswith((_GAUGE, _HISTOGRAM)) for line in lines)


def test_supervised_monitor_records_blocking_as_tick_overshoot() -> None:
    async def exercise() -> None:
        registry = create_default_metrics()
        supervisor = TaskSupervisor(Lifecycle())
        task = supervisor.create_task(monitor_event_loop_lag(registry), name="event_loop_monitor", required=False)
        try:
            await asyncio.sleep(0)
            _ = asyncio.get_running_loop().call_soon(time.sleep, 0.65)
            await asyncio.sleep(0.55)

            exposition = registry.render().splitlines()
            lag = next(float(line.split()[1]) for line in exposition if line.startswith(f"{_GAUGE} "))
            total = next(float(line.split()[1]) for line in exposition if line.startswith(f"{_HISTOGRAM}_sum "))
            assert lag >= 0.14
            assert total == pytest.approx(lag)
            assert f'{_HISTOGRAM}_bucket{{le="0.1"}} 0' in exposition
            assert f'{_HISTOGRAM}_bucket{{le="+Inf"}} 1' in exposition
            assert f"{_HISTOGRAM}_count 1" in exposition
        finally:
            await supervisor.stop()
        assert task.cancelled()
        assert not supervisor.optional_failures

    asyncio.run(exercise())
