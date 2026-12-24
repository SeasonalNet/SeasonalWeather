"""Bounded PostgreSQL/PostGIS measurements owned by database adapters.

The collector deliberately exports operation classes and bounded ranks instead of
SQL text, parameters, UUIDs, or database error details.  It is safe to attach to
optional PostgreSQL paths: collection failures are fail-closed and never change
archive or broadcast behavior.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from typing import Protocol, cast

from ..observability.metrics import MetricsRegistry
from .postgresql import PostgresConnection

_QUERY_CLASSES = frozenset({"archive", "geographic", "migration", "other"})
_WORKLOADS = frozenset({"archive", "geographic", "migration", "other"})
_BACKUP_KINDS = frozenset({"backup", "restore", "other"})


class _MetricCursor(Protocol):
    def fetchall(self) -> Sequence[Sequence[object]]: ...

    def fetchone(self) -> tuple[object, ...] | None: ...


class PostgresMetricsCollector:
    """Record bounded adapter measurements and optional server statistics."""

    def __init__(self, metrics: MetricsRegistry) -> None:
        self.metrics: MetricsRegistry = metrics

    def observe_query(
        self,
        workload: str,
        duration_seconds: float,
        *,
        rows_read: int = 0,
        rows_written: int = 0,
        spatial: bool = False,
        success: bool = True,
    ) -> None:
        workload = workload if workload in _WORKLOADS else "other"
        labels = {"workload": workload}
        _ = self.metrics.safe_observe(
            "seasonalweather_postgresql_query_duration_seconds", duration_seconds, labels=labels
        )
        if rows_read:
            _ = self.metrics.safe_inc("seasonalweather_postgresql_rows_read_total", rows_read, labels=labels)
        if rows_written:
            _ = self.metrics.safe_inc("seasonalweather_postgresql_rows_written_total", rows_written, labels=labels)
        _ = self.metrics.safe_inc(
            "seasonalweather_postgresql_queries_total",
            labels={**labels, "result": "success" if success else "failure"},
        )
        if spatial:
            _ = self.metrics.safe_observe(
                "seasonalweather_postgis_query_duration_seconds", duration_seconds, labels={"operation": workload}
            )

    def observe_transaction_failure(self, workload: str, failure_class: str) -> None:
        _ = self.metrics.safe_inc(
            "seasonalweather_postgresql_transaction_failures_total",
            labels={
                "workload": workload if workload in _WORKLOADS else "other",
                "failure_class": failure_class
                if failure_class in {"conflict", "timeout", "connection", "other"}
                else "other",
            },
        )

    def observe_outbox(self, *, pending: int, oldest_age_seconds: float | None, drained: int = 0) -> None:
        pending = max(0, pending)
        _ = self.metrics.safe_set("seasonalweather_postgresql_outbox_backlog", pending)
        if oldest_age_seconds is not None or pending == 0:
            _ = self.metrics.safe_set(
                "seasonalweather_postgresql_outbox_backlog_age_seconds",
                0.0 if oldest_age_seconds is None else max(0.0, oldest_age_seconds),
            )
        if drained:
            _ = self.metrics.safe_inc("seasonalweather_postgresql_outbox_drained_total", drained)

    def observe_materialized_view_refresh(self, view_class: str, duration_seconds: float) -> None:
        _ = self.metrics.safe_observe(
            "seasonalweather_postgresql_materialized_view_refresh_seconds",
            duration_seconds,
            labels={"view": view_class if view_class in {"archive", "geographic", "other"} else "other"},
        )

    def observe_backup_restore(self, kind: str, duration_seconds: float, *, success: bool = True) -> None:
        _ = self.metrics.safe_observe(
            "seasonalweather_postgresql_backup_restore_seconds",
            duration_seconds,
            labels={
                "kind": kind if kind in _BACKUP_KINDS else "other",
                "result": "success" if success else "failure",
            },
        )

    def collect_server_stats(self, connection: PostgresConnection) -> bool:
        """Collect bounded cumulative PostgreSQL/PostGIS statistics.

        `pg_stat_statements` is optional at runtime.  A missing extension or
        insufficient privilege only makes this scrape unavailable; it never
        affects the database operation being observed.
        """

        statements_collected = self._attempt(connection, self._collect_statements)
        collected = statements_collected
        for handler in (
            self._collect_table_stats,
            self._collect_database_stats,
            self._collect_connection_stats,
            self._collect_lock_stats,
        ):
            collected |= self._attempt(connection, handler)
        _ = self.metrics.safe_set(
            "seasonalweather_postgresql_pg_stat_statements_available", 1.0 if statements_collected else 0.0
        )
        return collected

    def _attempt(self, connection: PostgresConnection, handler: Callable[[PostgresConnection], None]) -> bool:
        try:
            handler(connection)
        except Exception:
            # Server-stat collection uses a dedicated telemetry connection. A
            # missing optional view aborts psycopg's current transaction, so
            # clear that read-only transaction before trying the next view.
            with suppress(Exception):
                connection.rollback()
            return False
        return True

    def _collect_statements(self, connection: PostgresConnection) -> None:
        cursor = cast(
            _MetricCursor,
            connection.execute(
                """
                SELECT CASE
                         WHEN query ILIKE '%geographic_%' OR query ILIKE '%st_%' THEN 'geographic'
                         WHEN query ILIKE '%archive_%' THEN 'archive'
                         WHEN query ILIKE '%migration%' THEN 'migration'
                         ELSE 'other'
                       END AS query_class,
                       sum(calls), sum(total_exec_time), sum(rows),
                       sum(shared_blks_read), sum(shared_blks_hit)
                FROM pg_stat_statements
                GROUP BY 1
                ORDER BY sum(total_exec_time) DESC
                LIMIT 4
                """,
                (),
            ),
        )
        rows = cursor.fetchall()
        for rank, row in enumerate(rows, start=1):
            if rank > 4:
                break
            query_class = str(row[0]) if row and str(row[0]) in _QUERY_CLASSES else "other"
            labels = {"rank": str(rank), "query_class": query_class}
            _ = self.metrics.safe_set("seasonalweather_postgresql_query_calls", _number(row[1]), labels=labels)
            _ = self.metrics.safe_set(
                "seasonalweather_postgresql_query_time_seconds", _number(row[2]) / 1000.0, labels=labels
            )
            _ = self.metrics.safe_set("seasonalweather_postgresql_query_rows", _number(row[3]), labels=labels)
            _ = self.metrics.safe_set("seasonalweather_postgresql_shared_blocks_read", _number(row[4]), labels=labels)
            _ = self.metrics.safe_set("seasonalweather_postgresql_shared_blocks_hit", _number(row[5]), labels=labels)

    def _collect_table_stats(self, connection: PostgresConnection) -> None:
        cursor = cast(
            _MetricCursor,
            connection.execute(
                """
                SELECT COALESCE(sum(seq_scan), 0), COALESCE(sum(idx_scan), 0)
                FROM pg_stat_user_tables
                """,
                (),
            ),
        )
        row = cursor.fetchone()
        if not row:
            return
        labels = {"rank": "1", "query_class": "other"}
        _ = self.metrics.safe_set("seasonalweather_postgresql_sequential_scans", _number(row[0]), labels=labels)
        _ = self.metrics.safe_set("seasonalweather_postgresql_index_scans", _number(row[1]), labels=labels)

    def _collect_database_stats(self, connection: PostgresConnection) -> None:
        cursor = cast(
            _MetricCursor,
            connection.execute(
                """
                SELECT COALESCE(sum(tup_inserted + tup_updated + tup_deleted), 0),
                       pg_database_size(current_database())
                FROM pg_stat_database
                WHERE datname = current_database()
                """,
                (),
            ),
        )
        row = cursor.fetchone()
        if not row:
            return
        _ = self.metrics.safe_set("seasonalweather_postgresql_write_rate", _number(row[0]))
        _ = self.metrics.safe_set("seasonalweather_postgresql_database_size_bytes", _number(row[1]))

    def _collect_connection_stats(self, connection: PostgresConnection) -> None:
        cursor = cast(
            _MetricCursor,
            connection.execute(
                """
                SELECT count(*)::bigint, current_setting('max_connections')::bigint
                FROM pg_stat_activity
                """,
                (),
            ),
        )
        row = cursor.fetchone()
        if not row:
            return
        _ = self.metrics.safe_set("seasonalweather_postgresql_connections", _number(row[0]))
        _ = self.metrics.safe_set("seasonalweather_postgresql_connection_limit", _number(row[1]))

    def _collect_lock_stats(self, connection: PostgresConnection) -> None:
        cursor = cast(
            _MetricCursor,
            connection.execute("SELECT count(*)::bigint FROM pg_locks WHERE NOT granted", ()),
        )
        row = cursor.fetchone()
        if not row:
            return
        _ = self.metrics.safe_set("seasonalweather_postgresql_locks", _number(row[0]))

    @staticmethod
    def ensure_pg_stat_statements(connection: PostgresConnection) -> bool:
        """Explicitly install the optional extension when an operator permits it."""
        try:
            connection.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
            connection.commit()
        except Exception:
            with suppress(Exception):
                connection.rollback()
            return False
        return True


def classify_postgres_failure(exception: BaseException) -> str:
    """Map structured SQLSTATE classes to bounded operational categories."""
    state = getattr(exception, "sqlstate", None)
    if not isinstance(state, str):
        return "other"
    if state.startswith("08") or state == "53300":
        return "connection"
    if state.startswith("40"):
        return "conflict"
    if state in {"55P03", "57014"}:
        return "timeout"
    return "other"


def _number(value: object) -> float:
    try:
        number = float(cast(str | int | float, value))
    except (TypeError, ValueError):
        return 0.0
    return number if number >= 0 else 0.0


def timed_call(
    collector: PostgresMetricsCollector,
    workload: str,
    callback: Callable[[], object],
    *,
    spatial: bool = False,
) -> object:
    """Run an adapter callback while preserving its exception and return value."""
    started = time.perf_counter()
    try:
        result = callback()
    except Exception as exc:
        collector.observe_query(workload, time.perf_counter() - started, spatial=spatial, success=False)
        collector.observe_transaction_failure(workload, classify_postgres_failure(exc))
        raise
    collector.observe_query(workload, time.perf_counter() - started, spatial=spatial)
    return result
