"""
Statements of docs/db.md that its examples do not show, in the order of the guide.

Proved elsewhere:
- `save` that raises for each kind of error, and what `skip_errors=True` does: test_db_save_errors.py;
- one connection for all the AsyncDB of a file: test_db_files.py,
  test_every_asyncdb_of_a_file_meets_at_one_object;
- a full disk is no error of one item for `save_each`: test_db_audit.py,
  test_a6_save_each_on_a_full_disk_keeps_nothing_it_did_not_say;
- writes that wait together are written together, and a bad one fails alone:
  test_db_write_path.py, test_writes_that_queue_share_one_commit and
  test_a_bad_write_fails_alone_inside_its_group;
- the tasks of a block write in order: test_db_after_split.py,
  test_the_tasks_of_a_block_write_in_order_of_arrival;
- the queue of the processes: test_db_turns.py;
- a loop closed in the middle of a transaction: test_db_ended_loops.py,
  test_a_loop_that_only_reads_frees_the_file_of_a_block_left_open;
- the end of a block hidden in SQL: test_db_after_split.py,
  test_nothing_hides_the_end_of_a_block and test_the_same_in_a_migration;
- the fork: test_db_loops.py, test_a_child_refuses_a_file_that_close_could_not_close (it
  shows the 30 s and the warning of `close()` too),
  test_a_child_refuses_a_file_that_a_read_still_has_open and
  test_a_child_refuses_a_file_the_program_has_open_with_sqlite3, and test_db_after_split.py,
  test_a_child_forked_as_a_thread_is_inside_sqlite_does_not_hang;
- a connection for each loop: test_db_loops.py,
  test_each_loop_writes_on_a_connection_of_its_own;
- two transactions on two files that wait for each other: test_db_after_split.py,
  test_two_transactions_that_wait_for_each_other_give_up;
- Ctrl-C: test_db_after_split.py, test_a_ctrl_c_as_a_block_writes_stops_it and
  test_two_ctrl_c_do_not_leave_a_write_in_part;
- an fsync every so many pages: test_db_wal_sync.py,
  test_the_wal_reaches_the_disk_every_so_many_pages; and a checkpoint:
  test_db_checkpoint.py, test_the_wal_stays_short_whatever_writes;
- the writes that wait together share an fsync, and what a failed one refuses:
  test_db_write_path.py, test_concurrent_durable_transactions_share_fsyncs and
  test_a_failed_fsync_reaches_the_caller, and test_db_audit_rest.py,
  test_b7_after_a_failed_fsync_nothing_is_confirmed_durable;
- an fsync that fails as a block ends with an exception, and a cancellation that waits for one:
  test_db_after_0350.py, test_an_fsync_that_fails_is_told_beside_the_exception and
  test_nor_does_a_cancellation_go_before_the_fsync;
- two values of `synchronous` on a file: test_db_write_path.py,
  test_synchronous_declarations_must_agree and
  test_synchronous_cannot_change_once_the_file_is_open;
- a cancellation that comes as a write of a block ends: test_db_after_split.py,
  test_a_cancellation_put_off_by_a_write_in_a_block_comes_where_the_task_waits and
  test_a_cancellation_put_off_by_the_last_write_comes_before_the_commit;
- what is no longer in the class, and how to take it out of the table; an index of the owner:
  test_db_after_0350.py, from test_what_the_class_no_longer_declares_is_told on;
- foreign keys during a migration: test_db_audit_schema.py,
  test_a8_rebuilding_a_parent_keeps_its_children and
  test_a8_a_migration_that_breaks_a_reference_is_rolled_back; one that commits:
  test_a9_a_migration_that_commits_is_refused_not_repeated.
"""
import asyncio
import contextlib
import enum
import math
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time as clock
import uuid
from dataclasses import dataclass, field, make_dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, NewType

import pytest
import sqlalchemy.exc as sa_exc
from loguru import logger
from sqlalchemy import CheckConstraint, column, select, table, text

import esuls
from esuls import (
    AsyncDB,
    BaseModel,
    IdModel,
    IntIdModel,
    TimestampedIntModel,
    TimestampedModel,
    db_cli,
    discover_migrations,
)
from esuls._db import checkpoints, fsync, writes
from esuls.tests._common import as_after_a_restart


@dataclass
class _Row(IdModel):
    n: int = 0
    name: str | None = field(default=None, metadata={"index": True})
    email: str | None = field(default=None, metadata={"unique": True})


@pytest.fixture
async def db(tmp_path):
    async with AsyncDB(tmp_path / "a.db", "rows", _Row) as instance:
        yield instance


@pytest.fixture
def path(tmp_path) -> Path:
    return tmp_path / "a.db"


@pytest.fixture
def log():
    lines: list = []
    sink = logger.add(lambda m: lines.append((m.record["level"].name, m.record["message"])), level="INFO")
    yield lines
    logger.remove(sink)


def _logged(log, level):
    return [message for name, message in log if name == level]


def _sql(path, query, *args) -> list:
    """What another program reads in the file."""
    with contextlib.closing(sqlite3.connect(path)) as other:
        return other.execute(query, args).fetchall()


async def _ids(db, **query) -> list:
    return [row.id for row in await db.find(**{"order_by": "id", **query})]


@contextlib.asynccontextmanager
async def _held(db):
    """Another task inside a `transaction()`; `.set()` ends it, or the end of this."""
    inside, go = asyncio.Event(), asyncio.Event()

    async def _hold():
        async with db.transaction():
            inside.set()
            await go.wait()
    holding = asyncio.create_task(_hold())
    await inside.wait()
    try:
        yield go
    finally:
        go.set()
        await holding


@contextlib.contextmanager
def _locked(path):
    """Another program that writes."""
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        yield


# ─── Declaring a table ───────────────────────────────────────────────────

async def test_the_folder_comes_first_and_the_file_with_the_first_call(tmp_path):
    db = AsyncDB(tmp_path / "new" / "a.db", "rows", _Row)
    assert (tmp_path / "new").is_dir() and not (tmp_path / "new" / "a.db").exists()
    assert await db.count() == 0
    assert (tmp_path / "new" / "a.db").exists()
    await db.close()


async def test_the_bases(path):
    assert BaseModel is TimestampedModel
    for base, key, times in ((TimestampedModel, str, True), (IdModel, str, False),
                             (TimestampedIntModel, int, True), (IntIdModel, int, False)):
        assert getattr(esuls, base.__name__) is getattr(db_cli, base.__name__) is base
        cls = make_dataclass("Row", [("n", int, 0)], bases=(base,))
        async with AsyncDB(path, base.__name__.lower(), cls) as db:
            item = cls(n=1)
            assert await db.save(item)
            assert item.id is None if key is int else uuid.UUID(item.id)
            row = await db.find_one(n=1)
            assert type(row.id) is key and hasattr(row, "created_at") is times


async def test_the_times_of_a_row(path):
    @dataclass
    class Row(BaseModel):
        n: int = 0
    old = datetime(2000, 1, 1, tzinfo=UTC)
    async with AsyncDB(path, "times", Row) as db:
        await db.save(Row(id="1", created_at=old, updated_at=old))
        first = await db.get_by_id("1")
        assert first.created_at == old < first.updated_at
        seen = [first.updated_at]
        for write in (db.save(Row(id="1")), db.update_fields("1", n=1), db.update_many({"n": 2}, id="1")):
            assert await write
            row = await db.get_by_id("1")
            assert row.created_at == old and row.updated_at > seen[-1]
            seen.append(row.updated_at)


async def test_the_times_of_a_class_of_its_own(path):
    """`updated_at` is esuls' if it is a `datetime`; `created_at` stays, of any type."""
    old = datetime(2000, 1, 1, tzinfo=UTC)
    Mine = make_dataclass("Mine", [("created_at", date, None), ("updated_at", datetime, None)], bases=(IdModel,))
    async with AsyncDB(path, "mine", Mine) as db:
        for write in (db.save(Mine("1", date(2020, 1, 1), old)), db.save(Mine("1", date(2021, 1, 1), old)),
                      db.save_batch([Mine("1", date(2021, 1, 1), old)]), db.update_fields("1", updated_at=old)):
            assert await write
            row = await db.get_by_id("1")
            assert row.created_at == date(2020, 1, 1) and row.updated_at > old
    Mine = make_dataclass("Mine", [("n", int, 0), ("updated_at", float, None)], bases=(IdModel,))
    async with AsyncDB(path, "floats", Mine) as db:
        for write, given in ((db.save(Mine("1", 1, 1.5)), 1.5), (db.update_fields("1", n=2), 1.5),
                             (db.update_fields("1", updated_at=2.5), 2.5), (db.update_many({"n": 3}, id="1"), 2.5),
                             (db.save_batch([Mine("1")]), None)):
            assert await write
            assert (await db.get_by_id("1")).updated_at == given


async def test_many_rows_without_a_unique_value(db):
    await db.save_batch([_Row(), _Row()])
    assert await db.count(email=None) == 2


async def test_what_is_unique_of_a_decimal(path):
    @dataclass
    class Price(IdModel):
        amount: Decimal | None = field(default=None, metadata={"unique": True})
        shop: str = ""
        net: Decimal | None = None
        __unique_together__ = [("shop", "net")]
    async with AsyncDB(path, "prices", Price) as db:
        assert await db.save(Price("1", Decimal("9.5"), "a", Decimal("9.5")))
        assert await db.save(Price("2", Decimal("9.50"), "a", Decimal("9.50")))
        assert await db.save(Price("3", Decimal("9.500"), "b"), on_conflict="amount")
        assert await db.count(amount=Decimal("9.5")) == 3
        cents = Decimal("0.01")
        for same in Price("4", Decimal("9.5").quantize(cents)), Price("4", None, "a", Decimal("9.500").quantize(cents)):
            with pytest.raises(sa_exc.IntegrityError, match="UNIQUE"):
                await db.save(same)


async def test_the_other_table_of_a_foreign_key(path):
    """Its `AsyncDB` has to be there when this one is created, also if that table already is."""
    Child = make_dataclass("Child", [("parent", str | None, field(default=None, metadata={
        "foreign_key": "rows.id"}))], bases=(IdModel,))
    with contextlib.closing(sqlite3.connect(path)) as other:
        other.execute("CREATE TABLE rows (id TEXT PRIMARY KEY NOT NULL, n INTEGER, name TEXT, email TEXT)")
    async with AsyncDB(path, "children", Child) as children:
        for call in (children.count, lambda: children.save(Child(), skip_errors=True)):
            with pytest.raises(sa_exc.NoReferencedTableError):
                await call()
        rows = AsyncDB(path, "rows", _Row)                      # made is enough
        assert await children.count() == 0
        with pytest.raises(sa_exc.IntegrityError, match="FOREIGN KEY"):
            await children.save(Child(parent="1"))
        await rows.save(_Row("1"))
        assert await children.save(Child(parent="1"))


@pytest.mark.parametrize("on_delete, left", [
    ("SET NULL", None), ("SET DEFAULT", None), ("RESTRICT", "refused"), (None, "refused")])
async def test_what_deleting_the_other_row_does(path, on_delete, left):
    metadata = {"foreign_key": "rows.id"} | ({"on_delete": on_delete} if on_delete else {})
    Child = make_dataclass("Child", [("parent", str | None, field(default=None, metadata=metadata))],
                           bases=(IdModel,))
    async with AsyncDB(path, "rows", _Row) as db, AsyncDB(path, "children", Child) as children:
        await db.save(_Row("1"))
        await children.save(Child("c", parent="1"))
        if left == "refused":
            with pytest.raises(sa_exc.IntegrityError, match="FOREIGN KEY"):
                await db.delete("1")
        else:
            assert await db.delete("1")
            assert (await children.get_by_id("c")).parent is left


async def test_which_fields_take_none(path):
    @dataclass(kw_only=True)
    class Row(IdModel):
        bare: int
        any: Any
        optional: int | None
        union: int | float
        other: int | str
        relaxed: int = field(metadata={"required": False})
        default: int = 0
    full = dict.fromkeys(["bare", "any", "optional", "union", "other", "relaxed", "default"], 1)
    async with AsyncDB(path, "nulls", Row) as db:
        for name in ("optional", "union", "other", "relaxed", "default"):
            assert await db.save(Row(**full | {name: None}), skip_errors=False)
        for name in ("bare", "any"):
            with pytest.raises(sa_exc.IntegrityError, match=f"NOT NULL constraint failed: nulls.{name}"):
                await db.save(Row(**full | {name: None}), skip_errors=False)


# ─── Types ───────────────────────────────────────────────────────────────

class _Word(enum.Enum):
    A = "a"


class _Level(enum.Enum):
    LOW, HIGH = 2, 10


class _Rate(enum.Enum):
    LOW, HIGH = 2.5, 10.5


@dataclass
class _Point:
    x: Decimal = Decimal(0)


ROME = timezone(timedelta(hours=2))
Money = NewType("Money", Decimal)
type Cash = Decimal
Day = NewType("Day", date)

# annotation, column, value, in the file, what comes back
TYPES = [
    (str, "TEXT", "a", "a", "a"),
    (str | None, "TEXT", "a", "a", "a"),
    (int, "INTEGER", 5, 5, 5),
    # Not checked against the annotation
    (int, "INTEGER", "5x", "5x", "5x"), (int, "INTEGER", "", "", ""),
    (int, "INTEGER", "05", 5, 5), (int, "INTEGER", " 5 ", 5, 5), (int, "INTEGER", "5.0", 5, 5),
    (str, "TEXT", 5, "5", "5"), (float, "FLOAT", "5", 5.0, 5.0),
    (bool, "BOOLEAN", 1, 1, True), (bool, "BOOLEAN", 0, 0, False),
    (date, "DATE", datetime(2026, 1, 1, 23, 30, tzinfo=UTC), "2026-01-01", date(2026, 1, 1)),
    (float, "FLOAT", 1.5, 1.5, 1.5),
    (float, "FLOAT", math.nan, None, None),
    (float, "FLOAT", math.inf, math.inf, math.inf),
    (bool, "BOOLEAN", True, 1, True),
    (int | float, "NUMERIC", 1.0, 1, 1),
    (int | float, "NUMERIC", 1.5, 1.5, 1.5),
    (Decimal, "TEXT", Decimal("9.50"), "9.50", Decimal("9.50")),
    (Money, "TEXT", Money(Decimal("9.50")), "9.50", Decimal("9.50")),
    (Cash, "TEXT", Decimal("9.50"), "9.50", Decimal("9.50")),
    (datetime, "TEXT", datetime(2026, 1, 1, 1, tzinfo=ROME), "2025-12-31T23:00:00+00:00",
     datetime(2025, 12, 31, 23, tzinfo=UTC)),
    (datetime, "TEXT", datetime(2026, 1, 1), "2026-01-01T00:00:00+00:00", datetime(2026, 1, 1, tzinfo=UTC)),
    (date, "DATE", date(2026, 1, 1), "2026-01-01", date(2026, 1, 1)),
    (Day, "TEXT", date(2026, 1, 1), "2026-01-01", date(2026, 1, 1)),
    (time, "TEXT", time(1, tzinfo=ROME), "01:00:00+02:00", time(1, tzinfo=ROME)),
    (uuid.UUID, "TEXT", uuid.UUID(int=10), str(uuid.UUID(int=10)), uuid.UUID(int=10)),
    (_Word, "TEXT", _Word.A, "a", _Word.A),
    (_Level, "TEXT", _Level.HIGH, "10", _Level.HIGH),
    (bytes, "BLOB", b"\0a", b"\0a", b"\0a"),
    (list[Decimal], "TEXT", [Decimal("1.50")], '["1.50"]', [Decimal("1.50")]),
    (dict[str, date], "TEXT", {"a": date(2026, 1, 1)}, '{"a": "2026-01-01"}', {"a": date(2026, 1, 1)}),
    (tuple[int, date], "TEXT", (1, date(2026, 1, 1)), '[1, "2026-01-01"]', [1, date(2026, 1, 1)]),
    (set[int], "TEXT", {1}, "[1]", [1]),
    (_Point, "TEXT", _Point(Decimal("1.5")), '{"x": "1.5"}', _Point(Decimal("1.5"))),
    (Any, "TEXT", {"a": [1]}, '{"a": [1]}', {"a": [1]}),
    (Literal["a", "b"], "TEXT", "a", '"a"', "a"),
    (Decimal | float, "TEXT", Decimal("1.5"), '"1.5"', "1.5"),                      # a known limit
    (date | datetime, "TEXT", date(2026, 1, 1), '"2026-01-01"', "2026-01-01"),
]


