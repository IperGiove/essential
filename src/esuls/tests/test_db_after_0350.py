"""Four cases in which 0.35.0, and 0.36.0 with the same database, was wrong, or silent, and its
caller did not notice. Each test fails on the code before its fix."""
import asyncio
import contextlib
import contextvars
import enum
import errno
import gc
import inspect
import pickle
import re
import sqlite3
import threading
import time
import weakref
from dataclasses import dataclass, field, make_dataclass

import anyio
import pytest
import sqlalchemy.exc as sa_exc
from loguru import logger
from sqlalchemy import CheckConstraint, select, text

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


def _a_number():
    @dataclass
    class Once(IdModel):
        n: int = 0
    return Once, {}


# What the type of a column has of the caller's, and refers to the class of the rows.

def _itself():
    @dataclass
    class Once(IdModel):
        n: int = 0
        its: list[Kid] = field(default_factory=list)

    @dataclass
    class Kid:
        parent: Once | None = None
    return Once, {"its": [Kid()]}


def _an_enum_that_makes_it():
    class Kind(enum.Enum):
        A = "a"

        def row(self):
            return Once(its=self)

    @dataclass
    class Once(IdModel):
        n: int = 0
        its: Kind | None = None
    return Once, {"its": Kind.A}


def _keys_that_make_it():
    class Kind(enum.Enum):
        A = "a"

        def row(self):
            return Once(its={self: 1})

    @dataclass
    class Once(IdModel):
        n: int = 0
        its: dict[Kind, int] = field(default_factory=dict)
    return Once, {"its": {Kind.A: 1}}


CLASSES = [_a_number, _itself, _an_enum_that_makes_it, _keys_that_make_it]


async def _streamed(db):
    return [row async for row in db.stream()]


USES = {
    "count": lambda db, row: db.count(),
    "save": lambda db, row: db.save(row),
    "save_batch": lambda db, row: db.save_batch([row]),
    "get_by_id": lambda db, row: db.get_by_id("1"),
    "find": lambda db, row: db.find(n__gte=0, order_by="n"),
    "fetch_all": lambda db, row: db.fetch_all(),
    "find_columns": lambda db, row: db.find_columns([name for name in ("its", "n") if hasattr(row, name)]),
    "aggregate": lambda db, row: db.aggregate(sum="n"),
    "stream": lambda db, row: _streamed(db),
    "update_fields": lambda db, row: db.update_fields("1", n=2, **{name: row.its for name in ("its",) if hasattr(row, name)}),
    "update_many": lambda db, row: db.update_many({"n": 3}, n__gt=0),
    "delete": lambda db, row: db.delete("1"),
    "delete_many": lambda db, row: db.delete_many(n__gt=5),
}


@pytest.mark.parametrize("make", CLASSES)
@pytest.mark.parametrize("use", USES)
async def test_a_class_made_for_one_use_is_let_go(path, make, use):
    """There is a `Table` for each class, and nothing of the file or of its connections keeps the
    class by it."""
    async with AsyncDB(path, "t", make()[0]) as db:
        await db.save(db.schema_class("1", n=1))
        made = []
        for _ in range(3):
            cls, values = make()
            made.append(weakref.ref(cls))
            await USES[use](AsyncDB(path, "t", cls), cls("1", n=1, **values))
        del cls, values
        await AsyncDB(path, "t", _Name).count()
        # SQLAlchemy keeps the last 500 statements that it has compiled, with their Tables.
        db._reader.clear_compiled_cache()
        for writer in db._file.opened.writers:
            writer.engine.clear_compiled_cache()
        for _ in range(3):                          # what one lets go of may hold another
            gc.collect()
        assert [ref() for ref in made] == [None] * 3


def _kind(its):
    return type(its if isinstance(its, enum.Enum) else next(iter(its)))


@pytest.mark.parametrize("make", CLASSES[1:])
@pytest.mark.parametrize("read", ["stream", "statement", "thread"])
async def test_rows_still_to_be_read_when_nothing_else_has_their_class(path, make, read, monkeypatch):
    """What makes their values is there as long as they are."""
    cls, values = make()
    async with AsyncDB(path, "t", _Name) as other:
        await other.count()
        async with AsyncDB(path, "t", cls) as db:
            await db.save_batch([cls(str(n), n=n, **values) for n in range(9)])
        db = AsyncDB(path, "t", cls)
        await db.count()
        kind, alive, go_on = _kind(values["its"]), weakref.ref(cls), threading.Event()
        if read == "stream":
            rows = db.stream(batch_size=2)
            seen = [(await anext(rows)).its]
        elif read == "statement":
            block = other.transaction(read_only=True)
            result = await (await block.__aenter__()).execute(select(db._table), execution_options={"yield_per": 2})
            seen = [result.fetchone().its]
        else:
            started = threading.Event()
            real = db_cli._FastRead.rows

            def _slow(query, *args):
                started.set()
                go_on.wait(10)
                return real(query, *args)
            monkeypatch.setattr(db_cli._FastRead, "rows", _slow)
            work = asyncio.create_task(db.find(n__gte=0, order_by="n"))
            await asyncio.to_thread(started.wait, 10)
            seen = []
        del db, cls, values
        other._reader.clear_compiled_cache()
        for _ in range(3):
            gc.collect()
        assert alive() is not None
        if read == "stream":
            seen += [row.its async for row in rows]
        elif read == "statement":
            seen += [row.its for row in result]
            await block.__aexit__(None, None, None)
        else:
            go_on.set()
            seen += [row.its for row in await work]
        assert len(seen) == 9 and {_kind(its) for its in seen} == {kind}


