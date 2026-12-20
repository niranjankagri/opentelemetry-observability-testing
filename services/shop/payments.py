"""The payments service: a stand-in for a card processor. Test card numbers choose what happens."""

from __future__ import annotations

import os
import time

from flask import Flask, request
from flask.typing import ResponseReturnValue
from opentelemetry.instrumentation.flask import FlaskInstrumentor

from shop.payment_store import PaymentStore
from shop.signals import PaymentSignals
from shop.telemetry import Telemetry

# Public test numbers (valid check digit, never real cards)
DECLINED_CARD = "4000000000000002"
SLOW_CARD = "4000000000000507"
OUTAGE_CARD = "4000000000000606"

STATUS = {"authorized": 200, "declined": 402, "unavailable": 503}


def create_app(telemetry: Telemetry | None = None, store: PaymentStore | None = None) -> Flask:
    """Builds the service. Tests pass their own telemetry and store; the container uses OTLP and a file."""
    telemetry = telemetry or Telemetry.otlp("payments")
    signals = PaymentSignals(telemetry)
    store = store or PaymentStore(os.environ.get("PAYMENT_STORE_PATH", "payments.db"))
    slow_seconds = float(os.environ.get("SLOW_PAYMENT_SECONDS", "3"))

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
        if not store.start(order_id):
            return {"outcome": "refused"}, 409
        with signals.authorizing(order_id) as span:
            outcome = authorize(body["card"])
            refunded = store.finish(order_id, outcome)
            signals.finished(span, order_id, outcome)
            if refunded:
                signals.refunded(order_id)
        return {"outcome": outcome}, STATUS[outcome]

    @app.get("/payments/<order_id>")
    def result(order_id: str) -> ResponseReturnValue:
        """For a checkout that did not get the answer. It charges nothing."""
        outcome = store.outcome(order_id)
        return {"outcome": outcome or "unknown"}, 200 if outcome else 404

    @app.delete("/payments/<order_id>")
    def cancel(order_id: str) -> ResponseReturnValue:
        """After this nobody pays for the order: a finished payment is refunded, a running one when it ends, and one
        that arrives later is refused. Safe to repeat.
        """
        if store.cancel(order_id):
            signals.refunded(order_id)
        return {"outcome": "cancelled"}, 200

    def authorize(card: str) -> str:
        if card == SLOW_CARD:
            time.sleep(slow_seconds)  # longer than the checkout service waits
        return {DECLINED_CARD: "declined", OUTAGE_CARD: "unavailable"}.get(card, "authorized")

    return app