def _of(type_):
    return make_dataclass("Typed", [("v", type_, None)], bases=(IdModel,))


@pytest.mark.parametrize("type_, sql, value, stored, back", TYPES)
async def test_how_a_type_is_stored(path, type_, sql, value, stored, back):
    Typed = _of(type_)
    async with AsyncDB(path, "typed", Typed) as db:
        assert await db.save(Typed("1", value), skip_errors=False)
        got = (await db.get_by_id("1")).v
        assert (got, type(got)) == (back, type(back))
        assert str(got) == str(back)                # the digits, and the zone, too
        assert _sql(path, "SELECT v FROM typed") == [(stored,)]
        assert [kind for _, name, kind, *_ in _sql(path, "PRAGMA table_info(typed)") if name == "v"] == [sql]


@pytest.mark.parametrize("type_, value, error", [
    (_Word, "z", ValueError), (uuid.UUID, "z", ValueError),
    (Decimal, "z", sa_exc.StatementError), (date, "2026-01-01", sa_exc.StatementError),
    (datetime, "2026-01-01", sa_exc.StatementError), (int, 2**63, sa_exc.StatementError),
    (list, [object()], sa_exc.StatementError), (time, "10:00", sa_exc.StatementError),
    (time, datetime(2026, 1, 1), sa_exc.StatementError), (time, date(2026, 1, 1), sa_exc.StatementError),
    (datetime, time(10), sa_exc.StatementError),
    (float, "z", sa_exc.StatementError), (float, "", sa_exc.StatementError),
    (bool, "true", sa_exc.StatementError), (bool, 2, sa_exc.StatementError)])
async def test_what_a_type_refuses(path, type_, value, error):
    Typed = _of(type_)
    async with AsyncDB(path, "typed", Typed) as db:
        with pytest.raises(error):
            await db.save(Typed("1", value), skip_errors=False)
        if error is ValueError:
            with pytest.raises(ValueError):
                await db.save(Typed("1", value), skip_errors=True)
        else:
            assert await db.save(Typed("1", value), skip_errors=True) is False
        assert await db.count() == 0


@pytest.mark.parametrize("type_", [str, int, float, bool, Decimal, datetime, bytes, list])
async def test_a_memoryview_is_a_type_error(path, type_):
    Typed = _of(type_)
    async with AsyncDB(path, "typed", Typed) as db:
        with pytest.raises(TypeError):
            await db.save(Typed("1", memoryview(b"5")), skip_errors=True)


@pytest.mark.parametrize("type_, value", [(str, 2**63), (int, 2**63), (int, -2**70)])
async def test_a_filter_past_64_bits(path, type_, value):
    Typed = _of(type_)
    async with AsyncDB(path, "typed", Typed) as db:
        for filters in {"v": value}, {"v__gt": value}, {"v__in": [value]}:
            with pytest.raises(OverflowError):
                await db.count(**filters)


async def test_a_bool_takes_a_float_that_is_1_or_0(path):
    Typed = _of(bool)
    async with AsyncDB(path, "typed", Typed) as db:
        await db.save_batch([Typed("1", 1.0), Typed("2", 0.0)])
        assert [row.v for row in await db.find(order_by="id")] == [True, False]
        with pytest.raises(sa_exc.StatementError):
            await db.save(Typed("3", 1.5))


VALUES = [Decimal("1.5"), [1], {"a": 1}, uuid.UUID(int=1), time(1), date(2026, 1, 1), datetime(2026, 1, 1), 2**70,
          -2**63, "x", "05", str(uuid.UUID(int=1)), 5, 5.5, 1, 0, b"5", b"x", bytearray(b"x"), _Word.A, "a", object()]
AS_JSON = [("1.5", Decimal("1.5")), ([1], [1]), ({"a": 1}, {"a": 1}), ("x", "x"), (5, 5), (2**70, 2**70),
           ("01:00:00", time(1)), ("2026-01-01", date(2026, 1, 1)), ("b64:NQ==", b"5"), ("a", _Word.A)]
# What comes back of each value that a field takes, for the rows of the table "Takes too"
IN_TEXT = [("5", 5), ("5.5", 5.5), ("1", 1), ("0", 0), (str(-2**63), -2**63), ("x", "x"), ("05", "05"), ("a", "a"),
           (str(uuid.UUID(int=1)), str(uuid.UUID(int=1))), ("2026-01-01", date(2026, 1, 1)),
           ("2026-01-01 00:00:00", datetime(2026, 1, 1)), (b"5", b"5"), (b"x", b"x"), (b"x", bytearray(b"x"))]
IN_AN_INT = [(given if isinstance(given, (int, float)) else 5 if given == "05" else back, given)
             for back, given in IN_TEXT]
TAKES = [
    (str, IN_TEXT), (int, IN_AN_INT), (int | float, IN_AN_INT),
    (float, [(1.5, Decimal("1.5")), (2.0**70, 2**70), (-2.0**63, -2**63), (5.0, "05"), (5.0, 5), (5.5, 5.5),
             (1.0, 1), (0.0, 0), (5.0, b"5")]),
    (Decimal, [(Decimal("1.5"), Decimal("1.5")), (Decimal(2**70), 2**70), (Decimal(-2**63), -2**63),
               (Decimal(5), "05"), (Decimal(5), 5), (Decimal("5.5"), 5.5), (Decimal(1), 1), (Decimal(0), 0)]),
    (bool, [(True, 1), (False, 0)]),
    (date, [(date(2026, 1, 1), date(2026, 1, 1)), (date(2026, 1, 1), datetime(2026, 1, 1))]),
    (datetime, [(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 1))]), (time, [(time(1), time(1))]),
    (bytes, [(b"5", b"5"), (b"x", b"x"), (b"x", bytearray(b"x"))]),
    (uuid.UUID, [(uuid.UUID(int=1), uuid.UUID(int=1)), (uuid.UUID(int=1), str(uuid.UUID(int=1)))]),
    (_Word, [(_Word.A, _Word.A), (_Word.A, "a")]),
    (list, AS_JSON), (dict, AS_JSON), (Any, AS_JSON), (int | str, AS_JSON),
]


@pytest.mark.parametrize("type_, takes", TAKES, ids=[str(type_) for type_, _ in TAKES])
async def test_what_a_field_takes(path, type_, takes):
    """And that it refuses the rest, but for JSON, which refuses only what it cannot be."""
    Typed = _of(type_)
    error = ValueError if type_ in (uuid.UUID, _Word) else sa_exc.StatementError
    async with AsyncDB(path, "typed", Typed) as db:
        for back, given in takes:
            warned = type(given) in (date, datetime) and type_ in (str, int, int | float)
            with pytest.warns(DeprecationWarning, match="adapter") if warned else contextlib.nullcontext():
                assert await db.save(Typed("1", given), skip_errors=False)
            got = (await db.get_by_id("1")).v
            assert (got, type(got)) == (back, type(back)), given
        await db.delete("1")
        for given in [VALUES[-1]] if takes is AS_JSON else VALUES:
            if repr(given) not in [repr(taken) for _, taken in takes]:
                with pytest.raises(error):
                    await db.save(Typed("1", given), skip_errors=False)
        assert await db.count() == 0


async def test_nan_where_null_is_not_allowed(path):
    Typed = make_dataclass("Typed", [("v", float)], bases=(IdModel,), kw_only=True)
    async with AsyncDB(path, "typed", Typed) as db:
        with pytest.raises(sa_exc.IntegrityError, match="NOT NULL"):
            await db.save(Typed(v=math.nan), skip_errors=False)


@pytest.mark.parametrize("type_, in_order", [
    (str, ["Z", "a"]), (int | float, [2, 10.5]), (Decimal, [Decimal("9.50"), Decimal(10)]),
    (datetime, [datetime(2026, 1, 1, 1, tzinfo=ROME), datetime(2026, 1, 1, tzinfo=UTC)]),
    (time, [time(1, tzinfo=ROME), time(2, tzinfo=UTC), time(3, tzinfo=ROME)]),
    (_Level, [_Level.LOW, _Level.HIGH]), (_Rate, [_Rate.HIGH, _Rate.LOW]),      # as text
    (Money, [Decimal(9), Decimal(10)])])
async def test_how_a_type_is_compared(path, type_, in_order):
    Typed = _of(type_)
    async with AsyncDB(path, "typed", Typed) as db:
        await db.save_batch([Typed(str(n), value) for n, value in enumerate(in_order)][::-1])
        assert await _ids(db, order_by="v") == [str(n) for n in range(len(in_order))]
        assert await _ids(db, v__gt=in_order[0]) == [str(n) for n in range(1, len(in_order))]


async def test_how_many_digits_a_sum_has(path):
    Typed = _of(Decimal)
    async with AsyncDB(path, "typed", Typed) as db:
        for zeros, exact in ((999, True), (1000, False)):
            big = Decimal("1" + "0" * zeros)
            await db.save_batch([Typed("1", big), Typed("2", Decimal(1))])
            total = (await db.aggregate(sum="v"))[0]["sum_v"]
            assert (str(total) == "1" + "0" * (zeros - 1) + "1") is exact


async def test_equal_values_written_in_two_ways(path):
    Typed = make_dataclass("Typed", [("money", Decimal, None), ("at", datetime, None), ("on", date, None),
                                     ("key", uuid.UUID, None), ("clock", time, None)], bases=(IdModel,))
    key = uuid.UUID(int=10)
    async with AsyncDB(path, "typed", Typed) as db:
        await db.save(Typed("1", Decimal("9.50"), datetime(2026, 1, 1, tzinfo=UTC), date(2026, 1, 1), key))
        assert await db.exists(money=Decimal("9.5")) and await db.exists(money=9.5)
        assert await db.exists(at=datetime(2026, 1, 1, 2, tzinfo=ROME)) and await db.exists(at=datetime(2026, 1, 1))
        await db.save(Typed("3", clock=time(1, tzinfo=ROME)))
        assert await db.exists(clock=time(1, tzinfo=ROME))
        assert not await db.exists(clock=time(1)) and not await db.exists(clock=time(1, tzinfo=UTC))
        assert not await db.exists(clock=datetime(2026, 1, 1, 1, tzinfo=ROME).astimezone(UTC).timetz())
        # Known limits
        assert await db.exists(on=date(2026, 1, 1)) and not await db.exists(on=datetime(2026, 1, 1))
        assert await db.exists(key=key) and not await db.exists(key=str(key).upper())
        await db.save(Typed("2", key=str(key).upper()))
        assert not await db.exists(id="2", key=key)


def test_what_to_dict_and_from_dict_do_not_do():
    """Of the rest: test_db_audit_values.py, test_to_dict_from_dict_survive_json."""
    Typed = make_dataclass("Typed", [("some", set[int], None), ("pair", tuple[int, date], None),
                                     ("either", Decimal | float, None)], bases=(IdModel,))
    data = Typed("1", {1}, (1, date(2026, 1, 1)), Decimal("1.5")).to_dict()
    assert data == {"id": "1", "some": [1], "pair": [1, "2026-01-01"], "either": "1.5"}
    assert Typed.from_dict(data) == Typed("1", [1], [1, date(2026, 1, 1)], "1.5")
    assert not hasattr(_Point, "from_dict") and not hasattr(_Point(), "to_dict")


# ─── Reading ─────────────────────────────────────────────────────────────

async def test_a_row_is_a_new_object(db):
    await db.save(_Row("1", n=1))
    row = await db.get_by_id("1")
    row.n = 2
    assert (await db.get_by_id("1")).n == 1
    assert await db.fetch_all() == [_Row("1", n=1)] and await db.get_by_id("2") is None


@pytest.mark.parametrize("filters, found", [
    ({"name": None}, "4"), ({"name__neq": None}, "123"), ({"name__neq": "ab"}, "23"),
    ({"name__is_null": True}, "4"), ({"name__is_null": False}, "123"),
    ({"name__not_null": True}, "123"), ({"name__not_null": False}, "4"),
    ({"name__in": ["ab", None]}, "1"), ({"name__in": ("ab", "AC")}, "12"),
    ({"name__in": []}, ""), ({"name__not_in": []}, "1234"),
    ({"name__not_in": ["ab"]}, "23"), ({"name__not_in": ["ab", None]}, ""),
    ({"name__like": "a_"}, "12"), ({"name__like": "É%"}, "3"), ({"name__like": "é%"}, ""),
    ({"n__gte": 2, "n__lt": 4}, "23"), ({"n__between": (2, 3)}, "23"), ({"n__eq": 1}, "1"),
    ({"n__in": range(3, 5000)}, "34"),
])
async def test_what_a_filter_finds(db, filters, found):
    await db.save_batch([_Row("1", 1, "ab"), _Row("2", 2, "AC"), _Row("3", 3, "Éd"), _Row("4", 4)])
    assert await _ids(db, **filters) == list(found)


@pytest.mark.parametrize("type_, value, pattern", [
    (int, 15, "1%"), (float, 1.5, "1.%"), (date, date(2026, 12, 3), "2026-12%"),
    (uuid.UUID, uuid.UUID(int=10), "%-%a"), (_Word, _Word.A, "A"), (list[str], ["ab"], '%"ab"%')])
async def test_like_reads_the_text_of_the_file(path, type_, value, pattern):
    Typed = _of(type_)
    async with AsyncDB(path, "typed", Typed) as db:
        await db.save(Typed("1", value))
        assert await db.count(v__like=pattern) == 1 and await db.count(v__like="x" + pattern) == 0


