"""The third audit (0.30.0): the queue of processes, event loops, interruptions,
closing. One test per defect; each fails on 0.30.0."""
import asyncio
import contextlib
import gc
import os
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy.exc as sa_exc
from sqlalchemy import text

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel

linux = pytest.mark.skipif(not db_cli._TURNS, reason="turns are Linux's")


@dataclass
class _Row(IdModel):
    name: str = field(default="", metadata={"index": True})
    n: int = field(default=0, metadata={"index": True})
    note: str = ""


@dataclass
class _Other(IdModel):
    n: int = 0


@dataclass
class _Event(IdModel):
    at: datetime = None


@pytest.fixture
async def db(tmp_path):
    d = AsyncDB(tmp_path / "a.db", "rows", _Row)
    await d.save(_Row(id="0"), skip_errors=False)
    yield d
    await d.close()


@contextlib.contextmanager
def _held(db, *which):
    """The queue's locks, as another process holds them."""
    fds = []
    try:
        for lock in which:
            fds.append(os.open(f"{db.db_path}-wal", os.O_RDWR))
            db_cli.fcntl.fcntl(fds[-1], db_cli._OFD_SETLK, lock)
        yield
    finally:
        for fd in fds:
            os.close(fd)


def _open_files(path) -> list:
    out = []
    for fd in os.listdir("/proc/self/fd"):
        with contextlib.suppress(OSError):
            name = os.readlink(f"/proc/self/fd/{fd}")
            if name.startswith(str(path)):
                out.append(name)
    return out


# ─── the queue ───────────────────────────────────────────────────────────

@linux
async def test_two_stopped_processes_cost_one_wait(db):
    """One with the turn, one next in line: 0.1 s per transaction, for good."""
    with _held(db, db_cli._TAKE_TURN, db_cli._TAKE_NEXT):
        took = []
        for i in range(8):
            t0 = time.perf_counter()
            async with db.transaction() as conn:
                await db.save(_Row(id=str(i)), conn=conn)
            took.append(time.perf_counter() - t0)
            await asyncio.sleep(0.002)
    assert sum(t > 0.05 for t in took) <= 2, took


@linux
async def test_a_busy_loop_writes_too(db):
    """With steps longer than `_TURN_ANSWER` each turn passed it by, and it went
    back to the end of the queue without ever trying to write."""
    gen = db_cli._generation(0)
    ours, theirs = (os.open(f"{db.db_path}-wal", os.O_RDWR) for _ in range(2))
    fcntl = db_cli.fcntl.fcntl
    fcntl(ours, db_cli._OFD_SETLK, gen.take_turn)

    def _another():                     # the turn comes, and goes to the next
        time.sleep(0.05)
        fcntl(ours, db_cli._OFD_SETLK, gen.free_turn)
        time.sleep(0.02)
        fcntl(theirs, db_cli._OFD_SETLKW, gen.take_turn)

    async def _tx():
        async with db.transaction() as conn:
            await db.save(_Row(id="a"), conn=conn)

    thread = threading.Thread(target=_another)
    try:
        tx = asyncio.create_task(_tx())
        await asyncio.sleep(0.005)      # in the queue
        thread.start()
        time.sleep(0.4)
        t0 = time.perf_counter()
        await tx
        assert time.perf_counter() - t0 < 0.06      # 0.1 s more, if back in the queue
    finally:
        thread.join()
        os.close(ours)
        os.close(theirs)


@linux
def test_a_transaction_by_itself_leaves_the_turn(tmp_path):
    """A synchronous program kept it from one `run_until_complete()` to the next,
    and every other process waited 0.1 s for it."""
    db = AsyncDB(tmp_path / "a.db", "rows", _Row)
    loop = asyncio.new_event_loop()

    async def _tx():
        async with db.transaction() as conn:
            await db.save(_Row(id="a"), conn=conn)

    for _ in range(6):
        loop.run_until_complete(_tx())
        time.sleep(0.003)
    with _held(db, db_cli._TAKE_TURN):
        pass                            # raises BlockingIOError if it is taken
    loop.run_until_complete(db.close())
    loop.close()


