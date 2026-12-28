"""Bounded, archive-only recovery of a finite set of upstream resources."""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from .postgresql_archive import ArchiveOrigin, ArchiveRecord, ArchiveTable, PostgresArchiveRepository
from .product_identity import stable_id

log = logging.getLogger(__name__)
_ORIGIN = ArchiveOrigin.UPSTREAM_GAP_RECOVERY


@dataclass(frozen=True)
class RecoveryResource:
    key: str
    table: ArchiveTable
    fetch: Callable[[], Awaitable[dict[str, object]]]


def archive_snapshot(
    archive: PostgresArchiveRepository, resource: RecoveryResource, payload: dict[str, object]
) -> None:
    now = datetime.now(UTC)
    identity = stable_id("recovery", resource.table.value, resource.key, json.dumps(payload, sort_keys=True))
    checkpoint = ArchiveRecord(
        id=stable_id("recovery-checkpoint", str(identity)),
        table=ArchiveTable.BACKFILL_CHECKPOINTS,
        origin=_ORIGIN,
        recorded_at=now,
        payload={"resource": resource.key, "archive_id": str(identity)},
    )
    record = ArchiveRecord(id=identity, table=resource.table, origin=_ORIGIN, recorded_at=now, payload=payload)
    with archive.transaction() as connection:
        archive.insert_record(connection, record, replay=True)
        if resource.table is not ArchiveTable.BACKFILL_CHECKPOINTS:
            archive.insert_record(connection, checkpoint, replay=True)


async def recover_recent(archive: PostgresArchiveRepository, resources: Sequence[RecoveryResource]) -> None:
    """Attempt at most 32 resources, serially, with two attempts per resource."""
    for resource in resources[:32]:
        for attempt in range(2):
            await asyncio.sleep(0.5 * (attempt + 1))
            phase = "fetch"
            try:
                payload = await resource.fetch()
                phase = "archive"
                await asyncio.to_thread(archive_snapshot, archive, resource, payload)
                break
            except Exception as exc:
                if attempt:
                    detail = _safe_error_detail(exc)
                    log.warning(
                        "Recent archive recovery failed",
                        extra={
                            "resource_key": _bounded_log_value(resource.key, 128),
                            "archive_table": resource.table.value,
                            "attempt": attempt + 1,
                            "phase": phase,
                            "error_category": "upstream" if phase == "fetch" else "archive",
                            "error_detail": _bounded_log_value(detail, 128),
                        },
                    )


def _safe_error_detail(exc: Exception) -> str:
    names: list[str] = []
    status: int | None = None
    current: BaseException | None = exc
    for _ in range(3):
        if current is None:
            break
        names.append(type(current).__name__)
        response = getattr(current, "response", None)
        observed_status = getattr(response, "status_code", None)
        if isinstance(observed_status, int):
            status = observed_status
        current = current.__cause__
    detail = ">".join(names)
    return f"{detail}:http_status={status}" if status is not None else detail


def _bounded_log_value(value: str, limit: int) -> str:
    """Keep structured diagnostics bounded and free of control characters."""
    return "".join(character for character in value if character.isprintable())[:limit]