@pytest.mark.parametrize("type_", [Literal["ab", "b"], int | str, Any])
async def test_like_reads_no_quotes_of_a_text_kept_as_json(path, type_):
    Typed = _of(type_)
    async with AsyncDB(path, "typed", Typed) as db:
        await db.save_batch([Typed("1", "ab"), Typed("2", "b")])
        assert _sql(path, "SELECT v FROM typed ORDER BY id") == [('"ab"',), ('"b"',)]
        assert await _ids(db, v__like="a%") == ["1"] and await _ids(db, v__like="%b") == ["1", "2"]
        assert await _ids(db, v__like='"%') == []


@pytest.mark.parametrize("type_, pattern", [
    (datetime, "2026-12%"), (time, "10%"), (Decimal, "9%"), (bytes, "a%")])
async def test_where_like_is_an_error(path, type_, pattern):
    Typed = _of(type_)
    async with AsyncDB(path, "typed", Typed) as db:
        with pytest.raises(sa_exc.StatementError):
            await db.find(v__like=pattern)


async def test_a_month(path):
    Typed = make_dataclass("Typed", [("at", datetime, None)], bases=(IdModel,))
    async with AsyncDB(path, "typed", Typed) as db:
        await db.save_batch([Typed(str(n), at) for n, at in enumerate([
            datetime(2026, 11, 30, 23, 59), datetime(2026, 12, 1), datetime(2026, 12, 31, 23, 59),
            datetime(2027, 1, 1)])])
        assert await _ids(db, at__gte=datetime(2026, 12, 1), at__lt=datetime(2027, 1, 1)) == ["1", "2"]


async def test_how_many_values_in_takes(path):
    """Of any type but `bytes`, more than SQLite takes variables: 32766 if nobody raised it."""
    Typed = make_dataclass("Typed", [("raw", bytes, None), ("n", int, None), ("name", str, None),
                                     ("at", datetime, None), ("money", Decimal, None)], bases=(IdModel,))
    with contextlib.closing(sqlite3.connect(":memory:")) as other:
        most = other.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
    start = datetime(2026, 1, 1)
    async with AsyncDB(path, "typed", Typed) as db:
        await db.save(Typed("1", b"1", 1, "1", start, Decimal(1)))
        assert await db.count(raw__in=[b"%d" % n for n in range(32766)]) == 1
        with pytest.raises(sa_exc.OperationalError, match="too many SQL variables"):
            await db.count(raw__in=[b"1"] * (most + 1))
        many = range(most + 1)
        for filters in ({"n__in": many}, {"name__in": [str(n) for n in many]},
                        {"at__in": [start] * (most + 1)}, {"money__in": [Decimal(1)] * (most + 1)}):
            assert await db.count(**filters) == 1


async def test_what_a_filter_refuses(db):
    for wrong in ({"zz": 1}, {"n__zz": 1}, {"n__between": 1}, {"order_by": "zz"}):
        with pytest.raises(ValueError):
            await db.find(**wrong)
    for one in "ab", b"ab":
        with pytest.raises(sa_exc.ArgumentError):
            await db.find(name__in=one)


async def test_a_column_named_as_a_parameter(path):
    Row = make_dataclass("Row", [("limit", int, 0), ("max_retries", int, 0)], bases=(IdModel,))
    async with AsyncDB(path, "named", Row) as db:
        await db.save_batch([Row("1", 5, 7), Row("2", 6, 8)])
        assert await _ids(db, limit__eq=5) == ["1"] and await _ids(db, limit=1) == ["1"]
        assert await db.update_fields("1", max_retries=9) and (await db.get_by_id("1")).max_retries == 9
        assert await db.delete_many(max_retries=8) == 1 and await _ids(db) == ["1"]


async def test_where_the_rows_without_a_value_come(db):
    await db.save_batch([_Row("1", name="a"), _Row("2"), _Row("3", name="b")])
    assert await _ids(db, order_by="name") == ["2", "1", "3"]
    assert await _ids(db, order_by="-name") == ["3", "1", "2"]
    assert await _ids(db, limit=0) == [] and await _ids(db, limit=None, offset=1) == ["2", "3"]
    assert await _ids(db, limit=None, offset=0) == ["1", "2", "3"] and await _ids(db, limit=1, offset=1) == ["2"]


async def test_what_aggregate_gives(db):
    await db.save_batch([_Row("1", 1, "a"), _Row("2", 2, "a"), _Row("3", 6, "b")])
    assert await db.aggregate(group_by=["name"], count=True, count_distinct="n", sum=["n"], avg="n", min="n",
                              max="n", order_by="-count", limit=1) == [
        {"name": "a", "count": 2, "count_distinct_n": 2, "sum_n": 3, "avg_n": 1.5, "min_n": 1, "max_n": 2}]
    assert await db.aggregate(group_by="name", count=True, name="zz") == []
    assert await db.aggregate(count=True, sum="n", name="zz") == [{"count": 0, "sum_n": None}]
    assert await db.aggregate(count=True, having={"count__gt": 3}) == []
    assert await db.aggregate(count=True, limit=0) == []
    with pytest.raises(ValueError):
        await db.aggregate(group_by="name")
    with pytest.raises(ValueError):
        await db.aggregate(count=True, having={"n__gt": 1})


async def test_a_stream_gives_the_rows_of_when_it_began(db):
    await db.save_batch([_Row(str(n)) for n in range(100)])
    rows = db.stream(batch_size=5, order_by="id")
    seen = [await anext(rows)]
    assert await db.delete_many(id__neq=None) == 100
    seen += [row async for row in rows]
    assert len(seen) == 100
    with pytest.raises(ValueError):
        await anext(db.stream(batch_size=0))


async def test_a_read_only_block_is_one_moment_of_the_file(db):
    async with db.transaction(read_only=True) as conn:
        await db.save(_Row("1"))                                # before the first read
        for n in range(1, 4):
            assert (await conn.execute(text("SELECT count(*) FROM rows"))).scalar_one() == 1
            assert await db.count() == len(await db.find()) == n
            await db.save(_Row(str(n + 1)))
        with pytest.raises(sa_exc.OperationalError, match="readonly"):
            await conn.execute(text("DELETE FROM rows"))
    assert await db.count() == 4


@pytest.mark.parametrize("end", [
    lambda conn: conn.commit(), lambda conn: conn.rollback(), *(
        lambda conn, sql=sql: conn.execute(text(sql)) for sql in ("COMMIT", "END", "ROLLBACK"))],
    ids=["commit()", "rollback()", "COMMIT", "END", "ROLLBACK"])
async def test_a_read_only_block_is_not_ended_early(db, end):
    async with db.transaction(read_only=True) as conn:
        async def _count():
            return (await conn.execute(text("SELECT count(*) FROM rows"))).scalar_one()
        assert await _count() == 0
        await db.save(_Row("1"))
        assert await _count() == 0
        with pytest.raises(sa_exc.InvalidRequestError):
            await end(conn)
        with conn.begin_nested():
            assert await _count() == 0
        assert await _count() == 0
    async with db.transaction(read_only=True) as conn:
        with conn.begin():
            assert await _count() == 1
        with pytest.raises(sa_exc.InvalidRequestError):
            await _count()
    async with db.transaction(read_only=True) as conn:
        assert await _count() == 1
        await db.save(_Row("2"))
        assert await _count() == 1
        conn.connection.dbapi_connection.executescript("BEGIN")     # which commits first
        assert await _count() == 2


async def test_sql_gives_the_values_of_the_file(path):
    Typed = make_dataclass("Typed", [("money", Decimal, None), ("at", datetime, None)], bases=(IdModel,))
    async with AsyncDB(path, "typed", Typed) as db:
        await db.save(Typed("1", Decimal("9.50"), datetime(2026, 1, 1, tzinfo=UTC)))
        async with db.transaction(read_only=True) as conn:
            row = (await conn.execute(text("SELECT money, at FROM typed"))).one()
    assert tuple(row) == ("9.50", "2026-01-01T00:00:00+00:00")


# ─── What holds the event loop ───────────────────────────────────────────

@dataclass
class _Indexed(IdModel):
    name: str | None = field(default=None, metadata={"index": True})
    rank: int = field(default=0, metadata={"index": True})
    money: Decimal = field(default=Decimal(0), metadata={"index": True})
    email: str | None = field(default=None, metadata={"unique": True})
    other: str = ""
    cents: Decimal | None = field(default=None, metadata={"unique": True})


async def _all(rows) -> list:
    return [row async for row in rows]


THOUSAND = [str(n) for n in range(1001)]
ON_THE_LOOP = {
    "id": lambda db: db.get_by_id("1"),
    "id and another": lambda db: db.find(id="1", other="x"),
    "1000 ids": lambda db: db.find(id__in=THOUSAND[:1000]),
    "a tuple of ids": lambda db: db.find(id__in=("1", "2")),
    "a set of ids": lambda db: db.find(id__in={"1", "2"}),
    "unique": lambda db: db.find_columns(["name"], email="x"),
    "index, limit": lambda db: db.find(name="a", limit=600, offset=400),
    "unique, None, limit": lambda db: db.find(email=None, limit=10),
    "unique, None, count": lambda db: db.count(email=None),
    "find_one": lambda db: db.find_one(name="a"),
    "count": lambda db: db.count(name="a"),
    "exists": lambda db: db.exists(name="a"),
    "exists()": lambda db: db.exists(),
    "limit": lambda db: db.find(limit=1000),
    "limit, ordered": lambda db: db.find(limit=10, order_by="-name"),
    "save": lambda db: db.save(_Indexed("1")),
    "update_fields": lambda db: db.update_fields("1", rank=1),
    "delete": lambda db: db.delete("1"),
    "update_many": lambda db: db.update_many({"rank": 1}, id="1"),
    "delete_many": lambda db: db.delete_many(email="x"),
}
IN_A_THREAD = {
    "1001 ids": lambda db: db.find(id__in=THOUSAND),
    "a dict of ids": lambda db: db.find(id__in={"1": 1}),
    "a generator of ids": lambda db: db.find(id__in=(id for id in ("1", "2"))),
    "aggregate, id": lambda db: db.aggregate(count=True, id="1"),
    "aggregate, limit": lambda db: db.aggregate(count=True, limit=1),
    "stream, id": lambda db: _all(db.stream(id="1")),
    "unique Decimal": lambda db: db.find(cents=1),
    "index, no limit": lambda db: db.find(name="a"),
    "unique, None": lambda db: db.find(email=None),
    "unique, None, and another": lambda db: db.find_one(email=None, other="x"),
    "index, long limit": lambda db: db.find(name="a", limit=600, offset=401),
    "index, ordered": lambda db: db.find(name="a", limit=10, order_by="rank"),
    "two filters": lambda db: db.find(name="a", rank=0, limit=10),
    "no index": lambda db: db.find_one(other="a"),
    "a range": lambda db: db.find(rank__gt=1, limit=5),
    "Decimal": lambda db: db.find(money=1, limit=5),
    "count()": lambda db: db.count(),
    "ordered without index": lambda db: db.find(limit=10, order_by="other"),
    "two orders": lambda db: db.find(limit=10, order_by=["name", "rank"]),
    "find()": lambda db: db.find(),
    "aggregate": lambda db: db.aggregate(count=True),
    "save_batch": lambda db: db.save_batch([_Indexed("1")]),
    "update_many": lambda db: db.update_many({"rank": 1}, name="a"),
    "delete_many": lambda db: db.delete_many(name="a"),
    "update_many, None": lambda db: db.update_many({"rank": 1}, email=None),
}


@pytest.fixture
def held(monkeypatch):
    """Whether a call runs its SQL on the thread of the event loop.

    A slow disk sends the writes to a thread, and this one may be slow just now: the clock that
    times it stands still, but for `held.later(seconds)` and for the statements in `held.lasts`,
    seconds by their first word. And no fsync begins by itself in the background."""
    seen, now = [], [1000.0]
    real = db_cli._register_decimal_sql

    def _runs(sql):
        seen.append((threading.get_ident(), sql))
        _held.later(_held.lasts.get(sql.split()[0], 0))

    def _later(seconds):
        now[0] += seconds

    def _traced(dbapi):
        real(dbapi)
        dbapi.set_trace_callback(_runs)
    monkeypatch.setattr(db_cli, "_register_decimal_sql", _traced)
    for part in checkpoints, fsync, writes:
        monkeypatch.setattr(part, "monotonic", lambda: now[0])
    monkeypatch.setattr(db_cli, "_SYNC_FRAMES", 10**9)

    async def _held(call, *verbs, of=""):
        seen.clear()
        await call()
        here = {thread == threading.get_ident() for thread, sql in seen
                if sql.lstrip()[:6].upper() in (verbs or ("SELECT", "INSERT", "UPDATE", "DELETE")) and of in sql}
        assert len(here) == 1
        return here.pop()
    _held.lasts, _held.later = {}, _later
    return _held


async def test_which_calls_hold_the_event_loop(path, held):
    async with AsyncDB(path, "indexed", _Indexed) as db:
        await db.save_batch([_Indexed(str(n), name="a") for n in range(20)])
        await db.find(limit=1)
        for calls, on_the_loop in ((ON_THE_LOOP, True), (IN_A_THREAD, False)):
            for name, call in calls.items():
                assert await held(lambda call=call: call(db)) is on_the_loop, name
        async with db.transaction() as conn:
            assert await held(lambda: conn.execute(text("SELECT count(*) FROM indexed WHERE other = 'a'")))
        async with AsyncDB(path, "new", _Indexed) as new, db.transaction() as conn:
            await new.save(_Indexed("1", name="a"), conn=conn)
            for name, call in IN_A_THREAD.items():
                if not name.startswith(("save", "update", "delete")):
                    assert await held(lambda call=call: call(new), of="FROM new"), name


WRITES_OF_ONE_ROW = {
    "save": lambda db, **k: db.save(_Indexed("1"), **k),
    "update_fields": lambda db, **k: db.update_fields("1", rank=1, **k),
    "update_many": lambda db, **k: db.update_many({"rank": 1}, id="1", **k),
    "delete": lambda db, **k: db.delete("1", **k),
    "delete_many": lambda db, **k: db.delete_many(id="1", **k),
}


@pytest.mark.parametrize("mode", ["NORMAL", "FULL"])
async def test_where_the_writes_run(path, held, mode):
    def _rows(many):
        return [_Indexed(str(n)) for n in range(many)]
    writes = "INSERT", "UPDATE", "DELETE"
    async with AsyncDB(path, "indexed", _Indexed, synchronous=mode) as db:
        await db.save(_Indexed("1"))
        for name, call in WRITES_OF_ONE_ROW.items():
            assert await held(lambda call=call: call(db), *writes) is (mode == "NORMAL"), name
            async with db.transaction() as conn:
                assert await held(lambda call=call, conn=conn: call(db, conn=conn), *writes), name
        async with db.transaction() as conn:
            for write, most in ((db.save_batch, 1000), (db.save_each, 10)):
                assert await held(lambda write=write, most=most: write(_rows(most), conn=conn), *writes)
                assert not await held(
                    lambda write=write, most=most: write(_rows(most + 1), conn=conn), *writes)


