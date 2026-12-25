from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from types import SimpleNamespace
from typing import cast

import pytest

from seasonalweather.build_metadata import current_build_info
from seasonalweather.commands.service import CommandStore
from seasonalweather.configuration import SourceDocument, build_runtime_config, compile_path, compile_source
from seasonalweather.configuration_reload.candidate_store import CandidateStore
from seasonalweather.configuration_reload.models import ReloadOutcome, ReloadRequest
from seasonalweather.configuration_reload.resources import OrchestratorResourcePreparer
from seasonalweather.configuration_reload.safe_point import ActivityRegistry, SafePointCoordinator, SafePointTimeout
from seasonalweather.configuration_reload.service import ConfigurationReloadService
from seasonalweather.configuration_reload.validation_job import ValidationJobRunner
from seasonalweather.database import SeasonalDatabase
from seasonalweather.database.configuration_reload import ReloadRepository
from seasonalweather.diagnostics.bindings import RUNTIME_CODES
from seasonalweather.lifecycle import Lifecycle
from seasonalweather.lifecycle_records import LifecycleRecordWriter, LifecycleStage
from seasonalweather.observability.lifecycle_metrics import record_diagnostic
from seasonalweather.observability.metrics import create_default_metrics
from seasonalweather.runtime_diagnostics.fatal import FatalBoundary
from seasonalweather.runtime_diagnostics.models import CorrelationContext, DiagnosticRole, PromotionReason
from seasonalweather.runtime_diagnostics.repository import OccurrenceRepository
from seasonalweather.runtime_diagnostics.service import RuntimeDiagnosticService
from seasonalweather.validation.pipeline import ValidationContext, validate_compiled
from seasonalweather.validation.preflight import ProbeObservation, ProbeStatus


class HealthyPreflight:
    async def observe(self, probe, monotonic):
        del probe, monotonic
        return ProbeObservation(ProbeStatus.AVAILABLE, "available"), None


def test_occurrences_and_resolution_export_only_catalog_dimensions(tmp_path):
    metrics = create_default_metrics()
    db = SeasonalDatabase(path=str(tmp_path / "operational.sqlite3"))
    db.bootstrap()
    service = RuntimeDiagnosticService(OccurrenceRepository(db, metrics=metrics), metrics=metrics)
    service.initialize()
    code = RUNTIME_CODES["optional_task_degraded"]
    diagnostic = service.build(
        code=code,
        context=CorrelationContext(
            role=DiagnosticRole.CONTROLLER, instance_id="private-instance", component="private-component"
        ),
        message="private-message",
        operational_effect="private-effect",
        recovery_action="private-action",
        promotion_reason=PromotionReason.DEGRADATION,
    )
    occurrence = service.promote(diagnostic).occurrence
    _ = service.promote(diagnostic)
    _ = service.resolve(occurrence.occurrence_id, reason="private-reason")
    _ = service.resolve(occurrence.occurrence_id, reason="private-retry")
    record_diagnostic(metrics, "emission", "SWRUN8999", "promote")
    record_diagnostic(metrics, "emission", code, "promote", severity="fatal")
    rendered = metrics.render()
    assert "private-" not in rendered and occurrence.occurrence_id not in rendered and "SWRUN8999" not in rendered
    assert f'diagnostic_code="{code}"' in rendered
    assert 'outcome="promote",severity="warning"} 2' in rendered
    assert 'outcome="created",severity="warning"} 1' in rendered
    assert 'outcome="repeated",severity="warning"} 1' in rendered
    assert 'outcome="resolved",severity="warning"} 1' in rendered


def test_fatal_emergency_reports_even_without_an_occurrence_store(capfd):
    metrics = create_default_metrics()
    boundary = FatalBoundary(
        None, CorrelationContext(DiagnosticRole.CONTROLLER, "private-instance", "private-component"), metrics=metrics
    )
    boundary.report(RuntimeError("private-exception"))
    assert "fatal[SWRUN5001]" in capfd.readouterr().err
    rendered = metrics.render()
    assert 'seasonalweather_diagnostic_fatal_total{diagnostic_class="5",diagnostic_code="SWRUN5001"' in rendered
    assert 'outcome="reported",severity="error"} 1' in rendered
    assert 'outcome="no_store",severity="error"} 1' in rendered
    assert "private-" not in rendered


def test_lifecycle_stage_timings_and_forced_drain_do_not_export_correlation():
    metrics = create_default_metrics()
    writer = LifecycleRecordWriter(
        "controller", "private-instance", current_build_info(), output=lambda _: None, metrics=metrics
    )
    lifecycle = Lifecycle(metrics=metrics)
    writer.stage(LifecycleStage.SERVICE_STARTING)
    lifecycle.mark_running()
    writer.stage(LifecycleStage.SERVICE_READY)
    writer.stage(LifecycleStage.BACKGROUND_WARMUP_COMPLETE)
    writer.stage(LifecycleStage.BACKGROUND_WARMUP_COMPLETE)
    assert lifecycle.request_shutdown()
    writer.stage(LifecycleStage.SERVICE_DRAINING, reason="private-reason")
    assert not lifecycle.request_shutdown()
    lifecycle.mark_stopping()
    lifecycle.observe_shutdown(time.monotonic(), "forced")
    lifecycle.mark_stopped()
    writer.stage(LifecycleStage.SERVICE_STOPPED)
    text = metrics.render()
    assert 'seasonalweather_lifecycle_transitions_total{from_state="running",to_state="draining"} 1' in text
    assert 'seasonalweather_lifecycle_stages_total{role="controller",stage="service_stopped"} 1' in text
    for phase, outcome in (("startup", "ready"), ("warmup", "completed"), ("drain", "forced"), ("shutdown", "forced")):
        assert (
            f'seasonalweather_lifecycle_duration_seconds_count{{outcome="{outcome}",phase="{phase}",role="controller"}} 1'
            in text
        )
    assert "private-" not in text