async def test_a_class_does_not_keep_the_files_it_was_used_with(tmp_path):
    files = []
    for name in ("a", "b"):
        async with AsyncDB(tmp_path / f"{name}.db", "t", _Name) as db:
            await db.save(_Name("1"))
        files.append(weakref.ref(db._file))
    del db
    # The thread that closes one may refer to it for a moment more.
    deadline = time.monotonic() + 10
    while any(ref() for ref in files) and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
        gc.collect()
    assert [ref() for ref in files] == [None, None]


@pytest.mark.parametrize("how", ["subclass", "copy", "pickle"])
async def test_a_class_does_not_take_the_table_of_another(path, how):
    """What esuls keeps on a class is seen from its subclasses, and goes into a copy of its
    names, as `dataclass(slots=True)` makes one, and `cloudpickle` for another process."""
    async with AsyncDB(path, "t", _Name) as db:
        await db.save(_Name("1"))
    if how == "subclass":
        Other = make_dataclass("Other", [("more", str, "x")], bases=(_Name,))
    else:
        kept = {name: value for name, value in vars(_Name).items() if name.startswith("_esuls")}
        assert kept
        if how == "pickle":
            kept = pickle.loads(pickle.dumps(kept))
        Other = make_dataclass("Other", [("n", int, 0), ("more", str, "x")], bases=(IdModel,), namespace=kept)
    async with AsyncDB(path, "t", Other) as db:
        await db.save(Other("2", more="y"))
        assert {(row.id, row.more) for row in await db.fetch_all()} == {("1", "x"), ("2", "y")}
    async with AsyncDB(path, "t", _Name) as db:
        assert await db.count() == 2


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
        self.free = threading.Event()       # cleared, an fsync lasts until it is set
        self.free.set()

    def fsync(self, fd):
        size = self.wal.stat().st_size
        time.sleep(self.takes)
        self.free.wait(30)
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
        disk.free.set()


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


@pytest.mark.parametrize("ends", ["well", "exception"])
async def test_an_fsync_that_is_cancelled_is_done_again(full, disk, ends):
    """The one that covers the commit, and not the block: ended well, it was told cancelled."""
    disk.takes = 0

    async def _early():
        async with full.transaction() as conn:
            await full.save(_Name("1"), conn=conn)
            conn.commit()
            disk.free.clear()
            if ends == "exception":
                1 / 0
    early = asyncio.create_task(_early())
    async with asyncio.timeout(10):
        while (rounds := full._file.here().fsyncs).task is None or rounds.next is not None:
            await asyncio.sleep(0.001)              # its fsync has begun
    rounds.task.cancel()
    await asyncio.sleep(0.01)
    assert not early.done()
    disk.free.set()
    with pytest.raises(ZeroDivisionError) if ends == "exception" else contextlib.nullcontext():
        await early
    assert disk.has_all and await _ids(full) == ["0", "1"]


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


@pytest.mark.parametrize("ends", [
    "an exception", "a cancellation", "one put off", "one put off, and an exception"])