async def test_on_a_slow_disk_the_writes_leave_the_loop(path, held, monkeypatch):
    """And the end of a block, not the writes in it."""
    assert (db_cli._YIELD_EVERY, db_cli._SLOW_DISK, db_cli._DISK_CALM) == (0.010, 0.050, 10)
    began, go, timed = threading.Event(), threading.Event(), db_cli._timed_fsync

    def _fsync(*args):
        began.set()
        assert go.wait(60)
    monkeypatch.setattr(db_cli, "_fsync_wal", _fsync)

    @contextlib.contextmanager
    def _in_the_background():
        began.clear()
        go.clear()
        thread = threading.Thread(target=db_cli._sync_wal, args=(db._file.opened, b"", 1))
        thread.start()
        try:
            assert began.wait(60)
            yield
        finally:
            go.set()
            thread.join()

    async def _block():
        async with db.transaction() as conn:
            await db.save(_Indexed("1"), conn=conn)

    async def _on_the_loop():
        assert await held(_block, "INSERT")
        ran = {await held(_block, "COMMIT")}
        for call in WRITES_OF_ONE_ROW.values():
            ran.add(await held(lambda call=call: call(db), "INSERT", "UPDATE", "DELETE"))
        assert len(ran) == 1
        return ran.pop()

    async def _for_10_s():
        """Off the loop, and then on it again."""
        for later, on_the_loop in (0, False), (9.9, False), (0.2, True):
            held.later(later)
            assert await _on_the_loop() is on_the_loop

    async with AsyncDB(path, "indexed", _Indexed) as db:
        assert await _on_the_loop()
        # A COMMIT, with the point writes that it saves...
        statement = {"INSERT": 0.011, "UPDATE": 0.011, "DELETE": 0.011}
        for name in "save", "update_fields", "delete":
            await db.save(_Indexed("1"))
            held.lasts |= dict.fromkeys(statement, 0.009)
            await WRITES_OF_ONE_ROW[name](db)
            held.lasts.clear()
            assert await _on_the_loop(), name
            await db.save(_Indexed("1"))
            held.lasts |= statement
            await WRITES_OF_ONE_ROW[name](db)
            held.lasts.clear()
            await _for_10_s()
        # ... all of those that waited together...
        async with contextlib.AsyncExitStack() as stack:
            await stack.enter_async_context(_held(db))
            saves = [asyncio.create_task(db.save(_Indexed(str(n)))) for n in range(3)]
            await asyncio.sleep(0)
            held.lasts["INSERT"] = 0.004
        await asyncio.gather(*saves)
        held.lasts.clear()
        await _for_10_s()
        # ... and by itself of the other writes, and of a block.
        for name, call in {"update_many": WRITES_OF_ONE_ROW["update_many"],
                           "delete_many": WRITES_OF_ONE_ROW["delete_many"],
                           "expression": lambda db: db.update_fields("1", rank=db.col("rank") + 1),
                           "save_batch": lambda db: db.save_batch([_Indexed("1")]),
                           "save_each": lambda db: db.save_each([_Indexed("1")]),
                           "block": lambda db: _block()}.items():
            await db.save(_Indexed("1"))
            held.lasts |= statement
            await call(db)
            held.lasts.clear()
            assert await _on_the_loop(), name
            await db.save(_Indexed("1"))
            held.lasts["COMMIT"] = 0.011
            await call(db)
            held.lasts.clear()
            await _for_10_s()
        # The first fsync, one after a fast one, and one after a slow one.
        with _in_the_background():
            assert not await _on_the_loop()
        assert await _on_the_loop()
        with _in_the_background():
            assert await _on_the_loop()
            held.later(0.049)
            assert await _on_the_loop()
            held.later(0.002)
            assert not await _on_the_loop()
        await _for_10_s()
        with _in_the_background():
            assert not await _on_the_loop()
        assert await _on_the_loop()
        # The making of a table; and the opening of a file, new and then not.
        for lasts, on_the_loop in (0.049, True), (0.051, False):
            async with AsyncDB(path, f"made_in_{int(lasts * 1000)}_ms", _Indexed) as other:
                held.lasts["COMMIT"] = lasts
                await other.count()
                held.lasts.clear()
                assert await _on_the_loop() is on_the_loop
    monkeypatch.setattr(db_cli, "_timed_fsync", lambda file, fn, *args: timed(
        file, lambda: (held.later(0.051 * (fn.__name__ == "_switch")), fn(*args))[1]))
    for _ in range(2):
        async with AsyncDB(path.with_name("new.db"), "indexed", _Indexed) as db:
            await db.count()
            await _for_10_s()


async def test_a_delete_that_looks_for_what_refers_to_it(path, held):
    """In a thread if it has to read a table, or if it takes many rows with it."""
    def _child(**metadata):
        return make_dataclass("Child", [("parent", str | None, field(default=None, metadata={
            "foreign_key": "rows.id", "on_delete": "CASCADE", **metadata}))], bases=(IdModel,))
    for name, metadata, on_the_loop in (("with", {"index": True}, True), ("without", {}, False)):
        file = path.with_name(f"{name}.db")
        Child = _child(**metadata)
        async with AsyncDB(file, "rows", _Row) as db, AsyncDB(file, "children", Child) as children:
            await db.save_batch([_Row("1"), _Row("2")])
            await children.save_batch([Child(parent="2") for _ in range(500)])
            assert await held(lambda db=db: db.delete("1"), "DELETE") is on_the_loop
            assert await held(lambda db=db: db.delete("2"), "DELETE") is False
            assert await children.count() == 0


async def test_a_loop_of_short_calls_lets_the_others_run(db):
    """But for one of `conn.execute()`, that has to do it by itself."""
    others = 0

    async def _other():
        nonlocal others
        while True:
            others += 1
            await asyncio.sleep(0)

    async def _steps(call):
        """How many the other task takes in 40 calls, of 40 ms at least."""
        before = others
        for n in range(40):
            clock.sleep(0.001)
            await call(n)
        return others - before
    await db.save(_Row("0"))            # the table is prepared in a thread: that is a step too
    task = asyncio.create_task(_other())
    await asyncio.sleep(0)
    try:
        assert await _steps(lambda n: db.save(_Row(str(n)))) >= 2
        assert await _steps(lambda n: db.get_by_id("1")) >= 2
        async with db.transaction() as conn:
            async def _select(n):
                await conn.execute(text("SELECT 1"))

            async def _select_and_step(n):
                await _select(n)
                await asyncio.sleep(0)
            assert await _steps(lambda n: db.save(_Row(str(n)), conn=conn)) >= 2
            assert await _steps(_select) == 0
            assert await _steps(_select_and_step) == 40
    finally:
        task.cancel()


# ─── Writing ─────────────────────────────────────────────────────────────

async def test_a_write_that_returned_is_seen_by_everyone(db, path):
    for write in (db.save(_Row("1")), db.save_batch([_Row("2")]), db.save_each([_Row("3")]),
                  db.delete("1"), db.update_many({"n": 5}, id="2"), db.update_fields("3", n=5)):
        assert await write == 1
    assert _sql(path, "SELECT id, n FROM rows ORDER BY id") == [("2", 5), ("3", 5)]


async def test_what_an_error_leaves(path, log):
    @dataclass
    class Parent(IdModel):
        n: int = 0
        __table_constraints__ = ["CHECK (n < 10)"]
    Child = make_dataclass("Child", [("parent", str | None, field(default=None, metadata={
        "foreign_key": "parents.id"}))], bases=(IdModel,))
    async with AsyncDB(path, "parents", Parent) as db, AsyncDB(path, "children", Child) as children:
        assert await db.save_batch([Parent("1", 1), Parent("2", 5)]) == 2
        await children.save(Child(parent="2"))

        assert await db.save(Parent("3", 10), skip_errors=True) is False
        assert len(_logged(log, "WARNING")) == 1
        for wrong in (db.save(Parent("3", 10)), db.save_batch([Parent("3"), Parent("4", 10)]),
                      db.update_fields("1", n=10), db.update_many({"n": db.col("n") + 6}, id__neq=None),
                      db.delete("2"), db.delete_many(id__neq=None)):
            with pytest.raises(sa_exc.IntegrityError):
                await wrong
        assert await db.fetch_all() == [Parent("1", 1), Parent("2", 5)]

        assert await db.save_each([Parent("3"), Parent("4", 10), Parent("5")]) == 2
        assert len(_logged(log, "WARNING")) == 2
        assert await _ids(db) == ["1", "2", "3", "5"]


async def test_the_row_that_save_replaces(path):
    @dataclass
    class Seat(IdModel):
        room: str = ""
        place: int = 0
        who: str = "nobody"
        __unique_together__ = [("room", "place")]
    async with AsyncDB(path, "seats", Seat) as db:
        await db.save(Seat("1", "a", 1, who="Alice"))
        assert await db.save(Seat("2", "a", 1), on_conflict=("room", "place"))
        assert await db.fetch_all() == [Seat("1", "a", 1, who="nobody")]        # the default too
        with pytest.raises(ValueError, match="on_conflict"):
            await db.save(Seat("1"), on_conflict="who")


async def test_a_primary_key_of_two_columns(path):
    @dataclass
    class Seat:
        room: str = field(metadata={"primary_key": True})
        place: int = field(metadata={"primary_key": True})
        who: str = ""
    seat, key = Seat("a", 1, "Alice"), ("room", "place")
    async with AsyncDB(path, "seats", Seat) as db:
        assert await db.save(seat, on_conflict=key) and await db.save_batch([seat], on_conflict=key) == 1
        assert await db.save_each([seat], on_conflict=key) == 1
        for call in (db.save(seat), db.save_batch([seat]), db.save_each([seat]), db.get_by_id("a"),
                     db.update_fields("a", who="Bob"), db.delete("a")):
            with pytest.raises(ValueError, match="primary key"):
                await call
        assert await db.find_one(room="a", place=1) == seat
        assert await db.update_many({"who": "Bob"}, room="a", place=1) == 1
        assert await db.delete_many(room="a", place=1, who="Bob") == 1


async def test_a_unique_of_the_constraints_is_no_on_conflict(path):
    Tag = make_dataclass("Tag", [("name", str, "")], bases=(IdModel,),
                         namespace={"__table_constraints__": ["UNIQUE (name)"]})
    async with AsyncDB(path, "tags", Tag) as db:
        await db.save(Tag("1", "a"))
        with pytest.raises(sa_exc.IntegrityError, match="UNIQUE"):
            await db.save(Tag("2", "a"))
        with pytest.raises(ValueError, match="on_conflict"):
            await db.save(Tag("2", "a"), on_conflict="name")


async def test_the_object_you_pass_is_not_changed(path):
    """Nor its times, nor an id that is missing."""
    @dataclass
    class Row(BaseModel):
        email: str | None = field(default=None, metadata={"unique": True})
    old = datetime(2000, 1, 1, tzinfo=UTC)
    async with AsyncDB(path, "objects", Row) as db:
        for given in (True, False):
            for n, write in enumerate((
                    lambda item: db.save(item), lambda item: db.save(item, on_conflict="email"),
                    lambda item: db.save_batch([item]), lambda item: db.save_each([item]))):
                values = str(n) if given else None, old, old, f"{given} {n}"
                item = Row(*values)
                assert await write(item) and item == Row(*values)
                row = await db.find_one(email=item.email)
                assert row.id is not None and row.updated_at > old == row.created_at


async def test_the_new_id_of_a_row(path):
    Row = make_dataclass("Row", [("n", int, 0)], bases=(IntIdModel,))
    async with AsyncDB(path, "numbered", Row) as db:
        await db.save_batch([Row(), Row()])
        item = Row(n=7)
        async with db.transaction() as conn:
            await db.save(item, conn=conn)
            new = (await conn.execute(text("SELECT last_insert_rowid()"))).scalar_one()
        assert item.id is None and (await db.get_by_id(new)).n == 7


async def test_the_id_after_a_row_is_replaced(path):
    Row = make_dataclass("Row", [("n", int, 0)], bases=(IntIdModel,))

    async def _last(conn):
        return (await conn.execute(text("SELECT last_insert_rowid()"))).scalar_one()
    async with AsyncDB(path, "numbered", Row) as db:
        await db.save_batch([Row(), Row()])
    async with AsyncDB(path, "numbered", Row) as db, AsyncDB(path, "others", Row) as others:
        async with db.transaction() as conn:
            assert await db.save(Row(2, n=8), conn=conn) and await _last(conn) == 0
            await others.save(Row(9), conn=conn)
            assert await db.save(Row(2, n=9), conn=conn) and await _last(conn) == 9
            assert await db.save(Row(), conn=conn) and await _last(conn) == 3
            assert await db.save(Row(1, n=9), conn=conn) and await _last(conn) == 3


async def test_writing_every_row_has_to_be_said(db):
    await db.save(_Row("1"))
    with pytest.raises(ValueError):
        await db.update_many({"n": 1})
    with pytest.raises(ValueError):
        await db.delete_many()
    assert await db.update_many({"n": 1}, id__neq=None) == 1


async def test_a_write_of_no_values(db):
    await db.save(_Row("1"))
    assert await db.update_fields("1") is False
    assert await db.update_many({}, id="1") == await db.update_many({}) == 0
    assert await db.save_batch([]) == await db.save_each([]) == 0


async def test_no_update_is_lost(db):
    await db.save(_Row("1"))
    await asyncio.gather(*[db.update_fields("1", n=db.col("n") + 1) for _ in range(50)])
    assert (await db.get_by_id("1")).n == 50


# ─── Errors ──────────────────────────────────────────────────────────────

async def test_the_kinds_of_errors(db):
    """A full disk: test_db_audit.py, test_a6_a_full_disk_says_so_with_an_sqlalchemy_error."""
    assert issubclass(sa_exc.IntegrityError, sa_exc.StatementError)
    assert issubclass(sa_exc.OperationalError, sa_exc.StatementError)
    async with db.transaction(read_only=True) as conn:
        with pytest.raises(sa_exc.OperationalError, match="syntax error"):
            await conn.execute(text("SELEC"))
    for call in (db.save_batch([_Row("1", n=2**63)]), db.update_many({"n": 2**63}, id="1"), db.find(n=2**63)):
        with pytest.raises(OverflowError):
            await call
    for call in (db.save(_Row("1", n=2**63), skip_errors=False), db.update_fields("1", n=2**63)):
        with pytest.raises(sa_exc.StatementError, match="OverflowError"):
            await call
    for value in Decimal(1), [1]:
        for call in (db.save_batch([_Row("1", name=value)]), db.save(_Row("1", n=value), skip_errors=False)):
            with pytest.raises(sa_exc.ProgrammingError):
                await call
    assert issubclass(sa_exc.ProgrammingError, sa_exc.StatementError)


async def test_an_object_of_another_class(db):
    other = _Point()
    assert await db.save(other, skip_errors=True) is False
    assert await db.save_each([other, _Row("1")]) == 1
    with pytest.raises(TypeError):
        await db.save_batch([_Row("2"), other])
    with pytest.raises(TypeError):
        await db.save(other)
    assert await _ids(db) == ["1"]


