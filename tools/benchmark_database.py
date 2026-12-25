"""Portable database adapter workloads; no SQL or PostGIS functions are executed."""

from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from psycopg.types.json import Jsonb

from seasonalweather.config import OptionalServiceNetworkConfig, PostgresArchiveConfig
from seasonalweather.database.geographic import (
    GeographicDatasetRepository,
    GeographicFeature,
    GeographicFeatureQuery,
)
from seasonalweather.database.postgresql_archive import (
    ArchiveOrigin,
    ArchiveRecord,
    ArchiveTable,
    PostgresArchiveRepository,
)
from seasonalweather.database.postgresql_metrics import PostgresMetricsCollector
from seasonalweather.observability.metrics import MetricsRegistry

_CONFIG = PostgresArchiveConfig(schema="benchmark")
_NETWORK = OptionalServiceNetworkConfig(enabled=True, database="benchmark")
_RECORDED_AT = datetime(2026, 1, 1, tzinfo=UTC)
_IMPORT_ID = UUID(int=1)
_DATASET_ID = UUID(int=100)
_ROWS_PER_BATCH = 16
_GRID_SIDE = 8
_QUERY_LIMIT = 4


class _Connection:
    """One in-memory, recording connector/connection with scripted cursor rows."""

    def __init__(self, rows: tuple[tuple[object, ...], ...] = ()) -> None:
        self._rows: tuple[tuple[object, ...], ...] = rows
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.events: list[str] = []

    def connect(self, configuration: OptionalServiceNetworkConfig) -> "_Connection":
        if configuration != _NETWORK or self.events:
            raise RuntimeError("Unexpected database benchmark connection")
        self.events.append("connect")
        return self

    def execute(self, operation: str, parameters: Sequence[object] | None = None) -> "_Connection":
        self.events.append("execute")
        self.calls.append((operation, tuple(parameters or ())))
        return self

    def fetchall(self) -> tuple[tuple[object, ...], ...]:
        self.events.append("fetchall")
        return self._rows

    def commit(self) -> None:
        self.events.append("commit")

    def rollback(self) -> None:
        self.events.append("rollback")

    def close(self) -> None:
        self.events.append("close")


def _archive_fixture() -> tuple[ArchiveRecord, ...]:
    parent = ArchiveRecord(
        table=ArchiveTable.IMPORT_ORIGINS,
        id=_IMPORT_ID,
        origin=ArchiveOrigin.HISTORICAL_IMPORT,
        recorded_at=_RECORDED_AT,
        payload={"source": "synthetic-benchmark"},
    )
    deliveries = tuple(
        ArchiveRecord(
            table=ArchiveTable.SOURCE_DELIVERIES,
            id=UUID(int=index + 1),
            origin=ArchiveOrigin.HISTORICAL_IMPORT,
            recorded_at=_RECORDED_AT,
            import_id=_IMPORT_ID,
            payload={"sequence": index, "text": "x" * 256},
        )
        for index in range(1, _ROWS_PER_BATCH)
    )
    return (parent, *deliveries)


def _unwrap(value: object) -> object:
    return cast(object, value.obj) if isinstance(value, Jsonb) else value


def _validate_archive_insert(record: ArchiveRecord, call: tuple[str, tuple[object, ...]]) -> None:
    statement, values = call
    expected = (
        record.id,
        record.origin.value,
        record.recorded_at,
        record.payload,
        None,
        1,
        False,
    ) + (() if record.import_id is None else (record.import_id,))
    unwrapped = tuple(_unwrap(value) for value in values)
    if (
        not statement.startswith(f'INSERT INTO "{_CONFIG.schema}"."{record.table.value}" ')
        or statement.count("%s") != len(expected)
        or "ON CONFLICT" in statement
        or unwrapped != expected
        or not isinstance(values[3], Jsonb)
    ):
        raise RuntimeError("Unexpected database benchmark archive insert")


def _spatial_fixture() -> tuple[tuple[GeographicFeature, ...], ...]:
    return tuple(
        tuple(
            GeographicFeature(
                id=UUID(int=_DATASET_ID.int + 1 + y * _GRID_SIDE + x),
                source_feature_id=f"point-{y}-{x}",
                geometry_wkt=f"POINT ({-100 + x} {30 + y})",
                properties={"column": x, "row": y},
            )
            for x in range(_GRID_SIDE)
        )
        for y in range(_GRID_SIDE)
    )


def _validate_spatial_query(connection: _Connection, query: GeographicFeatureQuery) -> None:
    if connection.events != ["connect", "execute", "execute", "fetchall", "close"]:
        raise RuntimeError("Unexpected database benchmark geographic query lifecycle")
    search_path, select = connection.calls
    statement, params = select
    if (
        search_path
        != (
            "SELECT pg_catalog.set_config('search_path', %s, true)",
            (f'"{_CONFIG.schema}", public, pg_temp',),
        )
        or not statement.startswith("SELECT id, source_feature_id, ST_AsText(geometry), properties ")
        or "WHERE dataset_version_id = %s AND source_feature_id = ANY(%s)" not in statement
        or not statement.endswith("ORDER BY source_feature_id LIMIT %s")
        or params != (query.dataset_version_id, list(query.source_feature_ids), query.limit)
    ):
        raise RuntimeError("Unexpected database benchmark geographic query")


def database_operations(metrics: MetricsRegistry) -> dict[str, Callable[[int], Awaitable[None]]]:
    """Build deterministic per-iteration workloads using the real adapter metrics.

    Each archive iteration inserts a fixed 16-record batch in an isolated fake
    transaction. Each geographic iteration selects one row of an 8-by-8 WKT
    point grid by index modulo 8, requesting 8 IDs and receiving 4 scripted
    rows. No socket, driver transport, database planner/storage, spatial
    evaluation, or server stats are involved. The async wrappers do not need
    to await I/O; their connector is entirely in memory.
    """
    collector = PostgresMetricsCollector(metrics)
    archive = _archive_fixture()
    grid = _spatial_fixture()

    async def archive_writes(_index: int) -> None:
        connection = _Connection()
        PostgresArchiveRepository(_CONFIG, _NETWORK, connector=connection, metrics=collector).insert_many(archive)
        if connection.events != ["connect", *(["execute"] * len(archive)), "commit", "close"]:
            raise RuntimeError("Unexpected database benchmark archive transaction lifecycle")
        for record, call in zip(archive, connection.calls, strict=True):
            _validate_archive_insert(record, call)

    async def spatial_queries(index: int) -> None:
        features = grid[index % _GRID_SIDE]
        query = GeographicFeatureQuery(
            dataset_version_id=_DATASET_ID,
            source_feature_ids=tuple(feature.source_feature_id for feature in reversed(features)),
            limit=_QUERY_LIMIT,
        )
        expected = features[:_QUERY_LIMIT]
        rows = tuple((f.id, f.source_feature_id, f.geometry_wkt, dict(f.properties)) for f in expected)
        connection = _Connection(rows)
        repository = GeographicDatasetRepository(_CONFIG, _NETWORK, connector=connection, metrics=collector)
        if repository.query_features(query) != expected:
            raise RuntimeError("Unexpected database benchmark geographic features")
        _validate_spatial_query(connection, query)

    return {"archive_writes": archive_writes, "spatial_queries": spatial_queries}
