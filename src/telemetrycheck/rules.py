"""The checks. Each one is a function that compares a run with the contract and yields violations.

A violation never repeats the sensitive value it found: the report itself is published in the CI log.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from fnmatch import fnmatch

from telemetrycheck.contract import CALLER, Contract, Journey, LogRule, SpanRule
from telemetrycheck.model import Attributes, InputError, JourneyRun, LogRecord, Snapshot, Span, Violation
from telemetrycheck.sensitive import DETECTORS

Runs = Sequence[JourneyRun]
Check = Callable[[Contract, Snapshot, Runs], Iterator[Violation]]


def check(contract: Contract, snapshot: Snapshot, runs: Runs) -> list[Violation]:
    """Runs every check. Refuses a run that skipped a journey, since its missing signals would go unnoticed."""
    expected, actual = sorted(j.name for j in contract.journeys), sorted(r.name for r in runs)
    if expected != actual:
        raise InputError(f"The run must contain every journey exactly once; expected {expected}, got {actual}")
    return [violation for rule in CHECKS for violation in rule(contract, snapshot, runs)]


def journey_status(contract: Contract, _: Snapshot, runs: Runs) -> Iterator[Violation]:
    """The feature itself: each journey got the HTTP status it should."""
    for journey, run in _pairs(contract, runs):
        if run.status != journey.expect_status:
            yield Violation("journey-status", journey.name, f"HTTP {run.status} instead of {journey.expect_status}")


def spans(contract: Contract, snapshot: Snapshot, runs: Runs) -> Iterator[Violation]:
    """Each expected span exists once, under the right parent, with the right kind, status and attributes."""
    for journey, run in _pairs(contract, runs):
        trace = [span for span in snapshot.spans if span.trace_id == run.trace_id]
        by_id = {span.span_id: span.label for span in trace} | {run.span_id: CALLER}
        for rule in journey.span:
            found = [span for span in trace if span.label == rule.label]
            if len(found) != 1:
                name = "span-duplicate" if found else "span-missing"
                yield Violation(name, journey.name, f"`{rule.label}`: expected one span, found {len(found)}")
                continue
            yield from _compare_span(journey, rule, found[0], by_id)
        for service in journey.absent_services:
            if any(span.service == service for span in trace):
                yield Violation("span-unexpected", journey.name, f"`{service}` must not take part in this journey")
        if journey.strict:
            named = {rule.label for rule in journey.span}
            # A service that must stay out is reported above, once
            extra = Counter(s.label for s in trace if s.label not in named and s.service not in journey.absent_services)
            for label, count in extra.items():
                yield Violation("span-unexpected", journey.name, f"`{label}`: not in the contract, found {count}")


def _compare_span(journey: Journey, rule: SpanRule, span: Span, by_id: dict[str, str]) -> Iterator[Violation]:
    parent = by_id.get(span.parent_id, "a span that was never exported" if span.parent_id else "nothing")
    for name, actual, expected in (
        ("parent", parent, rule.parent),
        ("kind", span.kind, rule.kind),
        ("status", span.status, rule.status),
    ):
        if actual != expected:
            message = f"`{rule.label}`: {name} is {actual}, expected {expected}"
            yield Violation(f"span-{name}", journey.name, message)
    for key, value in rule.attributes.items():
        if key not in span.attributes:
            yield Violation("span-attribute", journey.name, f"`{rule.label}`: `{key}` is missing")
        elif span.attributes[key] != value:
            yield Violation("span-attribute", journey.name, f"`{rule.label}`: `{key}` is not {value!r}")


def stray_traces(_: Contract, snapshot: Snapshot, runs: Runs) -> Iterator[Violation]:
    """Every span belongs to a journey. A service that starts its own trace has lost the caller's context."""
    known = {run.trace_id for run in runs}
    stray = Counter(span.service for span in snapshot.spans if span.trace_id not in known)
    for service, count in stray.items():
        yield Violation("stray-trace", service, f"{count} spans are in traces that no journey started")


def metric_totals(contract: Contract, snapshot: Snapshot, _: Runs) -> Iterator[Violation]:
    """Each series grew by exactly the number of journeys that should have added to it."""
    expected = Counter(
        (metric.service, metric.name, tuple(sorted(metric.attributes.items())))
        for journey in contract.journeys
        for metric in journey.metric
    )
    for (service, name, attributes), count in expected.items():
        total = sum(
            point.value
            for point in snapshot.metrics
            if (point.service, point.name) == (service, name) and _contains(point.attributes, dict(attributes))
        )
        if total != count:
            label = ", ".join(f"{key}={value}" for key, value in attributes)
            yield Violation("metric-total", service, f"`{name}` ({label}) is {total:g}, expected {count}")


