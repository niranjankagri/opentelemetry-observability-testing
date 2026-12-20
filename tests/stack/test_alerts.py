"""The alert rules on real runs: quiet in normal traffic, firing on each failure, and silent where the metric is broken.

The case ids match docs/manual-test-cases.md.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from run_alerts import HEARTBEAT, PHASES, VARIANTS
from run_stack import HEALTHY, ROOT
from telemetrycheck.contract import Contract

REPORTS = ROOT / "reports" / "alerts"
pytestmark = [
    pytest.mark.stack,
    pytest.mark.skipif(not (REPORTS / HEALTHY).exists(), reason="run `python scripts/run_alerts.py` first"),
]

TIMEOUT, OUTAGE, NOT_COUNTED = "PaymentTimeout", "PaymentsUnavailable", "OrdersNotCounted"


def phases(variant: str) -> list[dict[str, Any]]:
    return json.loads((REPORTS / variant / "alerts.json").read_text(encoding="utf-8"))


def firing(variant: str) -> dict[str, set[str]]:
    """Phase name -> the alerts that fired. An alert stays on for five minutes, so later phases still show it.

    The heartbeat must fire in every phase. It is checked here and left out of the result.
    """
    found = {p["phase"]: {name for name, state in p["alerts"].items() if state == "firing"} for p in phases(variant)}
    assert all(HEARTBEAT in names for names in found.values())
    return {phase: names - {HEARTBEAT} for phase, names in found.items()}


def test_tc710_each_failure_raises_its_alert_and_normal_traffic_none() -> None:
    assert firing(HEALTHY) == {
        "normal traffic": set(),
        "first timeout": {TIMEOUT},
        "outage": {TIMEOUT, OUTAGE},
        "second timeout": {TIMEOUT, OUTAGE},
    }


def test_tc711_a_missing_metric_silences_the_alerts_but_raises_the_guard() -> None:
    assert firing("missing-metric") == {
        "normal traffic": set(),
        "first timeout": {NOT_COUNTED},
        "outage": {NOT_COUNTED},
        "second timeout": {NOT_COUNTED},
    }


def test_tc712_a_counter_without_a_zero_hides_the_first_failure_of_each_kind() -> None:
    """`increase` sees no step when a series appears with the value 1. Only the second timeout is noticed."""
    assert firing("late-counter") == {
        "normal traffic": set(),
        "first timeout": set(),
        "outage": set(),
        "second timeout": {TIMEOUT},
    }


def test_coarse_buckets_do_not_change_the_alerts() -> None:
    """The alerts look at counts, so this defect is left for the dashboard test."""
    assert firing("coarse-buckets") == firing(HEALTHY)


def test_tc713_customers_see_the_same_errors_in_every_variant(contract: Contract) -> None:
    """The silent alerts are not explained by fewer failures."""
    expected = {journey.name: journey.expect_status for journey in contract.journeys}
    for variant in VARIANTS:
        statuses = [p["statuses"] for p in phases(variant)]
        assert statuses == [{name: expected[name] for name in names} for names in PHASES.values()], variant
