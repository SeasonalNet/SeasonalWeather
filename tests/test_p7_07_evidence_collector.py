"""Portable, offline tests for the P7-07 evidence-collector sidecar.

These tests never contact a live deployment. They exercise the compose
wiring for the opt-in ``evidence`` profile and run the collector
script against a local fake metrics server (and against a closed port)
to prove atomic capture and fail-closed gap behavior.
"""

from __future__ import annotations

import http.server
import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
COLLECTOR_SCRIPT = REPO_ROOT / "scripts" / "p7-07-evidence-collect.sh"
COMPOSE_PATH = REPO_ROOT / "compose.yaml"
SNAPSHOT_NAME = re.compile(r"^\d{8}T\d{6}Z\.prom$")
METRICS_BODY = b"# TYPE seasonalweather_stub_gauge gauge\nseasonalweather_stub_gauge 1\n"


def _compose_services() -> dict[str, object]:
    loaded = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    services = loaded["services"]
    assert isinstance(services, dict)
    return services


def _collector_env(evidence_dir: Path, metrics_url: str, interval: str) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "EVIDENCE_COLLECTOR_EVIDENCE_DIR": str(evidence_dir),
        "EVIDENCE_COLLECTOR_METRICS_URL": metrics_url,
        "EVIDENCE_COLLECTOR_INTERVAL_SECONDS": interval,
    }


def _start_collector(env: dict[str, str]) -> subprocess.Popen[bytes]:
    process = subprocess.Popen(
        ["sh", str(COLLECTOR_SCRIPT)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return process


def _run_collector(env: dict[str, str], wait_for_samples: int) -> subprocess.Popen[bytes]:
    process = _start_collector(env)
    samples_dir = Path(env["EVIDENCE_COLLECTOR_EVIDENCE_DIR"]) / "samples"
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        if len(list(samples_dir.glob("*.prom"))) >= wait_for_samples:
            break
        if process.poll() is not None:
            break
        time.sleep(0.1)
    return process


def _stop(process: subprocess.Popen[bytes]) -> None:
    process.terminate()
    try:
        _ = process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        _ = process.wait(timeout=5)


class _StubMetricsHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(METRICS_BODY)))
        self.end_headers()
        _ = self.wfile.write(METRICS_BODY)

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.fixture()
def stub_metrics_server() -> Iterator[http.server.ThreadingHTTPServer]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StubMetricsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_compose_declares_hardened_opt_in_evidence_collector() -> None:
    service = _compose_services()["evidence-collector"]
    assert isinstance(service, dict)
    assert service["profiles"] == ["evidence"]
    image = str(service["image"])
    default_image = image.split(":-", 1)[1] if ":-" in image else image
    default_image = default_image.removesuffix("}")
    assert default_image == "curlimages/curl:8.11.1"
    # The default image must be public; no SeasonalWeather image is involved.
    assert not default_image.startswith("seasonalweather")
    assert service["user"] == "10001:10001"
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    security_opt = service["security_opt"]
    assert isinstance(security_opt, list)
    assert "no-new-privileges:true" in security_opt
    assert service["depends_on"]["controller"]["condition"] == "service_healthy"
    volumes = [str(item) for item in service["volumes"]]
    assert any(item.startswith("./scripts/p7-07-evidence-collect.sh:") and item.endswith(":ro") for item in volumes)
    assert any("SEASONALWEATHER_EVIDENCE_DIR" in item for item in volumes)
    entrypoint = service["entrypoint"]
    assert entrypoint[0] == "/bin/sh"
    assert entrypoint[1] == "/usr/local/bin/p7-07-evidence-collect.sh"


def test_collector_script_is_present_and_executable() -> None:
    assert COLLECTOR_SCRIPT.is_file()
    assert os.access(COLLECTOR_SCRIPT, os.X_OK)
    text = COLLECTOR_SCRIPT.read_text(encoding="utf-8")
    assert text.startswith("#!/bin/sh")


def test_collector_commits_atomic_snapshots(
    tmp_path: Path, stub_metrics_server: http.server.ThreadingHTTPServer
) -> None:
    port = stub_metrics_server.server_address[1]
    evidence_dir = tmp_path / "evidence"
    env = _collector_env(evidence_dir, f"http://127.0.0.1:{port}/metrics", "1")
    process = _run_collector(env, wait_for_samples=2)
    try:
        samples = sorted((evidence_dir / "samples").glob("*.prom"))
        assert len(samples) >= 2
        for sample in samples:
            assert SNAPSHOT_NAME.match(sample.name)
            assert sample.read_bytes() == METRICS_BODY
        # A successful capture is moved out of staging; nothing partial remains.
        staging = evidence_dir / ".collector-staging"
        assert list(staging.glob("*.prom")) == []
    finally:
        _stop(process)


def test_collector_writes_nothing_when_scrapes_fail(tmp_path: Path) -> None:
    # Port 1 on loopback has no listener; every scrape fails.
    evidence_dir = tmp_path / "evidence"
    env = _collector_env(evidence_dir, "http://127.0.0.1:1/metrics", "1")
    process = _start_collector(env)
    try:
        # Let several failed attempts pass, then stop.
        time.sleep(3.0)
    finally:
        _stop(process)
    samples_dir = evidence_dir / "samples"
    assert samples_dir.is_dir()
    assert list(samples_dir.iterdir()) == []
    staging = evidence_dir / ".collector-staging"
    assert staging.is_dir()
    assert list(staging.iterdir()) == []


def test_collector_rejects_non_positive_interval(tmp_path: Path) -> None:
    evidence_dir = tmp_path / "evidence"
    env = _collector_env(evidence_dir, "http://127.0.0.1:1/metrics", "0")
    completed = subprocess.run(
        ["sh", str(COLLECTOR_SCRIPT)],
        env=env,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 64
    assert b"at least 1" in completed.stderr


def test_collector_script_matches_compose_mount_source() -> None:
    service = _compose_services()["evidence-collector"]
    assert isinstance(service, dict)
    entrypoint = service["entrypoint"]
    volumes = [str(item) for item in service["volumes"]]
    mount = next(item for item in volumes if "p7-07-evidence-collect.sh" in item)
    source, destination = mount.split(":")[0], mount.split(":")[1]
    assert destination == entrypoint[1]
    assert (REPO_ROOT / source).resolve() == COLLECTOR_SCRIPT


def test_runbooks_document_the_sidecar() -> None:
    topology = (REPO_ROOT / "docs" / "p3-01-compose-topology.md").read_text(encoding="utf-8")
    assert "`evidence-collector`" in topology
    assert "curlimages/curl" in topology
    runbook = (REPO_ROOT / "docs" / "p7-07-production-evidence.md").read_text(encoding="utf-8")
    assert "docker compose --profile evidence up -d evidence-collector" in runbook
    assert "SEASONALWEATHER_EVIDENCE_COLLECTOR_INTERVAL_SECONDS" in runbook
