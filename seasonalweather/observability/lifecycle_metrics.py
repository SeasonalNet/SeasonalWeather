"""Bounded diagnostics, lifecycle, reload, and validation measurements."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

from seasonalweather.diagnostics import CatalogLoadError, load_catalog
from seasonalweather.diagnostics.models import DefinitionStatus, DiagnosticDefinition, DiagnosticSeverity

from .schema import DIAGNOSTIC_LABELS

if TYPE_CHECKING:
    from .metrics import MetricsRegistry

_DIAGNOSTIC_METRICS = {
    "emission": ("seasonalweather_diagnostic_emissions_total", "Diagnostic promotion attempts."),
    "occurrence": ("seasonalweather_diagnostic_occurrences_total", "Persisted diagnostic occurrence observations."),
    "resolution": ("seasonalweather_diagnostic_resolutions_total", "Persisted diagnostic occurrence resolutions."),
    "fatal": ("seasonalweather_diagnostic_fatal_total", "Fatal diagnostics reported at the process boundary."),
    "validation": ("seasonalweather_validation_diagnostics_total", "Validation report diagnostics."),
}
_DIAGNOSTIC_RESULTS = {
    "emission": frozenset({"promote"}),
    "occurrence": frozenset({"created", "repeated", "material_update", "failed"}),
    "resolution": frozenset({"resolved"}),
    "fatal": frozenset({"reported", "no_store", "build_failed", "persistence_failed", "render_failed"}),
    "validation": frozenset({"lint", "check", "doctor", "reload"}),
}
_VALIDATION_OPERATIONS = _DIAGNOSTIC_RESULTS["validation"]
_DURATION_BUCKETS = (0.01, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 900.0)


def register_lifecycle_metrics(registry: MetricsRegistry) -> None:
    """Register process-local measurements on the supplied registry."""
    for name, help_text in _DIAGNOSTIC_METRICS.values():
        registry.register_counter(name, help_text, labels=(*DIAGNOSTIC_LABELS, "severity", "outcome"), max_series=4096)
    registry.register_counter(
        "seasonalweather_diagnostic_version_mismatches_total",
        "Incompatible worker diagnostic versions.",
        labels=("dimension",),
    )
    registry.register_counter(
        "seasonalweather_lifecycle_prior_unclean_total",
        "Prior controller markers detected at startup.",
        labels=("stage",),
    )
    registry.register_counter(
        "seasonalweather_lifecycle_transitions_total",
        "Controller lifecycle state transitions.",
        labels=("from_state", "to_state"),
    )
    registry.register_counter(
        "seasonalweather_lifecycle_stages_total", "Process lifecycle stage records.", labels=("role", "stage")
    )
    registry.register_histogram(
        "seasonalweather_lifecycle_duration_seconds",
        "Process lifecycle phase elapsed time.",
        labels=("role", "phase", "outcome"),
        buckets=_DURATION_BUCKETS,
    )
    registry.register_counter(
        "seasonalweather_reload_outcomes_total", "Reload execution outcomes.", labels=("mode", "outcome")
    )
    registry.register_histogram(
        "seasonalweather_reload_duration_seconds",
        "Reload execution elapsed time.",
        labels=("mode", "outcome"),
        buckets=_DURATION_BUCKETS,
    )
    registry.register_histogram(
        "seasonalweather_reload_safe_point_seconds",
        "Reload safe-point wait time.",
        labels=("outcome",),
        buckets=_DURATION_BUCKETS,
    )
    registry.register_counter(
        "seasonalweather_validation_runs_total", "Configuration validation outcomes.", labels=("operation", "outcome")
    )
    registry.register_histogram(
        "seasonalweather_validation_stage_duration_seconds",
        "Configuration validation stage elapsed time.",
        labels=("operation", "stage", "outcome"),
        buckets=_DURATION_BUCKETS,
    )
    registry.register_histogram(
        "seasonalweather_validation_duration_seconds",
        "Configuration validation elapsed time.",
        labels=("operation", "outcome"),
        buckets=_DURATION_BUCKETS,
    )


def metrics_or_default(registry: MetricsRegistry | None) -> MetricsRegistry:
    return registry if registry is not None else _default_metrics()


@lru_cache(maxsize=1)
def _default_metrics() -> MetricsRegistry:
    from .metrics import MetricsRegistry

    registry = MetricsRegistry()
    register_lifecycle_metrics(registry)
    return registry


@lru_cache(maxsize=1)
def _diagnostic_definitions() -> dict[str, DiagnosticDefinition]:
    return {str(item.code): item for item in load_catalog().definitions if item.status is DefinitionStatus.ACTIVE}


def record_diagnostic(
    registry: MetricsRegistry | None, kind: str, code: str, outcome: str, *, severity: object = None
) -> None:
    """Accept only exact active catalog codes and declared diagnostic severities."""
    if outcome not in _DIAGNOSTIC_RESULTS.get(kind, ()):
        return
    try:
        definition = _diagnostic_definitions().get(code)
    except CatalogLoadError:
        return
    if definition is None:
        return
    selected = definition.default_severity if severity is None else severity
    if not isinstance(selected, str) or selected not in _SEVERITIES:
        return
    if kind != "validation" and selected != definition.default_severity:
        return
    labels = {
        "diagnostic_namespace": definition.namespace,
        "diagnostic_class": str(int(definition.condition_class)),
        "diagnostic_code": code,
        "severity": selected,
        "outcome": outcome,
    }
    _ = metrics_or_default(registry).safe_inc(_DIAGNOSTIC_METRICS[kind][0], labels=labels)


_SEVERITIES = frozenset(item.value for item in DiagnosticSeverity)


def record_lifecycle_duration(
    registry: MetricsRegistry | None, role: str, phase: str, outcome: str, started: float
) -> None:
    if role not in {"controller", "worker"} or phase not in {"startup", "warmup", "drain", "shutdown"}:
        return
    if outcome not in {"ready", "degraded", "completed", "cancelled", "failed", "forced", "timeout"}:
        return
    _ = metrics_or_default(registry).safe_observe(
        "seasonalweather_lifecycle_duration_seconds",
        time.monotonic() - started,
        labels={"role": role, "phase": phase, "outcome": outcome},
    )


@dataclass(frozen=True)
class ValidationTiming:
    registry: MetricsRegistry | None
    operation: str

    @contextmanager
    def stage(self, stage: str) -> Iterator[None]:
        started = time.perf_counter()
        outcome = "failed"
        try:
            yield
            outcome = "completed"
        finally:
            if self.operation in _VALIDATION_OPERATIONS:
                _ = metrics_or_default(self.registry).safe_observe(
                    "seasonalweather_validation_stage_duration_seconds",
                    time.perf_counter() - started,
                    labels={"operation": self.operation, "stage": stage, "outcome": outcome},
                )


def record_validation(registry: MetricsRegistry | None, operation: str, outcome: str, started: float) -> None:
    if operation not in _VALIDATION_OPERATIONS:
        return
    labels = {"operation": operation, "outcome": outcome}
    metrics = metrics_or_default(registry)
    _ = metrics.safe_inc("seasonalweather_validation_runs_total", labels=labels)
    _ = metrics.safe_observe("seasonalweather_validation_duration_seconds", time.monotonic() - started, labels=labels)
