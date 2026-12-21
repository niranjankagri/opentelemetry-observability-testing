"""The shipping service: takes paid orders from the queue. It has no HTTP interface, so nobody notices when it stops."""

from __future__ import annotations

import os
import signal
import threading

import redis
import requests
from opentelemetry.instrumentation.requests import RequestsInstrumentor

from shop.carrier_client import CarrierClient
from shop.order_queue import Message, OrderQueue
from shop.signals import ShippingSignals, name_client_span
from shop.telemetry import Telemetry

RETRY_SECONDS = 1.0


def open_queue(queue: OrderQueue, stopping: threading.Event) -> bool:
    """Waits for the queue, also when it is down at the start. False when told to stop first.

    Found by the queue-down run: shipping started a moment after the queue was stopped, and died at once.
    """
    while True:
        try:
            queue.open()
            return True
        except (redis.ConnectionError, redis.TimeoutError):
            if stopping.wait(RETRY_SECONDS):
                return False


def work(queue: OrderQueue, carrier: CarrierClient, signals: ShippingSignals, stopping: threading.Event) -> None:
    """Ships orders until told to stop, and then empties the queue first: an accepted order is not left behind."""
    while True:
        try:
            taken = queue.take()
            if taken:
                ship(queue, carrier, signals, *taken)
            elif stopping.is_set():
                return
        except (redis.ConnectionError, redis.TimeoutError, requests.RequestException):
            # The queue or the carrier is down. The message is still there afterwards, also the one that was just taken
            queue.unfinished_first = True
            if stopping.wait(RETRY_SECONDS):
                return


def ship(
    queue: OrderQueue, carrier: CarrierClient, signals: ShippingSignals, message_id: str, message: Message
) -> None:
    """The same message can come twice: the sender repeats it when in doubt, and a crash before `done` repeats it too.
    The carrier creates one parcel per order, so the message is confirmed only after its answer, never before.
    """
    order_id = message["order_id"]
    with signals.processing(message):
        try:
            created = carrier.ship(order_id)
        except requests.RequestException:
            signals.carrier_failed(order_id)
            raise
        if created:
            signals.shipped(order_id)
        else:
            signals.repeated(order_id)
    queue.done(message_id)


def main() -> None:
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    telemetry = Telemetry.otlp("shipping")
    RequestsInstrumentor().instrument(
        tracer_provider=telemetry.tracers, meter_provider=telemetry.meters, request_hook=name_client_span
    )
    queue = OrderQueue.connect(os.environ["ORDER_QUEUE_URL"])
    carrier = CarrierClient(os.environ["CARRIER_URL"], float(os.environ.get("CARRIER_TIMEOUT_SECONDS", "5")))
    try:
        if open_queue(queue, stopping):
            work(queue, carrier, ShippingSignals(telemetry), stopping)
    finally:
        telemetry.shutdown()


if __name__ == "__main__":
    main()