@linux
async def test_a_thread_that_does_not_start_leaves_no_place_behind(db, monkeypatch):
    """Every later write waited 30 s in a queue nobody stood in."""
    start = threading.Thread.start

    def _no_threads(self):
        if self.name == "esuls-turn":
            raise RuntimeError("can't start new thread")
        start(self)

    before = len(_open_files(db.db_path))
    with _held(db, db_cli._TAKE_TURN):
        monkeypatch.setattr(threading.Thread, "start", _no_threads)
        async with asyncio.timeout(5):
            assert await db.save(_Row(id="a"), skip_errors=False)
        monkeypatch.undo()
        async with asyncio.timeout(5):
            assert await db.save(_Row(id="b"), skip_errors=False)
    assert len(_open_files(db.db_path)) <= before + 1


@linux
def test_a_turn_that_came_too_late_leaves_no_descriptor(tmp_path, monkeypatch):
    # However long the loop stands still, no write goes on without the turn: after one the file's
    # queue is another, whose turn is free.
    monkeypatch.setattr(db_cli, "_TURN_STUCK", 600.0)
    monkeypatch.setattr(db_cli, "_TURN_PATIENCE", 600.0)
    db = AsyncDB(tmp_path / "a.db", "rows", _Row)

    async def _use():
        await db.save(_Row(id="a"), skip_errors=False)
        await db.count()

    asyncio.run(_use())
    before = len(_open_files(db.db_path))
    for _ in range(5):
        loop, earlier = asyncio.new_event_loop(), threading.enumerate()

        async def _give_up():
            save = asyncio.create_task(db.save(_Row(id="b"), skip_errors=False))
            async with asyncio.timeout(10):
                while (place := db._file.here().lock.turn.place) is None or not place.has_next:
                    await asyncio.sleep(0.001)
            save.cancel()               # and not its place, which is the queue's
            with pytest.raises(asyncio.CancelledError):
                await save

        with _held(db, db_cli._TAKE_TURN):
            loop.run_until_complete(_give_up())
            waiting, = [thread for thread in threading.enumerate()
                        if thread.name == "esuls-turn" and thread not in earlier]
        waiting.join(10)                # it comes, and goes on, with the loop still
        assert not waiting.is_alive()
        loop.close()                    # without shutdown_asyncgens()
    asyncio.run(_use())                 # an ended loop's state goes at the next use
    assert len(_open_files(db.db_path)) <= before + 1
    asyncio.run(db.close())