def metric_definitions(contract: Contract, snapshot: Snapshot, _: Runs) -> Iterator[Violation]:
    """Each metric has its agreed unit and only its agreed attributes."""
    for rule in contract.metrics:
        points = [p for p in snapshot.metrics if (p.service, p.name) == (rule.service, rule.name)]
        for unit in sorted({point.unit for point in points} - {rule.unit}):
            yield Violation("metric-unit", rule.service, f"`{rule.name}` has the unit `{unit}`, expected `{rule.unit}`")
        for key in sorted({key for point in points for key in point.attributes} - set(rule.attributes)):
            yield Violation("metric-attribute", rule.service, f"`{rule.name}` has the undeclared attribute `{key}`")


def logs(contract: Contract, snapshot: Snapshot, runs: Runs) -> Iterator[Violation]:
    """Each expected log record exists once and points to the span it was written in."""
    for journey, run in _pairs(contract, runs):
        spans_by_id = {span.span_id: span.label for span in snapshot.spans if span.trace_id == run.trace_id}
        for rule in journey.log:
            alike = [record for record in snapshot.logs if _matches(record, rule)]
            found = [record for record in alike if record.trace_id == run.trace_id]
            label = f"`{rule.service}: {rule.body}`"
            if not found and any(not record.trace_id for record in alike):
                yield Violation("log-uncorrelated", journey.name, f"{label} was written without a trace id")
                continue
            if len(found) != 1:
                yield Violation("log-missing", journey.name, f"{label}: expected one in the trace, found {len(found)}")
                continue
            record, span = found[0], spans_by_id.get(found[0].span_id, "a span that was never exported")
            if span != rule.span:
                yield Violation("log-span", journey.name, f"{label} belongs to {span}, expected {rule.span}")
            if record.severity != rule.severity:
                message = f"{label} has severity {record.severity}, expected {rule.severity}"
                yield Violation("log-severity", journey.name, message)


def sensitive_data(contract: Contract, snapshot: Snapshot, _: Runs) -> Iterator[Violation]:
    """No forbidden attribute name and no value that looks like personal data or a credential, in any signal."""
    found: Counter[tuple[str, str]] = Counter()
    for service, place, key, value in _values(snapshot):
        if any(fnmatch(key.lower(), pattern) for pattern in contract.sensitive.forbidden_keys):
            found[service, f"{place}: the attribute `{key}` is forbidden"] += 1
        for name in contract.sensitive.detectors:
            if DETECTORS[name](value):
                found[service, f"{place}: {name} in {f'`{key}`' if key else 'the text'}"] += 1
    for (service, message), count in found.items():
        yield Violation("sensitive-data", service, f"{message} ({count}x)")


def _values(snapshot: Snapshot) -> Iterator[tuple[str, str, str, str]]:
    """Every text in the telemetry as (service, place, attribute name, value)."""

    def flat(service: str, place: str, attributes: Attributes) -> Iterator[tuple[str, str, str, str]]:
        for key, value in attributes.items():
            yield service, place, key, str(value)

    for service, attributes in snapshot.resources.items():
        yield from flat(service, "resource", attributes)
    for span in snapshot.spans:
        place = f"span `{span.name}`"
        yield span.service, place, "", f"{span.name} {span.status_message}"
        yield from flat(span.service, place, span.attributes)
        for name, attributes in span.events:
            yield span.service, f"{place} event", "", name
            yield from flat(span.service, f"{place} event", attributes)
    for point in snapshot.metrics:
        yield from flat(point.service, f"metric `{point.name}`", point.attributes)
    for record in snapshot.logs:
        yield record.service, "log", "", record.body
        yield from flat(record.service, "log", record.attributes)


def _pairs(contract: Contract, runs: Runs) -> Iterator[tuple[Journey, JourneyRun]]:
    by_name = {run.name: run for run in runs}
    return ((journey, by_name[journey.name]) for journey in contract.journeys)


def _matches(record: LogRecord, rule: LogRule) -> bool:
    return (record.service, record.body) == (rule.service, rule.body) and _contains(record.attributes, rule.attributes)


def _contains(actual: Attributes, expected: Attributes) -> bool:
    return all(actual.get(key) == value for key, value in expected.items())


CHECKS: tuple[Check, ...] = (
    journey_status,
    spans,
    stray_traces,
    metric_totals,
    metric_definitions,
    logs,
    sensitive_data,
)
