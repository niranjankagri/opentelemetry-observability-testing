"""The services in one process, with in-memory exporters: fast feedback before any container starts."""

from __future__ import annotations

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from sqlite3 import OperationalError
from threading import Event

import pytest
import redis
import requests
from flask import Flask
from opentelemetry.instrumentation.requests import RequestsInstrumentor
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import run_alerts
import run_stack
from shop import carrier, checkout, defects, mailer, payments, recovery, shipping
from shop.carrier_client import CarrierClient
from shop.mailer_client import MailerClient
from shop.order_queue import OrderQueue
from shop.order_store import OrderStore
from shop.payment_store import PaymentStore
from shop.signals import OUTCOMES, PAYMENT_OUTCOMES, ShippingSignals, name_client_span
from shop.telemetry import Telemetry
from telemetrycheck.sensitive import has_card_number

ORDER = {"quantity": 2, "email": "customer@example.com", "card": "4242424242424242"}
NO_ORDERS = dict.fromkeys(OUTCOMES, 0)


@dataclass(frozen=True)
class Recorder:
    """Telemetry that keeps its signals in memory."""

    telemetry: Telemetry
    spans: InMemorySpanExporter
    metrics: InMemoryMetricReader
    logs: InMemoryLogRecordExporter

    @classmethod
    def create(cls, service: str) -> Recorder:
        spans, metrics, logs = InMemorySpanExporter(), InMemoryMetricReader(), InMemoryLogRecordExporter()
        resource = Resource({"service.name": service})
        tracers, loggers = TracerProvider(resource=resource), LoggerProvider(resource=resource)
        tracers.add_span_processor(SimpleSpanProcessor(spans))
        loggers.add_log_record_processor(SimpleLogRecordProcessor(logs))
        return cls(Telemetry(service, tracers, MeterProvider([metrics], resource), loggers), spans, metrics, logs)

    def counter(self, name: str) -> dict[str, int]:
        """Counter values by outcome."""
        return {next(iter(point.attributes.values())): point.value for point in self.points(name)}

    def values(self, name: str) -> list[int]:
        return [point.value for point in self.points(name)]

    def points(self, name: str) -> list[NumberDataPoint]:
        return [
            point
            for resource in self.metrics.get_metrics_data().resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            if metric.name == name
            for point in metric.data.data_points
        ]


@dataclass
class ListQueue(OrderQueue):
    """The queue without a server."""

    messages: list[dict[str, str]] = field(default_factory=list)
    broken: bool = False

    def put(self, message: dict[str, str]) -> None:
        if self.broken:
            raise redis.ConnectionError
        self.messages.append(message)

    def take(self) -> tuple[str, dict[str, str]] | None:
        return ("1-0", self.messages[0]) if self.messages else None

    def done(self, message_id: str) -> None:
        self.messages.pop(0)

    def waiting(self) -> int:
        return len(self.messages)


class FakeCarrier(CarrierClient):
    """The carrier without a server: one parcel per order. `broken` makes every request fail as if it were down."""

    def __init__(self) -> None:
        self.parcels: list[str] = []
        self.broken = False

    def ship(self, order_id: str) -> bool:
        if self.broken:
            raise requests.ConnectionError
        if order_id in self.parcels:
            return False
        self.parcels.append(order_id)
        return True


class FakeMailer(MailerClient):
    """The mailer without a server. Like the real one, it sends the email of an order once and then forgets the
    address; `broken` makes every request fail as if the mailer were down."""

    def __init__(self) -> None:
        self.addresses: dict[str, str] = {}
        self.sent: dict[str, str] = {}
        self.requests: list[str] = []
        self.broken = False

    def remember(self, order_id: str, email: str) -> None:
        if self.broken:
            raise requests.ConnectionError
        self.addresses[order_id] = email

    def send(self, order_id: str, kind: str) -> bool:
        self.requests.append(order_id)
        if self.broken:
            raise requests.ConnectionError
        if order_id in self.sent:
            return True
        if order_id not in self.addresses:
            return False
        self.sent[order_id] = kind
        del self.addresses[order_id]
        return True


@pytest.fixture
def queue() -> ListQueue:
    return ListQueue()


@pytest.fixture
def fake_mailer() -> FakeMailer:
    return FakeMailer()


@pytest.fixture
def recorder() -> Recorder:
    return Recorder.create("checkout")


@pytest.fixture
def store(tmp_path: Path) -> OrderStore:
    return OrderStore(tmp_path / "orders.db")


