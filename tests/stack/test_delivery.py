"""What the receivers really got: the right alert at the right place, once, and a heartbeat that stops with the chain.

The case ids match docs/manual-test-cases.md.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from run_delivery import DOWN, FROZEN, INCIDENTS, MAILER_FROZEN, QUEUE_DOWN, VARIANTS, WRONG_ROUTE
from run_stack import HEALTHY, ROOT
from telemetrycheck.model import Snapshot
from telemetrycheck.otlp import read_snapshot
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


@pytest.mark.parametrize("incident", INCIDENTS)
def test_tc727_an_incident_behind_the_checkout_is_noticed_although_customers_are_happy(incident: str) -> None:
    """The order was paid and answered as usual. Only the waiting order raises a ticket, and later its end."""
    assert result(incident)["order"]["status"] == 201
    assert tickets(incident) == [("ShippingBacklog", "firing"), ("ShippingBacklog", "resolved")]


@pytest.mark.parametrize("incident", INCIDENTS)
def test_tc728_an_order_keeps_its_trace_while_it_waits(incident: str) -> None:
    """The trace is saved with the order and travels in the message, so it survives both incidents."""
    run = result(incident)
    # The alert needs 30 s, so the order has waited at least that long
    assert run["waited_seconds"] > 30
    trace = [span for span in snapshot(incident).spans if span.trace_id == run["order"]["trace_id"]]
    (sent,) = [span for span in trace if span.name == "send paid-orders" and span.status != "ERROR"]
    processed = [span for span in trace if span.name == "process paid-orders"]
    assert [(span.name, span.parent_id) for span in processed] == [("process paid-orders", sent.span_id)]


def test_tc729_a_queue_outage_loses_no_order_and_ships_none_twice() -> None:
    """The queue was down, the checkout was restarted, and the message came twice."""
    captured = snapshot(QUEUE_DOWN)
    attempts = [span.status for span in captured.spans if span.name == "send paid-orders"]
    assert "ERROR" in attempts and attempts.count("UNSET") == 1
    assert sum(point.value for point in captured.metrics if point.name == "shop.shipments") == 1
    logs = [record.body for record in captured.logs if record.service == "shipping"]
    assert logs == ["order shipped", "order was already shipped"]


def test_tc732_a_refund_that_has_to_wait_is_noticed() -> None:
    """The customer saw the timeout. The tickets hear that the refund is overdue, and later that it is done."""
    assert result(FROZEN)["order"]["status"] == 504
    assert [state for name, state in tickets(FROZEN) if name == "RefundOverdue"] == ["firing", "resolved"]


def test_tc733_many_cancellations_refund_the_payment_once() -> None:
    """The card was charged although the order had failed. The cancellations sent meanwhile all reached payments."""
    captured = snapshot(FROZEN)
    trace = [span for span in captured.spans if span.trace_id == result(FROZEN)["order"]["trace_id"]]
    attempts = [span.status for span in trace if span.name == "checkout.cancel"]
    assert attempts.count("ERROR") > 1 and attempts.count("UNSET") == 1
    assert sum(span.name == "DELETE /payments/<order_id>" for span in trace) > 1
    assert sorted((record.service, record.body) for record in captured.logs) == [
        ("checkout", "order finished"),
        ("checkout", "payment cancelled"),
        ("mailer", "email sent"),
        ("payments", "payment finished"),
        ("payments", "payment refunded"),
    ]


def test_tc735_the_failure_email_waits_until_nothing_is_charged() -> None:
    """It says "you pay nothing". While the refund was overdue, the mailer had sent nothing; afterwards one email."""
    run = result(FROZEN)
    assert run["emails_during"] == {}
    assert list(run["emails"].values()) == ["failed"]


def test_tc736_an_email_that_has_to_wait_is_noticed_and_sent_once() -> None:
    """The mailer froze after it got the address. The order was paid and answered as usual, the email waited, the
    tickets heard about it and about its end, and the requests that piled up sent one email.
    """
    run = result(MAILER_FROZEN)
    assert run["order"]["status"] == 201
    assert [state for name, state in tickets(MAILER_FROZEN) if name == "EmailsWaiting"] == ["firing", "resolved"]
    assert list(run["emails"].values()) == ["confirmed"]
    captured = snapshot(MAILER_FROZEN)
    attempts = [span.status for span in captured.spans if span.name == "checkout.notify"]
    assert attempts.count("ERROR") > 1 and attempts.count("UNSET") == 1
    assert [record.body for record in captured.logs if record.body == "email sent"] == ["email sent"]
    assert sum(point.value for point in captured.metrics if point.name == "shop.emails") == 1


def tickets(incident: str) -> list[tuple[str, str]]:
    """Every alert the tickets got, with its status."""
    return [
        (alert["labels"]["alertname"], alert["status"])
        for message in result(incident)["messages"]
        if message["receiver"] == "tickets"
        for alert in message["alerts"]
    ]


def snapshot(incident: str) -> Snapshot:
    return read_snapshot(REPORTS / incident / "telemetry.jsonl")
