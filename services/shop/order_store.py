"""The database of the checkout: the orders, and what still has to be done for them: messages, cancellations, emails."""

from __future__ import annotations

import json

from shop.database import Database
from shop.order_queue import Message


class OrderStore(Database):
    """The orders and their follow-up work are in the same database, so one transaction covers both."""

    tables = """
    CREATE TABLE IF NOT EXISTS orders (
        id TEXT PRIMARY KEY, amount_cents INTEGER NOT NULL, status TEXT NOT NULL, trace TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS outbox (position INTEGER PRIMARY KEY, message TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS cancellations (order_id TEXT PRIMARY KEY, trace TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS emails (order_id TEXT PRIMARY KEY, kind TEXT NOT NULL, trace TEXT NOT NULL);
    """

    def save_open(self, order_id: str, amount_cents: int, trace: dict[str, str]) -> None:
        """Before the payment, so that a crash cannot lose a paid order. Card and email are never stored."""
        with self.transaction() as database:
            database.execute("INSERT INTO orders VALUES (?, ?, 'open', ?)", (order_id, amount_cents, json.dumps(trace)))

    def finish(self, order_id: str, outcome: str, trace: dict[str, str], cancel: bool = False) -> None:
        """The result of the payment and what follows from it: the message for shipping, or `cancel` for the payment,
        and the email to the customer. There is never one without the other. An order is finished only once.
        """
        with self.transaction() as database:
            changed = database.execute(
                "UPDATE orders SET status = ? WHERE id = ? AND status = 'open'", (outcome, order_id)
            ).rowcount
            if not changed:
                return
            if outcome == "paid":
                message = {"order_id": order_id, **trace}
                database.execute("INSERT INTO outbox (message) VALUES (?)", (json.dumps(message),))
            if cancel:
                # "You pay nothing" is only true once payments confirms it, so the email waits for the cancellation
                database.execute("INSERT INTO cancellations VALUES (?, ?)", (order_id, json.dumps(trace)))
            else:
                kind = "confirmed" if outcome == "paid" else "failed"
                database.execute("INSERT INTO emails VALUES (?, ?, ?)", (order_id, kind, json.dumps(trace)))

    def cancellations(self) -> dict[str, dict[str, str]]:
        """Failed orders whose payment still has to be cancelled, with their trace."""
        with self.transaction() as database:
            rows = database.execute("SELECT order_id, trace FROM cancellations ORDER BY rowid").fetchall()
        return {order_id: json.loads(trace) for order_id, trace in rows}

    def cancelled(self, order_id: str) -> None:
        """The cancellation is confirmed: now the customer can be told that the order costs nothing."""
        with self.transaction() as database:
            database.execute(
                "INSERT OR IGNORE INTO emails SELECT order_id, 'failed', trace FROM cancellations WHERE order_id = ?",
                (order_id,),
            )
            database.execute("DELETE FROM cancellations WHERE order_id = ?", (order_id,))

    def emails(self) -> dict[str, tuple[str, dict[str, str]]]:
        """Orders whose customer gets an email and has not got it yet: kind and trace."""
        with self.transaction() as database:
            rows = database.execute("SELECT order_id, kind, trace FROM emails ORDER BY rowid").fetchall()
        return {order_id: (kind, json.loads(trace)) for order_id, kind, trace in rows}

    def emailed(self, order_id: str) -> None:
        with self.transaction() as database:
            database.execute("DELETE FROM emails WHERE order_id = ?", (order_id,))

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
