"""Four cases in which 0.35.0 was wrong, or silent, and its caller did not notice. Each test
fails on the code before its fix."""
import asyncio
import contextlib
import errno
import gc
import sqlite3
import time
import weakref
from dataclasses import dataclass, field, make_dataclass

import anyio
import pytest
import sqlalchemy.exc as sa_exc
from loguru import logger
from sqlalchemy import text

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel


@pytest.fixture
def path(tmp_path):
    return tmp_path / "a.db"


@pytest.fixture
def said():
    """The warnings and the errors in the log."""
    lines = []
    handler = logger.add(lambda line: lines.append(line.record["message"]), level="WARNING")
    yield lines
    logger.remove(handler)


def _run(path, *statements):
    """On a connection of its own; the rows of the last."""
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
        for sql in statements:
            rows = conn.execute(sql).fetchall()
    return rows


# ─── two classes in turn on a table ──────────────────────────────────────

@dataclass
class _Flag(IdModel):
    on: bool = False
    n: int = 0


@dataclass
class _Name(IdModel):
    n: int = 0


@pytest.fixture
def text_columns(path):
    _run(path, 'CREATE TABLE t (id TEXT NOT NULL PRIMARY KEY, "on" TEXT, n TEXT)',
         "INSERT INTO t VALUES ('1', '0', '9'), ('2', '1', '10')")
    return path


@pytest.mark.parametrize("kept", [True, False], ids=["kept", "one for each request"])
async def test_a_class_that_comes_back_to_a_table_knows_its_text_columns(text_columns, kept):
    """What the check of the table finds is in the class's `Table`. After another class had the
    table it got a new one, that counted as checked: a False came back True, and 10 was less
    than 9."""
    async with contextlib.AsyncExitStack() as stack:
        await (await stack.enter_async_context(AsyncDB(text_columns, "t", _Name))).count()
        for cls in (_Flag, _Name) * 3:
            db = AsyncDB(text_columns, "t", cls)
            if kept:
                await stack.enter_async_context(db)
            assert [row.id for row in await db.find(n__gt=9, order_by="-n")] == ["2"]
            rows = await db.fetch_all()
            assert [row.n for row in rows] == [9, 10]
            if cls is _Flag:
                assert [row.on for row in rows] == [False, True]


async def test_nor_is_the_table_checked_again_for_it(path, monkeypatch):
    """In a write transaction: a program that makes an `AsyncDB` for each request would wait there
    for the other writes, to read."""
    checked, check = [], db_cli._Schema._init_or_migrate_schema

    async def _check(db, conn):
        checked.append(db.schema_class)
        await check(db, conn)
    monkeypatch.setattr(db_cli._Schema, "_init_or_migrate_schema", _check)
    async with AsyncDB(path, "t", _Flag) as db:
        await db.save(_Flag("1"))
        for cls in (_Name, _Flag) * 10:
            assert (await AsyncDB(path, "t", cls).get_by_id("1")).n == 0
    assert checked == [_Flag, _Name]


async def test_a_class_made_for_one_use_is_let_go(path):
    """The file keeps a `Table` for each class, but not the class."""
    async with AsyncDB(path, "t", _Name) as db:
        await db.save(_Name("1"))
        made = []
        for _ in range(3):
            cls = make_dataclass("Once", [("n", int, 0)], bases=(IdModel,))
            made.append(weakref.ref(cls))
            assert await AsyncDB(path, "t", cls).count() == 1
        del cls
        await AsyncDB(path, "t", _Name).count()
        gc.collect()
        assert [ref() for ref in made] == [None] * 3


async def test_the_table_a_foreign_key_refers_to_changes_class(path):
    """The child finds its parent in the declarations of the file, whichever class has it."""
    @dataclass
    class Child(IdModel):
        t_id: str | None = field(default=None, metadata={"foreign_key": "t.id", "on_delete": "CASCADE"})

    for cls in (_Flag, _Name, _Flag):
        parents = AsyncDB(path, "t", cls)
    children = AsyncDB(path, "child", Child)
    async with parents, children:
        await children.count()                      # makes the two tables
        await parents.save(_Flag("1", on=True))
        await children.save(Child("a", t_id="1"))
        assert await parents.delete("1") and await children.count() == 0
    assert [row[1] for row in _run(path, "PRAGMA table_info(t)")] == ["id", "on", "n"]


# ─── "FULL", and a block that ends after a `conn.commit()` ───────────────

