"""
Async SQLite layer built on SQLAlchemy 2.0 Core.

Public API and dataclass-as-schema ergonomics preserved from the prior
custom implementation; internals delegate to SQLA Core for SQL building,
parameter binding, type roundtripping, and connection pooling.

SQLite-specific concerns kept custom:
  - Write serialisation lock (SQLite is single-writer)
  - The wait for another process's write lock runs on the event loop
    (writer `busy_timeout=0` + `_begin_immediate`), with a 30 s deadline
  - Processes writing to one file queue for it in the kernel (`_Turn`)
  - Point writes on precompiled statements, committed in groups when they
    queue (`_FastStmt`, `_drain_writes`); `synchronous` NORMAL or FULL,
    FULL fsyncing the WAL once per group of commits (`_durability_ticket`)
  - `get_by_id` and bounded `find` on SELECTs compiled once per shape
    (`_FastRead`), with SQLAlchemy's type processors
  - BUSY/LOCKED retry policy with exponential backoff
  - PRAGMA setup via SQLA `connect` event hook (foreign_keys=ON, WAL,
    mmap_size, temp_store=MEMORY, wal_autocheckpoint, ...)
  - Per-event-loop engine registry (a single AsyncDB instance survives
    multiple `asyncio.run()` calls without `bound to a different event loop`)
  - WAL checkpoints in a thread, under the write lock, instead of inside a
    COMMIT on the event loop (`_run_checkpoint`), and fsyncs of the WAL
    between them (`_sync_wal`)
  - `transaction()` runs point writes on the sqlite3 connection, and brings in
    SQLAlchemy's for anything else (`_TransactionConn`)
  - PRAGMA optimize + wal_checkpoint(TRUNCATE) on close, in a thread too
  - Two-engine model: StaticPool writer (single conn; lock pre-serialises)
    + pooled reader (pool_size=4 for concurrent WAL reads)
  - One shared `MetaData` per database FILE (`_shared_table`), so a
    `foreign_key` declared on one AsyncDB can resolve a table declared on
    another — the file being the only boundary inside which SQLite can hold
    a constraint at all

The code is in `esuls._db`, a module for each concern; this one is what programs
import.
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
    """The rest, wherever it is: this was all one module up to 0.32."""
    for part in _PARTS:
        if name in vars(part):
            return vars(part)[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
