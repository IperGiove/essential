"""WAL checkpoints: in a thread, holding the file's write lock.

A checkpoint copies the WAL into the database and fsyncs both. SQLite runs it
inside the COMMIT that makes the WAL long, which put those fsyncs on the event
loop. Now the writer leaves it to a background task. What has to hold:

* the loop and the reads go on while it runs, the writers wait;
* no process can commit meanwhile: that is what keeps the WAL from growing
  without limit, and what stays clear of SQLite's WAL-reset bug;
* it is best effort: it never fails a write, and a missed one is made up for.
"""
import asyncio
import contextlib
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field

import pytest
import sqlalchemy.exc as sa_exc

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel

# Pages that start a checkpoint in these tests, instead of 1000.
FRAMES = 60
# A loop that keeps beating never goes this long between beats.
MAX_GAP = 0.25


@dataclass
class _Row(IdModel):
    name: str = field(default="", metadata={"index": True})
    n: int = 0


@pytest.fixture(autouse=True)
def _short_wal(monkeypatch):
    monkeypatch.setattr(db_cli, "_CHECKPOINT_FRAMES", FRAMES)
    monkeypatch.setattr(db_cli, "_LOOK_EVERY", 4)


@pytest.fixture(params=["NORMAL", "FULL"])
async def db(tmp_path, request):
    d = AsyncDB(tmp_path / "ckpt.db", "rows", _Row, synchronous=request.param)
    await d.count()
    yield d
    await d.close()


class _Spy:
    """Wraps `_checkpoint_file`: what ran, where, and for how long to hold it."""

    def __init__(self):
        self.results: list = []
        self.threads: list = []
        self.hold = 0.0
        self.error = None
        self.running = threading.Event()
        self.during = None

    def install(self, monkeypatch):
        real = db_cli._checkpoint_file

        def _checkpoint_file(path, *rest):
            self.threads.append(threading.current_thread())
            self.running.set()
            try:
                if self.during is not None:
                    self.during(path)
                time.sleep(self.hold)
                if self.error is not None:
                    raise self.error
                self.results.append(real(path, *rest))
                return self.results[-1]
            finally:
                self.running.clear()

        monkeypatch.setattr(db_cli, "_checkpoint_file", _checkpoint_file)
        return self


@pytest.fixture
def spy(monkeypatch):
    return _Spy().install(monkeypatch)


@contextlib.asynccontextmanager
async def _heartbeat():
    gaps: list[float] = []

    async def _beat():
        last = time.perf_counter()
        while True:
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    task = asyncio.create_task(_beat())
    await asyncio.sleep(0.02)
    try:
        yield gaps
        await asyncio.sleep(0.02)
    finally:
        task.cancel()


def _task(db):
    return db._file.here().checkpoint


async def _write_until_checkpoint(db, spy, writes=400):
    """Save until a checkpoint is running in its thread (set `spy.hold` first)."""
    assert spy.hold, "it would be over before anyone could look"
    for i in range(writes):
        await db.save(_Row(name=f"w{i}"), skip_errors=False)
        task = _task(db)
        while task is not None and not task.done():
            if spy.running.is_set():
                return
            await asyncio.sleep(0.001)
    raise AssertionError("no checkpoint started")


async def _settled(db):
    task = _task(db)
    if task is not None:
        await asyncio.wait((task,))


def _in_main_file(path) -> int:
    """Rows already in the database file itself, read as if the WAL did not exist.

    In another process: an `immutable` connection closes the file without
    SQLite's bookkeeping, which would cost this process its locks on it.
    """
    code = (
        "import sqlite3, sys; "
        "c = sqlite3.connect(f'file:{sys.argv[1]}?immutable=1', uri=True); "
        "print(c.execute('SELECT COUNT(*) FROM rows').fetchone()[0])"
    )
    done = subprocess.run(
        [sys.executable, "-c", code, str(path)], capture_output=True, text=True, check=True,
    )
    return int(done.stdout)


# ─── the loop goes on, the writers wait ──────────────────────────────────

