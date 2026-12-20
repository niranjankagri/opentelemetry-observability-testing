"""Sends the messages of the outbox to the queue, in the background and as often as it takes."""

from __future__ import annotations

import threading

import redis

from shop.order_queue import OrderQueue
from shop.order_store import OrderStore
from shop.signals import CheckoutSignals

FIRST_PAUSE, LONGEST_PAUSE = 1.0, 10.0


class Relay:
    """A message is deleted only after it was sent. A crash between the two sends it twice, never zero times; shipping
    recognises the second one.
    """

    def __init__(self, store: OrderStore, queue: OrderQueue, signals: CheckoutSignals) -> None:
        self.store, self.queue, self.signals = store, queue, signals
        self.stopping = False
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self.run, name="relay", daemon=True)
        self.thread.start()

    def run(self) -> None:
        pause = FIRST_PAUSE
        while True:
            self.wake.clear()
            # Read before sending: an order saved just before the stop is then still sent
            stopping = self.stopping
            pause = FIRST_PAUSE if self.send_all() else min(pause * 2, LONGEST_PAUSE)
            if stopping:
                return
            self.wake.wait(pause)

    def send_all(self) -> bool:
        """False when the queue did not accept a message. It stays in the outbox, also over a restart."""
        while unsent := self.store.next_unsent():
            position, message = unsent
            try:
                with self.signals.sending(message) as trace_fields:
                    self.queue.put({"order_id": message["order_id"], **trace_fields})
            except redis.RedisError:
                return False  # the span has recorded the error
            self.store.sent(position)
        return True

    def stop(self) -> None:
        """Sends what is left, with one attempt, and ends the thread."""
        self.stopping = True
        self.wake.set()
        self.thread.join()
