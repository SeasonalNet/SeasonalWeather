"""Bounded telemetry for controller-owned jobs and commands."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .metrics import MetricsRegistry


PREFIX = "seasonalweather_"
_DURATION_BUCKETS = (0.01, 0.1, 0.5, 1.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0, 900.0, 1800.0)


def register_job_metrics(registry: MetricsRegistry) -> None:
    for name, help_text, labels in (
        ("job_admission_total", "Durable job admission and deduplication decisions.", ("job_type", "disposition")),
        ("command_admission_total", "Command admission and idempotency decisions.", ("command_type", "disposition")),
        ("command_transitions_total", "Committed command state changes.", ("command_type", "status")),
        ("job_lease_total", "Committed job lease activity and recovery.", ("job_type", "action")),
        ("job_transitions_total", "Committed job state changes by cause.", ("job_type", "status", "cause")),
        ("job_result_fences_total", "Job result acceptance, replay, and fencing decisions.", ("job_type", "decision")),
    ):
        registry.register_counter(PREFIX + name, help_text, labels=labels)
    for name, help_text in (
        ("job_queue_depth", "Current durable pending jobs by queue, including delayed jobs."),
        ("job_queue_oldest_pending_age_seconds", "Age of the oldest durable pending job, zero when empty."),
        ("job_active_leases", "Current durable leases, including acknowledged running jobs, by queue."),
    ):
        registry.register_gauge(PREFIX + name, help_text, labels=("queue",))
    registry.register_gauge(
        PREFIX + "job_queue_snapshot_available", "Whether the latest scrape refreshed durable queue and lease gauges."
    )
    for name, help_text, histogram_labels in (
        ("job_queue_wait_seconds", "Time from job creation or retry eligibility to lease acquisition.", ("job_type",)),
        ("job_execution_seconds", "Time from acknowledged start to attempt resolution.", ("job_type", "outcome")),
        ("command_wait_seconds", "Time from command acceptance to start.", ("command_type",)),
        ("command_execution_seconds", "Time from command start to terminal state.", ("command_type", "status")),
    ):
        registry.register_histogram(PREFIX + name, help_text, labels=histogram_labels, buckets=_DURATION_BUCKETS)


def count_job_metric(registry: MetricsRegistry | None, name: str, **labels: str) -> None:
    if registry is not None:
        _ = registry.safe_inc(PREFIX + name, labels=labels)


def observe_job_metric(registry: MetricsRegistry | None, name: str, seconds: float, **labels: str) -> None:
    if registry is not None:
        _ = registry.safe_observe(PREFIX + name, max(0.0, seconds), labels=labels)