async def test_a_checkpoint_stops_neither_the_loop_nor_the_reads(db, spy):
    await db.save(_Row(id="x", name="x"), skip_errors=False)
    spy.hold = 0.5
    async with _heartbeat() as gaps:
        await _write_until_checkpoint(db, spy)
        t0 = time.perf_counter()
        assert (await db.get_by_id("x")).name == "x"
        assert len(await db.find(name="x", limit=1)) == 1
        assert await db.count() > 0
        assert time.perf_counter() - t0 < 0.3, "a read waited for the checkpoint"
        assert spy.running.is_set()

        write = asyncio.create_task(db.save(_Row(id="y"), skip_errors=False))
        await asyncio.sleep(0.05)
        assert not write.done(), "a write went in beside the checkpoint"
        assert await write
        assert not spy.running.is_set()
    assert max(gaps) < MAX_GAP, f"the loop froze for {max(gaps):.2f}s"
    assert threading.main_thread() not in spy.threads


async def test_no_process_can_commit_during_a_checkpoint(db, spy):
    """SQLite's WAL-reset bug needs a commit at the instant a checkpoint starts."""
    answers = []

    def _other_writer(path):
        other = sqlite3.connect(path, timeout=0, isolation_level=None)
        try:
            other.execute("BEGIN IMMEDIATE")
            answers.append("took the write lock")
            other.execute("ROLLBACK")
        except sqlite3.OperationalError as e:
            answers.append(str(e))
        finally:
            other.close()

    spy.during = _other_writer
    await _write_until_checkpoint_done(db, spy)
    assert answers and set(answers) == {"database is locked"}

    other = sqlite3.connect(db.db_path, timeout=0, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")            # and it is free again afterwards
        other.execute("ROLLBACK")
    finally:
        other.close()


async def _write_until_checkpoint_done(db, spy, writes=400):
    for i in range(writes):
        await db.save(_Row(name=f"d{i}"), skip_errors=False)
        await asyncio.sleep(0)
        if spy.results:
            break
    await _settled(db)
    assert spy.results, "no checkpoint ran"


async def test_a_checkpoint_does_not_wait_for_the_loops_thread_pool(db, spy):
    """It holds the write lock: waiting there for a long read would stop writes."""
    loop = asyncio.get_running_loop()
    release = threading.Event()
    blockers = [loop.run_in_executor(None, release.wait) for _ in range(64)]
    try:
        if db_cli._synchronous_by_path[str(db.db_path)] == "FULL":
            pytest.skip("a durable COMMIT runs in that pool itself")
        await asyncio.wait_for(_write_until_checkpoint_done(db, spy), 5)
    finally:
        release.set()
        await asyncio.gather(*blockers)


async def test_no_thread_is_left_behind(db, spy):
    """An idle one would make a later `os.fork()` in this process unsafe."""
    await _write_until_checkpoint_done(db, spy)
    for thread in spy.threads:
        thread.join(2)
        assert not thread.is_alive()


# ─── every write path, and a WAL that stays short ────────────────────────

async def _by_save(db, i):
    await db.save_each([_Row(name=f"{i}-{j}") for j in range(10)])


async def _by_transaction(db, i):
    async with db.transaction() as conn:
        for j in range(10):
            await db.save(_Row(name=f"{i}-{j}"), conn=conn, skip_errors=False)


async def _by_batch(db, i):
    await db.save_batch([_Row(name=f"{i}-{j}") for j in range(10)])


async def _by_concurrent_saves(db, i):
    await asyncio.gather(*(
        db.save(_Row(name=f"{i}-{j}"), skip_errors=False) for j in range(10)
    ))


@pytest.mark.parametrize(
    "write", [_by_save, _by_transaction, _by_batch, _by_concurrent_saves],
)
async def test_the_wal_stays_short_whatever_writes(db, spy, write):
    for i in range(120):
        await write(db, i)
        await asyncio.sleep(0)
    await _settled(db)
    assert await db.count() == 1200
    assert len(spy.results) >= 3
    longest = max(pages for _, pages in spy.results)
    assert longest < FRAMES * 4, f"the WAL reached {longest} pages"
    assert _in_main_file(db.db_path) > 600


async def test_the_wal_starts_over_with_another_process_writing(db, spy):
    """Beside the writers, a checkpoint never catches up and the WAL only grows:
    0.20.0 with 8 processes reached 940 MB in 12 s."""
    code = (
        "import sqlite3, sys, time\n"
        "c = sqlite3.connect(sys.argv[1], timeout=10, isolation_level=None)\n"
        "c.execute('PRAGMA synchronous=NORMAL'); c.execute('PRAGMA wal_autocheckpoint=0')\n"
        "print('up', flush=True)\n"
        "end = time.time() + 1.5\n"
        "i = 0\n"
        "while time.time() < end:\n"
        "    c.execute('INSERT INTO rows (id, name, n) VALUES (?, ?, 0)', (f'p{i}', 'p')); i += 1\n"
        "    time.sleep(0.0005)\n"
    )
    other = subprocess.Popen(
        [sys.executable, "-c", code, str(db.db_path)], stdout=subprocess.PIPE, text=True,
    )
    try:
        assert await asyncio.to_thread(other.stdout.readline) == "up\n"
        i = 0
        while other.poll() is None:
            await db.save(_Row(name=f"m{i}"), skip_errors=False)
            await asyncio.sleep(0.0005)
            i += 1
    finally:
        other.wait()
        other.stdout.close()
    assert other.returncode == 0
    await _settled(db)
    # Not its length: how much the other process writes between two checkpoints
    # depends on the disk. Beside the writers it stays the same WAL to the end.
    wals = {salts for salts, _ in spy.results}
    assert len(spy.results) >= 2
    assert len(wals) > len(spy.results) // 2, (
        f"{len(spy.results)} checkpoints, and the WAL started over {len(wals) - 1} times"
    )


