"""The database of the checkout: the orders, and what still has to be done for them: messages and cancellations."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from shop.order_queue import Message

TABLES = """
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY, amount_cents INTEGER NOT NULL, status TEXT NOT NULL, trace TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (position INTEGER PRIMARY KEY, message TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cancellations (order_id TEXT PRIMARY KEY, trace TEXT NOT NULL);
"""


class OrderStore:
    """SQLite keeps the example small. What matters is that the orders and the outbox are in the same database."""

    def __init__(self, path: str | Path) -> None:
        self.path = path
        with self.transaction() as database:
            database.executescript(TABLES)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Everything inside is saved, or nothing. One connection each, because requests and relay are threads."""
        with closing(sqlite3.connect(self.path)) as database, database:
            yield database

    def save_open(self, order_id: str, amount_cents: int, trace: dict[str, str]) -> None:
        """Before the payment, so that a crash cannot lose a paid order. Card and email are never stored."""
        with self.transaction() as database:
            database.execute("INSERT INTO orders VALUES (?, ?, 'open', ?)", (order_id, amount_cents, json.dumps(trace)))

    def finish(self, order_id: str, outcome: str, trace: dict[str, str], cancel: bool = False) -> None:
        """The result of the payment and what follows from it: the message for shipping, or `cancel` for the payment.
        There is never one without the other. An order is finished only once.
        """
        with self.transaction() as database:
            changed = database.execute(
                "UPDATE orders SET status = ? WHERE id = ? AND status = 'open'", (outcome, order_id)
            ).rowcount
            if changed and outcome == "paid":
                message = {"order_id": order_id, **trace}
                database.execute("INSERT INTO outbox (message) VALUES (?)", (json.dumps(message),))
            elif changed and cancel:
                database.execute("INSERT INTO cancellations VALUES (?, ?)", (order_id, json.dumps(trace)))

    def cancellations(self) -> dict[str, dict[str, str]]:
        """Failed orders whose payment still has to be cancelled, with their trace."""
        with self.transaction() as database:
            rows = database.execute("SELECT order_id, trace FROM cancellations ORDER BY rowid").fetchall()
        return {order_id: json.loads(trace) for order_id, trace in rows}

    def cancelled(self, order_id: str) -> None:
        with self.transaction() as database:
            database.execute("DELETE FROM cancellations WHERE order_id = ?", (order_id,))

    def open_orders(self) -> dict[str, dict[str, str]]:
        """Orders whose payment has no result yet, with their trace."""
        with self.transaction() as database:
            rows = database.execute("SELECT id, trace FROM orders WHERE status = 'open'").fetchall()
        return {order_id: json.loads(trace) for order_id, trace in rows}

    def next_unsent(self) -> tuple[int, Message] | None:
        """The oldest message that was not sent yet."""
        with self.transaction() as database:
            row = database.execute("SELECT position, message FROM outbox ORDER BY position LIMIT 1").fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def sent(self, position: int) -> None:
        with self.transaction() as database:
            database.execute("DELETE FROM outbox WHERE position = ?", (position,))

    def unsent(self) -> int:
        with self.transaction() as database:
            return int(database.execute("SELECT count(*) FROM outbox").fetchone()[0])