async def test_nor_do_those_in_the_line_which_keep_their_order(full, disk, path, ends):
    """They write in the order in which they were called while the block waits for its fsync. A
    cancellation that came as the last write of the block ended is raised after that."""
    disk.takes = 0
    _run(path, "CREATE TABLE log (id TEXT)",
         "CREATE TRIGGER seen AFTER INSERT ON t BEGIN INSERT INTO log VALUES (new.id); END")
    line, told = [], []

    async def _block():
        async with full.transaction() as conn:
            await full.save(_Name("d"), conn=conn)

    async def _early():
        async with full.transaction() as conn:
            disk.free.clear()
            for call in (full.save(_Name("a")), full.save_batch([_Name("b")]), full.save(_Name("c")),
                         _block(), full.save(_Name("e")), full.save_each([_Name("f")])):
                line.append(asyncio.create_task(call, context=contextvars.Context()))
            await asyncio.sleep(0)                      # they are in the line
            if ends.startswith("one put off"):
                db_cli._yielded.t = 0.0                 # the step after the save is due
                asyncio.get_running_loop().call_soon(early.cancel)
            await full.save(_Name("early"), conn=conn)
            conn.commit()
            told.append(disk.wal.stat().st_size)
            if ends == "a cancellation":
                asyncio.get_running_loop().call_soon(early.cancel)
                await asyncio.sleep(10)
            if ends.endswith("an exception"):
                1 / 0

    async def _outside():
        try:
            await _early()
        except BaseException as e:
            told.extend((disk.on_disk, type(e), type(e.__cause__)))
            raise
    early = asyncio.create_task(_outside())
    async with asyncio.timeout(10):
        while len(await _ids(full)) < 8:                # it holds neither the loop nor the file
            await asyncio.sleep(0.001)
    assert not early.done() and len(told) == 1 and disk.on_disk < told[0]
    disk.free.set()
    await asyncio.wait((early,))
    early.cancelled() or early.exception()
    saved, on_disk, *raised = told
    assert on_disk >= saved and raised == {
        "an exception": [ZeroDivisionError, type(None)],
        "one put off, and an exception": [asyncio.CancelledError, ZeroDivisionError],
    }.get(ends, [asyncio.CancelledError, type(None)])
    assert await asyncio.gather(*line) == [True, 1, True, None, True, 1]
    assert [id for id, in _run(path, "SELECT id FROM log")] == ["early", *"abcdef"]


@pytest.mark.parametrize("synchronous", ["NORMAL", "FULL"])
async def test_a_timeout_ends_a_loop_of_blocks_that_end_so(path, disk, synchronous):
    """With "NORMAL" they wait for nothing, and a `conn.execute()` gives no step: it comes in that
    at the beginning of a block."""
    disk.takes, n = 0, 0
    async with AsyncDB(path, "t", _Name, synchronous=synchronous) as db:
        await db.count()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                for n in range(10_000):
                    with pytest.raises(ZeroDivisionError):
                        async with db.transaction() as conn:
                            await conn.execute(text("INSERT INTO t VALUES (:id, 0)"), {"id": str(n)})
                            conn.commit()
                            1 / 0
        assert n and await db.count() in (n, n + 1)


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


# ─── what is in the table and no longer in the class ─────────────────────

def _table(*, options=(), **names):
    """`email`, `day` and `n`, with the metadata given in `options`, by field."""
    options = dict(options)
    return make_dataclass("Row", [
        ("email", str | None, field(default=None, metadata=options.get("email", {}))),
        ("day", int | None, field(default=None, metadata=options.get("day", {}))),
        ("n", int, field(default=0, metadata=options.get("n", {})))], bases=(IdModel,), namespace=names)


Plain = _table()
UNIQUE, INDEX = {"unique": True}, {"index": True}
REBUILD = """
    await conn.execute(text("CREATE TABLE new (id TEXT NOT NULL PRIMARY KEY, email TEXT, day INTEGER, n INTEGER)"))
    await conn.execute(text("INSERT INTO new SELECT id, email, day, n FROM t"))
    await conn.execute(text("DROP TABLE t"))
    await conn.execute(text("ALTER TABLE new RENAME TO t"))
"""


def _execute(sql):
    return f"    await conn.execute(text({sql!r}))\n"


def _suggested(line):
    """The SQL in a line of the log, as it is, for a migration."""
    sql = re.search(r"or drop it: (.+?) in a migration", line)[1]
    return f"    conn.exec_driver_sql({sql!r})\n"


def _migration(path, body, version=1):
    folder = path.parent / "migrations"
    folder.mkdir(exist_ok=True)
    (folder / f"{version:03}_x.py").write_text(
        f"from sqlalchemy import text\nversion = {version}\ndescription = 'x'\nasync def upgrade(conn):\n{body}")


async def _use(path, cls, **options):
    async with AsyncDB(path, "t", cls, **options) as db:
        await db.count()


# What the class declared; what the log must name; what takes it away, in its words or in a
# migration that rebuilds the table; two rows that it refuses.
GONE = {
    "index": (_table(options={"n": INDEX}), "index idx_t_n on t (n)", 'DROP INDEX IF EXISTS "idx_t_n"', None),
    "unique": (_table(options={"email": UNIQUE}), "UNIQUE index idx_t_email_unique on t (email)",
               'DROP INDEX IF EXISTS "idx_t_email_unique"', [{"email": "a"}] * 2),
    "__unique_together__": (_table(__unique_together__=[("email", "day")]), "UNIQUE (email, day)",
                            "rebuilding", [{"email": "a", "day": 1}] * 2),
    "UNIQUE": (_table(__table_constraints__=["UNIQUE (day, n)"]), "UNIQUE (day, n)", "rebuilding",
               [{"day": 1}] * 2),
    "CHECK": (_table(__table_constraints__=["CHECK (n < 10)"]), "CHECK (n < 10)", "rebuilding", [{"n": 10}]),
}


