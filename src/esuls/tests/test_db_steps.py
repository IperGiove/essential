"""A loop of short calls lets the other tasks run every 10 ms or so, however each call ends
(docs/db.md, "What holds the event loop"): an import of rows that are all refused held the
program to its end, and no `asyncio.timeout()` could stop it."""
import asyncio
import contextlib
import contextvars
import datetime
import enum
from dataclasses import dataclass, field
from time import monotonic

import pytest
import pytest_asyncio

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel


class _Kind(enum.Enum):
    A = "a"


@dataclass
class _Row(IdModel):
    n: int = 0
    day: datetime.date | None = None
    j: dict | None = None
    kind: _Kind | None = None
    __table_constraints__ = ["CHECK (n >= 0)"]


@pytest_asyncio.fixture
async def rows(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    await db.save(_Row("k"))
    yield db
    await db.close()


_WRITES = {
    "save, another class": lambda db, **kw: db.save(object(), **kw),
    "save, another class, skip_errors":
        lambda db, **kw: db.save(object(), skip_errors=True, **kw),
    "save, a value refused": lambda db, **kw: db.save(_Row("k", day="abc"), **kw),
    "save, a value refused, skip_errors":
        lambda db, **kw: db.save(_Row("k", day="abc"), skip_errors=True, **kw),
    "save, no JSON": lambda db, **kw: db.save(_Row("k", j={"a": object()}), **kw),
    "save, no member": lambda db, **kw: db.save(_Row("k", kind="b"), **kw),
    "save, a constraint": lambda db, **kw: db.save(_Row("k", -1), **kw),
    "save, a constraint, skip_errors":
        lambda db, **kw: db.save(_Row("k", -1), skip_errors=True, **kw),
    "save, on_conflict": lambda db, **kw: db.save(_Row("k"), on_conflict="n", **kw),
    "save_batch, nothing": lambda db, **kw: db.save_batch([], **kw),
    "save_batch, another class": lambda db, **kw: db.save_batch([object()], **kw),
    "save_batch, a value refused": lambda db, **kw: db.save_batch([_Row("k", day="abc")], **kw),
    "save_batch, on_conflict":
        lambda db, **kw: db.save_batch([_Row("k")], on_conflict="n", **kw),
    "save_batch, a keyword unknown": lambda db, **kw: db.save_batch([_Row("k")], x=1, **kw),
    "save_each, nothing": lambda db, **kw: db.save_each([], **kw),
    "save_each, all bad": lambda db, **kw: db.save_each([object(), _Row("k", -1)], **kw),
    "save_each, on_conflict": lambda db, **kw: db.save_each([_Row("k")], on_conflict="n", **kw),
    "delete, no id": lambda db, **kw: db.delete(object(), **kw),
    "delete, nobody": lambda db, **kw: db.delete("nobody", **kw),
    "delete_many, no filter": lambda db, **kw: db.delete_many(**kw),
    "delete_many, no column": lambda db, **kw: db.delete_many(x=1, **kw),
    "update_fields, nothing": lambda db, **kw: db.update_fields("k", **kw),
    "update_fields, no column": lambda db, **kw: db.update_fields("k", x=1, **kw),
    "update_fields, a value refused": lambda db, **kw: db.update_fields("k", day="abc", **kw),
    "update_fields, a constraint, an expression":
        lambda db, **kw: db.update_fields("k", n=db.col("n") - 1, **kw),
    "update_many, nothing": lambda db, **kw: db.update_many({}, id="k", **kw),
    "update_many, no filter": lambda db, **kw: db.update_many({"n": 1}, **kw),
    "update_many, no column": lambda db, **kw: db.update_many({"x": 1}, id="k", **kw),
    "update_many, a filter on no column": lambda db, **kw: db.update_many({"n": 1}, x=1, **kw),
    "update_many, a value refused":
        lambda db, **kw: db.update_many({"day": "abc"}, id="k", **kw),
}


async def _all(rows):
    return [row async for row in rows]


_READS = {
    "find, no column": lambda db: db.find(x=1),
    "find, no ordering": lambda db: db.find(order_by=5),
    "find_one, no ordering": lambda db: db.find_one(order_by=5),
    "get_by_id, no id": lambda db: db.get_by_id(object()),
    "count, no column": lambda db: db.count(x=1),
    "exists, no column": lambda db: db.exists(x=1),
    "find_columns, nothing": lambda db: db.find_columns([]),
    "find_columns, no column": lambda db: db.find_columns(["x"]),
    "find_columns, a filter on no column": lambda db: db.find_columns(["n"], x=1),
    "aggregate, nothing": lambda db: db.aggregate(),
    "aggregate, no column": lambda db: db.aggregate(sum="x"),
    "aggregate, a filter on no column": lambda db: db.aggregate(count=True, x=1),
    "aggregate, having nothing": lambda db: db.aggregate(count=True, having={"x": 1}),
    "stream, batch_size": lambda db: _all(db.stream(batch_size=0)),
    "stream, a filter on no column": lambda db: _all(db.stream(x=1)),
    "checkpoint, no mode": lambda db: db.checkpoint("x"),
}


async def _gives_a_step(call, *args, **kwargs):
    others = asyncio.Event()
    asyncio.get_running_loop().call_soon(others.set)
    db_cli._yielded.t = 0.0                                 # one is due
    with contextlib.suppress(Exception):
        await call(*args, **kwargs)
    return others.is_set()


@pytest.mark.parametrize("name", _WRITES)
async def test_a_write_refused(rows, name):
    assert await _gives_a_step(_WRITES[name], rows)
    async with rows.transaction() as conn:
        assert await _gives_a_step(_WRITES[name], rows, conn=conn)
        assert await _gives_a_step(_WRITES[name], rows)     # it would wait for the block
    assert [(row.id, row.n) for row in await rows.find()] == [("k", 0)]


@pytest.mark.parametrize("name", _READS)
async def test_a_read_refused(rows, name):
    assert await _gives_a_step(_READS[name], rows)


async def test_a_transaction_refused(rows):
    async def _inner():
        async with rows.transaction():
            pass
    async with rows.transaction():
        assert await _gives_a_step(_inner)


@pytest.mark.parametrize("in_block", [False, True])
@pytest.mark.parametrize("name", [
    "save, a value refused, skip_errors", "save, another class, skip_errors",
    "update_fields, a value refused"])
async def test_a_timeout_ends_a_loop_of_them(rows, name, in_block):
    async def _import(**kw):
        until = monotonic() + 5
        while monotonic() < until:
            with contextlib.suppress(Exception):
                await _WRITES[name](rows, **kw)
        pytest.fail("nothing could stop it")
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            if in_block:
                async with rows.transaction() as conn:
                    await _import(conn=conn)
            else:
                await _import()


@pytest.mark.parametrize("name", ["save", "save_batch", "update_fields"])
async def test_not_as_the_coroutine_is_closed(rows, name):
    """Nothing may be awaited then: "coroutine ignored GeneratorExit"."""
    call = {"save": lambda: rows.save(_Row("a")), "save_batch": lambda: rows.save_batch([_Row("a")]),
            "update_fields": lambda: rows.update_fields("k", n=1)}[name]
    async with rows.transaction():
        waiting = call()
        rows._file.here().owner = None                      # as if from another task
        contextvars.Context().run(waiting.send, None)
        rows._file.here().owner = asyncio.current_task()
        db_cli._yielded.t = 0.0
        waiting.close()


_GOOD = {
    "save": lambda db, conn: db.save(_Row("k", 1), conn=conn),
    "save_batch": lambda db, conn: db.save_batch([_Row("k", 1)], conn=conn),
    "save_each": lambda db, conn: db.save_each([_Row("k", 1)], conn=conn),
    "update_fields": lambda db, conn: db.update_fields("k", n=1, conn=conn),
    "update_fields, an expression":
        lambda db, conn: db.update_fields("k", n=db.col("n") + 1, conn=conn),
    "update_many": lambda db, conn: db.update_many({"n": 1}, id="k", conn=conn),
    "delete": lambda db, conn: db.delete("k", conn=conn),
    "delete_many": lambda db, conn: db.delete_many(id="k", conn=conn),
}


@pytest.mark.parametrize("name", _GOOD)
async def test_a_write_done_in_a_block_is_not_told_cancelled(rows, monkeypatch, name):
    """The cancellation that comes in its step is for the next one, and one step is enough."""
    monkeypatch.setattr(db_cli, "_YIELD_EVERY", -1.0)       # one is due at every look
    seen = []

    async def _block():
        async with rows.transaction() as conn:
            asyncio.get_running_loop().call_soon(task.cancel)
            seen.append(await _GOOD[name](rows, conn))
            seen.append(await _GOOD[name](rows, conn))
    task = asyncio.create_task(_block())
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [int(done) for done in seen] == [1]
    assert (await rows.get_by_id("k")).n == 0


# ─── where the caller is handling an exception ───────────────────────────

class _Ours(BaseException):
    pass


def _handling(error):
    async def _handler(write):
        try:
            raise error
        except type(error):
            await write()
    return _handler


async def _closing_a_generator(write):
    async def _rows():
        try:
            yield
        finally:
            await write()
    rows = _rows()
    await anext(rows)
    await rows.aclose()


async def _cancelled(write):
    async def _work():
        try:
            await asyncio.sleep(10)
        finally:
            await write()
    task = asyncio.create_task(_work())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def _ending_a_task_group(write):
    async def _work():
        try:
            await asyncio.sleep(10)
        finally:
            await write()

    async def _fails():
        raise ValueError
    with pytest.raises(ExceptionGroup):
        async with asyncio.TaskGroup() as group:
            group.create_task(_work())
            group.create_task(_fails())
            await _work()


_HANDLERS = {
    "nothing": lambda write: write(),
    "an error": _handling(ValueError()),
    "a Ctrl-C": _handling(KeyboardInterrupt()),
    "SystemExit": _handling(SystemExit()),
    "CancelledError": _handling(asyncio.CancelledError()),
    "GeneratorExit": _handling(GeneratorExit()),
    "a BaseException": _handling(_Ours()),
    "a group of them": _handling(BaseExceptionGroup("", [KeyboardInterrupt()])),
    "the close of a generator": _closing_a_generator,
    "a cancellation": _cancelled,
    "the end of a TaskGroup": _ending_a_task_group,
}


@pytest.mark.parametrize("handler", _HANDLERS)
@pytest.mark.parametrize("name", [*_GOOD, "save, a value refused, skip_errors"])
@pytest.mark.parametrize("where", ["alone", "in a block of its own", "in a block"])
async def test_a_write_in_a_handler(rows, where, name, handler):
    """What the caller is handling is not of the write: a loop of good `save`s in the `finally` of
    a generator that was being closed, or after a Ctrl-C, held the others to its end."""
    write = _GOOD.get(name) or (lambda db, conn: _WRITES[name](db, conn=conn))
    steps = []

    async def _write(conn=None):
        await rows.save(_Row("k"), conn=conn)
        steps.append(await _gives_a_step(write, rows, conn))

    async def _write_in_a_block():
        async with rows.transaction() as conn:
            await _write(conn)
    if where == "alone":
        await _HANDLERS[handler](_write)
    elif where == "in a block of its own":
        await _HANDLERS[handler](_write_in_a_block)
    else:
        async with rows.transaction() as conn:
            await _HANDLERS[handler](lambda: _write(conn))
    assert steps and all(steps)


# ─── a key of two columns ────────────────────────────────────────────────

@dataclass
class _TwoKeys:
    a: str = field(default="", metadata={"primary_key": True})
    b: str = field(default="", metadata={"primary_key": True})
    n: int = 0


@pytest.mark.parametrize("name", [
    "save", "delete", "get_by_id", "update_fields", "update_fields, an expression"])
async def test_a_call_by_a_key_of_two_columns(tmp_path, name):
    call = {
        "save": lambda db, **kw: db.save(_TwoKeys("a", "b"), **kw),
        "delete": lambda db, **kw: db.delete("a", **kw),
        "get_by_id": lambda db: db.get_by_id("a"),
        "update_fields": lambda db, **kw: db.update_fields("a", n=1, **kw),
        "update_fields, an expression":
            lambda db, **kw: db.update_fields("a", n=db.col("n") + 1, **kw),
    }[name]
    db = AsyncDB(tmp_path / "x.db", "rows", _TwoKeys)
    await db.count()
    with pytest.raises(ValueError, match="single primary key"):
        await call(db)
    assert await _gives_a_step(call, db)
    if name != "get_by_id":
        async with db.transaction() as conn:
            assert await _gives_a_step(call, db, conn=conn)
    await db.close()
