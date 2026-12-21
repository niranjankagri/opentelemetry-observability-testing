"""The carrier service: a stand-in for a parcel service. It creates the parcel of an order once, however often asked."""

from __future__ import annotations

import os
import time

from flask import Flask, request
from flask.typing import ResponseReturnValue
from opentelemetry.instrumentation.flask import FlaskInstrumentor

from shop.database import Database
from shop.signals import CarrierSignals
from shop.telemetry import Telemetry


class CarrierStore(Database):
    """One row per parcel. The order id is the key, so a second parcel for the same order cannot exist."""

    tables = "CREATE TABLE IF NOT EXISTS parcels (order_id TEXT PRIMARY KEY);"

    def create(self, order_id: str) -> bool:
        """True when the parcel is new, False when the order has one already."""
        with self.transaction() as database:
            return bool(database.execute("INSERT OR IGNORE INTO parcels VALUES (?)", (order_id,)).rowcount)

    def parcels(self) -> list[str]:
        with self.transaction() as database:
            return [row[0] for row in database.execute("SELECT order_id FROM parcels ORDER BY rowid")]


def create_app(telemetry: Telemetry | None = None, store: CarrierStore | None = None) -> Flask:
    """Builds the service. Tests pass their own telemetry and store; the container uses OTLP and a file."""
    telemetry = telemetry or Telemetry.otlp("carrier")
    signals = CarrierSignals(telemetry)
    store = store or CarrierStore(os.environ.get("CARRIER_STORE_PATH", "carrier.db"))
    # The crash run: the parcel exists, but shipping does not know it yet. Exactly the moment a crash used to cost twice
    slow_answer = float(os.environ.get("SLOW_PARCEL_SECONDS", "0"))

    app = Flask("carrier")
    app.extensions["shutdown"] = telemetry.shutdown
    FlaskInstrumentor().instrument_app(
        app, tracer_provider=telemetry.tracers, meter_provider=telemetry.meters, excluded_urls="health"
    )

    @app.get("/health")
    def health() -> ResponseReturnValue:
        return {"status": "up"}

    @app.post("/parcels")
    def create() -> ResponseReturnValue:
        """Safe to repeat: 201 for a new parcel, 200 when the order has one already, and nothing is created twice."""
        order_id = (request.get_json(silent=True) or {}).get("order_id")
        if not isinstance(order_id, str):
            return {"error": "order_id required"}, 400
        if not store.create(order_id):
            return {"order_id": order_id}, 200
        signals.created()
        time.sleep(slow_answer)
        return {"order_id": order_id}, 201

    @app.get("/parcels")
    def parcels() -> ResponseReturnValue:
        """The order ids of all parcels. For the test scripts."""
        return {"parcels": store.parcels()}

    return app