def test_validation_exports_lint_check_and_explicit_preflight():
    metrics = create_default_metrics()
    compiled = compile_source(SourceDocument.from_bytes(b"not: [valid", source_id="private-file.yaml"), environ={})
    lint = asyncio.run(validate_compiled(compiled, metrics=metrics, operation="lint"))
    checked = asyncio.run(
        validate_compiled(compiled, context=ValidationContext(preflight_enabled=True), metrics=metrics)
    )
    assert not lint.decision.valid and not checked.decision.valid
    text = metrics.render()
    assert 'seasonalweather_validation_runs_total{operation="lint",outcome="invalid"} 1' in text
    assert 'seasonalweather_validation_runs_total{operation="check",outcome="invalid"} 1' in text
    assert 'seasonalweather_validation_runs_total{operation="doctor",outcome="skipped"} 1' in text
    assert f'diagnostic_code="{lint.issues[0].code}"' in text
    assert "private-file" not in text


def test_reload_noop_replay_and_safe_point_timeout_are_bounded(tmp_path, monkeypatch):
    monkeypatch.setenv("ICECAST_SOURCE_PASSWORD", "synthetic-test-value")
    metrics = create_default_metrics()
    path = "config/config.yaml"
    db = SeasonalDatabase(path=str(tmp_path / "operational.sqlite3"))
    db.bootstrap()
    lifecycle = Lifecycle(metrics=metrics)
    lifecycle.mark_running()
    commands = CommandStore(database=db, lifecycle=lifecycle)
    store = CandidateStore(tmp_path / "candidates")
    activities = ActivityRegistry()
    service = ConfigurationReloadService(
        config_path=path,
        candidate_store=store,
        repository=ReloadRepository(db),
        command_store=commands,
        validation_jobs=ValidationJobRunner(store, None, preflight_executor=HealthyPreflight(), metrics=metrics),
        resource_preparer=OrchestratorResourcePreparer(SimpleNamespace(), activities),
        safe_points=SafePointCoordinator(activities, external_blockers=lambda: ("private-blocker",)),
        active_configuration=build_runtime_config(compile_path(path)),
        metrics=metrics,
    )
    request = ReloadRequest(actor="private-actor", source_path=path, safe_point_timeout_seconds=0.1)

    async def run():
        command, replayed, admitted = await service._admit_durable(request, idempotency_key="private-idempotency")
        assert not replayed
        assert (await service.execute_command(command.command_id, admitted)).outcome is ReloadOutcome.NOOP
        assert (await service.execute_command(command.command_id, admitted)).outcome is ReloadOutcome.NOOP
        attempt = service.repository.get_by_command(command.command_id)
        assert attempt is not None
        with pytest.raises(SafePointTimeout):
            _ = await service._acquire_safe_point(request, str(attempt["attempt_id"]))
        return command.command_id

    command_id = asyncio.run(run())
    text = metrics.render()
    assert 'seasonalweather_reload_outcomes_total{mode="apply",outcome="noop"} 1' in text
    assert 'seasonalweather_reload_safe_point_seconds_count{outcome="timeout"} 1' in text
    assert command_id not in text and "private-" not in text


def test_cross_namespace_cause_and_effect_chain_keeps_correlation_off_metric_labels(tmp_path):
    metrics = create_default_metrics()
    db = SeasonalDatabase(path=str(tmp_path / "cross-namespace.sqlite3"))
    db.bootstrap()
    service = RuntimeDiagnosticService(OccurrenceRepository(db, metrics=metrics), metrics=metrics)
    service.initialize()
    shared = CorrelationContext(
        role=DiagnosticRole.CONTROLLER,
        instance_id="instance-1",
        component="ingest",
        command_id="cmd-0001",
        job_id="job-0002",
        lease_id="lease-0003",
    )
    root = service.build(
        code="SWDB3001",
        context=shared,
        message="database operation failed",
        operational_effect="downstream capability degraded",
        recovery_action="retry database operation",
        promotion_reason=PromotionReason.DEGRADATION,
    )
    downstream = service.build(
        code="SWCAP3001",
        context=shared,
        message="capability source failed",
        operational_effect="capability unavailable",
        recovery_action="reselect fallback source",
        promotion_reason=PromotionReason.FALLBACK_SELECTED,
    )
    root_occurrence = service.promote(root).occurrence
    downstream_occurrence = service.promote(downstream).occurrence
    rendered = metrics.render()
    # Root subsystem degradation and downstream capability consequences are distinguishable series.
    assert 'diagnostic_namespace="SWDB"' in rendered and 'diagnostic_code="SWDB3001"' in rendered
    assert 'diagnostic_namespace="SWCAP"' in rendered and 'diagnostic_code="SWCAP3001"' in rendered
    # Unbounded correlation context is never exported as labels.
    for correlation_value in ("cmd-0001", "job-0002", "lease-0003", "instance-1"):
        assert correlation_value not in rendered
    # Correlation for the related cause/effect chain is preserved in the occurrence store.
    stored = {record.occurrence_id: record for record in service.repository.active()}
    root_stored = stored[root_occurrence.occurrence_id]
    downstream_stored = stored[downstream_occurrence.occurrence_id]
    assert root_stored.code == "SWDB3001" and downstream_stored.code == "SWCAP3001"
    for record in (root_stored, downstream_stored):
        context = cast(Mapping[str, object], record.latest_instance["context"])
        assert context["job_id"] == "job-0002"
        assert context["lease_id"] == "lease-0003"
        assert context["command_id"] == "cmd-0001"
