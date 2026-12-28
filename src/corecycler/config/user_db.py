"""SQLite for files in the user's folders.

SQLite makes its log and journal files next to the database at the first change,
long after opening it. A sudo run must make those with the user's own rights too,
else a link the user placed there would let root write somewhere else.
"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

from corecycler.config.paths import as_user

if TYPE_CHECKING:
    from pathlib import Path


class UserConnection(sqlite3.Connection):
    def execute(self, *args):
        with as_user():
            return super().execute(*args)

    def executemany(self, *args):
        with as_user():
            return super().executemany(*args)

    def executescript(self, *args):
        with as_user():
            return super().executescript(*args)

    def commit(self) -> None:
        with as_user():
            super().commit()

    def close(self) -> None:
        with as_user():
            super().close()


def connect(path: str | Path, **options) -> sqlite3.Connection:
    with as_user():
        return sqlite3.connect(path, factory=UserConnection, **options)
