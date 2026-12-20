"""The gate on real runs: the healthy services pass, and every broken variant is blocked for its own reason only.

The case ids match docs/manual-test-cases.md.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from run_stack import HEALTHY, ROOT, VARIANTS, count_logs, count_spans, results
from telemetrycheck.cli import judge
from telemetrycheck.contract import Contract

REPORTS = ROOT / "reports"
pytestmark = [
    pytest.mark.stack,
    pytest.mark.skipif(not (REPORTS / HEALTHY).exists(), reason="run `python scripts/run_stack.py --all` first"),
]

# The exact rules each defect must break. More would mean a defect is not isolated, fewer that the gate missed it.
EXPECTED = {
    "lost-context": {"span-missing", "stray-trace", "log-missing"},
    "lost-queue-context": {"span-missing", "stray-trace", "log-missing"},
    "missing-metric": {"metric-total"},
    "swallowed-error": {"span-status", "span-attribute"},
    "leaked-data": {"sensitive-data"},
    "leaked-credentials": {"sensitive-data"},
    "uncorrelated-logs": {"log-uncorrelated"},
    "high-cardinality": {"metric-attribute"},
    "leftover-span": {"span-unexpected"},
}


@pytest.fixture(scope="module")
def backends() -> dict[str, Any]:
    """What Jaeger, Prometheus and Loki answered during the healthy run."""
    return json.loads((REPORTS / HEALTHY / "backends.json").read_text(encoding="utf-8"))


def test_tc701_healthy_services_meet_the_contract(contract: Contract) -> None:
    _, _, violations = judge(contract, REPORTS / HEALTHY)
    assert violations == []


@pytest.mark.parametrize("variant", EXPECTED)
def test_tc702_broken_telemetry_is_blocked_for_its_own_reason(contract: Contract, variant: str) -> None:
    _, _, violations = judge(contract, REPORTS / variant)
    assert {violation.rule for violation in violations} == EXPECTED[variant]


def test_tc719_an_extra_span_blocks_only_the_strict_journey(contract: Contract) -> None:
    """Four journeys have the leftover span. Only the strict one may not have it."""
    snapshot, _, violations = judge(contract, REPORTS / "leftover-span")
    assert sum(span.name == "debug: before payment" for span in snapshot.spans) == 4
    assert [v.where for v in violations] == [journey.name for journey in contract.journeys if journey.strict]


def test_tc703_every_variant_has_an_expectation() -> None:
    assert set(EXPECTED) == set(VARIANTS) - {HEALTHY}


def test_tc704_broken_telemetry_does_not_change_the_service(contract: Contract) -> None:
    """Functional tests alone would stay green on every variant: each journey still gets the right answer."""
    for variant in EXPECTED:
        _, runs, _ = judge(contract, REPORTS / variant)
        assert {run.name: run.status for run in runs} == {j.name: j.expect_status for j in contract.journeys}, variant


def test_tc705_jaeger_shows_each_journey_as_one_trace(contract: Contract, backends: dict[str, Any]) -> None:
    for journey in contract.journeys:
        answer = backends["traces"][journey.name]
        assert len(answer["data"]) == 1, journey.name
        assert count_spans(answer) == len(journey.span), journey.name


def test_tc706_loki_finds_the_logs_of_a_journey_by_trace_id(contract: Contract, backends: dict[str, Any]) -> None:
    for journey in contract.journeys:
        assert count_logs(backends["logs"][journey.name]) == len(journey.log), journey.name


def test_tc707_prometheus_counts_one_order_per_outcome(contract: Contract, backends: dict[str, Any]) -> None:
    counts = {r["metric"]["shop_order_outcome"]: r["value"][1] for r in results(backends["orders"])}
    assert counts == {outcome: "1" for outcome in order_outcomes(contract)}


def test_tc708_the_timeout_trace_shows_the_late_payment(contract: Contract) -> None:
    """The customer saw a timeout while the card was authorized. Only the trace connects the two."""
    snapshot, runs, _ = judge(contract, REPORTS / HEALTHY)
    run = next(run for run in runs if run.name == "payment timeout")
    trace = {span.label: span for span in snapshot.spans if span.trace_id == run.trace_id}
    assert trace["checkout: checkout.charge"].attributes["error.type"] == "timeout"
    assert trace["payments: payments.authorize"].attributes["shop.payment.outcome"] == "authorized"


def order_outcomes(contract: Contract) -> list[object]:
    return [
        metric.attributes["shop.order.outcome"]
        for journey in contract.journeys
        for metric in journey.metric
        if metric.name == "shop.orders"
    ]


def test_tc709_reports_do_not_repeat_leaked_values(contract: Contract) -> None:
    telemetry = (REPORTS / "leaked-data" / "telemetry.jsonl").read_text(encoding="utf-8")
    _, _, violations = judge(contract, REPORTS / "leaked-data")
    for journey in contract.journeys[:-1]:  # the last one is rejected before its data is used
        card, email = str(journey.request["card"]), str(journey.request["email"])
        assert card in telemetry and email in telemetry
        assert not any(card in v.message or email in v.message for v in violations)


def test_tc720_leaked_credentials_are_named_but_not_repeated(contract: Contract) -> None:
    telemetry = (REPORTS / "leaked-credentials" / "telemetry.jsonl").read_text(encoding="utf-8")
    _, _, violations = judge(contract, REPORTS / "leaked-credentials")
    # Five journeys, one log each
    assert {v.message for v in violations} == {"log: jwt in `session` (5x)", "log: api-key in `provider` (5x)"}
    for secret in re.findall(r"eyJ[\w.-]+|sk_test_\w+", telemetry):
        assert not any(secret in v.message for v in violations)


def test_case_ids_are_documented() -> None:
    """The manual test cases and the stack tests must list the same ids."""
    documented = set(re.findall(r"TC-(7\d\d)", (ROOT / "docs/manual-test-cases.md").read_text(encoding="utf-8")))
    tests = [path.read_text(encoding="utf-8") for path in Path(__file__).parent.glob("test_*.py")]
    automated = {case for text in tests for case in re.findall(r"def test_tc(\d{3})_", text)}
    assert documented == automated
