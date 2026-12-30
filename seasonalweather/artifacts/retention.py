"""Reference-driven retention for the worker artifact store.

Physical retention is separate from history retention: job records and
artifact receipts remain; only bytes are evicted, and a retired receipt
marks the eviction so replay regenerates instead of copying removed bytes.
Every pass is bounded, batched, and fail-closed: an incomplete reference
inventory skips deletion entirely and retries on the next pass.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import stat
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from ..jobs.contracts import JobStatus
from .copy_claims import CopyClaimRegistry
from .transport import ArtifactStoragePaths

if TYPE_CHECKING:
    from ..observability.metrics import MetricsRegistry


class ArtifactRetentionRepository(Protocol):
    """Structural view of the job store used by artifact retention.

    Retention is an artifact primitive: it must not import the job-store
    service authority, so the repository is described structurally here.
    """

    def list_retirable_artifacts(self, *, before: dt.datetime, limit: int) -> Any: ...

    def pending_artifact_receipts(self, *, limit: int = 256) -> Any: ...

    def artifact_receipt(self, job_id: str, attempt_id: str) -> Any: ...

    def get(self, job_id: str) -> Any: ...

    def retire_artifact_receipt(self, job_id: str, attempt_id: str, *, at: dt.datetime) -> Any: ...

    def list_artifact_receipts(self, *, limit: int, offset: int) -> Any: ...

    def list_jobs(
        self,
        *,
        statuses: Iterable[JobStatus] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> Any: ...


log = logging.getLogger("seasonalweather.artifacts.retention")

_ZERO_STATS: dict[str, int] = {
    "artifact_retention_deleted_files": 0,
    "artifact_retention_deleted_bytes": 0,
    "artifact_retention_retired": 0,
    "artifact_retention_blocked": 0,
    "artifact_retention_staging_deleted": 0,
    "artifact_retention_blobs_deleted": 0,
}


def _path_key(path: Path) -> str:
    return str(path.expanduser().absolute())


def _confined(root: Path, relative: str) -> Path | None:
    """Resolve ``relative`` under ``root``, refusing absolute/traversal paths."""
    if not relative or Path(relative).is_absolute():
        return None
    candidate = Path(root, *relative.split("/"))
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


def _over_budget(budget: int | None, size: int) -> bool:
    return budget is not None and size > budget


def _regular_file(path: Path) -> os.stat_result | None:
    try:
        metadata = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError:
        return None
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        return None
    return metadata


class WorkerArtifactRetentionService:
    """Evict stale worker artifacts while live references survive.

    ``protected_paths`` is the housekeeping-supplied operational reference
    inventory (paths under the artifact root). ``None`` means the inventory
    was unavailable and the pass must not delete anything.

    ``max_bytes`` bounds the total bytes deleted per pass, shared across the
    receipt, blob, and staging phases. ``0`` means unlimited.
    """

    def __init__(
        self,
        paths: ArtifactStoragePaths,
        repository: ArtifactRetentionRepository,
        *,
        clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
        retention_seconds: int = 90,
        scan_batch: int = 500,
        max_bytes: int = 10_737_418_240,
        metrics: MetricsRegistry | None = None,
        copy_claims: CopyClaimRegistry | None = None,
    ) -> None:
        self._paths = paths
        self._repository = repository
        self._clock = clock
        self._retention_seconds = max(60, int(retention_seconds))
        self._scan_batch = max(1, int(scan_batch))
        self._max_bytes = max(0, int(max_bytes))
        self._metrics = metrics
        self._copy_claims = copy_claims
        self._lock = threading.Lock()
        self._last_success: dt.datetime | None = None
        self._blocked_passes = 0

    @property
    def paths(self) -> ArtifactStoragePaths:
        return self._paths

    def health_snapshot(self) -> dict[str, int | str]:
        return {
            "last_success": self._last_success.isoformat() if self._last_success else "never",
            "blocked_passes": self._blocked_passes,
            "retention_seconds": self._retention_seconds,
            "scan_batch": self._scan_batch,
            "max_bytes": self._max_bytes,
        }

    def run(self, *, protected_paths: set[str] | None = None) -> dict[str, int]:
        stats = dict(_ZERO_STATS)
        if protected_paths is None:
            log.warning("worker artifact retention: reference inventory unavailable; skipping deletion")
            self._blocked_passes += 1
            self._blocked("inventory_unavailable")
            return stats
        now = self._clock()
        cutoff = now - dt.timedelta(seconds=self._retention_seconds)
        try:
            candidates = self._repository.list_retirable_artifacts(before=cutoff, limit=self._scan_batch)
        except Exception:
            log.exception("worker artifact retention: candidate query failed; skipping deletion")
            self._blocked_passes += 1
            self._blocked("repository_error")
            return stats
        try:
            pending = self._repository.pending_artifact_receipts(limit=256)
        except Exception:
            log.exception("worker artifact retention: pending receipt inventory failed; skipping deletion")
            self._blocked_passes += 1
            self._blocked("repository_error")
            return stats
        pending_targets = {receipt.target_key for receipt in pending}
        # ``None`` budget means unlimited (``max_bytes`` of 0).
        budget: int | None = self._max_bytes if self._max_bytes > 0 else None
        with self._lock:
            budget = self._retire_targets(candidates, cutoff, now, protected_paths, pending_targets, stats, budget)
            budget = self._reclaim_blobs(cutoff, stats, budget)
            _ = self._sweep_staging(cutoff, stats, budget)
        self._last_success = now
        return stats

    def _blocked(self, reason: str) -> None:
        if self._metrics is not None:
            _ = self._metrics.safe_inc("seasonalweather_artifact_retention_blocked_total", labels={"reason": reason})

    def _retire_targets(
        self,
        candidates: Any,
        cutoff: dt.datetime,
        now: dt.datetime,
        protected_paths: set[str],
        pending_targets: set[str],
        stats: dict[str, int],
        budget: int | None,
    ) -> int | None:
        retained_bytes = 0
        for receipt in candidates:
            retained, budget = self._retire_one(receipt, cutoff, now, protected_paths, pending_targets, stats, budget)
            retained_bytes += retained
        if self._metrics is not None:
            self._metrics.safe_set("seasonalweather_artifact_retention_retained_bytes", retained_bytes)
        return budget

    def _retire_one(
        self,
        receipt: Any,
        cutoff: dt.datetime,
        now: dt.datetime,
        protected_paths: set[str],
        pending_targets: set[str],
        stats: dict[str, int],
        budget: int | None,
    ) -> tuple[int, int | None]:
        """Evict one candidate; return (bytes retained, remaining budget)."""
        if self._copy_claims is not None and self._copy_claims.is_pending(receipt.job_id):
            stats["artifact_retention_blocked"] += 1
            return int(receipt.artifact_size_bytes), budget
        if receipt.target_key in pending_targets:
            stats["artifact_retention_blocked"] += 1
            return int(receipt.artifact_size_bytes), budget
        path = _confined(self._paths.active, receipt.target_key)
        if path is None:
            stats["artifact_retention_blocked"] += 1
            self._blocked("unsafe_target_key")
            return 0, budget
        if _path_key(path) in protected_paths:
            stats["artifact_retention_blocked"] += 1
            return int(receipt.artifact_size_bytes), budget
        metadata = _regular_file(path)
        if metadata is None:
            # Already gone (crash mid-pass): heal the receipt, do not count bytes.
            self._heal_missing(receipt, now, stats)
            return 0, budget
        if metadata.st_mtime > cutoff.timestamp():
            return metadata.st_size, budget
        if not self._revalidate(receipt, cutoff):
            stats["artifact_retention_blocked"] += 1
            return metadata.st_size, budget
        if _over_budget(budget, metadata.st_size):
            stats["artifact_retention_blocked"] += 1
            self._blocked("byte_budget_exceeded")
            return metadata.st_size, budget
        return self._evict(receipt, path, metadata, now, stats, budget)

    def _evict(
        self,
        receipt: Any,
        path: Path,
        metadata: os.stat_result,
        now: dt.datetime,
        stats: dict[str, int],
        budget: int | None,
    ) -> tuple[int, int | None]:
        # Cheap second line of defense: re-check the claim and the source
        # immediately before unlink, closing the check-to-delete window.
        if self._copy_claims is not None and self._copy_claims.is_pending(receipt.job_id):
            stats["artifact_retention_blocked"] += 1
            return metadata.st_size, budget
        if _regular_file(path) is None:
            self._heal_missing(receipt, now, stats)
            return 0, budget
        try:
            path.unlink()
        except OSError:
            log.exception("worker artifact retention: failed to delete %s", path)
            stats["artifact_retention_blocked"] += 1
            self._blocked("delete_failed")
            return metadata.st_size, budget
        stats["artifact_retention_deleted_files"] += 1
        stats["artifact_retention_deleted_bytes"] += metadata.st_size
        if self._retire(receipt, now, stats):
            stats["artifact_retention_retired"] += 1
        return 0, None if budget is None else budget - metadata.st_size

    def _heal_missing(self, receipt: Any, now: dt.datetime, stats: dict[str, int]) -> None:
        if self._retire(receipt, now, stats):
            stats["artifact_retention_retired"] += 1

    def _revalidate(self, receipt: Any, cutoff: dt.datetime) -> bool:
        try:
            current = self._repository.artifact_receipt(receipt.job_id, receipt.attempt_id)
            job = self._repository.get(receipt.job_id)
        except Exception:
            log.exception("worker artifact retention: revalidation failed for %s", receipt.job_id)
            return False
        if (
            current is None
            or current.disposition != "committed"
            or job is None
            or job.status is not JobStatus.SUCCEEDED
        ):
            return False
        return current.committed_at is not None and current.committed_at <= cutoff

    def _retire(self, receipt: Any, now: dt.datetime, stats: dict[str, int]) -> bool:
        try:
            self._repository.retire_artifact_receipt(receipt.job_id, receipt.attempt_id, at=now)
        except Exception:
            log.exception("worker artifact retention: failed to retire %s", receipt.job_id)
            stats["artifact_retention_blocked"] += 1
            self._blocked("retire_failed")
            return False
        return True

    def _reclaim_blobs(self, cutoff: dt.datetime, stats: dict[str, int], budget: int | None) -> int | None:
        live_digests = self._live_digests()
        if live_digests is None:
            return budget
        for path in self._bounded_walk(self._paths.blobs, self._scan_batch):
            if path.name in live_digests:
                continue
            budget = self._delete_stale(path, cutoff, stats, "artifact_retention_blobs_deleted", "blob", budget)
        return budget

    def _live_digests(self) -> set[str] | None:
        live_digests: set[str] = set()
        offset = 0
        try:
            while True:
                batch = self._repository.list_artifact_receipts(limit=self._scan_batch, offset=offset)
                for receipt in batch:
                    if receipt.disposition != "retired":
                        live_digests.add(receipt.artifact_digest.removeprefix("sha256:"))
                if len(batch) < self._scan_batch:
                    break
                offset += self._scan_batch
        except Exception:
            log.exception("worker artifact retention: live digest inventory failed; skipping blob reclaim")
            return None
        return live_digests

    def _sweep_staging(self, cutoff: dt.datetime, stats: dict[str, int], budget: int | None) -> int | None:
        try:
            in_flight = self._repository.list_jobs(
                statuses={JobStatus.PENDING, JobStatus.LEASED, JobStatus.RUNNING}, limit=1
            )
        except Exception:
            log.exception("worker artifact retention: in-flight inventory failed; skipping staging sweep")
            return budget
        if not in_flight:
            for path in self._bounded_walk(self._paths.staging, self._scan_batch):
                budget = self._delete_stale(
                    path, cutoff, stats, "artifact_retention_staging_deleted", "staging file", budget
                )
        return budget

    def _delete_stale(
        self,
        path: Path,
        cutoff: dt.datetime,
        stats: dict[str, int],
        counter: str,
        label: str,
        budget: int | None,
    ) -> int | None:
        metadata = _regular_file(path)
        if metadata is None or metadata.st_mtime > cutoff.timestamp():
            return budget
        if _over_budget(budget, metadata.st_size):
            stats["artifact_retention_blocked"] += 1
            self._blocked("byte_budget_exceeded")
            return budget
        try:
            path.unlink()
        except OSError:
            log.exception("worker artifact retention: failed to delete %s %s", label, path)
            stats["artifact_retention_blocked"] += 1
            self._blocked("delete_failed")
            return budget
        stats[counter] += 1
        return None if budget is None else budget - metadata.st_size

    def _bounded_walk(self, root: Path, budget: int) -> list[Path]:
        if not root.is_dir() or root.is_symlink():
            return []
        found: list[Path] = []
        stack = [root]
        while stack and len(found) < budget:
            found.extend(self._walk_dir(stack.pop(), budget - len(found), stack))
        return found

    def _walk_dir(self, current: Path, budget: int, stack: list[Path]) -> list[Path]:
        found: list[Path] = []
        try:
            entries = sorted(os.scandir(current), key=lambda entry: entry.name, reverse=True)
        except OSError:
            return found
        for entry in entries:
            if len(found) >= budget:
                break
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    found.append(Path(entry.path))
            except OSError:
                continue
        return found