@pytest.fixture
def app(
    recorder: Recorder, queue: ListQueue, store: OrderStore, fake_mailer: FakeMailer, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Flask]:
    # A payment can only be cancelled in the tests that say so
    cancel_with(monkeypatch, [requests.ConnectionError()])
    app = checkout.create_app(recorder.telemetry, queue, store, fake_mailer)
    yield app
    for job in ("recovery", "cancellation", "relay", "notifier"):
        app.extensions[job].stop()
    # The requests library is patched process-wide, so the next app needs a clean start
    RequestsInstrumentor().uninstrument()


def cancel_with(monkeypatch: pytest.MonkeyPatch, answers: list[int | Exception]) -> list[str]:
    """Replaces the requests that cancel a payment; the last answer is repeated. Returns the order ids, one each."""
    cancelled: list[str] = []

    def delete(url: str, **_: object) -> requests.Response:
        cancelled.append(url.rsplit("/", 1)[1])
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        response = requests.Response()
        response.status_code = answer
        return response

    monkeypatch.setattr(requests, "delete", delete)
    return cancelled


def answer_with(monkeypatch: pytest.MonkeyPatch, result: int | Exception) -> None:
    """Replaces the call to the payments service."""

    def post(*_: object, **__: object) -> requests.Response:
        if isinstance(result, Exception):
            raise result
        response = requests.Response()
        response.status_code = result
        return response

    monkeypatch.setattr(checkout.requests, "post", post)


@pytest.mark.parametrize(
    ("payment", "status", "outcome", "span_status", "severity"),
    [
        (200, 201, "paid", "UNSET", "INFO"),
        (402, 402, "declined", "UNSET", "WARN"),
        (503, 502, "payment_unavailable", "ERROR", "ERROR"),
        (requests.ReadTimeout(), 504, "payment_timeout", "ERROR", "ERROR"),
        (requests.ConnectionError(), 502, "payment_unavailable", "ERROR", "ERROR"),
    ],
    ids=["paid", "declined", "outage", "timeout", "unreachable"],
)
def test_checkout_outcomes(
    app: Flask,
    recorder: Recorder,
    monkeypatch: pytest.MonkeyPatch,
    payment: int | Exception,
    status: int,
    outcome: str,
    span_status: str,
    severity: str,
) -> None:
    answer_with(monkeypatch, payment)

    response = app.test_client().post("/orders", json=ORDER)

    assert (response.status_code, response.get_json()["outcome"]) == (status, outcome)
    charge = next(span for span in recorder.spans.get_finished_spans() if span.name == "checkout.charge")
    assert charge.status.status_code.name == span_status
    assert recorder.counter("shop.orders") == NO_ORDERS | {outcome: 1}
    (log,) = recorder.logs.get_finished_logs()
    assert log.log_record.severity_text == severity
    assert log.log_record.trace_id == charge.context.trace_id


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {**ORDER, "quantity": 0},
        {**ORDER, "quantity": 11},
        {**ORDER, "quantity": True},
        {**ORDER, "quantity": "2"},
        {**ORDER, "email": "nobody"},
        {**ORDER, "card": "4242x"},
        {"quantity": 1},
    ],
)
def test_invalid_orders_are_rejected_without_a_payment(app: Flask, recorder: Recorder, body: object) -> None:
    assert app.test_client().post("/orders", json=body).status_code == 400
    assert recorder.counter("shop.orders") == NO_ORDERS | {"rejected": 1}
    assert [span.name for span in recorder.spans.get_finished_spans()] == ["POST /orders"]


def ship_everything(queue: ListQueue, parcels: FakeCarrier | None = None) -> Recorder:
    """Told to stop before it has started: shipping works through the queue all the same."""
    receiver, stopping = Recorder.create("shipping"), Event()
    stopping.set()
    shipping.work(queue, parcels or FakeCarrier(), ShippingSignals(receiver.telemetry), stopping)
    return receiver


