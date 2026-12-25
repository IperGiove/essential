"""What the review of 0.32.0 found: `execute()` in a thread lost rows and saves,
a delete failed once a child table was gone, and a write could wait for seconds
behind the other processes. One test per defect; each fails on 0.32.0."""
import asyncio
import contextvars
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import NewType, Optional

import pytest
import sqlalchemy.exc as sa_exc
from sqlalchemy import CheckConstraint, insert, select, text

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel

LONG = db_cli._INLINE_LIMIT + 500           # rows of a batch that goes in the thread
adds_checks = pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 53), reason="ALTER TABLE ... ADD CHECK is of 3.53")


@dataclass
class _Row(IdModel):
    name: Optional[str] = field(default=None, metadata={"unique": True})
    n: int = 0


@dataclass
class _Other(IdModel):
    n: int = 0


def _rows(prefix, count):
    return [_Row(id=f"{prefix}{i:05}", name=f"{prefix}{i}", n=i) for i in range(count)]


@pytest.fixture
async def db(tmp_path):
    d = AsyncDB(tmp_path / "a.db", "rows", _Row)
    await d.count()
    yield d
    await d.close()


# ─── execute() in a block ────────────────────────────────────────────────

@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize("options", [{"stream_results": True}, {"yield_per": 5}, {}])
async def test_every_row_of_a_result_is_there(db, read_only, options):
    await db.save_batch(_rows("r", 20))
    query = select(db._table.c.n).order_by(db._table.c.n)
    async with db.transaction(read_only=read_only) as conn:
        result = await conn.execute(query, execution_options=options)
        assert result.scalars().all() == list(range(20))
        result = await conn.execute(query.execution_options(**options))
        assert result.first() == (0,)


@pytest.mark.parametrize("count", [50, 1500])
async def test_rows_returned_by_an_insert_of_many(db, count):
    table = db._table
    values = [dict(id=f"i{i}", n=i) for i in range(count)]
    async with db.transaction() as conn:
        result = await conn.execute(insert(table).returning(table.c.id), values)
        assert len(result.fetchall()) == count
        await conn.execute(table.delete())
        late = await conn.execute(insert(table).returning(table.c.id), values)
    assert len(late.fetchall()) == count            # lost by 0.31.0 too


async def test_a_statement_sees_the_changes_of_the_one_before(db):
    await db.save_batch(_rows("r", 3))
    async with db.transaction() as conn:
        await conn.execute(text("UPDATE rows SET n = n + 1"))
        await conn.execute(text("INSERT INTO rows (id, n) SELECT 'new', 0 WHERE changes() = 0"))
        await conn.execute(text("UPDATE rows SET n = n + 1"))
        await conn.execute(text("INSERT INTO rows (id, n) VALUES ('log', changes())"))
    assert await db.get_by_id("new") is None
    assert (await db.get_by_id("log")).n == 3


async def test_saves_beside_a_savepoint_of_another_task(db):
    """`execute()` does not suspend: nobody writes between it and the rollback."""
    others = AsyncDB(db.db_path, "others", _Other)
    await others.count()
    await db.save_batch(_rows("r", 5000))
    told = []

    async def undone(conn):
        for _ in range(8):
            savepoint = conn.begin_nested()
            await conn.execute(text("UPDATE rows SET n = n + 1000000"))
            await conn.execute(text("UPDATE rows SET n = -1 WHERE id = 'r00001'"))
            savepoint.rollback()
            await asyncio.sleep(0.001)

    async def save(conn, i):
        await asyncio.sleep(i * 0.0002)
        if await others.save(_Other(id=f"o{i}"), conn=conn):
            told.append(f"o{i}")

    async with db.transaction() as conn:
        await asyncio.gather(undone(conn), *(save(conn, i) for i in range(200)))
    assert not set(told) - {o.id for o in await others.find()}
    assert await db.count(n__gte=1000000) == 0
    await others.close()


@pytest.mark.parametrize("read_only", [False, True])
async def test_a_row_that_cannot_be_read(db, read_only):
    await db.save_batch(_rows("r", 2))
    bad = text("SELECT id, CASE WHEN id = 'r00001' THEN CAST(x'ff' AS TEXT) END FROM rows")
    with pytest.raises(sa_exc.DBAPIError):          # not sqlite3's own
        async with db.transaction(read_only=read_only) as conn:
            assert (await conn.execute(bad)).first() is not None
            (await conn.execute(bad)).fetchall()
    # The reader did not keep the old snapshot.
    assert await db.save(_Row(id="later"))
    assert (await db.get_by_id("later")).id == "later"


