"""The shipping service: takes paid orders from the queue. It has no HTTP interface, so nobody notices when it stops."""

from __future__ import annotations

import os
import signal
import threading

import redis

from shop.order_queue import Message, OrderQueue
from shop.signals import ShippingSignals
from shop.telemetry import Telemetry

RETRY_SECONDS = 1.0


def work(queue: OrderQueue, signals: ShippingSignals, stopping: threading.Event) -> None:
    """Ships orders until told to stop, and then empties the queue first: an accepted order is not left behind."""
    while True:
        try:
            taken = queue.take()
            if taken:
                ship(queue, signals, *taken)
            elif stopping.is_set():
                return
        except (redis.ConnectionError, redis.TimeoutError):
            # The queue is down. Its messages are still there afterwards, also the one that was just taken
            queue.unfinished_first = True
            if stopping.wait(RETRY_SECONDS):
                return


def ship(queue: OrderQueue, signals: ShippingSignals, message_id: str, message: Message) -> None:
    """The same message can come twice, because the sender repeats it when in doubt. The order is shipped once."""
    order_id = message["order_id"]
    with signals.processing(message):
        if queue.already_shipped(order_id):
            signals.repeated(order_id)
        else:
            signals.shipped(order_id)
    queue.done(message_id, order_id)


def main() -> None:
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    telemetry = Telemetry.otlp("shipping")
    queue = OrderQueue.connect(os.environ["ORDER_QUEUE_URL"])
    try:
        queue.open()
        work(queue, ShippingSignals(telemetry), stopping)
    finally:
        telemetry.shutdown()


if __name__ == "__main__":
    main()
