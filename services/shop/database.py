"""The part that the databases of the services have in common."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path


class Database:
    """One SQLite file. It keeps the example small; what matters is that it survives a restart of the service."""

    # The CREATE TABLE statements of a subclass
    tables = ""

    def __init__(self, path: str | Path) -> None:
        self.path = path
        with self.transaction() as database:
            database.executescript(self.tables)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Everything inside is saved, or nothing. One connection each, because the services use several threads."""
        with closing(sqlite3.connect(self.path)) as database, database:
            yield database
