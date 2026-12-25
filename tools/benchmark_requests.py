"""In-process fixtures: no application server, live upstream, or broadcast paths."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Protocol, cast, final

import httpx2
from fastapi import FastAPI, Response

from seasonalweather.alerts.nws_api import NWSApi
from seasonalweather.api.api import create_app
from seasonalweather.build_metadata.build_info import BuildInfo
from seasonalweather.commands.service import EventBroker
from seasonalweather.control import OrchestratorControl
from seasonalweather.observability.metrics import MetricsRegistry

Operation = Callable[[int], Awaitable[None]]
FANOUT = 32
RECOVERY_PAYLOAD: dict[str, object] = {"features": [], "type": "FeatureCollection"}


class _Response(Protocol):
    status_code: int

    def json(self) -> object: ...


class _Client(Protocol):
    async def get(self, path: str) -> _Response: ...


@final
class _FixtureNWS(NWSApi):
    async def use_fixture(self, client: httpx2.AsyncClient) -> None:
        await self.aclose()
        self._client = client


@asynccontextmanager
async def api_load(metrics: MetricsRegistry, build: BuildInfo) -> AsyncGenerator[Operation]:
    app = create_app(cast(OrchestratorControl, object()), metrics=metrics, build_info=build)
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://benchmark.invalid", trust_env=False) as client:
        api = cast(_Client, cast(object, client))

        async def request(_index: int) -> None:
            response = await api.get("/healthz")
            if response.status_code != 200 or response.json() != {"status": "alive"}:
                raise RuntimeError("API fixture returned an unexpected liveness response")

        yield request


@asynccontextmanager
async def external_requests(metrics: MetricsRegistry) -> AsyncGenerator[Operation]:
    adapter = _FixtureNWS(metrics=metrics)

    upstream = FastAPI()

    async def alerts(response: Response) -> dict[str, object]:
        response.headers["Cache-Control"] = "public, max-age=60"
        return RECOVERY_PAYLOAD

    upstream.add_api_route("/alerts", alerts, methods=["GET"])
    transport = httpx2.ASGITransport(app=upstream)
    async with httpx2.AsyncClient(transport=transport, trust_env=False) as client:
        await adapter.use_fixture(client)

        async def recover(_index: int) -> None:
            if await adapter.recovery_json("alerts") != RECOVERY_PAYLOAD:
                raise RuntimeError("NWS fixture returned an unexpected response")

        yield recover


async def fanout_operation() -> Operation:
    broker = EventBroker()
    subscribers = [await broker.subscribe() for _ in range(FANOUT)]

    async def publish(index: int) -> None:
        await broker.publish("benchmark", {"sequence": index})
        if any(queue.get_nowait()["data"] != {"sequence": index} for queue in subscribers):
            raise RuntimeError("Fan-out delivered an unexpected event")

    return publish
