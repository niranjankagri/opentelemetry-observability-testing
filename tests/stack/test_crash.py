"""What became of the order after a crash at the worst moment, of the checkout or of shipping. Case ids as in
docs/manual-test-cases.md.
"""

from __future__ import annotations

import json

import pytest

from run_stack import ROOT
from telemetrycheck.otlp import read_snapshot

REPORT = ROOT / "reports" / "crash"
SHIPPING_REPORT = ROOT / "reports" / "crash-shipping"
pytestmark = [
    pytest.mark.stack,
    pytest.mark.skipif(not (REPORT / "crash.json").exists(), reason="run `python scripts/run_crash.py` first"),
]


def test_tc730_a_crash_during_the_payment_loses_no_order() -> None:
    """The customer has paid and got no answer. The order is found, paid once and shipped once."""
    result = json.loads((REPORT / "crash.json").read_text(encoding="utf-8"))
    assert (result["during_payment"], result["afterwards"]) == ("open", "paid")
    logs = [(record.service, record.body) for record in read_snapshot(REPORT / "telemetry.jsonl").logs]
    assert sorted(logs) == [
        ("checkout", "order recovered"),
        ("mailer", "email sent"),
        ("payments", "payment finished"),
        ("shipping", "order shipped"),
    ]


def test_tc731_the_trace_connects_the_order_before_and_after_the_crash() -> None:
    """The killed process could not send its own spans. The trace id was saved with the order, so the rest fits."""
    trace_id = json.loads((REPORT / "crash.json").read_text(encoding="utf-8"))["trace_id"]
    spans = [span for span in read_snapshot(REPORT / "telemetry.jsonl").spans if span.trace_id == trace_id]
    names = [(span.service, span.name) for span in spans]
    assert names.count(("payments", "payments.authorize")) == 1
    assert names.count(("shipping", "process paid-orders")) == 1
    # The first answer was "processing", so there was more than one attempt
    assert names.count(("checkout", "checkout.recover")) > 1
    assert ("checkout", "POST /orders") not in names


def test_tc734_the_customer_of_a_crashed_order_gets_one_email_and_the_address_is_forgotten() -> None:
    """The HTTP answer was lost with the process. The email is the only answer the customer gets, and the address it
    needed never touched the checkout's database: the mailer had it from the start of the order, and deletes it now.
    """
    result = json.loads((REPORT / "crash.json").read_text(encoding="utf-8"))
    assert list(result["emails"].values()) == ["confirmed"]
    assert result["addresses_left"] == 0
    spans = [span for span in read_snapshot(REPORT / "telemetry.jsonl").spans if span.trace_id == result["trace_id"]]
    by_id = {span.span_id: span for span in spans}
    (sent,) = [span for span in spans if span.name == "mailer.send"]
    notify = by_id[by_id[by_id[sent.parent_id].parent_id].parent_id]
    # Asked for by the restarted checkout, in the trace of the order
    assert (notify.name, by_id[notify.parent_id].name) == ("checkout.notify", "checkout.recover")


def test_tc737_a_crash_of_shipping_after_the_parcel_ships_the_order_once() -> None:
    """Shipping was killed after the carrier created the parcel and before the message was confirmed. The message came
    again, and the carrier recognised the order: one parcel, counted once, in the trace of the order.
    """
    result = json.loads((SHIPPING_REPORT / "crash.json").read_text(encoding="utf-8"))
    assert result["status"] == 201
    assert len(result["parcels"]) == 1
    captured = read_snapshot(SHIPPING_REPORT / "telemetry.jsonl")
    assert sum(point.value for point in captured.metrics if point.name == "shop.shipments") == 1
    # The killed process wrote nothing; only the restarted one did, and it found the parcel
    assert [record.body for record in captured.logs if record.service == "shipping"] == ["order was already shipped"]
    trace = [span for span in captured.spans if span.trace_id == result["trace_id"]]
    answers = sorted(span.attributes["http.response.status_code"] for span in trace if span.service == "carrier")
    assert answers == [200, 201]