@pytest.mark.parametrize("since", ["made with the table", "added later"])
@pytest.mark.parametrize("what", GONE)
async def test_what_the_class_no_longer_declares_is_told(path, said, what, since):
    declared, name, remedy, refused = GONE[what]
    if since == "added later":
        if what == "CHECK" and sqlite3.sqlite_version_info < (3, 53):
            pytest.skip("SQLite adds it from 3.53 on")
        await _use(path, Plain)
        if what in ("__unique_together__", "UNIQUE"):       # an index, then
            columns = name[8:-1].replace(", ", "_")
            name, remedy = f"UNIQUE index uq_t_{columns} on t {name[7:]}", f'DROP INDEX IF EXISTS "uq_t_{columns}"'
    await _use(path, declared, strict_schema=True)
    assert said == []

    async with AsyncDB(path, "t", Plain) as db:
        if refused:
            with pytest.raises(sa_exc.IntegrityError):
                await db.save_batch([Plain(**values) for values in refused])
        await db.count()
        await AsyncDB(path, "t", Plain).count()
    line, = said                                    # once, at the first use
    assert name in line and "Row does not declare" in line and remedy in line and "migration" in line
    assert ("enforced" in line) is bool(refused)
    with pytest.raises(RuntimeError, match="strict_schema=True: 1 schema drift"):
        await _use(path, Plain, strict_schema=True)

    _migration(path, REBUILD if remedy == "rebuilding" else _execute(remedy))
    said.clear()
    async with AsyncDB(path, "t", Plain, strict_schema=True) as db:
        assert await db.save_batch([Plain(**values) for values in refused or [{}]])
    assert said == []


DROPS_CONSTRAINTS = pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 53), reason="ALTER TABLE ... DROP CONSTRAINT is of 3.53")


@DROPS_CONSTRAINTS
async def test_a_check_with_a_name_is_dropped_by_it(path, said):
    await _use(path, _table(__table_constraints__=[CheckConstraint("n < 10", name="Few n"), "CHECK (day > 0)"]))
    await _use(path, _table(__table_constraints__=["CHECK (day > 0)"]))
    line, = said
    remedy = 'ALTER TABLE "t" DROP CONSTRAINT "Few n"'
    assert "CHECK (n < 10)" in line and remedy in line
    _migration(path, _execute(remedy))
    async with AsyncDB(path, "t", _table(__table_constraints__=["CHECK (day > 0)"]), strict_schema=True) as db:
        assert await db.save(db.schema_class(n=10, day=1))


@DROPS_CONSTRAINTS
@pytest.mark.parametrize("name", [
    "few", "Few", "ÀÈ", "few$n", "few\u00a0n", "few\U0001f600", "/* its name */ few -- and\n", '"few n"', '"a ""b"" c"',
    '"a check (b)"', "'few n'", "'it''s'", "`few n`", "`a``b`", "[few n]", '[a "b"]', '"constraint"', '"check"', '"Check"',
    '"order"', "abort", '"a.b"', '"a:b"', "x CONSTRAINT y"])
async def test_the_sql_suggested_for_a_check_does_it(path, said, name):
    """As it is, whatever the CHECK is called, and that one only."""
    _run(path, f"""CREATE TABLE t (id TEXT PRIMARY KEY NOT NULL, email TEXT, day INTEGER,
                   n INTEGER CONSTRAINT {name} CHECK (n < 10), "constraint" few CHECK (day > 0))""")
    Row = _table(__table_constraints__=["CHECK (day > 0)"])
    await _use(path, Row)
    line, = [line for line in said if "CHECK (n < 10)" in line]
    _migration(path, _suggested(line))
    said.clear()
    async with AsyncDB(path, "t", Row) as db:
        assert await db.save(Row(n=10, day=1))
        with pytest.raises(sa_exc.IntegrityError):
            await db.save(Row(day=0))
    assert not [line for line in said if "CHECK" in line]


@pytest.mark.parametrize("n, day", [
    ("CONSTRAINT k NOT NULL", "CONSTRAINT k CHECK (day < 10)"),
    ("CONSTRAINT k CHECK (n < 5)", "CONSTRAINT K CHECK (day < 10)"),
    ("CONSTRAINT 'k' UNIQUE", '/* another */ CONSTRAINT "k" CHECK (day < 10)')])