class _Disk:
    """What of the `-wal` is on it: the size it had as the last fsync that has ended began."""

    def __init__(self, path):
        self.wal, self.on_disk, self.fails, self.takes = path.with_name("a.db-wal"), 0, None, 0.05

    def fsync(self, fd):
        size = self.wal.stat().st_size
        time.sleep(self.takes)
        if self.fails is not None:
            raise self.fails
        self.on_disk = size

    @property
    def has_all(self):
        return self.on_disk == self.wal.stat().st_size


@pytest.fixture
def disk(path, monkeypatch):
    disk = _Disk(path)
    monkeypatch.setattr(db_cli, "_sync_fd", disk.fsync)
    return disk


@pytest.fixture
async def full(path, disk):
    async with AsyncDB(path, "t", _Name, synchronous="FULL") as db:
        await db.save(_Name("0"))
        yield db
        disk.fails = None


async def _ids(db):
    return [row.id for row in await db.find(order_by="id")]


EARLY = {
    "commit()": lambda conn: conn.commit(),
    "get_transaction()": lambda conn: conn.get_transaction().commit(),
    "run_sync()": lambda conn: conn.run_sync(lambda sync: sync.commit()),
}


@pytest.mark.parametrize("commit", EARLY)
async def test_what_a_block_saved_before_its_exception_is_on_the_disk(full, disk, commit):
    """It had no fsync until a later write."""
    with pytest.raises(ZeroDivisionError):
        async with full.transaction() as conn:
            await full.save(_Name("1"), conn=conn)
            if (done := EARLY[commit](conn)) is not None:
                await done
            assert not disk.has_all
            1 / 0
    assert disk.has_all and await _ids(full) == ["0", "1"]


async def test_a_write_after_the_commit_ends_the_block_so(full, disk):
    with pytest.raises(sa_exc.InvalidRequestError, match="was ended by"):
        async with full.transaction() as conn:
            await full.save(_Name("1"), conn=conn)
            conn.commit()
            await full.save(_Name("2"), conn=conn)
    assert disk.has_all and await _ids(full) == ["0", "1"]


@pytest.mark.parametrize("scope", ["cancel()", "asyncio.timeout()", "anyio"])
@pytest.mark.parametrize("again", [False, True], ids=["once", "again during the fsync"])
async def test_nor_does_a_cancellation_go_before_the_fsync(full, disk, scope, again):
    """An anyio scope cancels again at every step of the loop."""
    came = []

    async def _work():
        try:
            async with full.transaction() as conn:
                await full.save(_Name("1"), conn=conn)
                conn.commit()
                inside.set()
                await asyncio.sleep(10)
        except asyncio.CancelledError:
            came.append(disk.has_all)
            raise

    async def _in_scope():
        if scope == "anyio":
            with anyio.move_on_after(0.01):
                await _work()
            return "left"
        if scope == "asyncio.timeout()":
            async with asyncio.timeout(0.01):
                await _work()
        await _work()
    inside = asyncio.Event()
    task = asyncio.create_task(_in_scope())
    await inside.wait()
    if scope == "cancel()":
        task.cancel()
    if again:
        await asyncio.sleep(0.03)
        assert not task.done() and not disk.has_all
        task.cancel()
    ended, = await asyncio.gather(task, return_exceptions=True)
    assert came == [True] and await _ids(full) == ["0", "1"]
    if scope == "cancel()" or again:
        assert isinstance(ended, asyncio.CancelledError)
    else:
        assert ended == "left" if scope == "anyio" else isinstance(ended, TimeoutError)


async def test_nor_one_that_comes_as_the_block_ends_well(full, disk):
    async def _work():
        async with full.transaction() as conn:
            await full.save(_Name("1"), conn=conn)
            conn.commit()
    task = asyncio.create_task(_work())
    await asyncio.sleep(0.02)
    assert not disk.has_all
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert disk.has_all


def test_nor_the_end_of_the_loop_with_another_fsync_under_way(path, disk):
    """`asyncio.run()` cancels every task, the one that fsyncs too."""
    async def _early(db, inside):
        async with db.transaction() as conn:
            await db.save(_Name("1"), conn=conn)
            conn.commit()
            inside.set()
            await asyncio.sleep(10)

    async def _main():
        db, inside = AsyncDB(path, "t", _Name, synchronous="FULL"), asyncio.Event()
        await db.count()
        tasks = [asyncio.create_task(db.save(_Name("0")))]
        await asyncio.sleep(0.01)                   # its fsync has begun
        tasks.append(asyncio.create_task(_early(db, inside)))
        await inside.wait()
        assert disk.on_disk == 0 and not tasks[0].done()
        return db, tasks
    db, _ = asyncio.run(_main())
    assert disk.has_all
    asyncio.run(db.close())


