"""Sends the messages of the outbox to the queue."""

from __future__ import annotations

import redis

from shop.background import Background
from shop.order_queue import OrderQueue
from shop.order_store import OrderStore
from shop.signals import CheckoutSignals


class Relay(Background):
    """A message is deleted only after it was sent. A crash between the two sends it twice, never zero times; shipping
    recognises the second one.
    """

    def __init__(self, store: OrderStore, queue: OrderQueue, signals: CheckoutSignals) -> None:
        self.store, self.queue, self.signals = store, queue, signals
        super().__init__()

    def work(self) -> bool:
        while unsent := self.store.next_unsent():
            position, message = unsent
            try:
                with self.signals.sending(message) as trace_fields:
                    self.queue.put({"order_id": message["order_id"], **trace_fields})
            except redis.RedisError:
                return False  # the span has recorded the error, and the message stays in the outbox
            self.store.sent(position)
        return True
