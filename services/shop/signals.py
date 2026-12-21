"""Every custom signal the services emit, in one place.

The services call these methods and contain no telemetry code of their own. The deliberately broken variants in
defects.py override single methods, so the business code is identical in every variant.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

from opentelemetry import propagate
from opentelemetry.metrics import CallbackOptions, Observation
from opentelemetry.trace import Span, SpanKind, Status, StatusCode
from requests import PreparedRequest

from shop.telemetry import Telemetry

ORDER_ID = "shop.order.id"
ORDER_OUTCOME = "shop.order.outcome"
PAYMENT_OUTCOME = "shop.payment.outcome"
NOTIFICATION_KIND = "shop.notification.kind"
# The messaging conventions of OpenTelemetry
QUEUE = {"messaging.system": "valkey", "messaging.destination.name": "paid-orders"}
# How an order and a payment can end
OUTCOMES = ("paid", "declined", "rejected", "payment_timeout", "payment_unavailable")
PAYMENT_OUTCOMES = ("authorized", "declined", "unavailable")
# The one email of an order: "confirmed" when it is paid, "failed" when it is not and costs nothing
EMAIL_KINDS = ("confirmed", "failed")
# An order id in a URL path
_ORDER_ID_IN_PATH = re.compile(r"/[0-9a-f]{32}(?=/|$)")


def name_client_span(span: Span, sent: PreparedRequest) -> None:
    """Names an outgoing call "{method} {url.template}", as the HTTP conventions recommend when the template is known.
    The library names it after the method alone, and two calls named "POST" cannot be told apart in a trace.
    """
    path = (sent.path_url or "/").split("?")[0]
    template = _ORDER_ID_IN_PATH.sub("/{order_id}", path)
    span.update_name(f"{sent.method} {template}")
    span.set_attribute("url.template", template)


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
        # Not part of shop.orders: that is compared with the answered requests, and these got no answer
        self.orders_recovered = meter.create_counter(
            "shop.orders.recovered", unit="{order}", description="Orders finished after a crash, by outcome"
        )
        self.meter = meter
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

    @contextmanager
    def recovering(self, order_id: str, trace: dict[str, str]) -> Iterator[Span]:
        """The span around one question about an interrupted payment, in the trace that was saved with the order."""
        with self.tracer.start_as_current_span(
            "checkout.recover", propagate.extract(trace), attributes={ORDER_ID: order_id}
        ) as span:
            yield span

    def recovered(self, order_id: str, outcome: str) -> None:
        self.orders_recovered.add(1, {ORDER_OUTCOME: outcome})
        # A warning also when it was paid: the customer got no answer and may order again
        self.logger.warning("order recovered", extra={ORDER_ID: order_id, ORDER_OUTCOME: outcome})

    @contextmanager
    def cancelling(self, order_id: str, trace: dict[str, str]) -> Iterator[Span]:
        """The span around one request to cancel a payment, in the trace of the failed order."""
        with self.tracer.start_as_current_span(
            "checkout.cancel", propagate.extract(trace), attributes={ORDER_ID: order_id}
        ) as span:
            yield span

    def cancelled(self, order_id: str) -> None:
        self.logger.info("payment cancelled", extra={ORDER_ID: order_id})

    def contact_failed(self, order_id: str) -> None:
        """The order goes on: the customer still gets the answer to the request, only no email afterwards."""
        self.logger.warning("address not handed to the mailer", extra={ORDER_ID: order_id})

    @contextmanager
    def notifying(self, order_id: str, kind: str, trace: dict[str, str]) -> Iterator[Span]:
        """The span around one request for the email of an order, in the trace that was saved with it."""
        with self.tracer.start_as_current_span(
            "checkout.notify", propagate.extract(trace), attributes={ORDER_ID: order_id, NOTIFICATION_KIND: kind}
        ) as span:
            yield span

    def undeliverable(self, order_id: str) -> None:
        self.logger.warning("email not possible, the mailer has no address", extra={ORDER_ID: order_id})

    @contextmanager
    def sending(self, message: dict[str, str]) -> Iterator[dict[str, str]]:
        """The span around one attempt to send a message of the outbox. It continues the trace that was saved with the
        order, because the request is over by now. Yields the fields that carry the trace on to shipping.
        """
        attributes = {**QUEUE, "messaging.operation.type": "send", ORDER_ID: message["order_id"]}
        with self.tracer.start_as_current_span(
            "send paid-orders", propagate.extract(message), SpanKind.PRODUCER, attributes
        ):
            yield self.trace_fields()

    def trace_fields(self) -> dict[str, str]:
        """HTTP libraries add the traceparent header by themselves. A row or a message only gets what we put into it."""
        fields: dict[str, str] = {}
        propagate.inject(fields)
        return fields

    def watch_waiting(self, waiting: Callable[[], int]) -> None:
        """Reports the waiting orders from this side, because a shipping service that is down cannot report anything."""
        self.watch("shop.shipping.waiting", "Orders that are paid, or perhaps paid, and not shipped yet", waiting)

    def watch_cancellations(self, waiting: Callable[[], int]) -> None:
        self.watch("shop.cancellations.waiting", "Failed orders whose payment is not cancelled yet", waiting)

    def watch_emails(self, waiting: Callable[[], int]) -> None:
        self.watch("shop.emails.waiting", "Finished orders whose customer has no email yet", waiting)

    def watch(self, name: str, description: str, value: Callable[[], int]) -> None:
        """A number that is read at every export."""

        def observe(_: CallbackOptions) -> Iterable[Observation]:
            return [Observation(value())]

        self.meter.create_observable_gauge(name, [observe], unit="{order}", description=description)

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
        self.refunds = meter.create_counter("shop.refunds", unit="{refund}", description="Payments given back")
        self.refunds.add(0)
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

    def refunded(self, order_id: str) -> None:
        self.refunds.add(1)
        self.logger.info("payment refunded", extra={ORDER_ID: order_id})


class MailerSignals:
    """Spans, metrics and logs of the mailer service. The address is never part of them."""

    def __init__(self, telemetry: Telemetry) -> None:
        self.tracer = telemetry.tracers.get_tracer("shop.mailer")
        meter = telemetry.meters.get_meter("shop.mailer")
        self.emails = meter.create_counter("shop.emails", unit="{email}", description="Emails sent, by kind")
        for kind in EMAIL_KINDS:
            self.emails.add(0, {NOTIFICATION_KIND: kind})
        self.logger = telemetry.logger()

    @contextmanager
    def sending(self, order_id: str, kind: str) -> Iterator[Span]:
        with self.tracer.start_as_current_span(
            "mailer.send", attributes={ORDER_ID: order_id, NOTIFICATION_KIND: kind}
        ) as span:
            yield span

    def sent(self, order_id: str, kind: str) -> None:
        self.emails.add(1, {NOTIFICATION_KIND: kind})
        self.logger.info("email sent", extra={ORDER_ID: order_id, NOTIFICATION_KIND: kind})

    def repeated(self, order_id: str) -> None:
        self.logger.info("email was already sent", extra={ORDER_ID: order_id})


class ShippingSignals:
    """Spans and logs of the shipping service. The shipments are counted by the carrier, which creates them."""

    def __init__(self, telemetry: Telemetry) -> None:
        self.tracer = telemetry.tracers.get_tracer("shop.shipping")
        self.logger = telemetry.logger()

    @contextmanager
    def processing(self, message: dict[str, str]) -> Iterator[Span]:
        """The span around one message. It continues the trace of the order, however long the message has waited."""
        attributes = {**QUEUE, "messaging.operation.type": "process", ORDER_ID: message["order_id"]}
        with self.tracer.start_as_current_span(
            "process paid-orders", propagate.extract(message), SpanKind.CONSUMER, attributes
        ) as span:
            yield span

    def shipped(self, order_id: str) -> None:
        self.logger.info("order shipped", extra={ORDER_ID: order_id})

    def repeated(self, order_id: str) -> None:
        self.logger.info("order was already shipped", extra={ORDER_ID: order_id})

    def carrier_failed(self, order_id: str) -> None:
        self.logger.warning("carrier not reached, the order stays in the queue", extra={ORDER_ID: order_id})


class CarrierSignals:
    """The metric of the carrier service. A shipment is counted where the parcel is created, so a crash of shipping
    after the parcel and before its answer neither counts it twice nor loses it."""

    def __init__(self, telemetry: Telemetry) -> None:
        meter = telemetry.meters.get_meter("shop.carrier")
        self.shipments = meter.create_counter("shop.shipments", unit="{shipment}", description="Parcels created")
        self.shipments.add(0)

    def created(self) -> None:
        self.shipments.add(1)
