"""The database of the checkout: paid orders, and the messages about them that still have to be sent (outbox)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from shop.order_queue import Message

TABLES = """
CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, amount_cents INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS outbox (position INTEGER PRIMARY KEY, message TEXT NOT NULL);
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

    def save_paid(self, order_id: str, amount_cents: int, message: Message) -> None:
        """The order and its message together: there is never one without the other."""
        with self.transaction() as database:
            database.execute("INSERT INTO orders VALUES (?, ?)", (order_id, amount_cents))
            database.execute("INSERT INTO outbox (message) VALUES (?)", (json.dumps(message),))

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
