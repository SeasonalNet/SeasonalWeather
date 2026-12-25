"""Versioned synthetic benchmark receipts and same-profile comparisons."""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Literal

from pydantic import BaseModel, Field, PositiveInt

PositiveMeasure = Annotated[float, Field(gt=0, allow_inf_nan=False)]

SCENARIOS = (
    "api_load",
    "external_requests",
    "archive_writes",
    "spatial_queries",
    "tts_workers",
    "event_fanout",
    "configuration_reload",
    "swwp",
)


class Profile(BaseModel):
    dataset: str
    fixture_sha256: str
    warmup: int = Field(ge=0, le=256)
    windows: int = Field(ge=1, le=32)
    operations: int = Field(ge=1, le=256)
    api_concurrency: int = Field(ge=1, le=32)
    fanout: PositiveInt


class Window(BaseModel):
    started_at: dt.datetime
    elapsed_seconds: PositiveMeasure
    operations: PositiveInt
    metrics: list[str]


class Result(BaseModel):
    warmup_metrics: list[str]
    windows: list[Window]
    operations_per_second: PositiveMeasure
    p50_ms: PositiveMeasure
    p95_ms: PositiveMeasure


class Receipt(BaseModel):
    schema_version: Literal[1]
    workload: Literal["synthetic"]
    profile: Profile
    hardware: dict[str, str]
    software: dict[str, str]
    build: dict[str, object]
    configuration: dict[str, int | str]
    started_at: dt.datetime
    finished_at: dt.datetime
    results: dict[str, Result]


def _require_complete(receipt: Receipt) -> None:
    if set(receipt.results) != set(SCENARIOS):
        raise ValueError("Incomplete synthetic receipt")
    for result in receipt.results.values():
        if len(result.windows) != receipt.profile.windows or any(
            window.operations != receipt.profile.operations for window in result.windows
        ):
            raise ValueError("Incomplete measurement windows")


def summary(receipt: Receipt) -> str:
    _require_complete(receipt)
    lines = [
        "# Synthetic benchmark reference (not production evidence)",
        "",
        f"- UTC window: {receipt.started_at.isoformat()} to {receipt.finished_at.isoformat()}",
    ]
    for title, metadata in (
        ("Workload profile", receipt.profile.model_dump()),
        ("Build", receipt.build),
        ("Configuration", receipt.configuration),
        ("Hardware", receipt.hardware),
        ("Software", receipt.software),
    ):
        lines.extend(("", f"## {title}", ""))
        lines.extend(f"- `{key}`: `{value}`" for key, value in sorted(metadata.items()))
    lines.extend(("", "## Measured operations", "", "| Scenario | Ops/s | p50 ms | p95 ms |", "|---|---:|---:|---:|"))
    for name in SCENARIOS:
        result = receipt.results[name]
        lines.append(f"| {name} | {result.operations_per_second:.2f} | {result.p50_ms:.4f} | {result.p95_ms:.4f} |")
    return "\n".join(lines) + "\n"


def compare(baseline: Receipt, candidate: Receipt) -> str:
    for key in ("profile", "hardware", "configuration"):
        if getattr(baseline, key) != getattr(candidate, key):
            raise ValueError(f"Cannot compare synthetic receipts: {key} differs")
    _require_complete(baseline)
    _require_complete(candidate)
    changes = sorted(
        key
        for key in baseline.software.keys() | candidate.software.keys()
        if baseline.software.get(key) != candidate.software.get(key)
    )
    lines = [
        "# Synthetic benchmark comparison (not production evidence)",
        "",
        f"Baseline: {baseline.started_at.isoformat()} / `{baseline.build.get('build_id', 'unknown')}`",
        f"Candidate: {candidate.started_at.isoformat()} / `{candidate.build.get('build_id', 'unknown')}`",
        f"Software differences: {', '.join(changes) or 'none'}",
        "",
        "Positive deltas mean more throughput or higher latency, respectively. These are observations, not pass/fail thresholds.",
        "",
        "| Scenario | Baseline ops/s | Candidate ops/s | Change | Baseline p95 ms | Candidate p95 ms | Change |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name in SCENARIOS:
        left, right = baseline.results[name], candidate.results[name]
        throughput = right.operations_per_second / left.operations_per_second - 1
        latency = right.p95_ms / left.p95_ms - 1
        lines.append(
            f"| {name} | {left.operations_per_second:.2f} | {right.operations_per_second:.2f} | {throughput:+.1%} "
            + f"| {left.p95_ms:.4f} | {right.p95_ms:.4f} | {latency:+.1%} |"
        )
    return "\n".join(lines) + "\n"
