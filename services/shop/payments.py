"""The payments service: a stand-in for a card processor. Test card numbers choose what happens."""

from __future__ import annotations

import os
import threading
import time

from flask import Flask, request
from flask.typing import ResponseReturnValue
from opentelemetry.instrumentation.flask import FlaskInstrumentor

from shop.signals import PaymentSignals
from shop.telemetry import Telemetry

# Public test numbers (valid check digit, never real cards)
DECLINED_CARD = "4000000000000002"
SLOW_CARD = "4000000000000507"
OUTAGE_CARD = "4000000000000606"

STATUS = {"authorized": 200, "declined": 402, "unavailable": 503}


def create_app(telemetry: Telemetry | None = None) -> Flask:
    """Builds the service. Tests pass their own telemetry; the container uses OTLP."""
    telemetry = telemetry or Telemetry.otlp("payments")
    signals = PaymentSignals(telemetry)
    slow_seconds = float(os.environ.get("SLOW_PAYMENT_SECONDS", "3"))

    # By order. A real card processor keeps them for good
    results: dict[str, str] = {}
    cancelled: set[str] = set()
    # A payment can end in the moment in which it is cancelled. Exactly one of the two must refund it
    lock = threading.Lock()

    app = Flask("payments")
    app.extensions["shutdown"] = telemetry.shutdown
    FlaskInstrumentor().instrument_app(
        app, tracer_provider=telemetry.tracers, meter_provider=telemetry.meters, excluded_urls="health"
    )

    @app.get("/health")
    def health() -> ResponseReturnValue:
        return {"status": "up"}

    @app.post("/payments")
    def pay() -> ResponseReturnValue:
        body = request.get_json()
        order_id = body["order_id"]
        with lock:
            if order_id in cancelled:  # the cancellation was faster
                return {"outcome": "cancelled"}, 409
            results[order_id] = "processing"
        with signals.authorizing(order_id) as span:
            outcome = authorize(body["card"])
            with lock:
                results[order_id] = outcome
                refund = outcome == "authorized" and order_id in cancelled
            signals.finished(span, order_id, outcome)
            if refund:
                signals.refunded(order_id)
        return {"outcome": outcome}, STATUS[outcome]

    @app.get("/payments/<order_id>")
    def result(order_id: str) -> ResponseReturnValue:
        """For a checkout that did not get the answer. It charges nothing."""
        outcome = results.get(order_id)
        return {"outcome": outcome or "unknown"}, 200 if outcome else 404

    @app.delete("/payments/<order_id>")
    def cancel(order_id: str) -> ResponseReturnValue:
        """After this nobody pays for the order: a finished payment is refunded, a running one when it ends, and one
        that arrives later is refused. Safe to repeat.
        """
        with lock:
            refund = order_id not in cancelled and results.get(order_id) == "authorized"
            cancelled.add(order_id)
        if refund:
            signals.refunded(order_id)
        return {"outcome": "cancelled"}, 200

    def authorize(card: str) -> str:
        if card == SLOW_CARD:
            time.sleep(slow_seconds)  # longer than the checkout service waits
        return {DECLINED_CARD: "declined", OUTAGE_CARD: "unavailable"}.get(card, "authorized")

    return app