async def test_save_raises_if_the_table_cannot_be_prepared(tmp_path, path, monkeypatch):
    """With `skip_errors=True` too."""
    with contextlib.closing(sqlite3.connect(path)) as other:
        other.execute("CREATE TABLE rows (id TEXT PRIMARY KEY, n TEXT, name TEXT, email TEXT)")
    async with AsyncDB(path, "rows", _Row, strict_schema=True) as db:
        with pytest.raises(RuntimeError, match="strict_schema"):
            await db.save(_Row(), skip_errors=True)

    with monkeypatch.context() as patched, _locked(path):
        patched.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.1)
        async with AsyncDB(path, "new", _Row) as db:
            for call in (db.save(_Row(), skip_errors=True), db.count()):        # a read too
                with pytest.raises(sa_exc.OperationalError, match="database is locked"):
                    await call

    _migration(tmp_path, 1, "await conn.execute(text('SELEC'))")
    async with AsyncDB(path, "rows", _Row) as db:
        for _ in range(2):                                      # every time
            with pytest.raises(sa_exc.OperationalError, match="syntax error"):
                await db.save(_Row(), skip_errors=True)


async def test_a_table_that_cannot_be_prepared_in_a_block(db, path):
    """There an error of the database is one like another."""
    Child = make_dataclass("Child", [("parent", str | None, field(default=None, metadata={
        "foreign_key": "nowhere.id"}))], bases=(IdModel,))
    with contextlib.closing(sqlite3.connect(path)) as other:
        other.execute("CREATE TABLE strict (id TEXT PRIMARY KEY, n TEXT, name TEXT, email TEXT)")
        other.execute("CREATE TABLE idx_indexed_rank (id)")             # the name of an index
    async with (AsyncDB(path, "children", Child) as children, AsyncDB(path, "indexed", _Indexed) as indexed,
                AsyncDB(path, "strict", _Row, strict_schema=True) as strict):
        async with db.transaction() as conn:
            for table, item, error in ((children, Child(), sa_exc.NoReferencedTableError),
                                       (indexed, _Indexed(), sa_exc.OperationalError)):
                with pytest.raises(error):
                    await table.save(item, conn=conn)
                assert await table.save(item, conn=conn, skip_errors=True) is False
            with pytest.raises(RuntimeError, match="strict_schema"):
                await strict.save(_Row(), conn=conn, skip_errors=True)
            await db.save(_Row("1"), conn=conn)
        with pytest.raises(sa_exc.OperationalError, match="already a table named"):
            await indexed.save(_Indexed(), skip_errors=True)            # without conn=
    assert await _ids(db) == ["1"]


# ─── Transactions ────────────────────────────────────────────────────────

async def test_errors_in_a_block(db):
    await db.save(_Row("0", email="taken"))
    with pytest.raises(sa_exc.IntegrityError):
        async with db.transaction() as conn:
            await db.save(_Row("1"), conn=conn)
            await db.save(_Row("2", email="taken"), conn=conn)
    assert await _ids(db) == ["0"]

    async with db.transaction() as conn:
        await db.save(_Row("1"), conn=conn)
        assert await db.save(_Row("2", email="taken"), conn=conn, skip_errors=True) is False
        with pytest.raises(sa_exc.IntegrityError):
            await db.save_batch([_Row("3"), _Row("4", email="taken")], conn=conn)
        with pytest.raises(sa_exc.IntegrityError):
            await db.update_fields("1", email="taken", conn=conn)
        await db.save(_Row("5"), conn=conn)
    assert await _ids(db) == ["0", "1", "5"]


async def test_a_full_disk_in_a_block(db):
    """The file may not grow: as a disk that is full, for SQLite."""
    with pytest.raises(sa_exc.SQLAlchemyError):
        async with db.transaction() as conn:
            await db.save(_Row("1"), conn=conn)
            pages = (await conn.execute(text("PRAGMA page_count"))).scalar_one()
            await conn.execute(text(f"PRAGMA max_page_count = {pages}"))
            with pytest.raises(sa_exc.OperationalError, match="full"):
                await db.save(_Row("2", name="x" * 100_000), conn=conn)
            with pytest.raises(sa_exc.SQLAlchemyError):
                await db.save(_Row("3"), conn=conn)
            assert await db.save(_Row("4"), conn=conn, skip_errors=True) is False
    assert await db.count() == 0


async def test_a_table_first_used_in_a_block(db, path):
    """No other connection can see it yet: its reads are those of the block."""
    new, read_first = AsyncDB(path, "new", _Row), AsyncDB(path, "read_first", _Row)
    async with new, read_first, db.transaction() as conn:
        await new.save(_Row("1"), conn=conn)
        assert await read_first.count() == 0
        await read_first.save(_Row("1"), conn=conn)
        for table_ in new, read_first:
            assert await table_.count() == len(await table_.find()) == 1 and await table_.get_by_id("1")
            assert [row.id for row in await _all(table_.stream())] == ["1"]
        await db.save(_Row("1"), conn=conn)
        assert await db.count() == 0


async def test_who_sees_an_open_block(db, path):
    async with db.transaction() as conn:
        await db.save(_Row("1"), conn=conn)
        assert await db.count() == 0
        assert (await conn.execute(text("SELECT count(*) FROM rows"))).scalar_one() == 1
        async with db.transaction(read_only=True) as reading:
            assert (await reading.execute(text("SELECT count(*) FROM rows"))).scalar_one() == 0
        assert _sql(path, "SELECT count(*) FROM rows") == [(0,)]
    assert await db.count() == 1


async def test_what_would_wait_for_its_own_block_raises(db):
    async def _nested():
        async with db.transaction():
            pass

    async def _in_a_task():
        await asyncio.gather(db.save(_Row()))
    async with db.transaction() as conn:
        await db.save(_Row("1"), conn=conn)
        for call in (lambda: db.save(_Row()), lambda: db.save_batch([_Row()]), lambda: db.delete("1"),
                     _nested, _in_a_task, db.close):
            async with asyncio.timeout(5):
                with pytest.raises(RuntimeError):
                    await call()
    assert await _ids(db) == ["1"]


async def test_tasks_in_a_block_save_no_time(db, path):
    """Three writes that last 0.1 s each, in a thread: nothing but the connection keeps them apart."""
    await db.save_batch([_Row(str(n)) for n in range(3)])
    with contextlib.closing(sqlite3.connect(path)) as other:
        other.execute("CREATE TRIGGER slow AFTER UPDATE ON rows BEGIN SELECT hold(); END")
    threads = []

    def _hold():
        threads.append(threading.current_thread())
        clock.sleep(0.1)
    async with db.transaction() as conn:
        conn.sqlite.create_function("hold", 0, _hold)
        began = clock.monotonic()
        assert await asyncio.gather(*[db.update_many({"n": 1}, n=0, id__gte=str(n), id__lte=str(n), conn=conn)
                                      for n in range(3)]) == [1, 1, 1]
        assert clock.monotonic() - began >= 0.3
    assert len(threads) == 3 and threading.main_thread() not in threads


async def test_in_which_order_the_tasks_of_a_block_write(db):
    """That in which each comes to its write: that of the `gather` if they do not wait before it;
    here, if they do, its first is the last."""
    async def _write(n, after):
        await asyncio.sleep(after)
        await db.save(_Row("1", n), conn=conn)
    async with db.transaction() as conn:
        await asyncio.gather(_write(1, 0.05), _write(2, 0))
    assert (await db.get_by_id("1")).n == 1
    async with db.transaction() as conn:
        await asyncio.gather(*[db.save(_Row("1", n), conn=conn) for n in range(20)])
    assert (await db.get_by_id("1")).n == 19


async def test_what_was_read_before_the_block_may_have_changed(db):
    async def _add_one(how):
        row = await db.get_by_id("1")
        both.append(row)
        while len(both) < 2:                    # both have read, and none has written
            await asyncio.sleep(0)
        async with db.transaction() as conn:
            if how == "col":
                return await db.update_fields("1", n=db.col("n") + 1, conn=conn)
            if how == "read again":
                row.n = (await conn.execute(text("SELECT n FROM rows WHERE id = '1'"))).scalar_one()
            await db.update_fields("1", n=row.n + 1, conn=conn)
    for how, n in ("read before", 1), ("col", 2), ("read again", 2):
        await db.save(_Row("1", 0))
        both = []
        await asyncio.gather(_add_one(how), _add_one(how))
        assert (await db.get_by_id("1")).n == n, how


async def test_a_block_that_waits_keeps_the_other_writes_waiting(db, path):
    """For the network, or for anything else. Those of another program too."""
    async with _held(db):
        saving = asyncio.create_task(db.save(_Row("1")))
        await asyncio.sleep(0.1)
        assert not saving.done()
        with contextlib.closing(sqlite3.connect(path, timeout=0)) as other:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")
    assert await saving


async def test_the_tasks_of_a_block(db):
    late = asyncio.Event()

    async def _too_late(conn):
        await late.wait()
        await db.save(_Row("late"), conn=conn)
    async with db.transaction() as conn:
        assert all(await asyncio.gather(*[db.save(_Row(str(n)), conn=conn) for n in range(20)]))
        task = asyncio.create_task(_too_late(conn))
    late.set()
    with pytest.raises(sa_exc.ResourceClosedError):
        await task
    for call in (db.save_batch([_Row()], conn=conn), db.save_each([_Row()], conn=conn), db.delete("1", conn=conn),
                 db.update_fields("1", n=1, conn=conn), db.update_many({"n": 1}, id="1", conn=conn),
                 db.delete_many(id="1", conn=conn), conn.execute(text("SELECT 1"))):
        with pytest.raises(sa_exc.ResourceClosedError):
            await call
    assert await db.save(_Row(), conn=conn, skip_errors=True) is False
    assert await db.save_batch([], conn=conn) == 0
    assert await db.count() == 20


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("name", ["update_many", "delete"])
async def test_the_end_of_a_block_waits_for_what_a_task_is_running(db, path, name, fails):
    """And refuses what waits behind it; a `save` may still go in, and then it is of the block.
    A trigger makes the statement last until the loop,
    free while the block waits, says that it may end."""
    started, go, on_time = threading.Event(), threading.Event(), []

    def _hold():
        started.set()
        on_time.append(go.wait(10))
    before, after = [_Row("0"), _Row("1")], [_Row("0")] if name == "delete" else [_Row("0", 5), _Row("1", 5)]
    await db.save_batch(before)
    with contextlib.closing(sqlite3.connect(path)) as other:
        for verb in "UPDATE", "DELETE":
            other.execute(f"CREATE TRIGGER slow_{verb} AFTER {verb} ON rows WHEN old.id = '1' "
                          f"BEGIN SELECT hold(); END")
    await db.close()
    try:
        async with db.transaction() as conn:
            conn.sqlite.create_function("hold", 0, _hold)
            running = asyncio.create_task(
                db.delete("1", conn=conn) if name == "delete" else
                db.update_many({"n": 5}, id__neq=None, conn=conn))
            await asyncio.to_thread(started.wait, 10)
            saving = asyncio.create_task(db.save(_Row("saved"), conn=conn))
            queued = [asyncio.create_task(call) for call in (
                db.delete("0", conn=conn), db.save_batch([_Row("queued")], conn=conn), db.update_many({"n": 9}, id="0", conn=conn),
                conn.execute(text("DELETE FROM rows")))]
            await asyncio.sleep(0)
            asyncio.get_running_loop().call_later(0.05, go.set)
            if fails:
                raise ZeroDivisionError
    except ZeroDivisionError:
        assert fails
    assert on_time == [True]
    assert await running == len(after) if name == "update_many" else 1      # also if it was undone
    refused = await asyncio.gather(*queued, return_exceptions=True)
    assert [type(error) for error in refused] == [sa_exc.ResourceClosedError] * len(queued)
    saved = (await asyncio.gather(saving, return_exceptions=True))[0]
    assert saved is True or isinstance(saved, sa_exc.ResourceClosedError)
    assert await db.fetch_all() == (before if fails else after + [_Row("saved")] * (saved is True))


async def test_ending_a_block_early(db):
    async with db.transaction() as conn:
        await db.save(_Row("1"), conn=conn)
        conn.commit()
        assert await db.save(_Row("2"), conn=conn, skip_errors=True) is False
        for call in (lambda: db.save(_Row("2"), conn=conn), lambda: db.save_batch([_Row("2")], conn=conn),
                     lambda: db.update_fields("1", n=2, conn=conn), lambda: conn.execute(text("SELECT 1"))):
            with pytest.raises(sa_exc.SQLAlchemyError):
                await call()
    async with db.transaction() as conn:
        await db.save(_Row("3"), conn=conn)
        conn.rollback()
    for end in ("COMMIT", "ROLLBACK", "END", ";COMMIT"):
        async with db.transaction() as conn:
            await db.save(_Row(end), conn=conn)
            with pytest.raises(sa_exc.InvalidRequestError):
                await conn.execute(text(end))
            await db.save(_Row(f"after {end}"), conn=conn)
    assert len(await _ids(db)) == 9 and await db.exists(id="1") and not await db.exists(id="3")


async def test_a_savepoint_is_of_every_task(db):
    async with db.transaction() as conn:
        await db.save(_Row("1"), conn=conn)
        point = conn.begin_nested()
        await asyncio.create_task(db.save(_Row("2"), conn=conn))
        point.rollback()
        await db.save(_Row("3"), conn=conn)
    assert await _ids(db) == ["1", "3"]


async def test_the_rows_of_a_statement_in_a_block(db):
    """Counted by an SQL function: how many rows have been read."""
    await db.save_batch([_Row(f"{n:03}") for n in range(100)])
    read: list = []
    as_text = text("SELECT id, seen(id) FROM rows")
    built = select(column("id"), text("seen(id)")).select_from(table("rows"))

    async def _read_by(conn, query, **options):
        read.clear()
        result = await conn.execute(query, execution_options=options)
        return result, len(read)
    async with db.transaction() as conn:
        await conn.run_sync(lambda sync: sync.connection.dbapi_connection.create_function("seen", 1, read.append))
        assert (await _read_by(conn, as_text, yield_per=10))[1] == 100
        assert (await _read_by(conn, built, yield_per=10))[1] < 100
        rows, count = await _read_by(conn, as_text)
        assert count == 100
        await conn.execute(text("DELETE FROM rows"))
    assert len(rows.all()) == 100                               # after the block


async def test_two_files_are_two_transactions(db, tmp_path):
    async with AsyncDB(tmp_path / "b.db", "rows", _Row) as other:
        with pytest.raises(ZeroDivisionError):
            async with db.transaction() as conn:
                await db.save(_Row("1"), conn=conn)
                async with other.transaction() as there:
                    await other.save(_Row("2"), conn=there)
                with pytest.raises(ValueError):
                    await other.save(_Row("3"), conn=conn)      # of another file
                1 / 0
        assert (await _ids(db), await _ids(other)) == ([], ["2"])