async def test_a_function_runs_in_the_caller_s_context(db):
    who = contextvars.ContextVar("who", default="nobody")
    who.set("alice")
    await db.save_batch(_rows("r", 3))
    async with db.transaction(read_only=True) as conn:
        conn.connection.dbapi_connection.create_function("whoami", 0, who.get)
        result = await conn.execute(text("SELECT whoami() FROM rows"))
        assert set(result.scalars().all()) == {"alice"}


# ─── the tasks of a block ────────────────────────────────────────────────

async def test_tasks_take_turns_in_order_of_arrival(db):
    behind = 0
    saved = asyncio.Event()

    async def batches(conn):
        nonlocal behind
        while not saved.is_set() and behind < 20:
            await db.save_batch(_rows("b", LONG), conn=conn)
            behind += 1

    async with db.transaction() as conn:
        task = asyncio.create_task(batches(conn))
        while not conn.busy:
            await asyncio.sleep(0)
        await db.save(_Row(id="one"), conn=conn)
        saved.set()
        await task
    assert behind <= 2


@pytest.mark.parametrize("fails", [False, True])
async def test_a_cancellation_while_the_block_ends(db, fails):
    async def block():
        async with db.transaction() as conn:
            tasks.append(asyncio.create_task(db.save_batch(_rows("b", 20000), conn=conn)))
            while not conn.busy:
                await asyncio.sleep(0)
            ending.set()
            if fails:
                raise ValueError

    tasks, ending = [], asyncio.Event()
    task = asyncio.create_task(block())
    await ending.wait()
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.gather(*tasks, return_exceptions=True)
    assert await db.count() == 0
    assert await db.save(_Row(id="after"))


async def test_another_instance_first_used_beside_a_batch(db):
    async with db.transaction() as conn:
        task = asyncio.create_task(db.save_batch(_rows("b", LONG), conn=conn))
        while not conn.busy:
            await asyncio.sleep(0)
        second = AsyncDB(db.db_path, "rows", _Row)
        assert await second.save(_Row(id="s"), conn=conn)
        assert await task == LONG
    assert await db.count() == LONG + 1
    await second.close()


async def test_attributes_beside_a_batch(db):
    async with db.transaction() as conn:
        assert conn.dialect.name == "sqlite"
        task = asyncio.create_task(db.save_batch(_rows("b", LONG), conn=conn))
        while not conn.busy:
            await asyncio.sleep(0)
        assert conn.dialect.name == "sqlite" and not conn.closed
        await task


# ─── deletes, and the tables that refer to theirs ────────────────────────

@pytest.fixture
async def family(tmp_path):
    parents = AsyncDB(tmp_path / "f.db", "parents", _Row)
    await parents.save_batch(_rows("p", 9))
    raw = sqlite3.connect(tmp_path / "f.db", isolation_level=None)
    raw.execute('CREATE TABLE "my ""kids""" ("the ""p""" TEXT REFERENCES parents(id) '
                'ON DELETE CASCADE)')
    raw.execute('CREATE INDEX kids_p ON "my ""kids""" ("the ""p""")')
    yield parents, raw
    raw.close()
    await parents.close()


async def test_a_delete_once_a_child_table_is_gone(family):
    parents, raw = family
    assert await parents.delete("p00000")
    raw.execute('DROP TABLE "my ""kids"""')
    assert await parents.delete("p00001")
    assert await parents.delete_many(id="p00002") == 1
    async with parents.transaction() as conn:
        assert await parents.delete("p00003", conn=conn)
    assert await AsyncDB(parents.db_path, "parents", _Row).delete("p00004")


async def test_what_is_known_of_a_file_goes_with_it(family):
    parents, raw = family
    assert await parents.delete("p00000")
    known = parents._file.opened.moves["parents"]
    await parents.close()
    assert known.stale and not parents._file.opened.moves


# ─── CHECKs and defaults ─────────────────────────────────────────────────

def _live_checks(path):
    raw = sqlite3.connect(path)
    try:
        return raw.execute("SELECT sql FROM sqlite_master WHERE name = 'jobs'"
                           ).fetchone()[0].upper().count("CHECK")
    finally:
        raw.close()


async def _starts(path, model, times=3, **options):
    found = []
    for _ in range(times):
        jobs = AsyncDB(path, "jobs", model, **options)
        await jobs.count()
        await jobs.close()
        assert not jobs._file.opened.ready
        found.append(_live_checks(path))
    return found


@dataclass
class _Job(IdModel):
    status: str = "new"
    age: Optional[int] = None


@dataclass
class _QuotedJob(_Job):
    __table_constraints__ = (CheckConstraint('status IN ("new", "in progress")'),)


