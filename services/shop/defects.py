"""Deliberately broken telemetry, to prove that the gate catches it. The service itself keeps working in each variant.

The variant is chosen with TELEMETRY_DEFECT. One more variant, lost-context, needs no code: the payments
service gets OTEL_PROPAGATORS=baggage, a list that forgets "tracecontext", so it ignores the caller's trace.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager

from opentelemetry import context
from opentelemetry.trace import Span

from shop.signals import ORDER_ID, ORDER_OUTCOME, CheckoutSignals, Order


class MissingMetric(CheckoutSignals):
    """Forgets to count orders whose payment failed: the dashboard shows fewer orders, not more errors."""

    def count(self, outcome: str, seconds: float, order: Order | None) -> None:
        if not outcome.startswith("payment_"):
            super().count(outcome, seconds, order)


class LostQueueContext(CheckoutSignals):
    """Saves and sends the message without the trace: shipping works, but in a trace that belongs to no order."""

    def trace_fields(self) -> dict[str, str]:
        return {}


class SwallowedError(CheckoutSignals):
    """Handles the failed payment but never marks the span, so the trace looks healthy at that step."""

    def charge_failed(self, span: Span, error: str) -> None:
        pass


class LeakedData(CheckoutSignals):
    """Adds personal data to the log "to make debugging easier"."""

    def log(self, level: int, outcome: str, order: Order | None) -> None:
        details = {"customer": order.email, "request": f"card={order.card}"} if order else {}
        self.logger.log(level, "order finished", extra={ORDER_OUTCOME: outcome, **details})


class LeakedCredentials(CheckoutSignals):
    """Logs the session and the key of the payment provider. Both are made up, and put together here, so that no
    secret scanner mistakes this file for a real leak."""

    session = ".".join(
        base64.urlsafe_b64encode(p).decode().rstrip("=") for p in (b'{"alg":"none"}', b'{"sub":"42"}', b"")
    )
    provider_key = "_".join(("sk", "test", "0" * 24))

    def log(self, level: int, outcome: str, order: Order | None) -> None:
        details = {"session": self.session, "provider": f"key={self.provider_key}"}
        self.logger.log(level, "order finished", extra={ORDER_OUTCOME: outcome, **details})


class UncorrelatedLogs(CheckoutSignals):
    """Logs outside the request's context, as a hand-made background thread does."""

    def log(self, level: int, outcome: str, order: Order | None) -> None:
        token = context.attach(context.Context())
        try:
            super().log(level, outcome, order)
        finally:
            context.detach(token)


class HighCardinality(CheckoutSignals):
    """Puts the order id on a metric: one new time series for every order."""

    def count(self, outcome: str, seconds: float, order: Order | None) -> None:
        self.orders.add(1, {ORDER_OUTCOME: outcome, **({ORDER_ID: order.id} if order else {})})
        self.duration.record(seconds, {ORDER_OUTCOME: outcome})


class LeftoverSpan(CheckoutSignals):
    """Still has a span from a debugging session. It harms nothing, but it is stored and paid for with every order."""

    @contextmanager
    def charging(self, order: Order) -> Iterator[Span]:
        with super().charging(order) as span:
            self.tracer.start_span("debug: before payment").end()
            yield span


class LateCounter(CheckoutSignals):
    """Leaves out the zeros. Every total is right, so the contract is met, but the first failure raises no alert."""

    def start_counting(self) -> None:
        pass


class CoarseBuckets(CheckoutSignals):
    """Uses the default histogram limits. Contract and alerts are fine, but the dashboard shows a wrong time."""

    duration_limits = None


VARIANTS: dict[str, type[CheckoutSignals]] = {
    "": CheckoutSignals,
    "missing-metric": MissingMetric,
    "lost-queue-context": LostQueueContext,
    "swallowed-error": SwallowedError,
    "leaked-data": LeakedData,
    "leaked-credentials": LeakedCredentials,
    "uncorrelated-logs": UncorrelatedLogs,
    "high-cardinality": HighCardinality,
    "leftover-span": LeftoverSpan,
    "late-counter": LateCounter,
    "coarse-buckets": CoarseBuckets,
}


def checkout_signals(defect: str) -> type[CheckoutSignals]:
    """The signals class for a variant. An unknown name is an error: a typo must not run the healthy variant."""
    if defect not in VARIANTS:
        raise ValueError(f"Unknown TELEMETRY_DEFECT {defect!r}; known: {', '.join(filter(None, VARIANTS))}")
    return VARIANTS[defect]