async def test_a_queued_save_fails_at_its_own_deadline(db, monkeypatch):
    """Behind transactions queued after it: up to twice the 30 s."""
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 1.0)
    other = sqlite3.connect(db.db_path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")

    async def _write(i):
        await asyncio.sleep(0.1 * i)
        t0 = time.perf_counter()
        with pytest.raises(Exception, match="locked"):
            if i % 2:
                async with db.transaction():
                    pass
            else:
                await db.save(_Row(id="s"), skip_errors=False)
        return time.perf_counter() - t0

    try:
        took = await asyncio.gather(*map(_write, range(8)))
    finally:
        other.close()
    assert max(took) < 1.2, took


# ─── event loops ─────────────────────────────────────────────────────────

async def test_a_checkpoint_never_starts_inside_the_write(tmp_path, monkeypatch):
    """`asyncio.eager_task_factory` ran it at once, on the lock of the write that
    was ending: transactions of another loop were committed in part."""
    inside, started = [], []
    inline, run = db_cli._inline_write, db_cli._run_checkpoint

    def _inline(*args):
        inside.append(1)
        try:
            return inline(*args)
        finally:
            inside.pop()

    async def _run(*args):
        started.append(bool(inside))
        await run(*args)

    monkeypatch.setattr(db_cli, "_inline_write", _inline)
    monkeypatch.setattr(db_cli, "_run_checkpoint", _run)
    monkeypatch.setattr(db_cli, "_commits_off_loop", lambda key: False)
    monkeypatch.setattr(db_cli, "_CHECKPOINT_FRAMES", 50)
    asyncio.get_running_loop().set_task_factory(asyncio.eager_task_factory)
    db = AsyncDB(tmp_path / "a.db", "rows", _Row)
    for i in range(400):
        await db.save(_Row(id=str(i), note="x" * 500), skip_errors=False)
    await db.close()
    assert started and not any(started)


def _in_a_loop_of_its_own():
    """A loop running in a thread, and how to run a coroutine there."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever)
    thread.start()

    def _stop():
        loop.call_soon_threadsafe(loop.stop)
        thread.join()
        loop.close()

    return (lambda coro: asyncio.run_coroutine_threadsafe(coro, loop).result(20)), _stop


def test_a_file_closed_in_one_loop_is_closed_in_all(tmp_path):
    """The other loops kept reading the old file after a restore."""
    path = tmp_path / "a.db"
    a, stop_a = _in_a_loop_of_its_own()
    b, stop_b = _in_a_loop_of_its_own()
    try:
        db = AsyncDB(path, "rows", _Row)
        for run in (a, b):
            assert run(db.save(_Row(id="x", n=1), skip_errors=False))
            assert run(db.get_by_id("x")).n == 1
        a(db.close())
        if sys.platform == "linux":
            assert _open_files(path) == []
        c = sqlite3.connect(tmp_path / "backup.db")
        with contextlib.closing(sqlite3.connect(path)) as src:
            src.backup(c)
        c.execute("UPDATE rows SET n = 77")
        c.commit()
        c.close()
        for name in ("a.db-wal", "a.db-shm"):
            (tmp_path / name).unlink(missing_ok=True)
        os.replace(tmp_path / "backup.db", path)
        assert [run(db.get_by_id("x")).n for run in (a, b)] == [77, 77]
        a(db.close())
    finally:
        stop_a()
        stop_b()


@pytest.mark.parametrize("how", ["closed", "stopped"])
def test_close_when_the_first_use_was_in_a_loop_that_is_over(tmp_path, how):
    """It waited for a task of that loop: RuntimeError, then forever."""
    db = AsyncDB(tmp_path / "a.db", "ev", _Event)
    first = asyncio.new_event_loop()
    first.run_until_complete(db.save(_Event(id="a", at=datetime.now(timezone.utc))))
    if how == "closed":
        first.close()

    async def _close():
        async with asyncio.timeout(10):
            await db.close()

    asyncio.run(_close())
    if sys.platform == "linux":
        assert _open_files(db.db_path) == []
    if how == "stopped":
        first.run_until_complete(asyncio.sleep(0))
        first.close()


def test_a_checkpoint_ends_although_its_loop_has_stopped(tmp_path, monkeypatch):
    """`run_until_complete(db.save())` returned with a checkpoint under way: the
    file stayed locked, for every process, until the loop ran again."""
    take = db_cli._checkpoint_file

    def _slow(path, writer=None):
        time.sleep(0.1)
        return take(path, None)         # as when a reader keeps the WAL going

    monkeypatch.setattr(db_cli, "_checkpoint_file", _slow)
    db = AsyncDB(tmp_path / "a.db", "rows", _Row)
    loop = asyncio.new_event_loop()

    async def _start():
        await db.save(_Row(id="a"), skip_errors=False)
        with monkeypatch.context() as short:
            short.setattr(db_cli, "_CHECKPOINT_FRAMES", 1)
            task = asyncio.ensure_future(db_cli._run_checkpoint(db._file))
            await asyncio.sleep(0.03)
        return task

    task = loop.run_until_complete(_start())
    assert not task.done()
    # The loop does not run meanwhile. As long as a slow disk may take.
    with contextlib.closing(sqlite3.connect(db.db_path, timeout=20)) as other:
        other.execute("BEGIN IMMEDIATE")        # another process
        other.execute("ROLLBACK")

    async def _save():
        async with asyncio.timeout(5):
            return await db.save(_Row(id="b"), skip_errors=False)

    assert asyncio.run(_save())                 # another loop of this one
    loop.run_until_complete(asyncio.wait_for(task, 5))
    assert loop.run_until_complete(db.save(_Row(id="c"), skip_errors=False))
    loop.run_until_complete(db.close())
    loop.close()


def test_dates_are_rewritten_with_one_loop_per_operation(tmp_path):
    """Each `asyncio.run()` cancelled the look, and it was marked as done."""
    path = tmp_path / "a.db"
    c = sqlite3.connect(path)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE ev (id TEXT NOT NULL PRIMARY KEY, at TEXT)")
    c.execute("INSERT INTO ev VALUES ('old', '2026-06-01T10:00:00+02:00')")
    c.commit()
    db = AsyncDB(path, "ev", _Event)
    for i in range(50):
        asyncio.run(db.save(_Event(id=str(i), at=datetime.now(timezone.utc)), skip_errors=False))
        time.sleep(0.002)
    assert c.execute("SELECT at FROM ev WHERE id = 'old'").fetchone()[0] == (
        "2026-06-01T08:00:00+00:00")
    c.close()
    asyncio.run(db.close())


# ─── transactions ────────────────────────────────────────────────────────

@pytest.mark.parametrize("undone_by", ["rollback", "savepoint"])
async def test_a_table_first_used_in_what_is_undone(db, undone_by):
    """It was taken for ready, and did not exist for the rest of the process."""
    other = AsyncDB(db.db_path, "other", _Other)
    async with db.transaction() as conn:
        await db.save(_Row(id="1"), conn=conn)
        if undone_by == "rollback":
            await other.save(_Other(id="x"), conn=conn)
            conn.rollback()
        else:
            with contextlib.suppress(ValueError), conn.begin_nested():
                await other.save(_Other(id="x"), conn=conn)
                raise ValueError
    assert await other.save(_Other(id="y"), skip_errors=False)
    assert [r.id for r in await other.find()] == ["y"]
    async with db.transaction() as conn:        # and one that is not undone
        third = AsyncDB(db.db_path, "third", _Other)
        await third.save(_Other(id="z"), conn=conn)
    assert third._db_key in db._file.opened.ready
    await other.close()
    await third.close()


@pytest.mark.parametrize("write", ["save", "transaction", "update_many"])
async def test_a_transaction_ctrl_c_left_open_is_rolled_back(db, write):
    """"cannot start a transaction within a transaction", for good."""
    db._file.here().lock.writer().dbapi.execute("BEGIN IMMEDIATE")
    async with asyncio.timeout(5):
        if write == "save":
            assert await db.save(_Row(id="a"), skip_errors=False)
        elif write == "transaction":
            async with db.transaction() as conn:
                await db.save(_Row(id="a"), conn=conn, skip_errors=False)
        else:
            assert await db.update_many({"n": 3}, id="0") == 1
    with contextlib.closing(sqlite3.connect(db.db_path, timeout=0)) as other:
        other.execute("BEGIN IMMEDIATE")


async def test_a_result_half_read_does_not_lock_the_file(db):
    """Kept after the block, it kept the writer on the old snapshot: "database
    is locked", with nobody holding the lock."""
    await db.save_batch([_Row(id=str(i), n=i) for i in range(500)])
    async with db.transaction() as conn:
        res = await conn.execute(text("SELECT n FROM rows ORDER BY n"))
        assert res.fetchone()[0] == 0
        rest = await conn.execute(text("SELECT count(*) FROM rows"))
    with contextlib.closing(sqlite3.connect(db.db_path)) as other:
        other.execute("UPDATE rows SET note = 'x'")
        other.commit()
    async with asyncio.timeout(5):
        assert await db.save(_Row(id="a"), skip_errors=False)
    assert res.fetchone()[0] == 1                   # and it still reads, as before
    assert [r[0] for r in res.fetchall()] == list(range(2, 500))
    assert rest.scalar() == 500


async def test_update_many_by_key_leaves_the_loop_on_a_slow_disk(db, monkeypatch):
    monkeypatch.setattr(db_cli, "_commits_off_loop", lambda file: True)
    threads = []
    timed = db_cli._timed
    monkeypatch.setattr(db_cli, "_timed", lambda file, fn, *a: (
        threads.append(threading.current_thread()), timed(file, fn, *a))[1])
    assert await db.update_many({"n": 3}, id="0") == 1
    assert threads and threading.main_thread() not in threads


def test_errors_are_judged_by_sqlite_s_own_words():
    """The SQL and the values are in SQLAlchemy's text."""
    def _wrapped(orig, sql, params):
        return db_cli.sa_exc.IntegrityError(sql, params, orig)

    unique = sqlite3.IntegrityError("UNIQUE constraint failed: t.closed_at")
    e = _wrapped(unique, "INSERT INTO t (closed_at) VALUES (?)", ("database is locked",))
    assert not db_cli._is_sqlite_busy(e) and not db_cli._db_closed(e)
    closed = sqlite3.ProgrammingError("Cannot operate on a closed database.")
    assert db_cli._db_closed(closed) and db_cli._db_closed(_wrapped(closed, "SELECT 1", ()))
    assert db_cli._is_sqlite_busy(sqlite3.OperationalError("database is locked"))


async def test_a_failed_fsync_is_remembered_until_the_wal_is_emptied(tmp_path):
    """A close() that another process's read kept from copying the WAL forgot it."""
    db = AsyncDB(tmp_path / "a.db", "rows", _Row, synchronous="FULL")
    await db.save(_Row(id="a"), skip_errors=False)
    file = db._file
    reader = sqlite3.connect(db.db_path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM rows").fetchall()
    await db.save(_Row(id="b"), skip_errors=False)
    file.fsync_failed = OSError(5, "Input/output error")
    try:
        await db.close()
        assert file.fsync_failed is not None
        with pytest.raises(sa_exc.StatementError, match="Input/output error"):
            await db.save(_Row(id="c"))
        reader.close()
        await db.close()
        assert file.fsync_failed is None
        assert await db.save(_Row(id="c"), skip_errors=False)
    finally:
        file.fsync_failed = None
        await db.close()


# ─── closing, reading ────────────────────────────────────────────────────

@pytest.mark.skipif(sys.platform != "linux", reason="/proc")
async def test_close_leaves_nothing_open(tmp_path):
    """The connection of a read under way, or of the look at the dates, went
    back to a pool nobody would empty: open until a garbage collection."""
    gc.disable()
    try:
        path = tmp_path / "a.db"
        db = AsyncDB(path, "ev", _Event)
        at = datetime.now(timezone(timedelta(hours=1)))
        await db.save_batch([_Event(id=str(i), at=at) for i in range(20_000)])
        await db.close()
        for _ in range(3):
            db = AsyncDB(path, "ev", _Event)
            await db.count(id="0")
            reads = [asyncio.create_task(db.find()) for _ in range(3)]
            await asyncio.sleep(0.005)
            await db.close()
            await asyncio.wait(reads)
            assert _open_files(path) == []
    finally:
        gc.enable()


@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() == 0, reason="needs permissions")
async def test_a_connection_that_fails_to_open_is_closed(tmp_path):
    path = tmp_path / "ro" / "a.db"
    path.parent.mkdir()
    db = AsyncDB(path, "rows", _Row)
    await db.save(_Row(id="a"), skip_errors=False)
    await db.close()
    path.parent.chmod(0o500)
    path.chmod(0o400)
    gc.disable()
    try:
        for _ in range(5):
            with pytest.raises(Exception):
                await db.save(_Row(id="b"), skip_errors=False)
        assert len(_open_files(path)) <= 1
    finally:
        gc.enable()
        path.parent.chmod(0o700)
        path.chmod(0o600)
        await db.close()


async def test_what_reads_the_table_leaves_the_loop(db):
    """With two filters SQLite uses one index and tests the rest row by row; with
    two ORDER BY columns it sorts."""
    assert db._bounded({"id": "a", "note": "x"}, None)
    assert db._bounded({"name": "a"}, 10)
    assert db._bounded({"name": "a"}, None, rows=False)
    assert db._bounded({}, 10, "-n")
    assert not db._bounded({"name": "a", "note": "x"}, None, rows=False)
    assert not db._bounded({"name": "a", "n": 1}, 1)
    assert not db._bounded({}, 10, ["name", "n"])


async def test_stream_gives_the_loop_its_steps(db):
    await db.save_batch([_Row(id=str(i)) for i in range(40_000)])
    steps, stop = 0, False

    async def _beat():
        nonlocal steps
        while not stop:
            steps += 1
            await asyncio.sleep(0)

    beat = asyncio.create_task(_beat())
    first = None
    async for _ in db.stream(batch_size=50_000):
        first = steps if first is None else first
        last = steps
    stop = True
    await beat
    assert last - first >= 3            # none, from the first row to the last
