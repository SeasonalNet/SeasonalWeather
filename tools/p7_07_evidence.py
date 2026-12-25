"""Validate and package P7-07 production evidence collections.

This module never contacts a live deployment. Operators capture controller
``/metrics`` snapshots during the accepted measurement period described in
``docs/p7-07-production-evidence.md``; this module audits the evidence
directory, enforces the packet's documented-coverage rules, and emits a
durable receipt for the P7-08 analysis packet.

Fail-closed semantics: a missing metric series is recorded as absent and
never treated as a measured zero; a coverage dimension with no observed
families must carry an explicit ledgered gap; anomalies in the period are
recorded in the manifest and echoed into the receipt rather than silently
extrapolated.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from pydantic import BaseModel, Field, ValidationError

from seasonalweather.observability.metrics import create_default_metrics

MANIFEST_NAME = "manifest.json"
SAMPLES_DIRNAME = "samples"
SNAPSHOT_SUFFIX = ".prom"
RECEIPT_NAME = "receipt.json"

# Absolute floors for the accepted measurement period. The manifest policy
# may declare stricter bounds; the validator never accepts weaker ones.
MIN_DURATION_FLOOR_SECONDS = 86_400
MAX_GAP_CEILING_SECONDS = 3_600
MIN_GAP_FLOOR_SECONDS = 60
MIN_SAMPLES_FLOOR = 2

SNAPSHOT_NAME = re.compile(r"^(\d{8}T\d{6}Z)\.prom$")
FAMILY_NAME = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")


@dataclass(frozen=True)
class CoverageDimension:
    """One packet-scope capture dimension and its canonical metric families."""

    name: str
    question: str
    families: tuple[str, ...]


# The matrix maps the P7-07 packet scope (plan §42 measurement goals and the
# §47 Phase 7 decision questions) onto metric families registered by
# ``create_default_metrics()``. Tests enforce that every cited family is
# actually registered, so the matrix cannot drift from the runtime registry.
COVERAGE_DIMENSIONS: tuple[CoverageDimension, ...] = (
    CoverageDimension(
        name="external_request_rates",
        question="§42 actual external request rates; §47 whether Redis or caching removes a measured bottleneck",
        families=(
            "seasonalweather_outbound_requests_total",
            "seasonalweather_outbound_request_duration_seconds",
            "seasonalweather_outbound_response_bytes_total",
            "seasonalweather_outbound_retries_total",
            "seasonalweather_outbound_timeouts_total",
            "seasonalweather_outbound_throttled_total",
        ),
    ),
    CoverageDimension(
        name="request_repetition",
        question="§42 repeated request opportunities and cacheability of outbound products",
        families=(
            "seasonalweather_outbound_cacheability_total",
            "seasonalweather_outbound_products_total",
            "seasonalweather_outbound_backoff_seconds",
        ),
    ),
    CoverageDimension(
        name="api_load_concurrency",
        question="§44 API load by client/route; §47 whether multiple API replicas are needed",
        families=(
            "seasonalweather_api_requests_total",
            "seasonalweather_api_concurrent_requests",
            "seasonalweather_api_request_duration_seconds",
            "seasonalweather_api_rate_limit_total",
            "seasonalweather_api_expensive_requests_total",
            "seasonalweather_api_idempotency_total",
            "seasonalweather_api_authentication_total",
        ),
    ),
    CoverageDimension(
        name="database_load",
        question="§42 database load: query volume, latency, rows, write rate, connections",
        families=(
            "seasonalweather_postgresql_queries_total",
            "seasonalweather_postgresql_query_duration_seconds",
            "seasonalweather_postgresql_rows_read_total",
            "seasonalweather_postgresql_rows_written_total",
            "seasonalweather_postgresql_transaction_failures_total",
            "seasonalweather_postgresql_write_rate",
            "seasonalweather_postgresql_connections",
            "seasonalweather_postgresql_connection_limit",
            "seasonalweather_postgresql_locks",
        ),
    ),
    CoverageDimension(
        name="spatial_query_reuse",
        question="§47 whether expensive PostgreSQL/PostGIS queries repeat and how they are served",
        families=(
            "seasonalweather_postgis_query_duration_seconds",
            "seasonalweather_postgresql_query_calls",
            "seasonalweather_postgresql_query_time_seconds",
            "seasonalweather_postgresql_query_rows",
            "seasonalweather_postgresql_sequential_scans",
            "seasonalweather_postgresql_index_scans",
            "seasonalweather_postgresql_shared_blocks_hit",
            "seasonalweather_postgresql_shared_blocks_read",
        ),
    ),
    CoverageDimension(
        name="tts_duplication_contention",
        question="§42 TTS duplication; §47 whether TTS workers contend",
        families=(
            "seasonalweather_tts_requests_total",
            "seasonalweather_tts_results_total",
            "seasonalweather_tts_errors_total",
            "seasonalweather_tts_duplicate_total",
            "seasonalweather_tts_admission_wait_seconds",
            "seasonalweather_tts_synthesis_duration_seconds",
            "seasonalweather_tts_fallback_total",
            "seasonalweather_tts_lkg_reuse_total",
        ),
    ),
    CoverageDimension(
        name="worker_capacity",
        question="Worker and capability capacity under the measured period",
        families=(
            "seasonalweather_capability_effective_slots",
            "worker_assignments_active",
            "worker_assignments_completed_total",
            "worker_capability_state",
            "worker_heartbeats_total",
            "seasonalweather_swwp_registrations_total",
            "seasonalweather_swwp_sessions_active",
            "seasonalweather_swwp_heartbeat_failures_total",
        ),
    ),
    CoverageDimension(
        name="event_fanout",
        question="§42 event-fan-out requirements; §47 whether fan-out fails with in-process brokers",
        families=(
            "seasonalweather_api_sse_sessions_active",
            "seasonalweather_api_sse_sessions_total",
            "seasonalweather_command_transitions_total",
            "seasonalweather_command_admission_total",
            "seasonalweather_command_wait_seconds",
            "seasonalweather_command_execution_seconds",
        ),
    ),
    CoverageDimension(
        name="latency_targets",
        question="§47 whether the current architecture meets latency targets",
        families=(
            "seasonalweather_api_request_duration_seconds",
            "seasonalweather_outbound_request_duration_seconds",
            "seasonalweather_tts_synthesis_duration_seconds",
            "seasonalweather_job_execution_seconds",
            "seasonalweather_command_execution_seconds",
            "seasonalweather_postgresql_query_duration_seconds",
            "seasonalweather_postgis_query_duration_seconds",
        ),
    ),
    CoverageDimension(
        name="backlog_behavior",
        question="Job queue and outbox backlog growth and drainage under the measured period",
        families=(
            "seasonalweather_job_queue_depth",
            "seasonalweather_job_queue_oldest_pending_age_seconds",
            "seasonalweather_job_queue_snapshot_available",
            "seasonalweather_job_queue_wait_seconds",
            "seasonalweather_postgresql_outbox_backlog",
            "seasonalweather_postgresql_outbox_backlog_age_seconds",
            "seasonalweather_postgresql_outbox_drained_total",
        ),
    ),
    CoverageDimension(
        name="resource_consumption",
        question="Resource consumption during the measured period (host/container sources are external)",
        families=(
            "seasonalweather_postgresql_database_size_bytes",
            "seasonalweather_postgresql_connections",
            "seasonalweather_postgresql_connection_limit",
            "seasonalweather_postgresql_locks",
            "worker_assignments_active",
        ),
    ),
)

DIMENSION_NAMES = frozenset(dimension.name for dimension in COVERAGE_DIMENSIONS)


class EvidenceError(Exception):
    """Aggregated, operator-actionable validation failures."""

    def __init__(self, reasons: Sequence[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons: tuple[str, ...] = tuple(reasons)


class Policy(BaseModel):
    """Declared measurement-period bounds with absolute validator floors."""

    min_duration_seconds: int = Field(ge=MIN_DURATION_FLOOR_SECONDS)
    max_gap_seconds: int = Field(ge=MIN_GAP_FLOOR_SECONDS, le=MAX_GAP_CEILING_SECONDS)
    min_samples: int = Field(ge=MIN_SAMPLES_FLOOR)


class GapRecord(BaseModel):
    """A coverage dimension intentionally absent from the collection."""

    dimension: str
    reason: str = Field(min_length=1)


class AnomalyRecord(BaseModel):
    """A documented anomaly observed during the measurement period."""

    description: str = Field(min_length=1)
    impact: str = Field(min_length=1)


class Manifest(BaseModel):
    """Operator-declared evidence metadata for one measurement period."""

    schema_version: Literal["seasonalweather.p7-07-evidence.v1"] = "seasonalweather.p7-07-evidence.v1"
    deployment: str = Field(min_length=1)
    workload: Literal["production"]
    scrape_interval_seconds: int = Field(ge=1)
    policy: Policy
    external_sources: list[str] = Field(default_factory=list)
    gaps: list[GapRecord] = Field(default_factory=list)
    anomalies: list[AnomalyRecord] = Field(default_factory=list)


class DimensionCoverage(BaseModel):
    """Per-dimension observation result for the receipt."""

    status: Literal["covered", "partial", "gap_documented"]
    observed_families: list[str]
    absent_families: list[str]


class MeasuredWindow(BaseModel):
    """Snapshot-derived measurement window."""

    started_at: dt.datetime
    finished_at: dt.datetime
    span_seconds: float
    sample_count: int
    max_observed_gap_seconds: float


class Receipt(BaseModel):
    """Durable P7-07 production evidence receipt for P7-08 analysis."""

    schema_version: Literal["seasonalweather.p7-07-production-evidence.v1"] = (
        "seasonalweather.p7-07-production-evidence.v1"
    )
    workload: Literal["production"]
    deployment: str
    generated_at: dt.datetime
    measured_window: MeasuredWindow
    scrape_interval_seconds: int
    policy: Policy
    external_sources: list[str]
    coverage: dict[str, DimensionCoverage]
    documented_gaps: list[GapRecord]
    anomalies: list[AnomalyRecord]
    uncited_registry_families: list[str]
    dimensions_fully_observed: bool
    production_validation_claim: Literal[False] = False
    artifacts: dict[str, str]


@dataclass(frozen=True)
class Snapshot:
    """One parsed controller ``/metrics`` capture."""

    path: Path
    timestamp: dt.datetime
    families: frozenset[str]


def registered_families() -> frozenset[str]:
    """Metric family names exported by the default runtime registry."""
    names: set[str] = set()
    for line in create_default_metrics().render().splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[0] == "#" and parts[1] == "TYPE":
            names.add(parts[2])
    return frozenset(names)


def matrix_families() -> frozenset[str]:
    """Metric families cited by the coverage matrix."""
    return frozenset(family for dimension in COVERAGE_DIMENSIONS for family in dimension.families)


def parse_snapshot(path: Path) -> Snapshot:
    """Parse one Prometheus text snapshot and collect its family names."""
    match = SNAPSHOT_NAME.match(path.name)
    if match is None:
        raise EvidenceError([f"Snapshot name {path.name!r} must be UTC YYYYMMDDTHHMMSSZ{SNAPSHOT_SUFFIX}"])
    timestamp = dt.datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.UTC)
    families: set[str] = set()
    reasons: list[str] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line or line.startswith("#"):
            continue
        family = line.split("{", 1)[0].split(" ", 1)[0].strip()
        if not FAMILY_NAME.match(family):
            reasons.append(f"{path.name}:{number}: malformed metric line")
            continue
        families.add(family)
    if reasons:
        raise EvidenceError(reasons)
    if not families:
        raise EvidenceError([f"{path.name}: snapshot contains no metric samples"])
    return Snapshot(path=path, timestamp=timestamp, families=frozenset(families))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _load_manifest(evidence_dir: Path) -> Manifest:
    manifest_path = evidence_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        raise EvidenceError([f"Missing {MANIFEST_NAME} in {evidence_dir}"])
    try:
        return Manifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    except ValidationError as exc:
        raise EvidenceError([f"Invalid {MANIFEST_NAME}: {exc}"]) from exc


def _load_snapshots(samples_dir: Path) -> tuple[list[Snapshot], list[str]]:
    reasons: list[str] = []
    if not samples_dir.is_dir():
        return [], [f"Missing {SAMPLES_DIRNAME}/ directory in the evidence directory"]
    snapshots: list[Snapshot] = []
    seen: dict[dt.datetime, str] = {}
    for entry in sorted(samples_dir.iterdir()):
        if not entry.is_file() or not entry.name.endswith(SNAPSHOT_SUFFIX):
            reasons.append(f"Unexpected entry {entry.name!r} in {SAMPLES_DIRNAME}/; only *.prom snapshots belong there")
            continue
        try:
            snapshot = parse_snapshot(entry)
        except EvidenceError as exc:
            reasons.extend(exc.reasons)
            continue
        if snapshot.timestamp in seen:
            reasons.append(f"Duplicate snapshot timestamp {snapshot.timestamp.isoformat()}")
            continue
        seen[snapshot.timestamp] = snapshot.path.name
        snapshots.append(snapshot)
    snapshots.sort(key=lambda item: item.timestamp)
    return snapshots, reasons


def validate_evidence_dir(evidence_dir: Path) -> Receipt:
    """Validate one evidence directory and build its receipt.

    Raises :class:`EvidenceError` aggregating every detected violation; a
    receipt is only produced for a collection that satisfies the packet's
    documented-coverage rules.
    """
    manifest = _load_manifest(evidence_dir)
    reasons: list[str] = []

    for gap in manifest.gaps:
        if gap.dimension not in DIMENSION_NAMES:
            reasons.append(f"Gap ledger names unknown dimension {gap.dimension!r}")

    registry = registered_families()
    unknown_matrix = sorted(matrix_families() - registry)
    if unknown_matrix:
        reasons.append(f"Coverage matrix cites unregistered metric families: {', '.join(unknown_matrix)}")

    snapshots, snapshot_reasons = _load_snapshots(evidence_dir / SAMPLES_DIRNAME)
    reasons.extend(snapshot_reasons)
    if not snapshots:
        reasons.append("No parseable snapshots found; cannot evidence a measurement period")
        raise EvidenceError(reasons)

    observed: set[str] = set()
    for snapshot in snapshots:
        observed |= snapshot.families
    unknown_snapshot = sorted(observed - registry)
    if unknown_snapshot:
        reasons.append(
            f"Snapshots reference metric families outside the runtime registry: {', '.join(unknown_snapshot)}"
        )

    policy = manifest.policy
    started_at = snapshots[0].timestamp
    finished_at = snapshots[-1].timestamp
    span_seconds = (finished_at - started_at).total_seconds()
    inter_gaps = [
        (later.timestamp - earlier.timestamp).total_seconds()
        for earlier, later in zip(snapshots, snapshots[1:], strict=False)
    ]
    max_gap = max(inter_gaps, default=0.0)
    if len(snapshots) < policy.min_samples:
        reasons.append(f"Collected {len(snapshots)} snapshots; policy requires at least {policy.min_samples}")
    if span_seconds < policy.min_duration_seconds:
        reasons.append(
            f"Measured span {span_seconds:.0f}s is shorter than the policy minimum {policy.min_duration_seconds}s"
        )
    for gap_seconds in inter_gaps:
        if gap_seconds > policy.max_gap_seconds:
            reasons.append(f"Snapshot gap {gap_seconds:.0f}s exceeds the policy maximum {policy.max_gap_seconds}s")

    gap_dimensions = {gap.dimension for gap in manifest.gaps}

    coverage: dict[str, DimensionCoverage] = {}
    fully_observed = True
    for dimension in COVERAGE_DIMENSIONS:
        seen = tuple(family for family in dimension.families if family in observed)
        absent = tuple(family for family in dimension.families if family not in observed)
        if not seen:
            if dimension.name not in gap_dimensions:
                reasons.append(f"Dimension {dimension.name!r} has no observed metric families and no ledgered gap")
            status: Literal["covered", "partial", "gap_documented"] = "gap_documented"
        elif absent:
            status = "partial"
        else:
            status = "covered"
        if status != "covered":
            fully_observed = False
        coverage[dimension.name] = DimensionCoverage(
            status=status, observed_families=list(seen), absent_families=list(absent)
        )

    if reasons:
        raise EvidenceError(reasons)

    artifacts = {MANIFEST_NAME: _sha256(evidence_dir / MANIFEST_NAME)}
    artifacts.update({snapshot.path.name: _sha256(snapshot.path) for snapshot in snapshots})
    return Receipt(
        workload="production",
        deployment=manifest.deployment,
        generated_at=dt.datetime.now(dt.UTC),
        measured_window=MeasuredWindow(
            started_at=started_at,
            finished_at=finished_at,
            span_seconds=span_seconds,
            sample_count=len(snapshots),
            max_observed_gap_seconds=max_gap,
        ),
        scrape_interval_seconds=manifest.scrape_interval_seconds,
        policy=policy,
        external_sources=list(manifest.external_sources),
        coverage=coverage,
        documented_gaps=list(manifest.gaps),
        anomalies=list(manifest.anomalies),
        uncited_registry_families=sorted(registry - matrix_families()),
        dimensions_fully_observed=fully_observed,
        artifacts=artifacts,
    )


def _print_matrix() -> int:
    for dimension in COVERAGE_DIMENSIONS:
        print(f"{dimension.name}: {dimension.question}")
        for family in dimension.families:
            print(f"  - {family}")
    return 0


def _write_receipt(evidence_dir: Path, output: Path | None) -> int:
    target = output if output is not None else evidence_dir / RECEIPT_NAME
    if target.exists():
        print(f"error: refusing to overwrite {target}", file=sys.stderr)
        return 1
    try:
        receipt = validate_evidence_dir(evidence_dir)
    except EvidenceError as exc:
        for reason in exc.reasons:
            print(f"error: {reason}", file=sys.stderr)
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    _ = target.write_text(
        json.dumps(receipt.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(f"Production evidence receipt written to {target}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    validate_parser = subparsers.add_parser("validate", help="Validate an evidence directory and write its receipt")
    _ = validate_parser.add_argument("--evidence-dir", type=Path, required=True)
    _ = validate_parser.add_argument("--output", type=Path, default=None)
    _ = subparsers.add_parser("matrix", help="Print the coverage matrix")
    args = parser.parse_args(argv)
    command = cast(str | None, args.command)
    if command == "matrix":
        return _print_matrix()
    return _write_receipt(cast(Path, args.evidence_dir), cast(Path | None, args.output))


if __name__ == "__main__":
    raise SystemExit(main())