async def test_a_wal_emptied_while_waiting_for_the_file_is_left_alone(db, spy, monkeypatch):
    """Every process and event loop that finds the WAL long queues for the file to
    checkpoint it: with three processes, half of the checkpoints were for nothing."""
    file = db._file
    real, waited = db_cli._begin_immediate, []

    async def _begin_immediate(lock, dbapi, deadline):
        if not waited:
            waited.append(True)
            with contextlib.closing(sqlite3.connect(file.path, isolation_level=None)) as other:
                other.execute("PRAGMA wal_checkpoint(PASSIVE)")
                other.execute("CREATE TABLE theirs (n)")        # the WAL starts over
        await real(lock, dbapi, deadline)

    monkeypatch.setattr(db_cli, "_after_commit", lambda file, writer: None)
    async with db.transaction() as conn:
        for i in range(200):
            await db.save(_Row(name=f"{i}" * 1000), conn=conn, skip_errors=False)
    assert db_cli._wal_salts_at(file.path, FRAMES) is not None
    monkeypatch.setattr(db_cli, "_begin_immediate", _begin_immediate)
    await db_cli._run_checkpoint(file)
    assert waited and not spy.results
    assert not file.here().lock.writer().dbapi.in_transaction


async def test_an_old_snapshot_does_not_cause_a_checkpoint_per_write(db, spy):
    """A reader that stays open keeps the WAL from starting over: try again as it
    grows, not at every look — each try holds the write lock."""
    reader = sqlite3.connect(db.db_path, isolation_level=None)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM rows").fetchone()
        for i in range(300):
            await db.save(_Row(name=f"s{i}"), skip_errors=False)
            await asyncio.sleep(0)
        await _settled(db)
        pages = spy.results[-1][1]
        assert pages > FRAMES * 3                           # it could not start over
        assert len(spy.results) <= pages // FRAMES + 1
        reader.execute("COMMIT")
        before = len(spy.results)
        for i in range(200):
            await db.save(_Row(name=f"t{i}"), skip_errors=False)
            await asyncio.sleep(0)
        await _settled(db)
        assert len(spy.results) > before
        assert spy.results[-1][1] < pages, "the WAL never started over"
    finally:
        reader.close()


