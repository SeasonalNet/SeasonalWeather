"""Bounded context propagation for logs and metrics-adjacent diagnostics."""

from __future__ import annotations

from collections.abc import Generator, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import final

from .schema import MAX_CORRELATION_FIELDS, MeasurementPolicyError, validate_correlation_value

_FIELDS: ContextVar[dict[str, str] | None] = ContextVar("seasonalweather_correlation", default=None)
_ALLOWED = frozenset(
    {
        "service",
        "role",
        "build_id",
        "build_identity",
        "instance_id",
        "worker_id",
        "swwp_session",
        "command_id",
        "job_id",
        "lease_id",
        "request_id",
        "trace_id",
        "span_id",
        "configuration_generation",
        "diagnostic_code",
    }
)


def _value(value: object) -> str:
    try:
        return validate_correlation_value(value)
    except MeasurementPolicyError as exc:
        raise ValueError(str(exc)) from exc


@final
@dataclass(frozen=True)
class CorrelationFields:
    """Immutable allowlisted correlation fields."""

    fields: tuple[tuple[str, str], ...] = ()

    def __getitem__(self, key: str) -> str:
        return dict(self.fields)[key]

    def __iter__(self) -> Iterator[str]:
        return (key for key, _ in self.fields)

    def __len__(self) -> int:
        return len(self.fields)

    def as_dict(self) -> dict[str, str]:
        return dict(self.fields)


def _normalize(fields: Mapping[str, object]) -> dict[str, str]:
    if len(fields) > MAX_CORRELATION_FIELDS:
        raise ValueError("correlation fields are bounded")
    normalized: dict[str, str] = {}
    for key, raw in fields.items():
        if key not in _ALLOWED:
            raise ValueError(f"unsupported correlation field: {key}")
        normalized[key] = _value(raw)
    return normalized


def current_correlation() -> CorrelationFields:
    return CorrelationFields(tuple(sorted((_FIELDS.get() or {}).items())))


def _merged_fields(fields: Mapping[str, object]) -> dict[str, str]:
    normalized = _normalize(fields)
    current = dict(_FIELDS.get() or {})
    current.update(normalized)
    if len(current) > MAX_CORRELATION_FIELDS:
        raise ValueError("correlation fields are bounded")
    return current


def set_correlation(**fields: object) -> CorrelationFields:
    """Set process/task-local defaults and return the resulting immutable view."""

    _ = _FIELDS.set(_merged_fields(fields))
    return current_correlation()


@contextmanager
def bind_correlation(**fields: object) -> Generator[CorrelationFields, None, None]:
    current = _merged_fields(fields)
    token: Token[dict[str, str] | None] = _FIELDS.set(current)
    try:
        yield current_correlation()
    finally:
        _FIELDS.reset(token)
