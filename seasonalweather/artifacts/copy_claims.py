"""In-memory pending -> complete claims for controller artifact copies.

A claim is registered by the controller before it polls a succeeded job,
and completed only after the WAV has been copied to the destination. Retention
treats a pending claim as authoritative: it must not evict the source while
a copy is in flight. Claims are process-local by design — the controller and
housekeeping run in the same process, and a restart abandons the in-flight
request anyway, leaving the retention grace window to cover recovery.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CopyClaim:
    job_id: str
    destination: Path


class CopyClaimRegistry:
    """Thread-safe pending copy claims keyed by job id."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[str, CopyClaim] = {}

    def begin(self, job_id: str, destination: Path) -> None:
        with self._lock:
            self._pending[job_id] = CopyClaim(job_id=job_id, destination=Path(destination))

    def complete(self, job_id: str) -> None:
        with self._lock:
            self._pending.pop(job_id, None)

    def pending(self) -> dict[str, CopyClaim]:
        with self._lock:
            return dict(self._pending)

    def is_pending(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._pending

    def destination_for(self, job_id: str) -> Path | None:
        with self._lock:
            claim = self._pending.get(job_id)
        return claim.destination if claim is not None else None
