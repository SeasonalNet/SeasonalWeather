"""Controller-owned measurements for SWWP and capability scheduling."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .metrics import MetricsRegistry


def register_worker_metrics(registry: MetricsRegistry) -> None:
    counters = (
        ("swwp_registrations", "Controller registration decisions.", ("result",)),
        ("swwp_connects", "Accepted initial sessions and reconnects.", ("kind",)),
        ("swwp_epochs", "Controller observations of session epoch relationships.", ("axis", "result")),
        ("swwp_reconciliations", "Worker reconciliation exchanges.", ("kind",)),
        ("swwp_reconcile_decisions", "Controller reconciliation decisions per item.", ("disposition",)),
        ("swwp_acknowledgments", "Acknowledgments observed by the controller session.", ("kind", "result")),
        ("swwp_heartbeat_failures", "Controller heartbeat failures.", ("reason",)),
        ("swwp_protocol_errors", "SWWP transport and session errors.", ("stage", "category")),
        ("swwp_fences", "Messages rejected by controller-owned SWWP fences.", ("reason",)),
        ("swwp_worker_compatibility", "Worker compatibility and mixed-release registration observations.", ("result",)),
        ("capability_manifest_events", "Controller capability manifest dispositions.", ("operation", "result")),
        ("capability_probes", "Controller capability probe outcomes.", ("mode", "result")),
        ("capability_staleness", "Capability manifests transitioning to stale.", ()),
        ("capability_availability_transitions", "Changes in consecutive capability reports.", ("direction",)),
        ("capability_flaps", "Repeated availability transitions within one minute.", ()),
        ("capability_scheduling_rejections", "Capability scheduling rejection decisions.", ("reason",)),
    )
    for name, help_text, labels in counters:
        registry.register_counter(f"seasonalweather_{name}_total", help_text, labels=labels, max_series=64)
    registry.register_histogram(
        "seasonalweather_swwp_message_size_bytes",
        "SWWP WebSocket message size in bytes.",
        labels=("direction",),
        buckets=(256, 512, 1024, 4096, 16384, 65536, 262144, 1048576),
        max_series=2,
    )
    registry.register_histogram(
        "seasonalweather_capability_effective_slots",
        "Effective slots observed for a scheduling candidate.",
        buckets=(0.5, 1, 2, 4, 8, 16, 32, 64, 128),
        max_series=1,
    )


def worker_event(registry: MetricsRegistry | None, name: str, count: int = 1, **labels: str) -> None:
    if registry is not None:
        _ = registry.safe_inc(f"seasonalweather_{name}_total", count, labels=labels)