# ─── Loops, and how long a call can wait ─────────────────────────────────

def test_the_limits():
    assert (db_cli._WRITE_LOCK_TIMEOUT, db_cli._CHECKPOINT_WAIT) == (30, 10)
    assert (db_cli._CHECKPOINT_FRAMES, db_cli._SYNC_FRAMES) == (4000, 1000)


async def _block(db):
    async with db.transaction() as conn:
        await db.save(_Row("w"), conn=conn)


WRITES = {
    "save": lambda db: db.save(_Row("w"), skip_errors=False),
    "update_fields": lambda db: db.update_fields("0", n=1),
    "update_fields, expression": lambda db: db.update_fields("0", n=db.col("n") + 1),
    "delete": lambda db: db.delete("0"),
    "save_batch": lambda db: db.save_batch([_Row("w")]),
    "save_each": lambda db: db.save_each([_Row("w")]),
    "update_many": lambda db: db.update_many({"n": 1}, id="0"),
    "delete_many": lambda db: db.delete_many(id="0"),
    "transaction": _block,
}
saving = pytest.mark.parametrize("name", ["save", "save_batch", "transaction"])


@pytest.mark.parametrize("name", WRITES)
async def test_a_write_waits_for_another_program_so_long(db, path, monkeypatch, name):
    await db.save(_Row("0"))
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.1)
    with _locked(path):
        assert await _ids(db) == ["0"]                          # a read does not wait
        with pytest.raises(sa_exc.OperationalError, match="database is locked"):
            await WRITES[name](db)
        assert await db.save(_Row("w"), skip_errors=True) is False
        with pytest.raises(sa_exc.OperationalError, match="database is locked"):
            await db.checkpoint()
    assert await db.fetch_all() == [_Row("0")]


@pytest.mark.parametrize("name", WRITES)
async def test_a_write_waits_for_its_own_loop(db, monkeypatch, name):
    """`save`, `update_fields` and `delete` as long as for the others, the rest for ever."""
    await db.save(_Row("0"))
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.1)
    async with _held(db) as go:
        assert await _ids(db) == ["0"]
        writing = asyncio.create_task(WRITES[name](db))
        if name in ("save", "update_fields", "delete"):
            async with asyncio.timeout(10):
                with pytest.raises(sa_exc.OperationalError, match="database is locked"):
                    await writing
        else:
            done, _ = await asyncio.wait([writing], timeout=0.3)
            assert not done
            go.set()
            await writing


async def _in_order(*calls):
    """Started one after the other, each as far as it goes."""
    tasks = []
    for call in calls:
        tasks.append(asyncio.create_task(call))
        for _ in range(5):
            await asyncio.sleep(0)
    return tasks


async def test_in_which_order_the_tasks_write(db):
    async with _held(db):
        tasks = await _in_order(*[db.save(_Row("saves", n=n)) for n in range(5)])
    await asyncio.gather(*tasks)
    assert (await db.get_by_id("saves")).n == 4
    async with _held(db):
        tasks = await _in_order(db.save(_Row("other")), db.save_batch([_Row("k", n=2)]), db.save(_Row("k", n=3)))
    await asyncio.gather(*tasks)
    assert (await db.get_by_id("k")).n == 2                     # the last save went with the first


async def test_the_first_use_of_a_table_waits_for_its_own_loop(db, path, monkeypatch):
    """A read too, without a limit; and so does what was used before `close()`."""
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.1)
    new, closed = AsyncDB(path, "new", _Row), AsyncDB(path, "closed", _Row)
    await db.count()
    await closed.count()
    await closed.close()
    async with new, closed, _held(db):
        calls = [asyncio.create_task(call) for call in (new.count(), new.save(_Row()), closed.count())]
        done, _ = await asyncio.wait(calls, timeout=0.3)
        assert not done and await db.count() == 0               # a table in use is read
    assert (await asyncio.gather(*calls))[1:] == [True, 0]


async def test_the_last_close_waits_for_its_own_loop(path, monkeypatch):
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.1)
    db = AsyncDB(path, "rows", _Row)
    await db.count()
    async with _held(db):
        closing = asyncio.create_task(db.close())
        done, _ = await asyncio.wait([closing], timeout=0.3)
        assert not done
    await closing
    assert not Path(f"{path}-wal").exists()


@saving
def test_a_write_waits_for_another_loop_so_long(path, monkeypatch, name):
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.1)
    db, inside, go = AsyncDB(path, "rows", _Row), threading.Event(), threading.Event()

    async def _hold():
        async with db.transaction():
            inside.set()
            await asyncio.to_thread(go.wait)
    asyncio.run(db.save(_Row("0")))
    holding = threading.Thread(target=lambda: asyncio.run(_hold()))
    holding.start()
    inside.wait()
    try:
        with pytest.raises(sa_exc.OperationalError, match="database is locked"):
            asyncio.run(WRITES[name](db))
    finally:
        go.set()
        holding.join()
    assert asyncio.run(db.count()) == 1
    asyncio.run(db.close())


@pytest.mark.parametrize("retries", [0, 1, 20])
async def test_max_retries_does_not_change_the_wait(db, path, monkeypatch, retries):
    """One attempt each, however many are allowed: it takes all the time there is."""
    await db.save(_Row("0"))
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.1)
    lines: list = []
    sink = logger.add(lambda m: lines.append(m.record["message"]), level="DEBUG",
                      filter=lambda record: "retry" in record["message"])
    with _locked(path):
        for write in (db.save(_Row("w"), max_retries=retries, skip_errors=False),
                      db.save_batch([_Row("w")], max_retries=retries),
                      db.update_many({"n": 1}, id="0", max_retries=retries)):
            with pytest.raises(sa_exc.OperationalError, match="database is locked"):
                await write
    logger.remove(sink)
    assert lines == []
    assert await db.save_batch([_Row("w")], max_retries=retries) == 1


@pytest.mark.parametrize("mode", ["PASSIVE", "FULL", "RESTART", "TRUNCATE"])
async def test_a_checkpoint_waits_for_the_reads_so_long(db, monkeypatch, mode):
    monkeypatch.setattr(db_cli, "_CHECKPOINT_WAIT", 0.1)
    await db.save_batch([_Row(str(n)) for n in range(50)])
    async with contextlib.aclosing(db.stream(batch_size=5)) as rows:
        await anext(rows)
        await db.save(_Row("later"))
        assert (await db.checkpoint(mode))[0] == (mode != "PASSIVE")
    async with db.transaction() as conn:                        # and for its own block
        await db.save(_Row("block"), conn=conn)
        assert (await db.checkpoint(mode))[0] == (mode != "PASSIVE")
    assert (await db.checkpoint(mode))[0] == 0
    with pytest.raises(ValueError):
        await db.checkpoint("ALL")


@pytest.mark.parametrize("mode", ["FULL", "RESTART", "TRUNCATE"])
async def test_a_checkpoint_waits_for_another_program_so_long(db, path, monkeypatch, mode):
    """PASSIVE: test_a_write_waits_for_another_program_so_long."""
    monkeypatch.setattr(db_cli, "_CHECKPOINT_WAIT", 0.2)
    await db.save(_Row("1"))
    with _locked(path):
        start = clock.monotonic()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await db.checkpoint(mode)
        assert clock.monotonic() - start > 0.15                 # not before the end
        assert (await db.checkpoint(mode))[0] == 1
    assert (await db.checkpoint(mode))[0] == 0


@pytest.mark.parametrize("mode", ["PASSIVE", "FULL"])
async def test_a_checkpoint_waits_for_its_own_loop(db, monkeypatch, mode):
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.1)
    monkeypatch.setattr(db_cli, "_CHECKPOINT_WAIT", 0.1)
    async with _held(db):
        checkpoint = asyncio.create_task(db.checkpoint(mode))
        done, _ = await asyncio.wait([checkpoint], timeout=0.3)
        assert not done
    assert (await checkpoint)[0] == 0


@pytest.mark.parametrize("mode", ["PASSIVE", "FULL", "RESTART", "TRUNCATE"])
async def test_a_checkpoint_waits_for_another_loop_so_long(db, monkeypatch, mode):
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.1)
    monkeypatch.setattr(db_cli, "_CHECKPOINT_WAIT", 0.1)
    await db.save(_Row("1"))
    inside, go = threading.Event(), threading.Event()

    async def _hold():
        async with db.transaction():
            inside.set()
            await asyncio.to_thread(go.wait)
    holding = threading.Thread(target=lambda: asyncio.run(_hold()))
    holding.start()
    try:
        await asyncio.to_thread(inside.wait)
        if mode == "PASSIVE":
            with pytest.raises(sa_exc.OperationalError, match="database is locked"):
                await db.checkpoint(mode)
        else:
            start = clock.monotonic()
            assert (await db.checkpoint(mode))[0] == 1
            assert clock.monotonic() - start < 5
    finally:
        go.set()
        await asyncio.to_thread(holding.join)
    assert (await db.checkpoint(mode))[0] == 0


# ─── What a cancellation, a crash or a power cut leaves ──────────────────

@saving
async def test_a_write_given_up_in_the_queue_is_not_there(db, name):
    async with _held(db):
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.02):
                await WRITES[name](db)
    await db.save(_Row("0"))
    assert await _ids(db) == ["0"]


@pytest.mark.parametrize("how", ["cancel", "timeout"])
async def test_a_block_given_up_is_undone(db, how):
    inside = asyncio.Event()

    async def _stay():
        async with asyncio.timeout(None) as limit, db.transaction() as conn:
            await db.save(_Row("1"), conn=conn)
            await db.save_batch([_Row("2")], conn=conn)
            if how == "timeout":
                limit.reschedule(asyncio.get_running_loop().time())
            inside.set()
            await asyncio.Event().wait()
    task = asyncio.create_task(_stay())
    await inside.wait()
    if how == "cancel":
        task.cancel()
    with pytest.raises(asyncio.CancelledError if how == "cancel" else TimeoutError):
        await task
    assert await db.count() == 0 and await db.save(_Row("3"))


@saving
async def test_a_write_given_up_as_it_is_saved_may_be_there(path, monkeypatch, name):
    """It is: stopped at the fsync that comes after its COMMIT."""
    async with AsyncDB(path, "rows", _Row, synchronous="FULL") as db:
        await db.count()
        begun, go = threading.Event(), threading.Event()

        def _slow(opened, sync_dir):
            begun.set()
            go.wait(10)
        monkeypatch.setattr(db_cli, "_fsync_wal", _slow)
        task = asyncio.create_task(WRITES[name](db))
        await asyncio.to_thread(begun.wait)
        task.cancel()
        asyncio.get_running_loop().call_later(0.05, go.set)
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await db.count() == 1


@pytest.mark.parametrize("mode", ["NORMAL", "FULL"])
def test_a_process_that_is_killed_loses_nothing_it_was_told(path, mode):
    code = """if True:
        import asyncio, os, signal, sys
        from esuls.db_cli import AsyncDB
        from esuls.tests.test_db_claims import _Row
        async def main():
            db = AsyncDB(sys.argv[1], "rows", _Row, synchronous=sys.argv[2])
            for n in range(30):
                assert await db.save(_Row(str(n)))
            async with db.transaction() as conn:
                await db.save(_Row("block"), conn=conn)
                os.kill(os.getpid(), signal.SIGKILL)
        asyncio.run(main())
    """
    done = subprocess.run([sys.executable, "-c", code, str(path), mode], timeout=60)
    assert done.returncode == -signal.SIGKILL
    assert _sql(path, "SELECT count(*), max(id = 'block') FROM rows") == [(30, 0)]


@pytest.fixture
def after_a_power_cut(path, monkeypatch):
    """The ids that it leaves: the `-wal` is as it was at the last fsync, without what was
    written after it. No checkpoint in these tests: the file itself does not change."""
    kept, real = [b""], db_cli._fsync_wal

    def _fsync(opened, sync_dir):
        wal = Path(f"{path}-wal").read_bytes()
        real(opened, sync_dir)
        kept.append(wal)

    def _left():
        copy = path.with_name("copy.db")
        for name in (copy, Path(f"{copy}-wal"), Path(f"{copy}-shm")):
            name.unlink(missing_ok=True)
        shutil.copy(path, copy)
        Path(f"{copy}-wal").write_bytes(kept[-1])
        assert _sql(copy, "PRAGMA integrity_check") == [("ok",)]
        if not _sql(copy, "SELECT 1 FROM sqlite_master WHERE name = 'rows'"):
            return []
        return [id for id, in _sql(copy, "SELECT id FROM rows ORDER BY id")]
    monkeypatch.setattr(db_cli, "_fsync_wal", _fsync)
    return _left


async def test_a_power_cut_under_full(path, after_a_power_cut):
    async with AsyncDB(path, "rows", _Row, synchronous="FULL") as db:
        for n in range(5):
            await db.save(_Row(str(n)))
            assert after_a_power_cut() == [str(i) for i in range(n + 1)]
        await db.save_batch([_Row("5"), _Row("6")])
        async with db.transaction() as conn:
            await db.save(_Row("7"), conn=conn)
        assert after_a_power_cut() == [str(i) for i in range(8)]
        await AsyncDB(path, "rows", _Row).save(_Row("8"))       # what the other one gave
        assert after_a_power_cut() == [str(i) for i in range(9)]
    async with AsyncDB(path, "rows", _Row) as db:               # closed since
        await db.save(_Row("9"))
        assert after_a_power_cut() == [str(i) for i in range(10)]


async def test_synchronous_is_not_kept_in_the_file(path):
    """It is of the program: another one gives it again."""
    program = """
import asyncio, sys
from esuls import AsyncDB, IdModel
async def main():
    for given in sys.argv[2:]:
        async with AsyncDB(sys.argv[1], "rows", IdModel, **eval(given)) as db:
            await db.count()
            print(db._file.opened.synchronous)
asyncio.run(main())
"""
    def _run(*given):
        done = subprocess.run([sys.executable, "-c", program, str(path), *given], capture_output=True,
                              text=True, check=True, timeout=60)
        return done.stdout.split()
    assert _run("{'synchronous': 'FULL'}", "{}") == ["FULL", "FULL"]
    assert _run("{}") == ["NORMAL"]


async def test_when_an_early_commit_is_on_the_disk(path, after_a_power_cut):
    async with AsyncDB(path, "rows", _Row, synchronous="FULL") as db:
        await db.save(_Row("0"))
        async with db.transaction() as conn:
            await db.save(_Row("1"), conn=conn)
            conn.commit()
            assert after_a_power_cut() == ["0"]
        assert after_a_power_cut() == ["0", "1"]
        with pytest.raises(ZeroDivisionError):
            async with db.transaction() as conn:
                await db.save(_Row("2"), conn=conn)
                conn.commit()
                1 / 0
        assert after_a_power_cut() == ["0", "1", "2"]