async def test_a_name_that_two_constraints_have_is_not_suggested(path, said, n, day):
    """DROP CONSTRAINT takes away the first, which may be the other one."""
    _run(path, f"CREATE TABLE t (id TEXT PRIMARY KEY NOT NULL, email TEXT, n INTEGER {n}, day INTEGER {day})")
    await _use(path, Plain)
    line, = [line for line in said if "CHECK (day < 10)" in line]
    assert "rebuilding" in line and not [line for line in said if "DROP CONSTRAINT" in line]


@pytest.mark.parametrize("name, columns", [
    ("idx_t_n", "n"), ("IDX_T_N", "n"), ("idx_t_n_2", "n"), ("idx1_t_n_unique", "n"), ("uq_t_n_day", "n, day"),
    ("idx_t_È_unique", "n"), ("uq_order", "n")])
async def test_the_sql_suggested_for_an_index_does_it(tmp_path, said, name, columns):
    """As it is, and on a file of the same folder that never had it: with an error there, that one
    could not be used any more."""
    unique = "UNIQUE" if "u" in name else ""
    for file in ("with", "without"):
        await _use(tmp_path / file, Plain)
    _run(tmp_path / "with", f'CREATE {unique} INDEX "{name}" ON t ({columns})')
    await _use(tmp_path / "with", Plain)
    line, = said
    _migration(tmp_path / "with", _suggested(line))
    said.clear()
    for file in ("with", "without"):
        await _use(tmp_path / file, Plain, strict_schema=True)
        assert _run(tmp_path / file, "SELECT name FROM sqlite_master WHERE type = 'index' AND sql NOTNULL") == []
    assert said == []


async def test_what_changes_is_told_too(path, said):
    """Another CHECK in place of one: the old one stays, and refuses what the new one takes."""
    await _use(path, _table(__table_constraints__=["CHECK (n < 10)"]))
    await _use(path, _table(__table_constraints__=["CHECK (n < 20)"], options={"n": INDEX}))
    gone = [line for line in said if "CHECK (n < 10)" in line]
    assert len(gone) == 1 and "Row does not declare" in gone[0]
    said.clear()
    await _use(path, _table(options={"n": UNIQUE}, __table_constraints__=["CHECK (n < 10)", "CHECK (n < 20)"]))
    # Before 3.53 a CHECK cannot be added to a table, and that the new one is not there is told too.
    line, = [line for line in said if "CHECK (n < 20)" not in line]
    assert "index idx_t_n on t (n)" in line


async def test_a_table_rebuilt_has_the_indexes_of_its_class(path, said):
    declared = {"options": {"email": UNIQUE, "n": INDEX}}
    await _use(path, _table(**declared, __table_constraints__=["CHECK (n < 10)"]))
    _migration(path, REBUILD)
    async with AsyncDB(path, "t", _table(**declared), strict_schema=True) as db:
        assert await db.save(db.schema_class(n=10))
    assert said == [] and {row[1] for row in _run(path, "PRAGMA index_list(t)") if row[3] == "c"} == {
        "idx_t_email_unique", "idx_t_n"}


async def test_nothing_is_told_of_what_the_class_declares(path, said):
    """Whatever it is written like, or called."""
    declared = _table(
        options={"email": UNIQUE | INDEX, "day": INDEX, "n": UNIQUE}, __unique_together__=[("email", "day")],
        __table_constraints__=["CHECK (n >= 0 AND day IN (1, 2))", "UNIQUE (day, n)", "CHECK (email <> 'A  b')"])
    _run(path, """CREATE TABLE "T" (id TEXT NOT NULL PRIMARY KEY, email TEXT UNIQUE, day INTEGER, n INTEGER,
                  CHECK(("N">=0 and [Day] in(1,2))), check (email   <>'A  b' /* not this one */),
                  UNIQUE (n, day), CONSTRAINT x UNIQUE (day, email))""",
         "CREATE INDEX of_day ON T(day)", "CREATE INDEX idx_t_email ON T(email)",
         "CREATE UNIQUE INDEX uq_t_day_email ON T(day, email)", "CREATE UNIQUE INDEX idx_t_id_unique ON T(id)",
         "CREATE UNIQUE INDEX idx1_t_n_unique ON T(n)")
    await _use(path, declared, strict_schema=True)
    await _use(path, declared, strict_schema=True)
    assert said == []


BY_HAND = [
    "CREATE INDEX idx_t_n ON t (n)", 'CREATE INDEX IF NOT EXISTS "idx_t_n" ON "t" ("n")',
    "CREATE UNIQUE INDEX idx_t_email_unique ON t (email)", "CREATE UNIQUE INDEX uq_t_email_day ON t (email, day)"]


