"""The mailer service: a stand-in for an email provider. It is the only place that knows the customer's address."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from flask import Flask, request
from flask.typing import ResponseReturnValue
from opentelemetry.instrumentation.flask import FlaskInstrumentor

from shop.database import Database
from shop.signals import EMAIL_KINDS, MailerSignals
from shop.telemetry import Telemetry


class MailerStore(Database):
    """An address is kept only until its email is sent. What was sent is kept without it, to recognise a repeat."""

    tables = """
    CREATE TABLE IF NOT EXISTS contacts (order_id TEXT PRIMARY KEY, email TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS sent (order_id TEXT PRIMARY KEY, kind TEXT NOT NULL);
    """

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """With secure_delete: a plain DELETE only marks the row as free, and the address stays readable in the file."""
        with super().transaction() as database:
            database.execute("PRAGMA secure_delete = ON")
            yield database

    def remember(self, order_id: str, email: str) -> None:
        with self.transaction() as database:
            database.execute("INSERT OR REPLACE INTO contacts VALUES (?, ?)", (order_id, email))

    def send(self, order_id: str, kind: str) -> str:
        """Returns "sent", "repeated" when the email of this order went out before, or "unknown" without an address.
        One transaction, so two requests at the same moment cannot both send.
        """
        with self.transaction() as database:
            database.execute("BEGIN IMMEDIATE")
            if database.execute("SELECT 1 FROM sent WHERE order_id = ?", (order_id,)).fetchone():
                return "repeated"
            if not database.execute("DELETE FROM contacts WHERE order_id = ?", (order_id,)).rowcount:
                return "unknown"
            database.execute("INSERT INTO sent VALUES (?, ?)", (order_id, kind))
            return "sent"

    def sent(self) -> dict[str, str]:
        """Order id -> kind of every email that went out."""
        with self.transaction() as database:
            return dict(database.execute("SELECT order_id, kind FROM sent ORDER BY rowid").fetchall())


def create_app(telemetry: Telemetry | None = None, store: MailerStore | None = None) -> Flask:
    """Builds the service. Tests pass their own telemetry and store; the container uses OTLP and a file."""
    telemetry = telemetry or Telemetry.otlp("mailer")
    signals = MailerSignals(telemetry)
    store = store or MailerStore(os.environ.get("MAILER_STORE_PATH", "mailer.db"))

    app = Flask("mailer")
    app.extensions["shutdown"] = telemetry.shutdown
    FlaskInstrumentor().instrument_app(
        app, tracer_provider=telemetry.tracers, meter_provider=telemetry.meters, excluded_urls="health"
    )

    @app.get("/health")
    def health() -> ResponseReturnValue:
        return {"status": "up"}

    @app.post("/contacts")
    def remember() -> ResponseReturnValue:
        """The checkout hands over the address at the start of the order, so that its own database never holds it."""
        body = request.get_json(silent=True) or {}
        order_id, email = body.get("order_id"), body.get("email")
        if not isinstance(order_id, str) or not isinstance(email, str) or "@" not in email:
            return {"error": "order_id and email required"}, 400
        store.remember(order_id, email)
        return {"order_id": order_id}, 201

    @app.post("/emails")
    def send() -> ResponseReturnValue:
        """Sends the one email of an order. Safe to repeat: a second request for the same order sends nothing."""
        body = request.get_json(silent=True) or {}
        order_id, kind = body.get("order_id"), body.get("kind")
        if not isinstance(order_id, str) or kind not in EMAIL_KINDS:
            return {"error": f"order_id and a kind of {list(EMAIL_KINDS)} required"}, 400
        with signals.sending(order_id, kind):
            result = store.send(order_id, kind)
            if result == "sent":
                signals.sent(order_id, kind)
            elif result == "repeated":
                signals.repeated(order_id)
        return {"result": result}, {"sent": 201, "repeated": 200, "unknown": 404}[result]

    @app.get("/emails")
    def sent() -> ResponseReturnValue:
        """What went out, without any address. For the test scripts."""
        return store.sent()

    return app
