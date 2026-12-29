"""Controller event-loop scheduling latency."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from .metrics import EVENT_LOOP_LAG_GAUGE, EVENT_LOOP_LAG_HISTOGRAM

if TYPE_CHECKING:
    from .metrics import MetricsRegistry

_TICK_SECONDS = 0.5


async def monitor_event_loop_lag(registry: MetricsRegistry) -> None:
    loop = asyncio.get_running_loop()
    while True:
        expected = loop.time() + _TICK_SECONDS
        await asyncio.sleep(_TICK_SECONDS)
        lag = max(0.0, loop.time() - expected)
        _ = registry.safe_set(EVENT_LOOP_LAG_GAUGE, lag)
        _ = registry.safe_observe(EVENT_LOOP_LAG_HISTOGRAM, lag)
