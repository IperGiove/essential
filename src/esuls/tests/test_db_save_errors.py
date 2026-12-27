"""
What `save` does with an error: it raises, as the other writes do, unless it is told
`skip_errors=True`; then a warning in the log and False, for the errors of the database and
an object of another class, and for nothing else.

Up to 0.34 that was the default without `conn=`: `await db.save(x)`, its result not looked
at, lost the row in silence.
"""
import asyncio
import contextlib
import contextvars
import enum
import sqlite3
from dataclasses import dataclass, field
from decimal import Decimal

import pytest
import sqlalchemy.exc as sa_exc
from loguru import logger

from esuls import AsyncDB, IdModel, db_cli


class _State(enum.Enum):
    OPEN = "open"


@dataclass
class _Parent(IdModel):
    pass


@dataclass
class _Row:
    id: str = field(metadata={"primary_key": True})
    must: str
    email: str | None = field(default=None, metadata={"unique": True})
    n: int = 0
    price: Decimal | None = None
    state: _State | None = None
    parent: str | None = field(default=None, metadata={"foreign_key": "parents.id"})
    __table_constraints__ = ["CHECK (n < 10)"]


def _row(id, **values):
    return _Row(**{"id": id, "must": "", **values})


ERRORS = {
    "unique": (_row("x", email="taken"), sa_exc.IntegrityError, "UNIQUE constraint failed: rows.email"),
    "check": (_row("x", n=10), sa_exc.IntegrityError, "CHECK constraint failed: n < 10"),
    "foreign key": (_row("x", parent="nobody"), sa_exc.IntegrityError, "FOREIGN KEY constraint failed"),
    "not null": (_row("x", must=None), sa_exc.IntegrityError, "NOT NULL constraint failed: rows.must"),
    "value": (_row("x", price="a lot"), sa_exc.StatementError, "a lot"),
    "64 bits": (_row("x", n=-2**63 - 1), sa_exc.StatementError, "OverflowError"),
    "class": (_Parent("x"), TypeError, "Expected _Row, got _Parent"),
}


@pytest.fixture
async def db(tmp_path):
    async with (AsyncDB(tmp_path / "a.db", "parents", _Parent) as parents,
                AsyncDB(tmp_path / "a.db", "rows", _Row) as rows):
        await parents.count()
        await rows.save_batch([_row("0", email="taken")])
        yield rows


@pytest.fixture
def warnings():
    lines: list = []
    sink = logger.add(lambda m: lines.append(m.record["message"]), level="DEBUG",
                      filter=lambda record: record["level"].no >= logger.level("WARNING").no)
    yield lines
    logger.remove(sink)


@contextlib.asynccontextmanager
async def _maybe_a_block(db, in_a_block):
    if not in_a_block:
        yield {}
        return
    async with db.transaction() as conn:
        yield {"conn": conn}


@contextlib.contextmanager
def _locked(db, monkeypatch):
    """By another program, for longer than a write waits."""
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.1)
    with contextlib.closing(sqlite3.connect(db.db_path)) as other:
        other.execute("BEGIN IMMEDIATE")
        yield


@pytest.mark.parametrize("in_a_block", [False, True])
@pytest.mark.parametrize("item, error, message", ERRORS.values(), ids=ERRORS)
async def test_save_raises(db, warnings, item, error, message, in_a_block):
    async with _maybe_a_block(db, in_a_block) as conn:
        with pytest.raises(error) as info:
            await db.save(item, **conn)
        assert message in str(info.value)
        assert await db.save(_row("1"), **conn) is True         # the next one goes on
    assert warnings == []                       # whoever catches it says so, if they want
    assert [row.id for row in await db.find(order_by="id")] == ["0", "1"]


@pytest.mark.parametrize("in_a_block", [False, True])
@pytest.mark.parametrize("item, error, message", ERRORS.values(), ids=ERRORS)
async def test_skip_errors_logs_and_gives_false(db, warnings, item, error, message, in_a_block):
    """As without it up to 0.34, a line in the log for each."""
    async with _maybe_a_block(db, in_a_block) as conn:
        assert await db.save(item, skip_errors=True, **conn) is False
        assert await db.save(_row("1"), skip_errors=True, **conn) is True
    line, = warnings
    if error is TypeError:
        assert line == "save(): expected _Row, got _Parent; skipping"
    else:
        where = "DB error in caller's transaction (skipped): " if in_a_block else "DB error (skipped): "
        assert line.startswith("save(): " + where) and message in line
    assert [row.id for row in await db.find(order_by="id")] == ["0", "1"]


async def test_a_locked_file(db, warnings, monkeypatch):
    with _locked(db, monkeypatch):
        with pytest.raises(sa_exc.OperationalError, match="database is locked"):
            await db.save(_row("1"))
        assert warnings == []
        assert await db.save(_row("1"), skip_errors=True) is False
    line, = warnings
    assert line.startswith("save(): DB error (skipped): ") and "database is locked" in line
    assert await db.count() == 1


async def test_saves_that_wait_together_raise_each_its_own_error(db, warnings):
    """In one group, committed together: see test_writes_that_queue_share_one_commit in
    test_db_write_path.py."""
    items = [_row("good 1"), _row("a", email="taken"), _row("b", n=10), _row("good 2"),
             _row("c", parent="nobody"), _row("d", price="a lot"), _row("e", email="taken"), _row("good 3")]
    async with db.transaction():
        # In a context of their own: they are not tasks of the block.
        tasks = [asyncio.create_task(db.save(item), context=contextvars.Context()) for item in items]
        await asyncio.sleep(0.05)
        # All in the queue, but for "d": its value stops it before.
        assert [item.id for item, task in zip(items, tasks) if task.done()] == ["d"]
    given = await asyncio.gather(*tasks, return_exceptions=True)
    expected = {"a": "UNIQUE", "b": "CHECK", "c": "FOREIGN KEY", "d": "a lot", "e": "UNIQUE"}
    for item, result in zip(items, given, strict=True):
        if item.id not in expected:
            assert result is True
            continue
        assert isinstance(result, sa_exc.StatementError) and expected[item.id] in str(result)
        if item.id != "d":                      # its values were never bound
            assert item.id in result.params
    assert len({id(error) for error in given if error is not True}) == len(expected)
    assert warnings == []
    assert [row.id for row in await db.find(order_by="id")] == ["0", "good 1", "good 2", "good 3"]


async def test_what_skip_errors_does_not_hide(db, tmp_path, warnings, monkeypatch):
    """A mistake in the call, and a table that cannot be prepared."""
    for item, options in ((_row("1"), {"on_conflict": "n"}), (_row("1", state="closed"), {})):
        with pytest.raises(ValueError):
            await db.save(item, skip_errors=True, **options)
    async with db.transaction():
        with pytest.raises(RuntimeError, match="without conn="):
            await db.save(_row("1"), skip_errors=True)
    async with AsyncDB(db.db_path, "not_there_yet", _Parent) as new:
        with _locked(db, monkeypatch), pytest.raises(sa_exc.OperationalError, match="database is locked"):
            await new.save(_Parent("1"), skip_errors=True)
    assert warnings == [] and await db.count() == 1
