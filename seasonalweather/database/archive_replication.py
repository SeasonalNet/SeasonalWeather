"""Optional controller task; no network I/O under a SQLite transaction."""

import asyncio
import json
import logging
import sqlite3
from datetime import UTC, datetime
from uuid import UUID

from ..config import AppConfig
from ..diagnostics.bindings import FOUNDATION_CODES
from .core import SeasonalDatabase
from .postgresql import postgres_failure_rule
from .postgresql_archive import ArchiveOrigin, ArchiveRecord, ArchiveTable, PostgresArchiveRepository
from .postgresql_metrics import PostgresMetricsCollector

log = logging.getLogger(__name__)
_BATCH_SIZE = 32


def _outbox_age_seconds(oldest: object) -> float | None:
    if oldest is None:
        return None
    try:
        recorded = datetime.fromisoformat(str(oldest))
        if recorded.tzinfo is None:
            recorded = recorded.replace(tzinfo=UTC)
        return max(0.0, (datetime.now(UTC) - recorded).total_seconds())
    except (OverflowError, TypeError, ValueError):
        return None


def _decode_payload(raw: str) -> dict[str, object]:
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise ValueError("Invalid archive outbox JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("Archive outbox payload must be an object")
    return payload


class ArchiveReplication:
    def __init__(
        self,
        db: SeasonalDatabase,
        archive: PostgresArchiveRepository,
        metrics: PostgresMetricsCollector | None = None,
    ) -> None:
        self.db = db
        self.archive = archive
        self.metrics = metrics
        self.retrying = False
        self.has_committed = False

    @classmethod
    def from_config(
        cls,
        db: SeasonalDatabase | None,
        cfg: AppConfig,
        metrics: PostgresMetricsCollector | None = None,
    ) -> "ArchiveReplication | None":
        if db is None or not db.archive_outbox_enabled:
            return None
        return cls(
            db,
            PostgresArchiveRepository(cfg.database.postgres, cfg.network.postgresql, metrics=metrics),
            metrics,
        )

    def backlog(self) -> dict[str, object]:
        with self.db.connect() as conn:
            count, oldest = conn.execute("SELECT COUNT(*), MIN(recorded_at) FROM archive_outbox").fetchone()
        self._observe_outbox(count, oldest)
        return {"outbox_pending": count, "outbox_oldest_at": oldest}

    def drain_batch(self) -> int:
        with self.db.connect() as conn:
            rows: list[sqlite3.Row] = conn.execute(
                "SELECT id, recorded_at, payload_json FROM archive_outbox ORDER BY sequence LIMIT ?",
                (_BATCH_SIZE,),
            ).fetchall()
        if not rows:
            return 0
        records = tuple(
            ArchiveRecord(
                table=ArchiveTable.ALERT_LIFECYCLE_VERSIONS,
                id=UUID(row["id"]),
                origin=ArchiveOrigin.LOCAL_OUTBOX_REPLAY,
                recorded_at=datetime.fromisoformat(row["recorded_at"]),
                payload=_decode_payload(row["payload_json"]),
            )
            for row in rows
        )
        self.archive.replay_many(records)
        with self.db.transaction() as conn:
            _ = conn.executemany("DELETE FROM archive_outbox WHERE id = ?", [(row["id"],) for row in rows])
        if self.metrics is not None:
            try:
                with self.db.connect() as conn:
                    pending, oldest = conn.execute("SELECT COUNT(*), MIN(recorded_at) FROM archive_outbox").fetchone()
                self._observe_outbox(pending, oldest, drained=len(rows))
            except Exception:
                log.debug("Archive outbox metrics could not be collected", exc_info=True)
        return len(rows)

    def _observe_outbox(self, pending: object, oldest: object, *, drained: int = 0) -> None:
        if self.metrics is None:
            return
        try:
            if not isinstance(pending, (bytes, float, int, str)):
                return
            self.metrics.observe_outbox(
                pending=int(pending), oldest_age_seconds=_outbox_age_seconds(oldest), drained=drained
            )
        except Exception:
            log.debug("Archive outbox metrics could not be recorded", exc_info=True)

    @staticmethod
    def _diagnose_retry(sink: object, exc: Exception) -> None:
        emit = getattr(sink, "emit", None)
        if callable(emit):
            try:
                _ = emit(
                    FOUNDATION_CODES[postgres_failure_rule(exc)],
                    component="postgresql-outbox",
                    message=f"Archive replication failed ({type(exc).__name__}).",
                    operational_effect="Local broadcasting continues; unacknowledged records remain queued.",
                    recovery_action="Inspect PostgreSQL archive health and outbox backlog; replay retries automatically.",
                )
            except Exception:
                log.debug("Archive replication diagnostic could not be emitted")

    async def run(self, *, diagnostic_sink: object = None) -> None:
        delay = 1.0
        while True:
            try:
                drained = await asyncio.to_thread(self.drain_batch)
            except Exception as exc:
                if not self.retrying:
                    log.warning("Archive replication retrying (%s)", type(exc).__name__)
                    self._diagnose_retry(diagnostic_sink, exc)
                self.retrying = True
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)
            else:
                if self.retrying:
                    log.info("Archive replication resumed")
                self.retrying = False
                self.has_committed |= drained > 0
                delay = 1.0
                await asyncio.sleep(0.05 if drained == _BATCH_SIZE else delay)
