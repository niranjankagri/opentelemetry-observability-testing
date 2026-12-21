"""Tells every customer how the order ended: one email, also when the checkout crashed before it could answer."""

from __future__ import annotations

import requests

from shop.background import Background
from shop.mailer_client import MailerClient
from shop.order_store import OrderStore
from shop.signals import CheckoutSignals


class Notifier(Background):
    """An email is crossed off only after the mailer took it. A crash in between asks twice, and the mailer sends the
    email of an order once, so the customer gets exactly one.
    """

    def __init__(self, store: OrderStore, mailer: MailerClient, signals: CheckoutSignals) -> None:
        self.store, self.mailer, self.signals = store, mailer, signals
        super().__init__()

    def work(self) -> bool:
        # After a failure the next email is not tried: the mailer is down for all of them
        return all(self.notify(order_id, kind, trace) for order_id, (kind, trace) in self.store.emails().items())

    def notify(self, order_id: str, kind: str, trace: dict[str, str]) -> bool:
        with self.signals.notifying(order_id, kind, trace) as span:
            try:
                delivered = self.mailer.send(order_id, kind)
            except requests.Timeout:
                self.signals.charge_failed(span, "timeout")
                return False
            except requests.HTTPError as error:
                # Not `if error.response`: a response with an error status counts as False
                status = error.response.status_code if error.response is not None else "http"
                self.signals.charge_failed(span, str(status))
                return False
            except requests.RequestException:
                self.signals.charge_failed(span, "connection")
                return False
            if not delivered:
                # Asking again would not help: the address never arrived
                self.signals.undeliverable(order_id)
            self.store.emailed(order_id)
            return True
