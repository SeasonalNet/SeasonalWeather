from __future__ import annotations

import asyncio
import datetime as dt
import time
from dataclasses import dataclass
from typing import Any, cast

import httpx2

from ..observability.metrics import MetricsRegistry

DEFAULT_UA = "SeasonalWeather/2.0 (automated IP radio system for weather; contact: info@seasonalnet.org)"


def _bounded(value: object, fallback: str = "other") -> str:
    text = str(value or "").strip().lower().replace("-", "_")
    if not text or len(text) > 32 or any(not char.isalnum() and char != "_" for char in text):
        return fallback
    return text


def _first_value(item: dict[str, Any], keys: tuple[str, ...], fallback: str | None = None) -> str | None:
    for key in keys:
        value = item.get(key)
        if value is not None:
            return cast(str, value)
    return fallback


@dataclass(frozen=True)
class NWSProductReference:
    product_id: str
    issuance_time: str | None = None
    product_type: str | None = None
    wfo: str | None = None


@dataclass
class NWSProduct:
    product_id: str
    product_text: str
    issuance_time: str | None = None
    product_type: str | None = None
    wfo: str | None = None


class NWSApi:
    def __init__(
        self,
        timeout: float = 8.0,
        user_agent: str = DEFAULT_UA,
        metrics: MetricsRegistry | None = None,
    ) -> None:
        self._metrics = metrics
        self._client = httpx2.AsyncClient(
            timeout=timeout,
            headers={
                "User-Agent": user_agent,
                "Accept": "application/geo+json, application/ld+json, application/json",
            },
            follow_redirects=True,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get_json(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        *,
        attempts: int = 4,
        max_response_bytes: int | None = None,
        operation: str = "request",
        mode: str = "live",
    ) -> dict[str, Any]:
        last_exc: Exception | None = None
        total_attempts = max(1, attempts)
        for attempt in range(total_attempts):
            started = time.monotonic()
            response = None
            try:
                response = await self._client.get(url, params=params)
                self._record_response_metrics(operation, mode, response, time.monotonic() - started)
                response.raise_for_status()
                if max_response_bytes is not None and len(response.content) > max_response_bytes:
                    raise ValueError("NWS response exceeded the bounded response size")
                payload: dict[str, Any] = response.json()
                return payload
            except Exception as exc:
                last_exc = exc
                if response is None:
                    self._record_transport_failure(operation, mode, exc, time.monotonic() - started)
                if attempt + 1 >= total_attempts:
                    break
                backoff = 0.4 * (attempt + 1)
                self._record_retry(
                    operation, "throttled" if response is not None and response.status_code == 429 else "failure"
                )
                self._record_backoff(operation, backoff)
                await asyncio.sleep(backoff)
        raise RuntimeError(f"NWS API request failed: {url}") from last_exc

    def _record_transport_failure(self, operation: str, mode: str, exc: Exception, latency: float) -> None:
        status = "timeout" if isinstance(exc, (TimeoutError, httpx2.TimeoutException)) else "transport_error"
        self._record_request(operation, mode, status, latency, 0)
        if status == "timeout":
            self._record_timeout(operation)

    def _record_response_metrics(self, operation: str, mode: str, response: httpx2.Response, latency: float) -> None:
        self._record_request(operation, mode, f"{response.status_code // 100}xx", latency, len(response.content))
        self._record_cacheability(operation, response.headers.get("cache-control"))
        if response.status_code == 429:
            self._record_throttled(operation)

    def _record_request(self, operation: str, mode: str, status: str, latency: float, response_bytes: int) -> None:
        metrics = self._metrics
        if metrics is None:
            return
        labels = {
            "client": "nws_api",
            "mode": mode if mode in {"live", "backfill"} else "live",
            "operation": _bounded(operation),
            "status": _bounded(status),
        }
        _ = metrics.safe_inc("seasonalweather_outbound_requests_total", labels=labels)
        _ = metrics.safe_observe(
            "seasonalweather_outbound_request_duration_seconds",
            max(0.0, latency),
            labels={k: labels[k] for k in ("client", "mode", "operation")},
        )
        if response_bytes > 0:
            _ = metrics.safe_inc(
                "seasonalweather_outbound_response_bytes_total",
                response_bytes,
                labels={k: labels[k] for k in ("client", "mode", "operation")},
            )

    def _record_retry(self, operation: str, reason: str) -> None:
        if self._metrics is not None:
            _ = self._metrics.safe_inc(
                "seasonalweather_outbound_retries_total",
                labels={"client": "nws_api", "operation": _bounded(operation), "reason": _bounded(reason)},
            )

    def _record_backoff(self, operation: str, seconds: float) -> None:
        if self._metrics is not None:
            _ = self._metrics.safe_observe(
                "seasonalweather_outbound_backoff_seconds",
                seconds,
                labels={"client": "nws_api", "operation": _bounded(operation)},
            )

    def _record_throttled(self, operation: str) -> None:
        if self._metrics is not None:
            _ = self._metrics.safe_inc(
                "seasonalweather_outbound_throttled_total",
                labels={"client": "nws_api", "operation": _bounded(operation)},
            )

    def _record_timeout(self, operation: str) -> None:
        if self._metrics is not None:
            _ = self._metrics.safe_inc(
                "seasonalweather_outbound_timeouts_total",
                labels={"client": "nws_api", "operation": _bounded(operation)},
            )

    def _record_cacheability(self, operation: str, value: str | None) -> None:
        if self._metrics is None:
            return
        text = (value or "").lower()
        cacheability = next(
            (item for item in ("public", "private", "no_store") if item in text), "absent" if not text else "other"
        )
        _ = self._metrics.safe_inc(
            "seasonalweather_outbound_cacheability_total",
            labels={"client": "nws_api", "operation": _bounded(operation), "cacheability": cacheability},
        )

    async def recovery_json(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        return await self._get_json(
            f"https://api.weather.gov/{path}",
            params,
            attempts=1,
            max_response_bytes=2_000_000,
            operation="recovery",
            mode="backfill",
        )

    @staticmethod
    def _issuance_sort_key(value: str | None) -> dt.datetime:
        raw = str(value or "").strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = dt.datetime.fromisoformat(raw)
        except ValueError:
            return dt.datetime.min.replace(tzinfo=dt.UTC)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
        return parsed.astimezone(dt.UTC)

    @staticmethod
    def _product_items(data: dict[str, Any]) -> list[dict[str, Any]]:
        for key in ("products", "@graph", "graph"):
            value = data.get(key)
            if isinstance(value, list):
                return value
        return []

    @staticmethod
    def _product_reference(item: dict[str, Any], product_type: str, wfo: str) -> NWSProductReference | None:
        pid = _first_value(item, ("id", "@id", "productId"))
        if not isinstance(pid, str) or not pid.strip():
            return None
        return NWSProductReference(
            product_id=pid.rstrip("/").split("/")[-1],
            issuance_time=_first_value(item, ("issuanceTime", "issuance_time")),
            product_type=_first_value(item, ("productCode", "product_code"), product_type),
            wfo=_first_value(item, ("issuingOffice", "wfo", "wfoCode"), wfo),
        )

    @classmethod
    def _build_product_references(
        cls, items: list[dict[str, Any]], product_type: str, wfo: str
    ) -> list[NWSProductReference]:
        return [ref for item in items if (ref := cls._product_reference(item, product_type, wfo)) is not None]

    async def list_product_references(
        self,
        product_type: str,
        wfo: str,
        *,
        limit: int | None = None,
    ) -> list[NWSProductReference]:
        """Return product-list metadata newest first.

        api.weather.gov generally returns product indexes newest first, but the
        ordering is not part of the local recovery contract. Sort explicitly by
        issuanceTime so callers never backfill an older sibling ahead of a newer
        product for the same office.
        """
        product_type = str(product_type or "").strip().upper()
        wfo = str(wfo or "").strip().upper()
        url = f"https://api.weather.gov/products/types/{product_type}/locations/{wfo}"
        data = await self._get_json(url)

        items = self._product_items(data)

        refs = self._build_product_references(items, product_type, wfo)
        refs.sort(
            key=lambda item: self._issuance_sort_key(item.issuance_time),
            reverse=True,
        )
        metrics = getattr(self, "_metrics", None)
        if metrics is not None:
            _ = metrics.safe_inc(
                "seasonalweather_outbound_products_total",
                float(len(refs)),
                labels={"client": "nws_api", "office": _bounded(wfo), "product_type": _bounded(product_type)},
            )
        if limit is not None:
            return refs[: max(0, int(limit))]
        return refs

    async def latest_product_id(self, product_type: str, wfo: str) -> str | None:
        refs = await self.list_product_references(product_type, wfo, limit=1)
        return refs[0].product_id if refs else None

    async def get_product(self, product_id: str) -> NWSProduct | None:
        url = f"https://api.weather.gov/products/{product_id}"
        data = await self._get_json(url)
        text = data.get("productText") or data.get("product_text") or data.get("text")
        if not isinstance(text, str) or not text.strip():
            return None
        product = NWSProduct(
            product_id=product_id,
            product_text=text,
            issuance_time=data.get("issuanceTime") or data.get("issuance_time"),
            product_type=data.get("productCode") or data.get("product_code"),
            wfo=data.get("issuingOffice") or data.get("wfo") or data.get("wfoCode"),
        )
        metrics = getattr(self, "_metrics", None)
        if metrics is not None:
            _ = metrics.safe_inc(
                "seasonalweather_outbound_products_total",
                labels={
                    "client": "nws_api",
                    "office": _bounded(product.wfo),
                    "product_type": _bounded(product.product_type),
                },
            )
        return product

    async def point_forecast_periods(self, lat: float, lon: float) -> list[dict[str, Any]]:
        point = await self._get_json(f"https://api.weather.gov/points/{lat:.4f},{lon:.4f}")
        props = point.get("properties", {})
        forecast_url = props.get("forecast")
        if not isinstance(forecast_url, str) or not forecast_url:
            return []
        fc = await self._get_json(forecast_url)
        return list((fc.get("properties", {}) or {}).get("periods", []) or [])

    async def latest_observation(self, station_id: str) -> dict[str, Any] | None:
        data = await self._get_json(f"https://api.weather.gov/stations/{station_id}/observations/latest")
        return data.get("properties")

    async def active_alerts(self, areas: list[str]) -> list[dict[str, Any]]:
        # areas = state/territory abbreviations (e.g. ["MD","VA","DC","WV"])
        params = {"area": ",".join(areas), "status": "actual"}
        data = await self._get_json("https://api.weather.gov/alerts/active", params=params)
        feats = data.get("features")
        return list(feats) if isinstance(feats, list) else []

    async def get_alert(self, url: str) -> dict[str, Any]:
        """Fetch one alert through the controller's bounded async HTTP client."""
        return await self._get_json(url, attempts=1, max_response_bytes=1_000_000)

    async def zone_forecast_periods(self, zone_id: str) -> list[dict[str, Any]]:
        # Fetch ZFP forecast periods for a public forecast zone (e.g. 'MDZ010').
        # Endpoint: /zones/forecast/{zoneId}/forecast
        # Returns period dicts with at minimum 'name' and 'detailedForecast'.
        url = f"https://api.weather.gov/zones/forecast/{zone_id}/forecast"
        data = await self._get_json(url)
        return list((data.get("properties", {}) or {}).get("periods", []) or [])

    async def coastal_waters_forecast_text(self, office: str) -> str | None:
        # Fetch the latest CWF (Coastal Waters Forecast) product text
        # for the given WFO office (e.g. 'LWX').  Returns raw text or None.
        pid = await self.latest_product_id("CWF", office)
        if not pid:
            return None
        prod = await self.get_product(pid)
        if not prod or not prod.product_text:
            return None
        return prod.product_text

    async def coastal_waters_forecast_product(self, office: str) -> NWSProduct | None:
        """Return the latest CWF product without discarding its identity."""
        pid = await self.latest_product_id("CWF", office)
        if not pid:
            return None
        return await self.get_product(pid)

    async def offshore_forecast_product(self, office: str = "KWBC") -> NWSProduct | None:
        """Return the newest offshore forecast candidate for an office.

        The caller must still validate the product's AWIPS/WMO identity.  The
        product type and office are acquisition hints, not regional authority.
        """
        pid = await self.latest_product_id("OFF", office)
        if not pid:
            return None
        return await self.get_product(pid)
