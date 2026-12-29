from types import SimpleNamespace

from seasonalweather.broadcast.service_runtime import _postgresql_archive_is_available
from seasonalweather.database.postgresql import PostgresPreflightState


def test_archive_replication_requires_available_postgresql_preflight() -> None:
    assert _postgresql_archive_is_available(
        SimpleNamespace(result=SimpleNamespace(state=PostgresPreflightState.AVAILABLE))
    )
    assert not _postgresql_archive_is_available(
        SimpleNamespace(result=SimpleNamespace(state=PostgresPreflightState.UNAVAILABLE))
    )
    assert not _postgresql_archive_is_available(None)