@pytest.mark.parametrize("sql", BY_HAND)
async def test_an_index_that_a_migration_makes_is_the_owners(path, said, sql):
    """Also with the very name, and the very words, that esuls would give it."""
    await _use(path, Plain)
    _migration(path, _execute(sql))
    await _use(path, Plain, strict_schema=True)
    assert said == [] and len(_run(path, "PRAGMA index_list(t)")) == 2


async def test_nor_is_one_that_esuls_would_not_make(path, said):
    await _use(path, Plain)
    _run(path, "CREATE INDEX by_n ON t (n)", "CREATE INDEX idx_t_recent ON t (day)", "CREATE INDEX idx_t_n_day ON t (n, day)",
         "CREATE UNIQUE INDEX one_email ON t (email)", "CREATE UNIQUE INDEX uq_t_low ON t (lower(email))",
         "CREATE UNIQUE INDEX idx_t_email_unique ON t (email) WHERE n > 0", "CREATE INDEX idx_t_day ON t (abs(day))")
    await _use(path, Plain, strict_schema=True)
    assert said == [] and len(_run(path, "PRAGMA index_list(t)")) == 8


async def test_names_that_are_no_identifiers(path, said):
    """Of a table made by hand, and of its indexes."""
    _run(path, 'CREATE TABLE t (id TEXT PRIMARY KEY NOT NULL, email TEXT, day INTEGER, n INTEGER, "a(b" TEXT)',
         'CREATE INDEX "idx_t_a(b" ON t ("a(b")', 'CREATE INDEX "idx ""t"" [n:x" ON t (n)')
    await _use(path, Plain)
    assert len(said) == 2 and "column t.a(b" in said[0] and 'DROP INDEX IF EXISTS "idx_t_a(b"' in said[1]


async def test_a_type_is_not_the_name_of_a_check(path, said):
    _run(path, 'CREATE TABLE t (id TEXT PRIMARY KEY NOT NULL, email TEXT, day INTEGER, n INTEGER, "constraint" TEXT CHECK (n > 0))')
    await _use(path, Plain)
    line, = [line for line in said if "CHECK (n > 0)" in line]
    assert "rebuilding" in line and "DROP CONSTRAINT" not in line


async def test_a_migration_that_only_drops_an_index_does_not_make_it_the_owners(path, said):
    """Declared again since, and then no longer."""
    await _use(path, GONE["index"][0])
    _migration(path, _execute('DROP INDEX IF EXISTS "idx_t_n"'))
    await _use(path, GONE["index"][0])
    await _use(path, Plain)
    assert len(said) == 1 and "idx_t_n" in said[0]


async def test_a_unique_index_keeps_its_name_when_the_column_does_not(path, said):
    """A migration that renames it, as that of the guide."""
    await _use(path, _table(options={"email": UNIQUE}))
    _migration(path, _execute("ALTER TABLE t RENAME COLUMN email TO mail"))
    New = make_dataclass("Row", [("mail", str | None, None), ("day", int | None, None), ("n", int, 0)], bases=(IdModel,))
    await _use(path, New)
    assert len(said) == 1 and "UNIQUE index idx_t_email_unique on t (mail)" in said[0]


async def test_a_check_that_older_versions_wrote_wrong(path, said):
    """0.26.0 to 0.30.0 took the `:x` for a parameter, without a value."""
    _run(path, "CREATE TABLE t (id TEXT PRIMARY KEY NOT NULL, email TEXT, day INTEGER, n INTEGER, CHECK (email <> 'NULL'))")
    Row = _table(__table_constraints__=["CHECK (email <> ':x')"])
    with pytest.raises(RuntimeError, match="strict_schema"):
        await _use(path, Row, strict_schema=True)
    said.clear()
    await _use(path, Row)
    assert any("CHECK (email <> 'NULL'): in the table" in line for line in said)
    _migration(path, REBUILD)
    said.clear()
    async with AsyncDB(path, "t", Row, strict_schema=sqlite3.sqlite_version_info >= (3, 53)) as db:
        assert await db.save(Row(email="NULL"))


async def test_a_check_with_a_backslash_that_older_versions_took_out(path, said):
    """`\\:x` is how SQLAlchemy writes a `:x` that is no parameter: 0.26.0 to 0.30.0 wrote `:x`."""
    _run(path, "CREATE TABLE t (id TEXT PRIMARY KEY NOT NULL, email TEXT, day INTEGER, n INTEGER, CHECK (email <> ':x'))")
    with pytest.raises(RuntimeError, match="strict_schema"):
        await _use(path, _table(__table_constraints__=[r"CHECK (email <> '\:x')"]), strict_schema=True)
    said.clear()
    await _use(path, _table(__table_constraints__=["CHECK (email <> ':x')"]), strict_schema=True)
    assert said == []


