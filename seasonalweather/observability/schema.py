"""Measurement schema and cardinality policy for application telemetry.

This module is the contract shared by metric producers.  It deliberately
contains policy only; instrumentation remains owned by the subsystem emitting
an observation and retention remains owned by the metrics collector.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from seasonalweather.diagnostics.namespaces import NAMESPACES, NamespaceState

METRIC_NAME_PATTERN = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]{0,127}$")
METRIC_LABEL_PATTERN = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
DIAGNOSTIC_CODE_PATTERN = re.compile(r"^(?P<namespace>SW[A-Z]+)(?P<class>[0-8])[0-9]{3}$")
_SENSITIVE_TERM = re.compile(
    r"(?i)(?<![a-z0-9])"
    r"(?:password|secret|token|api[_-]?key|authorization|credential|raw|text|content|payload)"
    r"(?![a-z0-9])"
)

MAX_METRIC_LABELS = 8
MAX_METRIC_LABEL_VALUE = 128
MAX_HISTOGRAM_BUCKETS = 20
DEFAULT_MAX_SERIES = 256
DEFAULT_RETENTION_SECONDS = 7 * 24 * 60 * 60
DEFAULT_SAMPLE_RATE = 1.0
MAX_CORRELATION_FIELDS = 16
MAX_CORRELATION_VALUE = 128

ACTIVE_DIAGNOSTIC_NAMESPACES = frozenset(
    namespace.token for namespace in NAMESPACES if namespace.state is NamespaceState.ACTIVE
)
DIAGNOSTIC_CONDITION_CLASSES = frozenset(str(value) for value in range(9))
DIAGNOSTIC_LABELS = ("diagnostic_namespace", "diagnostic_class", "diagnostic_code")


class MeasurementPolicyError(ValueError):
    """Raised when a measurement violates the P7-01 contract."""


@dataclass(frozen=True)
class MeasurementSchema:
    """Static metadata for one metric family."""

    name: str
    kind: str
    labels: tuple[str, ...]
    buckets: tuple[float, ...] = ()
    max_series: int = DEFAULT_MAX_SERIES
    retention_seconds: int = DEFAULT_RETENTION_SECONDS
    sample_rate: float = DEFAULT_SAMPLE_RATE


def validate_metric_name(name: str) -> None:
    if not isinstance(name, str) or not METRIC_NAME_PATTERN.fullmatch(name) or _SENSITIVE_TERM.search(name):
        raise MeasurementPolicyError("metric names must be valid, bounded, and non-sensitive")


def validate_metric_labels(labels: Iterable[str]) -> tuple[str, ...]:
    if isinstance(labels, str):
        raise MeasurementPolicyError("metric labels must be unique and bounded")
    items = tuple(labels)
    _validate_label_types(items)
    normalized = tuple(sorted(items))
    _validate_label_shape(normalized)
    _validate_label_sensitivity(normalized)
    return normalized


def _validate_label_types(labels: tuple[object, ...]) -> None:
    if any(not isinstance(item, str) for item in labels):
        raise MeasurementPolicyError("metric labels must be unique and bounded")


def _validate_label_shape(labels: tuple[str, ...]) -> None:
    if len(labels) > MAX_METRIC_LABELS or len(labels) != len(set(labels)):
        raise MeasurementPolicyError("metric labels must be unique and bounded")
    if any(not METRIC_LABEL_PATTERN.fullmatch(item) for item in labels):
        raise MeasurementPolicyError("metric labels must be unique and bounded")


def _validate_label_sensitivity(labels: tuple[str, ...]) -> None:
    if any(item.startswith("__") for item in labels):
        raise MeasurementPolicyError("reserved metric labels are not permitted")
    if any(_SENSITIVE_TERM.search(item) for item in labels):
        raise MeasurementPolicyError("sensitive metric labels are not permitted")
    diagnostic_dimensions = set(labels).intersection(DIAGNOSTIC_LABELS)
    if diagnostic_dimensions and diagnostic_dimensions != set(DIAGNOSTIC_LABELS):
        raise MeasurementPolicyError("diagnostic metric labels must include all bounded dimensions")


def validate_metric_label_value(key: str, value: object) -> str:
    text = str(value)
    if not isinstance(key, str) or not text or len(text) > MAX_METRIC_LABEL_VALUE:
        raise MeasurementPolicyError("metric label values must be bounded, printable, and non-sensitive")
    if any(not char.isprintable() or char.isspace() for char in text):
        raise MeasurementPolicyError("metric label values must be bounded, printable, and non-sensitive")
    if _SENSITIVE_TERM.search(key) or (key != "route" and _SENSITIVE_TERM.search(text)):
        raise MeasurementPolicyError("metric label values must be bounded, printable, and non-sensitive")
    _validate_diagnostic_label_value(key, text)
    return text


def validate_correlation_value(value: object) -> str:
    """Validate bounded context without applying metric-label whitespace rules."""

    text = str(value).strip()
    if not text or len(text) > MAX_CORRELATION_VALUE or any(not char.isprintable() for char in text):
        raise MeasurementPolicyError("correlation values must be non-empty printable bounded text")
    if _SENSITIVE_TERM.search(text):
        raise MeasurementPolicyError("correlation values must be non-sensitive bounded text")
    return text


def _validate_diagnostic_label_value(key: str, text: str) -> None:
    if key == "diagnostic_namespace":
        if text not in ACTIVE_DIAGNOSTIC_NAMESPACES:
            raise MeasurementPolicyError("diagnostic namespace is not an active product namespace")
    elif key == "diagnostic_class":
        if text not in DIAGNOSTIC_CONDITION_CLASSES:
            raise MeasurementPolicyError("diagnostic condition class is not allocated")
    elif key == "diagnostic_code":
        match = DIAGNOSTIC_CODE_PATTERN.fullmatch(text)
        if match is None or match.group("namespace") not in ACTIVE_DIAGNOSTIC_NAMESPACES or text.endswith("000"):
            raise MeasurementPolicyError("diagnostic code is not a bounded active product code")


def validate_metric_schema(
    name: str,
    kind: str,
    labels: Iterable[str],
    *,
    buckets: Iterable[float] = (),
    max_series: int = DEFAULT_MAX_SERIES,
    retention_seconds: int = DEFAULT_RETENTION_SECONDS,
    sample_rate: float = DEFAULT_SAMPLE_RATE,
) -> MeasurementSchema:
    validate_metric_name(name)
    normalized_labels = validate_metric_labels(labels)
    _validate_metric_metadata(kind, max_series, retention_seconds, sample_rate)
    if kind == "histogram" and "le" in normalized_labels:
        raise MeasurementPolicyError("histogram label le is reserved for bucket boundaries")
    normalized_buckets = _validate_metric_buckets(kind, buckets)
    return MeasurementSchema(
        name=name,
        kind=kind,
        labels=normalized_labels,
        buckets=normalized_buckets,
        max_series=max_series,
        retention_seconds=retention_seconds,
        sample_rate=sample_rate,
    )


def _validate_metric_metadata(kind: str, max_series: int, retention_seconds: int, sample_rate: float) -> None:
    if not isinstance(kind, str) or kind not in {"counter", "gauge", "histogram"}:
        raise MeasurementPolicyError("metric kind is unsupported")
    _validate_positive_integer(max_series, "metric series cardinality must be a positive integer")
    _validate_positive_integer(retention_seconds, "metric retention must be positive integer seconds")
    _validate_sample_rate(sample_rate)


def _validate_positive_integer(value: object, message: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise MeasurementPolicyError(message)


def _validate_sample_rate(value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MeasurementPolicyError("metric sample rate must be between zero and one")
    if not math.isfinite(value) or not 0 < value <= 1:
        raise MeasurementPolicyError("metric sample rate must be between zero and one")


def _validate_metric_buckets(kind: str, buckets: Iterable[float]) -> tuple[float, ...]:
    if isinstance(buckets, (str, bytes)):
        raise MeasurementPolicyError("histogram buckets must be finite, positive, and bounded")
    items = tuple(buckets)
    _validate_bucket_types(items)
    normalized = tuple(sorted(set(float(item) for item in items)))
    if kind == "histogram":
        _validate_histogram_buckets(normalized)
    elif normalized:
        raise MeasurementPolicyError("only histograms may define buckets")
    return normalized


def _validate_bucket_types(buckets: tuple[object, ...]) -> None:
    if any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in buckets):
        raise MeasurementPolicyError("histogram buckets must be finite, positive, and bounded")


def _validate_histogram_buckets(buckets: tuple[float, ...]) -> None:
    if not buckets or len(buckets) > MAX_HISTOGRAM_BUCKETS:
        raise MeasurementPolicyError("histogram buckets must be finite, positive, and bounded")
    if any(not math.isfinite(item) or item <= 0 for item in buckets):
        raise MeasurementPolicyError("histogram buckets must be finite, positive, and bounded")


def validate_diagnostic_dimensions(namespace: str, condition_class: str, code: str) -> None:
    """Validate the bounded dimensions used by diagnostic metrics and dashboards."""

    if namespace not in ACTIVE_DIAGNOSTIC_NAMESPACES:
        raise MeasurementPolicyError("diagnostic namespace is not an active product namespace")
    if condition_class not in DIAGNOSTIC_CONDITION_CLASSES:
        raise MeasurementPolicyError("diagnostic condition class is not allocated")
    match = DIAGNOSTIC_CODE_PATTERN.fullmatch(code)
    if (
        match is None
        or code.endswith("000")
        or match.group("namespace") != namespace
        or match.group("class") != condition_class
    ):
        raise MeasurementPolicyError("diagnostic code does not match its bounded dimensions")


def diagnostic_labels(namespace: str, condition_class: str, code: str) -> Mapping[str, str]:
    validate_diagnostic_dimensions(namespace, condition_class, code)
    return MappingProxyType(
        {
            "diagnostic_namespace": namespace,
            "diagnostic_class": condition_class,
            "diagnostic_code": code,
        }
    )
