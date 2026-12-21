"""The checkout service: validates an order, charges it through the payments service and saves every step."""

from __future__ import annotations

import os
import time
import uuid

import requests
from flask import Flask, request
from flask.typing import ResponseReturnValue
from opentelemetry.instrumentation.flask import FlaskInstrumentor
from opentelemetry.instrumentation.requests import RequestsInstrumentor

from shop import defects
from shop.cancellation import Cancellation
from shop.mailer_client import MailerClient
from shop.notifier import Notifier
from shop.order_queue import OrderQueue
from shop.order_store import OrderStore
from shop.recovery import Recovery
from shop.relay import Relay
from shop.signals import Order, name_client_span
from shop.telemetry import Telemetry

PRICE_CENTS = 1_250

# What the customer gets for each outcome
STATUS = {"paid": 201, "declined": 402, "rejected": 400, "payment_timeout": 504, "payment_unavailable": 502}


def create_app(
    telemetry: Telemetry | None = None,
    queue: OrderQueue | None = None,
    store: OrderStore | None = None,
    mailer: MailerClient | None = None,
) -> Flask:
    """Builds the service. Tests pass their own telemetry, queue, store and mailer; the container uses OTLP, Valkey
    and the mailer service.
    """
    telemetry = telemetry or Telemetry.otlp("checkout")
    queue = queue or OrderQueue.connect(os.environ.get("ORDER_QUEUE_URL", "redis://localhost:6379"))
    signals = defects.checkout_signals(os.environ.get("TELEMETRY_DEFECT", ""))(telemetry)
    store = store or OrderStore(os.environ.get("ORDER_STORE_PATH", "orders.db"))
    relay = Relay(store, queue, signals)
    mailer = mailer or MailerClient(os.environ.get("MAILER_URL", "http://localhost:8082"))
    payments_url = os.environ.get("PAYMENTS_URL", "http://localhost:8081")
    timeout = float(os.environ.get("PAYMENTS_TIMEOUT_SECONDS", "1"))

    app = Flask("checkout")

    FlaskInstrumentor().instrument_app(
        app, tracer_provider=telemetry.tracers, meter_provider=telemetry.meters, excluded_urls="health"
    )
    RequestsInstrumentor().instrument(
        tracer_provider=telemetry.tracers, meter_provider=telemetry.meters, request_hook=name_client_span
    )

    # After the instrumentation, because it calls the payments service at once
    recovery = Recovery(store, relay, signals, payments_url)
    # All places where an order can wait. If the queue is down, new orders stay in the outbox and the number grows
    signals.watch_waiting(lambda: len(recovery.orders) + store.unsent() + queue.waiting())
    cancellation = Cancellation(store, signals, payments_url)
    signals.watch_cancellations(lambda: len(store.cancellations()))
    notifier = Notifier(store, mailer, signals)
    signals.watch_emails(lambda: len(store.emails()))

    def shutdown() -> None:
        # Recovery and cancellation add emails, so the notifier stops last
        recovery.stop()
        cancellation.stop()
        relay.stop()
        notifier.stop()
        telemetry.shutdown()

    app.extensions |= {
        "shutdown": shutdown,
        "relay": relay,
        "recovery": recovery,
        "cancellation": cancellation,
        "notifier": notifier,
    }

    @app.get("/health")
    def health() -> ResponseReturnValue:
        return {"status": "up"}

    @app.post("/orders")
    def place_order() -> ResponseReturnValue:
        started = time.perf_counter()
        order = parse_order(request.get_json(silent=True))
        outcome = "rejected"
        if order:
            hand_over_address(order)
            trace = signals.trace_fields()
            store.save_open(order.id, order.amount_cents, trace)
            outcome, unclear = charge(order)
            store.finish(order.id, outcome, trace, cancel=unclear)
            relay.wake.set()
            cancellation.wake.set()
            notifier.wake.set()
        signals.finished(outcome, time.perf_counter() - started, order)
        return {"outcome": outcome, "order_id": order.id if order else None}, STATUS[outcome]

    def hand_over_address(order: Order) -> None:
        """Before anything is saved or charged: after a crash the address is needed, and the checkout keeps none."""
        try:
            mailer.remember(order.id, order.email)
        except requests.RequestException:
            # The HTTP span has recorded the error. Refusing the order would cost more than a missing email
            signals.contact_failed(order.id)

    def charge(order: Order) -> tuple[str, bool]:
        """The outcome, and whether it is unclear: then the card may be charged although the order failed."""
        with signals.charging(order) as span:
            body = {"order_id": order.id, "amount_cents": order.amount_cents, "card": order.card}
            try:
                response = requests.post(f"{payments_url}/payments", json=body, timeout=timeout)
            except requests.Timeout:
                signals.charge_failed(span, "timeout")
                return "payment_timeout", True
            except requests.ConnectionError:
                signals.charge_failed(span, "connection")
                return "payment_unavailable", True
            if response.status_code >= 500:
                signals.charge_failed(span, str(response.status_code))
                # 503 is a clear answer: nothing was charged. After any other error nobody knows
                return "payment_unavailable", response.status_code != 503
            return ("paid" if response.ok else "declined"), False

    return app


def parse_order(body: object) -> Order | None:
    """A valid order, or None when a field is missing or wrong."""
    if not isinstance(body, dict):
        return None
    quantity, email, card = body.get("quantity"), body.get("email"), body.get("card")
    # bool is an int in Python: without the type check, "quantity": true would order one item
    if type(quantity) is not int or not 1 <= quantity <= 10:
        return None
    if not isinstance(email, str) or "@" not in email or not isinstance(card, str) or not card.isdigit():
        return None
    return Order(uuid.uuid4().hex, quantity * PRICE_CENTS, email, card)