async def test_a_table_made_by_hand(path, said):
    """Its UNIQUEs and its CHECKs are told, as its foreign keys and its NOT NULLs were: they are
    enforced, nothing says who made them, and the class can declare them."""
    _run(path, "CREATE TABLE t (id TEXT PRIMARY KEY NOT NULL, email TEXT UNIQUE, day INTEGER CHECK (day > 0), n INTEGER)")
    await _use(path, Plain)
    assert len(said) == 2 and "UNIQUE (email)" in said[1] and "CHECK (day > 0)" in said[0]
    said.clear()
    before = _run(path, "SELECT * FROM sqlite_master")
    await _use(path, _table(options={"email": UNIQUE}, __table_constraints__=["CHECK (day > 0)"]), strict_schema=True)
    assert said == [] and _run(path, "SELECT * FROM sqlite_master") == before


async def test_a_file_of_the_first_versions(path, said):
    """Up to 0.3 the SQL was written by hand, the UNIQUE of a field beside it."""
    _run(path, """CREATE TABLE IF NOT EXISTS t (
                    id TEXT PRIMARY KEY, email TEXT UNIQUE, day INTEGER , n INTEGER , CHECK (n < 10))""",
         "CREATE INDEX IF NOT EXISTS idx_t_n ON t(n)")
    await _use(path, _table(options={"email": UNIQUE, "n": INDEX}, __table_constraints__=["CHECK (n < 10)"]))
    assert said == []


async def test_what_a_block_finds_at_the_first_use_of_a_table(path, said):
    await _use(path, GONE["CHECK"][0])
    async with AsyncDB(path, "t", Plain) as db, db.transaction() as conn:
        assert await db.save(Plain(), conn=conn)
    assert len(said) == 1 and "CHECK (n < 10)" in said[0]


# ─── transaction(read_only=True) is one moment of the file, to its end ───

@pytest.fixture
async def names(path):
    async with AsyncDB(path, "t", _Name) as db:
        await db.save(_Name("0"))
        yield db


COUNT = text("SELECT count(*) FROM t")


@contextlib.asynccontextmanager
async def _snapshot(db):
    """A block that has read, and a row written since; it goes on as it was, and after it the
    connections that read are as they were."""
    async with db.transaction(read_only=True) as conn:
        assert (await conn.execute(COUNT)).scalar_one() == 1
        await db.save(_Name("since"))
        yield conn
        assert (await conn.execute(COUNT)).scalar_one() == 1
    await _readers_are_free(db)
    with db._reader.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA query_only").fetchone() == (0,)


async def _readers_are_free(db):
    shared = db._file.here().read_conn is not None      # by the short reads of this loop
    assert db._reader.pool.checkedout() == shared
    with db._reader.connect() as conn:
        assert not conn.connection.dbapi_connection.in_transaction
    now = await db.count(id__neq=None)
    async with db.transaction(read_only=True) as conn:
        assert (await conn.execute(COUNT)).scalar_one() == now == len(await db.fetch_all())


@pytest.mark.parametrize("name", ["commit", "rollback"])
async def test_a_read_only_block_is_not_ended_by_a_method(names, name):
    """The next read saw a newer file."""
    async with _snapshot(names) as conn:
        for _ in range(2):
            with pytest.raises(sa_exc.InvalidRequestError, match=rf"conn\.{name}\(\).*read_only=True"):
                getattr(conn, name)()


HOW = {
    "execute()": lambda conn, sql: conn.execute(text(sql)),
    "exec_driver_sql()": lambda conn, sql: conn.exec_driver_sql(sql),
    "scalar()": lambda conn, sql: conn.scalar(text(sql)),
    "run_sync()": lambda conn, sql: conn.run_sync(lambda sync: sync.execute(text(sql))),
}


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("sql", ["COMMIT", "END", "ROLLBACK", " ; commit transaction", "/* a */ rollback"])
async def test_nor_by_sql(names, how, sql):
    async with _snapshot(names) as conn:
        with pytest.raises(sa_exc.InvalidRequestError, match="read_only=True"):
            if inspect.isawaitable(accepted := HOW[how](conn, sql)):
                await accepted


async def test_nor_with_a_transaction_of_ones_own(names):
    """The first is the block's, and after its end there is no newer file."""
    async with names.transaction(read_only=True) as conn:
        with conn.begin():
            assert (await conn.execute(COUNT)).scalar_one() == 1
            await names.save(_Name("since"))
            assert (await conn.execute(COUNT)).scalar_one() == 1
        for _ in range(2):
            with pytest.raises(sa_exc.InvalidRequestError, match="has ended"):
                await conn.execute(COUNT)
    async with names.transaction(read_only=True) as conn:
        await conn.execute(COUNT)
        with pytest.raises(sa_exc.InvalidRequestError):
            conn.begin()
    await _readers_are_free(names)