@dataclass
class _AgedJob(_Job):
    __table_constraints__ = (CheckConstraint("age >= 0"),)


async def test_a_check_with_double_quotes_is_the_same_at_the_next_start(tmp_path):
    assert await _starts(tmp_path / "j.db", _QuotedJob, strict_schema=True) == [1, 1, 1]


@adds_checks
async def test_a_check_that_is_null_for_some_rows_is_added(tmp_path):
    path = tmp_path / "j.db"
    jobs = AsyncDB(path, "jobs", _Job)
    await jobs.save(_Job(id="ageless"))
    await jobs.close()
    assert await _starts(path, _AgedJob, strict_schema=True) == [1, 1, 1]
    jobs = AsyncDB(path, "jobs", _AgedJob)
    assert await jobs.save(_AgedJob(id="a"))
    with pytest.raises(sa_exc.IntegrityError):
        async with jobs.transaction() as conn:
            await conn.execute(text("INSERT INTO jobs (id, status, age) VALUES ('b', 'new', -1)"))
    await jobs.close()


@adds_checks
@pytest.mark.parametrize("check", [
    "(age >= 0)", "((age >= 0))", "(age >= 0 AND age < 200)", "(age >= 0) AND (age < 200)",
    "(status IN ('new', 'old'))", "age IS NOT FALSE", "(age >= 0) IS NOT FALSE",
])
async def test_a_check_null_for_some_rows_is_added_once_however_written(tmp_path, check):
    """In parentheses of its own, it was added again at every start."""
    @dataclass
    class _Checked(_Job):
        __table_constraints__ = (CheckConstraint(check),)

    path = tmp_path / "j.db"
    jobs = AsyncDB(path, "jobs", _Job)
    await jobs.save(_Job(id="ageless"))
    await jobs.close()
    assert await _starts(path, _Checked, strict_schema=True) == [1, 1, 1]


async def test_a_default_that_is_a_bare_word(tmp_path):
    raw = sqlite3.connect(tmp_path / "p.db")
    raw.execute("CREATE TABLE prices (id TEXT PRIMARY KEY, currency TEXT DEFAULT EUR)")
    raw.close()
    alias = NewType("Currency", str)

    @dataclass
    class _Price(IdModel):
        currency: alias = "EUR"

    prices = AsyncDB(tmp_path / "p.db", "prices", _Price)
    assert await prices.save(_Price(id="a", currency="USD"))
    assert (await prices.get_by_id("a")).currency == "USD"
    await prices.close()


# ─── the queue among processes, and close() ──────────────────────────────

@pytest.mark.skipif(not db_cli._TURNS, reason="turns are Linux's")
async def test_a_writer_that_finds_the_file_locked_goes_on_looking_at_the_queue(db):
    """The others may move to a newer generation at any time meanwhile."""
    path = db._path_str
    lock = db._file.here().lock
    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute("BEGIN IMMEDIATE")
    task = asyncio.create_task(db.save(_Row(id="a"), skip_errors=False))
    await asyncio.sleep(0.05)
    assert lock.turn.held and lock.turn.gen.number == 0
    newer = db_cli._generation(1)
    fd = db_cli._open_turn_fd(path)
    db_cli.fcntl.fcntl(fd, db_cli._OFD_SETLK, newer.take_turn)
    for _ in range(100):
        if lock.turn.gen is newer:
            break
        await asyncio.sleep(0.01)
    assert lock.turn.gen is newer and not lock.turn.held
    raw.close()
    db_cli._close_turn_fd(fd)
    assert await task


@pytest.mark.skipif(db_cli._has_wal_reset_bug(sqlite3.sqlite_version_info),
                    reason="there close() must wait with the lock")
async def test_close_beside_a_reader_does_not_stop_the_writers(tmp_path):
    db = AsyncDB(tmp_path / "c.db", "rows", _Row)
    await db.save_batch(_rows("r", 100))
    reader = sqlite3.connect(db._path_str, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM rows").fetchone()
    await db.save(_Row(id="more"))
    longest, stop = 0.0, threading.Event()

    def write():
        nonlocal longest
        raw = sqlite3.connect(db._path_str, isolation_level=None, timeout=10)
        while not stop.wait(0.005):
            start = time.monotonic()
            raw.execute("UPDATE rows SET n = n + 1 WHERE id = 'more'")
            longest = max(longest, time.monotonic() - start)
        raw.close()

    writer = threading.Thread(target=write)
    writer.start()
    try:
        await db.close()
        await asyncio.sleep(0.05)
    finally:
        stop.set()
        await asyncio.to_thread(writer.join)
        reader.close()
    assert longest < 0.5
