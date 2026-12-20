"""The telemetry of one run, independent of the format it was stored in."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

Attributes = Mapping[str, object]


class InputError(Exception):
    """The gate cannot judge: a file is missing, empty or malformed. Never treated as a pass."""


@dataclass(frozen=True)
class Span:
    """One step of a trace."""

    service: str
    name: str
    trace_id: str
    span_id: str
    parent_id: str
    kind: str
    status: str
    attributes: Attributes = field(default_factory=dict)
    status_message: str = ""
    # (event name, attributes), for example a recorded exception
    events: tuple[tuple[str, Attributes], ...] = ()

    @property
    def label(self) -> str:
        """How the contract and the report name a span."""
        return f"{self.service}: {self.name}"


@dataclass(frozen=True)
class MetricPoint:
    """The last value of one time series. For a histogram, the value is the number of recordings."""

    service: str
    name: str
    unit: str
    attributes: Attributes
    value: float


@dataclass(frozen=True)
class LogRecord:
    """One log record with the span it was written in (empty ids when it has none)."""

    service: str
    body: str
    severity: str
    trace_id: str
    span_id: str
    attributes: Attributes = field(default_factory=dict)


@dataclass(frozen=True)
class Snapshot:
    """Everything the services sent during a run."""

    spans: tuple[Span, ...] = ()
    metrics: tuple[MetricPoint, ...] = ()
    logs: tuple[LogRecord, ...] = ()
    # Resource attributes by service: they travel with every signal, so they are searched for sensitive data too
    resources: Mapping[str, Attributes] = field(default_factory=dict)


@dataclass(frozen=True)
class JourneyRun:
    """One journey as it was run: the trace the caller started and the HTTP status it got back."""

    name: str
    trace_id: str
    span_id: str
    status: int


@dataclass(frozen=True)
class Violation:
    """One difference between the contract and the telemetry."""

    rule: str
    where: str
    message: str
