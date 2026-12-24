from __future__ import annotations

import datetime as dt

from seasonalweather.observability.metrics import create_default_metrics
from seasonalweather.observability.tts_metrics import TtsMetricsCollector
from seasonalweather.tts.models import (
    ArtifactEvidence,
    BackendId,
    LocalEngineOptions,
    SynthesisDisposition,
    SynthesisPurpose,
    SynthesisRequest,
    SynthesisResult,
)


def _request(*, purpose: SynthesisPurpose = SynthesisPurpose.ROUTINE) -> SynthesisRequest:
    return SynthesisRequest(
        purpose=purpose,
        backend=BackendId.OPENAI_COMPATIBLE,
        text="A bounded test synthesis.",
        deadline_at=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1),
        backend_profile_identity="sha256:" + "a" * 32,
        local=LocalEngineOptions(engine="untrusted-engine", voice="untrusted-voice"),
    )


def _result(request: SynthesisRequest) -> SynthesisResult:
    return SynthesisResult(
        disposition=SynthesisDisposition.SUCCEEDED,
        purpose=request.purpose,
        backend=request.backend,
        engine="openai_compatible",
        content_identity=request.content_identity or "unknown_identity",
        preprocessing_version="tts-preprocess-v1",
        artifact=ArtifactEvidence(
            sha256="sha256:" + "b" * 64,
            size_bytes=321,
            sample_rate_hz=22_050,
            channels=1,
            frame_count=22_050,
            duration_seconds=1.0,
        ),
        elapsed_ms=12,
    )


def test_p7_04_default_registry_declares_tts_families() -> None:
    rendered = create_default_metrics().render()
    for name in (
        "seasonalweather_tts_requests_total",
        "seasonalweather_tts_results_total",
        "seasonalweather_tts_synthesis_duration_seconds",
        "seasonalweather_tts_audio_duration_seconds",
        "seasonalweather_tts_response_bytes_total",
        "seasonalweather_tts_errors_total",
        "seasonalweather_tts_duplicate_total",
        "seasonalweather_tts_lkg_reuse_total",
        "seasonalweather_tts_fallback_total",
        "seasonalweather_tts_admission_wait_seconds",
        "seasonalweather_tts_auth_refresh_total",
        "seasonalweather_tts_transport_retries_total",
        "seasonalweather_tts_validation_failures_total",
    ):
        assert name in rendered


def test_p7_04_metrics_are_bounded_and_do_not_export_raw_text_or_identity() -> None:
    registry = create_default_metrics()
    collector = TtsMetricsCollector(registry)
    request = _request(purpose=SynthesisPurpose.ALERT)

    _ = collector.observe_request(request)
    _ = collector.observe_request(request)
    collector.observe_result(request, _result(request), latency_seconds=0.25)
    collector.observe_auth_refresh("untrusted-backend")
    collector.observe_transport_retry("openai_compatible", "untrusted-reason")
    collector.observe_validation_failure(request, "untrusted-stage")

    rendered = registry.render()
    assert 'backend="openai_compatible"' in rendered
    assert 'purpose="alert"' in rendered
    assert 'engine="other"' in rendered
    assert 'voice="other"' in rendered
    assert 'profile="configured"' in rendered
    assert "seasonalweather_tts_duplicate_total" in rendered
    assert "seasonalweather_tts_response_bytes_total" in rendered
    assert 'reason="other"' in rendered
    assert 'stage="other"' in rendered
    assert "A bounded test synthesis" not in rendered
    assert (request.content_identity or "") not in rendered
    assert "untrusted-engine" not in rendered
    assert "untrusted-voice" not in rendered
    assert "untrusted-backend" not in rendered
    assert "untrusted-reason" not in rendered


def test_p7_04_alert_and_routine_have_independent_series() -> None:
    registry = create_default_metrics()
    collector = TtsMetricsCollector(registry)
    alert = _request(purpose=SynthesisPurpose.ALERT)
    routine = _request(purpose=SynthesisPurpose.ROUTINE)

    _ = collector.observe_request(alert)
    _ = collector.observe_request(routine)

    rendered = registry.render()
    assert 'purpose="alert"' in rendered
    assert 'purpose="routine"' in rendered
