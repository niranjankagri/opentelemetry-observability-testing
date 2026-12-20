"""The payments service: a stand-in for a card processor. Test card numbers choose what happens."""

from __future__ import annotations

import os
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
        results[body["order_id"]] = "processing"
        with signals.authorizing(body["order_id"]) as span:
            outcome = authorize(body["card"])
            results[body["order_id"]] = outcome
            signals.finished(span, body["order_id"], outcome)
        return {"outcome": outcome}, STATUS[outcome]

    @app.get("/payments/<order_id>")
    def result(order_id: str) -> ResponseReturnValue:
        """For a checkout that did not get the answer. It charges nothing."""
        outcome = results.get(order_id)
        return {"outcome": outcome or "unknown"}, 200 if outcome else 404

    def authorize(card: str) -> str:
        if card == SLOW_CARD:
            time.sleep(slow_seconds)  # longer than the checkout service waits
        return {DECLINED_CARD: "declined", OUTAGE_CARD: "unavailable"}.get(card, "authorized")

    return app