def test_shipping_continues_the_trace_of_the_order(
    app: Flask, recorder: Recorder, queue: ListQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer_with(monkeypatch, 200)
    order_id = app.test_client().post("/orders", json=ORDER).get_json()["order_id"]
    # The relay works in the background. After the stop it is done, so nothing has to be waited for
    app.extensions["relay"].stop()
    assert [message["order_id"] for message in queue.messages] == [order_id]

    receiver = ship_everything(queue)

    spans = {span.name: span for span in recorder.spans.get_finished_spans()}
    sent, request = spans["send paid-orders"], spans["POST /orders"]
    assert (sent.context.trace_id, sent.parent.span_id) == (request.context.trace_id, request.context.span_id)
    (processed,) = receiver.spans.get_finished_spans()
    assert (processed.context.trace_id, processed.parent.span_id) == (sent.context.trace_id, sent.context.span_id)
    (log,) = receiver.logs.get_finished_logs()
    assert log.log_record.span_id == processed.context.span_id
    assert queue.messages == []


def test_a_repeated_message_ships_the_order_once(queue: ListQueue) -> None:
    queue.messages = [{"order_id": "o1"}, {"order_id": "o1"}]
    parcels = FakeCarrier()
    receiver = ship_everything(queue, parcels)
    assert parcels.parcels == ["o1"]
    assert [log.log_record.body for log in receiver.logs.get_finished_logs()] == [
        "order shipped",
        "order was already shipped",
    ]


def test_a_crash_after_the_parcel_ships_the_order_once(queue: ListQueue) -> None:
    """Shipping died after the carrier created the parcel and before the message was confirmed. The message comes
    again after the restart, with no memory of the first attempt in shipping: the carrier recognises the order."""
    queue.messages = [{"order_id": "o1"}]
    parcels = FakeCarrier()
    parcels.parcels = ["o1"]
    receiver = ship_everything(queue, parcels)
    assert parcels.parcels == ["o1"]
    assert queue.messages == []
    assert [log.log_record.body for log in receiver.logs.get_finished_logs()] == ["order was already shipped"]


def test_a_message_is_confirmed_only_after_the_carrier_answered(queue: ListQueue) -> None:
    """Confirming before the answer would lose the order when the carrier is down."""
    queue.messages = [{"order_id": "o1"}]
    parcels = FakeCarrier()
    parcels.broken = True
    receiver = ship_everything(queue, parcels)
    assert queue.messages == [{"order_id": "o1"}]
    ((log, severity),) = [(r.log_record.body, r.log_record.severity_text) for r in receiver.logs.get_finished_logs()]
    assert (log, severity) == ("carrier not reached, the order stays in the queue", "WARN")
    (span,) = receiver.spans.get_finished_spans()
    assert span.status.status_code.name == "ERROR"

    parcels.broken = False
    ship_everything(queue, parcels)
    assert (parcels.parcels, queue.messages) == (["o1"], [])


def test_the_carrier_creates_one_parcel_per_order(tmp_path: Path) -> None:
    recorder = Recorder.create("carrier")
    client = carrier.create_app(recorder.telemetry, carrier.CarrierStore(tmp_path / "carrier.db")).test_client()
    answers = [client.post("/parcels", json={"order_id": "o1"}).status_code for _ in range(3)]
    assert answers == [201, 200, 200]
    assert client.post("/parcels", json={"order_id": "o2"}).status_code == 201
    assert client.get("/parcels").get_json() == {"parcels": ["o1", "o2"]}
    # Counted where the parcel is created, so a repeat after a crash of shipping counts nothing
    assert recorder.values("shop.shipments") == [2]


@pytest.mark.parametrize("body", [None, {}, {"order_id": 1}])
def test_the_carrier_refuses_a_request_without_an_order(tmp_path: Path, body: object) -> None:
    client = carrier.create_app(Recorder.create("carrier").telemetry, carrier.CarrierStore(tmp_path / "c.db"))
    assert client.test_client().post("/parcels", json=body).status_code == 400


@pytest.mark.parametrize(("payment", "waiting"), [(200, 1), (402, 0), (503, 0)])
def test_only_paid_orders_wait_for_shipping(
    app: Flask, recorder: Recorder, monkeypatch: pytest.MonkeyPatch, payment: int, waiting: int
) -> None:
    answer_with(monkeypatch, payment)
    app.test_client().post("/orders", json=ORDER)
    app.extensions["relay"].stop()
    assert recorder.values("shop.shipping.waiting") == [waiting]


def test_an_order_survives_a_queue_outage_and_a_restart(
    app: Flask, recorder: Recorder, queue: ListQueue, store: OrderStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer_with(monkeypatch, 200)
    queue.broken = True
    response = app.test_client().post("/orders", json=ORDER)
    app.extensions["relay"].stop()

    assert response.status_code == 201
    attempts = [span for span in recorder.spans.get_finished_spans() if span.name == "send paid-orders"]
    assert {span.status.status_code.name for span in attempts} == {"ERROR"}
    # The order counts as waiting although the queue does not answer
    assert recorder.values("shop.shipping.waiting") == [1]

    queue.broken = False
    RequestsInstrumentor().uninstrument()
    restarted = checkout.create_app(Recorder.create("checkout").telemetry, queue, OrderStore(store.path), FakeMailer())
    restarted.extensions["relay"].stop()
    assert [message["order_id"] for message in queue.messages] == [response.get_json()["order_id"]]
    assert store.unsent() == 0


def test_an_order_and_its_message_are_saved_together(store: OrderStore) -> None:
    store.save_open("o1", 1250, {})
    with store.transaction() as database:
        database.execute("DROP TABLE outbox")
    with pytest.raises(OperationalError):
        store.finish("o1", "paid", {})
    # The message could not be saved, so the order is not paid either, and the next start finds it
    assert list(store.open_orders()) == ["o1"]


def test_an_order_is_finished_once(store: OrderStore) -> None:
    store.save_open("o1", 1250, {})
    store.finish("o1", "paid", {})
    store.finish("o1", "paid", {})
    assert store.unsent() == 1


def test_the_order_is_saved_before_the_payment_and_without_personal_data(
    app: Flask, store: OrderStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    during_payment: list[dict[str, dict[str, str]]] = []

    def post(*_: object, **__: object) -> requests.Response:
        during_payment.append(store.open_orders())
        response = requests.Response()
        response.status_code = 402
        return response

    monkeypatch.setattr(checkout.requests, "post", post)
    order_id = app.test_client().post("/orders", json=ORDER).get_json()["order_id"]
    assert [list(orders) for orders in during_payment] == [[order_id]]
    assert store.open_orders() == {}
    content = Path(store.path).read_bytes()
    assert ORDER["card"].encode() not in content and ORDER["email"].encode() not in content


@pytest.mark.parametrize(
    ("answers", "status", "shipped"),
    [
        ([(200, "authorized")], "paid", 1),
        ([(200, "declined")], "declined", 0),
        ([(200, "processing"), (200, "authorized")], "paid", 1),
        ([(503, ""), (200, "authorized")], "paid", 1),
        ([requests.ConnectionError(), (200, "authorized")], "paid", 1),
        # Unknown at first, because the request may still be on its way
        ([(404, "unknown"), (200, "authorized")], "paid", 1),
    ],
)
def test_recovery_asks_until_there_is_a_result(
    recorder: Recorder,
    queue: ListQueue,
    store: OrderStore,
    monkeypatch: pytest.MonkeyPatch,
    answers: list[tuple[int, str] | Exception],
    status: str,
    shipped: int,
) -> None:
    attempts = len(answers)
    recover(recorder, queue, store, monkeypatch, answers)
    assert read_status(store) == status
    assert len(queue.messages) == shipped
    assert recorder.counter("shop.orders.recovered")[status] == 1
    assert recorder.counter("shop.orders") == NO_ORDERS
    spans = [span for span in recorder.spans.get_finished_spans() if span.name == "checkout.recover"]
    assert len(spans) == attempts
    assert {f"{span.context.trace_id:032x}" for span in spans} == {"a" * 32}


def test_an_unknown_payment_is_final_after_the_grace_period(
    recorder: Recorder, queue: ListQueue, store: OrderStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recovery, "GRACE_SECONDS", 0)
    recover(recorder, queue, store, monkeypatch, [(404, "unknown")])
    assert (read_status(store), queue.messages) == ("payment_unavailable", [])


def test_an_unclear_order_counts_as_waiting_and_stays_open(
    recorder: Recorder, queue: ListQueue, store: OrderStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Payments does not answer at all. A ticket is raised, and the next start tries again."""
    app = interrupted(recorder, queue, store, monkeypatch, [requests.ConnectionError()] * 1000)
    assert recorder.values("shop.shipping.waiting") == [1]
    app.extensions["recovery"].stop()
    RequestsInstrumentor().uninstrument()
    assert read_status(store) == "open"


def interrupted(
    recorder: Recorder,
    queue: ListQueue,
    store: OrderStore,
    monkeypatch: pytest.MonkeyPatch,
    answers: list[tuple[int, str] | Exception],
) -> Flask:
    """A checkout that starts after a crash during the payment, and the answers it gets from payments."""

    def get(*_: object, **__: object) -> requests.Response:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        response = requests.Response()
        response.status_code, response._content = answer[0], json.dumps({"outcome": answer[1]}).encode()
        return response

    monkeypatch.setattr(recovery.requests, "get", get)
    monkeypatch.setattr(recovery, "FIRST_PAUSE", 0.01)
    store.save_open("o1", 1250, {"traceparent": f"00-{'a' * 32}-{'b' * 16}-01"})
    return checkout.create_app(recorder.telemetry, queue, store, FakeMailer())


def recover(
    recorder: Recorder,
    queue: ListQueue,
    store: OrderStore,
    monkeypatch: pytest.MonkeyPatch,
    answers: list[tuple[int, str] | Exception],
) -> None:
    app = interrupted(recorder, queue, store, monkeypatch, answers)
    # It ends by itself when nothing is open any more
    app.extensions["recovery"].thread.join(timeout=10)
    app.extensions["relay"].stop()
    RequestsInstrumentor().uninstrument()


def read_status(store: OrderStore) -> str:
    with store.transaction() as database:
        return database.execute("SELECT status FROM orders").fetchone()[0]


def test_shipping_stops_when_the_queue_is_down() -> None:
    """Otherwise the container would have to be killed, and its last telemetry would be lost."""
    stopping = Event()
    stopping.set()
    queue = OrderQueue.connect("redis://127.0.0.1:9")
    shipping.work(queue, FakeCarrier(), ShippingSignals(Recorder.create("shipping").telemetry), stopping)


def test_shipping_waits_for_a_queue_that_is_down_at_the_start() -> None:
    """It used to die at once, and nothing started it again."""
    stopping = Event()
    stopping.set()
    assert not shipping.open_queue(OrderQueue.connect("redis://127.0.0.1:9"), stopping)


def test_waiting_orders_still_count_when_the_queue_goes_down(monkeypatch: pytest.MonkeyPatch) -> None:
    """Otherwise the alert would say that the problem is over, in the middle of the outage."""
    queue = OrderQueue.connect("redis://127.0.0.1:9")
    assert queue.waiting() == 0
    with monkeypatch.context() as reachable:
        reachable.setattr(queue.client, "xlen", lambda stream: 3)
        assert queue.waiting() == 3
    assert queue.waiting() == 3


@pytest.mark.parametrize(
    ("payment", "kind"),
    [(200, "confirmed"), (402, "failed"), (503, "failed")],
    ids=["paid", "declined", "outage"],
)
def test_every_finished_order_gets_one_email(
    app: Flask, recorder: Recorder, fake_mailer: FakeMailer, monkeypatch: pytest.MonkeyPatch, payment: int, kind: str
) -> None:
    during_payment: list[dict[str, str]] = []

    def post(*_: object, **__: object) -> requests.Response:
        during_payment.append(dict(fake_mailer.addresses))
        response = requests.Response()
        response.status_code = payment
        return response

    monkeypatch.setattr(checkout.requests, "post", post)
    order_id = app.test_client().post("/orders", json=ORDER).get_json()["order_id"]
    app.extensions["notifier"].stop()

    # The address was with the mailer before the card was charged, and it is gone once the email is sent
    assert during_payment == [{order_id: ORDER["email"]}]
    assert (fake_mailer.sent, fake_mailer.addresses) == ({order_id: kind}, {})
    assert recorder.values("shop.emails.waiting") == [0]
    spans = {span.name: span for span in recorder.spans.get_finished_spans()}
    assert spans["checkout.notify"].parent.span_id == spans["POST /orders"].context.span_id
    assert spans["checkout.notify"].attributes["shop.notification.kind"] == kind


def test_an_unclear_payment_gets_its_email_only_after_the_cancellation(
    app: Flask, store: OrderStore, fake_mailer: FakeMailer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The email says "you pay nothing", so it must wait until that is true."""
    answer_with(monkeypatch, requests.ReadTimeout())
    order_id = app.test_client().post("/orders", json=ORDER).get_json()["order_id"]
    app.extensions["notifier"].stop()
    # Payments has not confirmed the cancellation (the fixture lets every attempt fail)
    assert (fake_mailer.sent, store.emails()) == ({}, {})

    store.cancelled(order_id)
    assert [kind for kind, _ in store.emails().values()] == ["failed"]


def test_an_order_goes_on_when_the_mailer_is_down(
    app: Flask, recorder: Recorder, store: OrderStore, fake_mailer: FakeMailer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refusing the order would cost more than a missing email. Without the address the email is given up, not
    repeated."""
    answer_with(monkeypatch, 200)
    fake_mailer.broken = True
    response = app.test_client().post("/orders", json=ORDER)
    assert response.status_code == 201
    fake_mailer.broken = False
    app.extensions["notifier"].stop()

    assert fake_mailer.sent == {} and store.emails() == {}
    logs = [log.log_record for log in recorder.logs.get_finished_logs()]
    warnings = [log.body for log in logs if log.severity_text == "WARN"]
    assert warnings == ["address not handed to the mailer", "email not possible, the mailer has no address"]


def test_an_email_waits_through_a_mailer_outage_and_a_restart(
    app: Flask, recorder: Recorder, store: OrderStore, fake_mailer: FakeMailer, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer_with(monkeypatch, 200)
    order_id = app.test_client().post("/orders", json=ORDER).get_json()["order_id"]
    fake_mailer.broken = True
    app.extensions["notifier"].stop()
    # Still waiting, and the waiting email is reported for the alert
    assert list(store.emails()) == [order_id]
    assert recorder.values("shop.emails.waiting") == [1]
    attempts = [span for span in recorder.spans.get_finished_spans() if span.name == "checkout.notify"]
    assert attempts and {span.status.status_code.name for span in attempts} == {"ERROR"}

    fake_mailer.broken = False
    RequestsInstrumentor().uninstrument()
    restarted = checkout.create_app(Recorder.create("checkout").telemetry, ListQueue(), store, fake_mailer)
    restarted.extensions["notifier"].stop()
    restarted.extensions["relay"].stop()
    assert fake_mailer.sent == {order_id: "confirmed"} and store.emails() == {}


def test_a_recovered_order_tells_the_customer(
    recorder: Recorder, queue: ListQueue, store: OrderStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a crash the email is the only answer the customer gets. It continues the trace saved with the order."""
    recover(recorder, queue, store, monkeypatch, [(200, "authorized")])
    ((kind, trace),) = store.emails().values()
    assert kind == "confirmed"
    assert trace["traceparent"].split("-")[1] == "a" * 32


def test_the_mailer_sends_the_email_of_an_order_once(tmp_path: Path) -> None:
    recorder = Recorder.create("mailer")
    client = mailer.create_app(recorder.telemetry, mailer.MailerStore(tmp_path / "mailer.db")).test_client()

    assert client.post("/contacts", json={"order_id": "o1", "email": ORDER["email"]}).status_code == 201
    answers = [client.post("/emails", json={"order_id": "o1", "kind": "confirmed"}).status_code for _ in range(3)]
    unknown = client.post("/emails", json={"order_id": "o2", "kind": "failed"})

    assert answers == [201, 200, 200]
    assert unknown.status_code == 404
    assert client.get("/emails").get_json() == {"o1": "confirmed"}
    assert recorder.counter("shop.emails") == {"confirmed": 1, "failed": 0}
    assert [log.log_record.body for log in recorder.logs.get_finished_logs()] == ["email sent"] + [
        "email was already sent"
    ] * 2
    # The address is deleted once the email is out, and it never reached the telemetry
    assert ORDER["email"].encode() not in (tmp_path / "mailer.db").read_bytes()
    exported = [span.to_json() for span in recorder.spans.get_finished_spans()]
    exported += [log.to_json() for log in recorder.logs.get_finished_logs()]
    assert not any(ORDER["email"] in text for text in exported)


@pytest.mark.parametrize(
    "body",
    [None, {"order_id": "o1"}, {"order_id": "o1", "email": "nobody"}, {"order_id": 1, "email": "a@example.com"}],
)
def test_the_mailer_refuses_an_incomplete_address(tmp_path: Path, body: object) -> None:
    client = mailer.create_app(Recorder.create("mailer").telemetry, mailer.MailerStore(tmp_path / "m.db")).test_client()
    assert client.post("/contacts", json=body).status_code == 400


def test_the_mailer_refuses_an_unknown_kind_of_email(tmp_path: Path) -> None:
    client = mailer.create_app(Recorder.create("mailer").telemetry, mailer.MailerStore(tmp_path / "m.db")).test_client()
    assert client.post("/emails", json={"order_id": "o1", "kind": "newsletter"}).status_code == 400


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("http://payments:8080/payments", "POST /payments"),
        (f"http://payments:8080/payments/{'0f' * 16}", "POST /payments/{order_id}"),
        ("http://mailer:8080/emails?debug=1", "POST /emails"),
    ],
)
def test_outgoing_calls_are_named_after_their_url_template(url: str, name: str) -> None:
    """Two calls named "POST" could not be told apart in a trace, and an order id in a name makes every trace unique."""
    recorder = Recorder.create("checkout")
    with recorder.telemetry.tracers.get_tracer("test").start_as_current_span("POST") as span:
        name_client_span(span, requests.Request("POST", url).prepare())
    (finished,) = recorder.spans.get_finished_spans()
    assert (finished.name, finished.attributes["url.template"]) == (name, name.split(" ")[1])


def test_health_checks_leave_no_telemetry(app: Flask, recorder: Recorder) -> None:
    assert app.test_client().get("/health").get_json() == {"status": "up"}
    assert recorder.spans.get_finished_spans() == ()


@pytest.mark.parametrize(
    ("card", "status", "outcome", "span_status"),
    [
        (ORDER["card"], 200, "authorized", "UNSET"),
        (payments.DECLINED_CARD, 402, "declined", "UNSET"),
        (payments.OUTAGE_CARD, 503, "unavailable", "ERROR"),
        (payments.SLOW_CARD, 200, "authorized", "UNSET"),
    ],
)
def test_payment_outcomes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, card: str, status: int, outcome: str, span_status: str
) -> None:
    monkeypatch.setenv("SLOW_PAYMENT_SECONDS", "0")
    recorder = Recorder.create("payments")
    client = payments.create_app(recorder.telemetry, PaymentStore(tmp_path / "payments.db")).test_client()

    assert client.get("/health").status_code == 200
    response = client.post("/payments", json={"order_id": "o1", "amount_cents": 1250, "card": card})

    assert response.status_code == status
    # A checkout that missed the answer can ask for it
    assert client.get("/payments/o1").get_json() == {"outcome": outcome}
    assert client.get("/payments/o2").status_code == 404
    span = next(span for span in recorder.spans.get_finished_spans() if span.name == "payments.authorize")
    assert (span.attributes["shop.payment.outcome"], span.status.status_code.name) == (outcome, span_status)
    assert recorder.counter("shop.payments") == dict.fromkeys(PAYMENT_OUTCOMES, 0) | {outcome: 1}


@pytest.mark.parametrize(
    ("payment", "unclear"),
    [
        (requests.ReadTimeout(), True),
        (requests.ConnectionError(), True),
        (500, True),
        # Clear answers: nothing was charged, or the order is paid
        (503, False),
        (402, False),
        (200, False),
    ],
    ids=["timeout", "connection", "error", "outage", "declined", "paid"],
)
def test_a_payment_without_a_clear_answer_is_cancelled(
    app: Flask, recorder: Recorder, monkeypatch: pytest.MonkeyPatch, payment: int | Exception, unclear: bool
) -> None:
    answer_with(monkeypatch, payment)
    cancelled = cancel_with(monkeypatch, [200])
    order_id = app.test_client().post("/orders", json=ORDER).get_json()["order_id"]
    app.extensions["cancellation"].stop()

    assert cancelled == ([order_id] if unclear else [])
    assert recorder.values("shop.cancellations.waiting") == [0]
    if unclear:
        spans = {span.name: span for span in recorder.spans.get_finished_spans()}
        assert spans["checkout.cancel"].parent.span_id == spans["POST /orders"].context.span_id


@pytest.mark.parametrize("failure", [503, requests.ReadTimeout(), requests.ConnectionError()])
def test_a_cancellation_is_repeated_also_after_a_restart(
    app: Flask,
    recorder: Recorder,
    queue: ListQueue,
    store: OrderStore,
    monkeypatch: pytest.MonkeyPatch,
    failure: int | Exception,
) -> None:
    answer_with(monkeypatch, requests.ReadTimeout())
    cancel_with(monkeypatch, [failure])
    order_id = app.test_client().post("/orders", json=ORDER).get_json()["order_id"]
    app.extensions["cancellation"].stop()
    assert recorder.values("shop.cancellations.waiting") == [1]

    cancelled = cancel_with(monkeypatch, [200])
    RequestsInstrumentor().uninstrument()
    restarted = checkout.create_app(Recorder.create("checkout").telemetry, queue, OrderStore(store.path), FakeMailer())
    restarted.extensions["cancellation"].stop()
    assert (cancelled, store.cancellations()) == ([order_id], {})


@pytest.mark.parametrize("moment", ["before", "during", "after"])
def test_a_cancelled_payment_costs_nothing_whenever_the_request_comes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, moment: str
) -> None:
    recorder = Recorder.create("payments")
    client = payments.create_app(recorder.telemetry, PaymentStore(tmp_path / "payments.db")).test_client()

    def cancel(*_: object) -> None:
        """Twice, because the checkout repeats it when it gets no answer."""
        assert [client.delete("/payments/o1").status_code for _ in range(2)] == [200, 200]

    # The slow card sleeps while it is being charged: the right moment for "during"
    monkeypatch.setattr(payments.time, "sleep", cancel if moment == "during" else lambda seconds: None)
    if moment == "before":
        cancel()
    response = client.post("/payments", json={"order_id": "o1", "amount_cents": 1250, "card": payments.SLOW_CARD})
    if moment == "after":
        cancel()

    charged = recorder.counter("shop.payments")["authorized"]
    assert (response.status_code, charged) == ((409, 0) if moment == "before" else (200, 1))
    assert recorder.values("shop.refunds") == [charged]


@pytest.mark.parametrize(
    ("saved", "refunds", "outcome"),
    # A payment that was interrupted before the card was charged needs no refund
    [("authorized", 1, "authorized"), ("processing", 0, "unavailable")],
)
def test_payments_does_not_forget_a_charge_when_it_restarts(
    tmp_path: Path, saved: str, refunds: int, outcome: str
) -> None:
    """Found by the pipeline: the restarted service confirmed the cancellation and refunded nothing."""
    before = PaymentStore(tmp_path / "payments.db")
    assert before.start("o1")
    if saved != "processing":
        before.finish("o1", saved)

    recorder = Recorder.create("payments")
    client = payments.create_app(recorder.telemetry, PaymentStore(before.path)).test_client()
    assert client.get("/payments/o1").get_json() == {"outcome": outcome}
    assert client.delete("/payments/o1").status_code == 200
    assert recorder.values("shop.refunds") == [refunds]


def test_an_order_is_charged_once(tmp_path: Path) -> None:
    client = payments.create_app(
        Recorder.create("payments").telemetry, PaymentStore(tmp_path / "payments.db")
    ).test_client()
    body = {"order_id": "o1", "amount_cents": 1250, "card": ORDER["card"]}
    assert [client.post("/payments", json=body).status_code for _ in range(2)] == [200, 409]


def test_two_simultaneous_cancellations_refund_once(tmp_path: Path) -> None:
    store = PaymentStore(tmp_path / "payments.db")
    store.start("o1")
    store.finish("o1", "authorized")
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(store.cancel, ["o1"] * 40)) == 1


