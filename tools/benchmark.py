"""Run, compare, and visualize the P7-06 benchmark profile from a source checkout."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import math
import os
import platform
import sqlite3
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from typing import final

from seasonalweather.build_metadata.build_info import BuildInfo, collect_build_info
from seasonalweather.observability.metrics import MetricsRegistry, create_default_metrics
from tools.benchmark_dashboards import dashboards
from tools.benchmark_database import database_operations
from tools.benchmark_report import Profile, Receipt, Result, Window, compare, summary
from tools.benchmark_requests import FANOUT, Operation, api_load, external_requests, fanout_operation
from tools.benchmark_runtime import runtime_operations

ROOT = Path(__file__).resolve().parents[1]


def _samples(metrics: MetricsRegistry) -> list[str]:
    return [line for line in metrics.render().splitlines() if line and not line.startswith("#")]


async def _time_operation(operation: Operation, index: int) -> int:
    started = perf_counter_ns()
    await operation(index)
    return max(1, perf_counter_ns() - started)


async def _batch(operation: Operation, offset: int, count: int, concurrency: int) -> list[int]:
    if concurrency == 1:
        return [await _time_operation(operation, index) for index in range(offset, offset + count)]
    samples: list[int] = []
    for start in range(offset, offset + count, concurrency):
        async with asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(_time_operation(operation, index))
                for index in range(start, min(offset + count, start + concurrency))
            ]
        samples.extend(task.result() for task in tasks)
    return samples


async def measure(operation: Operation, metrics: MetricsRegistry, profile: Profile, *, concurrency: int = 1) -> Result:
    _ = await _batch(operation, 0, profile.warmup, concurrency)
    warmup_metrics = _samples(metrics)
    durations: list[int] = []
    windows: list[Window] = []
    for index in range(profile.windows):
        timestamp = dt.datetime.now(dt.UTC)
        started = perf_counter_ns()
        offset = profile.warmup + index * profile.operations
        durations.extend(await _batch(operation, offset, profile.operations, concurrency))
        elapsed = max(1, perf_counter_ns() - started) / 1e9
        windows.append(
            Window(
                started_at=timestamp, elapsed_seconds=elapsed, operations=profile.operations, metrics=_samples(metrics)
            )
        )
    durations.sort()
    return Result(
        warmup_metrics=warmup_metrics,
        windows=windows,
        operations_per_second=len(durations) / sum(window.elapsed_seconds for window in windows),
        p50_ms=durations[math.ceil(len(durations) * 0.50) - 1] / 1e6,
        p95_ms=durations[math.ceil(len(durations) * 0.95) - 1] / 1e6,
    )


def _hardware() -> dict[str, str]:
    info = Path("/proc/cpuinfo")
    model = platform.processor() or "unknown"
    if info.is_file():
        model = next(
            (line.partition(":")[2].strip() for line in info.read_text().splitlines() if line.startswith("model name")),
            model,
        )
    hardware = {"architecture": platform.machine(), "cpu_model": model, "logical_cpus": str(os.cpu_count())}
    if hasattr(os, "sched_getaffinity"):
        hardware["allowed_cpus"] = str(len(os.sched_getaffinity(0)))
    if hasattr(os, "sysconf") and "SC_PHYS_PAGES" in os.sysconf_names:
        hardware["memory_bytes"] = str(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
    return hardware


def _software() -> dict[str, str]:
    packages = ("fastapi", "httpx2", "psycopg", "pydantic", "pyyaml", "sqlalchemy", "starlette", "websockets")
    return {"kernel": platform.release(), "python": platform.python_version(), "sqlite": sqlite3.sqlite_version} | {
        package: version(package) for package in packages
    }


def benchmark_profile(warmup: int, windows: int, operations: int, api_concurrency: int) -> Profile:
    fixtures = (
        "tools/benchmark_requests.py",
        "tools/benchmark_database.py",
        "tools/benchmark_runtime.py",
        "config/config.yaml",
    )
    fixture_hash = hashlib.sha256()
    for name in fixtures:
        fixture_hash.update(hashlib.sha256((ROOT / name).read_bytes()).digest())
    return Profile(
        dataset="p7-06-synthetic-v1",
        fixture_sha256=fixture_hash.hexdigest(),
        warmup=warmup,
        windows=windows,
        operations=operations,
        api_concurrency=api_concurrency,
        fanout=FANOUT,
    )


async def _request_results(profile: Profile, build: BuildInfo) -> dict[str, Result]:
    api = create_default_metrics()
    async with api_load(api, build) as request:
        api_result = await measure(request, api, profile, concurrency=profile.api_concurrency)
    outbound = create_default_metrics()
    async with external_requests(outbound) as recovery:
        outbound_result = await measure(recovery, outbound, profile)
    fanout_result = await measure(await fanout_operation(), MetricsRegistry(), profile)
    return {"api_load": api_result, "external_requests": outbound_result, "event_fanout": fanout_result}


async def run_benchmark(profile: Profile) -> Receipt:
    build = collect_build_info(repo_root=ROOT, image_profile="source", target_platform=platform.machine())
    hardware, software = _hardware(), _software()
    started = dt.datetime.now(dt.UTC)
    results = await _request_results(profile, build)
    database_metrics = create_default_metrics()
    for name, operation in database_operations(database_metrics).items():
        results[name] = await measure(operation, database_metrics, profile)
    runtime_metrics = create_default_metrics()
    with TemporaryDirectory(prefix="sw-bench-") as scratch:
        for name, operation in runtime_operations(runtime_metrics, Path(scratch)).items():
            results[name] = await measure(operation, runtime_metrics, profile)
    return Receipt(
        schema_version=1,
        workload="synthetic",
        profile=profile,
        hardware=hardware,
        software=software,
        build=build.to_dict(),
        configuration={
            "scope": "disposable reload fixture",
            "reload_initial_generation": 0,
            "reload_measured_start_generation": profile.warmup,
            "reload_final_generation": profile.warmup + profile.windows * profile.operations,
            "tts_assignment_generation": 1,
        },
        started_at=started,
        finished_at=dt.datetime.now(dt.UTC),
        results=results,
    )


def _write_new(path: Path, content: str) -> None:
    with path.open("x", encoding="utf-8") as output:
        _ = output.write(content + "\n")


@final
class _Arguments(argparse.Namespace):
    command = ""
    warmup = 8
    windows = 5
    operations = 16
    api_concurrency = 8
    output = Path()
    receipt = Path()
    baseline = Path()
    candidate = Path()
    directory = Path()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Run all eight synthetic scenarios")
    _ = run.add_argument("--warmup", type=int, default=_Arguments.warmup)
    _ = run.add_argument("--windows", type=int, default=_Arguments.windows)
    _ = run.add_argument("--operations", type=int, default=_Arguments.operations, help="Operations between collections")
    _ = run.add_argument("--api-concurrency", type=int, default=_Arguments.api_concurrency)
    _ = run.add_argument("output", type=Path)
    report = commands.add_parser("report", help="Print a Markdown summary of one receipt")
    _ = report.add_argument("receipt", type=Path)
    comparison = commands.add_parser("compare", help="Print a Markdown comparison of two receipts")
    _ = comparison.add_argument("baseline", type=Path)
    _ = comparison.add_argument("candidate", type=Path)
    dashboard = commands.add_parser("dashboards", help="Export two Grafana dashboards into an existing directory")
    _ = dashboard.add_argument("directory", type=Path)
    args = _Arguments()
    _ = parser.parse_args(namespace=args)
    try:
        if args.command == "run":
            profile = benchmark_profile(args.warmup, args.windows, args.operations, args.api_concurrency)
            receipt = asyncio.run(run_benchmark(profile))
            _write_new(args.output, receipt.model_dump_json(indent=2))
        elif args.command == "report":
            receipt = Receipt.model_validate_json(args.receipt.read_bytes())
            print(summary(receipt), end="")
        elif args.command == "compare":
            baseline = Receipt.model_validate_json(args.baseline.read_bytes())
            candidate = Receipt.model_validate_json(args.candidate.read_bytes())
            print(compare(baseline, candidate), end="")
        else:
            for slug, definition in dashboards().items():
                _write_new(args.directory / f"{slug}.json", json.dumps(definition, indent=2))
    except (OSError, ValueError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
