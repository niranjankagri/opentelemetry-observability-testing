"""Reads the Collector's file exporter output: one OTLP JSON object per line, holding traces, metrics or logs."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from telemetrycheck.model import Attributes, InputError, LogRecord, MetricPoint, Snapshot, Span

KINDS = {1: "INTERNAL", 2: "SERVER", 3: "CLIENT", 4: "PRODUCER", 5: "CONSUMER"}
STATUSES = {0: "UNSET", 1: "OK", 2: "ERROR"}
CUMULATIVE = 2


def read_snapshot(path: Path) -> Snapshot:
    """Parses a whole capture. An unreadable or empty one is an error, because "no data" must never pass the gate."""
    try:
        lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError) as error:
        raise InputError(f"Cannot read telemetry from {path}: {error}") from error
    if not lines:
        raise InputError(f"{path} contains no telemetry")

    reader = _Reader()
    try:
        for line in lines:
            reader.read(line)
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise InputError(f"{path} is not OTLP JSON: {error!r}") from error
    return reader.snapshot()


class _Reader:
    """Collects records line by line. Metrics arrive repeatedly, so only the newest point of each series is kept."""

    def __init__(self) -> None:
        self.spans: list[Span] = []
        self.logs: list[LogRecord] = []
        self.series: dict[tuple[str, ...], tuple[int, MetricPoint]] = {}
        self.resources: dict[str, Attributes] = {}

    def snapshot(self) -> Snapshot:
        points = tuple(point for _, point in self.series.values())
        return Snapshot(tuple(self.spans), points, tuple(self.logs), self.resources)

    def read(self, line: dict[str, Any]) -> None:
        for service, _, span in self._records(line, "resourceSpans", "scopeSpans", "spans"):
            self.spans.append(_span(service, span))
        for service, _, record in self._records(line, "resourceLogs", "scopeLogs", "logRecords"):
            self.logs.append(_log(service, record))
        for service, instance, metric in self._records(line, "resourceMetrics", "scopeMetrics", "metrics"):
            self._metric(service, instance, metric)

    def _records(
        self, line: dict[str, Any], resources: str, scopes: str, records: str
    ) -> Iterator[tuple[str, str, dict[str, Any]]]:
        """Walks resource -> scope -> record, the nesting all three signals share."""
        for resource in line.get(resources, []):
            attributes = _attributes(resource["resource"])
            service = str(attributes.get("service.name", "unknown"))
            self.resources[service] = attributes
            for scope in resource.get(scopes, []):
                for record in scope.get(records, []):
                    yield service, str(attributes.get("service.instance.id", "")), record

    def _metric(self, service: str, instance: str, metric: dict[str, Any]) -> None:
        for kind in ("sum", "histogram", "gauge"):
            data = metric.get(kind)
            if data is None:
                continue
            if kind != "gauge" and data.get("aggregationTemporality") != CUMULATIVE:
                raise ValueError(f"metric {metric['name']} is not cumulative; totals would be wrong")
            for point in data.get("dataPoints", []):
                attributes = _attributes(point)
                # OTLP JSON writes 64-bit integers as strings
                value = float(point.get("count", point.get("asInt", point.get("asDouble", 0))))
                key = (service, instance, metric["name"], json.dumps(attributes, sort_keys=True, default=str))
                time = int(point["timeUnixNano"])
                if key not in self.series or time >= self.series[key][0]:
                    latest = MetricPoint(service, metric["name"], metric.get("unit", ""), attributes, value)
                    self.series[key] = (time, latest)


def _span(service: str, span: dict[str, Any]) -> Span:
    status = span.get("status", {})
    return Span(
        service=service,
        name=span["name"],
        trace_id=span["traceId"],
        span_id=span["spanId"],
        parent_id=span.get("parentSpanId", ""),
        kind=KINDS.get(span.get("kind", 0), "UNSPECIFIED"),
        status=STATUSES[status.get("code", 0)],
        attributes=_attributes(span),
        status_message=status.get("message", ""),
        events=tuple((event.get("name", ""), _attributes(event)) for event in span.get("events", [])),
    )


def _log(service: str, record: dict[str, Any]) -> LogRecord:
    return LogRecord(
        service=service,
        body=str(_value(record.get("body", {}))),
        severity=record.get("severityText", ""),
        trace_id=record.get("traceId", ""),
        span_id=record.get("spanId", ""),
        attributes=_attributes(record),
    )


def _attributes(holder: dict[str, Any]) -> Attributes:
    return {item["key"]: _value(item.get("value", {})) for item in holder.get("attributes", [])}


def _value(value: dict[str, Any]) -> object:
    """An OTLP AnyValue as a Python value."""
    if "intValue" in value:
        return int(value["intValue"])
    if "arrayValue" in value:
        return [_value(item) for item in value["arrayValue"].get("values", [])]
    if "kvlistValue" in value:
        return {item["key"]: _value(item.get("value", {})) for item in value["kvlistValue"].get("values", [])}
    return next(iter(value.values()), "")