def test_test_cards_have_a_valid_check_digit() -> None:
    """Otherwise the card detector would not see them, and the leaked-data variant would prove nothing."""
    assert all(has_card_number(c) for c in (payments.DECLINED_CARD, payments.SLOW_CARD, payments.OUTAGE_CARD))


def test_every_defect_has_a_stack_variant() -> None:
    variants = [*run_stack.VARIANTS.values(), *run_alerts.VARIANTS.values()]
    started = {env["TELEMETRY_DEFECT"] for env in variants if "TELEMETRY_DEFECT" in env}
    assert started == set(defects.VARIANTS) - {""}


def test_every_outcome_is_reported_as_zero_before_the_first_order(recorder: Recorder) -> None:
    """Otherwise the first failure after a start raises no alert."""
    defects.checkout_signals("")(recorder.telemetry)
    assert recorder.counter("shop.orders") == NO_ORDERS
    assert set(OUTCOMES) == set(checkout.STATUS)


def test_unknown_defect_is_refused() -> None:
    with pytest.raises(ValueError, match="Unknown TELEMETRY_DEFECT 'leaked'"):
        defects.checkout_signals("leaked")


def test_shutdown_flushes_every_signal(recorder: Recorder) -> None:
    recorder.telemetry.shutdown()
    # A provider that was shut down hands out tracers whose spans are not recorded any more
    recorder.telemetry.tracers.get_tracer("t").start_span("late").end()
    assert recorder.spans.get_finished_spans() == ()


def test_production_setup_exports_over_otlp(monkeypatch: pytest.MonkeyPatch) -> None:
    # Nothing listens there and nothing is recorded, so this only proves that the exporters can be created
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:9")
    monkeypatch.setenv("OTEL_METRIC_EXPORT_INTERVAL", "60000")
    telemetry = Telemetry.otlp("checkout")
    assert telemetry.tracers.resource.attributes["service.name"] == "checkout"
