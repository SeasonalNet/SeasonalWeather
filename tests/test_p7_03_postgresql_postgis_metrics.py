from __future__ import annotations

import pytest

from seasonalweather.database.postgresql_metrics import PostgresMetricsCollector, timed_call
from seasonalweather.observability.metrics import create_default_metrics


class _Cursor:
    def __init__(self, rows=(), row=None) -> None:
        self._rows = tuple(rows)
        self._row = row

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._row


class _Connection:
    def __init__(self, *, statements_available: bool = True) -> None:
        self.statements_available = statements_available
        self.aborted = False
        self.rollbacks = 0

    def execute(self, operation: str, parameters=None):
        del parameters
        if self.aborted:
            raise RuntimeError("transaction is aborted")
        if "pg_stat_statements" in operation:
            if not self.statements_available:
                self.aborted = True
                raise RuntimeError("optional extension unavailable")
            return _Cursor(rows=(("geographic", 12, 240.0, 30, 4, 8, 8, 20),))
        if "pg_stat_user_tables" in operation:
            return _Cursor(row=(11, 7))
        if "pg_stat_database" in operation:
            return _Cursor(row=(15, 4096))
        if "pg_stat_activity" in operation:
            return _Cursor(row=(3, 100))
        if "pg_locks" in operation:
            return _Cursor(row=(2,))
        raise AssertionError(f"unexpected statement: {operation}")

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        self.aborted = False
        self.rollbacks += 1

    def close(self) -> None:
        pass


def test_p7_03_default_registry_declares_database_families() -> None:
    rendered = create_default_metrics().render()
    for name in (
        "seasonalweather_postgresql_query_duration_seconds",
        "seasonalweather_postgresql_query_calls",
        "seasonalweather_postgresql_sequential_scans",
        "seasonalweather_postgresql_index_scans",
        "seasonalweather_postgis_query_duration_seconds",
        "seasonalweather_postgresql_locks",
        "seasonalweather_postgresql_connections",
        "seasonalweather_postgresql_transaction_failures_total",
        "seasonalweather_postgresql_outbox_backlog_age_seconds",
        "seasonalweather_postgresql_materialized_view_refresh_seconds",
        "seasonalweather_postgresql_backup_restore_seconds",
    ):
        assert name in rendered


def test_p7_03_server_collection_is_bounded_and_does_not_export_sql() -> None:
    registry = create_default_metrics()
    collector = PostgresMetricsCollector(registry)

    assert collector.collect_server_stats(_Connection()) is True
    rendered = registry.render()

    assert 'query_class="geographic"' in rendered
    assert "SELECT" not in rendered
    assert "query ILIKE" not in rendered
    assert 'query_calls{query_class="geographic",rank="1"}' in rendered
    assert "seasonalweather_postgresql_database_size_bytes 4096" in rendered


def test_p7_03_missing_statement_extension_does_not_block_other_server_stats() -> None:
    registry = create_default_metrics()
    collector = PostgresMetricsCollector(registry)
    connection = _Connection(statements_available=False)

    assert collector.collect_server_stats(connection) is True
    rendered = registry.render()

    assert connection.rollbacks == 1
    assert "seasonalweather_postgresql_pg_stat_statements_available 0" in rendered
    assert "seasonalweather_postgresql_database_size_bytes 4096" in rendered


def test_p7_03_adapter_observations_are_bounded() -> None:
    registry = create_default_metrics()
    collector = PostgresMetricsCollector(registry)

    collector.observe_query("untrusted-workload", 0.25, rows_read=3, rows_written=2, spatial=True)
    collector.observe_transaction_failure("geographic", "timeout")
    collector.observe_outbox(pending=4, oldest_age_seconds=12.5, drained=2)
    collector.observe_materialized_view_refresh("untrusted-view", 0.5)
    collector.observe_backup_restore("restore", 1.25, success=False)
    collector.observe_backup_restore("untrusted-kind", 0.5)

    rendered = registry.render()
    assert 'workload="other"' in rendered
    assert 'operation="other"' in rendered
    assert 'failure_class="timeout"' in rendered
    assert "seasonalweather_postgresql_outbox_backlog 4" in rendered
    assert 'kind="restore",result="failure"' in rendered
    assert 'kind="other",result="success"' in rendered
    assert "seasonalweather_postgresql_outbox_backlog_age_seconds 12.5" in rendered

    collector.observe_outbox(pending=0, oldest_age_seconds=None)
    rendered = registry.render()
    assert "seasonalweather_postgresql_outbox_backlog 0" in rendered
    assert "seasonalweather_postgresql_outbox_backlog_age_seconds 0" in rendered
    assert "untrusted-workload" not in rendered
    assert "untrusted-view" not in rendered


def test_p7_03_timed_call_records_failure_without_hiding_it() -> None:
    registry = create_default_metrics()
    collector = PostgresMetricsCollector(registry)

    with pytest.raises(RuntimeError, match="boom"):
        _ = timed_call(collector, "archive", lambda: (_ for _ in ()).throw(RuntimeError("boom")))

    rendered = registry.render()
    assert 'result="failure",workload="archive"' in rendered
    assert 'failure_class="other",workload="archive"' in rendered
