"""What became of the order whose checkout was killed during the payment. Case ids as in docs/manual-test-cases.md."""

from __future__ import annotations

import json

import pytest

from run_stack import ROOT
from telemetrycheck.otlp import read_snapshot

REPORT = ROOT / "reports" / "crash"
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