async def test_a_power_cut_under_normal(path, after_a_power_cut, monkeypatch):
    """The fsyncs are of a thread, that runs when it can: how much was written by the last one
    is taken as it begins."""
    saved, at_the_fsync, fsync = [], [], db_cli._fsync_wal

    def _fsync(*args):
        at_the_fsync.append(len(saved))
        fsync(*args)
    monkeypatch.setattr(db_cli, "_fsync_wal", _fsync)
    monkeypatch.setattr(db_cli, "_SYNC_FRAMES", 40)
    monkeypatch.setattr(db_cli, "_LOOK_EVERY", 4)
    async with AsyncDB(path, "rows", _Row) as db:
        for n in range(100):
            await db.save(_Row(f"{n:04}"))
            saved.append(f"{n:04}")
        assert at_the_fsync, "none in the background"
        db._file.opened.wal_sync.thread.join(30)
        left = after_a_power_cut()
        assert 0 < at_the_fsync[-1] <= len(left) and left == saved[:len(left)]      # nothing before it
        # From here on none begins by itself.
        monkeypatch.setattr(db_cli, "_SYNC_FRAMES", 10**6)
        for id in "last", "very last":
            assert await db.save(_Row(id))
        assert after_a_power_cut() == left                      # and what was after is not there


# ─── Files ───────────────────────────────────────────────────────────────

async def test_what_was_written_last_is_in_the_wal(db, path, tmp_path):
    await db.save(_Row("1"))
    alone = tmp_path / "alone.db"
    shutil.copy(path, alone)
    assert _sql(alone, "SELECT name FROM sqlite_master") == []


async def test_a_copy_of_the_three_files_in_use(db, path, tmp_path):
    """Two moments of the file, if a checkpoint comes between one file and the other."""
    copy = tmp_path / "copy.db"
    await db.save_batch([_Row(f"{n:03}", name="x" * 3000) for n in range(200)])
    await db.checkpoint("TRUNCATE")
    await db.save(_Row("000a", name="y" * 3000))
    shutil.copy(path, copy)
    await db.checkpoint("TRUNCATE")
    await db.save(_Row("999", name="z" * 3000))
    for end in "-wal", "-shm":
        shutil.copy(f"{path}{end}", f"{copy}{end}")
    with pytest.raises(sqlite3.DatabaseError):
        _sql(copy, "SELECT count(name) FROM rows")


@pytest.mark.parametrize("who", ["stream()", "read_only", "AsyncDB", "program"])
async def test_a_copy_after_close(path, tmp_path, who):
    """`app.db` alone is the whole of it when there is no `-wal`, and not before."""
    copy = tmp_path / "copy.db"
    db, other = AsyncDB(path, "rows", _Row), AsyncDB(path, "others", _Row)
    await db.save_batch([_Row(str(n)) for n in range(20)])

    async def _close_and_copy():
        await db.close()
        shutil.copy(path, copy)
        return Path(f"{path}-wal").exists(), _sql(copy, "SELECT count(*) FROM sqlite_master WHERE name = 'rows'")
    async with contextlib.AsyncExitStack() as still_open:
        if who == "stream()":
            rows = await still_open.enter_async_context(contextlib.aclosing(db.stream(batch_size=5)))
            await anext(rows)
        elif who == "read_only":
            conn = await still_open.enter_async_context(db.transaction(read_only=True))
            await conn.execute(text("SELECT * FROM rows"))
        elif who == "AsyncDB":
            await still_open.enter_async_context(other)
            await other.count()
        else:
            raw = still_open.enter_context(contextlib.closing(sqlite3.connect(path)))
            raw.execute("BEGIN")
            raw.execute("SELECT count(*) FROM rows").fetchall()
        assert await _close_and_copy() == (True, [(0,)])
    await db.count()
    assert await _close_and_copy() == (False, [(1,)])
    assert _sql(copy, "SELECT count(*) FROM rows") == [(20,)]


async def test_close_with_another_program_on_the_file(path):
    db = AsyncDB(path, "rows", _Row)
    await db.save(_Row("1"))
    with contextlib.closing(sqlite3.connect(path)) as other:
        other.execute("SELECT * FROM rows").fetchall()
        await db.close()
        assert Path(f"{path}-wal").exists() and Path(f"{path}-shm").exists()


async def test_the_last_close_closes_the_file(path):
    def files():
        return {file.name for file in path.parent.iterdir()}
    first, second = AsyncDB(path, "rows", _Row), AsyncDB(path, "others", _Row)
    await first.save(_Row("1"))
    await second.save(_Row("1"))
    await first.close()
    assert files() == {"a.db", "a.db-wal", "a.db-shm"}
    await second.close()
    await second.close()
    assert files() == {"a.db"}
    assert await first.count() == 1                             # opened again
    await first.close()


def test_a_program_that_does_not_close(path):
    code = """if True:
        import asyncio, sys
        from esuls.db_cli import AsyncDB
        from esuls.tests.test_db_claims import _Row
        asyncio.run(AsyncDB(sys.argv[1], "rows", _Row).save(_Row("1")))
    """
    done = subprocess.run([sys.executable, "-W", "always::ResourceWarning", "-c", code, str(path)],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and "ResourceWarning" in done.stderr
    assert _sql(path, "SELECT id FROM rows") == [("1",)]


async def test_a_stream_left_open_keeps_the_log_and_the_file(path):
    db = AsyncDB(path, "rows", _Row)
    await db.save_batch([_Row(str(n)) for n in range(50)])
    rows = db.stream(batch_size=5)
    await anext(rows)
    sizes = []
    for n in range(4):
        await db.save_batch([_Row(str(id), n=n) for id in range(50)])
        await db.checkpoint()
        sizes.append(os.path.getsize(f"{path}-wal"))
    assert sizes == sorted(set(sizes))                          # it goes on growing
    await db.close()
    assert Path(f"{path}-wal").exists()
    await rows.aclose()
    await db.count()
    await db.close()
    assert not Path(f"{path}-wal").exists()


# ─── When the dataclass changes ──────────────────────────────────────────

async def _changed(path, before, after, rows=(), **options):
    """A table made for `before`, then used with `after`: fields, and the names of the class."""
    Before, After = (make_dataclass("Row", fields, bases=(IdModel,), namespace=dict(names))
                     for fields, names in (before, after))
    async with AsyncDB(path, "t", Before) as db:
        await db.count()
        await db.save_batch([Before(*row) for row in rows])
    return AsyncDB(path, "t", After, **options), After


async def test_a_new_field(path):
    new = [("text", str, "x"), ("many", list, field(default_factory=list)),
           ("made", str, field(default_factory=lambda: "y")), ("empty", int | None, None),
           ("some", set, field(default_factory=set)), ("pair", tuple, field(default_factory=tuple)),
           ("mapping", dict, field(default_factory=dict)),
           ("frozen", frozenset, field(default_factory=frozenset)),
           ("endless", float, math.inf), ("money", Decimal, Decimal("1.50")),
           ("only", str, field(default="x", metadata={"unique": True}))]
    db, _ = await _changed(path, ([], {}), (new, {}), [("1",)], strict_schema=True)
    async with db:
        row = await db.get_by_id("1")
        assert (row.text, row.many, row.made, row.empty) == ("x", [], None, None)
        assert (row.some, row.pair, row.mapping, row.only) == ([], [], {}, None)
        assert (row.frozen, row.endless, str(row.money)) == ([], None, "1.50")


async def test_a_new_field_with_a_foreign_key(path, log):
    new = [("other", str | None, field(default=None, metadata={"foreign_key": "t.id"}))]
    db, Row = await _changed(path, ([], {}), (new, {}), [("1",)])
    async with db:
        assert await db.save(Row("2", "nobody")) and await db.fetch_all() == [Row("1"), Row("2", "nobody")]
        assert len(_logged(log, "WARNING")) == 1
    async with AsyncDB(path, "t", Row, strict_schema=True) as db:
        with pytest.raises(RuntimeError, match="strict_schema"):
            await db.count()


async def test_a_field_renamed_in_its_capitals_only(path, log):
    db, Row = await _changed(path, ([("name", str, "")], {}), ([("Name", str, "")], {}), [("1", "kept")],
                             strict_schema=True)
    async with db:
        assert await db.fetch_all() == [Row("1", "kept")] and _logged(log, "WARNING") == []


async def test_a_new_index_or_unique(path, log):
    n = ("n", int, 0)
    unique = ("n", int, field(default=0, metadata={"unique": True}))
    db, Row = await _changed(path, ([n], {}), ([unique], {}), [("1", 1), ("2", 2)])
    async with db:
        with pytest.raises(sa_exc.IntegrityError, match="UNIQUE"):
            await db.save(Row("3", 1))
    db, Row = await _changed(path.with_name("b.db"), ([n], {}), ([unique], {}), [("1", 1), ("2", 1)])
    async with db:
        log.clear()
        assert await db.save(Row("3", 1))
        assert len(_logged(log, "ERROR")) == 1
        with pytest.raises(sa_exc.OperationalError, match="ON CONFLICT"):
            await db.save(Row("4", 9), on_conflict="n")
    async with AsyncDB(path.with_name("b.db"), "t", Row, strict_schema=True) as db:
        with pytest.raises(RuntimeError, match="strict_schema"):
            await db.count()
    async with AsyncDB(path.with_name("b.db"), "t", Row) as db:
        assert await db.delete_many(id__in=["1", "2"]) == 2
    async with AsyncDB(path.with_name("b.db"), "t", Row) as db:
        assert await db.save(Row("5", 1), on_conflict="n") and await db.fetch_all() == [Row("3", 1)]


@pytest.mark.parametrize("version", [sqlite3.sqlite_version_info, (3, 52, 0)], ids=["this SQLite", "3.52"])
async def test_a_new_check(path, log, monkeypatch, version):
    monkeypatch.setattr(sqlite3, "sqlite_version_info", version)
    added = version >= (3, 53)
    n, check = [("n", int, 0)], {"__table_constraints__": ["CHECK (n > 0)"]}
    db, Row = await _changed(path, (n, {}), (n, check), [("1", 1)])
    async with db:
        log.clear()
        assert await db.save(Row("2", 0), skip_errors=True) is not added
        assert [line for line in _logged(log, "WARNING") if "not enforced" in line] != [] or added
    db, Row = await _changed(path.with_name("b.db"), (n, {}), (n, check), [("1", 0)])
    async with db:
        log.clear()
        assert await db.save(Row("2", 0))
        assert len(_logged(log, "WARNING")) == 1


async def test_a_field_removed_or_renamed(path, log):
    old, new = [("old", str, "x")], [("new", str | None, None)]
    db, Row = await _changed(path, (old, {}), (new, {}), [("1", "kept")])
    async with db:
        assert (await db.get_by_id("1")).new is None and await db.save(Row("2"))
        assert len(_logged(log, "WARNING")) == 1
    assert _sql(path, "SELECT id, old FROM t ORDER BY id")[0] == ("1", "kept")

    required = [("old", str, field(kw_only=True))]
    file = path.with_name("b.db")
    Before = make_dataclass("Row", required, bases=(IdModel,))
    async with AsyncDB(file, "t", Before) as db:
        await db.save(Before("1", old="x"))
    async with AsyncDB(file, "t", Row) as db:
        for id in "1", "2":
            with pytest.raises(sa_exc.IntegrityError, match="NOT NULL constraint failed: t.old"):
                await db.save(Row(id, "y"), skip_errors=False)
        assert await db.update_fields("1", new="y") and await db.fetch_all() == [Row("1", "y")]


@pytest.mark.parametrize("before, after", [
    (("v", str, "5"), ("v", int, 0)),
    (("v", str, "5"), ("v", str, field(default="5", metadata={"foreign_key": "t.id"}))),
    (("v", str, "5"), ("v", str, field(kw_only=True))),
], ids=["type", "foreign key", "NOT NULL"])
async def test_what_only_a_rebuild_changes(path, log, before, after):
    db, After = await _changed(path, ([before], {}), ([after], {}), [("5", "5")])
    async with db:
        assert await db.count() == 1
        assert _logged(log, "WARNING")
    assert _sql(path, "SELECT v, typeof(v) FROM t") == [("5", "text")]
    async with AsyncDB(path, "t", After, strict_schema=True) as db:
        with pytest.raises(RuntimeError, match="strict_schema"):
            await db.count()


@pytest.mark.parametrize("before, after, value, read", [
    (str, datetime, "a", ValueError), (str, Decimal, "a", ArithmeticError), (str, list, "a", "a"),
    (datetime, str, datetime(2026, 1, 1), "2026-01-01T00:00:00+00:00"), (int, bool, 7, True), (bool, int, True, 1)])
async def test_a_change_of_type_that_nothing_says(path, log, before, after, value, read):
    db, _ = await _changed(path, ([("v", before, None)], {}), ([("v", after, None)], {}), [("1", value)],
                           strict_schema=True)
    async with db:
        log.clear()
        assert await db.count() == 1 and _logged(log, "WARNING") == []
        if isinstance(read, type):
            with pytest.raises(read):
                await db.get_by_id("1")
        else:
            assert (await db.get_by_id("1")).v == read


@pytest.mark.parametrize("wrong, names", [
    (("n", str, ""), {}), (("n", int, field(default=0, metadata={"unique": True})), {}),
    (("n", int, 0), {"__table_constraints__": ["CHECK (n > 5)"]})], ids=["type", "duplicates", "CHECK"])
async def test_strict_schema_changes_nothing(path, wrong, names):
    before = [("n", int, 0)]
    after = [wrong, ("added", str, "x"), ("name", str, field(default="", metadata={"index": True}))]
    db, _ = await _changed(path, (before, {}), (after, names), [("1", 1), ("2", 1)], strict_schema=True)
    async with db:
        for _ in range(2):
            with pytest.raises(RuntimeError, match="strict_schema"):
                await db.count()
    assert [name for _, name, *_ in _sql(path, "PRAGMA table_info(t)")] == ["id", "n"]
    assert _sql(path, "SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL") == []


async def test_another_primary_key(path, log):
    with contextlib.closing(sqlite3.connect(path)) as other:
        other.execute("CREATE TABLE t (id TEXT NOT NULL, n INTEGER)")
    Row = make_dataclass("Row", [("n", int, 0)], bases=(IdModel,))
    async with AsyncDB(path, "t", Row) as db:
        assert await db.count() == 0 and _logged(log, "WARNING")


@pytest.mark.parametrize("strict", [False, True])
async def test_what_is_removed_from_the_class_stays_with_a_warning(path, log, strict):
    unique = ("n", int, field(default=0, metadata={"unique": True}))
    others = [("a", int, None), ("b", int, None)]
    db, Row = await _changed(
        path, ([unique, *others], {"__table_constraints__": ["CHECK (n < 10)"], "__unique_together__": [("a", "b")]}),
        ([("n", int, 0), *others], {}), [("1", 1, 1, 1)], strict_schema=strict)
    async with db:
        log.clear()
        if strict:
            for _ in range(2):
                with pytest.raises(RuntimeError, match="3 schema drift"):
                    await db.count()
            return
        assert await db.count() == 1 and len(_logged(log, "WARNING")) == 3
        for refused, by in (Row("2", 1), "UNIQUE"), (Row("3", 10), "CHECK"), (Row("4", 4, 1, 1), "UNIQUE"):
            with pytest.raises(sa_exc.IntegrityError, match=by):
                await db.save(refused)
        assert await db.save(Row("5", 5, 1, 2))


async def test_two_classes_on_a_table_are_compared_each_by_itself(path, log):
    declared = {"__table_constraints__": ["CHECK (n < 10)"]}
    index = ("n", int, field(default=0, metadata={"index": True}))
    Full = make_dataclass("Full", [index, ("more", str, "")], bases=(IdModel,), namespace=dict(declared))
    Less = make_dataclass("Less", [("n", int, 0)], bases=(IdModel,))
    Both = make_dataclass("Both", [index, ("more", str, "")], bases=(IdModel,), namespace=dict(declared))
    async with AsyncDB(path, "t", Full, strict_schema=True) as full, AsyncDB(path, "t", Less) as less:
        await full.save(Full("1", 1))
        async with AsyncDB(path, "t", Less, strict_schema=True) as strict:
            with pytest.raises(RuntimeError, match="3 schema drift"):
                await strict.count()
        log.clear()
        assert await less.count() == 1 and len(_logged(log, "WARNING")) == 3
        assert await full.count(n__lt=5) == 1 and len(_logged(log, "WARNING")) == 3
        async with AsyncDB(path, "t", Both, strict_schema=True) as both:
            assert await both.count() == 1


async def test_strict_schema_and_a_new_field_without_a_default(path):
    """A known limit: silent the first time, an error from the next start."""
    new = ([("n", int, field(kw_only=True))], {})
    db, Row = await _changed(path, ([], {}), new, [("1",)], strict_schema=True)
    async with db:
        assert (await db.get_by_id("1")).n is None
    as_after_a_restart()
    async with AsyncDB(path, "t", Row, strict_schema=True) as db:
        with pytest.raises(RuntimeError, match="strict_schema"):
            await db.count()


# ─── Migrations ──────────────────────────────────────────────────────────

def _migration(folder, version, body):
    (folder / "migrations").mkdir(exist_ok=True)
    (folder / "migrations" / f"{version:03}_step.py").write_text(
        f"from sqlalchemy import text\nversion = {version}\ndescription = 'step {version}'\n"
        f"async def upgrade(conn):\n    {body}\n")


async def test_migrations_are_all_or_none(tmp_path, path):
    async with AsyncDB(path, "rows", _Row) as db:
        await db.save(_Row("1"))
    _migration(tmp_path, 1, "await conn.execute(text(\"INSERT INTO rows (id) VALUES ('m')\"))")
    _migration(tmp_path, 2, "raise KeyError('no')")
    async with AsyncDB(path, "rows", _Row) as db:
        for _ in range(2):
            with pytest.raises(KeyError):
                await db.count()
        assert _sql(path, "SELECT id FROM rows") == [("1",)]
        assert _sql(path, "PRAGMA user_version") == [(0,)]
    _migration(tmp_path, 2, "pass  # now")
    for _ in range(2):                                          # each once
        as_after_a_restart()
        async with AsyncDB(path, "rows", _Row) as db:
            assert await db.count() == 2
            assert [(step["version"], step["applied"]) for step in await db.list_migrations()] == [
                (1, True), (2, True)]


async def test_list_migrations_runs_them(tmp_path, path):
    async with AsyncDB(path, "rows", _Row) as db:
        await db.save(_Row("1"))
    _migration(tmp_path, 1, "await conn.execute(text('DELETE FROM rows'))")
    assert [step["version"] for step in discover_migrations(tmp_path / "migrations")] == [1]
    assert _sql(path, "SELECT id FROM rows") == [("1",)]
    async with AsyncDB(path, "rows", _Row) as db:
        assert [step["applied"] for step in await db.list_migrations()] == [True]
    assert _sql(path, "SELECT id FROM rows") == []


async def test_a_migration_added_while_the_file_is_in_use(tmp_path, path):
    async with (AsyncDB(path, "rows", _Row) as db, AsyncDB(path, "second", _Row) as second,
                AsyncDB(path, "third", _Row) as third):
        async def _applied():
            return [step["applied"] for step in await db.list_migrations()]
        await db.save(_Row("1"))
        _migration(tmp_path, 1, "raise KeyError('no')")
        assert await _applied() == [False]
        async with db.transaction() as conn:                    # the first use, but in a block
            await second.save(_Row("1"), conn=conn)
        assert await second.count() == 1 and await _applied() == [False]
        with pytest.raises(KeyError):
            await third.count()
        assert await db.save(_Row("2")) and await db.count() == 2       # it goes on without it
        _migration(tmp_path, 1, "await conn.execute(text('DELETE FROM rows'))")
        assert await third.count() == 0 and await _applied() == [True]
        assert await db.count() == 0


async def test_a_new_file_runs_no_migration(tmp_path, path):
    _migration(tmp_path, 1, "raise KeyError('no')")
    async with AsyncDB(path, "rows", _Row) as db:
        assert await db.count() == 0
        assert [step["applied"] for step in await db.list_migrations()] == [True]


@pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 53), reason="ALTER TABLE ... DROP CONSTRAINT is of 3.53")
@pytest.mark.parametrize("looks", [True, False])
async def test_a_migration_and_the_other_files_of_its_folder(tmp_path, looks):
    """One has the CHECK, one has not, one has another table."""
    Checked = make_dataclass("Row", [("n", int, 0)], bases=(IdModel,),
                             namespace={"__table_constraints__": [CheckConstraint("n < 10", name="few")]})
    Row = make_dataclass("Row", [("n", int, 0)], bases=(IdModel,))
    for name, table, cls in ("a", "Users", Checked), ("b", "users", Row), ("c", "others", Row):
        async with AsyncDB(tmp_path / f"{name}.db", table, cls) as db:
            await db.count()
    drop = 'await conn.execute(text("ALTER TABLE users DROP CONSTRAINT few"))'
    _migration(tmp_path, 1, drop if not looks else f"""there = (await conn.execute(text(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'users' COLLATE NOCASE"))).scalar()
    if there and "few" in there:
        {drop}""")
    for name, table in ("a", "Users"), ("b", "users"), ("c", "others"):
        async with AsyncDB(tmp_path / f"{name}.db", table, Row, strict_schema=True) as db:
            for _ in range(2):
                if looks or name == "a":
                    assert await db.save(Row("1", 10))
                else:
                    with pytest.raises(sa_exc.OperationalError):
                        await db.count()


