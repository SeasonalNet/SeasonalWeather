"""Bounded metrics for controller-owned text-to-speech synthesis."""

from __future__ import annotations

import hashlib
from collections import deque
from collections.abc import Mapping
from threading import Lock
from typing import Any

from .metrics import MetricsRegistry

_BACKENDS = frozenset({"local", "seasonal_ttsd", "openai_compatible"})
_PURPOSES = frozenset({"alert", "routine", "optional", "administrative"})
_ENGINES = frozenset({"espeak-ng", "flite", "piper", "spfy", "voicetext_paul"})
_VOICES = frozenset({"default", "alloy", "echo", "fable", "nova", "onyx", "shimmer", "voicetext-paul", "paul"})
_MODELS = frozenset({"default", "seasonal_ttsd", "tts-1", "tts-1-hd", "gpt-4o-mini-tts"})
_PROFILES = frozenset({"default", "configured", "wav", "wav-48k-stereo", "mp3", "flac", "opus", "aac"})
_DEADLINE_CLASSES = frozenset({"expired", "urgent", "standard", "extended"})
_MAX_IDENTITIES = 4096


def _bounded(value: object, allowed: frozenset[str], fallback: str = "other") -> str:
    normalized = str(value)
    return normalized if normalized in allowed else fallback


class TtsMetricsCollector:
    """Record TTS outcomes without exporting text or unbounded identities."""

    def __init__(self, metrics: MetricsRegistry, context: Mapping[str, str] | None = None) -> None:
        self.metrics = metrics
        self.context = dict(context or {})
        self._seen: set[str] = set()
        self._seen_order: deque[str] = deque()
        self._lock = Lock()

    def labels(
        self,
        request: Any,
        *,
        engine: str | None = None,
        context: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        telemetry = {**self.context, **dict(context or {})}
        local_engine = engine if engine is not None else telemetry.get("engine", request.local.engine)
        return {
            "backend": _bounded(request.backend.value, _BACKENDS),
            "purpose": _bounded(request.purpose.value, _PURPOSES),
            "deadline_class": self.deadline_class(request),
            "engine": _bounded(local_engine, _ENGINES),
            "voice": _bounded(telemetry.get("voice", request.local.voice), _VOICES),
            "model": _bounded(
                telemetry.get("model", "configured" if request.backend_profile_identity else "default"), _MODELS
            ),
            "profile": _bounded(
                telemetry.get("profile", "configured" if request.backend_profile_identity else "default"), _PROFILES
            ),
        }

    @staticmethod
    def deadline_class(request: Any) -> str:
        import datetime as dt

        remaining = (request.deadline_at - dt.datetime.now(dt.UTC)).total_seconds()
        if remaining <= 0:
            return "expired"
        if remaining <= 30:
            return "urgent"
        if remaining <= 180:
            return "standard"
        return "extended"

    def observe_request(self, request: Any, *, engine: str | None = None) -> dict[str, str]:
        labels = self.labels(request, engine=engine)
        _ = self.metrics.safe_inc("seasonalweather_tts_requests_total", labels=labels)
        identity = request.content_identity
        if identity:
            digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
            with self._lock:
                duplicate = digest in self._seen
                if not duplicate:
                    self._seen.add(digest)
                    self._seen_order.append(digest)
                    if len(self._seen_order) > _MAX_IDENTITIES:
                        self._seen.discard(self._seen_order.popleft())
            if duplicate:
                _ = self.metrics.safe_inc("seasonalweather_tts_duplicate_total", labels=labels)
        return labels

    def observe_result(
        self,
        request: Any,
        result: Any,
        *,
        latency_seconds: float,
        engine: str | None = None,
        context: Mapping[str, str] | None = None,
    ) -> None:
        labels = self.labels(request, engine=engine or result.engine, context=context)
        _ = self.metrics.safe_inc(
            "seasonalweather_tts_results_total",
            labels={**labels, "disposition": result.disposition.value},
        )
        _ = self.metrics.safe_observe("seasonalweather_tts_synthesis_duration_seconds", latency_seconds, labels=labels)
        if result.artifact is not None:
            _ = self.metrics.safe_inc(
                "seasonalweather_tts_generated_bytes_total", result.artifact.size_bytes, labels=labels
            )
            provider_bytes = getattr(result, "provider_response_bytes", None)
            if provider_bytes is not None:
                _ = self.metrics.safe_inc("seasonalweather_tts_response_bytes_total", provider_bytes, labels=labels)
            _ = self.metrics.safe_observe(
                "seasonalweather_tts_audio_duration_seconds", result.artifact.duration_seconds, labels=labels
            )
        if result.failure is not None:
            _ = self.metrics.safe_inc(
                "seasonalweather_tts_errors_total",
                labels={**labels, "error_class": result.failure.value},
            )
        if result.disposition.value == "lkg_reused":
            _ = self.metrics.safe_inc("seasonalweather_tts_lkg_reuse_total", labels=labels)
        if result.fallback is not None:
            _ = self.metrics.safe_inc(
                "seasonalweather_tts_fallback_total",
                labels={
                    **{key: value for key, value in labels.items() if key != "profile"},
                    "reason": result.fallback.reason.value,
                    "result": "succeeded" if result.fallback.succeeded else "failed",
                },
            )

    def observe_admission_wait(self, request: Any, seconds: float, *, engine: str | None = None) -> None:
        _ = self.metrics.safe_observe(
            "seasonalweather_tts_admission_wait_seconds", max(0.0, seconds), labels=self.labels(request, engine=engine)
        )

    def observe_exception(self, request: Any, *, error_class: str = "internal", latency_seconds: float) -> None:
        labels = self.labels(request)
        _ = self.metrics.safe_inc("seasonalweather_tts_results_total", labels={**labels, "disposition": "failed"})
        _ = self.metrics.safe_observe("seasonalweather_tts_synthesis_duration_seconds", latency_seconds, labels=labels)
        _ = self.metrics.safe_inc("seasonalweather_tts_errors_total", labels={**labels, "error_class": error_class})

    def observe_auth_refresh(self, backend: str, *, result: str = "success", reason: str = "initial") -> None:
        _ = self.metrics.safe_inc(
            "seasonalweather_tts_auth_refresh_total",
            labels={
                "backend": _bounded(backend, _BACKENDS),
                "result": result if result in {"success", "failure"} else "failure",
                "reason": reason if reason in {"initial", "refresh", "forced"} else "other",
            },
        )

    def observe_transport_retry(self, backend: str, reason: str) -> None:
        _ = self.metrics.safe_inc(
            "seasonalweather_tts_transport_retries_total",
            labels={
                "backend": _bounded(backend, _BACKENDS),
                "reason": reason if reason in {"timeout", "connection", "rate_limit", "auth", "other"} else "other",
            },
        )

    def observe_validation_failure(self, request: Any, stage: str) -> None:
        _ = self.metrics.safe_inc(
            "seasonalweather_tts_validation_failures_total",
            labels={
                **self.labels(request),
                "stage": stage if stage in {"request", "response", "audio", "output"} else "other",
            },
        )