async def test_nor_with_autocommit(names):
    async with names.transaction(read_only=True) as conn:
        conn.execution_options(isolation_level="AUTOCOMMIT")
        assert (await conn.execute(COUNT)).scalar_one() == 1
        await names.save(_Name("since"))
        assert (await conn.execute(COUNT)).scalar_one() == 1
    await _readers_are_free(names)


@pytest.mark.parametrize("end", [
    lambda conn: conn.get_transaction().commit(), lambda conn: conn.get_transaction().rollback(),
    lambda conn: conn._conn.commit(), lambda conn: conn._conn.rollback(),
    lambda conn: conn.connection.commit(), lambda conn: conn.connection.dbapi_connection.executescript("SELECT 1")],
    ids=["commit", "rollback", "run_sync commit", "run_sync rollback", "sqlite3 commit", "executescript"])
async def test_nor_under_the_block(names, end):
    """With what is SQLAlchemy's own, or sqlite3's, it can be ended, and then it reads no more."""
    async with names.transaction(read_only=True) as conn:
        await conn.execute(COUNT)
        await names.save(_Name("since"))
        await conn.run_sync(lambda _: end(conn))
        for sql in ("SELECT count(*) FROM t", "BEGIN", "SAVEPOINT s"):
            with pytest.raises(sa_exc.InvalidRequestError, match="has ended"):
                await conn.execute(text(sql))
    await _readers_are_free(names)


@pytest.mark.parametrize("read_before", [False, True])
async def test_a_savepoint_in_a_read_only_block(names, read_before):
    """Released or undone, by the method or in SQL, the block goes on in the same moment."""
    async with names.transaction(read_only=True) as conn:
        if read_before:
            await conn.execute(COUNT)
        for ends in ("commit", "rollback"):
            point = conn.begin_nested()
            assert (await conn.execute(COUNT)).scalar_one() == 1
            await names.save(_Name(ends))
            getattr(point, ends)()
            assert (await conn.execute(COUNT)).scalar_one() == 1
        with conn.begin_nested():
            assert (await conn.execute(COUNT)).scalar_one() == 1
        for sql in ("SAVEPOINT s", "ROLLBACK TO s", "RELEASE s"):
            await conn.execute(text(sql))
        assert (await conn.execute(COUNT)).scalar_one() == 1
    await _readers_are_free(names)


async def test_a_read_only_block_closed_by_hand(names):
    """It reads no more, and the connection goes back as it was."""
    async with names.transaction(read_only=True) as conn:
        await conn.execute(COUNT)
        await names.save(_Name("since"))
        conn.close()
        await _readers_are_free(names)
        with pytest.raises(sa_exc.ResourceClosedError):
            await conn.execute(COUNT)
    await _readers_are_free(names)


@pytest.mark.parametrize("left", ["nothing read", "a result not read to its end", "an exception", "invalidated"])
async def test_how_a_read_only_block_gives_its_connection_back(names, left):
    await names.save_batch([_Name(str(n)) for n in range(1, 50)])
    with pytest.raises(ZeroDivisionError) if left == "an exception" else contextlib.nullcontext():
        async with names.transaction(read_only=True) as conn:
            if left == "a result not read to its end":
                rows = await conn.execute(text("SELECT id FROM t"), execution_options={"stream_results": True})
                assert rows.fetchone()
            if left == "invalidated":
                conn.invalidate()
            if left == "an exception":
                await conn.execute(COUNT)
                1 / 0
    await _readers_are_free(names)


async def test_a_write_in_a_read_only_block_is_refused_as_before(names):
    async with _snapshot(names) as conn:
        for write in (conn.execute(text("DELETE FROM t")), names.save(_Name("x"), conn=conn),
                      names.save_batch([_Name("x")], conn=conn), names.delete("0", conn=conn)):
            with pytest.raises(sa_exc.OperationalError, match="readonly"):
                await write


async def test_a_read_only_block_entered_twice(names):
    """One after the other, each its own moment."""
    block = names.transaction(read_only=True)
    for seen in (1, 2):
        async with block as conn:
            assert (await conn.execute(COUNT)).scalar_one() == seen
        await names.save(_Name(str(seen)))


async def test_a_read_only_block_keeps_nothing_after_its_end(names):
    gc.collect()
    gc.disable()
    try:
        async with names.transaction(read_only=True) as conn:
            await conn.execute(COUNT)
        left = weakref.ref(conn._conn)
        del conn
        assert left() is None
    finally:
        gc.enable()