def test_the_names_of_the_migrations(tmp_path):
    _migration(tmp_path, 1, "pass")
    folder = tmp_path / "migrations"
    (folder / "helpers.py").write_text("raise KeyError('not a migration')")
    assert [(step["version"], step["description"]) for step in discover_migrations(folder)] == [(1, "step 1")]
    _migration(tmp_path, 3, "pass")
    with pytest.raises(ValueError):                             # 2 is missing
        discover_migrations(folder)
    (folder / "003_step.py").rename(folder / "002-step.py")
    with pytest.raises(ValueError):
        discover_migrations(folder)


# ─── Parameters ──────────────────────────────────────────────────────────

async def test_the_constructor(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    async with AsyncDB("~/b.db", "rows", _Row) as db:
        await db.count()
    assert (tmp_path / "b.db").exists()
    for file, name in ((":memory:", "rows"), (tmp_path / "b.db", "ro ws"), (tmp_path / "b.db", "1x"),
                       (tmp_path / "b.db", "città")):
        with pytest.raises(ValueError):
            AsyncDB(file, name, _Row)
    with pytest.raises(ValueError):
        AsyncDB(tmp_path / "b.db", "rows", make_dataclass("Row", [("città", str, "")], bases=(IdModel,)))


async def test_updated_at_given_by_hand(path):
    Row = make_dataclass("Row", [("n", int, 0)], bases=(BaseModel,))
    old = datetime(2000, 1, 1, tzinfo=UTC)
    async with AsyncDB(path, "times", Row) as db:
        await db.save(Row(id="1"))
        await db.update_fields("1", updated_at=old)
        assert (await db.get_by_id("1")).updated_at > old
        await db.update_many({"updated_at": old}, id="1")
        assert (await db.get_by_id("1")).updated_at == old


async def test_the_deprecated_parameter(db):
    with pytest.warns(DeprecationWarning):
        assert await db.save_batch([_Row("1", email="a"), _Row("2", email="a")], skip_errors=True) == 1
    with pytest.raises(TypeError):
        await db.save_batch([_Row("3")], other=1)


# ─── Known limits ────────────────────────────────────────────────────────

async def test_a_batch_takes_the_objects_as_they_are_when_it_writes(db):
    row, single = _Row("1", n=1), _Row("2", n=1)
    items = [row]
    async with _held(db) as go:
        writing = asyncio.gather(db.save_batch(items), db.save(single))
        await asyncio.sleep(0.01)
        items.append(_Row("3"))
        row.n = single.n = 2
        go.set()
        await writing
    assert await db.fetch_all() == [_Row("1", n=2), _Row("2", n=1)]


async def test_a_date_against_a_datetime(path):
    Row = make_dataclass("Row", [("on", date, None)], bases=(IdModel,))
    midnight = datetime(2026, 1, 2)
    async with AsyncDB(path, "t", Row) as db:
        await db.save_batch([Row(str(n), date(2026, 1, n)) for n in (1, 2, 3)])
        for operator, found in {"eq": "", "neq": "123", "lt": "12", "lte": "12", "gt": "3", "gte": "3"}.items():
            assert await _ids(db, **{f"on__{operator}": midnight}) == list(found), operator
        assert await _ids(db, on__between=(midnight, datetime(2026, 1, 3))) == ["3"]


async def test_a_savepoint_of_a_named_transaction(db):
    async with db.transaction() as conn:
        for sql, refused in (("ROLLBACK TRANSACTION name TO s", True), ("ROLLBACK TO s", False)):
            conn.sqlite.execute("SAVEPOINT s")
            await db.save(_Row("1"), conn=conn)
            if refused:
                with pytest.raises(sa_exc.InvalidRequestError):
                    await conn.execute(text(sql))
                conn.sqlite.execute(sql)                        # SQLite takes it
            else:
                await conn.execute(text(sql))
    assert await db.count() == 0


async def test_a_decimal_primary_key(path):
    @dataclass
    class Price:
        amount: Decimal = field(metadata={"primary_key": True})
        name: str = ""
    async with AsyncDB(path, "prices", Price) as db:
        await db.save_batch([Price(Decimal("1.5"), "a"), Price(Decimal("1.50"), "b")])
        for call in (db.get_by_id(Decimal("1.5")), db.update_fields(Decimal("1.5"), name="c"),
                     db.delete(Decimal("1.5"))):
            with pytest.raises(sa_exc.ProgrammingError):
                await call
        assert await db.count(amount=Decimal("1.5")) == 2
        assert await db.update_many({"name": "c"}, amount=Decimal("1.5")) == 2


async def test_the_sum_of_both_infinities(path):
    Row = make_dataclass("Row", [("x", float, 0.0)], bases=(IdModel,))
    async with AsyncDB(path, "floats", Row) as db:
        await db.save_batch([Row(x=math.inf), Row(x=-math.inf), Row(x=1.0)])
        assert await db.aggregate(sum="x", avg="x", max="x") == [{"sum_x": None, "avg_x": None, "max_x": math.inf}]


async def test_a_column_with_the_name_of_another_and_1(path):
    Row = make_dataclass("Row", [("n", int, 0), ("n_1", int, 0)], bases=(IdModel,))
    async with AsyncDB(path, "twins", Row) as db:
        await db.save(Row("1", n=3))
        with pytest.raises(sa_exc.CompileError):
            await db.update_many({"n_1": 7}, n=3)
        assert await db.update_many({"n_1": 7}, n__in=[3]) == 1


async def test_a_number_that_something_else_wrote_in_a_text_column(path):
    with contextlib.closing(sqlite3.connect(path)) as other:
        other.execute("CREATE TABLE t (id TEXT NOT NULL PRIMARY KEY, x TEXT)")
        other.execute("INSERT INTO t VALUES ('1', '10')")
        other.commit()
    Row = make_dataclass("Row", [("x", float, 0.0)], bases=(IdModel,))
    async with AsyncDB(path, "t", Row) as db:
        await db.save(Row("2", x=10))
        assert [row.x for row in await db.fetch_all()] == [10.0, 10.0]
        assert await _ids(db, x=10) == await _ids(db, x__in=[10]) == ["2"]
        assert await _ids(db, x__neq=10) == await _ids(db, x__not_in=[10]) == ["1"]
        assert await _ids(db, x__gt=9) == ["1", "2"]


async def test_a_text_column_rebuilt_while_the_program_runs(path):
    """The rows are right, but the index serves the comparisons after a restart only."""
    with contextlib.closing(sqlite3.connect(path)) as other:
        other.execute("CREATE TABLE t (id TEXT NOT NULL PRIMARY KEY, x TEXT)")
    fields = [("x", float, field(default=0.0, metadata={"index": True}))]
    Row = make_dataclass("Row", fields, bases=(IdModel,))
    async with AsyncDB(path, "t", Row) as db:
        await db.save_batch([Row(str(n), n) for n in range(9, 13)])
    with contextlib.closing(sqlite3.connect(path)) as other:
        other.executescript("""
            CREATE TABLE new (id TEXT NOT NULL PRIMARY KEY, x FLOAT); INSERT INTO new SELECT * FROM t;
            DROP TABLE t; ALTER TABLE new RENAME TO t; CREATE INDEX idx_t_x ON t (x)""")
    in_the_next_process = make_dataclass("Row", fields, bases=(IdModel,))
    for cls, served in (Row, False), (in_the_next_process, True):
        ran = []
        async with AsyncDB(path, "t", cls) as db:
            await db.count()
            with db._reader.connect() as conn:                  # what `find` runs its SQL on
                conn.connection.dbapi_connection.set_trace_callback(ran.append)
            assert [row.x for row in await db.find(x__gt=9, order_by="-x")] == [12, 11, 10]
            assert await _ids(db, x=10) == ["10"]
        sql, = [statement for statement in ran if "> 9" in statement]
        plan = " ".join(row[3] for row in _sql(path, "EXPLAIN QUERY PLAN " + sql))
        assert ("USING INDEX idx_t_x" in plan) is served, plan


async def test_a_timeout_that_takes_a_cancellation_for_its_own(db, monkeypatch):
    """The `cancel()` comes as the write ends, and the task waits next under a timeout
    that is due."""
    from esuls._db import threads, writing

    async def _step():
        asyncio.get_running_loop().call_soon(task.cancel)
        await real()

    async def _work():
        async with db.transaction() as conn:
            threads._yielded.t = 0.0                            # the loop is due a step
            await db.save(_Row("1"), conn=conn)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(0):
                    await asyncio.sleep(0)
        return "saved"
    real = threads._a_step
    monkeypatch.setattr(writing, "_a_step", _step)
    task = asyncio.create_task(_work())
    assert await task == "saved"
    assert await db.count() == 1