async def test_the_other_writes_do_not_wait_for_that_fsync(full, disk):
    """The lock is let go before it, as at the end of every block."""
    disk.takes = 0.3

    async def _early():
        async with full.transaction() as conn:
            await full.save(_Name("1"), conn=conn)
            conn.commit()
            1 / 0
    early = asyncio.create_task(_early())
    await asyncio.sleep(0.05)
    async with full.transaction() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM t"))).scalar_one() == 2
        assert not early.done() and not disk.has_all
    with pytest.raises(ZeroDivisionError):
        await early


@pytest.mark.parametrize("eager", [False, True], ids=["", "eager tasks"])
@pytest.mark.parametrize("ends", ["exception", "cancellation", "well"])
async def test_an_fsync_that_fails_is_told_beside_the_exception(full, disk, said, caplog, ends, eager):
    """The block raises what it raised; that what it saved may be lost is in a note of it, and
    in the log, for who catches it. Without an exception it is the error of the fsync."""
    if eager:
        asyncio.get_running_loop().set_task_factory(asyncio.eager_task_factory)
    disk.fails = OSError(errno.EIO, "Input/output error")
    kind = {"exception": ZeroDivisionError, "cancellation": TimeoutError, "well": sa_exc.OperationalError}[ends]
    with pytest.raises(kind) as raised:
        async with asyncio.timeout(0.01 if ends == "cancellation" else None):
            async with full.transaction() as conn:
                await full.save(_Name("1"), conn=conn)
                conn.commit()
                if ends == "exception":
                    1 / 0
                if ends == "cancellation":
                    await asyncio.sleep(10)
    if ends == "well":
        assert "may not survive a power cut" in str(raised.value) and said == []
    else:
        error = raised.value if ends == "exception" else raised.value.__cause__
        note, = error.__notes__
        line, = said
        assert "conn.commit()" in note and "may not survive a power cut" in note and note in line
    gc.collect()
    assert not caplog.records                       # "Future exception was never retrieved"
    with pytest.raises(sa_exc.OperationalError, match="may not survive a power cut"):
        await full.save(_Name("2"))


async def test_a_block_without_an_early_commit_waits_for_no_fsync(full, disk, path):
    disk.takes = 0.5
    start = time.monotonic()
    with pytest.raises(ZeroDivisionError):
        async with full.transaction() as conn:
            await full.save(_Name("1"), conn=conn)
            1 / 0
    assert time.monotonic() - start < 0.4 and await _ids(full) == ["0"]
    disk.takes = 0


@pytest.mark.parametrize("ends", ["exception", "cancellation"])
async def test_nor_does_one_that_undid_itself(full, disk, ends):
    """`conn.rollback()` leaves nothing to put on the disk."""
    disk.takes = 0.5
    start = time.monotonic()
    with pytest.raises(ZeroDivisionError if ends == "exception" else TimeoutError):
        async with asyncio.timeout(0.05), full.transaction() as conn:
            await full.save(_Name("1"), conn=conn)
            conn.rollback()
            if ends == "exception":
                1 / 0
    assert time.monotonic() - start < 0.4 and await _ids(full) == ["0"]
    disk.takes = 0


async def test_nor_does_a_block_under_normal(path, disk):
    disk.takes = 0.5
    async with AsyncDB(path, "t", _Name) as db:
        await db.count()
        start = time.monotonic()
        with pytest.raises(ZeroDivisionError):
            async with db.transaction() as conn:
                await db.save(_Name("1"), conn=conn)
                conn.commit()
                1 / 0
        assert time.monotonic() - start < 0.4 and await _ids(db) == ["1"]
        disk.takes = 0


async def test_a_block_destroyed_halfway_waits_for_nothing(full, disk):
    """A coroutine that is closed cannot: "coroutine ignored GeneratorExit"."""
    async def _early():
        async with full.transaction() as conn:
            await full.save(_Name("1"), conn=conn)
            conn.commit()
            inside.append(1)
            await asyncio.sleep(10)
    inside, work = [], _early()
    while not inside:                               # up to its `sleep(10)`
        work.send(None)
    work.close()
    await full.save(_Name("2"))
    assert disk.has_all and await _ids(full) == ["0", "1", "2"]
