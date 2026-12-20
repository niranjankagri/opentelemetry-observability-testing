"""The database of the payments service: what was charged, cancelled and refunded."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from shop.database import Database


class PaymentStore(Database):
    """Must survive a restart: a service that forgets a payment confirms its cancellation and refunds nothing."""

    tables = """
    CREATE TABLE IF NOT EXISTS payments (
        order_id TEXT PRIMARY KEY, outcome TEXT NOT NULL, cancelled INTEGER DEFAULT 0, refunded INTEGER DEFAULT 0
    );
    """

    def __init__(self, path: str | Path) -> None:
        super().__init__(path)
        with self.transaction() as database:
            # Interrupted by a crash before the card was charged
            database.execute("UPDATE payments SET outcome = 'unavailable' WHERE outcome = 'processing'")

    def start(self, order_id: str) -> bool:
        """False when the order is known already: it was cancelled before the payment came, or it was paid."""
        with self.transaction() as database:
            added = database.execute(
                "INSERT OR IGNORE INTO payments (order_id, outcome) VALUES (?, 'processing')", (order_id,)
            )
            return added.rowcount == 1

    def finish(self, order_id: str, outcome: str) -> bool:
        """Saves the result. True when the payment was cancelled in the meantime and is refunded now."""
        with self.transaction() as database:
            database.execute("UPDATE payments SET outcome = ? WHERE order_id = ?", (outcome, order_id))
            return refund(database, order_id)

    def cancel(self, order_id: str) -> bool:
        """Remembers the cancellation, also of an order that is not known yet. True when it is refunded now."""
        with self.transaction() as database:
            database.execute(
                "INSERT INTO payments (order_id, outcome, cancelled) VALUES (?, 'cancelled', 1) "
                "ON CONFLICT (order_id) DO UPDATE SET cancelled = 1",
                (order_id,),
            )
            return refund(database, order_id)

    def outcome(self, order_id: str) -> str | None:
        with self.transaction() as database:
            row = database.execute("SELECT outcome FROM payments WHERE order_id = ?", (order_id,)).fetchone()
        return row[0] if row else None


def refund(database: sqlite3.Connection, order_id: str) -> bool:
    """The one rule: charged, cancelled, and not refunded yet. Both callers have written before, so the database is
    locked for them, and only one of two simultaneous callers can find the rule fulfilled.
    """
    changed = database.execute(
        "UPDATE payments SET refunded = 1 WHERE order_id = ? AND outcome = 'authorized' AND cancelled AND NOT refunded",
        (order_id,),
    )
    return changed.rowcount == 1
