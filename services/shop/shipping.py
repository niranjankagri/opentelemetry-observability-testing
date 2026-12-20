"""The shipping service: takes paid orders from the queue. It has no HTTP interface, so nobody notices when it stops."""

from __future__ import annotations

import os
import signal
import threading

from shop.order_queue import OrderQueue
from shop.signals import ShippingSignals
from shop.telemetry import Telemetry


def work(queue: OrderQueue, signals: ShippingSignals, stopping: threading.Event) -> None:
    """Ships orders until told to stop, and then empties the queue first: an accepted order is not left behind."""
    while True:
        taken = queue.take()
        if taken:
            message_id, message = taken
            with signals.processing(message):
                signals.shipped(message["order_id"])
            queue.done(message_id)
        elif stopping.is_set():
            return


def main() -> None:
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    telemetry = Telemetry.otlp("shipping")
    queue = OrderQueue.connect(os.environ["ORDER_QUEUE_URL"])
    queue.open()
    try:
        work(queue, ShippingSignals(telemetry), stopping)
    finally:
        telemetry.shutdown()


if __name__ == "__main__":
    main()
