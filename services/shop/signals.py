"""Every custom signal the two services emit, in one place.

The services call these methods and contain no telemetry code of their own. The deliberately broken variants in
defects.py override single methods, so the business code is identical in every variant.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

from opentelemetry.trace import Span, Status, StatusCode

from shop.telemetry import Telemetry

ORDER_ID = "shop.order.id"
ORDER_OUTCOME = "shop.order.outcome"
PAYMENT_OUTCOME = "shop.payment.outcome"
# How an order and a payment can end
OUTCOMES = ("paid", "declined", "rejected", "payment_timeout", "payment_unavailable")
PAYMENT_OUTCOMES = ("authorized", "declined", "unavailable")


@dataclass(frozen=True)
class Order:
    """A validated order. It holds personal data (email, card), which must never reach the telemetry."""

    id: str
    amount_cents: int
    email: str
    card: str


class CheckoutSignals:
    """Spans, metrics and logs of the checkout service."""

    # Upper limits in seconds, the same as for HTTP requests. The default limits are made for milliseconds: there every
    # order below 5 s looks the same, and a dashboard shows almost 5 s for all of them
    duration_limits: Sequence[float] | None = (
        *(0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75),
        *(1.0, 2.5, 5.0, 7.5, 10.0),
    )

    def __init__(self, telemetry: Telemetry) -> None:
        self.tracer = telemetry.tracers.get_tracer("shop.checkout")
        meter = telemetry.meters.get_meter("shop.checkout")
        self.orders = meter.create_counter("shop.orders", unit="{order}", description="Orders by final outcome")
        self.duration = meter.create_histogram(
            "shop.checkout.duration",
            unit="s",
            description="Time to finish an order",
            explicit_bucket_boundaries_advisory=self.duration_limits,
        )
        self.logger = telemetry.logger()
        self.start_counting()

    def start_counting(self) -> None:
        """Reports every outcome as 0 first. An alert on the increase cannot see a series that begins with 1."""
        for outcome in OUTCOMES:
            self.orders.add(0, {ORDER_OUTCOME: outcome})

    @contextmanager
    def charging(self, order: Order) -> Iterator[Span]:
        """The span around the payment call."""
        with self.tracer.start_as_current_span("checkout.charge", attributes={ORDER_ID: order.id}) as span:
            yield span

    def charge_failed(self, span: Span, error: str) -> None:
        """Marks the payment call as failed, with the reason as the standard error.type attribute."""
        span.set_attribute("error.type", error)
        span.set_status(Status(StatusCode.ERROR, error))

    def finished(self, outcome: str, seconds: float, order: Order | None) -> None:
        """Counts the order and logs its outcome. `order` is None when the request was rejected as invalid."""
        self.count(outcome, seconds, order)
        failed = outcome.startswith("payment_")
        level = logging.ERROR if failed else logging.INFO if outcome == "paid" else logging.WARNING
        self.log(level, outcome, order)

    def count(self, outcome: str, seconds: float, order: Order | None) -> None:
        self.orders.add(1, {ORDER_OUTCOME: outcome})
        self.duration.record(seconds, {ORDER_OUTCOME: outcome})

    def log(self, level: int, outcome: str, order: Order | None) -> None:
        self.logger.log(
            level, "order finished", extra={ORDER_OUTCOME: outcome, **({ORDER_ID: order.id} if order else {})}
        )


class PaymentSignals:
    """Spans, metrics and logs of the payments service."""

    def __init__(self, telemetry: Telemetry) -> None:
        self.tracer = telemetry.tracers.get_tracer("shop.payments")
        meter = telemetry.meters.get_meter("shop.payments")
        self.payments = meter.create_counter("shop.payments", unit="{payment}", description="Payments by outcome")
        for outcome in PAYMENT_OUTCOMES:
            self.payments.add(0, {PAYMENT_OUTCOME: outcome})
        self.logger = telemetry.logger()

    @contextmanager
    def authorizing(self, order_id: str) -> Iterator[Span]:
        """The span around the authorization."""
        with self.tracer.start_as_current_span("payments.authorize", attributes={ORDER_ID: order_id}) as span:
            yield span

    def finished(self, span: Span, order_id: str, outcome: str) -> None:
        """Records the outcome on the span, the counter and the log. Only an outage is an error; a decline is not."""
        span.set_attribute(PAYMENT_OUTCOME, outcome)
        if outcome == "unavailable":
            span.set_status(Status(StatusCode.ERROR, outcome))
        self.payments.add(1, {PAYMENT_OUTCOME: outcome})
        level = logging.ERROR if outcome == "unavailable" else logging.INFO
        self.logger.log(level, "payment finished", extra={ORDER_ID: order_id, PAYMENT_OUTCOME: outcome})
