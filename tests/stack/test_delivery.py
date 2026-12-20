"""What the receivers really got: the right alert at the right place, once, and a heartbeat that stops with the chain.

The case ids match docs/manual-test-cases.md.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from run_delivery import DOWN, VARIANTS, WRONG_ROUTE
from run_stack import HEALTHY, ROOT
from telemetrycheck.sensitive import DETECTORS

REPORTS = ROOT / "reports" / "delivery"
pytestmark = [
    pytest.mark.stack,
    pytest.mark.skipif(not (REPORTS / HEALTHY).exists(), reason="run `python scripts/run_delivery.py` first"),
]

TIMEOUT, OUTAGE, HEARTBEAT = "PaymentTimeout", "PaymentsUnavailable", "Watchdog"


def result(variant: str) -> dict[str, Any]:
    return json.loads((REPORTS / variant / "delivery.json").read_text(encoding="utf-8"))


def delivered(variant: str, receiver: str) -> list[str]:
    """The alerts a receiver accepted, in order."""
    return [
        alert["labels"]["alertname"]
        for message in result(variant)["messages"]
        if message["receiver"] == receiver and message["answer"] == 200
        for alert in message["alerts"]
    ]


def test_tc721_each_alert_reaches_its_receiver_exactly_once() -> None:
    """Two timeouts are one ticket: the alert is still firing, and nobody needs the same message twice."""
    assert delivered(HEALTHY, "pager") == [OUTAGE]
    assert delivered(HEALTHY, "tickets") == [TIMEOUT]


def test_tc722_a_refused_message_is_sent_again() -> None:
    answers = [m["answer"] for m in result(HEALTHY)["messages"] if m["receiver"] == "pager"]
    assert answers == [503, 200]


def test_tc723_a_typo_in_the_route_wakes_nobody_up() -> None:
    """The alert fires and is delivered, but to the wrong place. Checking Prometheus alone would show nothing."""
    assert delivered(WRONG_ROUTE, "pager") == []
    assert sorted(delivered(WRONG_ROUTE, "tickets")) == [TIMEOUT, OUTAGE]


def test_tc724_the_heartbeat_stops_when_alertmanager_is_down() -> None:
    assert result(DOWN)["messages"] == []
    for variant in (HEALTHY, WRONG_ROUTE):
        assert len(delivered(variant, "heartbeat")) >= 2
        assert set(delivered(variant, "heartbeat")) == {HEARTBEAT}


def test_tc725_prometheus_shows_the_same_alerts_in_every_variant() -> None:
    """So the differences above come from the delivery only."""
    for variant in VARIANTS:
        last = result(variant)["phases"][-1]["alerts"]
        assert {name for name, state in last.items() if state == "firing"} == {TIMEOUT, OUTAGE, HEARTBEAT}, variant


def test_tc726_a_message_says_what_happened_without_customer_data() -> None:
    for message in result(HEALTHY)["messages"]:
        for alert in message["alerts"]:
            assert alert["annotations"]["summary"]
            assert not [name for name, found in DETECTORS.items() if found(json.dumps(alert))]
