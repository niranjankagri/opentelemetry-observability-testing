"""Finds out what became of the orders that a crash interrupted during the payment."""

from __future__ import annotations

import threading
import time

import requests

from shop.background import FIRST_PAUSE, LONGEST_PAUSE
from shop.order_store import OrderStore
from shop.relay import Relay
from shop.signals import CheckoutSignals

# So long "unknown payment" can also mean that the request is still on its way
GRACE_SECONDS = 10.0

# What the result of the payment means for the order. Any other answer ("processing") is not a result yet
ORDER_OUTCOMES = {"authorized": "paid", "declined": "declined", "unavailable": "payment_unavailable"}


class Recovery:
    """Asks the payments service for the result and never charges again: the card is not stored, on purpose, and a
    second charge would be worse than a lost order.
    """

    def __init__(self, store: OrderStore, relay: Relay, signals: CheckoutSignals, payments_url: str) -> None:
        self.store, self.relay, self.signals, self.payments_url = store, relay, signals, payments_url
        # Read before the first request arrives, so all of them are from before the restart
        self.orders = store.open_orders()
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self.run, name="recovery", daemon=True)
        self.thread.start()

    def run(self) -> None:
        grace_ends, pause = time.monotonic() + GRACE_SECONDS, FIRST_PAUSE
        while self.orders:
            unknown_is_final = time.monotonic() >= grace_ends
            self.orders = {
                order_id: trace
                for order_id, trace in self.orders.items()
                if not self.resolve(order_id, trace, unknown_is_final)
            }
            if self.orders and self.stopping.wait(pause):
                return  # they stay open in the database, for the next start
            pause = min(pause * 2, LONGEST_PAUSE)

    def resolve(self, order_id: str, trace: dict[str, str], unknown_is_final: bool) -> bool:
        """One attempt. False when there is no result yet."""
        with self.signals.recovering(order_id, trace) as span:
            try:
                answer = requests.get(f"{self.payments_url}/payments/{order_id}", timeout=2)
            except requests.RequestException:
                self.signals.charge_failed(span, "connection")
                return False
            if answer.status_code >= 500:
                self.signals.charge_failed(span, str(answer.status_code))
                return False
            if answer.status_code == 404:
                outcome = "payment_unavailable" if unknown_is_final else None
            else:
                outcome = ORDER_OUTCOMES.get(answer.json()["outcome"])
            if outcome is None:
                return False
            self.store.finish(order_id, outcome, self.signals.trace_fields())
            self.relay.wake.set()
            self.signals.recovered(order_id, outcome)
            return True

    def stop(self) -> None:
        self.stopping.set()
        self.thread.join()
