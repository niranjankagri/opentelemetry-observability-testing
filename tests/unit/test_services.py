"""The two services in one process, with in-memory exporters: fast feedback before any container starts."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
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
from shop import checkout, defects, payments, shipping
from shop.order_queue import OrderQueue
from shop.signals import OUTCOMES, PAYMENT_OUTCOMES, ShippingSignals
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

    def waiting(self) -> int | None:
        return None if self.broken else len(self.messages)


@pytest.fixture
def queue() -> ListQueue:
    return ListQueue()


@pytest.fixture
def recorder() -> Recorder:
    return Recorder.create("checkout")


@pytest.fixture
def app(recorder: Recorder, queue: ListQueue) -> Iterator[Flask]:
    yield checkout.create_app(recorder.telemetry, queue)
    # The requests library is patched process-wide, so the next app needs a clean start
    RequestsInstrumentor().uninstrument()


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


def test_shipping_continues_the_trace_of_the_order(
    app: Flask, recorder: Recorder, queue: ListQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer_with(monkeypatch, 200)
    order_id = app.test_client().post("/orders", json=ORDER).get_json()["order_id"]
    assert [message["order_id"] for message in queue.messages] == [order_id]

    # Told to stop before it has started: the waiting order is shipped all the same
    receiver, stopping = Recorder.create("shipping"), Event()
    stopping.set()
    shipping.work(queue, ShippingSignals(receiver.telemetry), stopping)

    sent = next(span for span in recorder.spans.get_finished_spans() if span.name == "send paid-orders")
    (processed,) = receiver.spans.get_finished_spans()
    assert (processed.context.trace_id, processed.parent.span_id) == (sent.context.trace_id, sent.context.span_id)
    (log,) = receiver.logs.get_finished_logs()
    assert log.log_record.span_id == processed.context.span_id
    assert queue.messages == []


@pytest.mark.parametrize(("payment", "waiting"), [(200, 1), (402, 0), (503, 0)])
def test_only_paid_orders_wait_for_shipping(
    app: Flask, recorder: Recorder, monkeypatch: pytest.MonkeyPatch, payment: int, waiting: int
) -> None:
    answer_with(monkeypatch, payment)
    app.test_client().post("/orders", json=ORDER)
    assert recorder.values("shop.shipping.waiting") == [waiting]


def test_a_queue_outage_does_not_undo_a_paid_order(
    app: Flask, recorder: Recorder, queue: ListQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer_with(monkeypatch, 200)
    queue.broken = True
    assert app.test_client().post("/orders", json=ORDER).status_code == 201
    sent = next(span for span in recorder.spans.get_finished_spans() if span.name == "send paid-orders")
    assert sent.status.status_code.name == "ERROR"
    assert recorder.values("shop.shipping.waiting") == []


def test_queue_length_is_unknown_when_the_server_is_gone() -> None:
    """Not 0, which would mean that all orders are shipped. Nothing listens on port 9."""
    assert OrderQueue.connect("redis://127.0.0.1:9").waiting() is None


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
    monkeypatch: pytest.MonkeyPatch, card: str, status: int, outcome: str, span_status: str
) -> None:
    monkeypatch.setenv("SLOW_PAYMENT_SECONDS", "0")
    recorder = Recorder.create("payments")
    client = payments.create_app(recorder.telemetry).test_client()

    assert client.get("/health").status_code == 200
    response = client.post("/payments", json={"order_id": "o1", "amount_cents": 1250, "card": card})

    assert response.status_code == status
    span = next(span for span in recorder.spans.get_finished_spans() if span.name == "payments.authorize")
    assert (span.attributes["shop.payment.outcome"], span.status.status_code.name) == (outcome, span_status)
    assert recorder.counter("shop.payments") == dict.fromkeys(PAYMENT_OUTCOMES, 0) | {outcome: 1}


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
