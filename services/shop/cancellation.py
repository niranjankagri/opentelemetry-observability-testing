"""Cancels the payments of orders that failed without a clear answer, so that nobody pays for a failed order."""

from __future__ import annotations

import requests

from shop.background import Background
from shop.order_store import OrderStore
from shop.signals import CheckoutSignals


class Cancellation(Background):
    """Payments decides what cancelling means: refund, stop, or refuse a payment that arrives later. Repeating the
    request changes nothing, so it is sent until payments confirms it.
    """

    def __init__(self, store: OrderStore, signals: CheckoutSignals, payments_url: str) -> None:
        self.store, self.signals, self.payments_url = store, signals, payments_url
        super().__init__()

    def work(self) -> bool:
        # After a failure the next order is not tried: payments is down for all of them
        return all(self.cancel(order_id, trace) for order_id, trace in self.store.cancellations().items())

    def cancel(self, order_id: str, trace: dict[str, str]) -> bool:
        with self.signals.cancelling(order_id, trace) as span:
            try:
                answer = requests.delete(f"{self.payments_url}/payments/{order_id}", timeout=2)
            except requests.Timeout:
                self.signals.charge_failed(span, "timeout")
                return False
            except requests.RequestException:
                self.signals.charge_failed(span, "connection")
                return False
            if not answer.ok:
                self.signals.charge_failed(span, str(answer.status_code))
                return False
            self.store.cancelled(order_id)
            self.signals.cancelled(order_id)
            return True
