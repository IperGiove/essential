"""Async SQLite with dataclasses as tables, built on SQLAlchemy 2.0 Core.

What programs import; the code is in `esuls._db`, a module for each concern, listed
in its docstring. In short:

  - Each file has a pool of readers and, for each event loop, a connection that writes,
    in WAL mode, shared by every AsyncDB on it. They are synchronous: bounded work runs
    on the event loop, what may read a whole table in a thread.
  - Writers take turns: the tasks of an event loop on a lock, event loops and processes
    in a queue in the kernel. All of them wait on the event loop, up to 30 s.
  - Point reads and writes run statements compiled once per shape, on the sqlite3
    connection; writes that find the file busy are committed in groups.
  - The disk is waited for in threads: fsyncs, shared by the commits of the moment,
    and checkpoints.
"""
from typing import Any

from ._db import PARTS as _PARTS
from ._db.asyncdb import AsyncDB
from ._db.block import ConnLike
from ._db.common import utcnow
from ._db.migrations import discover_migrations
from ._db.models import (
    BaseModel,
    IdModel,
    IntIdModel,
    SchemaType,
    TimestampedIntModel,
    TimestampedModel,
)

__all__ = [
    "AsyncDB", "BaseModel", "ConnLike", "IdModel", "IntIdModel", "SchemaType",
    "TimestampedIntModel", "TimestampedModel", "discover_migrations", "utcnow",
]


def __getattr__(name: str) -> Any:
    """The rest, wherever it is: tests, and programs that import a private name."""
    for part in _PARTS:
        if name in vars(part):
            return vars(part)[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