def test_nor_one_per_loop(tmp_path, spy):
    """With an `asyncio.run()` for each write: 600 checkpoints for 600 saves."""
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    asyncio.run(db.count())
    reader = sqlite3.connect(db.db_path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM rows").fetchone()
    i = 0
    while not spy.results:
        i += 1
        assert i < 400
        asyncio.run(db.save(_Row(name="x" * 2000), skip_errors=False))
    for _ in range(12):                                 # less than FRAMES pages
        asyncio.run(db.save(_Row(), skip_errors=False))
    assert len(spy.results) == 1
    reader.close()
    asyncio.run(db.close())


def test_the_rows_of_every_loop_count_for_the_next_look(tmp_path, monkeypatch):
    """Eight loops that wrote each looked every 32 rows of its own: the fsync that bounds
    what a power cut undoes began up to 256 rows late."""
    looks, real = [], db_cli._wal_reaches

    def _wal_reaches(path, *frames):
        looks.append(frames)
        return real(path, *frames)
    monkeypatch.setattr(db_cli, "_wal_reaches", _wal_reaches)
    # After a write that took long, as all do on a busy machine, the next one looks however few
    # the rows: here only those count.
    monkeypatch.setattr(db_cli, "_BIG_WRITE", float("inf"))
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    loops = [asyncio.new_event_loop() for _ in range(4)]
    loops[0].run_until_complete(db.save(_Row(), skip_errors=False))
    monkeypatch.setattr(db_cli, "_LOOK_EVERY", 8)
    looks.clear()
    db._file.opened.not_looked_at = 0
    for _ in range(4):
        for loop in loops:
            loop.run_until_complete(db.save(_Row(), skip_errors=False))
    assert len(looks) == 2
    loops[0].run_until_complete(db.close())
    for loop in loops:
        loop.close()


def test_the_error_of_a_checkpoint_the_loop_did_not_wait_for_is_kept(tmp_path, spy):
    """`asyncio.run()` cancels it as the write ends: what a failed fsync may have lost
    was confirmed by the next."""
    db = AsyncDB(tmp_path / "x.db", "rows", _Row, synchronous="FULL")
    asyncio.run(db.count())
    spy.error = sqlite3.OperationalError("disk I/O error")
    spy.error.sqlite_errorcode = 10 | (4 << 8)          # SQLITE_IOERR_FSYNC
    spy.hold = 0.1
    for _ in range(400):
        has_failed = bool(spy.threads)
        try:
            asyncio.run(db.save(_Row(name="x" * 2000), skip_errors=False))
        except sa_exc.OperationalError as e:
            assert "fsync" in str(e)
            break
        assert not has_failed           # this one was confirmed after it
    assert has_failed and db._file.fsync_failed is not None
    spy.error = None
    asyncio.run(db.close())


async def test_writes_that_never_yield_are_caught_by_the_backstop(tmp_path, monkeypatch, spy):
    """A plain loop of `await db.save()` never gives the event loop back, so the
    background task cannot start: the writer checkpoints by itself, further on.

    Since 0.26.0 such a loop does give the loop a step every `_YIELD_EVERY`;
    the backstop stays for writes faster than that, so it is tested without."""
    monkeypatch.setattr(db_cli, "_CHECKPOINT_BACKSTOP", 200)
    monkeypatch.setattr(db_cli, "_YIELD_EVERY", float("inf"))
    # Nor on a busy disk, whose COMMITs go to a thread: waiting for it yields.
    monkeypatch.setattr(db_cli, "_commits_off_loop", lambda key: False)
    path = tmp_path / "tight.db"
    db = AsyncDB(path, "rows", _Row)
    await db.count()
    for i in range(400):
        await db.save(_Row(name=f"l{i}"), skip_errors=False)
    assert not spy.threads, "something yielded: this no longer tests the backstop"
    assert (tmp_path / "tight.db-wal").stat().st_size < 300 * (4096 + 24)
    await db.close()
    assert _in_main_file(path) == 400


def test_a_loop_per_write_still_checkpoints(tmp_path, spy):
    """`asyncio.run()` around each write cancels what is left when the write ends."""
    path = tmp_path / "loops.db"
    db = AsyncDB(path, "rows", _Row)
    for i in range(250):
        asyncio.run(db.save(_Row(name=f"l{i}"), skip_errors=False))
    assert len(spy.results) >= 3
    assert max(pages for _, pages in spy.results) < FRAMES * 2
    asyncio.run(db.close())
    assert _in_main_file(path) == 250


# ─── reading the WAL's length ────────────────────────────────────────────

def test_the_wal_length_is_read_from_its_salts(tmp_path):
    path = str(tmp_path / "salts.db")
    c = sqlite3.connect(path, isolation_level=None)
    try:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA wal_autocheckpoint=0")
        assert db_cli._wal_salts_at(path, 1) is None            # empty WAL
        c.execute("CREATE TABLE t (a)")
        for i in range(40):
            c.execute("INSERT INTO t VALUES (?)", ("x" * 3000,))
        pages = c.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()[1]
        first = db_cli._wal_salts_at(path, pages)
        assert first is not None and first == db_cli._wal_salts_at(path, 1)
        assert db_cli._wal_salts_at(path, pages + 1) is None

        c.execute("INSERT INTO t VALUES (1)")                   # starts the WAL over
        assert (tmp_path / "salts.db-wal").stat().st_size > pages * 4096
        assert db_cli._wal_salts_at(path, 1) not in (None, first)
        assert db_cli._wal_salts_at(path, pages) is None, "counted an old page"
    finally:
        c.close()
    assert db_cli._wal_salts_at(str(tmp_path / "none.db"), 1) is None


# ─── best effort ─────────────────────────────────────────────────────────

async def test_a_failed_checkpoint_fails_no_write_and_is_tried_again(db, spy):
    spy.error = sqlite3.OperationalError("disk I/O error")
    for i in range(200):
        assert await db.save(_Row(name=f"e{i}"), skip_errors=False)
        await asyncio.sleep(0)
    await _settled(db)
    assert len(spy.threads) > 1 and not spy.results
    spy.error = None
    await _write_until_checkpoint_done(db, spy)
    assert await db.count() >= 200


async def test_a_cancelled_checkpoint_gives_the_write_lock_back_once_done(db, spy):
    spy.hold = 0.2
    await _write_until_checkpoint(db, spy)
    task = _task(db)
    task.cancel()
    assert await db.save(_Row(id="after"), skip_errors=False)
    assert task.cancelled() and not spy.running.is_set()
    assert (await db.get_by_id("after")) is not None


# ─── close() ─────────────────────────────────────────────────────────────

async def test_close_waits_for_the_checkpoint_and_folds_the_wal(tmp_path, spy):
    db = AsyncDB(tmp_path / "closing.db", "rows", _Row)
    await db.count()
    spy.hold = 0.2
    await _write_until_checkpoint(db, spy)
    rows = await db.count()
    await db.close()
    assert not spy.running.is_set()
    wal = tmp_path / "closing.db-wal"
    assert not wal.exists() or wal.stat().st_size == 0
    assert _in_main_file(tmp_path / "closing.db") == rows
    assert db._file.opened.reader is None


async def test_close_does_not_freeze_the_loop_behind_another_process(tmp_path):
    """PRAGMA optimize and the final checkpoint wait for the file inside SQLite."""
    path = tmp_path / "busy.db"
    db = AsyncDB(path, "rows", _Row)
    await db.save(_Row(name="a"), skip_errors=False)
    other = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")

    def _release():
        other.execute("COMMIT")
        other.close()

    timer = threading.Timer(0.6, _release)
    timer.start()
    try:
        async with _heartbeat() as gaps:
            await db.close()
    finally:
        timer.join()
    assert max(gaps) < MAX_GAP, f"the loop froze for {max(gaps):.2f}s"


def test_close_still_works_while_the_interpreter_exits(tmp_path):
    """No thread can start from an `atexit` handler: close() does without."""
    path = tmp_path / "exit.db"
    code = f"""
import asyncio, atexit
from dataclasses import dataclass
from esuls.db_cli import AsyncDB, IdModel

@dataclass
class Row(IdModel):
    name: str = ""

db = AsyncDB({str(path)!r}, "rows", Row)
atexit.register(lambda: (asyncio.run(db.close()), print("closed")))
asyncio.run(db.save(Row(name="a"), skip_errors=False))
"""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.stdout == "closed\n", done.stderr
    assert "Traceback" not in done.stderr, done.stderr
    wal = tmp_path / "exit.db-wal"
    assert not wal.exists() or wal.stat().st_size == 0
    assert _in_main_file(path) == 1
