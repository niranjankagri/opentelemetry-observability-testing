"""The contract file: which signals each journey must produce, and what may never appear."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from telemetrycheck.model import Attributes, InputError
from telemetrycheck.sensitive import DETECTORS

CALLER = "caller"


@dataclass(frozen=True)
class SpanRule:
    """One span the journey must produce, with its direct parent."""

    service: str
    name: str
    kind: str
    parent: str
    status: str
    attributes: Attributes = field(default_factory=dict)

    @property
    def label(self) -> str:
        return f"{self.service}: {self.name}"


@dataclass(frozen=True)
class MetricIncrease:
    """This journey adds exactly one to the series with these attributes."""

    service: str
    name: str
    attributes: Attributes


@dataclass(frozen=True)
class LogRule:
    """One log record the journey must write, and the span it must be written in."""

    service: str
    body: str
    severity: str
    span: str
    attributes: Attributes = field(default_factory=dict)


@dataclass(frozen=True)
class Journey:
    """One user journey: the request, its expected answer and its expected signals."""

    name: str
    request: Mapping[str, object]
    expect_status: int
    span: tuple[SpanRule, ...]
    metric: tuple[MetricIncrease, ...]
    log: tuple[LogRule, ...]
    absent_services: tuple[str, ...] = ()
    # Also refuse spans that the contract does not name
    strict: bool = False


@dataclass(frozen=True)
class MetricRule:
    """The full definition of a metric: its unit and the only attributes it may have."""

    service: str
    name: str
    unit: str
    attributes: tuple[str, ...]


@dataclass(frozen=True)
class SensitiveRule:
    """Attribute names that are never allowed, and the detectors that search every value."""

    forbidden_keys: tuple[str, ...]
    detectors: tuple[str, ...]


@dataclass(frozen=True)
class Contract:
    """The whole contract file."""

    journeys: tuple[Journey, ...]
    metrics: tuple[MetricRule, ...]
    sensitive: SensitiveRule

    @classmethod
    def load(cls, path: Path) -> Contract:
        """Reads and validates the file. A misspelled field is an error, or a rule could be silently switched off."""
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            contract = cls(
                journeys=tuple(_journey(item) for item in data["journey"]),
                metrics=tuple(_build(MetricRule, item) for item in data["metric"]),
                sensitive=_build(SensitiveRule, data["sensitive"]),
            )
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise InputError(f"Invalid contract {path}: {error}") from error
        if problems := contract._problems():
            raise InputError(f"Invalid contract {path}: {'; '.join(problems)}")
        return contract

    def _problems(self) -> list[str]:
        """References inside the file that lead nowhere."""
        problems = []
        names = [journey.name for journey in self.journeys]
        if len(set(names)) != len(names):
            problems.append("journey names are not unique")
        if unknown := set(self.sensitive.detectors) - set(DETECTORS):
            problems.append(f"unknown detectors {sorted(unknown)}")
        defined = {(metric.service, metric.name) for metric in self.metrics}
        for journey in self.journeys:
            spans = {span.label for span in journey.span}
            references = ({span.parent for span in journey.span} - {CALLER}) | {log.span for log in journey.log}
            if missing := references - spans:
                problems.append(f"{journey.name}: no span rule for {sorted(missing)}")
            if undefined := {(m.service, m.name) for m in journey.metric} - defined:
                problems.append(f"{journey.name}: no [[metric]] definition for {sorted(undefined)}")
        return problems


def _journey(item: dict[str, Any]) -> Journey:
    signals = {
        "span": [_build(SpanRule, rule) for rule in item["span"]],
        "metric": [_build(MetricIncrease, rule) for rule in item["metric"]],
        "log": [_build(LogRule, rule) for rule in item["log"]],
    }
    return _build(Journey, item | signals)


def _build[T](kind: type[T], item: dict[str, Any]) -> T:
    """Creates a rule from a TOML table and refuses fields the rule does not have."""
    if unknown := set(item) - {f.name for f in fields(kind)}:  # type: ignore[arg-type]
        raise ValueError(f"unknown field {sorted(unknown)} in {kind.__name__}")
    return kind(**{key: tuple(value) if isinstance(value, list) else value for key, value in item.items()})
