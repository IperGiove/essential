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
"""
import asyncio
import base64
import collections
import concurrent.futures
import contextlib
import contextvars
import dataclasses
import decimal
import enum
import functools
import importlib.util
import inspect
import itertools
import json
import math
import os
import queue
import random
import re
import sqlite3
import struct
import sys
import threading
import types
import urllib.parse
import uuid
import warnings
import weakref
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path
from time import monotonic
from typing import (
    Annotated,
    Any, AsyncIterator, Awaitable, Callable, Dict, Generic, List, Optional,
    Literal, Tuple, Type, TypeVar, Union, get_args, get_origin, get_type_hints,
)

from loguru import logger
from sqlalchemy import (
    Boolean, CheckConstraint,
    bindparam, Column, Date, DateTime, Float, ForeignKey, Index, Integer,
    LargeBinary, MetaData, Numeric, Table, Text, UniqueConstraint, and_, delete,
    event, func, literal, literal_column, select, text, type_coerce, update, case,
)
from sqlalchemy import cast as sa_cast
from sqlalchemy import create_engine
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.dialects.sqlite import dialect as _sqlite_dialect
from sqlalchemy.engine import URL, Connection, Engine
from sqlalchemy.engine.cursor import (
    BufferedRowCursorFetchStrategy, CursorFetchStrategy, FullyBufferedCursorFetchStrategy,
)
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql import operators as sa_operators
from sqlalchemy.sql.elements import BindParameter, ClauseElement, ColumnElement, TextClause
from sqlalchemy.types import NullType, TypeDecorator
import sqlalchemy.exc as sa_exc


# ─── transport-level encoding for BaseModel.to_dict / from_dict ──────────
#
# Used when models are shipped over JSON (cache APIs, IPC). The DB layer
# uses TypeDecorators instead — these two paths are intentionally separate.

_B64_PREFIX = "b64:"


def _get_union_origin(tp):
    """Return Union/UnionType if `tp` is a Union (any form), else None.

    Handles both `typing.Optional[X]` / `Union[...]` and PEP 604 `X | None`
    (which has origin `types.UnionType`, not `typing.Union`).
    """
    if tp is None:
        return None
    if getattr(tp, "__origin__", None) is Union:
        return Union
    if isinstance(tp, types.UnionType):
        return types.UnionType
    return None


def _is_bytes_field(ftype) -> bool:
    """True for `bytes`, `Optional[bytes]`, and `bytes | None`."""
    if ftype is bytes:
        return True
    if _get_union_origin(ftype) is not None:
        return bytes in getattr(ftype, "__args__", ())
    return False


def _unwrap_optional(tp):
    """Drop NoneType from a Union and return the lone remaining arg, if any.

    Returns `tp` unchanged when it's not a Union or has multiple non-None args.
    """
    if _get_union_origin(tp) is None:
        return tp
    args = [a for a in getattr(tp, "__args__", ()) if a is not type(None)]
    if len(args) == 1:
        return args[0]
    return tp


def _resolve_alias(tp):
    """The type a `NewType` or a `type X = ...` alias stands for.

    Neither is a class, so both fell through to the JSON fallback: `Cents =
    NewType("Cents", int)` was stored as text and compared as text, 10 < 9
    (the 0.23.1 audit, C6). An `Annotated` in one too: `get_type_hints` takes
    off only those it sees, and `type Money = Annotated[Decimal, "EUR"]` was
    JSON still (the audit of 0.30.0).
    """
    for _ in range(16):
        if hasattr(tp, "__supertype__"):            # NewType
            tp = tp.__supertype__
        elif type(tp).__name__ == "TypeAliasType":  # PEP 695
            tp = tp.__value__
        elif get_origin(tp) is Annotated:
            tp = tp.__origin__
        else:
            break
    return tp


_VALID_IDENTIFIER = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def _validate_identifier(name: str) -> str:
    """Reject SQL identifiers that don't match `[a-zA-Z_][a-zA-Z0-9_]*`.

    The schema-column whitelist on AsyncDB is the primary defence; this
    second gate exists so the table_name argument (which isn't a schema
    column) is still validated.
    """
    if not _VALID_IDENTIFIER.match(name):
        raise ValueError(f"Invalid SQL identifier: {name!r}")
    return name


# ─── retry classification ────────────────────────────────────────────────

_RETRYABLE_SQLITE_CODES = frozenset({sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})


def _is_sqlite_busy(exc: BaseException) -> bool:
    """True if `exc` is a transient SQLite contention error worth retrying.

    SQLA wraps `sqlite3.OperationalError` in `sa_exc.OperationalError` with
    the original DBAPI exception under `.orig`. We inspect both layers.
    """
    inner = getattr(exc, "orig", None) or exc
    code = getattr(inner, "sqlite_errorcode", None)
    if code in _RETRYABLE_SQLITE_CODES:
        return True
    # Its own text: SQLAlchemy's has the SQL and the values as well, and a
    # value saying "database is locked" ran a failed batch three times (the
    # audit of 0.30.0).
    msg = str(inner).lower()
    return "database is locked" in msg or "database is busy" in msg


_STALE_CONNECTION_TYPES: tuple[type, ...] = (
    sa_exc.ResourceClosedError,
    sa_exc.DisconnectionError,
    sa_exc.InvalidRequestError,
)


def _is_stale_connection(exc: BaseException) -> bool:
    """True if `exc` indicates the pooled connection is dead.

    Prefers SQLA's typed exceptions (`ResourceClosedError`,
    `DisconnectionError`, `InvalidRequestError`); falls back to string
    match on the wrapped DBAPI error for cases that don't surface a
    typed SQLA exception (e.g. raw aiosqlite errors leaking through).
    """
    if isinstance(exc, _STALE_CONNECTION_TYPES):
        return True
    inner = getattr(exc, "orig", None) or exc
    if isinstance(inner, sqlite3.Error) and not isinstance(inner, sqlite3.ProgrammingError):
        return False                    # "UNIQUE constraint failed: t.closed_at"
    msg = str(inner).lower()
    return "closed" in msg or "no active connection" in msg


def _db_closed(exc: BaseException) -> bool:
    """A DATABASE error saying a connection was closed under us.

    `_is_stale_connection` alone matches any exception whose text says
    "closed": a `ValueError("market closed")` raised by the caller's own code
    inside `transaction()` used to throw away the file's engines under every
    other task, and a durable commit running meanwhile skipped its fsync (the
    0.23.1 audit, B6). A transaction SQLite rolled back by itself is not a
    closed connection either.
    """
    return (
        isinstance(exc, (sa_exc.SQLAlchemyError, sqlite3.Error))
        and _LOST not in str(exc)
        and _is_stale_connection(exc)
    )


def utcnow() -> datetime:
    """Timezone-aware UTC `now`.

    The canonical clock for everything in this module: `BaseModel` /
    `TimestampedModel` / `TimestampedIntModel` defaults, `_item_to_row`,
    `update_fields`. Public so callers that build their own
    `TimestampedXxxModel`-style bases can stay consistent.

    Centralised so a future swap (e.g. injectable clock for testing) only
    touches this one symbol.
    """
    return datetime.now(timezone.utc)


# Backward-compat alias for any internal/vendored code still importing the
# private name; new call sites should use `utcnow` directly.
_utcnow = utcnow


# Pairs of SQL type names that SQLite treats as functionally interchangeable
# (same type affinity). The drift detector uses this to avoid false-positive
# warnings when a live table was created with one of these names by an
# older version of the code (or by hand) and the dataclass would now
# declare the other.
#
#   BOOLEAN <-> INTEGER : both have NUMERIC affinity; bool is stored as
#                         0/1 either way. An older table built with
#                         `Integer` for a bool field is functionally
#                         identical to a fresh one built with `Boolean`.
#   DATETIME <-> TEXT   : we now store datetimes via _UTCDateTimeDecorator
#                         (TEXT), but older code used `DateTime(timezone=True)`
#                         which rendered as DATETIME.
#   VARCHAR  <-> TEXT   : SQLA's `String` without length renders VARCHAR;
#                         our `Text` renders TEXT. Both have TEXT affinity.
_EQUIVALENT_TYPES: frozenset[frozenset[str]] = frozenset({
    frozenset({"BOOLEAN", "INTEGER"}),
    frozenset({"DATETIME", "TEXT"}),
    frozenset({"VARCHAR", "TEXT"}),
})


def _normalise_sql_type(t: str) -> str:
    """Reduce a SQL type declaration to a comparable head token.

    Strips length / precision parens (`VARCHAR(36)` → `VARCHAR`) and
    multi-word modifiers (`UNSIGNED INTEGER` → `UNSIGNED`), then
    uppercases. Returns "" for falsy input.
    """
    if not t:
        return ""
    head = t.split("(", 1)[0].strip().split()[0]
    return head.upper()


def _types_equivalent(live: str, declared: str) -> bool:
    """True if two SQL type names compare equal under SQLite's affinity rules.

    Both inputs are normalised via `_normalise_sql_type` (strips
    `(length)` parens, takes the first whitespace-separated token,
    uppercases). The `_EQUIVALENT_TYPES` map then declares a small set
    of "same-affinity" pairs the drift detector should treat as equal.
    """
    a = _normalise_sql_type(live)
    b = _normalise_sql_type(declared)
    if a == b:
        return True
    return frozenset({a, b}) in _EQUIVALENT_TYPES


# ─── engines (process-global, SYNCHRONOUS) + per-loop locks ──────────────
#
# The engines are SQLAlchemy's SYNCHRONOUS engines, and the public API stays
# `async def`. That combination is deliberate, and it is where most of this
# layer's speed comes from.
#
# A local SQLite query is not I/O in any sense asyncio cares about: measured on
# a warm page cache, a point SELECT is **4 microseconds**. Reaching it through
# the async stack cost 247 — aiosqlite hands the statement to a worker thread
# and back (one full event-loop yield per statement), and SQLA's async layer
# bridges every call through greenlets on top. Both exist to keep the loop free
# during a wait that, here, does not exist: the loop was being suspended for
# 4 microseconds of work and 240 of ceremony.
#
# So the driver work happens inline, on the loop, and the awaitable surface is
# kept for the callers (and because the operations that CAN be slow still need
# it). The contract that keeps this honest is bounded work — see
# `AsyncDB._in_thread`: anything that can touch a whole table (fetch_all,
# stream, aggregate, unfiltered scans, batch writes) is off-loaded to a thread;
# anything bounded by a primary key, an index or a LIMIT runs inline.
#
# Engines are process-global because a synchronous engine has no event loop to
# be bound to — which also removes the "bound to a different event loop" class
# of failure the per-loop registry existed to work around. What still binds to
# a loop is `asyncio.Lock`, so the write locks stay per-loop.

_engines_by_path: "dict[str, tuple[Engine, Engine]]" = {}
_initialized_dbs: "set[str]" = set()
_db_state_guard = threading.Lock()

# One MetaData per database FILE, shared by every AsyncDB pointing at it.
#
# It has to be shared, and the reason is foreign keys. SQLAlchemy resolves
# `ForeignKey("parent.id")` by looking `parent` up in the SAME MetaData as the
# child, so with a MetaData per AsyncDB — the natural shape here, one instance
# per table — a cross-table FK could never resolve and DDL died with
# `NoReferencedTableError`. The `foreign_key` field metadata was effectively
# undeclarable in the only layout the library encourages.
#
# The file is the right boundary and not a compromise: SQLite cannot express a
# constraint across two database files any more than it can make a transaction
# atomic across them, so two tables that can reference each other are exactly
# two tables in one file.
#
# Kept while an AsyncDB object of the file exists, open or closed, and no
# longer (`_sweep_files`): one database per tenant left 40 KB per file in the
# process for good (found re-running the audit on 0.27.0).
_metadata_by_path: "dict[str, MetaData]" = {}
# (path, table_name) → the schema class that registered it, so a second AsyncDB
# claiming the same table can be told apart from a re-import of the same one.
_table_owners: "dict[tuple[str, str], type]" = {}


def _shared_table(db_path: Path, table_name: str, schema_class: type) -> tuple[MetaData, Table]:
    """The MetaData for `db_path` and this schema's Table inside it.

    Re-declaring a table is normal and has two shapes, both supported:

      * the SAME schema class again — a module imported twice, a fixture
        rebuilt. The Table already there is returned, so the two AsyncDB
        instances share one object instead of fighting over the name. The test
        is identity, not shape: see the note at the rebuild below.
      * a DIFFERENT schema on the same table — which is what schema DRIFT
        looks like from inside one process: a dataclass that gained a column
        since the table was created. The new declaration REPLACES the old one
        in the MetaData, because it is the one describing what the caller now
        wants; the retrofit path (`ALTER TABLE ADD COLUMN` + the drift check)
        is what reconciles it with the live database.

    Replacing rather than refusing keeps the second case working, and it is
    also the honest default: before the MetaData was shared, each AsyncDB
    silently had its own view of the table anyway, so "the newest declaration
    describes the table" is what the library already did — only now the other
    tables on this file can see it, which is the whole point.
    """
    key = str(db_path)
    with _db_state_guard:
        metadata = _metadata_by_path.get(key)
        if metadata is None:
            metadata = _metadata_by_path[key] = MetaData()

        existing = metadata.tables.get(table_name)
        if existing is not None:
            if _table_owners.get((key, table_name)) is schema_class:
                return metadata, existing
            # A DIFFERENT class: rebuild, always. Comparing the two by column
            # names would look like a safe shortcut and is not — v1 and v2 of a
            # schema routinely have identical columns and differ only in the
            # field metadata (`index`, `unique`), which lives in the Table's
            # indexes rather than its columns. Reusing v1's Table there means
            # the declared index is never created and the constraint reads as
            # enforced while duplicates keep being accepted.
            logger.debug(
                f"table {table_name!r} on {key} re-declared by "
                f"{schema_class.__name__}; the previous declaration is replaced"
            )
            metadata.remove(existing)

        table = _table_from_schema(metadata, table_name, schema_class)
        _table_owners[(key, table_name)] = schema_class
        return metadata, table


# AsyncDB objects alive per file, and the files one of them has just left.
_objects_by_path: "dict[str, int]" = {}
_gone_paths: "collections.deque[str]" = collections.deque()


def _sweep_files() -> None:
    """Forget what the process keeps for a file no AsyncDB object refers to
    any more, and that is closed. Called from `AsyncDB()` and `close()`, not
    from the finalizer: that one runs wherever the GC does, under the guard
    too."""
    while _gone_paths:
        try:
            path = _gone_paths.popleft()
        except IndexError:
            return
        with _db_state_guard:
            left = _objects_by_path.get(path, 0) - 1
            if left > 0:
                _objects_by_path[path] = left
                continue
            _objects_by_path.pop(path, None)
            if path in _engines_by_path:
                continue                # dropped without close(): still open
            _metadata_by_path.pop(path, None)
            for key in [k for k in _table_owners if k[0] == path]:
                del _table_owners[key]
            if not _users_by_path.get(path, True):
                _users_by_path.pop(path, None)
            # Not `_synchronous_by_path`: an AsyncDB made later without a
            # mode takes the file's, and forgetting a FULL would make it NORMAL.
            _dates_checked.difference_update([m for m in _dates_checked if m[0] == path])


_db_state_by_loop: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict]" = (
    weakref.WeakKeyDictionary()
)

# The AsyncDB instances using each file: `close()` disposes the file's
# connections only when the last of them closes. One instance per table is the
# layout the library encourages, and the engines are one per file: a request
# doing `async with AsyncDB(...)` used to dispose the writer under every other
# instance's transaction or batch. Up to 0.22.0 that failed the transaction,
# from 0.23.0 it committed half of it; a batch in its thread could also commit
# in part, or crash the process (the 0.23.1 audit, A1). An instance that is
# garbage collected without `close()` leaves the set by itself.
_users_by_path: "dict[str, weakref.WeakSet]" = {}
# (file, table) whose dates this process has looked at, and rewritten if need be;
# those being looked at (`_Look`), and the tasks that wait for it and rewrite
# (`AsyncDB._check_dates_once`).
_dates_checked: "set[tuple[str, str]]" = set()
_dates_looks: "dict[tuple[str, str], _Look]" = {}
_dates_tasks: "dict[tuple[str, str], weakref.ref]" = {}
# What the last `close()` waits for them before it stops them.
_DATES_GRACE = 0.02


class _Look:
    """Which of some queries find a row: read in a thread of its own, on a
    connection of its own.

    Of its own so that it outlives the loop that asked: in a program with one
    `asyncio.run()` per operation each one cancelled the look the last had
    begun, and dates with an offset were never rewritten (the audit of
    0.30.0). And so that `close()` can end it: SQLite interrupts a query.
    """

    def __init__(self, path: str, queries: "list[tuple[Any, str]]"):
        self.path, self.queries = path, queries
        self.found: "concurrent.futures.Future" = concurrent.futures.Future()
        self.stopped = False
        self.dbapi: Optional[sqlite3.Connection] = None
        self.thread = threading.Thread(target=self._run, name="esuls-look")
        self.thread.start()

    def _run(self) -> None:
        self.found.set_running_or_notify_cancel()
        try:
            self.found.set_result(self._find())
        except BaseException as e:
            self.found.set_exception(e)

    def _find(self) -> list:
        uri = "file:" + urllib.parse.quote(self.path) + "?mode=rw"
        dbapi = self.dbapi = sqlite3.connect(
            uri, uri=True, timeout=30.0, isolation_level=None, check_same_thread=False)
        try:
            dbapi.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            out = []
            for what, sql in self.queries:
                if self.stopped:
                    break
                if dbapi.execute(sql).fetchone() is not None:
                    out.append(what)
            return out
        finally:
            dbapi.close()

    def stop(self) -> None:
        """End it, and wait until its connection is closed. In a thread."""
        self.stopped = True
        while self.thread.is_alive():
            if self.dbapi is not None:
                with contextlib.suppress(sqlite3.Error):    # closed already
                    self.dbapi.interrupt()
            self.thread.join(0.01)


async def _end_date_checks(key: str) -> None:
    """Before the last `close()`: nothing of them may use the file after it.
    They get a moment first: in a program that opens, writes and closes they
    would never finish."""
    here = asyncio.get_running_loop()
    tasks = []
    for mark in [m for m in list(_dates_tasks) if m[0] == key]:
        ref = _dates_tasks.pop(mark, None)
        task = None if ref is None else ref()
        if task is not None and not task.done():
            tasks.append(task)
    mine = [t for t in tasks if t.get_loop() is here]
    if mine:
        _, mine = await asyncio.wait(mine, timeout=_DATES_GRACE)
    for task in tasks:
        if task.get_loop() is not here:
            # Not waited for: its loop may never run again, and one that is
            # closed refused, with the file left open (the audit of 0.30.0).
            with contextlib.suppress(RuntimeError):
                task.get_loop().call_soon_threadsafe(task.cancel)
    for task in mine:
        task.cancel()
    for mark in [m for m in list(_dates_looks) if m[0] == key]:
        look = _dates_looks.pop(mark, None)
        if look is not None:
            look.stopped = True
            if look.thread.is_alive():
                await _own_thread_to_the_end(look.stop)
    if mine:
        await asyncio.wait(mine)


def _db_loop_state() -> dict:
    """Return per-loop lock state.

    Keys:
      - "locks"            dict[str, _WriteLock]     per-db-path write lock
      - "lock_owners"      dict[str, asyncio.Task]   task inside `transaction()`
      - "queues"           dict[str, _WriteQueue]    per-db-path point writes
      - "init_locks"       dict[str, asyncio.Lock]   serialise schema init, per file
      - "read_conns"       dict[str, Connection]     shared read connection
      - "fsyncs"           dict[str, _FsyncRounds]   fsyncs of durable commits
      - "checkpoints"      dict[str, _Checkpoints]   background WAL checkpoints

    The state goes when the loop ends (`_forget_loop`).
    """
    loop = asyncio.get_running_loop()
    with _db_state_guard:
        state = _db_state_by_loop.get(loop)
        if state is not None:
            return state
        state = {
            "locks": {}, "lock_owners": {}, "queues": {},
            "init_locks": {}, "read_conns": {}, "fsyncs": {},
            "checkpoints": {},
        }
        _db_state_by_loop[loop] = state
        # Loops closed without `shutdown_asyncgens()` (`run_until_complete`
        # then `close()`) never ran `_forget_loop`: 200 of them kept 600
        # descriptors (found re-running the audit on 0.27.0).
        closed = [old for old in _db_state_by_loop if old is not loop and old.is_closed()]
    for old in closed:
        _forget_loop(weakref.ref(old))
    # Outside the guard: starting the generator calls the loop's hook.
    state["end"] = end = _when_the_loop_ends(
        functools.partial(_forget_loop, weakref.ref(loop))
    )
    with contextlib.suppress(StopIteration):
        end.asend(None).send(None)          # up to its `yield`
    return state


def _let_go_in_other_loops(key: str, here) -> None:
    """In a thread, while `close()` holds the write lock: have the other loops
    close what they keep of the file, each in its own thread if it runs."""
    with _db_state_guard:
        others = [(loop, state) for loop, state in _db_state_by_loop.items() if loop is not here]
    def _drop(state: dict, done: threading.Event) -> None:
        conn = state["read_conns"].pop(key, None)
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()
        lock = state["locks"].get(key)
        if lock is not None and not lock.locked():
            lock.turn.close()
        done.set()

    asked = []
    for loop, state in others:
        if key not in state["read_conns"] and key not in state["locks"]:
            continue
        done = threading.Event()
        if loop.is_running():
            with contextlib.suppress(RuntimeError):         # closed meanwhile
                loop.call_soon_threadsafe(_drop, state, done)
                asked.append(done)
        elif not loop.is_closed():
            _drop(state, done)
    for done in asked:
        done.wait(0.5)                  # a busy loop does it later


def _forget_loop(ref: "weakref.ref") -> None:
    """When a loop ends: give back what its state holds.

    Its shared read connection above all. The state refers to the loop through
    its locks and futures, so the weak key never let go of it: every
    `asyncio.run()` that read through an instance never closed kept a reader
    connection for good, and the ninth froze 30 s on an empty pool, then
    failed (the 0.23.1 audit, B10).
    """
    loop = ref()
    if loop is None:
        return
    with _db_state_guard:
        state = _db_state_by_loop.pop(loop, None)
    if state is None:
        return
    for conn in state["read_conns"].values():
        with contextlib.suppress(Exception):
            conn.close()
    for lock in state["locks"].values():
        lock.baton.give(lock)           # a loop left with it would block the others
        lock.turn.drop()
        lock.turn.end()
        lock.turn.close()
        lock.thread.stop()


class _AwaitableConn:
    """A synchronous `Connection` that still answers `await conn.execute(...)`.

    The connection handed to `transaction()` and to a migration's `upgrade()`
    is now synchronous, but every caller in the wild writes
    `await conn.execute(text(...))` — including migration files sitting in
    other repositories, which this package cannot edit and must not break. So
    `execute` stays a coroutine function that does its work inline and hands
    back the very same `CursorResult` the async API returned (SQLAlchemy's
    async `execute` buffers into a sync result anyway, so `.fetchall()`,
    `.scalar()`, `.mappings()` and `.rowcount` behave identically).

    Everything else is proxied straight through, so `conn.begin()`,
    `conn.in_transaction()`, `conn.exec_driver_sql()` keep working.
    """

    __slots__ = ("_conn",)

    def __init__(self, conn: Connection):
        self._conn = conn

    async def execute(self, *args, **kwargs):
        return self._conn.execute(*args, **kwargs)

    async def run_sync(self, fn, *args, **kwargs):
        """Mirror of AsyncConnection.run_sync — the connection IS sync now."""
        return fn(self._conn, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._conn, name)


_LOST = "this transaction was rolled back after an earlier error"


# What a statement run in a thread reads there of its rows, at most: they stay
# in memory until the caller takes them. The rest is read as the caller goes.
_ROWS_AHEAD = 100_000
_TEXT_AHEAD = 32 << 20


class _FetchInBlock(CursorFetchStrategy):
    """How the results of a `transaction()` block are read: as they were, but
    first the rows `read_ahead()` in a thread, and all from memory once the block
    has ended (`_TransactionConn.buffer_results`)."""

    def __init__(self, cursor, how: CursorFetchStrategy):
        # Not SQLAlchemy's own buffer (`yield_per`), still empty here: rows in
        # two places, and one of them forgotten.
        self.how = (CursorFetchStrategy() if isinstance(how, BufferedRowCursorFetchStrategy)
                    else how)
        self.cursor = cursor
        self.ahead: "collections.deque" = collections.deque()

    def buffer(self) -> None:
        self._have_all([*self.ahead, *self.cursor.fetchall()])

    def _have_all(self, rows: list) -> None:
        cursor = self.cursor
        self.ahead = collections.deque()
        self.how = FullyBufferedCursorFetchStrategy(cursor, initial_buffer=rows)
        cursor.close()

    def read_ahead(self) -> None:
        rows: list = []
        size, many = 0, 1
        while len(rows) < _ROWS_AHEAD and size < _TEXT_AHEAD:
            more = self.cursor.fetchmany(many)
            rows += more
            if len(more) < many:
                return self._have_all(rows)
            # By the last one: the length of each took as long as reading them.
            size += many * sum(len(v) for v in more[-1] if isinstance(v, (str, bytes)))
            many = min(many * 2, 1000)
        self.ahead = collections.deque(rows)

    def soft_close(self, result, dbapi_cursor):
        self.how.soft_close(result, dbapi_cursor)

    def hard_close(self, result, dbapi_cursor):
        self.how.hard_close(result, dbapi_cursor)

    def yield_per(self, result, dbapi_cursor, num):
        pass                            # one at a time already

    def fetchone(self, result, dbapi_cursor, hard_close=False):
        if self.ahead:
            return self.ahead.popleft()
        return self.how.fetchone(result, dbapi_cursor, hard_close)

    def fetchmany(self, result, dbapi_cursor, size=None):
        if not self.ahead:
            return self.how.fetchmany(result, dbapi_cursor, size)
        size = size or 1
        rows = [self.ahead.popleft() for _ in range(min(size, len(self.ahead)))]
        if len(rows) < size:
            rows += self.how.fetchmany(result, dbapi_cursor, size - len(rows))
        return rows

    def fetchall(self, result, dbapi_cursor):
        rows, self.ahead = list(self.ahead), collections.deque()
        return rows + list(self.how.fetchall(result, dbapi_cursor))

    def handle_exception(self, result, dbapi_cursor, err):
        self.how.handle_exception(result, dbapi_cursor, err)


class _AnyNulls(dict):
    """NULL for whatever parameter a statement has."""
    def __missing__(self, _name):
        return None


# A step of a query plan that reads one row, or reads no table by itself.
_ONE_ROW = re.compile(
    r"SEARCH .+ USING INTEGER PRIMARY KEY \(rowid=\?\)( LEFT-JOIN)?$"
    r"|SCAN CONSTANT ROW$|USE TEMP B-TREE |((CORRELATED )?SCALAR|LIST) SUBQUERY "
)
_BY_INDEX = re.compile(r"SEARCH .+ USING (?:COVERING )?INDEX (\S+) \(([^()]*)\)( LEFT-JOIN)?$")
_DELETES_FROM = re.compile(r"\s+FROM\s+[\"\[`]?(\w+)[\"\]`]?\s", re.IGNORECASE)
_FIRST_WORD = re.compile(r"(?:\s+|--[^\n]*(?:\n|$)|/\*.*?\*/)*(\w+)", re.DOTALL)

# By file and SQL: whether the statement may read or write many rows.
_long_sql: "dict[tuple[str, str], bool]" = {}
# By file and table, in lower case: what else a write to it moves (`_moves`).
_moved: "dict[tuple[str, str], _Moves]" = {}
# A row deleted with more children than this goes in a thread.
_FEW_CHILDREN = 100


class _Moves:
    """What writing one row of a table does to the tables that refer to it:
    100,000 children gone by CASCADE held the loop 230 ms (the audit of 0.30.0)."""
    __slots__ = ("deleting", "probes", "columns", "stale")

    def __init__(self, deleting: bool, probes: tuple, columns: frozenset, stale: bool = False):
        self.stale = stale              # the schema has changed: ask again
        self.deleting = deleting        # deleting it may move many rows...
        self.probes = probes            # ...only if one of these finds a row
        self.columns = columns          # changing these may; "": the primary key

    def by_delete(self, dbapi, key: tuple) -> bool:
        if not self.deleting:
            return False
        return not self.probes or any(
            dbapi.execute(probe, key).fetchone() is not None for probe in self.probes)


_UNKNOWN_MOVES = _Moves(True, (), frozenset(("?",)), stale=True)


def _forget_plans(path: str) -> None:
    """The file's schema has changed."""
    for known in (_long_sql, _moved):
        for key in [k for k in list(known) if k[0] == path]:
            gone = known.pop(key, None)
            if isinstance(gone, _Moves):
                gone.stale = True


def _moves(dbapi, path: str, table: str) -> _Moves:
    key = (path, table.lower())
    known = _moved.get(key)
    if known is not None:
        return known
    # Until known, for a table that refers to itself, or to one that refers to it.
    _moved[key] = _Moves(True, (), frozenset())
    try:
        probes, columns = [], set()
        many = ("CASCADE", "SET NULL", "SET DEFAULT")
        blind = dbapi.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND tbl_name = ? "
            "COLLATE NOCASE AND sql LIKE '%DELETE%'", (table,)).fetchone() is not None
        for child, of, to, on_update, on_delete, width in dbapi.execute(
            'SELECT m.name, f."from", f."to", f.on_update, f.on_delete, '
            "(SELECT count(*) FROM pragma_foreign_key_list(m.name) g WHERE g.id = f.id) "
            "FROM sqlite_master m, pragma_foreign_key_list(m.name) f "
            "WHERE m.type = 'table' AND f.\"table\" = ? COLLATE NOCASE", (table,)
        ).fetchall():
            # With no action one child is looked for: a scan, if by no index.
            scan = dbapi.execute(
                "SELECT 1 FROM pragma_index_list(?1) l, pragma_index_info(l.name) i "
                "WHERE i.seqno = 0 AND i.name = ?2 COLLATE NOCASE UNION ALL "
                "SELECT 1 FROM pragma_table_info(?1) WHERE pk = 1 AND name = ?2 COLLATE NOCASE",
                (child, of)).fetchone() is None
            if scan or on_update in many:
                columns.add((to or "").lower())
            if scan or on_delete in many:
                probes.append(f'SELECT 1 FROM "{child}" WHERE "{of}" = ? '
                              f"LIMIT 1 OFFSET {_FEW_CHILDREN}")
                # Countable: children found by an index, by the key of the row
                # deleted, that take none with them.
                blind = (blind or scan or width > 1 or not _is_key(dbapi, table, to)
                         or on_delete == "CASCADE" and _moves(dbapi, path, child).deleting)
        known = _moved[key] = _Moves(
            blind or bool(probes), () if blind else tuple(probes), frozenset(columns))
        return known
    finally:
        if known is None:
            _moved.pop(key, None)


def _is_key(dbapi, table: str, column: "Optional[str]") -> bool:
    keys = [r[1].lower() for r in dbapi.execute(f'PRAGMA table_info("{table}")') if r[5]]
    return len(keys) == 1 and (column is None or column.lower() == keys[0])


def _may_be_long(conn: Connection, path: str, statement, params) -> bool:
    """Whether what a block gives to `execute()` goes in a thread: all of it but
    the statements SQLite plans to answer from single rows.

    On the loop, an `execute(text("SELECT ... "))` without an index held it as long
    as the table is (160 ms for 300,000 rows): the reads and writes esuls makes
    itself have been in a thread since 0.20."""
    if isinstance(params, (list, tuple)) and len(params) > _INLINE_LIMIT:
        return True
    if not isinstance(statement, TextClause):
        # Not compiled here, for it would be twice: a thread costs less.
        return not (getattr(statement, "is_insert", False) and statement.select is None)
    sql = statement.text
    key = (path, sql)
    long = _long_sql.get(key)
    if long is None:
        if len(_long_sql) >= 1000:      # values written in the SQL: never the same
            _long_sql.clear()
        long = _long_sql[key] = _plans_many_rows(conn.connection.dbapi_connection, path, sql)
    return long


def _plans_many_rows(dbapi, path: str, sql: str) -> bool:
    word = _FIRST_WORD.match(sql)
    end = word.end() if word else 0
    word = word and word[1].upper()
    if word in ("SAVEPOINT", "RELEASE", "ROLLBACK"):
        return False
    if word not in ("SELECT", "WITH", "INSERT", "REPLACE", "UPDATE", "DELETE") or len(sql) > 10_000:
        if word in ("CREATE", "DROP", "ALTER"):
            _forget_plans(path)
        return True
    try:
        if word == "DELETE":            # the plan says nothing of the CASCADEs
            table = _DELETES_FROM.match(sql, end)
            if table is None or _moves(dbapi, path, table[1]).deleting:
                return True
        for *_, step in dbapi.execute("EXPLAIN QUERY PLAN " + sql, _AnyNulls()).fetchall():
            if _ONE_ROW.match(step):
                continue
            by = _BY_INDEX.match(step)
            if by is None or not _is_whole_key(dbapi, by[1], by[2]):
                return True
        return False
    except sqlite3.Error:               # it will say so itself, or `?` parameters
        return True


def _is_whole_key(dbapi, index: str, terms: str) -> bool:
    """`a=? AND b=?`: every column of a UNIQUE index?"""
    terms = terms.split(" AND ")
    if not all(t.endswith("=?") for t in terms):
        return False
    row = dbapi.execute(
        "SELECT l.\"unique\", (SELECT count(*) FROM pragma_index_info(m.name)) "
        "FROM sqlite_master m, pragma_index_list(m.tbl_name) l "
        "WHERE m.type = 'index' AND m.name = ? AND l.name = m.name", (index,)).fetchone()
    return row is not None and bool(row[0]) and row[1] == len(terms)


class _BlockConn(_AwaitableConn):
    """The connection of a `transaction()` block, one statement at a time.

    What may be long runs in a thread (`off_loop`), and the tasks of the block
    wait for it. Beside it on the one connection, a `save(conn=)` landed in the
    SAVEPOINT of a batch that then failed: undone, after it had been told True;
    and the batch, though right, failed with "bad parameter or other API misuse"
    (since 0.28.0, found after the audit of 0.30.0)."""

    __slots__ = ("path", "done", "_busy", "_user")

    def __init__(self, path: str):
        self.path = path
        self.done = False
        # Pending while one task keeps the connection over an `await`, and the
        # thread that uses it then, if one of ours does.
        self._busy: "Optional[asyncio.Future]" = None
        self._user: Optional[int] = None

    def _in_thread(self, fn):
        raise NotImplementedError

    def _refuse_if_busy(self) -> None:
        """For `conn.commit()`, and anything else that cannot wait."""
        if self._busy is not None and self._user != threading.get_ident():
            raise sa_exc.InvalidRequestError(
                "another task of this transaction() is running a statement: await it first")

    async def free(self) -> None:
        """Wait until nobody keeps the connection. The caller must go on
        without another await."""
        while self._busy is not None:
            await asyncio.wait((self._busy,))

    @contextlib.asynccontextmanager
    async def alone(self):
        """Keep the connection from the block's other tasks, over an `await`."""
        await self.free()
        if self.done:
            raise sa_exc.ResourceClosedError("This Connection is closed")
        busy = self._busy = asyncio.get_running_loop().create_future()
        try:
            yield
        finally:
            self._busy = None
            busy.set_result(None)

    async def off_loop(self, fn):
        """`fn()` in a thread, alone on the connection."""
        def _run():
            self._user = threading.get_ident()
            try:
                return fn()
            finally:
                self._user = None
        async with self.alone():
            return await self._in_thread(_run)

    async def execute(self, statement, *args, **kwargs):
        if monotonic() - _yielded.t > _YIELD_EVERY:
            await _a_step()
        if self._busy is not None:
            await self.free()
        conn = self._conn
        params = args[0] if args else kwargs.get("parameters")
        if not _may_be_long(conn, self.path, statement, params):
            return self._kept(conn.execute(statement, *args, **kwargs))

        def _run():
            result = self._kept(conn.execute(statement, *args, **kwargs))
            how = result.cursor_strategy
            if isinstance(how, _FetchInBlock):
                how.read_ahead()
            return result
        return await self.off_loop(_run)

    async def run_sync(self, fn, *args, **kwargs):
        await self.free()
        return fn(self._conn, *args, **kwargs)

    def _kept(self, result):
        if result.returns_rows and result.cursor is not None:
            result.cursor_strategy = _FetchInBlock(result.cursor, result.cursor_strategy)
        return result


class _ReadConn(_BlockConn):
    """The connection of a `transaction(read_only=True)`."""

    __slots__ = ("_reader",)

    def __init__(self, conn: Connection, path: str):
        super().__init__(path)
        self._reader = conn

    @property
    def _conn(self) -> Connection:
        self._refuse_if_busy()
        return self._reader

    def _in_thread(self, fn):
        return _in_thread_to_the_end(fn)


class _TransactionConn(_BlockConn):
    """The connection of a write `transaction()`: SQLAlchemy's only if asked for.

    `BEGIN IMMEDIATE` has already run on the sqlite3 connection. Point writes
    (`save`, `update_fields`, `delete` with `conn=`) run on it directly, with
    the statements and the type conversion they have outside a transaction
    (`_FastStmt`, `_run_on`). SQLAlchemy's Connection and Transaction objects
    cost as much as the writes themselves, all of it under the write lock:
    measured, one trade took 159 µs with them and 90 without.

    Anything else (`execute(text(...))`, a batch, any other attribute) goes
    through `_conn`: a SQLAlchemy Connection made on first use, over the same
    sqlite3 connection and the same open transaction. From then on the point
    writes use it as well, so it knows of everything that happens on it.
    """

    __slots__ = (
        "_writer", "_dbapi", "_sa", "_trans", "_lost", "loop", "on_commit", "_results",
        "_thread",
    )

    def __init__(self, writer: Engine, dbapi: sqlite3.Connection, path: str,
                 thread: "_WriterThread"):
        self.path, self.done, self._busy, self._user = path, False, None, None
        self._writer = writer
        self._thread = thread           # free: the block holds the write lock
        # None once SQLAlchemy has taken over, or the transaction is over: a
        # late `save(conn=)` must not land in somebody else's.
        self._dbapi: Optional[sqlite3.Connection] = dbapi
        self._sa: Optional[Connection] = None
        self._trans = None
        # SQLite rolled the transaction back by itself, as it does on some
        # errors (a full disk). What the block still writes would commit on its
        # own, and `save()` may have swallowed the error: nothing runs any more,
        # and the block ends in an error.
        self._lost = False
        self.loop = asyncio.get_running_loop()
        # Run once the transaction has committed.
        self.on_commit: list = []
        self._results: list = []        # by weak reference: what `execute` returned

    def _in_thread(self, fn):
        return self._thread.run(fn)

    def exec_driver_sql(self, *args, **kwargs):
        return self._kept(self._conn.exec_driver_sql(*args, **kwargs))

    def _kept(self, result):
        super()._kept(result)
        if isinstance(result.cursor_strategy, _FetchInBlock):
            self._results.append(weakref.ref(result.cursor_strategy))
        return result

    def buffer_results(self) -> None:
        """Read to its end what the block did not, before the transaction ends.

        A result still open keeps the connection on the old snapshot: once
        another process had written, every write here failed "database is
        locked" for as long as somebody kept it (the audit of 0.30.0). Read,
        it still gives its rows after the block, as with SQLAlchemy's async."""
        for ref in self._results:
            how = ref()
            if how is not None:
                with contextlib.suppress(Exception):    # read to its end, or closed
                    how.buffer()
        self._results.clear()

    @property
    def _conn(self) -> Connection:
        if self._busy is not None:
            self._refuse_if_busy()
        if self._lost:
            raise sa_exc.ResourceClosedError(_LOST)
        if self._sa is None:
            if self._dbapi is None:
                raise sa_exc.ResourceClosedError("This Connection is closed")
            dbapi, self._dbapi = self._dbapi, None
            _pre_begun.add(id(dbapi))
            try:
                conn = self._writer.connect()
                try:
                    # The writer may have been disposed under the transaction:
                    # a new connection would run the rest of the block in
                    # autocommit, each statement committed by itself.
                    if conn.connection.dbapi_connection is not dbapi:
                        raise sa_exc.ResourceClosedError(
                            "the connection of this transaction was closed"
                        )
                    self._trans = conn.begin()      # takes over the open transaction
                except BaseException:
                    conn.close()
                    raise
            except BaseException:
                self._lost = True       # closing it rolls the transaction back
                raise
            finally:
                _pre_begun.discard(id(dbapi))
            self._sa = conn
            # SQLAlchemy's statements are checked from here on, the point
            # writes' own by `_run_on` (see `_in_our_transaction`).
            _in_our_transaction.add(id(dbapi))
        return self._sa


# The write transaction the running code is in: set by `transaction()` for its
# block, and seen by the tasks the block starts, which inherit the context. A
# table used for the first time in there prepares its schema IN that
# transaction (`_ensure_schema_initialized`): with a transaction of its own it
# would wait for the write lock the block holds.
_open_transaction: "contextvars.ContextVar[Optional[_TransactionConn]]" = (
    contextvars.ContextVar("esuls_open_transaction", default=None)
)


def _transaction_here(path: str) -> "Optional[_TransactionConn]":
    """The open write transaction on `path` the running code is part of, if any."""
    tx = _open_transaction.get()
    if (
        tx is not None and not tx.done and tx.path == path
        and tx.loop is asyncio.get_running_loop()
    ):
        return tx
    return None


# Writer connections inside one of esuls's own transactions, by id(). SQLite
# ends a transaction by itself on some errors, a full disk first of all, and a
# statement run after that would commit on its own: the `before_cursor_execute`
# listener refuses it (`_attach_pragmas`).
_in_our_transaction: "set[int]" = set()

# SQL that ends a transaction: COMMIT, END, ROLLBACK but not ROLLBACK TO (a
# savepoint's), after any comments.
_ENDS_IT = re.compile(
    r"(?:\s+|--[^\n]*(?:\n|$)|/\*.*?\*/)*(COMMIT|END|ROLLBACK(?!\s+(TRANSACTION\s+)?TO\b))\b",
    re.IGNORECASE | re.DOTALL,
)


@contextlib.contextmanager
def _guarded(dbapi):
    _in_our_transaction.add(id(dbapi))
    try:
        yield
    finally:
        _in_our_transaction.discard(id(dbapi))


def _still_open(dbapi, dialect) -> None:
    """Raise unless `dbapi` is still in the transaction it began: before a
    COMMIT, which would otherwise succeed on nothing."""
    if not _in_transaction(dbapi):
        raise _wrap_db_error(sqlite3.OperationalError(_LOST), "COMMIT", None, dialect)


ConnLike = Union[Connection, _AwaitableConn]


def _raw_conn(conn: "ConnLike") -> Connection:
    """Unwrap a caller-supplied connection to the synchronous one underneath."""
    return conn._conn if isinstance(conn, _AwaitableConn) else conn


# ─── TypeDecorators ──────────────────────────────────────────────────────
#
# Each Python-level type that needs a roundtrip gets a SQLA TypeDecorator.
# These attach to specific columns; bare `str` columns get plain `Text`
# (no JSON guessing). This is the structural fix for the previous
# `_deserialize_value` `json.loads(value)` fallback that silently
# converted str-holding-"123" into int 123.


def _unquoted(value):
    """A value an older esuls stored as JSON text ('"9.50"'), as the text in
    it; anything else as it is. A NewType or `type X = ...` alias over a
    Decimal, a date, a UUID, a str... was a JSON column up to 0.28 (the audit
    of 0.27.0, V4); a row a process of then writes still comes that way."""
    if isinstance(value, str) and value[:1] == '"':
        try:
            out = json.loads(value)
        except ValueError:
            return value
        if isinstance(out, str):
            return out
    return value


def _read_old_json(value, parse):
    """`parse` of the text in a value an older esuls stored as JSON; that text
    itself if the type cannot read it. Up to 0.28 a "" or an "N/A" under
    `NewType("Money", Decimal)` came back as it was; from 0.29 it made every
    find() of the table raise (the audit of 0.30.0)."""
    plain = _unquoted(value)
    if plain is value:
        return parse(value)
    try:
        return parse(plain)
    except (ValueError, ArithmeticError):
        return plain


def _json_encode_default(v):
    """JSON default for nested values embedded in list/dict/set columns."""
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, time):
        return v.isoformat()
    if isinstance(v, bytes):
        return _B64_PREFIX + base64.b64encode(v).decode("ascii")
    if isinstance(v, enum.Enum):
        return v.value
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, (set, frozenset)):
        return list(v)
    if is_dataclass(v):
        return asdict(v)
    raise TypeError(f"Object of type {type(v).__name__} is not JSON serialisable")


# Annotation-driven key coercion for JSON dict columns. When a dataclass
# field is declared `Dict[K, V]`, the column-level `_JSONDecorator` reads
# `K` and uses the matching callable to restore the original key type on
# load. JSON serialises non-string keys as strings (lossy by design), so
# without this the read path returns `Dict[str, V]` regardless of `K`.
#
# Limitation: only applies at the column boundary. Nested dicts inside a
# list/dict column (e.g. `List[Dict[int, X]]`) are NOT coerced — JSON
# loses that nesting information and we can't recover it from the
# annotation. If you need full-fidelity nested keys, coerce at the
# application boundary.
_KEY_COERCIONS: Dict[type, Callable[[Any], Any]] = {
    int: int,
    float: float,
    Decimal: Decimal,
    uuid.UUID: uuid.UUID,
    bool: lambda k: k == "true",            # json.dumps writes True as "true"
    date: date.fromisoformat,
    datetime: datetime.fromisoformat,
    time: time.fromisoformat,
}


def _coercion_for_key_type(key_type) -> Optional[Callable[[Any], Any]]:
    """Return a callable that converts a JSON-loaded `str` key back to `key_type`.

    Returns None for `str` (the no-op default) and for types we don't
    know how to coerce (the value falls through as str — preserving the
    pre-coercion behaviour for unrecognised types).
    """
    if key_type is None or key_type is str:
        return None
    if isinstance(key_type, type) and issubclass(key_type, enum.Enum):
        read = functools.partial(_enum_member, key_type)
    elif (read := _KEY_COERCIONS.get(key_type)) is None:
        return None

    def _key(k):
        # Only text is read: `from_dict(to_dict())` without JSON between has
        # the keys as they were, and True became False. And a key the type
        # does not have stays text: one None in a Dict[int, X] made every
        # find() of the table raise (the audit of 0.30.0).
        if not isinstance(k, str):
            return k
        try:
            return read(k)
        except (ValueError, ArithmeticError):
            return k
    return _key


def _enum_member(enum_cls, value):
    """The member for a stored value, also when it was stored as text: an
    Enum whose values are ints, in a TEXT column or as a JSON key, comes back
    as '2', and `Level('2')` is no member.

    The class itself is asked last: a `_missing_` that returns a default took
    '2' for unknown, every member read back as that default, and the next
    save wrote it (the audit of 0.30.0)."""
    try:
        member = enum_cls._value2member_map_.get(value)
    except TypeError:                   # not hashable
        return enum_cls(value)
    if member is not None:
        return member
    if (plain := _unquoted(value)) is not value:
        return _enum_member(enum_cls, plain)
    text_ = str(value)
    for member in enum_cls:
        if str(member.value) == text_:
            return member
    if isinstance(value, str):
        if value.lstrip("-").isdigit():
            return enum_cls(int(value))         # a Flag's combination
        for member in enum_cls:
            # SQLite writes 1e16 as '1.0e+16', and up to 3.51 15 digits.
            if isinstance(member.value, float):
                with contextlib.suppress(ValueError):
                    if math.isclose(float(value), member.value, rel_tol=1e-14):
                        return member
    return enum_cls(value)


def _stringify_dict_key(k):
    """Convert a dict key to something `json.dumps` will accept.

    JSON only allows str / int / float / bool / None as keys, and
    `json.dumps` stringifies the non-string variants automatically.
    Other types (Decimal, UUID, etc.) need explicit conversion or
    `json.dumps` raises TypeError. We mirror the value-side
    `_json_encode_default` for symmetry, so a key written via the JSON
    column comes back through the right coercion on read.
    """
    if isinstance(k, (str, int, float, bool)) or k is None:
        return k
    if isinstance(k, (date, datetime, time)):
        return k.isoformat()
    if isinstance(k, Decimal):
        return str(k)
    if isinstance(k, uuid.UUID):
        return str(k)
    if isinstance(k, enum.Enum):
        return k.value
    # Fall through — json.dumps will raise TypeError with a clear message.
    return k


class _JSONDecorator(TypeDecorator):
    """JSON-encoded TEXT column for list / dict / set / nested dataclass fields.

    NEVER attach this to a bare `str` column — that is the bug being fixed.

    For `Dict[K, V]` columns, pass `key_coercion=<callable>` to restore
    the original key type on read (`{1: 0.5}` round-trips as `{1: 0.5}`
    instead of `{"1": 0.5}`). Without `key_coercion`, JSON behavior is
    preserved (all keys are str on read).

    Other annotation-vs-runtime footguns to remember (dataclass annotations
    are NOT enforced at runtime — these are JSON limitations):

      - `Tuple[X, ...]`: JSON has no tuple, so `(1, 2)` round-trips as
        `[1, 2]` (a list). Declare `List[X]` if you care about the runtime
        type matching the annotation.
      - `Set[X]` / `FrozenSet[X]`: same — round-trips as list (order loss).
      - Nested dict keys (`List[Dict[int, X]]`) are NOT coerced —
        `key_coercion` only fires at the column boundary.
    """
    impl = Text
    cache_ok = True

    class comparator_factory(TypeDecorator.Comparator):
        def operate(self, op, *other, **kwargs):
            # LIKE matches the text, not a JSON-encoded pattern: '%python%'
            # was encoded as '"%python%"' and matched no list of tags; and a
            # JSON string loses its quotes, so 'se%' matches "sell".
            if op in (sa_operators.like_op, sa_operators.not_like_op,
                      sa_operators.ilike_op, sa_operators.not_ilike_op):
                # Text that is not JSON (written by another program) as it is:
                # json_extract failed the whole query on it. A JSON string by
                # its value. A list or an object as written, its escapes
                # (\\u00e9) written out: '%café%' found nothing (found
                # re-running the audit on 0.27.0).
                x = self.expr
                plain = type_coerce(case(
                    # A NaN, which Python writes and SQLite does not take for
                    # JSON, has escapes to write out too.
                    (func.json_valid(x) == 0, case(
                        (func.instr(x, "\\u") > 0, func.esuls_json_text(x)), else_=x)),
                    (func.json_type(x) == "text", func.json_extract(x, "$")),
                    (func.instr(x, "\\u") > 0, func.esuls_json_text(x)),
                    else_=x,
                ), Text())
                pattern = other[0]
                if isinstance(pattern, BindParameter):
                    # The compiled path's parameter, typed as the column:
                    # it would be JSON-encoded too.
                    pattern = bindparam(pattern.key, type_=Text())
                elif not _is_clause(pattern):
                    pattern = literal(pattern, type_=Text())
                return op(plain, pattern, *other[1:], **kwargs)
            return super().operate(op, *other, **kwargs)

    def __init__(
        self, *, key_coercion: Optional[Callable[[Any], Any]] = None,
        reader: Optional[Callable[[Any], Any]] = None,
    ):
        self._key_coercion = key_coercion
        self._reader = reader
        super().__init__()

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, dict):
            # JSON spec only allows str/int/float/bool/None keys. Convert
            # other key types (Decimal, UUID, Enum, ...) via the symmetric
            # helper so `key_coercion` can reverse them on read.
            value = {_stringify_dict_key(k): v for k, v in value.items()}
        return json.dumps(value, default=_json_encode_default)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        try:
            decoded = json.loads(value)
        except ValueError:
            # Not JSON: written by another program. As it is, rather than
            # failing every read of the table (found re-running the audit on
            # 0.27.0).
            return value
        if self._reader is not None:
            try:
                return self._reader(decoded)
            except Exception:
                pass                # data of another shape: give it back as it is
        if self._key_coercion is not None and isinstance(decoded, dict):
            return {self._key_coercion(k): v for k, v in decoded.items()}
        return decoded


def _json_reader(tp, _open: Optional[dict] = None) -> Optional[Callable[[Any], Any]]:
    """How to turn the decoded JSON of a field annotated `tp` back into what the
    annotation says, or None when the JSON is it already.

    JSON has strings for Decimal, dates and UUIDs, objects for dataclasses:
    `List[Decimal]` came back as strings, an `Optional[Point]` as a dict (the
    0.23.1 audit, C6). Containers stay lists, as documented for sets and tuples.

    `_open`: the dataclasses and aliases this call is inside of, each with
    its reader once made. One that refers to itself, `children: List["Node"]`
    or `type Tree = dict[str, Tree]`, was followed for ever, and the AsyncDB
    could not be constructed (the audit of 0.30.0).
    """
    _open = {} if _open is None else _open
    alias, tp = tp, _resolve_alias(_unwrap_optional(_resolve_alias(tp)))
    entered = []
    for key in {id(alias): alias, id(tp): tp}.values():
        if key is tp and not (isinstance(tp, type) and is_dataclass(tp)):
            continue
        try:
            made = _open.get(key)
        except TypeError:               # not hashable: no name to refer to it by
            continue
        if made is not None:
            return lambda v: v if made[0] is None else made[0](v)
        entered.append(_open.setdefault(key, [None]))
    reader = _reader_of(tp, _open)
    for made in entered:
        made[0] = reader
    return reader


def _reader_of(tp, _open: dict) -> Optional[Callable[[Any], Any]]:
    """`_json_reader`, for a type that is no alias."""
    if tp is Decimal:
        return lambda v: _to_decimal(v) if isinstance(v, (str, int, float)) else v
    for kind in (datetime, date, time):
        if tp is kind:
            return lambda v, k=kind: k.fromisoformat(v) if isinstance(v, str) else v
    if tp is uuid.UUID:
        return lambda v: uuid.UUID(v) if isinstance(v, str) else v
    if tp is bytes:
        # Came back as "b64:..." (the audit of 0.30.0).
        return lambda v: (base64.b64decode(v[len(_B64_PREFIX):])
                          if isinstance(v, str) and v.startswith(_B64_PREFIX) else v)
    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        return lambda v: _enum_member(tp, v)
    if isinstance(tp, type) and is_dataclass(tp):
        try:
            hints = get_type_hints(tp)
        except NameError:
            hints = {}      # a name imported under TYPE_CHECKING: values as JSON has them
        readers = {f.name: _json_reader(hints.get(f.name), _open) for f in fields(tp)}
        init = {f.name for f in fields(tp) if f.init}

        def _dataclass(v):
            if not isinstance(v, dict) or not set(v) <= set(readers):
                return v
            values = {k: x if x is None or readers[k] is None else readers[k](x)
                      for k, x in v.items()}
            obj = tp(**{k: x for k, x in values.items() if k in init})
            # A field with init=False was written too, and made the row come
            # back as a dict (the audit of 0.27.0).
            for k, x in values.items():
                if k not in init:
                    object.__setattr__(obj, k, x)
            return obj
        return _dataclass
    origin, args = get_origin(tp), get_args(tp)
    if origin in (list, set, frozenset) or (origin is tuple and len(args) == 2 and args[1] is ...):
        elem = _json_reader(args[0], _open) if args else None
        if elem is None:
            return None
        return lambda v: [x if x is None else elem(x) for x in v] if isinstance(v, list) else v
    if origin is tuple and args and args != ((),):
        # A tuple of fixed length, `Tuple[Decimal, Decimal]`: came back as
        # strings (the audit of 0.27.0). A list, as other tuples.
        each = [_json_reader(a, _open) for a in args]
        if all(r is None for r in each):
            return None
        return lambda v: [
            x if x is None or r is None else r(x) for x, r in zip(v, each)
        ] if isinstance(v, list) and len(v) == len(each) else v
    if origin is dict and len(args) == 2:
        key, val = _coercion_for_key_type(_resolve_alias(args[0])), _json_reader(args[1], _open)
        if key is None and val is None:
            return None
        return lambda v: {
            (k if key is None else key(k)): (x if x is None or val is None else val(x))
            for k, x in v.items()
        } if isinstance(v, dict) else v
    return None


class _UTCDateTimeDecorator(TypeDecorator):
    """TZ-aware datetime stored as ISO 8601 in UTC (Text column).

    SQLA's stock `DateTime(timezone=True)` on SQLite parses datetimes
    through a regex that drops the offset on read — naive datetime
    returned for what was stored as tz-aware. We bypass it by handling
    `isoformat()` / `fromisoformat()` ourselves.

    Always written in UTC, filters included: SQLite compares the text, and
    "10:30+01:00" sorts after "10:00+00:00" though it is half an hour
    before it. A datetime in another zone was stored with its own offset and
    compared as text, so "the last 30 minutes, Rome time" counted nothing
    and `delete_many(created_at__lt=...)` deleted what it should have kept
    (the 0.23.1 audit, A3). Rows stored that way before are rewritten in UTC
    (`AsyncDB._fix_stored_values`).

    Naive datetimes on the bind path are assumed UTC (legacy data from
    before the UTC switch). The result path always returns tz-aware UTC.
    """
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc).isoformat()
        return value.astimezone(timezone.utc).isoformat()

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if not isinstance(value, datetime):
            try:
                value = datetime.fromisoformat(value)
            except ValueError:
                value = _read_old_json(value, datetime.fromisoformat)
                if isinstance(value, str):
                    return value
        if value.tzinfo is timezone.utc:       # what is written: nothing to do
            return value
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


# What `_UTCDateTimeDecorator` writes, as a GLOB: the date, 'T', the time, and
# +00:00 at the end, fractions of a second or not.
_UTC_TEXT_GLOB = (
    "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]*+00:00"
)


def _in_utc_text(value) -> Optional[str]:
    """A stored date as `_UTCDateTimeDecorator` writes it, or None if it is none."""
    try:
        dt = datetime.fromisoformat(_unquoted(value))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


class _TimeDecorator(TypeDecorator):
    """Time-of-day stored as ISO 8601 (Text column).

    `datetime.time` has no native SQLite storage class, so — like
    `_UTCDateTimeDecorator` does for `datetime` — we store `isoformat()`
    ("13:45:00", "09:30:00.500000", optionally "13:45:00+02:00") and parse
    it back with `time.fromisoformat()`. Without this, a `time` field would
    fall through to `_JSONDecorator`, whose `json.loads` raises on the
    colons in an ISO time string.

    An offset is kept as written, and compared as text: right between times
    with the same one, not between different ones. 0.29.0 and 0.30.0 stored
    the time in UTC, where 01:00+02:00 is 23:00 of the day before: it came
    back as another time, after 08:00+02:00 instead of before it, and the
    offsets of the rows already there were lost (the audit of 0.30.0).
    """
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return value.isoformat()

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, time):
            return value
        try:
            return time.fromisoformat(value)
        except ValueError:
            return _read_old_json(value, time.fromisoformat)


# ─── Decimal: stored as text, compared and computed as numbers ───────────
#
# A Decimal is stored as its text, the only lossless form SQLite has. Text is
# also how SQLite compared it, though: "9.50" > "50", "-5" < "-20", an ORDER BY
# that put 1E+3 between 2 and 100.25, `delete_many(amount__lt=5)` that deleted
# 7 rows of 8. `col("amount") + 5` was a concatenation (100 + 5 = 1005) and
# SUM/AVG went through floating point (the 0.23.1 audit, A2).
#
# The stored text stays as it is, readable and writable by anything. What
# changes is what esuls asks SQLite: comparisons, ORDER BY, GROUP BY, MIN and
# MAX on a Decimal column use the collation `esuls_decimal`, which compares the
# numbers; + - * / and SUM/AVG call functions that compute in Decimal. Both are
# registered on every connection esuls opens (`_attach_pragmas`). An index on
# the column is BINARY and cannot serve these comparisons: a filter on a
# Decimal column scans, and runs in a thread like any scan (`_bounded`).

_DEC_COLLATION = "esuls_decimal"
# Wide enough for + - * of any real amount to be exact. Not unlimited: one
# stored 1e-20000000 made a sum of twenty million digits (found re-running the
# audit on 0.27.0); past 1000 digits a result is rounded.
_EXACT = decimal.Context(prec=1000, Emax=decimal.MAX_EMAX, Emin=decimal.MIN_EMIN)


def _to_decimal(value) -> Decimal:
    """A stored value as a Decimal: text as written; a float (a NUMERIC column
    made by older code) by its shortest repr, so 0.1 reads 0.1 and not
    0.1000000000000000055…"""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(repr(value))
    if isinstance(value, str) and value[:1] == '"':
        value = _unquoted(value)
    return Decimal(value)


@functools.lru_cache(maxsize=8192)
def _decimal_order(value):
    """Sort key: numbers in order, then NaN, then text that is no number."""
    try:
        d = _to_decimal(value)
    except (decimal.InvalidOperation, ValueError, TypeError):
        return (2, str(value))
    return (1,) if d.is_nan() else (0, d)


def _compare_decimals(a: str, b: str) -> int:
    ka, kb = _decimal_order(a), _decimal_order(b)
    return (ka > kb) - (ka < kb)


def _decimal_function(op):
    def _run(a, b):
        if a is None or b is None:
            return None
        try:
            return str(op(_to_decimal(a), _to_decimal(b)))
        except (decimal.DivisionByZero, decimal.InvalidOperation):
            return None             # as SQL's own x / 0
    return _run


def _decimal_divide(a: Decimal, b: Decimal) -> Decimal:
    if not b:
        raise decimal.DivisionByZero()
    return a / b


class _DecimalSum:
    def __init__(self):
        self.total: Optional[Decimal] = None
        self.n = 0

    def step(self, value):
        if value is not None:
            d = _to_decimal(value)
            self.total = d if self.total is None else _EXACT.add(self.total, d)
            self.n += 1

    def finalize(self):
        return None if self.total is None else str(self.total)


class _DecimalAvg(_DecimalSum):
    def finalize(self):
        if self.total is None:
            return None
        # Exact where the quotient ends; a third is rounded, at 28 digits or
        # at as many as the sum has: the average of one 36-digit row was not
        # that row (the audit of 0.30.0).
        digits = len(self.total.as_tuple().digits) if self.total.is_finite() else 0
        return str(decimal.Context(prec=max(28, digits + len(str(self.n)) + 1)).divide(
            self.total, Decimal(self.n)))


_DECIMAL_FUNCTIONS = {
    "esuls_dec_add": _decimal_function(_EXACT.add),
    "esuls_dec_sub": _decimal_function(_EXACT.subtract),
    "esuls_dec_mul": _decimal_function(_EXACT.multiply),
    "esuls_dec_div": _decimal_function(_decimal_divide),
}


def _register_decimal_sql(dbapi_conn) -> None:
    dbapi_conn.create_collation(_DEC_COLLATION, _compare_decimals)
    for name, fn in _DECIMAL_FUNCTIONS.items():
        dbapi_conn.create_function(name, 2, fn, deterministic=True)
    dbapi_conn.create_function(
        "esuls_dec_neg", 1,
        lambda a: None if a is None else str(_EXACT.minus(_to_decimal(a))), deterministic=True,
    )
    dbapi_conn.create_aggregate("esuls_dec_sum", 1, _DecimalSum)
    dbapi_conn.create_aggregate("esuls_dec_avg", 1, _DecimalAvg)
    dbapi_conn.create_function("esuls_json_text", 1, _json_text, deterministic=True)


def _json_text(stored):
    """A JSON list or object as esuls wrote it, with its non-ASCII characters
    as themselves instead of \\u escapes: what LIKE on such a column matches."""
    try:
        out = json.dumps(json.loads(stored), ensure_ascii=False)
    except (ValueError, TypeError):
        return stored
    # Half a surrogate pair is no text to SQLite: one such row failed every
    # LIKE on the column (the audit of 0.30.0).
    return out.encode("utf-8", "replace").decode()


_DEC_COMPARE = frozenset({
    sa_operators.eq, sa_operators.ne, sa_operators.lt, sa_operators.le,
    sa_operators.gt, sa_operators.ge,
})
_DEC_ARITHMETIC = {
    sa_operators.add: "esuls_dec_add", sa_operators.sub: "esuls_dec_sub",
    sa_operators.mul: "esuls_dec_mul", sa_operators.truediv: "esuls_dec_div",
}


class _Done:
    """An awaitable already done, with nothing to give."""
    __slots__ = ()

    def __await__(self):
        return iter(())


_DONE = _Done()


def _init_takes(cls) -> Optional[tuple]:
    """The names `cls(...)` takes positionally, in order, or None if it takes
    anything else. Rows are made positionally only when these are exactly the
    table's columns: an `InitVar` or an `__init__` of its own shifted every
    value after it (found re-running the audit on 0.27.0)."""
    try:
        params = list(inspect.signature(cls).parameters.values())
    except (TypeError, ValueError):
        return None
    if any(p.kind is not inspect.Parameter.POSITIONAL_OR_KEYWORD for p in params):
        return None
    return tuple(p.name for p in params)


def _many_values(lhs, values: list):
    """A long IN list as `SELECT CAST(value AS TEXT) FROM json_each(?)`, or None.

    Each value is first converted as the column converts it (a Decimal, a
    UUID, a date, an enum, a JSON-stored string become what is stored), and
    compared as text: `json_each` gives a number no affinity, so a TEXT column
    never equalled it, and a JSON column holds '"abc"' where json_each gave
    abc. Unconverted, `__in` found nothing and `__not_in` everything (found
    re-running the audit on 0.27.0). A column whose stored values are no
    JSON scalars (bytes) keeps the ordinary IN. A column of numbers takes them
    as they are: as text 0.1 + 0.2 lost its last digits (up to 3.51) and inf
    was 'Inf', so `delete_many(score__not_in=keep)` deleted what it had to
    keep; and a count compared with '3' came back as it (the audit of 0.30.0).
    """
    try:
        process = lhs.type.dialect_impl(_SQLITE).bind_processor(_SQLITE)
        stored = [v if v is None or process is None else process(v) for v in values]
    except Exception:
        return None
    if not all(v is None or type(v) in (int, str, float) for v in stored):
        return None
    if any(type(v) is float and v != v for v in stored):
        return None                     # NaN is no JSON
    if any(type(v) is float and abs(v) == math.inf for v in stored):
        # json.dumps writes it as a word; 9e999 is how JSON has it.
        array = "[" + ",".join(
            ("9e999" if v > 0 else "-9e999") if type(v) is float and abs(v) == math.inf
            else json.dumps(v) for v in stored) + "]"
    else:
        array = json.dumps(stored)
    rows = func.json_each(literal(array, type_=Text())).table_valued("value")
    if _holds_numbers(lhs.type):
        return select(rows.c.value).scalar_subquery()
    return select(sa_cast(rows.c.value, Text())).scalar_subquery()


def _holds_numbers(sa_type) -> bool:
    """Whether what has this type is stored, or computed, as a number."""
    if getattr(sa_type, "live_text", False):
        return False                    # a TEXT column of an older table
    impl = sa_type.dialect_impl(_SQLITE)
    impl = getattr(impl, "impl_instance", impl)
    return isinstance(impl, (Integer, Numeric, Float, Boolean, NullType))


def _first(value, *_):
    return value


def _value_shape(value):
    """What of a filter value decides how `find()` compiles it: its type, and
    for a bool (a null test's flag) or a pair (`between`) the value's own."""
    kind = type(value)
    if kind is bool:
        return value
    if (kind is tuple or kind is list) and len(value) == 2:
        return kind, type(value[0]), type(value[1])
    return kind             # a long one's types were 48 MB of keys (the audit of 0.30.0)


def _ordering(order_by):
    """`order_by`, once for all the places that go through it: an iterator was
    empty at the second, the rows came unsorted, and so did those of every
    later call of the same shape (the audit of 0.30.0)."""
    if order_by is None or isinstance(order_by, (str, list, tuple)):
        return order_by
    return list(order_by)


def _is_clause(value) -> bool:
    return isinstance(value, ClauseElement) or hasattr(value, "__clause_element__")


_UNSET: Any = object()


def _changes(dbapi) -> int:
    """`total_changes`, or 0 on a connection closed under the transaction (its
    COMMIT then says so)."""
    try:
        return dbapi.total_changes
    except sqlite3.Error:
        return 0


async def _a_step(conn: "Optional[_BlockConn]" = None) -> None:
    _yielded.t = monotonic()
    await asyncio.sleep(0)
    if conn is not None:
        await conn.free()
_SQLITE = _sqlite_dialect()
# The largest LIMIT a read may run with on the event loop (`AsyncDB._bounded`).
_INLINE_LIMIT = 1000
_MANY_IN = 1000

# How long inline work may keep the event loop before giving it a step
# (`AsyncDB._ensure_engines`), and when it last did.
_YIELD_EVERY = 0.010
class _YieldClock(threading.local):
    """When this thread's loop last got a step from `_ensure_engines`. One per
    process let a loop in another thread reset it: this one then stopped
    yielding, 140 ms stalls (found re-running the audit on 0.27.0)."""
    t = 0.0


_yielded = _YieldClock()

# Keywords of the methods that take column names as keywords too. A column
# with one of these names was not filtered on: `delete_many(status="failed",
# max_retries=3)` took max_retries as the method's own and deleted every
# failed row (the 0.23.1 audit, C1). Writes route `max_retries`, and a `conn`
# that is no connection, to the column; reads keep their parameter, and
# `name__eq=` filters on the column.
_READ_KEYWORDS = frozenset({
    "order_by", "limit", "offset", "batch_size", "group_by", "count",
    "count_distinct", "sum", "avg", "min", "max", "having",
})


def _is_connection(value) -> bool:
    return isinstance(value, (Connection, _AwaitableConn))


def _is_number_type(t) -> bool:
    """INTEGER or REAL storage (a Decimal's is TEXT)."""
    if isinstance(t, _FromJSONText):
        t = t._impl_type
    if isinstance(t, TypeDecorator):
        t = t.impl_instance if hasattr(t, "impl_instance") else t.impl
    return isinstance(t, (Integer, Numeric))


class _NumberColumn(TypeDecorator):
    """What `AsyncDB.col()` gives for a column of plain numbers: the same
    column, whose arithmetic and comparisons with a Decimal column are the
    Decimal's. `col("qty") * col("price")` multiplied as REAL and stored 15
    digits of a total (found re-running the audit on 0.27.0)."""
    impl = Integer
    cache_ok = True

    def __init__(self, impl_type):
        super().__init__()
        self.impl = impl_type

    def load_dialect_impl(self, dialect):
        return dialect.type_descriptor(self.impl)

    class comparator_factory(TypeDecorator.Comparator):
        def operate(self, op, *other, **kwargs):
            right = other[0] if other else None
            if isinstance(right, Decimal):
                # A plain Decimal, as a parameter of the column's own type,
                # was refused by sqlite3 (the audit of 0.30.0).
                right = literal(right, type_=_DecimalDecorator())
                other = (right, *other[1:])
            if _is_clause(right) and isinstance(getattr(right, "type", None), _DecimalDecorator):
                if op in _DEC_ARITHMETIC:
                    return getattr(func, _DEC_ARITHMETIC[op])(self.expr, right, type_=right.type)
                if op in _DEC_COMPARE:
                    return op(_decimal_ordered(sa_cast(self.expr, Text())), right)
            return super().operate(op, *other, **kwargs)


def _decimal_ordered(expr) -> ColumnElement:
    """`expr` as SQLite must compare it: by number (see `_DEC_COLLATION`)."""
    return type_coerce(expr, Text()).collate(_DEC_COLLATION)


class _DecimalDecorator(TypeDecorator):
    """Lossless Decimal roundtrip via TEXT storage, compared as a number.

    SQLite's NUMERIC affinity coerces high-precision decimals through
    `float`, losing digits past ~15-17. Storing the Decimal as its string
    representation in a TEXT column preserves arbitrary precision; the
    comparator below makes SQL compare and compute it as a number.
    """
    impl = Text
    cache_ok = True

    class comparator_factory(TypeDecorator.Comparator):
        def _value(self, value):
            return value if _is_clause(value) else literal(value, type_=self.expr.type)

        def _compared(self, value):
            # A column of numbers as text, for the collation to compare it by
            # number: with an INTEGER column on the other side SQLite turned
            # the Decimal into a REAL first (found re-running the audit on
            # 0.27.0).
            if _is_clause(value) and _is_number_type(getattr(value, "type", None)):
                return sa_cast(value, Text())
            return self._value(value)

        def operate(self, op, *other, **kwargs):
            if op in _DEC_COMPARE and other[0] is not None:
                return op(_decimal_ordered(self.expr), self._compared(other[0]))
            if op is sa_operators.between_op:
                return _decimal_ordered(self.expr).between(
                    self._compared(other[0]), self._compared(other[1]),
                    symmetric=kwargs.get("symmetric", False),
                )
            if op in (sa_operators.in_op, sa_operators.not_in_op):
                values = other[0]
                if isinstance(values, (list, tuple, set, frozenset)):
                    if any(_is_clause(v) for v in values):
                        values = [self._compared(v) for v in values]
                    else:
                        # One parameter that takes a list: with one each,
                        # SQLAlchemy kept a statement for every length, 600 MB
                        # after 400 of them (the audit of 0.30.0).
                        values = bindparam(None, list(values), type_=self.expr.type,
                                           expanding=True, unique=True)
                left = _decimal_ordered(self.expr)
                return left.in_(values) if op is sa_operators.in_op else left.not_in(values)
            if op in (sa_operators.asc_op, sa_operators.desc_op):
                return op(_decimal_ordered(self.expr))
            if op in _DEC_ARITHMETIC:
                return getattr(func, _DEC_ARITHMETIC[op])(
                    self.expr, self._value(other[0]), type_=self.expr.type,
                )
            if op is sa_operators.neg:
                return func.esuls_dec_neg(self.expr, type_=self.expr.type)
            return super().operate(op, *other, **kwargs)

        def reverse_operate(self, op, other, **kwargs):
            if op in _DEC_ARITHMETIC:
                return getattr(func, _DEC_ARITHMETIC[op])(
                    self._value(other), self.expr, type_=self.expr.type,
                )
            return super().reverse_operate(op, other, **kwargs)

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return str(value if isinstance(value, Decimal) else Decimal(str(value)))

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, str) and value[:1] == '"':
            return _read_old_json(value, Decimal)
        return _to_decimal(value)


class _UUIDDecorator(TypeDecorator):
    impl = Text
    cache_ok = True

    def coerce(self, value):
        """The value to be written, if it is a UUID or the text of one: any
        other text was saved, and every find() of the table then failed on it
        (the audit of 0.30.0)."""
        if not isinstance(value, uuid.UUID):
            try:
                uuid.UUID(value)
            except (ValueError, TypeError, AttributeError):
                raise ValueError(f"{value!r} is not a UUID") from None
        return value

    def process_bind_param(self, value, dialect):
        return None if value is None else str(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        try:
            return uuid.UUID(value)
        except ValueError:
            return _read_old_json(value, uuid.UUID)


class _EnumDecorator(TypeDecorator):
    """Stores `enum.value`; reconstructs via `enum_cls(value)`.

    Pass `impl_cls=Integer` for IntEnum/IntFlag, `impl_cls=Text` for
    StrEnum and regular Enum. The class-level `impl = Text` satisfies
    SQLA's "TypeDecorator needs an impl" check; `load_dialect_impl`
    overrides to the per-instance impl at dialect-compile time.
    """
    impl = Text
    cache_ok = True

    class comparator_factory(TypeDecorator.Comparator):
        def operate(self, op, *other, **kwargs):
            t = self.expr.type
            if t.text_column and op in _ORDERING:
                # Ints in a TEXT column: as text 10 < 5, and `prio >= MID`
                # missed HIGH (the audit of 0.27.0, V7). Equality needs none.
                other = tuple(o if _is_clause(o) else literal(o, type_=t) for o in other)
                return op(sa_cast(self.expr, Integer()), *other, **kwargs)
            return super().operate(op, *other, **kwargs)

    def __init__(self, enum_cls, *, impl_cls=Text):
        self.enum_cls = enum_cls
        self._impl_cls = impl_cls
        # Every value an int (and not a bool): compared as numbers.
        self.numbers = all(
            isinstance(m.value, int) and not isinstance(m.value, bool) for m in enum_cls
        )
        # Kept as text: by CAST then. An IntEnum's INTEGER column needs none,
        # unless an older esuls made it TEXT (`_check_schema_drift`).
        self.text_column = self.numbers and impl_cls is Text
        self.live_text = impl_cls is Text
        super().__init__()

    @property
    def python_type(self):
        return self.enum_cls

    def load_dialect_impl(self, dialect):
        return dialect.type_descriptor(self._impl_cls())

    def coerce(self, value):
        """The member for a value about to be written; ValueError for one
        the enum does not have. Written as they were, values outside the enum
        made every later read of the row fail (the 0.23.1 audit, B3). Only
        writes check: a filter value may be a LIKE pattern."""
        return value if isinstance(value, self.enum_cls) else self.enum_cls(value)

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return value.value if isinstance(value, enum.Enum) else value

    def process_result_value(self, value, dialect):
        # An Enum (not an IntEnum) whose values are ints lives in a TEXT
        # column, which stores 2 as '2' (see `_enum_member`).
        if value is None:
            return None
        try:
            return _enum_member(self.enum_cls, value)
        except ValueError:
            return _read_old_json(value, functools.partial(_enum_member, self.enum_cls))


class _FromJSONText(TypeDecorator):
    """A plain INTEGER / REAL / NUMERIC / BOOLEAN column for an annotation that
    esuls stored as JSON text: a `NewType`, a `type X = ...` alias, `int |
    float`, an int `Literal` (up to 0.23), a bool under an alias (up to 0.28).
    A table made then still has a TEXT column holding '5': it is read back as
    the number, and compared as one, by CAST (`text_column`, set by the
    schema check): as text 10 < 9."""
    impl = Integer
    cache_ok = True

    class comparator_factory(TypeDecorator.Comparator):
        def operate(self, op, *other, **kwargs):
            t = self.expr.type
            if t.text_column and op in _ORDERING:
                return op(sa_cast(self.expr, t._impl_type), *other, **kwargs)
            return super().operate(op, *other, **kwargs)

    def __init__(self, impl_type):
        self._impl_type = impl_type
        # A TEXT column of an older table: compared by number with CAST. A
        # bool has no order to compare, but the text all the same.
        self.text_column = self.live_text = False
        super().__init__()

    def load_dialect_impl(self, dialect):
        return dialect.type_descriptor(self._impl_type)

    def bind_processor(self, dialect):
        return None                 # the number as it is: no conversion

    def result_processor(self, dialect, coltype):
        is_bool = isinstance(self._impl_type, Boolean)

        def _process(value):
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError:
                    return value
            if is_bool and value is not None:
                return bool(value)
            return value
        return _process


# Operators whose answer depends on the order of values, ORDER BY included.
_ORDERING = frozenset({
    sa_operators.lt, sa_operators.le, sa_operators.gt, sa_operators.ge,
    sa_operators.between_op, sa_operators.not_between_op,
    sa_operators.asc_op, sa_operators.desc_op,
})


class _DateText(TypeDecorator):
    """A date under a NewType or a `type X = ...` alias: ISO text, as
    SQLAlchemy's Date writes it on SQLite, in a TEXT column as esuls up to
    0.28 made it for one."""
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return f"{value.year:04d}-{value.month:02d}-{value.day:02d}"

    def process_result_value(self, value, dialect):
        if value is None or isinstance(value, date):
            return value
        return _read_old_json(value, date.fromisoformat)


class _BytesFromJSON(TypeDecorator):
    """bytes under a NewType or a `type X = ...` alias: a BLOB; up to 0.28 it
    was JSON text, '"b64:..."'."""
    impl = LargeBinary
    cache_ok = True

    def process_result_value(self, value, dialect):
        if isinstance(value, str):
            text_ = _unquoted(value)
            if text_.startswith(_B64_PREFIX):
                return base64.b64decode(text_[len(_B64_PREFIX):])
        return value


_NUMBERS = frozenset({int, float})


def _is_integer_type(t) -> bool:
    """INTEGER storage: also a NewType or alias over int (`_FromJSONText`),
    whose autoincrement key got a UUID and "datatype mismatch" (found
    re-running the audit on 0.27.0)."""
    return isinstance(t, Integer) or (
        isinstance(t, _FromJSONText) and isinstance(t._impl_type, Integer)
    )


def _literal_type(tp):
    """The type of a `Literal`'s values when they share one: str or int."""
    values = get_args(tp)
    kinds = {type(v) for v in values}
    if kinds == {str}:
        return str
    if kinds == {int}:
        return int
    return None


def _was_json_until_0_28(ftype, sa_type) -> Optional[str]:
    """How the rows an older esuls wrote for this column differ, if they do: a
    NewType or alias over anything but a number, a list or a dict was JSON
    text up to 0.28 (`_settle_old_json`). "str" text that may be a
    JSON string too; "bool" 'true' and 'false'; "bytes" '"b64:..."'; "json"
    any other quoted text, which no value of the type is."""
    if ftype is None or _resolve_alias(ftype) is ftype:
        return None
    if isinstance(sa_type, _FromJSONText):
        return "bool" if isinstance(sa_type._impl_type, Boolean) else None
    if isinstance(sa_type, _JSONDecorator):
        return None
    if isinstance(sa_type, _BytesFromJSON):
        return "bytes"
    if type(sa_type) is Text:
        return "str"
    return "json"


def _old_json_where(c: str, kind: str) -> str:
    """SQL: the rows of column `c` an older esuls wrote as JSON (`_was_json_until_0_28`)."""
    q = f'"{c}"'
    if kind == "bool":
        return f"{q} IN ('true', 'false')"
    if kind == "bytes":
        return f"typeof({q}) = 'text' AND {q} GLOB '\"b64:*'"
    # Valid JSON that begins with a quote is a string. Not by `json_type`: it
    # raises on what is not JSON, and AND does not keep its order.
    return f"typeof({q}) = 'text' AND {q} GLOB '\"*' AND json_valid({q})"


def _from_old_json(kind: str, sa_type, dialect) -> Callable[[Any], Any]:
    """A function for SQL: a value an older esuls wrote as JSON, as the column
    stores it now; anything else, and what the type cannot read, as it is."""
    def _native(value):
        if kind == "bool":
            return {"true": 1, "false": 0}.get(value, value)
        plain = _unquoted(value)
        if plain is value:
            return value
        try:
            if kind == "str":
                plain.encode()          # half a surrogate pair: not text to SQLite
                return plain
            if kind == "bytes":
                if not plain.startswith(_B64_PREFIX):
                    return value
                return base64.b64decode(plain[len(_B64_PREFIX):])
            read = sa_type.process_result_value(plain, dialect)
            return value if type(read) is str else sa_type.process_bind_param(read, dialect)
        except (ValueError, ArithmeticError, TypeError, AttributeError):
            return value
    return _native


# Which columns may still hold what esuls up to 0.28 wrote as JSON, in a table
# of the file itself: every column there was when the table was made, less those
# looked at since. A str column cannot tell by its values, '"abc"' is JSON and
# text too. 0.29.0 and 0.30.0 judged by the oldest and newest value, at every
# start: a column of quoted text (an ETag) lost its quotes, one pair per start
# (the audit of 0.30.0). A column that is not in it is never rewritten.
#
# Made only in files where some class has such an alias.
_OLD_JSON = "_esuls_old_json"


def _has_old_json_list(conn) -> bool:
    return conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (_OLD_JSON,)
    ).first() is not None


def _list_old_json(conn) -> None:
    """Make `_OLD_JSON`, with every column there is now."""
    conn.exec_driver_sql(
        f'CREATE TABLE "{_OLD_JSON}" (tbl TEXT NOT NULL COLLATE NOCASE, '
        f'col TEXT NOT NULL COLLATE NOCASE, PRIMARY KEY (tbl, col)) WITHOUT ROWID')
    conn.exec_driver_sql(
        f'INSERT INTO "{_OLD_JSON}" SELECT m.name, c.name '
        f"FROM sqlite_master m, pragma_table_info(m.name) c "
        f"WHERE m.type = 'table' AND m.name NOT LIKE 'sqlite\\_%' ESCAPE '\\' "
        f"AND m.sql NOT LIKE 'CREATE VIRTUAL%' AND m.name <> ?", (_OLD_JSON,))


def _aliases_of(table: Table) -> "dict[str, tuple[str, Any]]":
    """The columns an older esuls stored as JSON: name -> (kind, type)."""
    return {c.name: (c.info["esuls_was_json"], c.type)
            for c in table.columns if c.info.get("esuls_was_json")}


def _keeps_text(declared: str) -> bool:
    """Whether a column declared so stores text as it is (SQLite's affinities)."""
    t = declared.upper()
    return "INT" not in t and (
        not t or any(k in t for k in ("CHAR", "CLOB", "TEXT", "BLOB")))


@contextlib.contextmanager
def _keys_and_triggers_off(dbapi):
    """For rewriting a value as itself, in a transaction. A key and the rows
    that refer to it change one after the other, which SQLite refused at every
    start (the audit of 0.30.0), or answered with ON UPDATE SET NULL; and a
    trigger would count it as a change of the user's."""
    flags = (sqlite3.SQLITE_DBCONFIG_ENABLE_FKEY, sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER)
    were = [dbapi.getconfig(flag) for flag in flags]
    try:
        for flag in flags:
            dbapi.setconfig(flag, False)
        yield
    finally:
        for flag, on in zip(flags, were):
            dbapi.setconfig(flag, on)


def _linked_columns(conn) -> "dict[tuple[str, str], set[tuple[str, str]]]":
    """Each column in a foreign key -> those it refers to or is referred to by."""
    links: dict = collections.defaultdict(set)
    for table, col, parent, to in conn.exec_driver_sql(
        'SELECT m.name, f."from", f."table", coalesce(f."to", (SELECT c.name FROM '
        'pragma_table_info(f."table") c WHERE c.pk = f.seq + 1)) '
        "FROM sqlite_master m, pragma_foreign_key_list(m.name) f "
        "WHERE m.type = 'table' AND m.sql NOT LIKE 'CREATE VIRTUAL%'"
    ).fetchall():
        if to is not None:
            a, b = (table.lower(), col.lower()), (parent.lower(), to.lower())
            links[a].add(b)
            links[b].add(a)
    return links


def _convert_old_json(conn, wanted: "dict[tuple[str, str], tuple[str, Any]]",
                      pending: "Optional[set]" = None) -> int:
    """Rewrite as native what an older esuls wrote as JSON in the columns
    `wanted`, (table, column) -> (kind, type), and in those tied to them by
    foreign keys, declared here or not: together, or the references break.
    `pending`: the columns that may hold JSON at all (`_OLD_JSON`), if not
    any; those settled here are taken out of it. Each value by itself: one the
    type cannot read, or a UNIQUE index already holds, stays. Returns how many
    were rewritten."""
    dbapi = conn.connection.dbapi_connection
    live = {(t.lower(), c.lower()): (t, c, ddl or "") for t, c, ddl in conn.exec_driver_sql(
        "SELECT m.name, c.name, c.type FROM sqlite_master m, pragma_table_info(m.name) c "
        "WHERE m.type = 'table' AND m.sql NOT LIKE 'CREATE VIRTUAL%'").fetchall()}
    links = _linked_columns(conn)
    total, seen = 0, set()
    for first, (kind, sa_type) in wanted.items():
        group, todo = [], [first]
        while todo:
            key = todo.pop()
            if key in seen or (pending is not None and key not in pending):
                continue
            if key not in live:
                if pending is not None:     # dropped since: the next one is new
                    pending.discard(key)
                continue
            seen.add(key)
            group.append(live[key])
            todo.extend(links.get(key, ()))
        if not group:
            continue
        keys = {(t.lower(), c.lower()) for t, c, _ in group}
        counts = [conn.exec_driver_sql(
            f'SELECT count("{c}"), count(CASE WHEN {_old_json_where(c, kind)} THEN 1 END) FROM "{t}"'
        ).first() for t, c, _ in group]
        values, quoted = sum(n for n, _ in counts), sum(q for _, q in counts)
        if not quoted:
            if pending is not None:
                pending -= keys
            continue
        names = ", ".join(f"{t}.{c}" for t, c, _ in group)
        bad = [f"{t}.{c} ({ddl})" for t, c, ddl in group if not _keeps_text(ddl)]
        if bad and kind not in ("bool", "bytes"):
            logger.error(
                f"{names}: {quoted} values esuls up to 0.28 stored as JSON left as they "
                f"are: {', '.join(bad)} stores numbers, and would change them (00184 to "
                f"184, digits past ~15 lost). Rebuild the column as TEXT with a migration."
            )
            continue                    # still pending: converted once it is TEXT
        if pending is not None:
            pending -= keys
        if kind == "str" and quoted * 2 < values:
            # Text of its own that looks like JSON, if this field became an
            # alias only now, or 0.29.0 or 0.30.0 made the table. Left quoted
            # it can still be put right; a quote taken off cannot.
            logger.warning(
                f"{names}: {quoted} of {values} values are quoted text, or JSON that "
                f"esuls up to 0.28 wrote; left as they are. If they are JSON: "
                + "; ".join(f'UPDATE "{t}" SET "{c}" = json_extract("{c}", \'$\') WHERE '
                            f"{_old_json_where(c, kind)}" for t, c, _ in group)
            )
            continue
        native = _from_old_json(kind, sa_type, conn.dialect)
        left = 0

        def _counted(value):
            nonlocal left
            new = native(value)
            left += new is value
            return new

        dbapi.create_function("esuls_native", 1, _counted)
        done = same = 0
        for (t, c, _), (_, before) in zip(group, counts):
            if before:
                n = conn.exec_driver_sql(
                    f'UPDATE OR IGNORE "{t}" SET "{c}" = esuls_native("{c}") '
                    f"WHERE {_old_json_where(c, kind)}").rowcount
                done, same = done + n, same + before - n
        total += done - left
        if done > left:
            logger.info(f"{names}: {done - left} values stored as JSON by esuls up to 0.28 "
                        f"rewritten as what they stand for")
        if left or same:
            logger.warning(
                f"{names}: {left + same} values stored as JSON by esuls up to 0.28 stay so: "
                f"{left} the type cannot read, {same} a UNIQUE index holds already"
            )
    return total


def _settle_old_json(conn, table: Table, others: "list[Table]") -> None:
    """At the first use of an existing `table`: what esuls up to 0.28 wrote as
    JSON in it becomes native, once for good (`_OLD_JSON`).

    In every table declared on the file at the same time: a query that joins
    two on such a column found nothing until both had been used."""
    aliases = _aliases_of(table)
    if not _has_old_json_list(conn):
        if not aliases:
            return
        _list_old_json(conn)
    pending = {(t.lower(), c.lower()) for t, c in conn.exec_driver_sql(
        f'SELECT tbl, col FROM "{_OLD_JSON}"').fetchall()}
    mine = {(table.name.lower(), c.name.lower()) for c in table.columns} & pending
    if not mine:
        return
    wanted: dict = {}
    if aliases:
        for t in [table, *(t for t in others if t is not table)]:
            for c, how in _aliases_of(t).items():
                key = (t.name.lower(), c.lower())
                if key in pending:
                    wanted.setdefault(key, how)
    before = set(pending)
    pending -= mine - set(wanted)       # declared as no alias: never was JSON
    if wanted:
        with _keys_and_triggers_off(conn.connection.dbapi_connection):
            _convert_old_json(conn, wanted, pending)
    if (settled := before - pending):
        conn.exec_driver_sql(f'DELETE FROM "{_OLD_JSON}" WHERE tbl = ? AND col = ?', list(settled))


def _python_to_sa_type(ftype):
    """Map a Python type (already unwrapped from Optional) to a SQLA type."""
    if ftype is not None and _resolve_alias(ftype) is not ftype:
        inner = _resolve_alias(ftype)
        mapped = _python_to_sa_type(_unwrap_optional(inner))
        # Stored as what it stands for. Up to 0.28 everything but numbers
        # was JSON: `Money = NewType("Money", Decimal)` held '"9.50"', compared
        # and summed as text, a datetime kept its offset (the audit of 0.27.0,
        # V4). Old rows are rewritten (`_settle_old_json`), and read back
        # meanwhile: each type also takes the JSON text (`_unquoted`).
        if type(mapped) in (Integer, Float, Boolean):
            return _FromJSONText(type(mapped)())
        if type(mapped) is Date:
            return _DateText()
        if type(mapped) is LargeBinary:
            return _BytesFromJSON()
        if isinstance(mapped, _JSONDecorator):
            return _JSONDecorator(reader=_json_reader(inner))
        return mapped
    if get_origin(ftype) is Literal:
        if _literal_type(ftype) is int:
            return _FromJSONText(Integer())
        return _JSONDecorator()         # as it always was: equality and LIKE work
    if _get_union_origin(ftype) is not None:
        members = {a for a in get_args(ftype) if a is not type(None)}
        if members and members <= _NUMBERS:
            return _FromJSONText(Numeric())
    if ftype is bytes:
        return LargeBinary()
    if ftype is datetime:
        # Custom decorator (not SQLA's DateTime(timezone=True)) because
        # SQLA's SQLite path strips the offset on read. The decorator
        # stores ISO-with-offset and reads back tz-aware UTC datetimes,
        # closing the naive-local timestamp footgun.
        return _UTCDateTimeDecorator()
    if ftype is date:
        return Date()
    if ftype is time:
        # No native SQLite time type and SQLA's Time() doesn't round-trip
        # on SQLite; store ISO 8601 text (see _TimeDecorator). Without this
        # branch `time` falls through to the JSON fallback, which can't read
        # an ISO time string back ("12:03:00" is not valid JSON).
        return _TimeDecorator()
    if ftype is float:
        return Float()
    if ftype is Decimal:
        return _DecimalDecorator()
    if ftype is uuid.UUID:
        return _UUIDDecorator()
    if ftype is bool:
        # bool MUST be checked before int (bool is a subclass of int).
        return Boolean()
    if isinstance(ftype, type) and issubclass(ftype, enum.Enum):
        impl_cls = Integer if issubclass(ftype, int) else Text
        return _EnumDecorator(ftype, impl_cls=impl_cls)
    if isinstance(ftype, type) and issubclass(ftype, int):
        return Integer()
    if isinstance(ftype, type) and issubclass(ftype, str):
        return Text()
    origin = getattr(ftype, "__origin__", None) if ftype is not None else None
    if origin is dict:
        # Dict[K, V] — read K and wire up key-coercion on the decoder so
        # the runtime keys match the annotation instead of always being
        # str (JSON's only key flavour).
        args = getattr(ftype, "__args__", ())
        key_type = args[0] if len(args) >= 1 else None
        return _JSONDecorator(
            key_coercion=_coercion_for_key_type(key_type), reader=_json_reader(ftype),
        )
    if origin in (list, set, frozenset, tuple):
        return _JSONDecorator(reader=_json_reader(ftype))
    if ftype in (list, dict, set, frozenset, tuple):
        return _JSONDecorator()
    if isinstance(ftype, type) and is_dataclass(ftype):
        return _JSONDecorator(reader=_json_reader(ftype))
    # Last-resort: serialise via JSON. Surfaced at DEBUG so the caller can
    # see they're hitting the fallback (e.g. for `Any`-typed columns).
    logger.debug(f"Falling back to JSONDecorator for type {ftype!r}")
    return _JSONDecorator(reader=_json_reader(ftype))


_CHECK_TEXT = re.compile(r"^\s*CHECK\s*\((.*)\)\s*$", re.IGNORECASE | re.DOTALL)
_UNIQUE_TEXT = re.compile(r"^\s*UNIQUE\s*\((.*)\)\s*$", re.IGNORECASE | re.DOTALL)


_SQL_TOKEN = re.compile(
    r"--[^\n]*|/\*.*?\*/|('(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`[^`]*`|\[[^\]]*\]"
    r"|[\w.]+|[<>=!|]+|\S)", re.DOTALL)


def _sql_tokens(sql: str) -> "tuple[str, ...]":
    """SQL as its tokens, to compare: without comments, spaces, the case and the
    quotes of names, and the parentheses around it all."""
    out = []
    for token in _SQL_TOKEN.findall(sql):           # "" for a comment
        if token[:1] in ('"', "`", "[") and token[1:-1].lower() != "check":
            token = token[1:-1]
        if token:
            out.append(token if token[:1] == "'" else token.lower())
    while out[:1] == ["("] and _closes(out, 0) == len(out) - 1:
        out = out[1:-1]
    return tuple(out)


def _closes(tokens, at: int) -> int:
    """Where the parenthesis open at `at` closes."""
    depth = 0
    for i in range(at, len(tokens)):
        depth += (tokens[i] == "(") - (tokens[i] == ")")
        if not depth:
            return i
    return len(tokens)


def _checks_in(ddl: str) -> "list[tuple[str, ...]]":
    """The CHECKs of a CREATE TABLE."""
    tokens = _sql_tokens(ddl)
    return [_sql_tokens(" ".join(tokens[i + 1:_closes(tokens, i + 1) + 1]))
            for i in range(len(tokens) - 1) if tokens[i] == "check" and tokens[i + 1] == "("]


def _sql_literal(stored) -> str:
    """A stored value as SQL, or "" if there is no constant for it."""
    if isinstance(stored, memoryview):
        stored = bytes(stored)
    if isinstance(stored, bool):
        return str(int(stored))
    if isinstance(stored, int) or (isinstance(stored, float) and stored == stored
                                   and abs(stored) != float("inf")):
        return repr(stored)
    if isinstance(stored, str):
        return "'" + stored.replace("'", "''") + "'"
    if isinstance(stored, bytes):
        return f"X'{stored.hex()}'"
    return ""


def _change_default(dbapi, table: str, column: str, old: str, new: str) -> None:
    """Change the DEFAULT of a column added by esuls, in the table's definition:
    SQLite has no ALTER for it, and documents this way for what does not touch
    the rows (https://sqlite.org/lang_altertable.html#otheralter). In a savepoint,
    undone unless the table is then the same but for that default."""
    def _columns():
        return [tuple(r) for r in dbapi.execute(f'PRAGMA table_info("{table}")')]
    name, ddl = dbapi.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name = ? COLLATE NOCASE",
        (table,)).fetchone()
    found = re.findall(rf'"{re.escape(column)}" \w+ DEFAULT {re.escape(old)}(?=\s*[,)])', ddl,
                       re.IGNORECASE)
    if len(found) != 1:
        return                          # not as esuls writes it
    wanted = [(*r[:4], new, *r[5:]) if r[1].lower() == column.lower() else r for r in _columns()]
    dbapi.execute("SAVEPOINT esuls_default")
    try:
        (version,) = dbapi.execute("PRAGMA schema_version").fetchone()
        dbapi.execute("PRAGMA writable_schema=ON")
        dbapi.execute(
            "UPDATE sqlite_master SET sql = ? WHERE type = 'table' AND name = ?",
            (ddl.replace(found[0], found[0][:len(found[0]) - len(old)] + new), name))
        dbapi.execute(f"PRAGMA schema_version = {version + 1}")
        dbapi.execute("PRAGMA writable_schema=RESET")
        if _columns() != wanted:
            raise sqlite3.DatabaseError("the table came out different")
        logger.info(f"{table}.{column}: DEFAULT {old}, the JSON esuls up to 0.28 wrote, "
                    f"is now {new}")
    except sqlite3.Error as e:
        dbapi.execute("ROLLBACK TO esuls_default")
        logger.warning(f"{table}.{column}: DEFAULT {old} left as it is: {e}")
    finally:
        dbapi.execute("PRAGMA writable_schema=RESET")
        dbapi.execute("RELEASE esuls_default")


def _constraint(c, schema_class: type):
    """A `__table_constraints__` entry as SQLAlchemy takes it.

    The README and the docstrings wrote them as SQL ("CHECK (age >= 0)"),
    which SQLAlchemy refuses: the documented form could not be constructed
    (the 0.23.1 audit, C11). CHECK and UNIQUE are taken as text.
    """
    if not isinstance(c, str):
        return c
    if (m := _CHECK_TEXT.match(c)):
        # As written: ':none' in it was taken for a parameter, and the table
        # made with NULL in its place (the audit of 0.30.0).
        return CheckConstraint(m.group(1).replace(":", "\\:"))
    if (m := _UNIQUE_TEXT.match(c)):
        return UniqueConstraint(*(x.strip().strip('"') for x in m.group(1).split(",")))
    raise ValueError(
        f"{schema_class.__name__}.__table_constraints__: {c!r} is neither "
        f"'CHECK (...)' nor 'UNIQUE (...)': pass a SQLAlchemy constraint instead"
    )


def _table_from_schema(metadata: MetaData, table_name: str, schema_class: type) -> Table:
    """Build a SQLA `Table` from a dataclass schema.

    Honours field metadata: `primary_key`, `unique`, `index`, `required`,
    `foreign_key` (+ optional `on_delete`). `unique` and `index` become
    separate `Index` objects (not inline) so schema-drift `ALTER TABLE ADD
    COLUMN` + a fresh `CREATE INDEX IF NOT EXISTS` keep working uniformly.

    `foreign_key` takes `"<table>.<column>"` and resolves against the OTHER
    tables declared on the same database file, which the shared MetaData
    (`_shared_table`) is what makes possible:

        parent_id: str = field(default=None, metadata={
            "index": True, "foreign_key": "parent.id", "on_delete": "CASCADE"})

    Declaration order does not matter (SQLAlchemy resolves the reference when
    the DDL is emitted, not here), but the referenced model's AsyncDB must
    have been CONSTRUCTED — normally: its module imported — before the first
    use of this one, and must point at the same file. `PRAGMA foreign_keys=ON`
    is already set on every connection, so the constraint is enforced by
    SQLite: an orphan INSERT raises IntegrityError and `ON DELETE CASCADE`
    happens in the database, not in the application.

    Two optional class-level attributes are honoured:
      - `__unique_together__`: list of column-name tuples, e.g.
        `[("user_id", "external_id")]`. Each tuple becomes a
        `UniqueConstraint` and is registered as a valid
        composite conflict target on the AsyncDB instance.
      - `__table_constraints__`: list of raw SQL constraint strings
        (CHECK, etc.). Use `__unique_together__` for composite uniques
        — it's structurally introspectable, the raw-SQL form is not.
    """
    type_hints = get_type_hints(schema_class, include_extras=False)
    columns: list[Column] = []
    indexes: list[Index] = []

    for f in fields(schema_class):
        col_name = _validate_identifier(f.name)
        declared = type_hints.get(f.name)
        ftype = _unwrap_optional(declared)
        sa_type = _python_to_sa_type(ftype)
        was_json = _was_json_until_0_28(ftype, sa_type)

        has_default = (
            f.default is not dataclasses.MISSING
            or f.default_factory is not dataclasses.MISSING
        )
        is_optional = _get_union_origin(declared) is not None
        # `type MaybeStr = str | None`: None was refused (the audit of 0.30.0).
        alias_optional = not is_optional and (
            type(None) in get_args(_resolve_alias(declared))
            and _get_union_origin(_resolve_alias(declared)) is not None)
        is_optional = is_optional or alias_optional
        # A column is nullable if the declared type is Optional, OR the
        # dataclass field has a default (so callers can omit it), OR the
        # metadata explicitly opts out of NOT NULL.
        nullable = (not f.metadata.get("required", True)) or has_default or is_optional

        col_args: list = [col_name, sa_type]
        if (fk := f.metadata.get("foreign_key")):
            on_delete = f.metadata.get("on_delete")
            col_args.append(
                ForeignKey(fk, ondelete=on_delete) if on_delete else ForeignKey(fk)
            )
        col = Column(
            *col_args,
            primary_key=bool(f.metadata.get("primary_key")),
            nullable=nullable and not f.metadata.get("primary_key"),
        )
        if was_json:
            col.info["esuls_was_json"] = was_json
        if alias_optional and not has_default:
            col.info["esuls_was_required"] = True
        columns.append(col)

        if f.metadata.get("unique"):
            indexes.append(Index(f"idx_{table_name}_{col_name}_unique", col, unique=True))
        if f.metadata.get("index"):
            indexes.append(Index(f"idx_{table_name}_{col_name}", col))

    # Composite UNIQUE constraints from __unique_together__.
    valid_col_names = {c.name for c in columns}
    unique_together = getattr(schema_class, "__unique_together__", ()) or ()
    composite_constraints: list[UniqueConstraint] = []
    for cols in unique_together:
        if not isinstance(cols, (tuple, list)) or len(cols) < 2:
            raise ValueError(
                f"{schema_class.__name__}.__unique_together__: each entry must be "
                f"a tuple/list of at least 2 column names; got {cols!r}"
            )
        for c in cols:
            if c not in valid_col_names:
                raise ValueError(
                    f"{schema_class.__name__}.__unique_together__: unknown column "
                    f"{c!r}; must be a declared dataclass field"
                )
        validated = tuple(_validate_identifier(c) for c in cols)
        composite_constraints.append(
            UniqueConstraint(
                *validated,
                name=f"uq_{table_name}_" + "_".join(validated),
            )
        )

    table_constraints = [
        _constraint(c, schema_class)
        for c in getattr(schema_class, "__table_constraints__", ()) or ()
    ]
    return Table(
        table_name, metadata,
        *columns,
        *indexes,
        *composite_constraints,
        *table_constraints,
    )


# ─── PRAGMAs + engine factory ────────────────────────────────────────────

_PRAGMAS: tuple[str, ...] = (
    "PRAGMA journal_mode=WAL",
    "PRAGMA foreign_keys=ON",
    "PRAGMA mmap_size=268435456",     # 256 MB memory-mapped reads
    "PRAGMA temp_store=MEMORY",
    "PRAGMA cache_size=-65536",       # 64 MB (negative = KiB)
    "PRAGMA wal_autocheckpoint=1000",
)

# How long a write waits for ANOTHER PROCESS to release the file's write lock
# before giving up, in total. It is the old `busy_timeout=30000`, moved out of
# SQLite and onto the event loop — see `_begin_immediate`.
_WRITE_LOCK_TIMEOUT = 30.0
_BUSY_TIMEOUT_MS = int(_WRITE_LOCK_TIMEOUT * 1000)

# The pauses between attempts at the lock: the schedule SQLite's own busy
# handler uses (sqliteDefaultBusyCallback), so waiting on the loop instead of
# inside SQLite costs no extra latency when the lock frees up.
_BUSY_DELAYS: tuple[float, ...] = (
    0.001, 0.002, 0.005, 0.010, 0.015, 0.020, 0.025, 0.025, 0.025, 0.050, 0.050, 0.100,
)

_SYNCHRONOUS_MODES = ("NORMAL", "FULL")

# Writer connections whose `BEGIN IMMEDIATE` was already taken by
# `_begin_immediate`, keyed by id() (sqlite3.Connection takes no weakref). The
# `begin` listener consumes the mark instead of beginning a second time.
_pre_begun: "set[int]" = set()


def _attach_pragmas(
    engine: Engine,
    *,
    begin: str = "BEGIN",
    busy_timeout_ms: int = _BUSY_TIMEOUT_MS,
    synchronous: str = "NORMAL",
    shared_fsync: bool = False,
    autocheckpoint: Optional[int] = None,
    writer: bool = False,
) -> None:
    """Install `connect` + `begin` event listeners on the engine.

    The `connect` listener sets all PRAGMAs on each new physical SQLite
    connection (reader and writer pools see them independently — both
    must be set) and disables Python sqlite3's auto-COMMIT-before-DDL
    so SQLA can wrap CREATE TABLE / ALTER inside real transactions.

    The `begin` listener emits the actual `BEGIN` statement since
    setting `isolation_level=None` switches us to manual transaction
    control. Without this, a failing migration that issued DDL would
    leave the DDL committed even though SQLA "rolled back" the txn —
    because pysqlite had implicitly committed it first.

    ── Why the writer gets `BEGIN IMMEDIATE` ────────────────────────────
    A plain `BEGIN` is DEFERRED: the transaction takes no lock until its
    first statement, and a read-only one. A transaction that reads and
    then writes — which is nearly every interesting one, `save()` and
    `update_fields()` included — therefore has to UPGRADE a shared lock
    to an exclusive one partway through.

    SQLite refuses that upgrade with SQLITE_BUSY **immediately**, without
    consulting `busy_timeout`, whenever another connection is already
    writing. That is not a bug in SQLite: honouring the timeout there
    would deadlock, since both connections would sit holding a read lock
    waiting for the other to release one. So the caller gets "database is
    locked" with no waiting and no retry.

    Inside ONE process it never shows: the writer is a StaticPool of one
    connection, so writers already queue in Python. It appears the moment
    a second PROCESS opens the same file — N uvicorn workers, a cron job,
    a maintenance script running beside the app. Measured on a real site
    with 6 workers: 56% of writes failed and the log took 246.910 lock
    errors in 70 seconds. With `BEGIN IMMEDIATE` the lock is taken at the
    start, so there is nothing to upgrade and `busy_timeout` does its job:
    the same run finished with 0 lock errors and 40% more throughput.

    The reader keeps the deferred `BEGIN`: it never upgrades, and a
    deferred read is what lets WAL readers run beside the writer.

    ── Why the writer has `busy_timeout=0` ──────────────────────────────
    `busy_timeout` makes SQLite wait for the lock INSIDE the call, and on
    this layer that call runs on the event loop: while another process held
    the file, the whole worker — every request it was serving, reads
    included — stood still for up to 30 seconds (measured: a 3 s lock held
    elsewhere froze the loop for 3.04 s). So the writer fails fast instead,
    and `_begin_immediate` does the waiting with `asyncio.sleep`, on the
    same schedule SQLite would have used. The writer paths take the lock
    there first and mark the connection in `_pre_begun`; this listener
    then has nothing left to begin.

    A writer path that did NOT take the lock first (`close()`, or a caller
    who commits inside `transaction()` and keeps going) still works: it
    falls back to the old blocking wait for that one BEGIN, rather than
    failing on the first contention.
    """

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record):
        _register_decimal_sql(dbapi_conn)
        cur = dbapi_conn.cursor()
        try:
            journal = None
            for sql in _PRAGMAS:
                row = cur.execute(sql).fetchone()
                if sql.startswith("PRAGMA journal_mode"):
                    journal = row[0] if row else None
            mode = synchronous
            # A durable writer on a WAL file commits without the fsync: the
            # caller waits for one fsync shared with other commits instead
            # (`_durability_ticket`). Not in WAL, SQLite keeps doing it.
            if shared_fsync and str(journal).lower() == "wal":
                mode = "NORMAL"
                _shared_fsync_writers.add(engine)
            elif shared_fsync:
                _shared_fsync_writers.discard(engine)
            cur.execute(f"PRAGMA synchronous={mode}")
            if autocheckpoint is not None:
                cur.execute(f"PRAGMA wal_autocheckpoint={autocheckpoint}")
            # Last, so the PRAGMAs above still wait like any connection does.
            cur.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
        except BaseException:
            cur.close()
            dbapi_conn.close()          # nobody else would (the audit of 0.30.0)
            raise
        cur.close()
        # Make DDL transactional. See SQLA "Serializable isolation /
        # Savepoints / Transactional DDL" recipe for pysqlite.
        try:
            dbapi_conn.isolation_level = None
        except AttributeError:
            pass

    @event.listens_for(engine, "begin")
    def _do_begin(conn):
        # With isolation_level=None we issue BEGIN ourselves so SQLA's
        # transactional semantics work for DDL too.
        dbapi = conn.connection.dbapi_connection
        if id(dbapi) in _pre_begun:
            _pre_begun.discard(id(dbapi))      # `_begin_immediate` already did it
            return
        if id(dbapi) in _in_our_transaction:
            # A transaction() block whose transaction the caller ended with
            # conn.commit() or conn.rollback(): what it writes next would be
            # thrown away when the block ends (the 0.23.1 audit, C7).
            raise sa_exc.InvalidRequestError(
                "this transaction() block's transaction was ended by "
                "conn.commit() or conn.rollback(): a write after it would never "
                "be committed; end the block instead"
            )
        if busy_timeout_ms:
            conn.exec_driver_sql(begin)
            return
        dbapi.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        try:
            conn.exec_driver_sql(begin)
        finally:
            dbapi.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")

    if not writer:
        @event.listens_for(engine, "checkin")
        def _on_checkin(_dbapi_conn, record):
            # From a read that was running when `close()` disposed the engine:
            # the file stayed open until a garbage collection (the audit of
            # 0.30.0).
            marker = _engine_markers.get(engine)
            if marker is not None and marker.disposed:
                record.invalidate()

        return

    @event.listens_for(engine, "before_cursor_execute")
    def _refuse_outside_the_transaction(conn, cursor, statement, *_):
        # Only in one of esuls's transactions (`_guarded`), and not a BEGIN:
        # a caller who commits inside `transaction()` and goes on starts one.
        dbapi = conn.connection.dbapi_connection
        if id(dbapi) not in _in_our_transaction:
            return
        if not dbapi.in_transaction and statement.lstrip()[:5].upper() != "BEGIN":
            # As SQLAlchemy's own errors: raised here, before its execute,
            # a bare sqlite3 error would reach the caller unwrapped.
            raise _wrap_db_error(sqlite3.OperationalError(_LOST), statement, None, conn.dialect)
        if _ENDS_IT.match(statement):
            # SQLAlchemy would not know: the block, committed, was then told
            # it had been rolled back, and a retry wrote it twice (found
            # re-running the audit on 0.27.0).
            raise sa_exc.InvalidRequestError(
                f"{statement.strip()[:40]!r} inside an esuls transaction: the "
                f"block commits when it ends, or rolls back on an exception; "
                f"to end it early use conn.commit() or conn.rollback()"
            )


class _EngineDisposalMarker:
    """Mutable token shared between `close()` and the GC finalizer.

    Stored in `_engine_markers` (a WeakKeyDictionary keyed on the engine,
    because SQLA's Engine does not accept arbitrary attributes, so we can't
    private attribute). `close()` flips `disposed=True` BEFORE actually
    disposing; the GC finalizer, when it later fires, checks the flag:
    still False ⇒ the user dropped the engine without calling `close()`,
    and we emit a `ResourceWarning` so the leak doesn't go silent.
    """
    __slots__ = ("disposed",)

    def __init__(self):
        self.disposed = False


# Engine → marker map. WeakKeyDictionary auto-drops entries when the
# engine is GC'd; the marker survives until the finalizer also runs
# (the finalizer closes over the marker via its arg list).
_engine_markers: "weakref.WeakKeyDictionary[Engine, _EngineDisposalMarker]" = (
    weakref.WeakKeyDictionary()
)


def _maybe_warn_undisposed_engine(db_path: str, marker: _EngineDisposalMarker) -> None:
    """Emit ResourceWarning iff the engine reached GC without being disposed.

    Runs in `weakref.finalize` context, so it must be import-time-safe and
    not require a running event loop. We only warn — the actual fd-level
    cleanup is the OS's responsibility. The engines are registered per file
    until `close()`, so in practice this runs at interpreter exit.
    """
    if marker.disposed:
        return
    warnings.warn(
        f"AsyncDB engine for {db_path!r} was garbage-collected without "
        f"`await db.close()`. Its connections stayed open until process "
        f"exit. Always call `await db.close()` "
        f"or use `async with AsyncDB(...)`.",
        ResourceWarning,
        stacklevel=2,
    )


def _get_engines(db_path: Path) -> tuple[Engine, Engine]:
    """Return the process-wide (writer, reader) engines for `db_path`.

    No active disposal happens from a finalizer — a finalizer triggered at GC
    may run at an arbitrary point. Instead we register a `ResourceWarning`
    finalizer that fires only when the engine was dropped without `close()`,
    surfacing the leak instead of letting it go silent.
    """
    key = str(db_path)
    with _db_state_guard:
        pair = _engines_by_path.get(key)
        if pair is not None:
            return pair
        _refuse_if_open_in_the_parent(key)

    # Built, not parsed: in "sqlite:///shop?1.db" the "?" starts the URL's
    # query, and shop?1.db and shop?2.db were both the file "shop" (the 0.23.1
    # audit, C12).
    url = URL.create("sqlite", database=key)
    with _db_state_guard:
        synchronous = _synchronous_by_path.get(key, "NORMAL")
    writer = create_engine(
        url,
        poolclass=StaticPool,           # one underlying conn; write lock serialises
        connect_args={"timeout": 30.0, "check_same_thread": False},
    )
    # No limit on the reader connections: a checkout happens on the event loop,
    # and an empty pool made it wait there. A ninth `stream()` or read-only
    # transaction at once froze every task of the process for 30 s, then
    # failed (the 0.23.1 audit, B11). Past `pool_size` a connection is closed
    # when it is given back.
    reader = create_engine(
        url,
        pool_size=4,
        max_overflow=-1,
        pool_recycle=3600,
        connect_args={"timeout": 30.0, "check_same_thread": False},
    )
    # The writer takes its lock up front and waits for it on the event loop,
    # not inside SQLite (see `_attach_pragmas`); the reader stays deferred so
    # WAL readers keep running beside it.
    _attach_pragmas(writer, begin="BEGIN IMMEDIATE", busy_timeout_ms=0,
                    synchronous=synchronous, shared_fsync=synchronous == "FULL",
                    autocheckpoint=_CHECKPOINT_BACKSTOP, writer=True)
    _attach_pragmas(reader, synchronous=synchronous)
    _writer_synchronous[writer] = synchronous

    # Attach a disposal marker per engine via a WeakKeyDictionary. The
    # finalizer captures the marker in its arg list so it survives even
    # after the WKD entry is auto-cleaned on engine GC.
    for engine in (writer, reader):
        marker = _EngineDisposalMarker()
        _engine_markers[engine] = marker
        weakref.finalize(engine, _maybe_warn_undisposed_engine, key, marker)

    with _db_state_guard:
        # Another thread may have built the pair while we were: keep theirs and
        # drop ours, so the process never holds two engines for one file.
        existing = _engines_by_path.get(key)
        if existing is not None:
            writer.dispose()
            reader.dispose()
            return existing
        _engines_by_path[key] = (writer, reader)
    return writer, reader


# ─── the write path: lock wait, precompiled statements, group commit ─────
#
# Three things happen here, each one measured before it was written:
#
# 1. The wait for ANOTHER PROCESS's write lock happens on the event loop
#    (`_begin_immediate`), never inside SQLite. A worker waiting for the file
#    keeps serving everything else.
#
# 2. Point writes (`save`, `update_fields`, `delete` by id) run a statement
#    compiled ONCE per shape (`_FastStmt`) on the raw sqlite3 connection.
#    SQLAlchemy could not cache the upsert (`ON CONFLICT DO UPDATE` has no cache
#    key), so it rebuilt and recompiled it on every save: 334 µs per save
#    against 15 µs for the same upsert + COMMIT in sqlite3. Errors are wrapped
#    back into the SQLAlchemy exceptions callers already catch.
#
# 3. Point writes that find the writer busy queue up per database file, and
#    the queue commits them as ONE transaction (`_drain_writes`), each inside a
#    SAVEPOINT so one bad write fails alone. Under `synchronous=FULL` a commit
#    waits for the disk (~1.1 ms here); one per write capped the file at ~900
#    writes/s, one per group does not. With nothing in the way a write never
#    queues: it runs at once, as before (`_try_inline_write`).

# PRAGMA synchronous per database FILE, as declared by `AsyncDB(synchronous=)`.
_synchronous_by_path: "dict[str, str]" = {}
# What each writer engine was actually built with.
_writer_synchronous: "weakref.WeakKeyDictionary[Engine, str]" = weakref.WeakKeyDictionary()


def _declare_synchronous(key: str, mode: str) -> None:
    """Record `PRAGMA synchronous` for a database file, refusing a conflict.

    It is a property of the file's connections, which every AsyncDB on the file
    shares, so two declarations must agree — and must come before the file is
    first opened, because an open connection is not reconfigured behind the
    back of the code already using it.
    """
    with _db_state_guard:
        declared = _synchronous_by_path.get(key)
        if declared is not None and declared != mode:
            raise ValueError(
                f"{key}: synchronous={mode!r} conflicts with synchronous="
                f"{declared!r} declared by another AsyncDB on the same file"
            )
        pair = _engines_by_path.get(key)
        if pair is not None and _writer_synchronous.get(pair[0], "NORMAL") != mode:
            raise ValueError(
                f"{key}: already open with synchronous="
                f"{_writer_synchronous.get(pair[0], 'NORMAL')!r}; declare "
                f"synchronous={mode!r} on the AsyncDB instances before first use"
            )
        _synchronous_by_path[key] = mode


def _is_durable(writer: Engine) -> bool:
    """True when this writer's commits must survive a power cut (synchronous=FULL)."""
    return _writer_synchronous.get(writer, "NORMAL") != "NORMAL"


# ─── durable commits share one fsync ─────────────────────────────────────
#
# Under synchronous=FULL SQLite fsyncs the WAL INSIDE every COMMIT, holding the
# file's write lock: one fsync per transaction and one transaction at a time,
# so a file could not commit more durable transactions per second than its disk
# does fsyncs — measured ~220 trades/s on a disk whose fsync took ~4.5 ms,
# whether 1 task or 64 sent them.
#
# Committing several transactions as ONE would lift that, and break what a
# transaction sees: one that reads through the reader (`get_by_id` inside the
# block) would miss the writes of those grouped before it, still uncommitted,
# and a balance read that way loses updates. So every transaction still
# commits alone, visible to everyone the moment it does, exactly as before; it
# is only the fsync that is shared. A durable writer on a WAL file runs
# synchronous=NORMAL — its COMMIT writes the WAL without the fsync — and the
# caller then waits for an fsync of the WAL that STARTED after its commit, so
# covers it, as it covers every other commit that finished before it began.
# It runs in a thread, after the write lock is released: the next
# transactions commit while the disk works. Measured with 64 tasks, one trade
# per transaction: ~220/s before, ~2,100/s after.
#
# The COMMIT itself still runs in a thread too (`_WriterThread`): it writes to
# the WAL that another thread may be fsyncing at that moment, and the write can
# wait for the disk with it. Run on the loop, it committed ~20% more trades and
# froze it for up to 12 ms at a time, 22 on a slower disk.
#
# The one difference from SQLite's FULL: during that fsync another connection
# can already read a commit that a power cut would still undo. Its caller has
# not been told yet that it is durable.

# Durable writers whose file is in WAL: their commits skip the fsync.
_shared_fsync_writers: "weakref.WeakSet[Engine]" = weakref.WeakSet()


def _needs_shared_fsync(db_path: Path) -> bool:
    """True when a commit on this file is durable only once `_durability_ticket` completes."""
    with _db_state_guard:
        pair = _engines_by_path.get(str(db_path))
    return pair is not None and pair[0] in _shared_fsync_writers


# What SQLite itself calls on the WAL: fdatasync where there is one.
_sync_fd = getattr(os, "fdatasync", os.fsync)


class _WalFd:
    """A descriptor of a file's -wal, kept open from its first commit to close().

    Linux reports a failed writeback once to each open descriptor of the file,
    and to one opened afterwards only if nobody has seen it yet. A descriptor
    opened for each fsync missed an error another process, or the background
    checkpoint, had seen first: the fsync succeeded, and the commits it
    confirmed as durable were lost in a power cut (found re-running the audit
    on 0.27.0).
    """
    __slots__ = ("fd", "ino", "guard")

    def __init__(self):
        self.fd: Optional[int] = None
        self.ino: Optional[tuple] = None
        self.guard = threading.Lock()

    def keep(self, wal: str) -> bool:
        """Have a descriptor of the -wal there is now; False if there is none."""
        try:
            st = os.stat(wal)
        except FileNotFoundError:
            return False
        if self.ino != (st.st_dev, st.st_ino):
            fd = os.open(wal, os.O_RDONLY)  # a WAL made anew: the old one is gone
            self.drop()
            self.fd, self.ino = fd, (st.st_dev, st.st_ino)
        return True

    def drop(self) -> None:
        if self.fd is not None:
            with contextlib.suppress(OSError):
                os.close(self.fd)
        self.fd = self.ino = None


_wal_fds: "dict[str, _WalFd]" = {}


def _keep_wal_fd(path: str) -> None:
    """Open the descriptor `_fsync_wal` uses, if not yet: right after a commit,
    before its pages can be written back."""
    kept = _wal_fds.get(path)
    if kept is None:
        kept = _wal_fds.setdefault(path, _WalFd())
    if kept.fd is None:
        with kept.guard, contextlib.suppress(OSError):
            kept.keep(path + "-wal")


def _drop_wal_fd(path: str) -> None:
    kept = _wal_fds.pop(path, None)
    if kept is not None:
        with kept.guard:
            kept.drop()


def _fsync_wal(path: str, sync_dir: bool) -> None:
    """Flush the file's WAL: every frame written before the call is on disk after it.

    The first time, the directory too, as SQLite does for a WAL it created:
    otherwise the WAL's own directory entry could be lost with the frames.
    """
    kept = _wal_fds.get(path)
    if kept is None:
        kept = _wal_fds.setdefault(path, _WalFd())
    with kept.guard:
        if not kept.keep(path + "-wal"):
            return  # no WAL: a checkpoint moved everything into the file, and synced it
        try:
            _sync_fd(kept.fd)
        except OSError as e:
            raise _FsyncFailed(*e.args) from e
    if sync_dir:
        try:
            dir_fd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
        except OSError:
            return  # a platform that cannot open directories (Windows): nothing to sync
        try:
            try:
                os.fsync(dir_fd)
            except OSError as e:
                raise _FsyncFailed(*e.args) from e
        finally:
            os.close(dir_fd)


class _FsyncFailed(OSError):
    """The fsync itself failed, not opening the file for it: only this makes
    a file distrusted (`_fsync_failed`). Running out of descriptors once (a
    burst of readers) did, and every durable write failed afterwards, while
    committing (found re-running the audit on 0.27.0)."""


class _FsyncRounds:
    """The fsyncs of one file's WAL, in one event loop.

    On a thread of their own: in the loop's default pool a durable save()
    waited behind long reads, 15 s behind 24 unindexed finds (found
    re-running the audit on 0.27.0)."""
    __slots__ = ("next", "task", "dir_synced", "thread")

    def __init__(self):
        self.next: "Optional[asyncio.Future]" = None
        self.task: "Optional[asyncio.Task]" = None
        self.dir_synced = False
        self.thread = _WriterThread("esuls-fsync")


def _durability_ticket(db_path: Path) -> "asyncio.Future":
    """A future that completes once everything committed so far is on disk.

    The round it belongs to has not started yet, so it covers every commit
    that finished before this call. The future is shared by the whole round:
    await it through `asyncio.shield`, or a cancelled caller would cancel it
    for everyone.
    """
    state = _db_loop_state()
    key = str(db_path)
    rounds = state["fsyncs"].get(key)
    if rounds is None:
        rounds = state["fsyncs"][key] = _FsyncRounds()
    loop = asyncio.get_running_loop()
    if rounds.next is None:
        rounds.next = loop.create_future()
    ticket = rounds.next
    _keep_wal_fd(key)
    if rounds.task is None:
        # Under `asyncio.eager_task_factory` the task runs at once, up to its
        # first await, and takes `rounds.next` with it: returning that, None,
        # made a durable commit return before its fsync, and a queued `save()`
        # fail after writing (the 0.23.1 audit, B8).
        rounds.task = _started(loop, _run_fsyncs(rounds, key))
    return ticket


# Files whose WAL failed an fsync, and the error. Linux may drop the pages a
# failed fsync was writing and report success on the next one: every commit
# after it was confirmed as durable, and a power cut lost them all, the WAL
# being unreadable past the hole (the 0.23.1 audit, B7). So no durable commit
# is confirmed on that file any more, until the last AsyncDB on it closes and
# the next open reads what the disk has. SQLite does the same for its own
# fsyncs: after an I/O error it gives up on the file.
_fsync_failed: "dict[str, BaseException]" = {}


def _fsync_error(path: str, e: BaseException) -> sa_exc.OperationalError:
    return sa_exc.OperationalError(
        f"fsync {path}-wal failed: what was committed since may not survive a "
        f"power cut, so no write is confirmed as durable on this file until it "
        f"is closed and opened again", None, e,
    )


async def _run_fsyncs(rounds: _FsyncRounds, path: str) -> None:
    """Run fsync rounds while commits wait for one: each round takes every ticket
    issued while the previous one ran."""
    current = None
    try:
        while rounds.next is not None:
            current, rounds.next = rounds.next, None
            try:
                failed = _fsync_failed.get(path)
                if failed is not None:
                    raise failed.with_traceback(None)       # it grew at every raise
                await rounds.thread.run(
                    functools.partial(_fsync_wal, path, not rounds.dir_synced)
                )
            except Exception as e:
                if isinstance(e, _FsyncFailed):
                    _fsync_failed.setdefault(path, e)
                    error = _fsync_error(path, e)
                else:
                    error = sa_exc.OperationalError(
                        f"committed, but not confirmed on disk: the fsync of "
                        f"{path}-wal could not run", None, e,
                    )
                if not current.done():
                    current.set_exception(error)
            else:
                rounds.dir_synced = True
                if not current.done():
                    current.set_result(None)
            current = None
    except BaseException:
        # The loop is shutting down: nobody may wait for a round that won't run.
        for fut in (current, rounds.next):
            if fut is not None and not fut.done():
                fut.cancel()
        rounds.next = None
        raise
    finally:
        rounds.task = None


def _ticket_after_commit(db_path: Path, writer: Engine) -> "Optional[asyncio.Future]":
    """Right after a commit on `writer`, still holding the write lock: what to
    wait for before telling the caller, or None when the COMMIT itself was
    durable.

    Asked of the writer that committed, not of the file's current engines:
    those may have been closed or replaced meanwhile, and the answer was then
    "no fsync needed" for a commit that had skipped it (the 0.23.1 audit, B6).
    """
    return _durability_ticket(db_path) if writer in _shared_fsync_writers else None


def _started(loop, coro) -> "Optional[asyncio.Task]":
    """`loop.create_task(coro)`, or None if it already ran to its end: an eager
    task factory runs it at once, and its `finally` has cleared the field the
    caller is about to fill."""
    task = loop.create_task(coro)
    return None if task.done() else task


async def _until_durable(ticket: "Optional[asyncio.Future]") -> None:
    if ticket is not None:
        await asyncio.shield(ticket)


# The writer's sqlite3 connection, per engine. A StaticPool holds exactly one,
# and every SQLAlchemy Connection on the writer wraps that same object, so the
# point-write path can use it directly — under the write lock, like everyone.
_writer_dbapis: "weakref.WeakKeyDictionary[Engine, sqlite3.Connection]" = (
    weakref.WeakKeyDictionary()
)


def _writer_dbapi(writer: Engine) -> sqlite3.Connection:
    dbapi = _writer_dbapis.get(writer)
    if dbapi is None:
        try:
            # Opening it runs the `connect` PRAGMAs. `raw_connection()` does not
            # wrap their errors the way `writer.connect()` does, so do it here.
            proxied = writer.raw_connection()
        except sqlite3.Error as e:
            raise _wrap_db_error(e, None, None, writer.dialect) from e
        try:
            dbapi = proxied.dbapi_connection
        finally:
            proxied.close()            # StaticPool keeps the connection open
        _writer_dbapis[writer] = dbapi
    return dbapi


def _forget_writer_dbapi(writer: Engine) -> None:
    """Drop a cached connection that turned out closed (the engine was disposed)."""
    _writer_dbapis.pop(writer, None)


def _rollback_quietly(dbapi) -> None:
    try:
        if dbapi.in_transaction:
            dbapi.rollback()
    except Exception:
        pass


def _begin(dbapi) -> None:
    """`BEGIN IMMEDIATE` on the writer, by whoever holds the file's locks.

    A transaction already open there is nobody's: Ctrl-C arrived in the middle
    of a write, and the loop went on (`python -m asyncio`, a notebook). Every
    later write failed, and the other processes found the file locked (the
    audit of 0.30.0)."""
    try:
        dbapi.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as e:
        if "within a transaction" not in str(e):
            raise
        logger.warning("a write interrupted halfway is rolled back")
        dbapi.rollback()
        dbapi.execute("BEGIN IMMEDIATE")


def _in_transaction(dbapi) -> bool:
    try:
        return dbapi.in_transaction
    except sqlite3.Error:               # closed under us
        return False


def _wrap_db_error(exc: BaseException, statement: Optional[str], params, dialect):
    """The exception SQLAlchemy would have raised for `exc` on `statement`.

    The point-write path talks to sqlite3 directly, and callers catch
    `sqlalchemy.exc.IntegrityError`, `OperationalError`, `StatementError`…
    — the tests do too. `DBAPIError.instance` is the factory SQLAlchemy uses
    itself: a sqlite3 error becomes its typed counterpart with `.orig` set, any
    other exception (a type processor rejecting a value) a `StatementError`.
    """
    if isinstance(exc, sa_exc.SQLAlchemyError):
        return exc
    return sa_exc.DBAPIError.instance(
        statement, params, exc, sqlite3.Error, dialect=dialect,
    )


# ─── processes take turns ────────────────────────────────────────────────
#
# SQLite has no queue: whoever finds the file locked can only try again later,
# and a process with more writes to do frees it for ~50 µs at a time. Trying
# seldom keeps missing that moment (0.21.0, 8 processes x 16 tasks: one process
# committed 38 trades in 4 s, another 4,250); trying often burns CPU.
#
# So the processes queue in the kernel, on two locks of their own. They are
# taken on the -wal, where SQLite locks nothing, at offsets no WAL reaches:
#
#   * TURN is held by the process that is writing;
#   * NEXT by the one that comes after it, asleep until TURN is free. The
#     others sleep on NEXT, and Linux wakes them in order of arrival.
#
# A process keeps its turn for as long as it has writes ready, up to
# `_TURN_SECONDS`, and in a series of writes for two more steps of its event loop
# after each one, in case another follows. Then it looks whether somebody holds NEXT: if so it
# goes to the back of the queue, if not it goes on. Waiting costs no CPU, and
# taking a turn nobody wants costs ~1 µs.
#
# A process that does not run (SIGSTOP or Ctrl-Z, a paused container, a
# debugger) keeps the locks it holds. (Not its place among those asleep for
# one: Linux takes that out while the process is stopped, and puts it back when
# it runs again.) Holding NEXT, it kept the others waiting for a turn that was
# free; holding TURN, it kept the turn. The others got by trying `BEGIN
# IMMEDIATE` every 0.1 s, and each time two of them met there one waited 0.1 s
# more: up to 0.4-0.6 s per transaction (the 0.27.0 audit, C10).
#
# So a process waiting for its turn looks at the queue, `_TURN_LOOK` after it
# lined up and every `_TURN_PATIENCE` after that. NEXT held with TURN free, and
# still so at two more looks (`_TURN_RELOOKS`); TURN held with the file free
# after `_TURN_STUCK` as the next in line; both held with the file free, at two
# looks in a row: whoever holds them does not run. It gives its place up
# (`_Place`, a descriptor of its own, whose locks go with it) and moves to a new
# pair of locks, the next GENERATION of the queue, two bytes further on. A
# process that finds a newer generation in use follows it there, at its next
# turn or when the file turns out locked during one; so does, once it runs
# again, the one that did not.
#
# This is only good manners, not what keeps the data safe: that is still
# `BEGIN IMMEDIATE`. A process that does not queue (an older esuls, the sqlite3
# shell) is met there, by `_retry_while_busy`. The kernel frees all these locks
# when their process dies.
#
# They are OFD locks, owned by the open file and not by the process: the plain
# POSIX ones would be dropped whenever this process closes any descriptor of
# the -wal, as `_wal_salts_at` does. Only Linux has them, with this layout of
# `struct flock`; elsewhere every turn is free and processes meet at `BEGIN`.
try:
    import fcntl
    _TURNS = sys.platform == "linux" and struct.calcsize("P") == 8
except ImportError:                     # pragma: no cover  (Windows)
    _TURNS = False

# The kernel's numbers (asm-generic/fcntl.h), not `fcntl.F_OFD_*`: uv's builds of
# Python are compiled against headers older than these locks and lack the names.
_OFD_GETLK, _OFD_SETLK, _OFD_SETLKW = 36, 37, 38

# How long a process goes on writing while others wait. Each change of process
# costs ~0.5 ms or more: the new one starts from an empty page cache.
_TURN_SECONDS = 0.010
# The first look at the queue after lining up; and, when it finds NEXT held and
# TURN free, how long after it the looks that confirm it come. Between two turns
# that is so for a moment, and turns last 10 ms: looks 10 ms apart kept falling
# on that moment (16 busy processes: a move for nothing in 2 runs of 3).
_TURN_LOOK = 0.010
_TURN_RELOOKS = (0.003, 0.007)
# Without a turn for this long, try `BEGIN IMMEDIATE` all the same, and again
# each time it passes: the process whose turn it is may be stuck between two
# writes, with the file free.
_TURN_PATIENCE = 0.1
# The next in line knows more: a turn is over after `_TURN_SECONDS`, or with the
# transaction under way. So it tries after this, then twice as long each time,
# up to `_TURN_PATIENCE` (at 0.1 s from the start, a writer that left the turn
# with its loop stopped cost the others 100 ms each: the audit of 0.30.0).
_TURN_STUCK = 0.02
# A turn that arrives while the event loop is stuck is passed on after this.
_TURN_ANSWER = 0.1
# TURN of generation 0, where every esuls since 0.22 queues; NEXT is the byte
# after it, and generation n is 2n bytes further on.
_TURN_AT = 1 << 60


def _flock(kind: str, offset: int, length: int = 1) -> bytes:
    """A `struct flock`; l_pid must be 0 for an OFD lock. Length 0: to the end."""
    return struct.pack("hhqqi4x", getattr(fcntl, kind), os.SEEK_SET, offset, length, 0)


def _found_at(answer: bytes) -> Optional[int]:
    """Where the lock `_OFD_GETLK` found starts; None if it found none."""
    kind, _, start, _, _ = struct.unpack("hhqqi4x", answer)
    return None if kind == fcntl.F_UNLCK else start


class _Generation:
    """The locks of one generation of the queue."""
    __slots__ = ("number", "next_at", "take_turn", "free_turn", "take_next",
                 "free_next", "ahead", "newer")

    def __init__(self, number: int):
        turn = _TURN_AT + 2 * number
        self.number, self.next_at = number, turn + 1
        self.take_turn, self.free_turn = _flock("F_WRLCK", turn), _flock("F_UNLCK", turn)
        self.take_next = _flock("F_WRLCK", turn + 1)
        self.free_next = _flock("F_UNLCK", turn + 1)
        self.ahead = _flock("F_WRLCK", turn + 1, 0)     # NEXT and every newer one
        self.newer = _flock("F_WRLCK", turn + 2, 0)


@functools.lru_cache(maxsize=64)
def _generation(number: int) -> _Generation:
    return _Generation(number)


def _generation_at(offset: int) -> int:
    return (offset - _TURN_AT) // 2


if _TURNS:
    _TAKE_TURN, _FREE_TURN = _generation(0).take_turn, _generation(0).free_turn
    _TAKE_NEXT, _FREE_NEXT = _generation(0).take_next, _generation(0).free_next

# The newest generation this process has queued in, per file.
_turn_generations: "dict[str, int]" = {}

# Every descriptor of a -wal the queue has open. A forked child closes its
# copies: one left open would keep the turn of a parent that died taken.
# Reentrant: the garbage collector may close one (`_Turn._close`) in a thread
# that is opening another.
_turn_fds: "set[int]" = set()
_turn_fds_guard = threading.RLock()


def _open_turn_fd(path: str) -> Optional[int]:
    with _turn_fds_guard:
        try:
            fd = os.open(path + "-wal", os.O_RDWR | os.O_CLOEXEC)
        except OSError:
            return None                 # not there yet, or not a WAL file
        _turn_fds.add(fd)
        return fd


def _close_turn_fd(fd: int) -> None:
    """Close it: its locks go with it."""
    with _turn_fds_guard:
        if fd in _turn_fds:
            _turn_fds.discard(fd)
            os.close(fd)


def _detach(finalizer) -> None:
    if finalizer is not None:
        finalizer.detach()


class _Place:
    """One wait for the turn: a descriptor of its own, and a thread asleep on it.

    Of its own so that it can be given up: the request asleep in the kernel
    cannot be taken back, but whatever it gets goes with the descriptor, which
    the thread closes as soon as it wakes. Until then the next one of this
    process to queue takes it over (`_place_given_up`).
    """
    __slots__ = ("path", "fd", "gen", "loop", "future", "arrived", "mutex", "answered",
                 "has_next", "next_since", "got", "dropped", "over", "born", "looked",
                 "suspect", "next_try", "tries")

    def __init__(self, path: str, fd: int, gen: _Generation, loop,
                 arrived: "Callable[[_Place], None]"):
        self.path, self.fd, self.gen = path, fd, gen
        self.mutex = threading.Lock()
        self.answered = threading.Event()
        self.has_next = self.got = self.dropped = False
        self.over = False               # the thread has nothing left to do
        self._begin(loop, arrived)

    def _begin(self, loop, arrived) -> None:
        self.loop, self.arrived, self.future = loop, arrived, loop.create_future()
        self.born = self.next_since = monotonic()
        self.looked = False
        self.suspect = 0                # looks in a row that found the queue stuck
        self.next_try = self.born + _TURN_PATIENCE
        self.tries = 0                  # of `BEGIN`, as the next in line

    def take_over(self, loop, arrived) -> bool:
        """Wait in it again, for somebody else, if its thread is still asleep."""
        with self.mutex:
            if not self.dropped or self.fd is None or self.got or self.over:
                return False
            try:
                wal, mine = os.stat(self.path + "-wal"), os.fstat(self.fd)
                if (wal.st_dev, wal.st_ino) != (mine.st_dev, mine.st_ino):
                    return False        # of a database since replaced
                if self.has_next:       # let go by `drop()`
                    fcntl.fcntl(self.fd, _OFD_SETLK, self.gen.take_next)
            except OSError:
                return False            # another is next now
            self.dropped = False
            self._begin(loop, arrived)
            return True

    def close(self) -> None:
        """Once, under `mutex`: the number may be another file's by the second."""
        fd, self.fd = self.fd, None
        if fd is not None:
            _close_turn_fd(fd)

    def next_look(self, now: float) -> float:
        if not self.looked:
            return self.born + _TURN_LOOK - now
        if self.suspect:
            return _TURN_RELOOKS[self.suspect - 1]
        return self.next_try - now

    def drop(self) -> None:
        """Give it up: NEXT goes now, anything else when the thread wakes."""
        with self.mutex:
            self.dropped = True
            if self.over:
                self.close()
            elif self.has_next:
                with contextlib.suppress(OSError):
                    fcntl.fcntl(self.fd, _OFD_SETLK, self.gen.free_next)
            self.loop = self.arrived = self.future = None
            if self.fd is None:
                return
        with _turn_fds_guard:
            others = _given_up.get(self.path, ())
            _given_up[self.path] = [p for p in others if p.fd is not None] + [self]


# Places given up whose thread was still asleep, by file. Behind a process
# stopped inside a transaction every `asyncio.run(db.save())` that timed out
# left one more thread and descriptor (the audit of 0.30.0).
_given_up: "dict[str, list[_Place]]" = {}


def _place_given_up(path: str, gen: _Generation, loop, arrived) -> Optional[_Place]:
    if path not in _given_up:
        return None
    with _turn_fds_guard:
        places = _given_up.pop(path, [])
    found = None
    kept = []
    for place in places:
        if found is None and place.gen is gen and place.take_over(loop, arrived):
            found = place
        elif place.fd is not None:
            kept.append(place)
    if kept:
        with _turn_fds_guard:
            _given_up.setdefault(path, []).extend(kept)
    return found


def _line_up(place: _Place) -> None:
    """In a thread: sleep until the turn is ours, then tell the loop."""
    fd, gen = place.fd, place.gen
    got = False
    try:
        fcntl.fcntl(fd, _OFD_SETLKW, gen.take_next)
        with place.mutex:
            if place.dropped:
                place.close()
                return
            place.has_next, place.next_since = True, monotonic()
        fcntl.fcntl(fd, _OFD_SETLKW, gen.take_turn)
        got = True
        fcntl.fcntl(fd, _OFD_SETLK, gen.free_next)
    except OSError as e:
        logger.debug(f"no turn on {fd}: {e}")
    with place.mutex:
        place.has_next = False
        if place.dropped:
            place.close()
            return
        place.got, place.over = got, not got
        loop, arrived = place.loop, place.arrived
    try:
        loop.call_soon_threadsafe(arrived, place)
    except RuntimeError:                # the loop is closed
        with place.mutex:
            place.dropped = True
            place.close()
        return
    if got and not place.answered.wait(_TURN_ANSWER):
        with place.mutex:
            if place.answered.is_set():
                return
            # The loop is stuck: on to the next one.
            place.got, place.over = False, True
            with contextlib.suppress(OSError):
                fcntl.fcntl(fd, _OFD_SETLK, gen.free_turn)
            if place.dropped or loop.is_closed():       # nobody will close it
                place.dropped = True
                place.close()


# What a look at the queue says to do (`_Turn.look`).
_WAIT = "wait"              # go on waiting
_AGAIN = "again"            # the place is gone: try `take()` again
_TRY = "try"                # try `BEGIN IMMEDIATE`; if the file is free, write
_TRY_PAST = "try past"      # the same; if the file is free, move on as well:
                            # next in line, the turn's holder does not run


class _Turn:
    """One event loop's place in the queue of processes writing to a file.

    Every method runs on the loop; the waiting happens in `_line_up`.
    """
    __slots__ = ("path", "fd", "gen", "held", "holder", "since", "place", "missed",
                 "passed", "_free",
                 "_writer", "_close", "_let_go", "__weakref__")

    def __init__(self, path: str):
        self.path = path
        self.fd: Optional[int] = None
        self.gen = _generation(_turn_generations.get(path, 0)) if _TURNS else None
        self.held = False
        # The descriptor that holds the turn: `fd`, or the one of the `_Place`
        # it came to, and how to let it go.
        self.holder: Optional[int] = None
        self._free: Optional[bytes] = None
        self._let_go = None
        self.since = 0.0                # when the current turn began
        self.place: Optional[_Place] = None     # while waiting for the turn
        self.missed = False             # it came while the loop was busy, and went on
        self.passed = 0                 # `got_past()` in a row
        self._writer: Callable[[], Optional[Engine]] = lambda: None
        self._close = None

    @property
    def line(self) -> "Optional[asyncio.Future]":
        """Pending while queued."""
        place = self.place
        return None if place is None else place.future

    def _open(self, writer: Engine) -> None:
        """(Re)open the -wal. It lives as long as the writer's connection does."""
        self.close()
        fd = _open_turn_fd(self.path)
        if fd is None:
            return
        self.fd = fd
        self._writer = weakref.ref(writer)
        self._close = weakref.finalize(self, _close_turn_fd, fd)
        _open_turns.add(self)

    def close(self) -> None:
        """Let the file go, unless it is in use; then the next writer does."""
        if self.held or self.place is not None:
            return
        if self._close is not None:
            self._close()
        self.fd = self._close = None

    def take(self, writer: Engine) -> bool:
        """Take the turn if nobody is ahead; False means `queue()` for it."""
        if self.held or not _TURNS:
            return True
        if self.place is not None:
            return False
        if self.fd is None or self._writer() is not writer:
            self._open(writer)
            if self.fd is None:
                return True
        try:
            now = monotonic()
            if now - self.since > _TURN_SECONDS:
                while True:
                    ahead = _found_at(fcntl.fcntl(self.fd, _OFD_GETLK, self.gen.ahead))
                    if ahead is None:
                        break
                    if ahead <= self.gen.next_at:
                        return False    # somebody is next
                    # The others queue in a newer generation: there.
                    self.move(_generation_at(ahead))
                self.since = now
            fcntl.fcntl(self.fd, _OFD_SETLK, self.gen.take_turn)
        except BlockingIOError:
            return False
        except OSError:                 # a file system without these locks
            return True
        self.held, self.holder, self._free = True, self.fd, self.gen.free_turn
        return True

    def expired(self) -> bool:
        return monotonic() - self.since > _TURN_SECONDS

    def end(self) -> None:
        if self.held:
            self.held = False
            if self.holder == self.fd:
                with contextlib.suppress(OSError):
                    fcntl.fcntl(self.fd, _OFD_SETLK, self._free)
            else:
                let_go, self._let_go = self._let_go, None
                let_go()                # the place's descriptor, and its lock with it
            self.holder = None

    def pass_on(self) -> "Optional[tuple]":
        """Give the turn up without letting it go: for the loop of this process
        that writes next (`take_over`)."""
        if not self.held:
            return None
        if self.expired():
            self.end()
            return None
        fd, self.held, self.holder = self.holder, False, None
        if fd == self.fd:
            _detach(self._close)
            self.fd = self._close = None
        else:
            _detach(self._let_go)
            self._let_go = None
        return fd, self.gen, self.since

    def take_over(self, passed: "Optional[tuple]") -> None:
        if passed is None:
            return
        fd, gen, since = passed
        if self.held:                   # cannot be: one turn, one file
            _close_turn_fd(fd)
            return
        self.drop()
        self.held, self.holder, self.since, self.gen = True, fd, since, gen
        self.passed = 0
        self._free = gen.free_turn
        self._let_go = weakref.finalize(self, _close_turn_fd, fd)

    async def queue(self, lock: "_WriteLock", deadline: float) -> bool:
        """Wait for the turn until the next look at the queue, at most until
        `deadline` (loop time); `held` tells if it came. False: this process
        cannot queue.

        A caller that gives up leaves the place in the queue to the next one.
        """
        loop = asyncio.get_running_loop()
        place = self.place
        if place is None:
            arrived = functools.partial(self._arrived, lock)
            place = self.place = _place_given_up(self.path, self.gen, loop, arrived)
        if place is None:
            fd = _open_turn_fd(self.path)
            if fd is None:
                return False
            place = self.place = _Place(self.path, fd, self.gen, loop, arrived)
            try:
                # Daemon: it sleeps in the kernel until another process is
                # done, and this one must be able to exit meanwhile.
                threading.Thread(
                    target=_line_up, args=(place,), name="esuls-turn", daemon=True,
                ).start()
            except RuntimeError as e:
                # No more threads, or memory. Left there, a place nobody waits
                # in was waited for by every later write, 30 s each (the audit
                # of 0.30.0).
                logger.debug(f"no queue on {self.path}: {e}")
                self.place = None
                with place.mutex:
                    place.close()
                return False
        timeout = min(place.next_look(monotonic()), deadline - loop.time())
        await asyncio.wait((place.future,), timeout=max(0.0, timeout))
        return True

    def _arrived(self, lock: "_WriteLock", place: _Place) -> None:
        with place.mutex:
            place.answered.set()
            fd = None
            if place.got and not place.dropped and not self.held:
                fd, place.fd = place.fd, None
            else:
                place.close()
        if self.place is place:
            self.place = None
            self.missed = fd is None
        if fd is not None:
            self.held, self.holder, self.since = True, fd, monotonic()
            self.passed = 0
            self._free = place.gen.free_turn
            self._let_go = weakref.finalize(self, _close_turn_fd, fd)
        _wake(place.future)
        lock.settle()                   # whoever wanted it may have given up

    def look(self, final: bool = False) -> str:
        """While waiting for the turn: what to do about the queue. `final`: the
        caller's deadline has passed."""
        place = self.place
        if place is None:
            if self.missed or final:
                # A loop whose steps last longer than `_TURN_ANSWER` misses each
                # turn: back at the end of the queue it never wrote, nor failed
                # after its 30 s (the audit of 0.30.0).
                self.missed = False
                return _TRY
            return _AGAIN               # it came, or it could not: take() tells
        now = monotonic()
        with place.mutex:
            if place.got or place.dropped:
                return _WAIT            # the answer is on its way
            has_next = place.has_next
            try:
                newer = _found_at(fcntl.fcntl(place.fd, _OFD_GETLK, place.gen.newer))
                turn_held = _found_at(
                    fcntl.fcntl(place.fd, _OFD_GETLK, place.gen.take_turn)) is not None
                next_held = not has_next and _found_at(
                    fcntl.fcntl(place.fd, _OFD_GETLK, place.gen.take_next)) is not None
            except OSError:
                place.looked, place.next_try = True, now + _TURN_PATIENCE
                return _TRY
        place.looked = True
        if newer is not None:           # the others moved on: follow them
            self.move(_generation_at(newer))
            return _AGAIN
        if next_held and not turn_held and not final:
            if place.suspect < len(_TURN_RELOOKS):
                place.suspect += 1
                return _WAIT            # confirmed or not by the next looks
            logger.debug(
                f"queue on {self.path}, generation {self.gen.number}: the next in "
                f"line does not take the turn"
            )
            self.move()
            return _AGAIN
        place.suspect = 0
        if has_next and not place.tries:
            # Patient with the turn's holder from when it had somebody next, not
            # from when we lined up: after a long queue, the first gap between
            # two of its transactions passed for a holder that does not run.
            place.next_try = place.next_since + _TURN_STUCK
        if turn_held and (final or now >= place.next_try):
            if not has_next:
                place.next_try = now + _TURN_PATIENCE
                return _TRY
            place.tries += 1
            place.next_try = now + min(_TURN_STUCK * 2 ** place.tries, _TURN_PATIENCE)
            return _TRY_PAST
        if not turn_held:               # about to come: not a look per loop step
            place.next_try = max(place.next_try, now + _TURN_LOOK)
        return _TRY if final else _WAIT

    def got_past(self, what: str) -> None:
        """`BEGIN` found the file free without the turn, on the `what` of a look."""
        if self.place is None:
            return
        self.passed += 1
        # Next in line, and the turn's holder idle. Or further back, twice in a
        # row: neither it nor the next in line runs (the audit of 0.30.0: with
        # both stopped, every transaction of the others waited 0.1 s).
        if what is _TRY_PAST or self.passed > 1:
            self.move()

    def drop(self) -> None:
        """Give up the place in the queue."""
        place, self.place = self.place, None
        if place is not None:
            place.drop()

    def move(self, number: Optional[int] = None) -> None:
        """Queue from now on in a newer generation: the next one, or `number`."""
        self.end()
        self.drop()
        self.passed = 0
        number = max(self.gen.number + 1, number or 0)
        self.gen = _generation(number)
        self.since = 0.0
        if _turn_generations.get(self.path, 0) < number:
            _turn_generations[self.path] = number
            logger.debug(f"queue on {self.path}: generation {number}")

    def newer(self) -> bool:
        """With the turn, and the file locked: do the others queue in a newer
        generation? If so, follow them there."""
        if not self.held or self.fd is None:
            return False
        try:
            at = _found_at(fcntl.fcntl(self.fd, _OFD_GETLK, self.gen.newer))
        except OSError:
            return False
        if at is None:
            return False
        self.move(_generation_at(at))
        return True


_open_turns: "weakref.WeakSet[_Turn]" = weakref.WeakSet()


# What a forked child inherited and must never use nor close: SQLite's
# connections do not survive a fork, and closing them in the child may undo the
# parent's locks. Kept here so that they are never garbage collected.
_inherited_at_fork: list = []
# Files the parent had open when this process was forked from it.
_open_in_the_parent: "set[str]" = set()


def _forget_the_parents_connections() -> None:
    """In a forked child: never touch a file the parent had open.

    A worker forked after the parent had used the file (gunicorn --preload,
    multiprocessing) wrote through the parent's connection: the parent
    closing it took the worker's confirmed writes with it, and the worker's
    reads failed with "disk I/O error" (the 0.23.1 audit, B12). New
    connections do not help: SQLite keeps the state of its file locks in
    memory, per process, and the child inherited the parent's, describing
    locks the child does not hold; writes then corrupt pages ("database disk
    image is malformed"). SQLite's own rule is not to carry an open database
    across a fork. So the child fails on such a file, saying so, and works on
    any other.
    """
    # Made anew, not waited for: another thread of the parent may have held
    # it at the fork, and nobody in the child would ever release it.
    _db_state_guard._at_fork_reinit()
    with _db_state_guard:
        _open_in_the_parent.update(_engines_by_path)
        _inherited_at_fork.append((
            dict(_engines_by_path), dict(_writer_dbapis), list(_db_state_by_loop.values()),
        ))
        _engines_by_path.clear()
        _writer_dbapis.clear()
        _db_state_by_loop.clear()
        _wal_files.clear()
        _initialized_dbs.clear()
        _batons.clear()
        _fsync_failed.clear()
        users = [db for group in _users_by_path.values() for db in list(group)]
        _users_by_path.clear()
    _wal_syncs.clear()
    _dates_checked.clear()
    _dates_looks.clear()
    _dates_tasks.clear()
    _flushing.clear()
    _disk_fast.clear()
    _off_loop_until.clear()
    for kept in list(_wal_fds.values()):
        kept.drop()                     # the child's copies of the parent's
    _wal_fds.clear()
    for db in users:
        db._engines = None
        db._schema_ready = False


def _refuse_if_open_in_the_parent(key: str) -> None:
    if key in _open_in_the_parent:
        raise RuntimeError(
            f"{key} was open in the parent when this process was forked from "
            f"it, and SQLite cannot be used across a fork: close() every "
            f"AsyncDB on it before forking, or start processes with 'spawn'"
        )


def _leave_turns_to_the_parent() -> None:
    """In a forked child: an inherited descriptor would keep the parent's turn
    taken after the parent's death. The threads asleep in the queue are not
    in the child, and their places are the parent's."""
    _turn_fds_guard._at_fork_reinit()
    for fd in list(_turn_fds):
        with contextlib.suppress(OSError):
            os.close(fd)
    _turn_fds.clear()
    _given_up.clear()
    for turn in list(_open_turns):
        _detach(turn._close)
        _detach(turn._let_go)
        turn._close = turn._let_go = None
        turn.fd, turn.held, turn.holder, turn.place = None, False, None, None


if _TURNS:
    # Not while a descriptor is being opened or closed: the child would close
    # one that is not the queue's, or keep one that is.
    os.register_at_fork(
        before=_turn_fds_guard.acquire, after_in_parent=_turn_fds_guard.release,
        after_in_child=_leave_turns_to_the_parent,
    )
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_the_parents_connections)


# ─── event loops take turns too ──────────────────────────────────────────
#
# The writer connection is one per file in the whole process, `_WriteLock` one
# per file and EVENT LOOP: it is an asyncio.Lock. Two loops in two threads (a
# thread running `asyncio.run()` beside the main loop) each took their own and
# wrote on the one connection together: the statements of one ran inside the
# other's transaction, a ROLLBACK undid writes already confirmed, a batch was
# committed in part (the 0.23.1 audit, A7). So whoever holds a `_WriteLock`
# holds the file's `_Baton` too, one per file in the process. The loops queue
# for it in order of arrival, each asleep on a future of its own until the one
# before hands it over: no polling. With a single loop it is always free, and
# taking it costs a lock of the threading module.


def _wake(fut: "Optional[asyncio.Future]") -> None:
    if fut is not None and not fut.done():
        fut.set_result(None)


# How long a loop handed the baton has to take it, before it passes on.
_BATON_ANSWER = 0.1
# And how soon for the process's turn to go with it.
_BATON_QUICK = 0.0005


class _Baton:
    """Which `_WriteLock`, and so which event loop, may write to a file.

    Handed over to the next waiting loop, which takes it when it runs. A loop
    that does not run (stopped between two `run_until_complete()`, or busy)
    kept it: every other loop's writes failed after 30 s with the file free,
    and for good once that loop closed (found re-running the audit on 0.27.0).
    So the waiting loops look every `_BATON_ANSWER`, and take back a baton
    handed over longer ago than that and not yet taken. The slow loop's writer
    finds it gone when its loop runs, and waits again.

    The process's turn goes with it. Each loop queued for one of its own, a whole
    turn of every other process at each change of loop: four loops wrote 238
    transactions while another process wrote 31,729 (the audit of 0.30.0). But not
    to loops that take their time (work on the CPU, or the GIL): the file would
    lie idle meanwhile, and the other processes wrote a sixth of what they could.
    """
    __slots__ = ("_mutex", "_holder", "_waiting", "_handed", "_turn", "_answer",
                 "__weakref__")

    def __init__(self):
        self._mutex = threading.Lock()
        self._holder: Optional[object] = None
        self._waiting: "collections.deque" = collections.deque()
        # When the holder was handed the baton, until it takes it.
        self._handed: Optional[float] = None
        # What `_Turn.pass_on()` gave with it, until then.
        self._turn: "Optional[tuple]" = None
        # How long a loop takes to take it: the average of the last ones.
        self._answer = 0.0

    def quick(self) -> bool:
        """Whether the loop that waits for it is likely to take it at once."""
        return self._answer < _BATON_QUICK

    def _taken(self, holder) -> None:
        """Under `_mutex`."""
        if self._handed is not None and self._holder is holder:
            self._answer += (monotonic() - self._handed - self._answer) / 4
        self._holder, self._handed = holder, None

    def turn(self) -> "Optional[tuple]":
        """For the new holder: the turn that came with the baton, if any."""
        with self._mutex:
            turn, self._turn = self._turn, None
            return turn

    def try_take(self, holder) -> bool:
        with self._mutex:
            if self._holder is None:
                self._holder = holder
                self._handed = None
                return True
            return False

    async def take(self, holder, timeout: float) -> None:
        """Wait for it, at most `timeout`; then "database is locked", as when
        another process keeps the file."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        entry = None
        try:
            while True:
                with self._mutex:
                    if self._holder is None or self._holder is holder:
                        self._taken(holder)
                        if entry is not None:
                            with contextlib.suppress(ValueError):
                                self._waiting.remove(entry)
                        return
                    if (self._handed is not None
                            and monotonic() - self._handed > _BATON_ANSWER):
                        self._holder = self._handed = None   # not taken: on to the next
                        if entry is not None:
                            with contextlib.suppress(ValueError):
                                self._waiting.remove(entry)
                        self._hand_on()
                        if self._holder is holder or self._holder is None:
                            self._holder, self._handed = holder, None
                            return
                        entry = None
                    if entry is None or entry[2].done():
                        if entry is not None:
                            with contextlib.suppress(ValueError):
                                self._waiting.remove(entry)
                        entry = (holder, loop, loop.create_future())
                        self._waiting.append(entry)
                left = end - loop.time()
                if left <= 0:
                    raise TimeoutError
                await asyncio.wait((entry[2],), timeout=min(left, _BATON_ANSWER))
        except BaseException as e:
            with self._mutex:
                handed = self._holder is holder
                if entry is not None:
                    with contextlib.suppress(ValueError):
                        self._waiting.remove(entry)
            if handed:                  # it came as we gave up: pass it on
                self.give(holder)
            if isinstance(e, TimeoutError):
                raise sa_exc.OperationalError(
                    "waiting for another event loop of this process to write",
                    None, sqlite3.OperationalError("database is locked"),
                ) from None
            raise

    def lend(self, holder) -> None:
        """`holder` is done with the writer, but its loop may not be running to
        say so: like a baton handed over, whoever waits may take it back."""
        with self._mutex:
            if self._holder is holder:
                self._handed = monotonic()

    def taken_by_another(self, holder) -> bool:
        return self._holder is not None and self._holder is not holder

    def give(self, holder, turn: "Optional[tuple]" = None) -> None:
        with self._mutex:
            if self._holder is not holder:
                turn, left = None, turn
            else:
                left = None
                self._holder = self._handed = None
                self._turn = turn or self._turn
                self._hand_on()
                if self._holder is None:        # nobody took it
                    left, self._turn = self._turn, None
        if left is not None:
            _close_turn_fd(left[0])

    def _hand_on(self) -> None:
        """To the first waiting loop still open; under `_mutex`."""
        while self._waiting:
            nxt, loop, fut = self._waiting.popleft()
            if loop.is_closed():
                continue
            try:
                loop.call_soon_threadsafe(_wake, fut)
            except RuntimeError:        # closed meanwhile
                continue
            self._holder, self._handed = nxt, monotonic()
            return


# For as long as a `_WriteLock` refers to it: forgotten with the file's last
# AsyncDB, while the lock of another loop kept it, the next lock got a new one,
# and two loops wrote on the one connection together (the audit of 0.30.0:
# confirmed rows missing, rows of failed transactions in the file).
_batons: "weakref.WeakValueDictionary[str, _Baton]" = weakref.WeakValueDictionary()


def _baton_of(path: str) -> _Baton:
    with _db_state_guard:
        baton = _batons.get(path)
        if baton is None:
            baton = _batons[path] = _Baton()
        return baton


# A write that asks for the lock this soon after the last one gave it back is
# one of a series; and after this many that did not, there are no series.
_IN_A_ROW = 0.001
_SERIES = 3


class _WriteLock(asyncio.Lock):
    """The write lock of one file in one event loop, and its turn among processes.

    The turn is taken by `_begin_immediate`, under this lock, and outlives it
    while more writes are ready here: handing the file to another process after
    each one would cost more than the writes. Holding it means holding the
    file's `_Baton` as well, so no other event loop of the process writes.
    """

    def __init__(self, path: str):
        super().__init__()
        self.path = path
        self.turn = _Turn(path)
        self.baton = _baton_of(path)
        self.waiting = 0
        self._lingering = False
        self._idle_steps = 0
        self._released = 0.0
        self._series = _SERIES          # > 0: writes have been coming in series
        self.pending: "collections.deque" = collections.deque()     # `_WriteQueue`'s
        self.thread = _WriterThread()

    async def acquire(self) -> bool:
        if self.locked() or monotonic() - self._released < _IN_A_ROW:
            self._series = _SERIES
        elif self._series:
            self._series -= 1
        self.waiting += 1
        try:
            await super().acquire()
        finally:
            self.waiting -= 1
            self.settle()               # cancelled: it may have been the last one
        if not self.baton.try_take(self):
            # Another loop writes. Its process may need the turn this loop
            # still holds from its last write.
            self.turn.end()
            try:
                await self.baton.take(self, _WRITE_LOCK_TIMEOUT)
            except BaseException:
                super().release()
                self.settle()
                raise
            self.turn.take_over(self.baton.turn())
        return True

    def give_baton(self) -> None:
        turn = None
        if self.baton._waiting:
            if self.baton.quick():
                turn = self.turn.pass_on()
            else:
                self.turn.end()         # before the next loop queues behind it
        self.baton.give(self, turn)

    def release(self) -> None:
        self.give_baton()
        super().release()
        self._released = monotonic()
        self.settle()

    def settle(self) -> None:
        """End the turn if it is over, or if nobody here is writing or about to.

        Where writes come in series, "about to" includes the next two steps of
        the loop, enough for a task that yields with `sleep(0)`: it would change
        process at each. Not where they come one at a time: the loop may not run
        again for long (a synchronous program between two `run_until_complete()`,
        work on the CPU), and the others paid for it, 84-94 ms a transaction
        (the audit of 0.30.0).
        """
        if self.locked():
            return
        if not self.turn.held:
            if (self.turn.place is not None
                    and not (self.waiting or self.pending or self._series)):
                # Written without the turn (`got_past`), or given up. The place
                # is for nobody, and the turn would come to a loop that may
                # not be running.
                self.turn.drop()
            return
        if self.turn.expired():
            self.turn.end()
        elif not (self.waiting or self.pending):
            if not self._series:
                self.turn.end()
                return
            self._idle_steps = 0
            if not self._lingering:
                self._lingering = True
                asyncio.get_running_loop().call_soon(self._linger)

    def _linger(self) -> None:
        self._lingering = False
        if self.locked() or self.waiting or self.pending:
            return                      # their `release()` settles it
        self._idle_steps += 1
        if self._idle_steps < 2:
            self._lingering = True
            asyncio.get_running_loop().call_soon(self._linger)
        else:
            self.turn.end()


def _write_lock(state: dict, key: str) -> _WriteLock:
    lock = state["locks"].get(key)
    if lock is None:
        lock = state["locks"][key] = _WriteLock(key)
    return lock


def _locked_out() -> sa_exc.OperationalError:
    return sa_exc.OperationalError(
        "waiting for the file's write lock", None,
        sqlite3.OperationalError("database is locked"),
    )


def _inside_its_own_transaction(state: dict, key: str) -> bool:
    """Whether the running code is part of a write transaction on the file."""
    return (state["lock_owners"].get(key) is asyncio.current_task()
            or _migrating.get() == key or _transaction_here(key) is not None)


def _refuse_to_wait_for_itself(state: dict, key: str, what: str) -> None:
    """A write that takes the lock, from inside this task's own `transaction()`
    on the file, would wait for the block it is part of: forever, with the file
    locked for every other process too (the 0.23.1 audit, B9)."""
    if _inside_its_own_transaction(state, key):
        # A task the block started counts as the block: `gather(db.save(a),
        # db.save(b))` in there waited forever (found re-running the audit on
        # 0.27.0).
        raise RuntimeError(
            f"{what} without conn= inside a write transaction() on {key}, or a "
            f"task it started, would wait for that transaction to end, i.e. "
            f"forever if the block waits for it: pass conn=conn to write inside it"
        )


async def _retry_while_busy(
    attempt: Callable[[], Any], deadline: float, *, in_thread: bool = False,
) -> Any:
    """Run `attempt()` until SQLite stops answering "busy", pausing ON THE LOOP.

    The pauses are SQLite's own schedule (`_BUSY_DELAYS`). Gives up with
    SQLite's "database is locked" once `deadline` (loop time) has passed —
    however many attempts that took. With `in_thread`, each attempt runs in a
    thread of its own, for one that can wait for the disk.
    """
    loop = asyncio.get_running_loop()
    step = 0
    while True:
        try:
            if in_thread:
                return await _own_thread_to_the_end(attempt)
            return attempt()
        except sqlite3.OperationalError as e:
            if not _is_sqlite_busy(e):
                raise
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise
            pause = _BUSY_DELAYS[min(step, len(_BUSY_DELAYS) - 1)]
            await asyncio.sleep(min(pause, remaining))
            step += 1


async def _begin_immediate(
    db_path: Path, writer: Engine, dbapi, deadline: float,
) -> None:
    """`BEGIN IMMEDIATE` on the writer, waiting for the lock ON THE LOOP.

    The writer runs with `busy_timeout=0`, so a lock held by another process
    fails at once instead of freezing the loop for up to 30 s. The wait happens
    here, 30 s in total: first for this process's turn (`_Turn`), then, if the
    file is locked by somebody who does not take turns, in `_retry_while_busy`.

    The caller holds the file's `_WriteLock`, whose release ends the turn.
    """
    loop = asyncio.get_running_loop()
    lock = _write_lock(_db_loop_state(), str(db_path))
    turn = lock.turn
    while True:
        while not turn.take(writer):
            if not await turn.queue(lock, deadline):
                break                   # it cannot queue: meet the others at BEGIN
            if turn.held:
                break
            what = turn.look(loop.time() >= deadline)
            if what is _WAIT or what is _AGAIN:
                continue
            try:
                _begin(dbapi)
            except sqlite3.OperationalError as e:
                if not _is_sqlite_busy(e) or loop.time() >= deadline:
                    raise
                turn.passed = 0
                continue                # whoever holds the turn is writing
            turn.got_past(what)
            return
        try:
            _begin(dbapi)
            return
        except sqlite3.OperationalError as e:
            if not _is_sqlite_busy(e):
                raise
            if not turn.newer():
                break                   # somebody who does not take turns
    await _retry_while_busy(lambda: _begin(dbapi), deadline)


# Files this process has seen in WAL mode: `_ensure_wal` checks each one once
# per engine lifetime (`close()` forgets it).
_wal_files: "set[str]" = set()


async def _ensure_wal(db_path: Path) -> None:
    """Put the file in WAL mode before the engines' first connection opens it.

    The `connect` listener runs `PRAGMA journal_mode=WAL` on every connection.
    On a file already in WAL that only reads the header. On a file NOT yet in
    WAL — a new file — it rewrites the header, so it needs the write lock, and
    it asks for it while already holding a read lock: the one case where
    SQLite answers "database is locked" at once, without waiting, busy_timeout
    or not (see `_attach_pragmas`). So when several processes created the same
    file together, all but the first could fail on open — measured: 15-26 of
    360 opens, with 6 processes starting at once.

    Here the switch is retried on the loop, like any wait for the write lock,
    within `_WRITE_LOCK_TIMEOUT`. Best effort: any other error, or a lock
    still busy at the deadline, is left for the engine's own connection to
    raise, as it always did.

    The file is only ever opened THROUGH SQLite, even to look at its header.
    POSIX drops every lock a process holds on a file when the process closes
    ANY descriptor of it, and only SQLite knows to postpone that close. A plain
    `open()` here (0.19.0 and 0.20.0) took away the locks of connections this
    process already had on the file; the next process to close the database
    then believed it was the last one and deleted the -wal still in use, with
    every later commit in it.
    """
    key = str(db_path)
    with _db_state_guard:
        if key in _wal_files:
            return
    deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
    try:
        probe = sqlite3.connect(
            key, timeout=0, isolation_level=None, check_same_thread=False,
        )
    except sqlite3.Error:
        return
    try:
        # Closing the last connection to a file checkpoints its WAL: after a
        # crash that can be a large one, and this runs on the loop.
        probe.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        # In a thread: switching a new file to WAL is a small transaction of
        # the rollback journal, three fsyncs and the directory's, which held
        # the loop 0.3 s with a 100 ms fsync; a CI runner's disk froze it
        # 0.5 s (the audit of 0.27.0, L10).
        await _retry_while_busy(
            lambda: _timed_fsync(key, lambda: probe.execute("PRAGMA journal_mode=WAL").fetchone()),
            deadline, in_thread=True,
        )
    except sqlite3.Error:
        return
    finally:
        probe.close()
    with _db_state_guard:
        _wal_files.add(key)


async def _open_write(db_path: Path, deadline: float) -> "tuple[Engine, sqlite3.Connection]":
    """Take the file's write lock: the current writer, with its transaction open.

    Resolves the writer through `_get_engines` on every call, not through an
    instance's cached pair, so a writer disposed by another AsyncDB's
    `close()` is replaced instead of reused. Errors are SQLAlchemy's.
    """
    for attempt in range(3):
        writer, _ = _get_engines(db_path)
        dbapi = _writer_dbapi(writer)
        try:
            await _begin_immediate(db_path, writer, dbapi, deadline)
            return writer, dbapi
        except sqlite3.Error as e:
            if (
                attempt < 2
                and isinstance(e, sqlite3.ProgrammingError)
                and _is_stale_connection(e)
            ):
                _forget_writer_dbapi(writer)
                continue
            raise _wrap_db_error(e, "BEGIN IMMEDIATE", None, writer.dialect) from e
    raise AssertionError("unreachable")  # pragma: no cover


async def _own_thread_to_the_end(fn, *args):
    """`fn(*args)` in a thread of its own (`_in_own_thread`), where a
    cancellation waits for the thread first: for work on a connection, or for
    one that waits for the disk."""
    fut = _in_own_thread(fn, *args)
    if await _wait_out(fut):
        fut.exception()                 # retrieved: the cancellation wins
        raise asyncio.CancelledError()
    return fut.result()


async def _in_thread_to_the_end(fn, *args):
    """`asyncio.to_thread`, where a cancellation waits for the thread first.

    For work on a connection that goes back to the pool afterwards: a
    cancelled `stream()` gave it back while the thread still read on it, and
    the next readers got its old snapshot (found re-running the audit on
    0.27.0)."""
    fut = asyncio.get_running_loop().run_in_executor(None, functools.partial(fn, *args))
    if await _wait_out(fut):
        if not fut.cancelled():
            fut.exception()             # retrieved: the cancellation wins
        raise asyncio.CancelledError()
    return fut.result()


async def _wait_out(fut: "asyncio.Future") -> bool:
    """Wait for `fut` even if the caller is cancelled meanwhile.

    For work running in a thread on the writer connection: the thread cannot
    be stopped, and releasing the write lock while it still runs would hand
    the connection to a second writer mid-transaction. Returns True if a
    cancellation arrived; the caller re-raises it once `fut` is done.
    """
    cancelled = False
    while not fut.done():
        try:
            await asyncio.wait((fut,))
        except asyncio.CancelledError:
            cancelled = True
    return cancelled


# How long a `_WriterThread` stays without work before it ends by itself.
_WRITER_THREAD_IDLE = 1.0


async def _when_the_loop_ends(call: Callable[[], None]):
    """Started once and left there: `asyncio.run()` closes the async generators
    still open when it is over, after the last task and before it returns."""
    try:
        yield
    finally:
        call()


class _WriterThread:
    """Runs what takes the writer connection off the loop: durable COMMITs,
    batches, scans. One per file and event loop, like the `_WriteLock` its
    callers hold, so it never has more than one job.

    Not `asyncio.to_thread`: a COMMIT without its fsync takes less than handing
    it to a pool and back, and it is all time under the write lock. A thread
    that already waits for the next job costs half of that: measured, one more
    durable trade in five. Nor does it queue behind the pool's long reads with
    the file locked.

    The thread starts with the first job and ends with the loop, with `close()`
    or when it has been idle for a while. Leaving an idle one behind would make
    a later `os.fork()` in this process unsafe.
    """
    __slots__ = ("_jobs", "_guard", "_thread", "_loop_end", "_name")

    def __init__(self, name: str = "esuls-writer"):
        self._name = name
        self._jobs: "queue.SimpleQueue" = queue.SimpleQueue()
        self._guard = threading.Lock()
        self._thread: "Optional[threading.Thread]" = None
        self._loop_end = None

    def submit(self, fn: Callable[[], Any]) -> "asyncio.Future":
        """Hand over `fn`, which runs in the caller's context, as `to_thread`
        does; the future has its outcome."""
        loop = asyncio.get_running_loop()
        if self._loop_end is None:
            self._loop_end = _when_the_loop_ends(self.stop)
            with contextlib.suppress(StopIteration):
                self._loop_end.asend(None).send(None)       # up to its `yield`
        fut = loop.create_future()
        with self._guard:
            if self._thread is None:
                # Daemon: idle, it must not hold up the interpreter's exit.
                thread = threading.Thread(
                    target=self._work, name=self._name, daemon=True,
                )
                thread.start()
                self._thread = thread
            self._jobs.put((loop, fut, functools.partial(contextvars.copy_context().run, fn)))
        return fut

    async def run(self, fn: Callable[[], Any]) -> Any:
        """`fn()` in the thread, waited for to its end even by a cancelled caller:
        for why, see `_wait_out`."""
        fut = self.submit(fn)
        try:
            return await fut
        except asyncio.CancelledError:
            # The future was cancelled with its caller, the job cannot be. The
            # next one starts when it is over.
            await _wait_out(self.submit(lambda: None))
            raise

    def stop(self) -> None:
        """End the thread, after the job it may be running."""
        with self._guard:
            thread, self._thread = self._thread, None
            if thread is None:
                return
            self._jobs.put(None)
        thread.join()

    def _work(self) -> None:
        # No local names for the job: they would keep it, the loop and the
        # engine alive for as long as the thread is idle.
        while self._do_next():
            pass

    def _do_next(self) -> bool:
        try:
            job = self._jobs.get(timeout=_WRITER_THREAD_IDLE)
        except queue.Empty:
            with self._guard:
                if not self._jobs.empty():
                    return True         # it arrived just now
                self._thread = None
                return False
        if job is None:
            return False
        loop, fut, fn = job
        result = error = None
        try:
            result = fn()
        except BaseException as e:
            error = e

        def _tell() -> None:
            if fut.done():              # its caller was cancelled
                return
            if error is not None:
                fut.set_exception(error)
            else:
                fut.set_result(result)

        with contextlib.suppress(RuntimeError):     # the loop is closed
            loop.call_soon_threadsafe(_tell)
        return True


# ─── checkpoints leave the event loop ────────────────────────────────────
#
# A checkpoint copies the WAL back into the database file and fsyncs both.
# SQLite runs it by itself inside the COMMIT that takes the WAL past 1000
# pages, and under synchronous=NORMAL that COMMIT runs on the event loop:
# measured, ~20 stalls a second of 10 to 26 ms each under steady writes.
#
# So the writer's automatic checkpoint is moved out of the way (a backstop, see
# `_CHECKPOINT_BACKSTOP`) and esuls starts its own, in a thread, HOLDING THE
# FILE'S WRITE LOCK: writers queue as they do behind
# any other write, reads and everything else go on. Running it beside the
# writers instead would be faster, and is rejected for two reasons:
#
#   * SQLite up to 3.51.2 (3.50.7 and 3.44.6 have the fix) can corrupt the
#     file when a commit resets the WAL at the instant a checkpoint starts on
#     another connection: https://sqlite.org/wal.html#walresetbug. Under the
#     write lock no process can commit, so it cannot happen. The same goes for
#     `AsyncDB.checkpoint()`, which ran beside the writers up to 0.30.0: with
#     a commit made in the ~130 instructions it takes, 3.51.2 lost 124 of 200
#     rows, `integrity_check` still "ok".
#   * under steady writes there would always be pages it had not copied yet, so
#     the WAL could never start over and would grow without limit.
#
# Under synchronous=NORMAL a checkpoint does one more thing: it is the only
# moment SQLite fsyncs the WAL, so a power cut undoes the transactions
# confirmed since the last one. That is why the two lengths below are apart:
# checkpoints are rare, because they stop the writers, and the WAL goes to the
# disk as often as ever, in a thread and WITHOUT the write lock (`_sync_wal`).
# Measured, 64 tasks writing trades: at most 372 of them at risk with both at
# 1000 pages, 1,285 with both at 4000, 394 like this. synchronous=FULL needs
# none of it: there every commit waits for its own fsync.

# Pages in the WAL that start a checkpoint, ~16 MB. SQLite's default is 1000;
# up to 4062 pages a reader finds one in the WAL with a single lookup.
_CHECKPOINT_FRAMES = 4000
# Pages added to the WAL that start an fsync of it, under synchronous=NORMAL.
_SYNC_FRAMES = 1000
# The writer still checkpoints by itself, inside the COMMIT, past this many
# pages (~40 MB). It takes a background checkpoint that never gets to run, as
# under `for x in xs: await db.save(x)`: point writes complete without giving
# the loop back, so no other task runs until the last one.
#
# Not with a SQLite that has the WAL-reset bug: that checkpoint runs after the
# COMMIT, the write lock already let go. Nothing is lost by it: such a loop
# gives way every `_YIELD_EVERY`, and the WAL stays at ~4100 pages without.
def _has_wal_reset_bug(version: "tuple[int, int, int]") -> bool:
    return not (version >= (3, 51, 3) or (3, 50, 7) <= version < (3, 51)
                or (3, 44, 6) <= version < (3, 45))


_CHECKPOINT_BACKSTOP = 0 if _has_wal_reset_bug(sqlite3.sqlite_version_info) else 10_000
# Rows written between two looks at the WAL. A look costs ~15 µs, half a point
# write; a row adds a handful of pages (its own, and one per index).
_LOOK_EVERY = 32


class _Checkpoints:
    """The background checkpoints of one file, in one event loop."""
    __slots__ = ("rows", "task", "last")

    def __init__(self):
        # The writer's `total_changes` at the last look; the first write looks.
        self.rows: Optional[int] = None
        self.task: "Optional[asyncio.Task]" = None
        # (salts, pages) of the WAL at the end of the last checkpoint.
        self.last: "tuple[Optional[bytes], int]" = (None, 0)


class _WalSync:
    """The background fsyncs of one file's WAL, in this process.

    Not per event loop: with an `asyncio.run()` around each write, every new
    loop would find a WAL it knows nothing about and fsync it again.
    """
    __slots__ = ("thread", "done")

    def __init__(self):
        self.thread: "Optional[threading.Thread]" = None
        # (salts, pages) of the WAL that the last fsync put on disk.
        self.done: "tuple[Optional[bytes], int]" = (None, 0)

    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()


_wal_syncs: "dict[str, _WalSync]" = {}


# ─── a slow disk: the COMMIT off the loop ────────────────────────────────
#
# Under NORMAL a COMMIT writes its pages to the WAL in the page cache and
# returns, ~30 µs: on the loop, as `sqlite3` itself would run it, since a
# trip to a thread costs half as much again. On a slow disk the kernel makes
# that write() wait while the WAL is being fsynced: in 12,000 saves the loop
# stood still 1.0-1.5 s at a time on GitHub's runners, 0.47 s with the
# process's writes limited to 20 MB/s here. So on a file whose disk shows
# itself slow — an fsync over `_SLOW_DISK`, the first use's included, or a
# COMMIT over a step of the loop — COMMITs run in its writer thread, until
# `_DISK_CALM` after the last such sign. On a fast disk nothing changes: its
# fsyncs take 5-22 ms here, and sending the COMMITs made during them to the
# thread cost `save()` 30%.

# Files whose WAL a thread is fsyncing now, and since when (monotonic).
_flushing: "dict[str, float]" = {}
# Files whose last fsync of the WAL took less than `_SLOW_DISK`. Until one
# has, the COMMITs made during an fsync run in the thread: on a disk not yet
# known, the first fsync held the loop up to 0.2 s, before it could show the
# disk slow.
_disk_fast: "set[str]" = set()
# Files whose COMMITs run in the writer thread until this time (monotonic).
_off_loop_until: "dict[str, float]" = {}
_SLOW_DISK = 0.050
_DISK_CALM = 10.0

# A write that takes this long, ten times the usual one, may have been of many
# pages, and the next one looks at the WAL (`_after_commit`) however few rows
# it adds. 32 rows of 1.2 MB made it 40 MB long between two looks, and the
# writer checkpointed it inside a COMMIT, 91 ms on the loop (the audit of 0.30.0).
_BIG_WRITE = 0.0003
_wrote_much: "set[str]" = set()


def _commits_off_loop(key: str) -> bool:
    now = monotonic()
    if _off_loop_until.get(key, 0.0) > now:
        return True
    since = _flushing.get(key)
    return since is not None and (key not in _disk_fast or now - since > _SLOW_DISK)


def _note_write_time(key: str, took: float) -> None:
    """A COMMIT that took longer than a step of the loop: the disk is slow."""
    if took > _BIG_WRITE:
        _wrote_much.add(key)
        if took > _YIELD_EVERY:
            _off_loop_until[key] = monotonic() + _DISK_CALM


def _note_fsync_time(key: str, took: float) -> None:
    if took > _SLOW_DISK:
        _off_loop_until[key] = monotonic() + _DISK_CALM


def _forget_the_disk(key: str) -> None:
    _flushing.pop(key, None)
    _disk_fast.discard(key)
    _off_loop_until.pop(key, None)
    _wrote_much.discard(key)


def _timed(key: str, fn, *args):
    """`fn(*args)`, in a thread, noting how long it took (`_note_write_time`)."""
    t0 = monotonic()
    try:
        return fn(*args)
    finally:
        _note_write_time(key, monotonic() - t0)


def _timed_fsync(key: str, fn, *args):
    """`fn(*args)`, which fsyncs, noting how long it took (`_note_fsync_time`)."""
    t0 = monotonic()
    try:
        return fn(*args)
    finally:
        _note_fsync_time(key, monotonic() - t0)


def _wal_salts_at(path: str, frame: int) -> Optional[bytes]:
    """The salts of the current WAL if it has reached `frame` pages, else None."""
    salts, (reached,) = _wal_reaches(path, frame)
    return salts if reached else None


def _wal_reaches(path: str, *frames: int) -> "tuple[Optional[bytes], list[bool]]":
    """The salts of the current WAL, and whether it has reached each of `frames` pages.

    The size of the -wal file does not tell: SQLite starts over from its
    beginning after a checkpoint and never shrinks it. Every restart changes
    the salts in the file's header, and each page written since carries the
    same ones, so the page number `frame` belongs to the current WAL only if
    its salts match (https://sqlite.org/fileformat2.html#walformat).

    A plain `open()` is safe here, unlike on the database file (see
    `_ensure_wal`): SQLite holds no locks on the -wal.
    """
    try:
        with open(path + "-wal", "rb", buffering=0) as f:
            header = f.read(32)
            if len(header) < 32:
                return None, [False] * len(frames)
            page_size = int.from_bytes(header[8:12], "big")
            salts = header[16:24]
            reached = []
            for frame in frames:
                f.seek(32 + (frame - 1) * (24 + page_size))
                reached.append(f.read(24)[8:16] == salts)
            return salts, reached
    except OSError:
        return None, [False] * len(frames)      # no WAL


def _sync_wal(sync: _WalSync, path: str, salts: bytes, pages: int) -> None:
    """In a thread: put the WAL on disk, at least its first `pages` pages.

    Best effort, as the checkpoint is, which fsyncs the WAL again. A failure is
    tried again at the next look.
    """
    t0 = _flushing[path] = monotonic()
    try:
        _fsync_wal(path, sync.done[0] is None)
        sync.done = (salts, pages)
    except Exception as e:
        logger.debug(f"background fsync of {path}-wal failed: {e}")
    finally:
        _flushing.pop(path, None)
        took = monotonic() - t0
        _note_fsync_time(path, took)
        if took > _SLOW_DISK:
            _disk_fast.discard(path)
        else:
            _disk_fast.add(path)


def _start_sync(sync: _WalSync, path: str, salts: bytes, pages: int) -> None:
    """Start `_sync_wal` for a WAL that has reached `pages` pages, or more.

    A thread of its own, for the reasons in `_in_own_thread`, and not a task:
    `for x in xs: await db.save(x)` never gives the loop back to start one.
    """
    while _wal_salts_at(path, pages + _SYNC_FRAMES) == salts:
        pages += _SYNC_FRAMES
    thread = threading.Thread(
        target=_sync_wal, args=(sync, path, salts, pages), name="esuls-wal-sync",
    )
    try:
        thread.start()
    except RuntimeError:
        return                          # the interpreter is exiting
    sync.thread = thread


def _after_commit(db_path: Path, dbapi) -> None:
    """Start a background checkpoint, or an fsync of the WAL, if the commits so
    far made it long enough.

    Called on the loop after every commit on the writer connection `dbapi`,
    still under the write lock. It must not fail: the write is committed.
    """
    try:
        rows = dbapi.total_changes
    except sqlite3.Error:
        return                          # closed under us by another AsyncDB's `close()`
    checkpoints = _db_loop_state()["checkpoints"]
    key = str(db_path)
    cp = checkpoints.get(key)
    if cp is None:
        cp = checkpoints[key] = _Checkpoints()
    if cp.rows is not None and 0 <= rows - cp.rows < _LOOK_EVERY and key not in _wrote_much:
        return
    cp.rows = rows
    _wrote_much.discard(key)
    sync = _wal_syncs.get(key)
    if sync is None:
        sync = _wal_syncs[key] = _WalSync()
    synced_salts, synced = sync.done
    salts, (long, unsynced, unsynced_new) = _wal_reaches(
        key, _CHECKPOINT_FRAMES, synced + _SYNC_FRAMES, _SYNC_FRAMES,
    )
    if salts != synced_salts:           # the WAL has started over since
        synced, unsynced = 0, unsynced_new
    if unsynced and not sync.running() and not _needs_shared_fsync(db_path):
        _start_sync(sync, key, salts, synced + _SYNC_FRAMES)
    if not long or (cp.task is not None and not cp.task.done()):
        return
    # The same WAL the last checkpoint left: a reader on an old snapshot keeps
    # it from starting over. Wait for as many new pages, not for every commit.
    last_salts, pages = cp.last
    if salts == last_salts and _wal_salts_at(key, pages + _CHECKPOINT_FRAMES) is None:
        return
    # Not through the loop's task factory: an eager one runs it here and now,
    # inside the write that is ending, whose lock it took for its own; and its
    # transaction on the shared writer met another loop's (the audit of 0.30.0:
    # transactions of the other loop committed in part).
    cp.task = asyncio.Task(_run_checkpoint(cp, db_path), loop=asyncio.get_running_loop())


def _checkpoint_file(path: str, writer=None) -> "tuple[Optional[bytes], int]":
    """Checkpoint the file on a connection of its own; returns `_Checkpoints.last`.

    With `writer`, the writer connection in the empty transaction that holds
    the write lock, the WAL is started over here as well (`_restart_wal`).
    """
    raw = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        _, pages, copied = raw.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    finally:
        raw.close()
    salts = _wal_salts_at(path, 1)
    if writer is not None and 0 < pages == copied and _restart_wal(writer):
        after = _wal_salts_at(path, 1)
        if after != salts:
            return after, 0
    return salts, max(pages, 0)


def _checkpoint_and_end(path: str, writer, lock: "_WriteLock") -> "tuple[Optional[bytes], int]":
    """`_checkpoint_file`, then the end of the writer's empty transaction, in
    this same thread. The loop may have stopped: a synchronous program goes from
    one `run_until_complete(db.save())` to the next, and the save that started
    the checkpoint had returned. The file stayed locked, for every process,
    until the loop ran again (the audit of 0.30.0)."""
    try:
        return _checkpoint_file(path, writer)
    finally:
        _rollback_quietly(writer)
        lock.baton.lend(lock)


def _restart_wal(dbapi) -> bool:
    """Start the WAL over from its first page, in the checkpoint's thread.

    After a checkpoint has copied the whole WAL into the file, the next commit
    writes from the WAL's beginning again, and SQLite first fsyncs the WAL's
    new header: that commit ran on the event loop, and the loop stood still
    for the fsync, 0.3-1.5 s on a CI runner's disk (12,000 saves, 5 of them).
    Here a commit that changes nothing (`user_version` written as it is) takes
    that fsync instead, under the same write lock.

    The empty transaction is restarted first: its snapshot is from before the
    checkpoint, and a writer on one never starts the WAL over. False when
    another program took the lock in between (busy_timeout is 0) or the WAL
    could not start over; the next commit does it then, as before.
    """
    try:
        dbapi.execute("ROLLBACK")
        dbapi.execute("BEGIN IMMEDIATE")
    except sqlite3.Error:
        return False
    try:
        (version,) = dbapi.execute("PRAGMA user_version").fetchone()
        dbapi.execute(f"PRAGMA user_version = {int(version)}")
        dbapi.execute("COMMIT")
        return True
    except sqlite3.Error as e:
        _rollback_quietly(dbapi)
        if _io_error(e):
            raise               # the header's fsync failed: `_run_checkpoint` says so
        return False


def _in_own_thread(fn, *args) -> "asyncio.Future":
    """Run `fn` in a thread that ends with it.

    Not in the loop's shared pool: a checkpoint could wait there, holding the
    write lock, for a full-table read to free a thread. Nor in a pool of its
    own, whose idle threads outlive the loop and make a later `os.fork()` unsafe.
    """
    done: "concurrent.futures.Future" = concurrent.futures.Future()

    def _run() -> None:
        try:
            done.set_result(fn(*args))
        except BaseException as e:
            done.set_exception(e)

    threading.Thread(target=_run, name="esuls-checkpoint").start()
    return asyncio.wrap_future(done)


async def _run_checkpoint(cp: _Checkpoints, db_path: Path) -> None:
    """One checkpoint, in a thread, while this task holds the write lock.

    Both write locks: the asyncio one for this loop's writers, and an empty
    `BEGIN IMMEDIATE` on the writer for every other process. The checkpoint
    itself needs a second connection, as SQLite refuses one inside a write
    transaction. Best effort: whatever goes wrong, the next commits try again.
    """
    state = _db_loop_state()
    key = str(db_path)
    loop = asyncio.get_running_loop()
    lock = _write_lock(state, key)
    try:
        async with lock:
            with _db_state_guard:
                pair = _engines_by_path.get(key)
            if pair is None:
                return                  # closed meanwhile, and `close()` checkpoints
            dbapi = _writer_dbapi(pair[0])
            await _begin_immediate(
                db_path, pair[0], dbapi, loop.time() + _WRITE_LOCK_TIMEOUT
            )
            try:
                fut = _in_own_thread(_checkpoint_and_end, key, dbapi, lock)
            except BaseException:       # no thread to end the transaction
                _rollback_quietly(dbapi)
                raise
            cancelled = await _wait_out(fut)
            if cancelled:
                fut.exception()         # retrieved: the cancellation wins
                raise asyncio.CancelledError()
            cp.last = fut.result()
    except Exception as e:
        if _io_error(e):
            # SQLite fsyncs the WAL before a checkpoint: an I/O error there
            # is an fsync that failed, and was then seen by no esuls round
            # (found re-running the audit on 0.27.0).
            _fsync_failed.setdefault(key, e)
            logger.error(f"checkpoint of {key} failed: {e}")
        else:
            logger.debug(f"background checkpoint of {key} skipped: {e}")


def _io_error(e: BaseException) -> bool:
    """SQLITE_IOERR, any of its extended codes."""
    return isinstance(e, sqlite3.Error) and (getattr(e, "sqlite_errorcode", 0) & 0xFF) == 10


class _FastStmt:
    """A write statement compiled ONCE, executed with positional parameters.

    The SQL is SQLAlchemy's own compilation of the statement the slow path
    built, and each value goes through the same bind processor SQLAlchemy would
    apply (`TypeDecorator.process_bind_param` and the dialect's own), so the
    bytes stored are identical; only the per-call rebuilding is gone.
    """
    __slots__ = ("sql", "keys", "processors", "dialect", "_plain")

    def __init__(self, compiled, dialect):
        if compiled.positiontup is None:  # pragma: no cover - sqlite is qmark
            raise RuntimeError("the fast write path needs a positional dialect")
        self.sql: str = compiled.string
        self.keys: tuple[str, ...] = tuple(compiled.positiontup)
        self.processors = tuple(
            compiled.binds[k].type.dialect_impl(dialect).bind_processor(dialect)
            for k in self.keys
        )
        self.dialect = dialect
        # Nothing to convert: the values as they are, in order.
        self._plain = all(p is None for p in self.processors)

    def bind(self, values: Dict[str, Any]) -> tuple:
        """The positional parameters for `values`, converted for sqlite3.

        A value its type rejects raises `StatementError`, as it did when
        SQLAlchemy converted it during execute.
        """
        try:
            if self._plain:
                return tuple([values[k] for k in self.keys])
            return tuple([
                values[k] if proc is None else proc(values[k])
                for k, proc in zip(self.keys, self.processors)
            ])
        except Exception as e:
            raise _wrap_db_error(e, self.sql, values, self.dialect) from e


class _FastRead:
    """A SELECT compiled ONCE, run on the raw sqlite3 connection.

    The parameters go through `_FastStmt`, so they are bound exactly as
    SQLAlchemy binds them; each column of each row goes through the result
    processor SQLAlchemy would apply (`TypeDecorator.process_result_value` and
    the dialect's own), so the rows are the ones `.mappings()` returned. What
    is gone is the per-call work around the query: building the statement,
    deriving its cache key, the execution context, the BEGIN and ROLLBACK the
    shared read connection paid for every read — measured, 37 of the 44 µs of
    a `get_by_id`, for 7 µs of SQLite.
    """
    __slots__ = ("query", "fixed", "keys", "processors")

    def __init__(self, stmt, dialect):
        compiled = stmt.compile(dialect=dialect)
        self.query = _FastStmt(compiled, dialect)
        # Parameters SQLAlchemy put there with a value of their own — SQLite's
        # compiler writes `OFFSET 0` as `OFFSET ?` when there is no offset.
        self.fixed: Dict[str, Any] = {
            k: b.effective_value for k, b in compiled.binds.items() if not b.required
        }
        columns = stmt.selected_columns
        self.keys: tuple[str, ...] = tuple(c.key for c in columns)
        self.processors = tuple(
            (i, proc)
            for i, c in enumerate(columns)
            if (proc := c.type.dialect_impl(dialect).result_processor(dialect, None))
            is not None
        )

    def rows(self, dbapi, values: Dict[str, Any]) -> List[Dict[str, Any]]:
        """The rows for `values`, as dicts keyed like `.mappings()`.

        With the connection in autocommit, the SELECT runs in a read
        transaction of its own that ends when `fetchall` has consumed it: no
        snapshot outlives the call, and none is left to roll back.
        """
        params = self.query.bind({**self.fixed, **values} if self.fixed else values)
        try:
            raw = dbapi.execute(self.query.sql, params).fetchall()
        except sqlite3.Error as e:
            raise _wrap_db_error(e, self.query.sql, params, self.query.dialect) from e
        keys, processors = self.keys, self.processors
        if not processors:
            return [dict(zip(keys, r)) for r in raw]
        out = []
        for r in raw:
            r = list(r)
            for i, proc in processors:
                r[i] = proc(r[i])
            out.append(dict(zip(keys, r)))
        return out

    def objects(self, dbapi, values: Dict[str, Any], make) -> list:
        """The rows for `values` as `make(*row)`: no dict in between."""
        params = self.query.bind({**self.fixed, **values} if self.fixed else values)
        try:
            raw = dbapi.execute(self.query.sql, params).fetchall()
        except sqlite3.Error as e:
            raise _wrap_db_error(e, self.query.sql, params, self.query.dialect) from e
        processors = self.processors
        if not processors:
            return [make(*r) for r in raw]
        out = []
        for r in raw:
            r = list(r)
            for i, proc in processors:
                r[i] = proc(r[i])
            out.append(make(*r))
        return out


# Off only in tests, to compare the compiled read path with SQLAlchemy's.
_FAST_READS = True

# The `find()` filters the compiled path takes, and the SQLAlchemy operator
# each one compares with — the one `coerce_compared_value` is asked about.
_FAST_FILTER_OPS: Dict[str, Any] = {
    "eq": sa_operators.eq, "neq": sa_operators.ne,
    "gt": sa_operators.gt, "gte": sa_operators.ge,
    "lt": sa_operators.lt, "lte": sa_operators.le,
    "like": sa_operators.like_op, "between": sa_operators.and_,
    "is_null": None, "not_null": None,
}


_NOT_NOW = object()

# Bind name for the primary key in point UPDATE / DELETE. Starts with a digit,
# so no column can share it (identifiers must start with a letter or `_`):
# in an UPDATE the SET binds are named after the columns.
_PK_BIND = "0pk"


def _try_inline_write(db_path: Path, lock: _WriteLock, stmt: _FastStmt, params: tuple):
    """The uncontended point write: BEGIN, the statement, COMMIT, right here.

    The caller has checked that nothing in this process holds or awaits the
    write lock, and nothing below awaits, so nothing can interleave. Returns
    the rowcount, or `_NOT_NOW` when the write has to queue instead: another
    process holds the lock or waits for its turn, or the write is durable. A durable write waits for
    the disk anyway, and in the queue it shares its COMMIT with the others:
    measured, committing each one here instead wrote the same pages to the WAL
    once per write, and 64 concurrent writers fell from 7,890 to 4,926/s.
    """
    writer, _ = _get_engines(db_path)
    if _is_durable(writer) or _commits_off_loop(lock.path):
        return _NOT_NOW
    dbapi = _writer_dbapi(writer)
    if not lock.baton.try_take(lock):  # another event loop is writing
        return _NOT_NOW
    try:
        if not lock.turn.take(writer):
            return _NOT_NOW
        t0 = monotonic()
        try:
            return _inline_write(db_path, writer, dbapi, stmt, params)
        finally:
            _note_write_time(lock.path, monotonic() - t0)
    finally:
        lock.give_baton()               # and the turn, if another loop waits
        lock.turn.end()


def _inline_write(db_path: Path, writer: Engine, dbapi, stmt: _FastStmt, params: tuple):
    what = "BEGIN IMMEDIATE"
    try:
        try:
            dbapi.execute(what)
        except sqlite3.OperationalError as e:
            if "within a transaction" not in str(e):
                raise
            _begin(dbapi)
        what = stmt.sql
        rowcount = dbapi.execute(what, params).rowcount
        what = "COMMIT"
        dbapi.commit()
    except Exception as e:
        if what == "BEGIN IMMEDIATE":
            if isinstance(e, sqlite3.OperationalError) and _is_sqlite_busy(e):
                return _NOT_NOW
            if isinstance(e, sqlite3.ProgrammingError) and _is_stale_connection(e):
                _forget_writer_dbapi(writer)
                return _NOT_NOW
        _rollback_quietly(dbapi)
        raise _wrap_db_error(
            e, what, params if what is stmt.sql else None, stmt.dialect) from e
    except BaseException:               # Ctrl-C
        _rollback_quietly(dbapi)
        raise
    _after_commit(db_path, dbapi)
    return rowcount


# A group's members run on the loop when the commit does (synchronous=NORMAL):
# the cap bounds how long one group can hold it, at a few µs per member.
_MAX_GROUP = 256


class _WriteQueue:
    """Point writes waiting for one database file, in one event loop."""
    __slots__ = ("pending", "task", "timer")

    def __init__(self):
        self.pending: "collections.deque[tuple[_FastStmt, tuple, asyncio.Future]]" = (
            collections.deque()
        )
        self.task: "Optional[asyncio.Task]" = None
        self.timer: "Optional[asyncio.TimerHandle]" = None


def _expire_at_deadline(queue: _WriteQueue, loop) -> None:
    """While the drain waits for the write lock: fail each write queued at its
    own deadline. Behind transactions that came later, a `save()` waited up to
    twice its 30 s (the audit of 0.30.0)."""
    now = loop.time()
    at = now + _WRITE_LOCK_TIMEOUT      # nothing queued later ends before
    for item in queue.pending:
        if not item[2].done():
            if item[3] > now:
                at = item[3]
                break
            item[2].set_exception(_locked_out())
    queue.timer = loop.call_at(at, _expire_at_deadline, queue, loop)


def _run_group(dbapi, batch: list) -> list:
    """Run a group of point writes in the open transaction, then COMMIT.

    Returns one `(rowcount, error)` per member. Each member of a multi-write
    group runs inside its own SAVEPOINT, so a constraint violation undoes that
    write alone and the rest still commit — the same outcome each caller got
    when every write had its own transaction. What the members DO share is the
    COMMIT: if it fails, every write in the group fails with it.
    """
    outcomes: list = []
    if len(batch) == 1:
        stmt, params, *_ = batch[0]
        try:
            outcomes.append((dbapi.execute(stmt.sql, params).rowcount, None))
        except Exception as e:
            _rollback_quietly(dbapi)
            return [(None, _wrap_db_error(e, stmt.sql, params, stmt.dialect))]
    else:
        for stmt, params, *_ in batch:
            dbapi.execute("SAVEPOINT esuls_write")
            try:
                rowcount = dbapi.execute(stmt.sql, params).rowcount
            except Exception as e:
                own = _wrap_db_error(e, stmt.sql, params, stmt.dialect)
                if not _in_transaction(dbapi):
                    # SQLite rolled it all back (a full disk): the writes before
                    # this one went with it, the rest have not run. They go
                    # again; every one was told "no such savepoint", the
                    # disk's error hidden (found re-running the audit on 0.27.0).
                    done = len(outcomes)
                    return [*[(None, _AGAIN)] * done, (None, own),
                            *[(None, _AGAIN)] * (len(batch) - done - 1)]
                dbapi.execute("ROLLBACK TO esuls_write")
                outcomes.append((None, own))
            else:
                outcomes.append((rowcount, None))
            dbapi.execute("RELEASE esuls_write")
    try:
        dbapi.commit()
    except Exception as e:
        _rollback_quietly(dbapi)
        dialect = batch[0][0].dialect
        return [
            (None, own if own is not None else _wrap_db_error(e, "COMMIT", None, dialect))
            for _, own in outcomes
        ]
    return outcomes


# A member of a group whose transaction SQLite ended: queued again.
_AGAIN = object()


def _settle_when_durable(batch: list, outcomes: list, ticket: "asyncio.Future") -> None:
    """`_settle`, once the fsync covering the group's COMMIT has run."""
    if ticket.cancelled():
        for item in batch:
            if not item[2].done():
                item[2].cancel()
        return
    error = ticket.exception()
    if error is not None:
        outcomes = [(None, own if own is not None else error) for _, own in outcomes]
    _settle(batch, outcomes)


def _settle(batch: list, outcomes: list) -> None:
    for (_, _, fut, *_), (result, error) in zip(batch, outcomes):
        if fut.done():                 # its caller was cancelled meanwhile
            continue
        if error is None:
            fut.set_result(result)
        else:
            fut.set_exception(error)


async def _drain_writes(queue: _WriteQueue, db_path: Path, lock: _WriteLock) -> None:
    """Commit everything queued for one database file, a group at a time.

    A task of its own, not one of the callers': a caller cancelled while its
    write waits must not strand the writes queued behind it. A write whose
    caller was cancelled before its group started is skipped; one cancelled
    after that may still commit (the caller has stopped listening, the
    database has not).
    """
    loop = asyncio.get_running_loop()
    batch: list = []
    try:
        while queue.pending:
            if lock.locked() or lock.waiting or lock.baton.taken_by_another(lock):
                _expire_at_deadline(queue, loop)
            async with lock:
                if queue.timer is not None:
                    queue.timer.cancel()
                    queue.timer = None
                batch = []
                now = loop.time()
                while queue.pending and len(batch) < _MAX_GROUP:
                    item = queue.pending.popleft()
                    if item[2].done():
                        continue
                    if item[3] <= now:          # waited its 30 s already
                        item[2].set_exception(_locked_out())
                        continue
                    batch.append(item)
                if not batch:
                    continue
                try:
                    # Until the first deadline: with the last, the oldest write
                    # waited up to twice its 30 s (found re-running the audit
                    # on 0.27.0). The others go back in the queue.
                    writer, dbapi = await _open_write(
                        db_path, min(item[3] for item in batch)
                    )
                except Exception as e:
                    now = loop.time()
                    if "database is locked" in str(e):
                        later = [item for item in batch if item[3] > now and not item[2].done()]
                        _settle([i for i in batch if i not in later],
                                [(None, e)] * (len(batch) - len(later)))
                        queue.pending.extendleft(reversed(later))
                    else:
                        _settle(batch, [(None, e)] * len(batch))
                    batch = []
                    continue
                # Again, now that the lock is ours: the wait for it can be long,
                # and a caller that gave up meanwhile must not be written. What
                # was queued meanwhile joins the group: a write that came a
                # step of the loop later (`_YIELD_EVERY`) made a COMMIT of its
                # own.
                batch = [item for item in batch if not item[2].done()]
                while queue.pending and len(batch) < _MAX_GROUP:
                    item = queue.pending.popleft()
                    if not item[2].done():
                        batch.append(item)
                if not batch:
                    _rollback_quietly(dbapi)
                    continue
                cancelled = False
                try:
                    if (_is_durable(writer) or _commits_off_loop(lock.path)
                            or any(item[4] for item in batch)):
                        fut = lock.thread.submit(
                            functools.partial(_timed, lock.path, _run_group, dbapi, batch)
                        )
                        cancelled = await _wait_out(fut)
                        outcomes = fut.result()
                    else:
                        t0 = monotonic()
                        outcomes = _run_group(dbapi, batch)
                        _note_write_time(lock.path, monotonic() - t0)
                except Exception as e:
                    _rollback_quietly(dbapi)
                    err = _wrap_db_error(e, None, None, writer.dialect)
                    outcomes = [(None, err)] * len(batch)
                except BaseException:   # Ctrl-C
                    _rollback_quietly(dbapi)
                    raise
                if any(out[1] is _AGAIN for out in outcomes):
                    queue.pending.extendleft(reversed(
                        [item for item, out in zip(batch, outcomes) if out[1] is _AGAIN]))
                    kept = [(item, out) for item, out in zip(batch, outcomes)
                            if out[1] is not _AGAIN]
                    batch, outcomes = [k[0] for k in kept], [k[1] for k in kept]
                _after_commit(db_path, dbapi)
                if writer in _shared_fsync_writers:
                    # Committed, not yet durable: the callers hear back after the
                    # fsync, while this loop already commits the next group.
                    _durability_ticket(db_path).add_done_callback(
                        functools.partial(_settle_when_durable, batch, outcomes)
                    )
                else:
                    _settle(batch, outcomes)
                batch = []
                if cancelled:
                    raise asyncio.CancelledError()
    except BaseException as e:
        # Loop shutting down, or a bug: never leave a caller waiting forever.
        for _, _, fut, *_ in [*batch, *queue.pending]:
            if fut.done():
                continue
            if isinstance(e, Exception):
                fut.set_exception(e)
            else:
                fut.cancel()
        queue.pending.clear()
        if not isinstance(e, Exception):
            raise                       # else its callers have it; nobody awaits this task
    finally:
        if queue.timer is not None:
            queue.timer.cancel()
            queue.timer = None
        queue.task = None
        lock.settle()


# ─── schema versioning (tier 2): file-based migrations ────────────────────
#
# Convention: AsyncDB probes `<db_path>.parent / "migrations"` and applies
# any script whose `version` exceeds the live `PRAGMA user_version`.
# Migrations are plain Python modules:
#
#     # migrations/001_add_email.py
#     version = 1
#     description = "Add email column to users"
#
#     async def upgrade(conn):
#         await conn.execute(text("ALTER TABLE users ADD COLUMN email TEXT"))
#
# Validation rules:
#   - filenames match `NNN_*.py` where NNN is the version (zero-padded ok)
#   - versions start at 1 and form a contiguous sequence (no gaps, no dupes)
#   - each module defines `version: int`, `description: str`,
#     `async def upgrade(conn)`.
#
# Forward-only by design. We deliberately do NOT support `downgrade()`:
# automated schema rollbacks are dangerous in practice and tempt users
# to write reversible migrations that aren't actually reversible (e.g.
# SQLite can't DROP COLUMN before 3.35; backfilled data is often lost
# on rollback). For ad-hoc rollback, restore from backup or write a
# forward migration that undoes the change.

_MIGRATION_FILENAME = re.compile(r"^(\d+)_.+\.py$")
# A file that looks like a migration and is not one: refused, not skipped. A
# hyphen or a space in the name used to make it invisible, and a migration
# that does not run while the ones after it do is worse than none (the 0.23.1
# audit, B18).
_LOOKS_LIKE_MIGRATION = re.compile(r"^\d")


@dataclass(frozen=True)
class _Migration:
    version: int
    description: str
    upgrade: Callable[["ConnLike"], Awaitable[None]]
    source: Path


# Process-wide cache for migration modules: key is (abs path, mtime_ns).
# A file edit invalidates the cache automatically; same-file re-imports
# are reused. Stops `_ensure_engines()` from re-executing every migration
# module on every (instance, loop) — important for test suites that
# create many short-lived AsyncDBs against a shared migrations dir.
_migration_module_cache: Dict[Tuple[str, int], Any] = {}


def _load_migration_module(fp: Path) -> Any:
    """Import (or return cached) the migration module at `fp`.

    Cache key is (resolved path, mtime_ns). Editing the file produces a
    new key; identical re-imports are free. Any error from the module's
    top-level execution (`SyntaxError`, `ImportError`, anything raised
    at import time) is wrapped in a `RuntimeError` that points to the
    migration file by name — otherwise the traceback shows the synthetic
    `_esuls_migration_*` module name and the user has to dig.
    """
    stat = fp.stat()
    key = (str(fp.resolve()), stat.st_mtime_ns)
    module = _migration_module_cache.get(key)
    if module is not None:
        return module
    # Include the mtime in the synthetic module name so a re-imported
    # edited file doesn't collide in sys.modules with its prior version.
    mod_name = f"_esuls_migration_{fp.stem}_{stat.st_mtime_ns}"
    spec = importlib.util.spec_from_file_location(mod_name, fp)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load migration spec: {fp.name}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as e:
        raise RuntimeError(
            f"failed to load migration {fp.name}: {type(e).__name__}: {e}"
        ) from e
    _migration_module_cache[key] = module
    return module


def _discover_migrations(migrations_dir: Path) -> List[_Migration]:
    """Load + sort + validate migration scripts in `migrations_dir`.

    Raises `ValueError` on gaps, duplicate versions, or invalid module
    structure. Returns an empty list if the directory has no matching
    files (an empty `migrations/` is not an error).
    """
    candidates = sorted(
        p for p in migrations_dir.glob("*.py")
        if _MIGRATION_FILENAME.match(p.name)
    )
    strays = sorted(
        p.name for p in migrations_dir.glob("*.py")
        if _LOOKS_LIKE_MIGRATION.match(p.name) and not _MIGRATION_FILENAME.match(p.name)
    )
    if strays:
        raise ValueError(
            f"{migrations_dir}: {strays} look like migrations but are not named "
            f"NNN_name.py, so they would never run"
        )
    migrations: List[_Migration] = []
    for fp in candidates:
        module = _load_migration_module(fp)

        version = getattr(module, "version", None)
        if not isinstance(version, int) or version < 1:
            raise ValueError(
                f"{fp}: `version` must be a positive int, got {version!r}"
            )
        description = getattr(module, "description", "")
        upgrade = getattr(module, "upgrade", None)
        if not callable(upgrade):
            raise ValueError(f"{fp}: missing `async def upgrade(conn)`")
        # Any `downgrade` defined in the module is ignored — forward-only.
        migrations.append(_Migration(
            version=version,
            description=str(description),
            upgrade=upgrade,
            source=fp,
        ))

    migrations.sort(key=lambda m: m.version)
    seen: set[int] = set()
    for m in migrations:
        if m.version in seen:
            raise ValueError(
                f"duplicate migration version {m.version} in {migrations_dir}"
            )
        seen.add(m.version)
    if migrations:
        if migrations[0].version != 1:
            raise ValueError(
                f"migrations must start at version 1; first is {migrations[0].version}"
            )
        for prev, curr in zip(migrations, migrations[1:]):
            if curr.version != prev.version + 1:
                raise ValueError(
                    f"migration version gap: {prev.version} → {curr.version} "
                    f"(expected {prev.version + 1})"
                )
    return migrations


def discover_migrations(migrations_dir: Path) -> List[Dict[str, Any]]:
    """Public introspection of migration files without opening a db.

    Returns one dict per migration with `version`, `description`, and
    `source` (filename). For "applied vs pending" status against a real
    db, instantiate AsyncDB and call `await db.list_migrations()`.
    """
    return [
        {
            "version": m.version,
            "description": m.description,
            "source": m.source.name,
        }
        for m in _discover_migrations(migrations_dir)
    ]


class _Ran:
    """A statement already executed, which may still be awaited.

    `conn.execute(...)` in a migration runs at once, awaited or not: without
    the `await` the coroutine never ran, the migration was stamped as applied
    and never did anything (the 0.23.1 audit, B18).
    """
    __slots__ = ("result",)

    def __init__(self, result):
        self.result = result

    def __await__(self):
        if False:
            yield
        return self.result

    def __iter__(self):
        return iter(self.result)

    def __getattr__(self, name):
        return getattr(self.result, name)


_ENDS_TRANSACTION = re.compile(
    r"(?:\s+|--[^\n]*(?:\n|$)|/\*.*?\*/)*"
    r"(COMMIT|END|ROLLBACK(?!\s+(TRANSACTION\s+)?TO\b)|BEGIN)\b",
    re.IGNORECASE | re.DOTALL,
)


def _no_transaction_end(action, *_):
    """SQLite authorizer for migrations: no BEGIN, COMMIT, END or ROLLBACK
    (savepoints, a ROLLBACK TO included, are another action and pass)."""
    return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_TRANSACTION else sqlite3.SQLITE_OK


# The file whose migrations the running code is part of: a task they start
# inherits it, and an AsyncDB of that file used there would wait for them.
_migrating: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar(
    "esuls_migrating", default=None,
)


class _MigrationConn(_AwaitableConn):
    """The connection `upgrade(conn)` gets: inside esuls's transaction, which
    it may not end. `await conn.commit()` committed half of the migration and
    left `user_version` behind, so the migration ran again at every request
    of the process (the 0.23.1 audit, A9)."""

    __slots__ = ()

    @staticmethod
    def _refuse(what: str):
        raise RuntimeError(
            f"a migration runs inside esuls's transaction and may not {what}: "
            f"esuls commits it, with PRAGMA user_version, when upgrade() returns"
        )

    def _check(self, statement) -> None:
        if _ENDS_TRANSACTION.match(str(statement)):
            self._refuse(f"run {str(statement).split()[0].upper()}")

    def execute(self, statement, *args, **kwargs):
        self._check(statement)
        return _Ran(self._conn.execute(statement, *args, **kwargs))

    def exec_driver_sql(self, statement, *args, **kwargs):
        self._check(statement)
        return _Ran(self._conn.exec_driver_sql(statement, *args, **kwargs))

    def commit(self):
        self._refuse("commit")

    def rollback(self):
        self._refuse("roll back")

    def begin(self):
        self._refuse("begin a transaction")

    def close(self):
        self._refuse("close the connection")


async def _apply_pending_migrations(
    conn: "ConnLike", migrations_dir: Path
) -> List[int]:
    """Apply all migrations whose `version` > current `PRAGMA user_version`.

    Runs inside the caller's transaction (`writer.begin()`), so a
    migration failure rolls back everything: the user_version stays at
    its pre-migration value and the data is untouched. Returns the list
    of applied versions for callers that want to log / verify.
    """
    if not migrations_dir.is_dir():
        return []
    migrations = _discover_migrations(migrations_dir)
    if not migrations:
        return []
    current = (conn.execute(text("PRAGMA user_version"))).scalar() or 0
    applied: List[int] = []
    for m in migrations:
        if m.version <= current:
            continue
        logger.info(
            f"applying migration {m.version}: {m.description} ({m.source.name})"
        )
        # Migration files live in the SITE's repo and are written
        # `async def upgrade(conn): await conn.execute(...)`. They must keep
        # working untouched, so they get the awaitable adapter, never the
        # bare connection.
        await m.upgrade(_MigrationConn(_raw_conn(conn)))
        # PRAGMA user_version doesn't accept bound parameters; embed an
        # already-validated int directly.
        conn.execute(text(f"PRAGMA user_version = {int(m.version)}"))
        applied.append(m.version)
    return applied


T = TypeVar("T")
SchemaType = TypeVar("SchemaType", bound="_ModelBase")


@dataclass
class _ModelBase:
    """Shared `to_dict` / `from_dict` (transport-level JSON encoding).

    No fields of its own. Concrete bases — `IdModel`, `IntIdModel`,
    `TimestampedModel` — add primary-key and (optionally) timestamp
    fields. Compose by inheritance: `class MyRow(TimestampedModel)`
    for the legacy default, `class MyRow(IdModel)` for "id only, no
    timestamps", `class MyRow(IntIdModel)` for autoincrement int PK.
    """

    def to_dict(self) -> dict:
        result = {}
        for f in fields(self):
            value = getattr(self, f.name)
            result[f.name] = self._serialize_value(value)
        return result

    @classmethod
    def from_dict(cls: Type[SchemaType], data: dict) -> SchemaType:
        """The object `to_dict()` was made from, also after a trip through JSON.

        Each field is read back by its annotation, as a JSON column is: dates,
        times, Decimals, UUIDs, enums, nested dataclasses, dict keys. Only
        bytes were, and `from_dict(json.loads(json.dumps(x.to_dict())))` gave
        strings where `x` had dates (found re-running the audit on 0.27.0).
        A `str` field that happens to hold the literal text `"b64:..."` is
        preserved as-is; a value of another shape is kept as it came.
        """
        type_hints, readers = _transport_readers(cls)
        converted: Dict[str, Any] = {}
        for k, v in data.items():
            if (
                isinstance(v, str)
                and v.startswith(_B64_PREFIX)
                and _is_bytes_field(type_hints.get(k))
            ):
                converted[k] = base64.b64decode(v[len(_B64_PREFIX):])
            elif v is not None and (read := readers.get(k)) is not None:
                try:
                    converted[k] = read(v)
                except Exception:
                    converted[k] = v
            else:
                converted[k] = v
        # A field with init=False is in `to_dict()` too, and the constructor
        # refused it (the audit of 0.30.0).
        after = {f.name: converted.pop(f.name) for f in fields(cls)
                 if not f.init and f.name in converted}
        obj = cls(**converted)
        for k, v in after.items():
            object.__setattr__(obj, k, v)
        return obj

    def _serialize_value(self, value):
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, (date, time)):
            return value.isoformat()
        if isinstance(value, bytes):
            return _B64_PREFIX + base64.b64encode(value).decode("ascii")
        if isinstance(value, enum.Enum):
            return value.value
        if isinstance(value, uuid.UUID):
            return str(value)
        if isinstance(value, Decimal):
            # Lossless. Previous version coerced to float() — that silently
            # truncated precision for big-decimal payloads.
            return str(value)
        if isinstance(value, (list, tuple, set, frozenset)):
            return [self._serialize_value(v) for v in value]
        if isinstance(value, dict):
            return {_stringify_dict_key(k): self._serialize_value(v) for k, v in value.items()}
        if hasattr(value, "to_dict"):
            return value.to_dict()
        if is_dataclass(value):
            # Field by field: `asdict` left the dates of a nested dataclass
            # as dates, which json.dumps refuses.
            return {f.name: self._serialize_value(getattr(value, f.name)) for f in fields(value)}
        return value


def _transport_readers(cls) -> tuple:
    """(type hints, field -> reader) for `from_dict`, once per class. Kept on
    the class: a cache of them kept every class ever made alive (the audit of
    0.30.0)."""
    if (known := cls.__dict__.get("_esuls_readers")) is None:
        hints = get_type_hints(cls)
        readers = {f.name: read for f in fields(cls)
                   if (read := _json_reader(hints.get(f.name))) is not None}
        cls._esuls_readers = known = hints, readers
    return known


@dataclass
class IdModel(_ModelBase):
    """String-id only — for cache/lookup tables that don't need timestamps."""
    id: str = field(default_factory=lambda: str(uuid.uuid4()), metadata={"primary_key": True})


@dataclass
class IntIdModel(_ModelBase):
    """Integer autoincrement PK. SQLite assigns the rowid on insert when
    `id` is None. Use for high-throughput tables where UUID4-as-string PK
    fragments the B-tree."""
    id: Optional[int] = field(default=None, metadata={"primary_key": True})


@dataclass
class TimestampedModel(IdModel):
    """String id + `created_at` / `updated_at` (the legacy default).

    `created_at` is preserved across upserts (excluded from the SET
    clause of ON CONFLICT DO UPDATE). `updated_at` is overwritten on
    every save / update_fields.
    """
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)


@dataclass
class TimestampedIntModel(IntIdModel):
    """Integer autoincrement PK + `created_at` / `updated_at`.

    The high-throughput counterpart to `TimestampedModel`. Use when you
    want the perf characteristics of an INTEGER PRIMARY KEY (no UUID
    string fragmentation, smaller indexes, faster joins) but also need
    the auto-managed timestamp columns.
    """
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)


# Backward-compat alias — `BaseModel` was the old single class; everything
# that inherits from it keeps working because `TimestampedModel` has the
# same fields + methods. New code can prefer the explicit names.
BaseModel = TimestampedModel


_class_numbers = itertools.count(1)


def _class_number(cls) -> int:
    """A number of the class's own, never given again (as id() is)."""
    if (n := cls.__dict__.get("_esuls_number")) is None:
        n = cls._esuls_number = next(_class_numbers)
    return n


def _clash_free_name(index: Index, table: str) -> str:
    """An index name no other table's can be: SQLite's index names are per
    database, and `idx_user_group_code` is both user.group_code and
    user_group.code (the 0.23.1 audit, C9). The table name's length makes the
    split unambiguous."""
    cols = "_".join(c.name for c in index.columns)
    return f"idx{len(table)}_{table}_{cols}" + ("_unique" if index.unique else "")


def _unclash_index_names(conn: Connection, metadata: MetaData) -> None:
    """Rename, before they are created, the declared indexes whose name another
    table already has, in the file or among the declarations."""
    taken = dict(conn.execute(text(
        "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index'"
    )).fetchall())
    for table in sorted(metadata.tables.values(), key=lambda t: t.name):
        for index in table.indexes:
            owner = taken.setdefault(index.name, table.name)
            if owner != table.name:
                index.name = _clash_free_name(index, table.name)
                taken[index.name] = table.name


class AsyncDB(Generic[SchemaType]):
    """Async SQLite layer with dataclass schemas, built on SQLAlchemy Core.

    Locks and engines are scoped to the running event loop via the
    per-loop registry — the same AsyncDB instance can be used across
    multiple `asyncio.run()` calls without `bound to a different event
    loop` crashes.
    """

    # Operator suffixes recognised on filter kwargs (e.g. `count__gt=5`).
    # Anything else is treated as a column name (so a literal `__` in a
    # column name still works as long as the schema declares it).
    OPERATOR_MAP = frozenset({
        "gt", "lt", "gte", "lte", "neq", "like", "in", "eq",
        "is_null", "not_null", "not_in", "between",
    })

    def __init__(
        self,
        db_path: Union[str, Path],
        table_name: str,
        schema_class: Type[SchemaType],
        *,
        strict_schema: bool = False,
        synchronous: Optional[str] = None,
    ):
        """
        `strict_schema=True` promotes schema-drift warnings (type mismatch
        between dataclass and DB, NOT NULL violated by retrofit, orphan
        columns in the DB) into `RuntimeError`. Default is to log a
        warning and proceed — useful for dev/iteration but a footgun in
        prod, hence the opt-in strict mode.

        `synchronous` sets SQLite's `PRAGMA synchronous` for the FILE:
        `"NORMAL"` (the default) or `"FULL"`. Both keep the database
        consistent; they differ on a power cut or an OS crash, where NORMAL
        can lose the last transactions it had already reported committed
        and FULL cannot: a write returns only once it is on disk. On a WAL
        file (the default) the commits do not fsync one by one: each caller
        waits for an fsync of the WAL, run in a thread after the write lock
        is released and shared by every commit that finished before it, so
        the disk's cost is paid per group, not per write — measured with 64
        concurrent tasks, durable transactions went from ~220/s to ~2,100/s.
        For the length of that fsync a reader may already see a commit that
        is not on disk yet. Every AsyncDB on the same file shares its
        connections, so
        their declarations must agree and must precede the file's first use;
        `None` takes whatever the file was declared with.
        """
        if not is_dataclass(schema_class):
            raise TypeError(f"Schema must be a dataclass, got {schema_class}")
        if synchronous is not None:
            synchronous = str(synchronous).upper()
            if synchronous not in _SYNCHRONOUS_MODES:
                raise ValueError(
                    f"synchronous={synchronous!r}: expected one of {_SYNCHRONOUS_MODES}"
                )

        if str(db_path) in ("", ":memory:") or str(db_path).startswith("file:"):
            # Every AsyncDB on a file shares its connections, and a :memory:
            # database is one per connection; ":memory:" was a file of that
            # name in the working directory.
            raise ValueError(
                f"db_path={str(db_path)!r}: AsyncDB needs a file path; for a "
                f"throwaway database use a file in a temporary directory"
            )
        self.db_path = Path(db_path).expanduser().resolve()
        self._path_str = str(self.db_path)
        _sweep_files()
        with _db_state_guard:
            _objects_by_path[self._path_str] = _objects_by_path.get(self._path_str, 0) + 1
        weakref.finalize(self, _gone_paths.append, self._path_str)
        if synchronous is not None:
            _declare_synchronous(self._path_str, synchronous)
        self.schema_class = schema_class
        self.table_name = _validate_identifier(table_name)
        self.strict_schema = strict_schema
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        # Migrations convention: `./migrations/` next to the db file.
        # Probed on every `_init_or_migrate_schema`; an absent or empty
        # directory is silently a no-op (so callers without migrations
        # pay no cost). Per-instance attribute so users can override it
        # for testing without monkeypatching constants.
        self.migrations_dir: Path = self.db_path.parent / "migrations"

        # Validate field identifiers up front so a bad schema fails at
        # construction time rather than on first save.
        for f in fields(schema_class):
            _validate_identifier(f.name)

        # Whitelist used by `_validate_column` to gate every column-name
        # interpolated into SQL (filter keys, order_by, update_fields kwargs).
        self._valid_columns: frozenset[str] = frozenset(
            f.name for f in fields(schema_class)
        )
        # Columns individually eligible as upsert conflict targets.
        self._conflict_targets: set[str] = {
            f.name for f in fields(schema_class)
            if f.metadata.get("primary_key") or f.metadata.get("unique")
        }
        # Composite conflict targets declared via `__unique_together__`.
        # Stored as frozensets so the caller can pass the columns in any
        # order: `on_conflict=("a", "b")` matches `[("b", "a")]`.
        unique_together = getattr(schema_class, "__unique_together__", ()) or ()
        self._composite_conflict_targets: set[frozenset[str]] = {
            frozenset(cols) for cols in unique_together
        }
        # Of the class, not of its name: a second `Order` from another module,
        # or the same with strict_schema, found the table "ready" and was
        # never checked against it (the audit of 0.30.0).
        self._last_moves = _UNKNOWN_MOVES
        self._db_key = (f"{self.db_path}:{self.table_name}:{_class_number(schema_class)}"
                        f"{':strict' if strict_schema else ''}")

        # Build the SQLA Table synchronously — pure-Python, no I/O. The
        # MetaData is shared with every other AsyncDB on this file so that a
        # `foreign_key` can find the table it points at (see `_shared_table`).
        self._metadata, self._table = _shared_table(
            self.db_path, self.table_name, schema_class
        )
        # Engines + schema flag cached on the instance: every call used to walk
        # a WeakKeyDictionary keyed on the running loop and a dict keyed on the
        # path just to reach them, and at 4 microseconds of actual query that
        # bookkeeping is not a rounding error.
        self._engines: Optional[tuple[Engine, Engine]] = None
        self._schema_ready = False
        # The background rewrite of dates stored in another zone, if started.
        self._datetimes_fixed: "Optional[asyncio.Task]" = None
        # Point-write statements compiled once per shape (see `_FastStmt`).
        self._fast_cache: Dict[tuple, _FastStmt] = {}
        self._keyword_columns = bool(self._valid_columns & {"max_retries", "conn"})
        shadowed = sorted(self._valid_columns & _READ_KEYWORDS)
        if shadowed:
            logger.warning(
                f"{schema_class.__name__}: column(s) {shadowed} have the name of a "
                f"parameter of find()/aggregate()/stream(), which takes the keyword: "
                f"filter them as {shadowed[0]}__eq=..."
            )
        # created_at / updated_at are set by esuls only when they are dates: a
        # schema with `updated_at: float` failed every save (the 0.23.1 audit,
        # C12).
        self._stamps_created, self._stamps_updated = (
            isinstance(getattr(self._table.c.get(n), "type", None), _UTCDateTimeDecorator)
            for n in ("created_at", "updated_at")
        )
        # Rows are built with the fields `__init__` takes; the others
        # (`field(init=False)`) set afterwards: passing them made every read
        # of the table fail.
        later = {f.name for f in fields(schema_class) if not f.init}
        if later:
            def _make(row, _cls=schema_class, _later=later):
                obj = _cls(**{k: v for k, v in row.items() if k not in _later})
                for k in _later:
                    if k in row:
                        object.__setattr__(obj, k, row[k])
                return obj
            self._make = _make
        else:
            self._make = lambda row, _cls=schema_class: _cls(**row)
        # A whole row, in the table's column order, as an object: positionally
        # when the dataclass takes its fields in that order, without a dict.
        names = tuple(c.name for c in self._table.columns)
        every = fields(schema_class)
        if not later and _init_takes(schema_class) == names:
            self._make_row = schema_class
        else:
            self._make_row = lambda *r, _k=names, _m=self._make: _m(dict(zip(_k, r)))
        # The compiled reads `find()` took, by the shape of its arguments.
        self._find_plans: Dict[tuple, Any] = {}
        self._by_id: Optional[_FastRead] = None
        self._pk_target: Optional[tuple] = None
        # (loop, connection, sqlite3 connection) of the loop's shared reader.
        self._hot_read: Optional[tuple] = None
        # Enum columns, and how a value written to them is checked.
        self._enum_columns: Dict[str, Callable[[Any], Any]] = {
            c.name: c.type.coerce for c in self._table.columns
            if isinstance(c.type, (_EnumDecorator, _UUIDDecorator))
        }
        # Columns a query can be BOUNDED by: the primary key and anything
        # declared `index` or `unique`. `_bounded()` reads this to decide
        # whether a read runs inline or goes to a thread.
        self._indexed_columns: set[str] = {c.name for c in self._table.primary_key}
        for _idx in self._table.indexes:
            self._indexed_columns.update(c.name for c in _idx.columns)
        self._indexed_columns.update(
            c.name for c in self._table.columns if c.unique or c.primary_key
        )
        # Not a Decimal one: it is compared by number, and its index by text
        # cannot serve that (see `_DEC_COLLATION`).
        self._indexed_columns.difference_update(
            c.name for c in self._table.columns if isinstance(c.type, _DecimalDecorator)
        )
        # Those where a value is in one row at most.
        pk = [c.name for c in self._table.primary_key]
        self._unique_columns: set[str] = set(pk) if len(pk) == 1 else set()
        self._unique_columns.update(c.name for c in self._table.columns if c.unique)
        self._unique_columns.update(
            ix.columns[0].name for ix in self._table.indexes
            if ix.unique and len(ix.columns) == 1
        )
        self._unique_columns &= self._indexed_columns
        # Those whose index gives the order: not the numbers of an Enum kept as
        # text, sorted by CAST.
        self._sorted_columns: set[str] = {
            c.name for c in self._table.columns if c.name in self._indexed_columns
            and not getattr(c.type, "text_column", False)
        }

    # ──────────────── engines + write lock ────────────────

    @property
    def _stmt_by_id(self):
        """`SELECT * FROM <table> WHERE id = :pk_value`, built once per instance.

        The bind name is deliberately not a column name, so it cannot collide
        with the schema whatever it declares.
        """
        stmt = self.__dict__.get("_stmt_by_id_cache")
        if stmt is None:
            stmt = select(self._table).where(self._pk_column() == bindparam("pk_value"))
            self.__dict__["_stmt_by_id_cache"] = stmt
        return stmt

    def _bounded(self, filters: Dict[str, Any], limit: Optional[int], order_by=None,
                 offset=None, *, rows: bool = True) -> bool:
        """Is this read guaranteed to touch a bounded slice of the table?

        The whole point of executing inline is that a point read is 4
        microseconds — a thread hop costs ten times that. But the same code path
        also serves `find()` over a million rows, and THAT must not sit on the
        event loop. So the split is by what the query can touch, not by which
        method was called: a LIMIT, or a filter on the primary key / an indexed
        / a unique column, means SQLite walks an index and stops. Anything else
        may scan, and a scan goes to a thread.

        Deliberately conservative: an unindexed filter is treated as a scan even
        when it happens to match two rows, because the schema is what we can
        check and the data is not.
        """
        # A range on an index may read the whole table, as `find(n__gte=0)`
        # did, on the loop: every task of the process stood still meanwhile
        # (the 0.23.1 audit, C5). An equality reads the rows that have that
        # value: one on a unique column, any number on another index, where
        # `find(name="a")` made 100,000 objects in 212 ms on the loop, and an
        # `in` of 40,000 ids as many (found re-running the audit on 0.27.0).
        # Rows that are only counted (`rows=False`) cost little each.
        # A LIMIT bounds the work only when SQLite can stop early: no filter
        # it has to test row by row (`exists(kind="zzz")` read the table to
        # find nothing), no ORDER BY on a column without an index (it sorts
        # everything first), and not a limit of 100,000, or an OFFSET that
        # reads 390,000 rows to skip them.
        small = (type(limit) is int and type(offset) in (int, type(None))
                 and 0 <= limit and limit + (offset or 0) <= _INLINE_LIMIT)
        on_index = bool(filters)
        for key, value in filters.items():
            name, op = self._split_key(key)
            if name not in self._indexed_columns or op not in ("eq", "in"):
                on_index = False
                continue
            if op == "in" and (not isinstance(value, (list, tuple, set, frozenset))
                               or len(value) > _INLINE_LIMIT):
                on_index = False
                continue
            if name in self._unique_columns:
                return True
        # SQLite uses one index: a second filter, indexed or not, is tested row
        # by row, and so is a second ORDER BY column sorted (300,000 rows held
        # the loop 50-95 ms, 2 million 290-490: the audit of 0.30.0).
        if on_index and len(filters) == 1 and (not rows or small and not order_by):
            return True
        if not small or filters:
            return False
        orders = [order_by] if isinstance(order_by, str) else list(order_by or ())
        return not orders or (
            len(orders) == 1 and str(orders[0]).removeprefix("-") in self._sorted_columns)

    def _pending_tx(self) -> Optional[Connection]:
        """The open transaction this table's schema was just made in, if any.

        A table first used inside another table's `transaction()` is created
        or altered in that transaction (`_ensure_schema_initialized`), and
        until it commits no other connection sees it: a read of it from a
        reader connection failed with "no such table" or "no such column"
        (found re-running the audit on 0.27.0). Its reads run on the
        transaction's connection meanwhile.
        """
        if self._db_key in _initialized_dbs:
            return None
        tx = _transaction_here(self._path_str)
        return None if tx is None else _raw_conn(tx)

    async def _read(self, fn, *, bounded: bool):
        """Execute a read: inline when bounded, in a worker thread otherwise."""
        _, reader = await self._ensure_engines()
        if not self._schema_ready:
            tx = self._pending_tx()
            if tx is not None:
                return fn(tx)

        def _run():
            with reader.connect() as conn:
                return fn(conn)

        if not bounded:
            return await asyncio.to_thread(_run)

        # Bounded reads share ONE connection per (db file, event loop) instead of
        # checking one out per query: the pool checkout, the Connection object and
        # the checkout/checkin events cost more than the query itself. Measured on
        # a point read, 0.076 ms per checkout against 0.044 shared — 1.7x.
        #
        # Safe for exactly the reason the sync layer exists: a bounded read has no
        # `await` inside, so the loop cannot interleave a second query onto this
        # connection, and the connection never leaves the loop's thread (the
        # thread path above keeps taking its own from the pool).
        conn = self._loop_read_conn(reader)
        try:
            result = fn(conn)
        except BaseException:
            # Any failure retires the shared connection rather than leaving a
            # broken one cached for every later read — or one still in the
            # read transaction the failed query began: every later read, on
            # either path, saw that snapshot and nothing written since. An int
            # past 64 bits or a lone surrogate in a filter was enough, and
            # neither is a database error (the 0.23.1 audit, A4).
            self._drop_loop_read_conn()
            raise
        # END THE READ TRANSACTION — not optional, and not obvious. SQLAlchemy
        # opens one on first execute and holds it until told otherwise, so a
        # connection living for the life of the process would keep serving the
        # snapshot it first saw (a row written a second ago invisible forever) and
        # SQLite could never checkpoint the WAL past that open read.
        # `isolation_level="AUTOCOMMIT"` does NOT prevent it here: the `begin`
        # listener this module installs — so migrations get transactional DDL —
        # fires anyway and emits a real BEGIN. Measured: with the rollback the
        # shared connection is still 1.7x a checkout, so the snapshot was the
        # expensive part, not the rollback.
        conn.rollback()
        return result

    def _loop_read_conn(self, reader: Engine) -> Connection:
        """The per-loop shared read connection, opened on first use.

        Opened with AUTOCOMMIT as a belt-and-braces measure; what actually keeps
        it honest is the `rollback()` after every read in `_read` — see the note
        there, because the option alone does NOT stop this module's own `begin`
        listener from opening a transaction.
        """
        state = _db_loop_state()
        conns = state.setdefault("read_conns", {})
        key = self._path_str
        conn = conns.get(key)
        if conn is not None and conn.engine is not reader:
            # Closed in another loop, and opened again: this one read the old
            # file for good (the audit of 0.30.0).
            self._drop_loop_read_conn()
            conn = None
        if conn is None or conn.closed:
            conn = reader.connect().execution_options(isolation_level="AUTOCOMMIT")
            conns[key] = conn
        return conn

    def _forget_engines(self) -> None:
        """A connection was found closed: look the file's engines up again.

        The instance's own cache only. The engines are shared by the file's
        other instances, possibly in the middle of a write.
        """
        self._drop_loop_read_conn()
        self._engines = None
        self._schema_ready = False

    def _drop_loop_read_conn(self) -> None:
        """Close and forget the shared read connection (error recovery, close())."""
        try:
            state = _db_loop_state()
        except RuntimeError:
            return
        conn = state.get("read_conns", {}).pop(self._path_str, None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    async def _get_write_lock(self) -> _WriteLock:
        """Return the per-loop, per-db-path write lock.

        Still an `asyncio.Lock` and still per-loop, because that is the one
        thing a synchronous engine does NOT make unnecessary. A single
        statement no longer needs it — it runs inline with no await inside, so
        the loop cannot interleave two of them — but `transaction()` yields to
        caller code that awaits, and that is where writers must queue.
        """
        return self._write_lock_in(_db_loop_state())

    def _write_lock_in(self, state: dict) -> _WriteLock:
        return _write_lock(state, self._path_str)

    async def _ensure_engines(self) -> tuple[Engine, Engine]:
        """Get/create the (writer, reader) pair; run schema init if needed.

        Every call starts here, and here the loop gets a step every
        `_YIELD_EVERY`: point reads and writes run inline without awaiting
        anything, so `for x in xs: await db.save(x)` held the loop for as long
        as the list lasted, 1.5 s for 20,000 (the 0.23.1 audit, C5).
        """
        now = monotonic()
        if now - _yielded.t > _YIELD_EVERY:
            _yielded.t = now
            await asyncio.sleep(0)
        if self._engines is None:
            _refuse_if_open_in_the_parent(self._path_str)
            await _ensure_wal(self.db_path)     # before the first connection opens it
            self._engines = _get_engines(self.db_path)
            with _db_state_guard:
                _users_by_path.setdefault(self._path_str, weakref.WeakSet()).add(self)
            if not self._schema_ready:
                await self._ensure_schema_initialized()
            # A table made ready inside a transaction, by an instance without
            # engines then: its dates are looked at now that it has them.
            self._check_dates_once()
            return self._engines
        if not self._schema_ready:
            await self._ensure_schema_initialized()
        return self._engines

    async def _ensure_schema_initialized(
        self, conn: Optional["ConnLike"] = None,
    ) -> None:
        """Run schema init + pending migrations once per (instance, process).

        When called without `conn` (the normal path), it opens its own
        `writer.begin()` and does the work inside that transaction, then
        caches the result in `_initialized_dbs` so subsequent calls
        are no-ops.

        When called WITH `conn` (the `save(conn=...)` path), it runs on
        the caller's connection so the schema-init DDL is atomic with
        the caller's transaction — and crucially is rolled back together
        if the caller's transaction fails. For this reason we do NOT
        cache the init result: a future call after a rollback must redo
        the schema init. The op is idempotent (CREATE TABLE IF NOT EXISTS,
        ALTER ADD COLUMN only on missing columns, migrations gated by
        PRAGMA user_version), so re-running is safe and cheap.
        """
        if conn is not None:
            self._check_same_file(conn)
        if self._db_key in _initialized_dbs:
            self._schema_ready = True
            self._check_dates_once()
            return
        if conn is None:
            # First use from inside a write `transaction()` on this file, or a
            # task it started, typically a read of another table. A transaction
            # of its own would wait for the write lock the block holds: it
            # always failed in the block's own task, and deadlocked the process
            # for good if another task had the init lock meanwhile (the 0.23.1
            # audit, A5). The block's transaction is the one to use.
            conn = _transaction_here(self._path_str)
        if conn is not None:
            # Inline path: schema-init runs on the caller's conn so it's
            # atomic with the rest of their transaction. Marked as done only
            # once that commits — if the caller rolls back, the CREATE TABLE
            # rolls back too and the next call must redo it.
            #
            # No init lock here: the caller's transaction already
            # holds the write lock, and taking the init lock under it would
            # invert the order the normal path takes them in (init, then
            # write) — two tasks, each holding the lock the other waits for.
            if not isinstance(conn, _TransactionConn):
                await self._init_or_migrate_schema(_raw_conn(conn))
                return
            await conn.free()
            raw = _raw_conn(conn)
            async with conn.alone():        # part of it runs in a thread
                await self._init_or_migrate_schema(raw)
            dbapi = raw.connection.dbapi_connection
            conn.on_commit.append(functools.partial(
                self._ready_after, dbapi, self._schema_now(dbapi)))
            return
        state = _db_loop_state()
        key = self._path_str
        if (state.get("init_owner", {}).get(key) is asyncio.current_task()
                or _migrating.get() == key):
            # From inside a migration: it would wait for the migration it is
            # part of, forever (the 0.23.1 audit, C12).
            raise RuntimeError(
                f"{self.table_name}: an AsyncDB of {key} used by a migration of the "
                f"same file would wait for the migration to end: in upgrade(conn) "
                f"use conn.execute(...), or this AsyncDB's writes with conn=conn"
            )
        # One per file: with one per loop, a first use on another file inside
        # a transaction() waited for an init that waited for that transaction,
        # for good (found re-running the audit on 0.27.0).
        init_lock = state["init_locks"].get(key)
        if init_lock is None:
            init_lock = state["init_locks"][key] = asyncio.Lock()
        async with init_lock:
            if self._db_key in _initialized_dbs:
                self._schema_ready = True
                return
            # The write lock too: the writer connection may be in use by a
            # thread that holds it (a batch, a durable COMMIT).
            owners = state.setdefault("init_owner", {})
            async with self._write_lock_in(state):
                owners[key] = state["lock_owners"][key] = asyncio.current_task()
                try:
                    await self._run_migrations()
                    await self._init_schema_in_own_transaction()
                finally:
                    owners.pop(key, None)
                    state["lock_owners"].pop(key, None)
            _initialized_dbs.add(self._db_key)
            self._schema_ready = True
            _forget_plans(key)
            self._check_dates_once()

    def _schema_now(self, dbapi) -> tuple:
        """The table as it is in the file, with the columns still to convert."""
        out = dbapi.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE tbl_name = ? COLLATE NOCASE "
            "ORDER BY 1, 2", (self.table_name,)).fetchall()
        if any(kind == "table" for kind, *_ in out) and dbapi.execute(
                "SELECT 1 FROM sqlite_master WHERE name = ?", (_OLD_JSON,)).fetchone():
            out.append(dbapi.execute(
                f"SELECT col FROM {_OLD_JSON} WHERE tbl = ? COLLATE NOCASE ORDER BY 1",
                (self.table_name,)).fetchall())
        return tuple(map(str, out))

    def _ready_after(self, dbapi, made: tuple) -> None:
        """Once the transaction the table was first used in has ended. The block
        may have undone it and ended well: `conn.rollback()`, a savepoint
        rolled back. Marked as ready all the same, the table did not exist for
        the rest of the process (the audit of 0.30.0)."""
        _forget_plans(self._path_str)
        if self._schema_now(dbapi) == made:
            _initialized_dbs.add(self._db_key)
            self._check_dates_once()

    def _check_dates_once(self) -> None:
        """Start `_fix_stored_values`, once per process and table, from
        whichever path made the table ready: started only on the normal one,
        it never ran where a table's first use was inside a transaction
        (found re-running the audit on 0.27.0)."""
        mark = (self._path_str, self.table_name)
        if self._engines is None or mark in _dates_checked or not self._fixable_columns():
            return              # without engines: `_ensure_engines` calls again
        loop = asyncio.get_running_loop()
        ref = _dates_tasks.get(mark)
        task = None if ref is None else ref()
        if task is not None and not task.done() and (
                task.get_loop() is loop or task.get_loop().is_running()):
            if task.get_loop() is loop:
                self._datetimes_fixed = task
            return                      # another AsyncDB of the table did
        # In a context of its own: started inside a transaction() block, it is
        # no part of it, and its write waits for the block to end. Not through
        # an eager task factory, which would run it here.
        self._datetimes_fixed = asyncio.Task(
            self._fix_stored_values(), loop=loop, context=contextvars.Context(),
        )
        _dates_tasks[mark] = weakref.ref(self._datetimes_fixed)

    def _fixable_columns(self) -> "list[tuple[str, str]]":
        """The columns `_fix_stored_values` looks at, and how: "datetime" for
        values with an offset other than UTC, or else the kind of JSON an
        older esuls wrote (`_was_json_until_0_28`; not "str", whose values
        cannot tell)."""
        out = []
        for c in self._table.columns:
            if isinstance(c.type, _UTCDateTimeDecorator):
                out.append((c.name, "datetime"))
            elif c.info.get("esuls_was_json") not in (None, "str"):
                out.append((c.name, c.info["esuls_was_json"]))
        return out

    async def _fix_stored_values(self) -> int:
        """Rewrite the values an older esuls, or a process of one, stored
        otherwise: dates with an offset other than UTC, the JSON text of a
        NewType or alias (the audit of 0.27.0, V4).

        In the background, once per process and table: looking costs ~150 ms
        per million rows and column, too much to hold the write lock for at
        every start. The look is a read, in a thread; only values to rewrite,
        if any, take the lock. Returns how many were rewritten.
        """
        mark = (self._path_str, self.table_name)
        look = None
        try:
            fixable = self._fixable_columns()
            table = self.table_name

            def _wrong(c: str, kind: str) -> str:
                if kind == "datetime":
                    return f"(typeof(\"{c}\") = 'text' AND \"{c}\" NOT GLOB '{_UTC_TEXT_GLOB}')"
                return f"({_old_json_where(c, kind)})"

            look = _dates_looks.get(mark)
            if look is None:
                look = _dates_looks[mark] = _Look(self._path_str, [
                    ((c, kind), f'SELECT 1 FROM "{table}" WHERE {_wrong(c, kind)} LIMIT 1')
                    for c, kind in fixable
                ])
            # Without a wait if it is over: in a loop about to end there is
            # one step for this task, and the rewrite below finishes once begun.
            found = (look.found.result() if look.found.done()
                     else await asyncio.wrap_future(look.found))
            if look.stopped:            # closed: a rewrite would open it again
                return 0
            if not found:
                _dates_checked.add(mark)
                _dates_looks.pop(mark, None)
                return 0

            def _rewrite(conn) -> int:
                # In SQL, a row at a time: a value a UNIQUE index holds already
                # stopped the whole table at every start, and a column of the
                # user's named rowid got every row the same date (the audit of
                # 0.30.0).
                dbapi = conn.connection.dbapi_connection
                dbapi.create_function("esuls_utc", 1, lambda v: _in_utc_text(v) or v)
                done = 0
                with _keys_and_triggers_off(dbapi):
                    for c, kind in found:
                        if kind == "datetime":
                            done += conn.exec_driver_sql(
                                f'UPDATE OR IGNORE "{table}" SET "{c}" = esuls_utc("{c}") '
                                f'WHERE {_wrong(c, kind)} AND esuls_utc("{c}") IS NOT "{c}"'
                            ).rowcount
                    aliases = _aliases_of(self._table)
                    done += _convert_old_json(
                        conn, {(table.lower(), c.lower()): aliases[c]
                               for c, kind in found if kind != "datetime"})
                return done

            done = await self._locked_write(_rewrite, in_thread=True)
            if not look.stopped:
                _dates_checked.add(mark)
            _dates_looks.pop(mark, None)
            if done:
                logger.info(
                    f"{table}: {done} values were dates with an offset other than "
                    f"UTC, or stored as JSON by esuls up to 0.28, compared wrongly "
                    f"as text; rewritten"
                )
            return done
        except Exception as e:
            if look is not None and look.stopped:
                return 0
            _dates_checked.add(mark)            # not at every call
            _dates_looks.pop(mark, None)
            logger.warning(f"{self.table_name}: stored values not checked: {e}")
            return 0
        except BaseException:
            # Its loop ends: the next use, in another one, goes on from here.
            self._schema_ready = False
            raise

    async def _run_migrations(self) -> None:
        """Apply the pending migrations, before anything else and on their own.

        Before: the automatic changes ran first, so a migration adding or
        renaming a column the dataclass already had failed on it (B17), and
        an index dropped by a migration that rebuilt its table stayed missing
        until the next start (C8). On their own: never inside a caller's
        transaction, where a failed migration could be committed in half and
        run again (B19).

        With foreign keys OFF, set before BEGIN, since SQLite ignores the
        PRAGMA inside a transaction: rebuilding a table the way SQLite's own
        documentation does it (create, copy, DROP, rename) deleted the rows of
        every table referring to it with ON DELETE CASCADE (the 0.23.1 audit,
        A8). `PRAGMA foreign_key_check` runs before the COMMIT, so a migration
        that leaves a broken reference fails and is rolled back.
        """
        if not self.migrations_dir.is_dir():
            return
        migrations = _discover_migrations(self.migrations_dir)
        if not migrations:
            return
        writer, _ = _get_engines(self.db_path)
        dbapi = _writer_dbapi(writer)
        if dbapi.execute("PRAGMA user_version").fetchone()[0] >= migrations[-1].version:
            return
        if dbapi.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' LIMIT 1"
        ).fetchone() is None:
            return              # a new database: schema init makes it at the last version
        off = dbapi
        off.execute("PRAGMA foreign_keys=OFF")
        try:
            deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
            writer, dbapi = await _open_write(self.db_path, deadline)
            _pre_begun.add(id(dbapi))
            try:
                with _guarded(dbapi), writer.begin() as conn:
                    if conn.execute(text("PRAGMA foreign_keys")).scalar():
                        raise RuntimeError("foreign keys still on: migrations not run")
                    # Broken references already in the file (written with
                    # foreign keys off, by the sqlite3 shell say) are not the
                    # migrations' doing: only new ones fail them.
                    # Nor is a key that refers to what cannot be referred to
                    # ("foreign key mismatch"): the check itself fails on it,
                    # and refused the very migration that repairs it (the
                    # audit of 0.30.0).
                    def _broken_keys() -> "Optional[set]":
                        try:
                            return set(conn.execute(text("PRAGMA foreign_key_check")).fetchall())
                        except sa_exc.OperationalError as e:
                            if "foreign key mismatch" not in str(e):
                                raise
                            logger.warning(f"{self.db_path}: foreign keys not checked: {e.orig}")
                            return None

                    before = _broken_keys()
                    if before:
                        logger.warning(
                            f"{self.db_path}: {len(before)} broken foreign key "
                            f"reference(s) already in the file, e.g. table "
                            f"{next(iter(before))[0]!r}"
                        )
                    # SQLite itself refuses BEGIN/COMMIT/ROLLBACK meanwhile:
                    # `executescript()` and the sqlite3 connection's `commit()`
                    # ended the transaction where `_MigrationConn` could not
                    # see, and the migration then ran again at every start
                    # (found re-running the audit on 0.27.0).
                    dbapi.set_authorizer(_no_transaction_end)
                    token = _migrating.set(self._path_str)
                    try:
                        applied = await _apply_pending_migrations(conn, self.migrations_dir)
                    finally:
                        _migrating.reset(token)
                        dbapi.set_authorizer(None)
                    after = _broken_keys()
                    if after is None and before is not None:
                        raise RuntimeError(
                            f"migrations {applied} leave a foreign key that refers to no "
                            f"unique column (foreign key mismatch): rolled back"
                        )
                    if before is None and after:
                        # Hidden until now: whose doing they are, nobody can say.
                        logger.warning(
                            f"{self.db_path}: {len(after)} broken foreign key reference(s), "
                            f"e.g. table {next(iter(after))[0]!r}, seen now that the check runs")
                    broken = [r for r in after or () if before is not None and r not in before]
                    if broken:
                        raise RuntimeError(
                            f"migrations {applied} leave {len(broken)} broken foreign "
                            f"key reference(s), e.g. table {broken[0][0]!r} row "
                            f"{broken[0][1]} -> {broken[0][2]!r}: rolled back"
                        )
                    _still_open(dbapi, writer.dialect)
            finally:
                _pre_begun.discard(id(dbapi))
                if _in_transaction(dbapi):
                    _rollback_quietly(dbapi)
        finally:
            with contextlib.suppress(sqlite3.Error):
                off.execute("PRAGMA foreign_keys=ON")
        if applied:
            # The other tables of the file look at themselves again, those
            # already in use too: an index a rebuild dropped stayed missing
            # (found re-running the audit on 0.27.0).
            with _db_state_guard:
                for db in list(_users_by_path.get(self._path_str, ())):
                    if db is not self:
                        db._schema_ready = False
                prefix = f"{self.db_path}:"
                for k in [k for k in _initialized_dbs if k.startswith(prefix)]:
                    _initialized_dbs.discard(k)

    async def _init_schema_in_own_transaction(self) -> None:
        deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
        writer, dbapi = await _open_write(self.db_path, deadline)
        _pre_begun.add(id(dbapi))
        try:
            with _guarded(dbapi), writer.connect() as own_conn:
                trans = own_conn.begin()                # takes over the transaction
                try:
                    await self._init_or_migrate_schema(own_conn)
                    _still_open(dbapi, writer.dialect)
                    # In a thread: the first commit of a new file creates its
                    # WAL and fsyncs it and the directory, on the loop 0.17 s
                    # with a 100 ms fsync (the audit of 0.27.0, L10).
                    await _own_thread_to_the_end(_timed_fsync, self._path_str, trans.commit)
                except BaseException:
                    if trans.is_active:
                        trans.rollback()
                    raise
        finally:
            _pre_begun.discard(id(dbapi))
            if _in_transaction(dbapi):            # never taken over, or a COMMIT refused
                _rollback_quietly(dbapi)

    async def _init_or_migrate_schema(self, conn: Connection) -> None:
        """Create-on-first-run or add missing columns on schema drift.

        Order is load-bearing: ALTER TABLE ADD COLUMN must run BEFORE the
        idempotent `metadata.create_all`, because indexes referencing new
        columns would otherwise fail to create.

        After the retrofit, we diff the live schema against the dataclass
        and surface mismatches (type drift, NOT NULL violated by retrofit,
        orphan columns) as warnings — or as `RuntimeError` when
        `strict_schema=True`.
        """
        result = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' "
                 "AND name=:n COLLATE NOCASE"),        # as SQLite looks it up
            {"n": self.table_name},
        )
        table_exists = result.fetchone() is not None

        # Whether the DATABASE is new, which is a different question from
        # whether this TABLE is new — and the distinction decides whether the
        # migration pointer may be leap-frogged below. Read BEFORE create_all,
        # because create_all is what stops it from being empty.
        db_is_empty = not table_exists and conn.execute(text(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' LIMIT 1"
        )).fetchone() is None

        if not table_exists:
            # Fresh table — create_all handles columns and indexes in one shot.
            #
            # It runs over the WHOLE shared MetaData (every table declared on
            # this file), not just this one, and that is deliberate: SQLAlchemy
            # emits CREATE TABLE in foreign-key dependency order, so a child
            # declared before its parent still lands after it. Restricting it to
            # `tables=[self._table]` would create a child whose parent table does
            # not exist yet, and with `foreign_keys=ON` the failure would surface
            # much later, as "no such table" on the first INSERT.
            #
            # `checkfirst` (the default) makes the sibling creations no-ops once
            # they exist, so this stays idempotent.
            self._own_the_declaration()
            _unclash_index_names(conn, self._metadata)
            new = [t for t in self._tables_needed() if conn.exec_driver_sql(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (t.name,)
            ).first() is None]
            listed = _has_old_json_list(conn)
            if not listed and any(_aliases_of(t) for t in new):
                _list_old_json(conn)        # before they are there: they hold no JSON
            elif listed:
                conn.exec_driver_sql(
                    f'DELETE FROM "{_OLD_JSON}" WHERE tbl = ?', [(t.name,) for t in new])
            try:
                # This table and those it refers to, parents first; not every
                # table of the file: a sibling was made from whatever
                # declaration of it was constructed last, a read model without
                # the model's CHECK and UNIQUE (found re-running the audit on
                # 0.27.0). Each table is made at its own first use.
                self._metadata.create_all(conn, tables=self._tables_needed())
            except sa_exc.NoReferencedTableError as e:
                raise sa_exc.NoReferencedTableError(
                    f"{e.args[0] if e.args else e}\n\n"
                    f"esuls: {self.table_name!r} declares a foreign key to a table "
                    f"that has no AsyncDB on {self.db_path}. A FK is resolved "
                    f"against the other AsyncDBs declared for the SAME file, so "
                    f"the module defining the referenced model must be imported "
                    f"before this one is first used — and both must point at "
                    f"{self.db_path}, since SQLite cannot reference across files.",
                    e.table_name,
                ) from e
            if db_is_empty:
                # Fresh DATABASE: the dataclass-driven schema is by definition
                # "at the latest version", so leap-frog `PRAGMA user_version` to
                # the max declared migration. Otherwise the next start would try
                # to re-apply migrations that already match the live schema
                # (typically ALTER ADD COLUMN of a column the dataclass already
                # declared).
                if self.migrations_dir.is_dir():
                    migs = _discover_migrations(self.migrations_dir)
                    if migs:
                        max_version = migs[-1].version
                        conn.execute(
                            text(f"PRAGMA user_version = {int(max_version)}")
                        )
                return

            # A NEW TABLE in an EXISTING database, which must NOT leap-frog.
            # `user_version` is a property of the DATABASE while "is it new?" was
            # asked about one TABLE, so leap-frogging here would burn the pending
            # migrations of every OTHER table in the file — and burn them
            # silently: nothing fails, the migration simply never runs and
            # `user_version` is already past it, so it never runs again either.
            # Adding a table to a live schema is one of the most ordinary things
            # a project does, which is what made this quiet.
            #
            # The pending ones have run already, before this init and in a
            # transaction of their own (`_run_migrations`).
            return

        # Existing table — retrofit missing columns. SQLite's ADD COLUMN
        # cannot enforce NOT NULL retroactively, so all retrofits are
        # NULL-able regardless of `required=True` on the dataclass.
        info = conn.execute(
            text(f'PRAGMA table_info("{self.table_name}")')
        )
        columns = info.fetchall()
        existing = {row[1].lower() for row in columns}
        # Values of a NewType or alias an older esuls wrote as JSON (the audit
        # of 0.27.0, V4). Before the new columns: those hold none. In a
        # thread: the first time it reads the column, the whole of it.
        with _db_state_guard:
            declared = list(self._metadata.tables.values())
        await _own_thread_to_the_end(_settle_old_json, conn, self._table, declared)
        self._settle_json_defaults(conn, {row[1].lower(): row[4] for row in columns})
        retrofit_names: set[str] = set()
        for col in self._table.columns:
            if col.name.lower() in existing:        # as SQLite compares them
                continue
            type_ddl = col.type.compile(dialect=conn.dialect)
            # Not through text(): a default with ":name" in it was a missing
            # parameter, and the table could not be opened (the audit of 0.30.0).
            conn.exec_driver_sql(
                f'ALTER TABLE "{self.table_name}" '
                f'ADD COLUMN "{col.name}" {type_ddl}{self._default_sql(col, conn.dialect)}'
            )
            retrofit_names.add(col.name)
        # Pick up any index declared since the table was created. NOT
        # `metadata.create_all`: with checkfirst it skips an existing table
        # WHOLESALE, indexes included, so a `metadata={"unique": True}` added to
        # a live table was silently never enforced.
        left_out = await self._ensure_indexes(conn)
        if left_out and self.strict_schema:
            raise RuntimeError(
                f"strict_schema=True: UNIQUE on {self.table_name} ({', '.join(left_out)}) "
                f"not enforced: the table holds duplicates. See the error above."
            )

        # Drift detection: surface mismatches the retrofit cannot fix.
        await self._check_schema_drift(conn, retrofit_names, await self._ensure_checks(conn))

    def _ready_on(self, conn: "ConnLike"):
        """`_ensure_schema_initialized(conn)`, as an awaitable that costs
        nothing in the usual case: an esuls transaction on this file, with
        the table ready. A coroutine made and awaited at every write of a
        transaction is a good part of what esuls adds to SQLite there."""
        if (self._schema_ready and conn.__class__ is _TransactionConn
                and conn.path == self._path_str):
            if conn._busy is not None:
                return conn.free()
            if monotonic() - _yielded.t <= _YIELD_EVERY:
                return _DONE
            # A step for the loop every `_YIELD_EVERY`, as `_ensure_engines`
            # gives one: 10,000 save(conn=) held it 185 ms (found re-running
            # the audit on 0.27.0). Nothing else writes meanwhile: the block
            # holds the lock.
            return _a_step(conn)
        return self._ensure_schema_initialized(conn)

    async def _on_conn(self, conn: "ConnLike", fn, long: bool):
        """`fn()` for a `conn=` write: in the writer thread if `long`, as the
        same write without `conn=` runs. Inline, a batch of 50,000 held the
        loop 959 ms, `save_each` of 20,000 5.7 s (found re-running the audit
        on 0.27.0). The transaction holds the lock, so the thread is free."""
        if long and conn.__class__ is _TransactionConn:
            return await conn.off_loop(fn)
        return fn()

    def _check_same_file(self, conn: "ConnLike") -> None:
        """`conn=` must be a connection to this AsyncDB's file. One of another
        file wrote this table, and its schema and migrations, into that file
        (the 0.23.1 audit, B19): SQLite cannot make two files one transaction."""
        if conn.__class__ is _TransactionConn:
            if conn.path == self._path_str:
                return
            path = conn.path
        else:
            database = getattr(getattr(_raw_conn(conn), "engine", None), "url", None)
            database = getattr(database, "database", None)
            if not database or database == ":memory:":
                return
            path = str(Path(database).resolve())
        if path != self._path_str:
            raise ValueError(
                f"conn= is a connection to {path}, and this AsyncDB is on "
                f"{self.db_path}: SQLite cannot write two files in one transaction"
            )

    def _tables_needed(self) -> list:
        """This table and, recursively, those its foreign keys refer to."""
        needed, todo = {}, [self._table]
        while todo:
            table = todo.pop()
            if table.name in needed:
                continue
            needed[table.name] = table
            for col in table.columns:
                for fk in col.foreign_keys:
                    parent = self._metadata.tables.get(fk.target_fullname.rpartition(".")[0])
                    if parent is not None:
                        todo.append(parent)
        return list(needed.values())

    def _own_the_declaration(self) -> None:
        """Make this instance's Table the one the file's MetaData holds.

        Two AsyncDBs declaring one table differently (a model and a slimmer
        read model) replace each other in the shared MetaData, and the table
        was created from whichever came last: the UNIQUE index and the foreign
        key of the other never existed (the 0.23.1 audit, B15). The instance
        creating the table creates its own; `_ensure_indexes` adds the
        indexes of every other declaration at its first use.
        """
        with _db_state_guard:
            current = self._metadata.tables.get(self.table_name)
            if current is not self._table:
                if current is not None:
                    self._metadata.remove(current)
                self._metadata._add_table(self._table.name, self._table.schema, self._table)
                _table_owners[(self._path_str, self.table_name)] = self.schema_class

    def _unique_alone(self, name: str) -> bool:
        col = self._table.c[name]
        if col.unique or col.primary_key:
            return True
        return any(ix.unique and [c.name for c in ix.columns] == [name]
                   for ix in self._table.indexes)

    def _default_sql(self, col: Column, dialect) -> str:
        """` DEFAULT <value>` for a column added to an existing table, or "".

        The rows already there get the dataclass's default, as SQLite does for
        a column added with one: without it they read None where the dataclass
        promised a value, and a filter on that value missed them (the 0.23.1
        audit, B13). Only a constant default: a plain value, or an empty
        container from a factory; a `default_factory` like `utcnow` gives no
        single value for every row.
        """
        f = next((f for f in fields(self.schema_class) if f.name == col.name), None)
        if f is None or self._unique_alone(col.name):
            # A unique column keeps NULL in the rows already there: one
            # default for all of them made its UNIQUE index impossible (found
            # re-running the audit on 0.27.0).
            return ""
        if f.default is not dataclasses.MISSING:
            value = f.default
        elif f.default_factory in (list, dict, set, frozenset, tuple):
            value = f.default_factory()
        else:
            return ""
        if value is None:
            return ""
        processor = col.type.dialect_impl(dialect).bind_processor(dialect)
        literal = _sql_literal(processor(value) if processor else value)
        return f" DEFAULT {literal}" if literal else ""

    def _settle_json_defaults(self, conn: Connection, defaults: "dict[str, str]") -> None:
        """A column esuls up to 0.28 added with its default has the JSON of it in
        the table, `DEFAULT '"EUR"'`: a process of an older version of the
        application, which does not know the column, still wrote it, and it was
        read with its quotes (the audit of 0.30.0)."""
        dbapi = conn.connection.dbapi_connection
        for col in self._table.columns:
            kind, old = col.info.get("esuls_was_json"), defaults.get(col.name.lower())
            if not kind or not old:
                continue
            (value,) = dbapi.execute(f"SELECT {old}").fetchone()
            new = _from_old_json(kind, col.type, conn.dialect)(value)
            literal = _sql_literal(new)
            if new == value or not literal:
                continue
            if kind == "str" and self._default_sql(col, conn.dialect) != f" DEFAULT {literal}":
                continue                # quotes of its own, for all we know
            _change_default(dbapi, self.table_name, col.name, old, literal)

    async def _ensure_checks(self, conn: Connection) -> list[str]:
        """Add the CHECKs declared since the table was made: they were never
        enforced, and nothing said so. Returns what cannot be, for the drift."""
        declared = [c for c in self._table.constraints if isinstance(c, CheckConstraint)]
        if not declared:
            return []
        (ddl,) = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ? COLLATE NOCASE",
            (self.table_name,)).fetchone()
        live = _checks_in(ddl)
        issues = []
        for check in declared:
            sql = str(check.sqltext.compile(
                dialect=conn.dialect, compile_kwargs={"literal_binds": True}))
            tokens = _sql_tokens(sql)
            if tokens in live:
                continue
            others = [" ".join(t) for t in live
                      if t not in [_sql_tokens(str(c.sqltext)) for c in declared]]
            also = f" The table has CHECK ({'), CHECK ('.join(others)}) too." if others else ""
            if sqlite3.sqlite_version_info < (3, 53):
                issues.append(
                    f"table {self.table_name}: CHECK ({sql}) declared but not in the table, so "
                    f"not enforced. SQLite before 3.53 adds it only by rebuilding the table, in "
                    f"a migration.{also}")
                continue
            named = f'CONSTRAINT "{check.name}" ' if check.name else ""
            try:                        # it reads the whole table
                await _own_thread_to_the_end(
                    conn.exec_driver_sql, f'ALTER TABLE "{self.table_name}" ADD {named}CHECK ({sql})')
            except sa_exc.DBAPIError as e:
                if not _in_transaction(conn.connection.dbapi_connection):
                    raise
                issues.append(
                    f"table {self.table_name}: CHECK ({sql}) declared but not enforced: "
                    f"{e.orig}. If rows of the table break it, correct them and restart.{also}")
            else:
                logger.info(f"{self.table_name}: added missing CHECK ({sql}).{also}")
        return issues

    async def _ensure_indexes(self, conn: Connection) -> list[str]:
        """Create every declared index the live table is missing.

        Needed because SQLAlchemy's `create_all(checkfirst=True)` emits NOTHING
        for a table it did not create — indexes included. So adding
        `metadata={"index": True}` (or `"unique": True`) to a dataclass whose
        table already exists used to add the column and silently never enforce
        the constraint. `CREATE [UNIQUE] INDEX IF NOT EXISTS` is the SQLite-
        native way to add one after the fact, and is idempotent.

        A UNIQUE index is pre-checked for existing duplicates: SQLite refuses to
        build it if any exist, and that error would abort schema init — i.e.
        boot — for every caller of a database that has been accumulating
        duplicates precisely BECAUSE the constraint was missing. Deduplicating
        is a decision for a human with the domain in mind, not for a startup
        path, so such an index is skipped and its column reported instead.

        Returns the columns left unenforced (empty when everything is in place).
        """
        # What the table has, by columns and uniqueness: the same index under
        # another name (one made before C9's names, by a migration, by hand)
        # is no reason for a second one.
        present: set = set()
        for row in conn.execute(text(f'PRAGMA index_list("{self.table_name}")')).fetchall():
            if row[4]:
                continue        # partial: it covers some of the rows (the audit of 0.30.0)
            cols = tuple(r[2] for r in conn.execute(
                text(f'PRAGMA index_info("{row[1]}")')).fetchall())
            present.add((cols, bool(row[2])))
        taken = dict(conn.execute(text(
            "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index'"
        )).fetchall())

        skipped: list[str] = []
        # The declared indexes, and the UNIQUE constraints
        # (`__unique_together__`, `__table_constraints__`): made only with a
        # new table, they were never added to an existing one.
        wanted = [(index, [c.name for c in index.columns], bool(index.unique))
                  for index in self._table.indexes]
        for constraint in self._table.constraints:
            if isinstance(constraint, UniqueConstraint) and len(constraint.columns):
                wanted.append((None, [c.name for c in constraint.columns], True))
        for index, cols, unique in wanted:
            if (tuple(cols), unique) in present:
                continue
            name = index.name if index is not None else (
                f"uq_{self.table_name}_" + "_".join(cols))
            if name in taken:
                # Another table's, or this table's on other columns (a column
                # renamed by a migration keeps its index and the index its
                # name): IF NOT EXISTS then made nothing, and said it had
                # (found re-running the audit on 0.27.0).
                base = (_clash_free_name(index, self.table_name) if index is not None
                        else f"uq{len(self.table_name)}_{self.table_name}_" + "_".join(cols))
                name, n = base, 1
                while name in taken:
                    n += 1
                    name = f"{base}_{n}"
                if index is not None:
                    index.name = name
            taken[name] = self.table_name
            quoted = ", ".join(f'"{c}"' for c in cols)

            if unique:
                # NULLs are NOT duplicates: SQL treats them as distinct, so a
                # UNIQUE index permits any number of rows with a NULL in the
                # indexed column(s) — which is the whole reason a nullable
                # column can be unique at all. Excluding them matters in the
                # common case: an optional-but-unique column (a handle, a slug,
                # an external id) is mostly NULL early on, and counting those
                # NULLs as a conflict would refuse an index SQLite builds
                # happily. For a composite index the row is exempt if ANY of its
                # columns is NULL, matching SQLite's own rule.
                not_null = " AND ".join(f'"{c}" IS NOT NULL' for c in cols)
                dupes = await _own_thread_to_the_end(conn.execute, text(
                    f'SELECT COUNT(*) FROM (SELECT 1 FROM "{self.table_name}" '
                    f"WHERE {not_null} GROUP BY {quoted} HAVING COUNT(*) > 1)"
                ))
                if dupes.scalar():
                    skipped.extend(cols)
                    logger.error(
                        f"{self.table_name}: duplicate values in "
                        f"({', '.join(cols)}) — UNIQUE index {name!r} NOT "
                        "created. Deduplicate, then restart to enforce it."
                    )
                    continue

            unique_sql = "UNIQUE " if unique else ""
            # In a thread: it reads the whole table, 221 ms on the loop for
            # 300,000 rows (the audit of 0.27.0, L10).
            await _own_thread_to_the_end(conn.execute, text(
                f'CREATE {unique_sql}INDEX IF NOT EXISTS "{name}" '
                f'ON "{self.table_name}" ({quoted})'
            ))
            logger.info(
                f"{self.table_name}: created missing {unique_sql.lower()}index "
                f"{name!r} on ({', '.join(cols)})"
            )
        return skipped

    async def _check_schema_drift(
        self,
        conn: Connection,
        retrofit_names: set[str],
        issues: "Optional[list[str]]" = None,
    ) -> None:
        """Diff live schema against dataclass and surface issues.

        Three flavours of drift, all reported via the same channel:
          1. Type mismatch — column exists in both, but the declared SQL
             type is not equivalent under SQLite affinity rules to what
             the dataclass would produce (`_types_equivalent` handles the
             common BOOLEAN↔INTEGER, DATETIME↔TEXT, VARCHAR↔TEXT pairs).
          2. Retrofit NOT NULL violation — a `required=True` column had
             to be added via ALTER, which cannot enforce NOT NULL on
             pre-existing rows.
          3. Orphan column — exists in the DB but no longer declared on
             the dataclass.

        Each is `logger.warning` by default; with `strict_schema=True`,
        the first issue is raised as `RuntimeError` to stop the world.
        """
        issues = list(issues or ())

        info = conn.execute(
            text(f'PRAGMA table_info("{self.table_name}")')
        )
        live_by_name = {row[1].lower(): row for row in info.fetchall()}
        declared_by_name = {c.name: c for c in self._table.columns}
        # Dataclass field metadata is the source of truth for `required` —
        # SQLA Column doesn't carry that flag forward, so we look it up here.
        dataclass_field_meta = {
            f.name: f.metadata for f in fields(self.schema_class)
        }

        for name, col in declared_by_name.items():
            declared_ddl = col.type.compile(dialect=conn.dialect)
            live_row = live_by_name.get(name.lower())
            if live_row is None:
                continue  # should not happen post-retrofit
            live_type = (live_row[2] or "")
            live_text = _normalise_sql_type(live_type) == "TEXT"
            if name in retrofit_names and dataclass_field_meta.get(name, {}).get("required", False):
                issues.append(
                    f"column {self.table_name}.{name}: retrofitted via "
                    f"ALTER TABLE ADD COLUMN but declared required=True. "
                    f"SQLite cannot enforce NOT NULL on retrofitted columns; "
                    f"pre-existing rows will have NULL in this column."
                )
            if isinstance(col.type, (_FromJSONText, _EnumDecorator)) and live_text:
                # Made by esuls when it stored this annotation as JSON (up to
                # 0.23 for numbers, 0.28 for the rest), or as text. Compared by
                # number with a CAST, which no index serves; as text 10 < 9.
                col.type.live_text = True
                if isinstance(col.type, _EnumDecorator) and not col.type.numbers:
                    continue
                if isinstance(col.type, _FromJSONText) and isinstance(col.type._impl_type, Boolean):
                    continue        # true or false: no order to keep
                if not col.type.text_column:
                    col.type.text_column = True
                    logger.info(
                        f"column {self.table_name}.{name}: TEXT, made when esuls "
                        f"stored this annotation as JSON; compared as numbers by "
                        f"CAST, which no index serves. Rebuild the column as "
                        f"{declared_ddl} with a migration to use one."
                    )
                continue
            if col.info.get("esuls_was_json") and live_text:
                continue            # TEXT as esuls made it up to 0.28: holds the same
            if (
                isinstance(col.type, _DecimalDecorator) and live_type
                and _normalise_sql_type(live_type) != "TEXT"
                and not _types_equivalent(live_type, declared_ddl)
            ):
                issues.append(
                    f"column {self.table_name}.{name}: Decimal in a {live_type} "
                    f"column. SQLite stores a number there, not the text: past "
                    f"~15 significant digits Decimals come back changed "
                    f"(12345678901234567.89 reads 12345678901234568). Rebuild "
                    f"the column as TEXT with a migration to keep every digit."
                )
                continue
            if live_type and declared_ddl and not _types_equivalent(live_type, declared_ddl):
                issues.append(
                    f"column {self.table_name}.{name}: type drift "
                    f"(DB declared {live_type!r}, schema would declare {declared_ddl!r}). "
                    f"SQLite is dynamically typed so reads may still work, "
                    f"but writes can store values the schema can't decode."
                )

        live_pk = [r[1].lower() for r in sorted(live_by_name.values(), key=lambda r: r[5]) if r[5]]
        declared_pk = [c.name.lower() for c in self._table.primary_key]
        if sorted(live_pk) != sorted(declared_pk):
            issues.append(
                f"table {self.table_name}: primary key ({', '.join(declared_pk)}) declared, "
                f"({', '.join(live_pk) or 'none'}) in the table: save() needs it. SQLite "
                f"changes it only by rebuilding the table, in a migration."
            )

        # Constraints SQLite adds to an existing table only by rebuilding it:
        # declared since, they were never enforced, and nothing said so, not
        # even with strict_schema=True (the 0.23.1 audit, B14).
        rebuild = (
            "SQLite changes it only by rebuilding the table, in a migration "
            "(create the new table, copy, drop, rename: esuls turns foreign "
            "keys off while migrations run)"
        )
        live_fks = {
            (r[3], r[2], r[4], (r[6] or "NO ACTION").upper())
            for r in conn.execute(
                text(f'PRAGMA foreign_key_list("{self.table_name}")')).fetchall()
        }
        declared_fks = set()
        for col in self._table.columns:
            for fk in col.foreign_keys:
                target_table, _, target_col = fk.target_fullname.rpartition(".")
                declared_fks.add(
                    (col.name, target_table, target_col, (fk.ondelete or "NO ACTION").upper())
                )
        for col_name, target_table, target_col, on_delete in sorted(declared_fks - live_fks):
            issues.append(
                f"column {self.table_name}.{col_name}: foreign key to "
                f"{target_table}.{target_col} (ON DELETE {on_delete}) declared but "
                f"not in the table, so not enforced. {rebuild}."
            )
        for col_name, target_table, target_col, on_delete in sorted(live_fks - declared_fks):
            issues.append(
                f"column {self.table_name}.{col_name}: the table has a foreign key "
                f"to {target_table}.{target_col} (ON DELETE {on_delete}) the "
                f"dataclass does not declare. {rebuild}."
            )
        for name, col in declared_by_name.items():
            live_row = live_by_name.get(name.lower())
            if live_row is None or col.primary_key or name in retrofit_names:
                continue
            if live_row[3] and col.info.get("esuls_was_required"):
                logger.warning(
                    f"column {self.table_name}.{name}: declared by an alias that allows None; "
                    f"esuls up to 0.30.0 made it NOT NULL, so None is refused. {rebuild}."
                )
            elif bool(live_row[3]) != (not col.nullable):
                want = "NOT NULL" if not col.nullable else "nullable"
                issues.append(
                    f"column {self.table_name}.{name}: declared {want}, the table "
                    f"has it {'NOT NULL' if live_row[3] else 'nullable'}. {rebuild}."
                )

        known = {name.lower() for name in declared_by_name}
        for name in (row[1] for row in live_by_name.values()):
            if name.lower() not in known:
                issues.append(
                    f"column {self.table_name}.{name}: present in DB but not "
                    f"on {self.schema_class.__name__}. Either drop it via a "
                    f"migration or add the field to the dataclass."
                )

        for msg in issues:
            logger.warning(f"schema drift: {msg}")
        if issues and self.strict_schema:
            raise RuntimeError(
                f"strict_schema=True: {len(issues)} schema drift issue(s) "
                f"on {self.table_name}. See warnings above."
            )

    # ──────────────── lifecycle ────────────────

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

    async def close(self) -> None:
        """Let the file go; the last AsyncDB on it also closes its connections.

        The connections are one per FILE, shared by every AsyncDB on it, so
        closing one instance while another is in use leaves them alone: a
        request doing `async with AsyncDB(...)` must not dispose the writer
        under another instance's transaction or batch (the 0.23.1 audit, A1).
        Instances never closed count as in use until they are garbage
        collected.

        The last one runs PRAGMA optimize + checkpoint, then disposes both
        engines. First it lets the writes in flight end: point writes still
        queued on this loop are committed, a checkpoint under way is waited
        for, and the write lock is taken, so no transaction, batch or other
        event loop is writing; then the fsyncs durable commits are waiting for
        are run. The rest runs in a thread: it fsyncs, and it can wait for
        another process inside SQLite. Closing inside this AsyncDB's own
        write `transaction()` would wait for the block to end, so it fails.

        Idempotent — a second call is a no-op. The `initialized` flag is
        cleared too so the next operation re-runs schema init against fresh
        engines.

        Flips each engine's `_EngineDisposalMarker.disposed` flag BEFORE
        calling `dispose()` so the GC finalizer, when it later fires,
        recognises this as a clean teardown and does NOT emit the
        "engine GC'd without close" `ResourceWarning`.
        """
        key = self._path_str
        state = _db_loop_state()
        with _db_state_guard:
            others = [db for db in _users_by_path.get(key, ()) if db is not self]
        if not others and (
            state["lock_owners"].get(key) is asyncio.current_task() or _transaction_here(key)
        ):
            # The last user, which would wait for the lock. Before anything
            # changes: it took the instance off the file's users, then refused
            # (found re-running the audit on 0.27.0).
            raise RuntimeError(
                f"close() of {key} inside a write transaction() on it, or a task "
                f"it started, would wait for the transaction to end: close after the block"
            )
        self._engines = None
        self._schema_ready = False
        with _db_state_guard:
            _initialized_dbs.discard(self._db_key)
            users = _users_by_path.get(key)
            if users is not None:
                users.discard(self)
                if users:
                    return              # another AsyncDB still uses the file
        await _end_date_checks(key)
        queue = state["queues"].get(key)
        if queue is not None and queue.task is not None:
            await asyncio.wait((queue.task,))
        cp = state["checkpoints"].pop(key, None)
        if cp is not None and cp.task is not None:
            await asyncio.wait((cp.task,))
        lock = self._write_lock_in(state)
        async with lock:
            with _db_state_guard:
                if _users_by_path.get(key):
                    return              # an AsyncDB started using it meanwhile
            rounds = state["fsyncs"].pop(key, None)
            if rounds is not None:
                if rounds.task is not None:
                    await asyncio.wait((rounds.task,))
                rounds.thread.stop()
            sync = _wal_syncs.pop(key, None)
            _forget_the_disk(key)
            lock.turn.drop()
            lock.turn.end()
            lock.thread.stop()          # idle: its jobs run under this lock
            self._drop_loop_read_conn()
            with _db_state_guard:
                pair = _engines_by_path.pop(key, None)
                _wal_files.discard(key)
            if pair is not None and await self._dispose(pair, sync):
                _fsync_failed.pop(key, None)
            elif pair is not None and key in _fsync_failed:
                # A reader of another process: what the failed fsync may have
                # lost is still only in the -wal, and the writes confirmed
                # after reopening went with it (the audit of 0.30.0).
                logger.error(
                    f"{key} closed after an fsync failed, but another process reads it "
                    f"and its -wal could not be emptied: no write will be confirmed as "
                    f"durable until a close() that can"
                )
            lock.turn.close()
            with _db_state_guard:
                for mark in [m for m in _dates_checked if m[0] == key]:
                    _dates_checked.discard(mark)
        if not lock.locked() and not lock.waiting:
            # Nothing of this loop for the file is left to keep.
            state["locks"].pop(key, None)
            state["queues"].pop(key, None)
        init_lock = state["init_locks"].get(key)
        if init_lock is not None and not init_lock.locked():
            state["init_locks"].pop(key, None)
        _sweep_files()

    async def _dispose(self, pair: "tuple[Engine, Engine]", sync: "Optional[_WalSync]") -> bool:
        """Whether the WAL was emptied into the file."""
        writer, reader = pair
        # Mark disposed BEFORE the actual dispose so a finalizer racing
        # against close() (rare but possible if GC kicks in mid-method)
        # sees the flag set and skips the warning.
        for engine in (writer, reader):
            marker = _engine_markers.get(engine)
            if marker is not None:
                marker.disposed = True

        wal_of = self._path_str
        here = asyncio.get_running_loop()

        def _teardown() -> bool:
            if sync is not None and sync.running():
                sync.thread.join()      # it has the -wal open
            _let_go_in_other_loops(wal_of, here)
            _drop_wal_fd(wal_of)
            for engine in (reader, writer):
                try:
                    engine.dispose()
                except Exception:
                    pass
            # The checkpoint runs LAST, on a connection of its own, because
            # `wal_checkpoint(TRUNCATE)` needs every other connection to the
            # file closed — and both pools were still holding theirs. It has
            # been failing this whole time, logging "database table is locked"
            # at DEBUG (i.e. nowhere) and leaving the -wal file to carry across
            # restarts instead of folding back into the database. Cheap to do
            # right, invisible when wrong.
            #
            # PRAGMA optimize runs there too, in autocommit: on the writer it
            # ran inside a BEGIN IMMEDIATE that was then rolled back, and the
            # statistics it computed never reached the file (the 0.23.1
            # audit, C10). A fresh connection has run no queries, hence
            # 0x10002: look at every table. `mode=rw`: a file deleted
            # meanwhile is not created again, empty.
            uri = "file:" + urllib.parse.quote(self._path_str) + "?mode=rw"
            try:
                # A reader keeps the WAL from being emptied: a stream() left open
                # made close() wait 5 s for nothing. It matters after an fsync
                # failed (`_fsync_failed`).
                raw = sqlite3.connect(uri, uri=True, timeout=5.0 if wal_of in _fsync_failed else 1.0)
            except sqlite3.Error as e:
                logger.debug(f"close(): {self.db_path} not reopened: {e}")
                return not os.path.exists(self._path_str)       # deleted: nothing left in it
            try:
                try:
                    # Not a checkpoint of its own after committing the
                    # statistics: beside other processes' commits it can meet
                    # the WAL-reset bug. The next line's takes the write lock.
                    raw.execute("PRAGMA wal_autocheckpoint=0")
                    raw.execute("PRAGMA analysis_limit=400")
                    raw.execute("PRAGMA optimize=0x10002")
                except sqlite3.Error as e:
                    logger.debug(f"close(): PRAGMA optimize skipped: {e}")
                return raw.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
            except sqlite3.Error as e:
                logger.debug(f"close(): wal_checkpoint skipped: {e}")
                return False
            finally:
                raw.close()

        try:
            fut = asyncio.ensure_future(asyncio.to_thread(_teardown))
            if await _wait_out(fut):
                raise asyncio.CancelledError()
            return fut.result()
        except RuntimeError:
            return _teardown()          # interpreter exiting (atexit): no new threads

    async def checkpoint(self, mode: str = "PASSIVE") -> tuple[int, int, int]:
        """Run `PRAGMA wal_checkpoint(<mode>)`. Returns (busy, log, checkpointed).

        It queues for the file's write lock like a write, for up to 30 s, and
        writers wait while it runs. Beside them, a commit at the wrong instant
        lost committed rows on SQLite up to 3.51.2 (see `_CHECKPOINT_FRAMES`);
        and one asked for while the background checkpoint ran did nothing
        (busy=1). Inside a `transaction()` of its own the lock is already held.

        On a connection of its own, as SQLite refuses a checkpoint inside a
        write transaction ("database table is locked"): PASSIVE runs beside an
        empty one on the writer. The other modes take SQLite's write lock by
        themselves, before they look at the WAL, so there only this process's
        writers are kept out here.
        """
        if mode not in ("PASSIVE", "FULL", "RESTART", "TRUNCATE"):
            raise ValueError(f"Invalid checkpoint mode: {mode!r}")
        await self._ensure_engines()          # crea il file se non c'è ancora

        def _run() -> tuple[int, int, int]:
            raw = sqlite3.connect(self._path_str, timeout=30.0)
            try:
                row = raw.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
                return tuple(row) if row else (0, 0, 0)
            finally:
                raw.close()

        state = _db_loop_state()
        key = self._path_str
        if _inside_its_own_transaction(state, key):
            return await _own_thread_to_the_end(_run)
        deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
        async with self._write_lock_in(state):
            if mode != "PASSIVE":
                return await _own_thread_to_the_end(_run)
            _, dbapi = await _open_write(self.db_path, deadline)
            try:
                return await _own_thread_to_the_end(_run)
            finally:
                _rollback_quietly(dbapi)

    async def list_migrations(self) -> List[Dict[str, Any]]:
        """List all migrations next to this db with their applied status.

        Returns a list of dicts: ``{version, description, source, applied}``.
        Because the AsyncDB constructor (well, first-use of any method)
        applies any pending migrations automatically, in normal usage
        every entry comes back ``applied=True``. The method is most
        useful right after writing a new migration to verify it was
        picked up — or in a health-check endpoint that wants to log
        which schema version is live.

        For pre-apply discovery (e.g. CI dry-runs), call the
        module-level `discover_migrations(path)` instead.
        """
        if not self.migrations_dir.is_dir():
            return []
        migs = _discover_migrations(self.migrations_dir)
        if not migs:
            return []
        # A read: on the reader, so it neither takes nor waits for the write lock.
        _, reader = await self._ensure_engines()
        with reader.connect() as conn:
            current = (conn.execute(text("PRAGMA user_version"))).scalar() or 0
        return [
            {
                "version": m.version,
                "description": m.description,
                "source": m.source.name,
                "applied": m.version <= current,
            }
            for m in migs
        ]

    @contextlib.asynccontextmanager
    async def _write_transaction(self, deadline: float, thread: _WriterThread):
        """A `_TransactionConn` in a write transaction; the caller holds the lock.

        The lock is waited for on the loop (`_open_write`). The transaction
        commits on a clean exit and rolls back on an exception, through
        SQLAlchemy if the caller made it take part. A durable COMMIT runs in a
        thread, so a wait for the disk leaves the loop; on a WAL file the
        commit's own fsync is shared, and waited for by `transaction()` once
        the lock is released.
        """
        writer, dbapi = await _open_write(self.db_path, deadline)
        conn = _TransactionConn(writer, dbapi, self._path_str, thread)
        changes = dbapi.total_changes

        def _commit() -> None:
            try:
                # SQLite may have rolled the transaction back by itself (a
                # full disk): a COMMIT would succeed on nothing, after what
                # the block ran since was committed statement by statement.
                if conn._lost:
                    raise sqlite3.OperationalError(_LOST)
                if conn._sa is None:
                    if not dbapi.in_transaction:
                        raise sqlite3.OperationalError(_LOST)
                    dbapi.commit()
                elif conn._trans.is_active:     # else the caller ended it
                    if not dbapi.in_transaction:
                        raise sqlite3.OperationalError(_LOST)
                    conn._trans.commit()
            except sqlite3.Error as e:
                raise _wrap_db_error(e, "COMMIT", None, writer.dialect) from e

        try:
            try:
                yield conn
                # Over for the tasks it started: during a durable COMMIT, in a
                # thread, they made a first use on its connection (found
                # re-running the audit on 0.27.0). Not for what one of them has
                # under way in the thread.
                conn.done = True
                if conn._busy is not None:
                    await conn.free()
                if conn._results:
                    conn.buffer_results()
                conn._dbapi = None
                # A long one in the thread too, even without fsync: the COMMIT
                # writes its pages to the WAL, 60 ms for 50,000 rows on the
                # loop (found re-running the audit on 0.27.0).
                key = self._path_str
                if (_is_durable(writer) or _changes(dbapi) - changes > _INLINE_LIMIT
                        or _commits_off_loop(key)):
                    await thread.run(functools.partial(_timed, key, _commit))
                else:
                    t0 = monotonic()
                    _commit()
                    _note_write_time(key, monotonic() - t0)
            except BaseException:
                conn.done = True
                if conn._busy is not None:
                    await _wait_out(conn._busy)
                conn._dbapi = None
                conn.buffer_results()
                if conn._sa is not None and conn._trans.is_active:
                    conn._trans.rollback()
                # Without SQLAlchemy; and after a COMMIT that SQLite refused (a
                # deferred foreign key), which leaves the transaction open while
                # SQLAlchemy considers it over: every later write on the file
                # failed (the 0.23.1 audit, B5).
                _rollback_quietly(dbapi)
                raise
            _after_commit(self.db_path, dbapi)
            for call in conn.on_commit:
                call()
        finally:
            conn.done = True
            if conn._sa is not None:
                _in_our_transaction.discard(id(dbapi))
                conn._sa.close()

    @contextlib.asynccontextmanager
    async def transaction(self, read_only: bool = False):
        """Yield a connection whose `execute()` you still `await`.

        - Writer (`read_only=False`): commits on a clean exit, rolls back on
          an exception. A block made of `save`, `update_fields` and `delete`
          with `conn=` is the fastest: see `_TransactionConn`.
        - Reader (`read_only=True`): a connection of the read pool, beside the
          writers. The block reads one snapshot: what was committed when it
          first read, however long it lasts. A write in it fails ("attempt to
          write a readonly database").

        Use `await conn.execute(text("...raw SQL..."))` for raw queries; SQLA
        2.0 requires textual SQL to be wrapped in `text()`.

        Concurrency contract for writes: the write transaction HOLDS the
        per-loop write lock for the whole block. It has to, and the version
        that did not was actively dangerous. The reasoning that excused it —
        "the writer engine is a StaticPool of size 1, so writers queue at the
        pool" — is wrong about StaticPool: it does not queue, it hands the SAME
        connection to every caller. Two requests whose transactions overlapped
        therefore shared one connection and one transaction, so the second one's
        `BEGIN` raised "cannot start a transaction within a transaction", and
        when the timing let both in, a rollback in one erased writes the other
        had already been told were committed. Measured on a signup endpoint:
        36 callers got a success response, 30 rows existed. Holding the lock
        makes concurrent transactions queue instead — which is what the callers
        that had noticed were already doing by hand with their own mutex.

        The lock is per PROCESS (per loop, per db path). Across processes the
        arbiter is SQLite's own file lock, queued for (`_Turn`) and waited for
        on the event loop (`_begin_immediate`) so a worker blocked by another process keeps
        serving everything else. Under `synchronous="FULL"` the block returns
        once its COMMIT is on disk; that fsync is shared with the transactions
        that committed meanwhile, and runs after the lock is released.

        Multi-table atomic writes: to mix several AsyncDB instances inside
        one transaction (e.g. saving a Company row and an AccrediaCache
        row in a single commit), use the `conn=` kwarg on the write
        methods:

            async with DB_COMPANY.transaction() as conn:
                await DB_COMPANY.save(company,        conn=conn)
                await DB_CACHE.save(cache_row,        conn=conn)
            # both writes commit together; either both apply or neither.

        All AsyncDBs in the call chain must point at the SAME .db file —
        SQLite cannot make writes across separate files atomic. When
        `conn=` is passed, the inner method skips its own write-lock
        acquisition and `writer.begin()` (the caller already holds those),
        and `max_retries` is ignored (a transient failure mid-transaction
        is the caller's to retry, not ours).
        """
        writer, reader = await self._ensure_engines()
        try:
            if read_only:
                # Readers never conflict under WAL: no lock. A write fails:
                # accepted and thrown away at the end of the block, it looked
                # like it had worked (the 0.23.1 audit, C4).
                with reader.connect() as conn:
                    dbapi = conn.connection.dbapi_connection
                    dbapi.execute("PRAGMA query_only=1")
                    try:
                        block = _ReadConn(conn, self._path_str)
                        try:
                            yield block
                        finally:
                            block.done = True
                            if block._busy is not None:
                                await _wait_out(block._busy)
                    finally:
                        with contextlib.suppress(sqlite3.Error):
                            dbapi.execute("PRAGMA query_only=0")
            else:
                state = _db_loop_state()
                key = self._path_str
                lock = self._write_lock_in(state)
                if lock.locked():
                    _refuse_to_wait_for_itself(state, key, "transaction()")
                # From the call: ten transactions queued here behind another
                # process's lock each waited the whole 30 s after the one
                # before, the tenth 300 s (the 0.23.1 audit, C3).
                deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
                await lock.acquire()
                try:
                    state["lock_owners"][key] = asyncio.current_task()
                    try:
                        async with self._write_transaction(deadline, lock.thread) as conn:
                            token = _open_transaction.set(conn)
                            try:
                                yield conn
                            finally:
                                try:
                                    _open_transaction.reset(token)
                                except ValueError:      # left in another context
                                    pass
                        ticket = _ticket_after_commit(self.db_path, conn._writer)
                    finally:
                        state["lock_owners"].pop(key, None)
                finally:
                    lock.release()
                # Committed and the lock released: the next transaction runs
                # while this one's fsync does.
                await _until_durable(ticket)
        except Exception as e:
            if _db_closed(e):
                self._forget_engines()
            raise

    # ──────────────── validation helpers ────────────────

    def col(self, name: str) -> ColumnElement:
        """The SQL column, for the write the database must compute ITSELF.

            taken = DB_COURSE.col("taken")
            claimed = await DB_COURSE.update_many(
                {"taken": taken + 1},                    # SET taken = taken + 1
                id=course_id, taken__lt=DB_COURSE.col("capacity"),
            )

        Read-modify-write in Python — read the row, add one, write it back — is
        the single most common way to lose data on this layer, and concurrency
        does not have to mean processes: 200 coroutines each reading the same
        counter before any of them writes lands 200 increments as one. Measured
        on a real endpoint: 200 concurrent claims on a 30-seat course produced 91
        rows through the read-then-write path, and exactly 30 through this one.

        Naming a column also lets a filter compare two columns
        (`taken__lt=self.col("capacity")`), which is what turns "check the
        capacity, then insert" into a single statement with no window in it.

        Raises `ValueError` for a name the schema doesn't declare.
        """
        column = self._table.c[self._validate_column(name)]
        if type(column.type) in (Integer, Float):
            return type_coerce(column, _NumberColumn(column.type))
        if (isinstance(column.type, _FromJSONText)
                and not isinstance(column.type._impl_type, Boolean)):
            # A NewType or alias over a number: as a plain one (the audit of
            # 0.30.0). In a TEXT column of an older table, by CAST.
            kind = column.type._impl_type
            return type_coerce(
                sa_cast(column, kind) if column.type.text_column else column, _NumberColumn(kind))
        return column

    def _split_key(self, key: str) -> "tuple[str, str]":
        """A filter key as (column, operator). A column may have "__" in its
        name (`a__b`): `a__b=1` and `a__b__gt=1` filter on it, where they
        took `a` for the column (the 0.23.1 audit, C12)."""
        if key in self._valid_columns:
            return key, "eq"
        name, sep, op = key.rpartition("__")
        if sep and op in self.OPERATOR_MAP and name in self._valid_columns:
            return name, op
        name, _, op = key.partition("__")
        return name, op or "eq"

    def _pk_column(self) -> Column:
        """The primary key, whatever its name: one declared `primary_key` and not
        named `id` made every save fail on `ON CONFLICT (id)` (the 0.23.1
        audit, C12)."""
        pk = list(self._table.primary_key.columns)
        if len(pk) != 1:
            raise ValueError(
                f"{self.schema_class.__name__}: by-key operations need a single "
                f"primary key column; this table has {[c.name for c in pk]}"
            )
        return pk[0]

    def _columns_first(self, into: dict, max_retries, conn):
        """Move into `into` the keywords that name a column of the schema
        rather than the method's own parameter; returns the connection."""
        if not self._keyword_columns:
            return conn
        if max_retries is not _UNSET and "max_retries" in self._valid_columns:
            into["max_retries"] = max_retries
        if conn is not None and "conn" in self._valid_columns and not _is_connection(conn):
            into["conn"] = conn
            return None
        return conn

    def _check_enums(self, values: dict) -> None:
        if not self._enum_columns:
            return
        for name, coerce in self._enum_columns.items():
            v = values.get(name)
            if v is not None and not _is_clause(v):
                values[name] = coerce(v)

    def _validate_column(self, name: str) -> str:
        if name not in self._valid_columns:
            raise ValueError(
                f"Unknown column {name!r} on {self.schema_class.__name__}. "
                f"Valid columns: {sorted(self._valid_columns)}"
            )
        return name

    def _resolve_conflict_target(
        self,
        on_conflict: Optional[Union[str, Tuple[str, ...], List[str]]],
    ) -> tuple[str, ...]:
        """Validate and normalise `on_conflict` to a tuple of column names.

        Three accepted shapes:
          1. `None` → defaults to the primary key (`"id"`).
          2. A single column name (str) → must be declared
             `primary_key=True` or `unique=True`.
          3. A tuple/list of column names → either every column is
             individually unique/PK (rare but legal), OR the set of
             column names matches a declared `__unique_together__` entry
             (order-insensitive).
        """
        if on_conflict is None:
            target = self._pk_target
            if target is None:
                target = self._pk_target = (self._pk_column().name,)
            return target
        if isinstance(on_conflict, str):
            targets = (on_conflict,)
        else:
            targets = tuple(on_conflict)

        # Composite target: prefer matching a declared __unique_together__
        # (order-insensitive via frozenset). Otherwise fall back to "every
        # column is individually unique" — rare but harmless.
        if len(targets) > 1:
            if frozenset(targets) in self._composite_conflict_targets:
                return targets
            unknown = [c for c in targets if c not in self._conflict_targets]
            if unknown:
                composites = sorted(
                    tuple(sorted(s)) for s in self._composite_conflict_targets
                )
                raise ValueError(
                    f"on_conflict={on_conflict!r}: composite target not "
                    f"declared on {self.schema_class.__name__}. Add "
                    f"`__unique_together__ = [{tuple(targets)!r}]` to the schema, "
                    f"or use columns that are individually primary_key=True / "
                    f"unique=True. Available composite targets: {composites}. "
                    f"Individually-eligible columns: {sorted(self._conflict_targets)}."
                )
            return targets

        # Single target: must be individually unique/PK.
        unknown = [c for c in targets if c not in self._conflict_targets]
        if unknown:
            raise ValueError(
                f"on_conflict={on_conflict!r}: column(s) {unknown} are not "
                f"declared primary_key=True or unique=True on "
                f"{self.schema_class.__name__}. "
                f"Available conflict targets: {sorted(self._conflict_targets)}"
            )
        return targets

    def _item_to_row(self, item: SchemaType, *, null_id: bool = False) -> dict:
        """Build the SQLA values dict for an upsert.

        - `id` semantics depend on the PK column type:
            * Integer PK + id=None → pop the key so SQLite assigns rowid
              (autoincrement). Falsy non-None values (e.g. 0) are preserved.
            * String PK + id=None → auto-generate a UUID. Falsy non-None
              values (e.g. "") are preserved.
        - `created_at` / `updated_at` are only injected if the schema
          declares them (composition: IdModel has no timestamps,
          TimestampedModel does).
        - All other fields pass through unchanged — TypeDecorators handle
          the actual roundtripping.
        """
        data = asdict(item)
        if data.get("id") is None and "id" in data:
            id_col = self._table.c.get("id")
            if id_col is not None and not id_col.primary_key:
                pass                    # a field like another: None
            elif id_col is not None and _is_integer_type(id_col.type):
                # Let SQLite assign rowid: a NULL does it as well as no value.
                # A batch keeps the NULL: executemany binds every row with
                # the columns of the first, and a new row first made the ids
                # of the next ones vanish — existing rows saved again as new
                # copies (the 0.23.1 audit, B2).
                if not null_id:
                    data.pop("id")
            else:
                data["id"] = str(uuid.uuid4())
        if self._enum_columns:
            for name, coerce in self._enum_columns.items():
                if data.get(name) is not None:
                    data[name] = coerce(data[name])
        now = utcnow()
        if self._stamps_created and data.get("created_at") is None:
            data["created_at"] = now
        if self._stamps_updated:
            data["updated_at"] = now
        return data

    @staticmethod
    def _apply_op(
        lhs: ColumnElement, op: str, value: Any, *, _key_for_error: str = "",
    ) -> ColumnElement:
        """Compile a single `lhs <op> value` SQLA expression.

        Shared between WHERE (`_build_filter_clause`) and HAVING
        (`aggregate(having=...)`) so both surfaces support exactly the
        same operator set. The `_key_for_error` argument is used purely
        for error messages on `__between` mis-shapes.
        """
        if type(value) is bool and op in ("gt", "lt", "gte", "lte"):
            value = literal(value, type_=lhs.type)      # SQLAlchemy refuses `< True`
        if op == "gt":
            return lhs > value
        if op == "lt":
            return lhs < value
        if op == "gte":
            return lhs >= value
        if op == "lte":
            return lhs <= value
        if op == "neq":
            return lhs != value
        if op == "like":
            return lhs.like(value)
        if op in ("in", "not_in"):
            if not _is_clause(value) and not isinstance(value, (str, bytes)):
                value = list(value)
                # SQLite takes at most 32,766 parameters: 40,000 ids failed
                # with "too many SQL variables" (the 0.23.1 audit, C12). Past
                # _MANY_IN they go as one JSON array, read by json_each.
                if len(value) > _MANY_IN:
                    many = _many_values(lhs, value)
                    if many is not None:
                        value = many
                elif (_is_number_type(lhs.type) or isinstance(lhs.type, _FromJSONText)
                      and not isinstance(lhs.type._impl_type, Boolean)
                      ) and not any(map(_is_clause, value)):
                    # SQLAlchemy gives them the type of the first: [True, 5]
                    # was refused, [2.0, 2**53 + 1] lost the second (the audit
                    # of 0.30.0).
                    value = bindparam(None, [
                        (int(v) if v == v.to_integral_value() else float(v))
                        if isinstance(v, Decimal) and v.is_finite() else v for v in value
                    ], type_=lhs.type, expanding=True, unique=True)
            return lhs.in_(value) if op == "in" else lhs.not_in(value)
        if op == "is_null":
            # is_null=True → IS NULL; is_null=False → IS NOT NULL.
            return lhs.is_(None) if value else lhs.is_not(None)
        if op == "not_null":
            return lhs.is_not(None) if value else lhs.is_(None)
        if op == "between":
            try:
                lo, hi = value
            except (TypeError, ValueError) as e:
                key_msg = f"{_key_for_error}: " if _key_for_error else ""
                raise ValueError(
                    f"{key_msg}__between requires a 2-element sequence "
                    f"(lo, hi); got {value!r}"
                ) from e
            return lhs.between(lo, hi)
        # eq (default)
        return lhs == value

    def _build_filter_clause(self, filters: Dict[str, Any]) -> list:
        """Translate `key__op=value` kwargs into SQLA boolean expressions.

        Supported suffixes:
          eq (default), neq, gt, gte, lt, lte, like, in, not_in,
          is_null=bool, not_null=bool, between=(lo, hi).

        `__in` and `__not_in` accept any iterable; an empty iterable
        compiles to a SQLA expression that always evaluates false
        (`col IN ()` semantics).
        """
        clauses = []
        for key, value in filters.items():
            name, op = self._split_key(key)
            col = self._table.c[self._validate_column(name)]
            if op not in self.OPERATOR_MAP:
                raise ValueError(
                    f"filter key {key!r}: unknown operator {op!r}; "
                    f"valid: {sorted(self.OPERATOR_MAP)}"
                )
            clauses.append(self._apply_op(col, op, value, _key_for_error=key))
        return clauses

    def _build_upsert(self, conflict_target: tuple[str, ...]):
        """Build the `INSERT ... ON CONFLICT(...) DO UPDATE SET ...` statement.

        `created_at` is excluded from the UPDATE branch so the original
        row's creation timestamp survives upserts, and so is the primary key:
        on another conflict target (`on_conflict="email"`) the new item's id
        replaced the row's, leaving behind whatever referred to it, and an
        integer id moved on at every upsert (the 0.23.1 audit, B1). On the
        primary key itself the two are equal anyway.
        """
        stmt = sqlite_insert(self._table)
        update_cols = {
            c.name: stmt.excluded[c.name]
            for c in self._table.columns
            if c.name != "created_at" and not c.primary_key
        }
        if not update_cols:
            # Nothing but the key (and created_at): the row stays as it is.
            # DO UPDATE wants something to set, and every save failed (the
            # audit of 0.30.0); DO NOTHING would say no row was written.
            key = next(iter(self._table.primary_key.columns))
            update_cols = {key.name: key}
        return stmt.on_conflict_do_update(
            index_elements=list(conflict_target),
            set_=update_cols,
        )

    async def _execute_with_retry(self, action, *, max_retries: int = 3,
                                  in_thread: bool = False):
        """Run `action` (a SYNCHRONOUS no-arg callable) with BUSY/stale retries.

        Exponential backoff on BUSY/LOCKED; stale-connection errors drop the
        engine cache so the next attempt builds a fresh pair. The action runs
        inline — the sleep between attempts is the only await, which is exactly
        what it should be: the loop is released while WAITING, not while working.
        """
        last_error = None
        for attempt in range(max_retries):
            try:
                # A batch is the one write whose size the caller chooses, so it
                # is the one that can hold the loop for as long as the list is
                # long. It runs in a thread — safely, because the caller holds
                # the write lock, so no other writer can reach the connection.
                result = await asyncio.to_thread(action) if in_thread else action()
                # The action is normally synchronous now, but an async one still
                # works: callers outside this module (and the tests that pin the
                # retry policy) predate the change.
                if inspect.isawaitable(result):
                    result = await result
                return result
            except Exception as e:
                last_error = e
                if attempt < max_retries - 1:
                    if _is_sqlite_busy(e):
                        # Exponential backoff with jitter (×0.5..×1.5).
                        # The randomisation desynchronises concurrent
                        # retries — otherwise N tasks hitting BUSY at the
                        # same instant would all retry together and pile
                        # right back on the lock.
                        wait_time = (
                            0.2 * (2 ** attempt) * random.uniform(0.5, 1.5)
                        )
                        logger.debug(
                            f"DB busy/locked, retry {attempt + 1}/{max_retries} "
                            f"in {wait_time}s"
                        )
                        await asyncio.sleep(wait_time)
                        continue
                    if _db_closed(e):
                        self._forget_engines()
                        logger.debug(
                            f"Stale connection, reconnecting "
                            f"(retry {attempt + 1}/{max_retries})"
                        )
                        continue
                raise
        raise last_error  # pragma: no cover — loop always raises on last attempt

    async def _locked_write(self, fn, *, max_retries: int = 3, in_thread: bool = False):
        """Run `fn(conn)` in a write transaction of its own, holding the write lock.

        The path for writes that go through SQLAlchemy (batches, `update_many`,
        `delete_many`). The lock is waited for on the loop; `fn` then runs
        inside `writer.begin()`, which takes over the open transaction, inline
        or — when it can scan (`in_thread`) or its COMMIT waits for the disk —
        in a thread that keeps the lock until it is done.

        The 30 s wait for another process is a deadline for the whole call,
        retries included, not a budget per attempt.
        """
        state = _db_loop_state()
        lock = self._write_lock_in(state)
        if lock.locked():
            _refuse_to_wait_for_itself(state, self._path_str, "a write")
        deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
        used: list = []

        async def _attempt():
            writer, dbapi = await _open_write(self.db_path, deadline)
            _pre_begun.add(id(dbapi))

            def _run():
                with _guarded(dbapi), writer.connect() as conn:
                    trans = conn.begin()        # takes over the transaction
                    try:
                        result = fn(conn)
                        _still_open(dbapi, writer.dialect)
                        _timed(self._path_str, trans.commit)
                    except BaseException:
                        if trans.is_active:
                            trans.rollback()
                        raise
                    return result

            try:
                if in_thread or _is_durable(writer) or _commits_off_loop(self._path_str):
                    result = await lock.thread.run(_run)
                else:
                    result = _run()
                _after_commit(self.db_path, dbapi)
                used.append(writer)
                return result
            finally:
                _pre_begun.discard(id(dbapi))
                if _in_transaction(dbapi):        # never taken over, or a COMMIT refused
                    _rollback_quietly(dbapi)

        await lock.acquire()
        try:
            result = await self._execute_with_retry(_attempt, max_retries=max_retries)
            ticket = _ticket_after_commit(self.db_path, used[-1])
        finally:
            lock.release()
        await _until_durable(ticket)
        return result

    def _moves(self) -> _Moves:
        if self._last_moves.stale:
            self._last_moves = _moves(self._shared_read_dbapi(_get_engines(self.db_path)[1]),
                                      self._path_str, self.table_name)
        return self._last_moves

    def _is_long_delete(self, record_id, conn: "Optional[ConnLike]" = None) -> bool:
        """Whether this row takes many others with it."""
        moves = self._moves()
        if not moves.deleting:
            return False
        if conn is None:
            dbapi = self._shared_read_dbapi(_get_engines(self.db_path)[1])
        else:                           # which sees what the block has written
            dbapi = getattr(conn, "_dbapi", None) or _raw_conn(conn).connection.dbapi_connection
        key = self._fast_delete(self._writer_dialect()).bind({_PK_BIND: record_id})
        return moves.by_delete(dbapi, key)

    def _is_long_update(self, values) -> bool:
        """Whether changing these columns may change many rows of other tables."""
        columns = self._moves().columns
        if not columns:
            return False
        names = {v.lower() for v in values}
        return bool(names & columns) or "" in columns and self._pk_column().name.lower() in names

    async def _point_write(self, stmt: _FastStmt, params: tuple, long: bool = False) -> int:
        """Execute one point write and return its rowcount.

        With the writer free it runs at once, inline (`_try_inline_write`).
        Otherwise — another process holds the file, a transaction or batch
        holds the lock, a group is being committed, or the COMMIT is durable —
        it joins the file's queue, and the queue commits it together with
        whatever else arrived meanwhile (`_drain_writes`). So does a `long`
        one, whose group runs in the writer thread.
        """
        state = _db_loop_state()
        key = self._path_str
        lock = self._write_lock_in(state)
        queue = state["queues"].get(key)
        if queue is None:
            queue = state["queues"][key] = _WriteQueue()
            lock.pending = queue.pending
        if queue.task is None and not queue.pending and not lock.locked() and not long:
            result = _try_inline_write(self.db_path, lock, stmt, params)
            if result is not _NOT_NOW:
                return result
        elif lock.locked():
            _refuse_to_wait_for_itself(state, key, "a write")
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        queue.pending.append((stmt, params, fut, loop.time() + _WRITE_LOCK_TIMEOUT, long))
        if queue.task is None or queue.task.done():
            queue.task = _started(loop, _drain_writes(queue, self.db_path, lock))
        return await fut

    def _run_on(self, conn: "ConnLike", stmt_for, values: Dict[str, Any]) -> int:
        """A point write on the caller's connection; returns its rowcount.

        `stmt_for(dialect)` gives the `_FastStmt`. In a `transaction()` that
        SQLAlchemy has no part in, it runs on the sqlite3 connection itself,
        and its errors are the ones SQLAlchemy would have raised.
        """
        ours = isinstance(conn, _TransactionConn)
        dbapi = conn._dbapi if ours else None
        if dbapi is None:
            raw = _raw_conn(conn)
            stmt = stmt_for(raw.dialect)
            params = stmt.bind(values)
            dbapi = raw.connection.dbapi_connection
            was_open = _in_transaction(dbapi)
            try:
                return raw.exec_driver_sql(stmt.sql, params).rowcount
            except sa_exc.DBAPIError:
                if ours and was_open and not _in_transaction(dbapi):
                    conn._lost = True
                raise
        stmt = stmt_for(conn._writer.dialect)
        params = stmt.bind(values)
        try:
            return dbapi.execute(stmt.sql, params).rowcount
        except Exception as e:
            conn._lost = not _in_transaction(dbapi)
            if conn._lost:
                conn._dbapi = None
            raise _wrap_db_error(e, stmt.sql, params, stmt.dialect) from e

    def _writer_dialect(self):
        return (self._engines or _get_engines(self.db_path))[0].dialect

    def _fast_read(self, key: tuple, build, dialect) -> _FastRead:
        """The compiled SELECT for `key`, compiling it on first use."""
        query = self._fast_cache.get(key)
        if query is None:
            query = _FastRead(build(), dialect)
            if len(self._fast_cache) >= 256:     # shapes are few; never unbounded
                self._fast_cache.clear()
            self._fast_cache[key] = query
        return query

    def _shared_read_dbapi(self, reader: Engine):
        """The sqlite3 connection of this loop's shared reader, without the
        per-loop registry and SQLAlchemy's properties at every read."""
        loop = asyncio.get_running_loop()
        hot = self._hot_read
        if (hot is not None and hot[0]() is loop and not hot[1].closed
                and hot[1].engine is reader):
            return hot[2]
        conn = self._loop_read_conn(reader)
        dbapi = conn.connection.dbapi_connection
        # The loop by a weak reference: an ended loop must go (B10).
        self._hot_read = (weakref.ref(loop), conn, dbapi)
        return dbapi

    def _fast_read_rows(self, reader: Engine, query: _FastRead, values: Dict[str, Any],
                        conn: Optional[Connection] = None, make=None):
        """Run a compiled read: on `conn`, from a thread, or on this loop's
        shared read connection.

        Inline, like every bounded read (`_read`): no await inside, so nothing
        can interleave on the connection. A failure retires the connection,
        as `_read` does.
        """
        if conn is None and not self._schema_ready:
            conn = self._pending_tx()
        if conn is not None:
            dbapi = conn.connection.dbapi_connection
            return query.rows(dbapi, values) if make is None else query.objects(dbapi, values, make)
        dbapi = self._shared_read_dbapi(reader)
        try:
            return query.rows(dbapi, values) if make is None else query.objects(dbapi, values, make)
        except sa_exc.SQLAlchemyError:
            self._drop_loop_read_conn()
            raise

    def _find_spec(self, filters: Dict[str, Any], order_by, limit, offset):
        """`find()`'s arguments in the shape the compiled path takes, or None.

        None sends the call down SQLAlchemy's path, which also owns every
        error message: anything unusual — an unknown column or operator, `in`
        (its SQL changes with the list's length), a None (`= NULL` is not
        `IS NULL`), a column or expression as the value, a non-int LIMIT —
        simply isn't taken here.
        """
        if not _FAST_READS:
            return None
        if any(type(x) is not int for x in (limit, offset) if x is not None):
            return None
        terms = []
        for key, value in filters.items():
            name, op = self._split_key(key)
            if name not in self._valid_columns or op not in _FAST_FILTER_OPS:
                return None
            if op in ("is_null", "not_null"):
                # The flag is written in the SQL, and the plans are kept by the
                # value's type: 1 and 0 would share one (found re-running the
                # audit on 0.27.0). Anything but a bool takes SQLAlchemy's path.
                if type(value) is not bool:
                    return None
                terms.append((name, op, value, ()))
                continue
            if op == "between":
                if not isinstance(value, (tuple, list)) or len(value) != 2:
                    return None
                values = tuple(value)
            else:
                values = (value,)
            for v in values:
                if v is None or isinstance(v, ClauseElement) or hasattr(v, "__clause_element__"):
                    return None
            terms.append((name, op, None, values))
        orders = []
        if order_by:
            for entry in [order_by] if isinstance(order_by, str) else order_by:
                if not isinstance(entry, str):
                    return None
                desc = entry.startswith("-")
                name = entry[1:] if desc else entry
                if name not in self._valid_columns:
                    return None
                orders.append((name, desc))
        return terms, tuple(orders), limit, offset

    async def _compiled_read(self, kind, filters, order_by, limit, offset, make):
        """(True, rows made by `make`) for a read the compiled path takes, or
        (False, None) for SQLAlchemy's. `kind`: "find", "count" or "exists".

        What a call compiles to depends on its shape only: which filters, the
        types of their values, the ordering, the LIMIT. Worked out once per
        shape, it costs a dict lookup afterwards instead of SQLAlchemy's type
        questions: `find(email=x, limit=10)` 10.7 µs -> 4.9, against 2.8 for
        the same SELECT in sqlite3.
        """
        try:
            shape = (
                kind, tuple(filters), tuple([_value_shape(v) for v in filters.values()]),
                order_by if order_by is None or isinstance(order_by, str) else tuple(order_by),
                limit if type(limit) is int else type(limit),
                offset if type(offset) is int else type(offset),
            )
            plan = self._find_plans.get(shape, _NOT_NOW)
        except TypeError:                   # something unhashable: no plan
            shape, plan = None, None
        engines = self._engines
        if self._schema_ready and engines is not None and monotonic() - _yielded.t <= _YIELD_EVERY:
            reader = engines[1]                 # what `_ensure_engines` would do
        else:
            _, reader = await self._ensure_engines()
        if plan is _NOT_NOW:
            plan = self._find_plan(kind, filters, order_by, limit, offset, reader.dialect)
            if len(self._find_plans) >= 256:
                self._find_plans.clear()
            self._find_plans[shape] = plan
        if plan is None:
            return False, None
        query, bounded, binds = plan
        values = {name: filters[k] if j is None else filters[k][j] for name, k, j in binds}
        if bounded or (not self._schema_ready and self._pending_tx() is not None):
            return True, self._fast_read_rows(reader, query, values, None, make)

        # Compiled too, in a thread on a connection of the pool.
        def _in_thread():
            with reader.connect() as conn:
                return self._fast_read_rows(reader, query, values, conn, make)
        return True, await asyncio.to_thread(_in_thread)

    def _find_plan(self, kind, filters, order_by, limit, offset, dialect):
        """(compiled read, runs inline, where each parameter comes from) for a
        read of this shape, or None for SQLAlchemy's path."""
        spec = self._find_spec(filters, order_by, limit, offset)
        if spec is None:
            return None
        call = self._fast_find_call(spec, dialect)
        if call is None:
            return None
        key, _ = call
        key = (kind, *key[1:])
        query = self._fast_read(key, lambda: self._build_fast_find(key), dialect)
        names = list(filters)
        binds = tuple(
            (f"f{i}_{j}", names[i], j if op == "between" else None)
            for i, (_, op, _, operands) in enumerate(spec[0])
            for j in range(len(operands))
        )
        return query, self._bounded(filters, limit, order_by, offset,
                                    rows=kind != "count"), binds

    def _fast_find_call(self, spec, dialect):
        """(cache key, bind values) for a `_find_spec`, or None.

        None when a value would not be bound as the column binds it: SQLAlchemy
        types a compared value with `coerce_compared_value`, which for an int
        against a Float column is Integer, not Float. The compiled statement
        binds with the column's type, so it is taken only when that gives the
        same parameter — the same type, or two types that pass values through
        untouched.
        """
        terms, orders, limit, offset = spec
        shape = []
        values: Dict[str, Any] = {}
        for i, (name, op, flag, operands) in enumerate(terms):
            col_type = self._table.c[name].type
            for j, v in enumerate(operands):
                coerced = col_type.coerce_compared_value(_FAST_FILTER_OPS[op], v)
                if coerced is not col_type and not (
                    coerced.dialect_impl(dialect).bind_processor(dialect) is None
                    and col_type.dialect_impl(dialect).bind_processor(dialect) is None
                ):
                    return None
                values[f"f{i}_{j}"] = v
            shape.append((name, op, flag))
        # LIMIT and OFFSET are written in the SQL, not bound: SQLite runs
        # `LIMIT 10` ~2 µs faster than `LIMIT ?` (measured: 4.1 against 6.4
        # for a lookup by index). They are ints, checked by `_find_spec`, and
        # a statement is compiled per value used.
        return ("find", tuple(shape), orders, limit, offset), values

    def _build_fast_find(self, key: tuple):
        """The SELECT for a `_fast_find_call` key, its values as named bindparams."""
        kind, shape, orders, limit, offset = key
        if kind == "count":
            stmt = select(func.count()).select_from(self._table)
        elif kind == "exists":
            stmt = select(literal_column("1")).select_from(self._table)
        else:
            stmt = select(self._table)
        for i, (name, op, flag) in enumerate(shape):
            col = self._table.c[name]
            if op in ("is_null", "not_null"):
                clause = self._apply_op(col, op, flag)
            elif op == "between":
                clause = col.between(
                    bindparam(f"f{i}_0", type_=col.type), bindparam(f"f{i}_1", type_=col.type)
                )
            else:
                clause = self._apply_op(col, op, bindparam(f"f{i}_0", type_=col.type))
            stmt = stmt.where(clause)
        for name, desc in orders:
            col = self._table.c[name]
            stmt = stmt.order_by(col.desc() if desc else col.asc())
        if limit is not None:
            stmt = stmt.limit(literal_column(str(int(limit))))
        elif offset is not None:
            stmt = stmt.limit(literal_column("-1"))  # SQLite refuses OFFSET without LIMIT
        if offset is not None:
            stmt = stmt.offset(literal_column(str(int(offset))))
        return stmt

    def _fast_stmt(self, key: tuple, build, dialect, column_keys=None) -> _FastStmt:
        """The compiled statement for `key`, compiling it on first use."""
        stmt = self._fast_cache.get(key)
        if stmt is None:
            compiled = build().compile(dialect=dialect, column_keys=column_keys)
            stmt = _FastStmt(compiled, dialect)
            if len(self._fast_cache) >= 256:     # shapes are few; never unbounded
                self._fast_cache.clear()
            self._fast_cache[key] = stmt
        return stmt

    def _fast_upsert(self, conflict_target: tuple, row: dict, dialect) -> _FastStmt:
        # Keyed by the columns present: `id` is absent when SQLite assigns it.
        return self._fast_stmt(
            ("upsert", conflict_target, frozenset(row)),
            lambda: self._build_upsert(conflict_target), dialect, list(row),
        )

    def _fast_update(self, values: dict, dialect) -> _FastStmt:
        return self._fast_stmt(
            ("update", frozenset(values)),
            lambda: update(self._table).where(self._pk_column() == bindparam(_PK_BIND)),
            dialect, list(values),
        )

    def _fast_delete(self, dialect) -> _FastStmt:
        return self._fast_stmt(
            ("delete",),
            lambda: delete(self._table).where(self._pk_column() == bindparam(_PK_BIND)),
            dialect,
        )

    # ──────────────── public API ────────────────

    async def save(
        self,
        item: SchemaType,
        skip_errors: Optional[bool] = None,
        *,
        on_conflict: Optional[Union[str, Tuple[str, ...], List[str]]] = None,
        max_retries: int = 3,
        conn: Optional["ConnLike"] = None,
    ) -> bool:
        """Atomically insert or upsert one item.

        With `on_conflict=None` (default), the upsert is by primary key
        (`id`), so retrying a save is idempotent. Pass a natural-key column
        (e.g. `on_conflict="external_id"`) — or a composite tuple declared
        in `__unique_together__` — to make the upsert race-free against
        concurrent writers identifying rows by that key.

        Concurrency. With the writer free the write runs at once. When it is
        busy — another process holds the file, a `transaction()` or batch holds
        the lock — the write queues, and everything queued for the file in the
        meantime is committed as ONE transaction, each write inside its own
        SAVEPOINT: a constraint violation fails that write alone, a failed
        COMMIT fails the group. The call returns only after the COMMIT. The
        wait for another process's lock happens on the event loop and gives
        up after 30 s ("database is locked").

        `max_retries` is kept for compatibility: the lock wait above is
        bounded by time, not by attempts, and a stale connection is
        reopened by the queue itself.

        `skip_errors=True` (the default without `conn=`) only swallows
        **DB-level** errors (SQLAlchemy / sqlite3). Programming errors —
        `TypeError` (wrong item type), `ValueError` (bad `on_conflict`, a
        value its Enum does not have), `AttributeError`, etc. — always
        propagate so bugs in the caller don't hide as "save failed". Set
        `skip_errors=False` to surface DB errors too.

        With `conn=` the default is `skip_errors=False`: the error leaves the
        block and the transaction rolls back. Swallowing it, as before, let
        the rest of the block commit without this write, which is exactly what
        a transaction is there to prevent (the 0.23.1 audit, B4). Pass
        `skip_errors=True` to keep going without it.

        `conn` lets the caller inject their own open connection
        (typically from `async with another_db.transaction(): ...`) so
        multiple AsyncDBs sharing a single SQLite file can write inside
        one atomic transaction. When `conn` is passed:
          - the write lock is NOT acquired (caller's `transaction()` already
            holds the only writer connection via StaticPool);
          - `writer.begin()` is NOT entered (caller owns the transaction);
          - `max_retries` is IGNORED (a transient failure mid-transaction
            requires the caller to retry the whole transaction, not just
            this statement).
        Both AsyncDBs must point at the same .db file for the cross-table
        atomicity to actually hold — esuls does not promise atomicity
        across separate SQLite files (impossible).
        """
        if skip_errors is None:
            skip_errors = conn is None
        # Type check first — wrong type is a programming error path. When
        # skip_errors=True we degrade to a warning + False; otherwise raise.
        if not isinstance(item, self.schema_class):
            if skip_errors:
                logger.warning(
                    f"save(): expected {self.schema_class.__name__}, "
                    f"got {type(item).__name__}; skipping"
                )
                return False
            raise TypeError(
                f"Expected {self.schema_class.__name__}, "
                f"got {type(item).__name__}"
            )

        # The next three calls can raise (`_resolve_conflict_target` →
        # ValueError on bad on_conflict; `_item_to_row` / `_build_upsert`
        # could fail on a malformed schema). These are setup-time
        # programming errors — let them propagate rather than be silently
        # swallowed by skip_errors.
        conflict_target = self._resolve_conflict_target(on_conflict)
        row = self._item_to_row(item)

        if conn is not None:
            # Inline path: caller owns the transaction. Schema-init must
            # also run on their conn so the DDL is atomic with the rest.
            try:
                await self._ready_on(conn)
                self._run_on(conn, functools.partial(
                    self._fast_upsert, conflict_target, row), row)
                return True
            except (sa_exc.SQLAlchemyError, sqlite3.Error) as e:
                if skip_errors:
                    logger.warning(
                        f"save(): DB error in caller's transaction (skipped): {e}"
                    )
                    return False
                raise

        # Outside the try, as before: a failing schema init or migration is not
        # a write error for `skip_errors` to swallow.
        await self._ensure_engines()
        try:
            stmt = self._fast_upsert(conflict_target, row, self._writer_dialect())
            await self._point_write(stmt, stmt.bind(row))
            return True
        except (sa_exc.SQLAlchemyError, sqlite3.Error) as e:
            if skip_errors:
                logger.warning(f"save(): DB error (skipped): {e}")
                return False
            raise

    async def save_batch(
        self,
        items: List[SchemaType],
        *,
        on_conflict: Optional[Union[str, Tuple[str, ...], List[str]]] = None,
        max_retries: int = 3,
        conn: Optional["ConnLike"] = None,
        **deprecated_kwargs,
    ) -> int:
        """Save many items atomically via `executemany` — fail-fast.

        All rows go in a single round-trip to SQLite. Any per-row error
        (type mismatch, constraint violation, …) rolls back the whole
        batch. This is the path you want for scrapers / pipelines that
        do many inserts and need to notice failures immediately.

        For best-effort per-item saves (log + skip on error), use
        `save_each(...)` instead.

        `conn` (optional) lets the caller run this inside their own open
        transaction — see `save()` for the semantics and caveats.

        ``skip_errors`` kwarg (deprecated): the old `save_batch` accepted
        ``skip_errors`` to choose between two paths. The fast path is now
        the default and the per-item loop has moved to `save_each`.
        Passing ``skip_errors=True`` emits a `DeprecationWarning` and
        forwards to `save_each`; ``skip_errors=False`` emits a warning
        and runs the new default path.
        """
        if "skip_errors" in deprecated_kwargs:
            skip = bool(deprecated_kwargs.pop("skip_errors"))
            warnings.warn(
                "save_batch(skip_errors=...) is deprecated. "
                "Use save_each(...) for the per-item loop with skip-and-log, "
                "or call save_batch(...) (now always fail-fast executemany).",
                DeprecationWarning,
                stacklevel=2,
            )
            if skip:
                return await self.save_each(
                    items, on_conflict=on_conflict, max_retries=max_retries,
                    conn=conn,
                )
            # skip_errors=False is the new default — fall through.
        if deprecated_kwargs:
            raise TypeError(
                f"save_batch() got unexpected keyword arguments: "
                f"{list(deprecated_kwargs)}"
            )

        if not items:
            return 0
        conflict_target = self._resolve_conflict_target(on_conflict)
        # Validate all item types up-front so we never partially commit
        # via the conn path before the type check fires.
        for item in items:
            if not isinstance(item, self.schema_class):
                raise TypeError(
                    f"Expected {self.schema_class.__name__}, "
                    f"got {type(item).__name__}"
                )

        if conn is not None:
            await self._ready_on(conn)
            stmt = self._build_upsert(conflict_target)
            # In a SAVEPOINT: failing on its 3rd row, the batch left the first
            # two in the transaction, committed if the caller handled the
            # error (the 0.23.1 audit, C7).
            raw = _raw_conn(conn)
            dbapi = raw.connection.dbapi_connection

            def _batch() -> int:
                # The rows made here too, in the thread for a long batch.
                rows = [self._item_to_row(it, null_id=True) for it in items]
                raw.exec_driver_sql("SAVEPOINT esuls_batch")
                try:
                    raw.execute(stmt, rows)
                except BaseException:
                    # Undone only if there is still a transaction: after a full
                    # disk SQLite has rolled it all back, and a ROLLBACK TO would
                    # replace the disk's error with one about the savepoint.
                    if _in_transaction(dbapi):
                        raw.exec_driver_sql("ROLLBACK TO esuls_batch")
                        raw.exec_driver_sql("RELEASE esuls_batch")
                    raise
                raw.exec_driver_sql("RELEASE esuls_batch")
                return len(rows)
            return await self._on_conn(conn, _batch, len(items) > _INLINE_LIMIT)

        await self._ensure_engines()

        def _do(own_conn) -> int:
            rows = [self._item_to_row(it, null_id=True) for it in items]
            stmt = self._build_upsert(conflict_target)
            own_conn.execute(stmt, rows)
            return len(rows)

        return await self._locked_write(_do, max_retries=max_retries, in_thread=True)

    async def save_each(
        self,
        items: List[SchemaType],
        *,
        on_conflict: Optional[Union[str, Tuple[str, ...], List[str]]] = None,
        max_retries: int = 3,
        conn: Optional["ConnLike"] = None,
    ) -> int:
        """Save items one-by-one inside a single transaction, skipping rotten ones.

        Each row gets its own `execute()` (N round-trips to the aiosqlite
        worker). Items that fail are logged via `logger.warning` and the
        loop continues. Returns the count of items successfully written.

        Use this when the batch contains untrusted/mixed data and you'd
        rather persist the good rows than reject the whole batch. For
        clean batches prefer `save_batch()` — it's faster and surfaces
        bugs immediately.

        `conn` (optional) lets the caller run this inside their own open
        transaction — see `save()` for the semantics and caveats.
        """
        if not items:
            return 0
        conflict_target = self._resolve_conflict_target(on_conflict)

        def _loop(c: Connection) -> int:
            saved = 0
            for item in items:
                try:
                    if not isinstance(item, self.schema_class):
                        logger.warning(
                            f"save_each skipped non-{self.schema_class.__name__} "
                            f"item ({type(item).__name__})"
                        )
                        continue
                    row = self._item_to_row(item)
                    stmt = self._build_upsert(conflict_target).values(**row)
                    c.execute(stmt)
                    saved += 1
                except Exception as e:
                    # Not a bad item: SQLite ended the whole transaction (a
                    # full disk), and with it the items "saved" so far. Going
                    # on committed each next one by itself, and the count
                    # included rows no longer there (the 0.23.1 audit, A6).
                    if not _in_transaction(c.connection.dbapi_connection):
                        raise
                    logger.warning(f"save_each skipped item: {e}")
                    continue
            return saved

        if conn is not None:
            await self._ready_on(conn)
            raw = _raw_conn(conn)
            return await self._on_conn(conn, functools.partial(_loop, raw), len(items) > 10)

        await self._ensure_engines()
        return await self._locked_write(_loop, max_retries=max_retries, in_thread=True)

    async def get_by_id(
        self, record_id: Union[str, int]
    ) -> Optional[SchemaType]:
        """Fetch by primary key. Accepts `str` (UUID/IdModel/TimestampedModel)
        or `int` (IntIdModel) since the PK type depends on the schema."""
        # The statement is built ONCE (see `_stmt_by_id`) and the id travels as a
        # bound parameter. Rebuilding it per call meant SQLAlchemy coercing the
        # comparison and re-deriving the statement's cache key every time —
        # together the largest single entry in a profile of this method. It is
        # also compiled once, and run on the raw connection (`_FastRead`).
        stmt = self._stmt_by_id
        if _FAST_READS:
            engines = self._engines
            if self._schema_ready and engines is not None and monotonic() - _yielded.t <= _YIELD_EVERY:
                reader = engines[1]             # what `_ensure_engines` would do
            else:
                _, reader = await self._ensure_engines()
            query = self._by_id
            if query is None:
                query = self._by_id = _FastRead(stmt, reader.dialect)
            rows = self._fast_read_rows(
                reader, query, {"pk_value": record_id}, None, self._make_row,
            )
            return rows[0] if rows else None
        row = await self._read(
            lambda c: c.execute(stmt, {"pk_value": record_id}).mappings().first(),
            bounded=True,
        )
        if row is None:
            return None
        return self._make(dict(row))

    async def find(
        self,
        order_by: Optional[Union[str, List[str]]] = None,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        **filters,
    ) -> List[SchemaType]:
        """SELECT rows matching `**filters`, with optional ordering / paging.

        ``order_by`` accepts either ``"column"`` (ASC) or ``"-column"``
        (DESC), or a list mixing both for multi-column sorts. No other
        syntax (e.g. ``NULLS LAST``, expressions) is supported here —
        drop to ``transaction(read_only=True)`` + ``text(...)`` for
        anything more elaborate. Unknown column names raise ``ValueError``.

        ``**filters`` uses the same ``key__op=value`` mini-DSL as
        ``_build_filter_clause``: ``eq`` (default), ``neq``, ``gt``,
        ``gte``, ``lt``, ``lte``, ``like``, ``in``, ``not_in``,
        ``is_null=bool``, ``not_null=bool``, ``between=(lo, hi)``.

        A bounded find (a LIMIT, or a filter on a key or an indexed column) of
        the common shapes — comparisons, `like`, `between`, null tests, plain
        values — runs a statement compiled once per shape (`_FastRead`);
        anything else takes the SQLAlchemy path below, with the same results.
        """
        order_by = _ordering(order_by)
        if _FAST_READS:
            done, rows = await self._compiled_read("find", filters, order_by, limit, offset,
                                                   self._make_row)
            if done:
                return rows

        stmt = select(self._table)
        for clause in self._build_filter_clause(filters):
            stmt = stmt.where(clause)

        if order_by:
            order_fields = [order_by] if isinstance(order_by, str) else order_by
            for entry in order_fields:
                if entry.startswith("-"):
                    col = self._table.c[self._validate_column(entry[1:])]
                    stmt = stmt.order_by(col.desc())
                else:
                    col = self._table.c[self._validate_column(entry)]
                    stmt = stmt.order_by(col.asc())

        if limit is not None:
            stmt = stmt.limit(limit)
        elif offset is not None:
            # SQLite refuses OFFSET without LIMIT. -1 means "no limit".
            stmt = stmt.limit(-1)
        if offset is not None:
            stmt = stmt.offset(offset)

        # The objects are made where the rows are read: in the thread, for a
        # long read, not on the loop afterwards (600 ms for 300,000 rows).
        return await self._read(
            lambda c: [self._make(dict(row)) for row in c.execute(stmt).mappings()],
            bounded=self._bounded(filters, limit, order_by, offset),
        )

    async def find_columns(
        self,
        columns: List[str],
        *,
        order_by: Optional[Union[str, List[str]]] = None,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        **filters,
    ) -> List[Dict[str, Any]]:
        """Project only `columns`; return raw dicts instead of SchemaType.

        Useful for tables with large BLOB/JSON columns when you only need
        a subset — avoids deserialising fields you'll throw away. Returns
        `List[Dict]` (not `List[SchemaType]`) because partial rows can't
        be constructed as the dataclass without fake defaults for the
        missing fields, which would mislead the caller.

        Same filter / order_by / limit / offset semantics as `find()`.
        """
        if isinstance(columns, str):
            columns = [columns]         # not its letters, one column each
        if not columns:
            raise ValueError("find_columns() requires at least one column")
        order_by = _ordering(order_by)
        validated = [self._validate_column(c) for c in columns]
        stmt = select(*(self._table.c[c] for c in validated))
        for clause in self._build_filter_clause(filters):
            stmt = stmt.where(clause)

        if order_by:
            order_fields = [order_by] if isinstance(order_by, str) else order_by
            for entry in order_fields:
                if entry.startswith("-"):
                    col = self._table.c[self._validate_column(entry[1:])]
                    stmt = stmt.order_by(col.desc())
                else:
                    col = self._table.c[self._validate_column(entry)]
                    stmt = stmt.order_by(col.asc())

        if limit is not None:
            stmt = stmt.limit(limit)
        elif offset is not None:
            stmt = stmt.limit(-1)
        if offset is not None:
            stmt = stmt.offset(offset)

        return await self._read(
            lambda c: [dict(row) for row in c.execute(stmt).mappings()],
            bounded=self._bounded(filters, limit, order_by, offset),
        )

    async def count(self, **filters) -> int:
        if _FAST_READS:
            done, rows = await self._compiled_read("count", filters, None, None, None, _first)
            if done:
                return rows[0]
        stmt = select(func.count()).select_from(self._table)
        for clause in self._build_filter_clause(filters):
            stmt = stmt.where(clause)
        return await self._read(
            lambda c: c.execute(stmt).scalar_one(),
            bounded=self._bounded(filters, None, rows=False),
        )

    async def fetch_all(self) -> List[SchemaType]:
        return await self.find()

    async def find_one(
        self,
        order_by: Optional[Union[str, List[str]]] = None,
        **filters,
    ) -> Optional[SchemaType]:
        """Return the first row matching `**filters`, or `None`.

        Thin shortcut over `find(limit=1, ...)` — replaces the very common
        `rows = await db.find(...); row = rows[0] if rows else None`
        idiom. `order_by` is supported so "most recent matching row" is
        a one-call operation (`find_one(order_by="-created_at", user=u)`).
        """
        order_by = _ordering(order_by)
        if _FAST_READS:
            done, rows = await self._compiled_read("find", filters, order_by, 1, None,
                                                   self._make_row)
            if done:
                return rows[0] if rows else None
        rows = await self.find(order_by=order_by, limit=1, **filters)
        return rows[0] if rows else None

    async def exists(self, **filters) -> bool:
        """True if at least one row matches `**filters`.

        Compiles to `SELECT 1 FROM <table> WHERE ... LIMIT 1` — SQLite
        stops at the first matching row, so this is O(1) when the
        filtered columns are indexed and O(N) scan only when forced to.
        Faster than `count(**filters) > 0`, which has to count every
        match across the full table.
        """
        if _FAST_READS:
            done, rows = await self._compiled_read("exists", filters, None, 1, None, _first)
            if done:
                return bool(rows)
        stmt = select(literal(1)).select_from(self._table)
        clauses = self._build_filter_clause(filters)
        if clauses:
            stmt = stmt.where(and_(*clauses))
        stmt = stmt.limit(1)
        return await self._read(
            lambda c: c.execute(stmt).first() is not None,
            bounded=self._bounded(filters, 1),
        )

    async def aggregate(
        self,
        *,
        group_by: Optional[Union[str, List[str]]] = None,
        count: bool = False,
        count_distinct: Optional[Union[str, List[str]]] = None,
        sum: Optional[Union[str, List[str]]] = None,
        avg: Optional[Union[str, List[str]]] = None,
        min: Optional[Union[str, List[str]]] = None,
        max: Optional[Union[str, List[str]]] = None,
        having: Optional[Dict[str, Any]] = None,
        order_by: Optional[Union[str, List[str]]] = None,
        limit: Optional[int] = None,
        **filters,
    ) -> List[Dict[str, Any]]:
        """Compute aggregations grouped by zero or more columns.

        Returns a list of dicts (column → value). Keys come from
        `group_by` columns plus aliases for each requested aggregate:
        `count` / `count_distinct_<col>` / `sum_<col>` / `avg_<col>` /
        `min_<col>` / `max_<col>`.

        `filters` apply via WHERE (pre-aggregation). `having` applies via
        HAVING (post-aggregation), using the same `__op` suffix syntax —
        but on alias names (`count`, `sum_<col>`, ...), not raw columns.

        Example:
            await db.aggregate(group_by="city",
                               count=True, count_distinct="user_id",
                               sum="amount",
                               amount__gt=0,
                               having={"count_distinct_user_id__gte": 5})
        """
        if not (count or count_distinct or sum or avg or min or max):
            raise ValueError(
                "aggregate() requires at least one of: "
                "count, count_distinct, sum, avg, min, max"
            )

        def _as_list(v):
            if v is None:
                return []
            return [v] if isinstance(v, str) else list(v)

        group_cols = _as_list(group_by)
        cdist_cols = _as_list(count_distinct)
        sum_cols = _as_list(sum)
        avg_cols = _as_list(avg)
        min_cols = _as_list(min)
        max_cols = _as_list(max)

        # Validate every column name against the schema whitelist.
        for c in group_cols + cdist_cols + sum_cols + avg_cols + min_cols + max_cols:
            self._validate_column(c)

        # Build projection: group columns first, then aggregates, each
        # aliased so the result mapping has stable, predictable keys.
        projection: list = []
        alias_to_expr: Dict[str, Any] = {}
        for c in group_cols:
            col = self._table.c[c]
            projection.append(col.label(c))
            alias_to_expr[c] = col
        if count:
            expr = func.count().label("count")
            projection.append(expr)
            alias_to_expr["count"] = func.count()
        for c in cdist_cols:
            alias = f"count_distinct_{c}"
            # NOTE: SQLite has no `COUNT(DISTINCT a, b)` form — each entry
            # in `count_distinct` produces its own COUNT(DISTINCT col).
            expr = func.count(func.distinct(self._grouped(c)))
            projection.append(expr.label(alias))
            alias_to_expr[alias] = expr
        for kind, cols in (("sum", sum_cols), ("avg", avg_cols),
                           ("min", min_cols), ("max", max_cols)):
            for c in cols:
                alias = f"{kind}_{c}"
                expr = self._aggregate_of(kind, c)
                projection.append(expr.label(alias))
                alias_to_expr[alias] = expr

        stmt = select(*projection).select_from(self._table)
        for clause in self._build_filter_clause(filters):
            stmt = stmt.where(clause)
        for c in group_cols:
            stmt = stmt.group_by(self._grouped(c))

        # HAVING: same `__op` mini-DSL, but the LHS is an aggregate alias
        # rather than a column. Resolve via `alias_to_expr`, then dispatch
        # through `_apply_op` so HAVING gets the full operator set
        # (in/not_in/like/is_null/between/...), not just numeric comparators.
        if having:
            for key, val in having.items():
                # The alias itself may hold "__": `sum=["price__usd"]` is
                # "sum_price__usd", and splitting at the first "__" found
                # "sum_price" (the audit of 0.27.0). The longest alias the
                # key starts with, then the operator.
                # (`max` and `min` are this method's own arguments here.)
                alias = next(iter(sorted(
                    (a for a in alias_to_expr if key == a or key.startswith(a + "__")),
                    key=len, reverse=True,
                )), None)
                if alias is None:
                    raise ValueError(
                        f"having key {key!r} references unknown alias "
                        f"{key.split('__', 1)[0]!r}; available: {sorted(alias_to_expr)}"
                    )
                lhs = alias_to_expr[alias]
                op = key[len(alias) + 2:] or "eq"
                if op not in self.OPERATOR_MAP:
                    raise ValueError(
                        f"having key {key!r}: unknown operator {op!r}; "
                        f"valid: {sorted(self.OPERATOR_MAP)}"
                    )
                stmt = stmt.having(self._apply_op(lhs, op, val, _key_for_error=key))

        # order_by accepts aliases (e.g. "count", "sum_amount") so users
        # can sort by their aggregates. Falls back to a raw column lookup
        # if the entry isn't an alias.
        if order_by:
            order_entries = [order_by] if isinstance(order_by, str) else list(order_by)
            for entry in order_entries:
                desc = entry.startswith("-")
                name = entry[1:] if desc else entry
                if name in alias_to_expr:
                    expr = alias_to_expr[name]
                else:
                    expr = self._table.c[self._validate_column(name)]
                stmt = stmt.order_by(expr.desc() if desc else expr.asc())

        if limit is not None:
            stmt = stmt.limit(limit)

        # The dicts in the thread too: 155 ms on the loop for a group by id
        # (found re-running the audit on 0.27.0).
        return await self._read(
            lambda c: [dict(row) for row in c.execute(stmt).mappings()], bounded=False,
        )

    def _grouped(self, name: str) -> ColumnElement:
        """The column as GROUP BY and DISTINCT must see it: 9.5 and 9.50 are
        one Decimal."""
        col = self._table.c[name]
        return _decimal_ordered(col) if isinstance(col.type, _DecimalDecorator) else col

    def _aggregate_of(self, kind: str, name: str) -> ColumnElement:
        """SUM / AVG / MIN / MAX of a column, typed by what they return.

        A sum is a number whatever the column holds: typed as the column, the
        sum of three True came back as True and the sum of an IntEnum column
        failed to read (the 0.23.1 audit, C6). A Decimal is summed and averaged
        in Decimal, and its MIN and MAX compare numbers (see `_DEC_COLLATION`).
        """
        col = self._table.c[name]
        if isinstance(col.type, _DecimalDecorator):
            if kind == "sum":
                return func.esuls_dec_sum(col, type_=col.type)
            if kind == "avg":
                return func.esuls_dec_avg(col, type_=col.type)
            return getattr(func, kind)(_decimal_ordered(col), type_=col.type)
        if kind in ("sum", "avg"):
            return getattr(func, kind)(col, type_=NullType())
        if isinstance(col.type, _FromJSONText) and col.type.live_text:
            # Numbers in a TEXT column: as text 9 was the most of 9 and 10
            # (the audit of 0.30.0).
            return getattr(func, kind)(sa_cast(col, col.type._impl_type), type_=col.type)
        if isinstance(col.type, _EnumDecorator) and col.type.text_column:
            return getattr(func, kind)(sa_cast(col, Integer()), type_=_EnumDecorator(
                col.type.enum_cls, impl_cls=Integer))
        return getattr(func, kind)(col)

    async def stream(
        self,
        order_by: Optional[Union[str, List[str]]] = None,
        batch_size: int = 1000,
        **filters,
    ) -> AsyncIterator[SchemaType]:
        """Yield rows one at a time without loading everything into memory.

        Fetches `batch_size` rows at a time from a server-side cursor, so a
        table too large to materialise via `find()` never lands in memory at
        once. Each FETCH runs in a worker thread: this is the unbounded read by
        definition, so it is exactly the case that must not sit on the loop.

        Generator cleanup (early `break`, `aclose`, exception) closes the
        underlying connection via the `with reader.connect()` context manager.
        """
        if not isinstance(batch_size, int) or batch_size < 1:
            # 0 or less read nothing and ended the stream as if the table
            # were empty (the 0.23.1 audit, C12).
            raise ValueError(f"stream(batch_size={batch_size!r}): must be at least 1")
        stmt = select(self._table)
        for clause in self._build_filter_clause(filters):
            stmt = stmt.where(clause)
        if order_by:
            order_fields = [order_by] if isinstance(order_by, str) else order_by
            for entry in order_fields:
                if entry.startswith("-"):
                    col = self._table.c[self._validate_column(entry[1:])]
                    stmt = stmt.order_by(col.desc())
                else:
                    col = self._table.c[self._validate_column(entry)]
                    stmt = stmt.order_by(col.asc())

        _, reader = await self._ensure_engines()
        tx = None if self._schema_ready else self._pending_tx()
        if tx is not None:
            for row in tx.execute(stmt).mappings().all():
                yield self._make(dict(row))
            return
        with reader.connect() as conn:
            # In the thread too: an ORDER BY without an index sorts the whole
            # table before the first row, and that is here (100 ms for
            # 300,000 rows, on the loop).
            result = await _in_thread_to_the_end(
                conn.execution_options(yield_per=batch_size).execute, stmt
            )
            while True:
                rows = await _in_thread_to_the_end(result.mappings().fetchmany, batch_size)
                if not rows:
                    break
                for i, row in enumerate(rows):
                    # A step for the loop: 100,000 rows of a batch held it 480
                    # ms (the audit of 0.30.0).
                    if not i & 63 and monotonic() - _yielded.t > _YIELD_EVERY:
                        await asyncio.sleep(0)
                        _yielded.t = monotonic()
                    yield self._make(dict(row))

    async def delete(
        self,
        record_id: Union[str, int],
        *,
        max_retries: int = 3,
        conn: Optional["ConnLike"] = None,
    ) -> bool:
        """Delete by id. `conn=` runs inline (see `save()` for semantics).

        A point write: it runs at once or joins the group commit, exactly like
        `save()`.
        """
        if conn is not None:
            await self._ready_on(conn)
            key = {_PK_BIND: record_id}
            if self._last_moves.deleting and self._is_long_delete(record_id, conn):
                return await self._on_conn(
                    conn, lambda: self._run_on(conn, self._fast_delete, key), True) > 0
            return self._run_on(conn, self._fast_delete, key) > 0

        await self._ensure_engines()
        stmt = self._fast_delete(self._writer_dialect())
        return (await self._point_write(
            stmt, stmt.bind({_PK_BIND: record_id}),
            self._last_moves.deleting and self._is_long_delete(record_id))) > 0

    async def delete_many(
        self,
        *,
        max_retries: int = _UNSET,
        conn: Optional["ConnLike"] = None,
        **filters,
    ) -> int:
        """Delete every row matching `**filters`. `conn=` runs inline.

        A column named `max_retries` or `conn` is a filter like any other:
        see `_READ_KEYWORDS`."""
        conn = self._columns_first(filters, max_retries, conn)
        max_retries = 3 if max_retries is _UNSET else max_retries
        if not filters:
            raise ValueError(
                "delete_many() requires at least one filter to prevent "
                "accidental full table delete"
            )
        stmt = delete(self._table)
        for clause in self._build_filter_clause(filters):
            stmt = stmt.where(clause)

        if conn is not None:
            await self._ready_on(conn)
            raw = _raw_conn(conn)
            return await self._on_conn(
                conn, lambda: raw.execute(stmt).rowcount,
                not self._bounded(filters, None) or self._moves().deleting)

        await self._ensure_engines()
        # Same rule as reads: a filter the schema cannot bound may scan the
        # table, and a scan does not run on the event loop.
        return await self._locked_write(
            lambda own_conn: own_conn.execute(stmt).rowcount,
            max_retries=max_retries,
            in_thread=not self._bounded(filters, None) or self._moves().deleting,
        )

    async def update_fields(
        self,
        record_id: Union[str, int],
        /,
        *,
        max_retries: int = _UNSET,
        conn: Optional["ConnLike"] = None,
        **values,
    ) -> bool:
        """Update specific fields by id, without round-tripping the full row.

        `conn=` runs inline (see `save()` for semantics). Without it this is
        a point write: it runs at once or joins the group commit, exactly
        like `save()`. A column named `max_retries` or `conn` is updated like
        any other: see `_READ_KEYWORDS`.
        """
        conn = self._columns_first(values, max_retries, conn)
        if not values:
            return False
        for k in values:
            self._validate_column(k)
        for v in values.values():
            if isinstance(v, ClauseElement):
                # An SQL expression, `n=db.col("n") + 1`: no value to bind, so
                # not the compiled statement, which failed binding it (the
                # audit of 0.27.0). `update_many` builds it; one row, by its key.
                key = {self._pk_column().name: record_id}
                return (await self.update_many(values, conn=conn, **key)) > 0
        self._check_enums(values)
        # Only auto-set updated_at if the schema actually declares it
        # (an IdModel-only schema has no timestamp columns).
        if self._stamps_updated:
            values["updated_at"] = utcnow()
        params = {**values, _PK_BIND: record_id}

        if conn is not None:
            await self._ready_on(conn)
            build = functools.partial(self._fast_update, values)
            if self._last_moves.columns and self._is_long_update(values):
                return await self._on_conn(
                    conn, lambda: self._run_on(conn, build, params), True) > 0
            return self._run_on(conn, build, params) > 0

        await self._ensure_engines()
        stmt = self._fast_update(values, self._writer_dialect())
        return (await self._point_write(
            stmt, stmt.bind(params),
            bool(self._last_moves.columns) and self._is_long_update(values))) > 0

    async def update_many(
        self,
        values: Dict[str, Any],
        /,
        *,
        max_retries: int = _UNSET,
        conn: Optional["ConnLike"] = None,
        **filters,
    ) -> int:
        """Update every row matching `**filters` with the `values` dict.

        Returns the count of rows affected. `filters` uses the standard
        `key__op=value` mini-DSL; `values` is a flat `column → new value`
        dict. `updated_at` is auto-set if the schema declares it AND the
        caller hasn't passed an explicit value for it.

        For safety, an empty `filters` raises ValueError — pass at least
        one filter, or use `transaction(read_only=False)` + raw SQL if
        you really mean "update every row". This mirrors the
        `delete_many()` guard.

        `conn=` runs inline (see `save()` for semantics).
        """
        conn = self._columns_first(filters, max_retries, conn)
        max_retries = 3 if max_retries is _UNSET else max_retries
        if not values:
            return 0
        if not filters:
            raise ValueError(
                "update_many() requires at least one filter to prevent "
                "an accidental update-every-row. Use transaction() + text() "
                "if you really mean it."
            )
        for k in values:
            self._validate_column(k)
        values = dict(values)
        self._check_enums(values)
        if (
            self._stamps_updated
            and "updated_at" not in values
        ):
            values = {**values, "updated_at": utcnow()}

        stmt = update(self._table)
        for clause in self._build_filter_clause(filters):
            stmt = stmt.where(clause)
        stmt = stmt.values(**values)

        if conn is not None:
            await self._ready_on(conn)
            raw = _raw_conn(conn)
            return await self._on_conn(
                conn, lambda: raw.execute(stmt).rowcount,
                not self._bounded(filters, None) or self._is_long_update(values))

        await self._ensure_engines()
        # Same rule as reads: a filter the schema cannot bound may scan the
        # table, and a scan does not run on the event loop.
        return await self._locked_write(
            lambda own_conn: own_conn.execute(stmt).rowcount,
            max_retries=max_retries,
            in_thread=not self._bounded(filters, None) or self._is_long_update(values),
        )
