"""The write path: lock wait on the loop, precompiled point writes, group commit.

Three properties, each one measured as broken or slow before it was changed:

* waiting for ANOTHER connection's write lock no longer freezes the event loop
  (it used to wait inside SQLite, on the loop, for up to 30 s);
* `save` / `update_fields` / `delete` run a statement compiled once, and store
  exactly what the SQLAlchemy path stored, raising the same exception types;
* point writes that find the writer busy are committed together, one COMMIT
  per group, each write isolated in its own SAVEPOINT.

The "other process" is a plain sqlite3 connection holding `BEGIN IMMEDIATE`:
SQLite locks the file per connection, so it blocks the writer exactly as a
second process would, without the cost of spawning one.
"""
import asyncio
import contextlib
import contextvars
import enum
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timezone
from decimal import Decimal
from typing import Dict, List, Optional

import pytest
import sqlalchemy.exc as sa_exc
from sqlalchemy import text

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, BaseModel, IdModel

# The lock is held this long by the "other process". Long enough that a frozen
# loop is unmistakable, short enough to keep the suite fast.
HOLD = 0.6
# A loop that keeps beating never goes this long between beats.
MAX_GAP = 0.25


@dataclass
class _Row(BaseModel):
    name: str = field(default=None, metadata={"index": True})
    email: Optional[str] = field(default=None, metadata={"unique": True})
    other: Optional[str] = field(default=None)
    n: int = field(default=0)


@pytest.fixture
async def db(tmp_path):
    d = AsyncDB(tmp_path / "write_path.db", "rows", _Row)
    await d.count()                     # file + schema exist before anyone locks it
    yield d
    await d.close()


def _hold_lock(path, seconds: float) -> threading.Timer:
    """Take the file's write lock on another connection; release it after `seconds`."""
    other = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")

    def _release():
        other.execute("COMMIT")
        other.close()

    timer = threading.Timer(seconds, _release)
    timer.start()
    return timer


@contextlib.asynccontextmanager
async def _heartbeat():
    """Yield a list that fills with the gaps between beats of a 5 ms ticker."""
    gaps: list[float] = []
    stop = False

    async def beat():
        last = time.perf_counter()
        while not stop:
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    task = asyncio.create_task(beat())
    await asyncio.sleep(0.02)
    try:
        yield gaps
    finally:
        stop = True
        await task


def _count_rows(path, where: str = "1") -> int:
    other = sqlite3.connect(path)
    try:
        return other.execute(f"SELECT COUNT(*) FROM rows WHERE {where}").fetchone()[0]
    finally:
        other.close()


# ---- 1. the wait for another connection's lock leaves the loop free ------


async def _write_ops(db):
    """(label, coroutine factory) for every kind of write, run under the lock."""
    await db.save(_Row(id="u", name="u"), skip_errors=False)
    await db.save(_Row(id="d", name="d"), skip_errors=False)

    async def transaction():
        async with db.transaction() as conn:
            await conn.execute(text("INSERT INTO rows (id, name, n) VALUES ('t', 't', 1)"))

    return [
        ("save", lambda: db.save(_Row(name="s"), skip_errors=False)),
        ("update_fields", lambda: db.update_fields("u", n=5)),
        ("delete", lambda: db.delete("d")),
        ("transaction", transaction),
        ("save_batch", lambda: db.save_batch([_Row(name="b1"), _Row(name="b2")])),
        ("update_many", lambda: db.update_many({"n": 9}, name="u")),
        ("delete_many", lambda: db.delete_many(other="nothing")),
    ]


async def test_every_write_waits_for_the_lock_without_freezing_the_loop(db):
    for label, op in await _write_ops(db):
        timer = _hold_lock(db.db_path, HOLD)
        try:
            async with _heartbeat() as gaps:
                t0 = time.perf_counter()
                await op()
                waited = time.perf_counter() - t0
        finally:
            timer.join()
        assert waited >= HOLD * 0.8, f"{label}: did not wait for the lock ({waited:.2f}s)"
        assert max(gaps) < MAX_GAP, (
            f"{label}: the loop froze for {max(gaps):.2f}s while waiting for the lock"
        )

    assert (await db.get_by_id("u")).n == 9            # update_fields, then update_many
    assert await db.get_by_id("d") is None
    assert {r.name for r in await db.find()} >= {"s", "t", "b1", "b2"}


async def test_first_use_of_a_table_waits_without_freezing_the_loop(db, tmp_path):
    """Schema init (CREATE TABLE …) takes the write lock too."""
    @dataclass
    class _Fresh(IdModel):
        label: str = ""

    fresh = AsyncDB(tmp_path / "write_path.db", "fresh", _Fresh)
    timer = _hold_lock(db.db_path, HOLD)
    try:
        async with _heartbeat() as gaps:
            assert await fresh.count() == 0
    finally:
        timer.join()
        await fresh.close()
    assert max(gaps) < MAX_GAP, f"the loop froze for {max(gaps):.2f}s"


async def test_opening_a_new_file_someone_else_is_locking_waits(tmp_path):
    """What each process meets when several create the same file at once.

    Switching a new file to WAL needs the write lock, and SQLite refuses it AT
    ONCE — no busy_timeout — to a connection that already holds a read lock,
    as the `connect` listener's `PRAGMA journal_mode=WAL` does. It used to fail
    the open with "database is locked"; now the open waits, on the loop.
    """
    path = tmp_path / "new.db"
    timer = _hold_lock(path, HOLD)           # creates the file, not in WAL, and locks it
    db = AsyncDB(path, "rows", _Row)
    try:
        async with _heartbeat() as gaps:
            t0 = time.perf_counter()
            assert await db.save(_Row(name="a"), skip_errors=False)
            waited = time.perf_counter() - t0
        assert waited >= HOLD * 0.8, f"did not wait for the lock ({waited:.2f}s)"
        assert max(gaps) < MAX_GAP, f"the loop froze for {max(gaps):.2f}s"
        assert await db.count() == 1
    finally:
        timer.join()
        await db.close()
    check = sqlite3.connect(path)
    try:
        assert check.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        check.close()


def _rows_seen_by_another_process(path) -> int:
    """Open the file in a real second process, count the rows, close it.

    Here a second connection would not do: POSIX locks belong to the process,
    so only another process can notice that this one has lost its own.
    """
    code = (
        "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); "
        "print(c.execute('SELECT COUNT(*) FROM rows').fetchone()[0]); c.close()"
    )
    done = subprocess.run(
        [sys.executable, "-c", code, str(path)], capture_output=True, text=True, check=True,
    )
    return int(done.stdout)


async def test_reopening_a_file_keeps_the_locks_of_those_using_it(tmp_path):
    """Opening a database must not cost the process its locks on that file.

    0.19.0 and 0.20.0 read the file's header with a plain `open()`. Closing it
    dropped every lock the process held on the file, so the next process to
    close the database took itself for the last one and deleted the -wal in
    use: the writes after that succeeded and were never seen again.
    """
    path = tmp_path / "shared.db"
    first, second = AsyncDB(path, "rows", _Row), AsyncDB(path, "rows", _Row)
    try:
        await first.save(_Row(name="a"), skip_errors=False)
        await second.save(_Row(name="b"), skip_errors=False)
        await first.close()                                     # `async with` in a request
        await second.save(_Row(name="c"), skip_errors=False)    # still at work
        await first.save(_Row(name="d"), skip_errors=False)     # opens the file again

        assert _rows_seen_by_another_process(path) == 4
        assert (tmp_path / "shared.db-wal").exists(), "the -wal in use was deleted"
        await second.save(_Row(name="e"), skip_errors=False)
        assert _rows_seen_by_another_process(path) == 5
    finally:
        await first.close()
        await second.close()


async def test_the_lock_wait_gives_up_after_the_deadline(db, monkeypatch):
    """The old 30 s `busy_timeout`, now a deadline on the loop — for the call as
    a whole, not per attempt."""
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.3)
    timer = _hold_lock(db.db_path, 2.0)
    try:
        async with _heartbeat() as gaps:
            t0 = time.perf_counter()
            with pytest.raises(sa_exc.OperationalError, match="locked"):
                await db.save(_Row(name="late"), skip_errors=False)
            with pytest.raises(sa_exc.OperationalError, match="locked"):
                await db.update_many({"n": 1}, name="x")
            elapsed = time.perf_counter() - t0
    finally:
        timer.join()
    # save: 0.3 s. update_many: 0.3 s plus the retry loop's short backoffs.
    assert elapsed < 1.9, f"gave up after {elapsed:.2f}s"
    assert max(gaps) < MAX_GAP
    assert _count_rows(db.db_path, "name = 'late'") == 0


# ---- 2. precompiled point writes: same bytes, same exceptions -----------


class _Color(enum.Enum):
    RED = "r"
    BLUE = "b"


class _Level(enum.IntEnum):
    LOW = 1
    HIGH = 2


@dataclass
class _Everything(IdModel):
    s: str = ""
    i: int = 0
    f: float = 0.0
    b: bool = False
    by: Optional[bytes] = None
    dt: Optional[datetime] = None
    naive: Optional[datetime] = None
    d: Optional[date] = None
    t: Optional[dtime] = None
    dec: Optional[Decimal] = None
    u: Optional[uuid.UUID] = None
    color: Optional[_Color] = None
    level: Optional[_Level] = None
    items: List[int] = field(default_factory=list)
    keyed: Dict[int, str] = field(default_factory=dict)
    absent: Optional[str] = None


def _sample(**over) -> _Everything:
    values = dict(
        s="text", i=42, f=1.5, b=True, by=b"\x00\xff",
        dt=datetime(2026, 12, 11, 10, 30, tzinfo=timezone.utc),
        naive=datetime(2026, 12, 11, 10, 30), d=date(2026, 12, 11),
        t=dtime(13, 45, 0, 500000), dec=Decimal("12345678901234567890.123456789"),
        u=uuid.UUID(int=7), color=_Color.BLUE, level=_Level.HIGH,
        items=[1, 2, 3], keyed={1: "a", 2: "b"},
    )
    values.update(over)
    return _Everything(**values)


def _raw_row(path, row_id: str) -> list:
    """Every column as SQLite stores it: (value, storage class)."""
    other = sqlite3.connect(path)
    try:
        cols = [c[1] for c in other.execute("PRAGMA table_info(everything)") if c[1] != "id"]
        sql = "SELECT " + ", ".join(f"{c}, typeof({c})" for c in cols) + " FROM everything WHERE id = ?"
        return list(other.execute(sql, (row_id,)).fetchone())
    finally:
        other.close()


async def test_point_writes_store_what_the_sqlalchemy_path_stored(tmp_path):
    db = AsyncDB(tmp_path / "types.db", "everything", _Everything)
    try:
        item = _sample(id="fast")
        await db.save(item, skip_errors=False)

        # The statement `save()` used to execute, through SQLAlchemy.
        reference = _sample(id="sqla")
        row = db._item_to_row(reference)
        async with db.transaction() as conn:
            await conn.execute(db._build_upsert(("id",)).values(**row))
        assert _raw_row(db.db_path, "fast") == _raw_row(db.db_path, "sqla")

        # update_fields, against SQLAlchemy's UPDATE … SET.
        changes = dict(dec=Decimal("0.1"), keyed={3: "c"}, color=_Color.RED,
                       dt=datetime(2027, 1, 1), by=None)
        assert await db.update_fields("fast", **changes)
        from sqlalchemy import update
        async with db.transaction() as conn:
            await conn.execute(
                update(db._table).where(db._table.c.id == "sqla").values(**changes)
            )
        assert _raw_row(db.db_path, "fast") == _raw_row(db.db_path, "sqla")

        assert await db.delete("fast") is True
        assert await db.delete("fast") is False
    finally:
        await db.close()


async def test_point_writes_raise_sqlalchemy_exceptions(db):
    await db.save(_Row(name="a", email="a@x"), skip_errors=False)

    with pytest.raises(sa_exc.IntegrityError) as info:
        await db.save(_Row(name="b", email="a@x"), skip_errors=False)
    assert isinstance(info.value.orig, sqlite3.IntegrityError)

    other = await db.save(_Row(id="b", name="b", email="b@x"), skip_errors=False)
    assert other
    with pytest.raises(sa_exc.IntegrityError):
        await db.update_fields("b", email="a@x")

    # skip_errors swallows DB errors, and only those.
    assert await db.save(_Row(name="c", email="a@x"), skip_errors=True) is False


async def test_a_value_its_type_rejects_is_a_statement_error(tmp_path):
    @dataclass
    class _Money(IdModel):
        amount: Optional[Decimal] = None

    db = AsyncDB(tmp_path / "money.db", "money", _Money)
    try:
        with pytest.raises(sa_exc.StatementError):
            await db.save(_Money(amount="not a number"), skip_errors=False)
        assert await db.save(_Money(amount="not a number"), skip_errors=True) is False
        assert await db.count() == 0
    finally:
        await db.close()


async def test_point_writes_inside_a_transaction_use_the_compiled_statements(db):
    async with db.transaction() as conn:
        await db.save(_Row(id="x", name="x"), conn=conn)
        assert await db.update_fields("x", n=3, conn=conn)
        await db.save(_Row(id="y", name="y"), conn=conn)
        assert await db.delete("y", conn=conn)
    assert (await db.get_by_id("x")).n == 3
    assert await db.get_by_id("y") is None


# ---- 3. group commit ------------------------------------------------------


@contextlib.contextmanager
def _traced_writer(db):
    """Record every statement the writer's sqlite3 connection runs."""
    dbapi = db._file.here().lock.writer().dbapi
    seen: list[str] = []
    dbapi.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        dbapi.set_trace_callback(None)


async def test_writes_that_queue_share_one_commit(db):
    timer = _hold_lock(db.db_path, HOLD)
    try:
        with _traced_writer(db) as seen:
            results = await asyncio.gather(*(
                db.save(_Row(name=f"g{i}"), skip_errors=False) for i in range(50)
            ))
    finally:
        timer.join()
    assert all(results)
    assert _count_rows(db.db_path, "name LIKE 'g%'") == 50
    commits = [s for s in seen if s.strip().upper() == "COMMIT"]
    assert len(commits) == 1, f"{len(commits)} COMMITs for 50 queued writes"


async def test_a_bad_write_fails_alone_inside_its_group(db):
    await db.save(_Row(name="taken", email="taken@x"), skip_errors=False)
    timer = _hold_lock(db.db_path, HOLD)
    try:
        outcomes = await asyncio.gather(
            db.save(_Row(name="ok1"), skip_errors=False),
            db.save(_Row(name="dup", email="taken@x"), skip_errors=False),
            db.update_fields("missing-id", n=1),
            db.save(_Row(name="ok2"), skip_errors=False),
            return_exceptions=True,
        )
    finally:
        timer.join()
    assert outcomes[0] is True
    assert isinstance(outcomes[1], sa_exc.IntegrityError)
    assert outcomes[2] is False                       # no such row: not an error
    assert outcomes[3] is True
    assert _count_rows(db.db_path, "name IN ('ok1', 'ok2')") == 2
    assert _count_rows(db.db_path, "name = 'dup'") == 0


async def test_a_write_cancelled_while_queued_is_not_written(db):
    timer = _hold_lock(db.db_path, HOLD)
    try:
        doomed = asyncio.create_task(db.save(_Row(name="cancelled"), skip_errors=False))
        kept = asyncio.create_task(db.save(_Row(name="kept"), skip_errors=False))
        await asyncio.sleep(0.05)
        doomed.cancel()
        with pytest.raises(asyncio.CancelledError):
            await doomed
        assert await kept is True
    finally:
        timer.join()
    assert _count_rows(db.db_path, "name = 'cancelled'") == 0
    assert _count_rows(db.db_path, "name = 'kept'") == 1


async def test_close_commits_what_is_still_queued(tmp_path):
    db = AsyncDB(tmp_path / "close.db", "rows", _Row)
    await db.count()
    timer = _hold_lock(db.db_path, 0.3)
    try:
        pending = asyncio.create_task(db.save(_Row(name="last"), skip_errors=False))
        await asyncio.sleep(0.05)
        await db.close()
        assert pending.done() and pending.result() is True
    finally:
        timer.join()
    assert _count_rows(db.db_path, "name = 'last'") == 1


async def test_a_queued_write_waits_behind_an_open_transaction(db):
    """The queue takes the same lock `transaction()` holds."""
    order = []

    async def holder():
        async with db.transaction() as conn:
            await conn.execute(text("INSERT INTO rows (id, name, n) VALUES ('t', 't', 1)"))
            order.append("tx-open")
            await asyncio.sleep(0.05)
            order.append("tx-close")

    async def saver():
        await asyncio.sleep(0.01)
        await db.save(_Row(name="s"), skip_errors=False)
        order.append("saved")

    await asyncio.gather(holder(), saver())
    assert order == ["tx-open", "tx-close", "saved"]


# ---- 4. unbounded bulk writes leave the loop ------------------------------


async def test_unbounded_bulk_writes_run_in_a_thread(db, monkeypatch):
    # On a disk that has just been slow, those of one row too.
    monkeypatch.setattr(db_cli, "_commits_off_loop", lambda file: False)
    first = _Row(name="a", other="x")
    await db.save(first, skip_errors=False)
    row_id = first.id
    loop_thread = threading.get_ident()
    seen = []
    real = db._locked_write

    async def spy(fn, **kw):
        def wrapped(conn):
            seen.append(threading.get_ident())
            return fn(conn)
        return await real(wrapped, **kw)

    db._locked_write = spy
    try:
        await db.update_many({"n": 1}, other="x")     # unindexed: may scan
        await db.update_many({"n": 2}, id=row_id)     # one row at most: bounded
        await db.delete_many(other="y")               # unindexed
    finally:
        db._locked_write = real
    assert seen[0] != loop_thread
    assert seen[1] == loop_thread
    assert seen[2] != loop_thread


# ---- 5. synchronous ------------------------------------------------------


@dataclass
class _Durable(IdModel):
    v: int = 0


async def test_synchronous_full_is_applied_and_writes_commit(tmp_path):
    """On a WAL file the writer commits with synchronous=NORMAL — the fsync is
    esuls' own, shared — and the readers keep FULL."""
    db = AsyncDB(tmp_path / "durable.db", "durable", _Durable, synchronous="full")
    try:
        results = await asyncio.gather(*(db.save(_Durable(v=i)) for i in range(20)))
        assert all(results)
        some_id = (await db.find(limit=1))[0].id
        assert await db.update_fields(some_id, v=99)
        async with db.transaction() as conn:
            assert (await conn.execute(text("PRAGMA synchronous"))).scalar() == 1
        async with db.transaction(read_only=True) as conn:
            assert (await conn.execute(text("PRAGMA synchronous"))).scalar() == 2
        assert await db.count() == 20
    finally:
        await db.close()


@pytest.fixture
def fsyncs(monkeypatch):
    """Replace the WAL fsync with one that records (start, end) and takes `delay`."""
    log: list[tuple[float, float]] = []
    box = {"delay": 0.02, "error": None}
    real = db_cli._sync_fd

    def fake(fd):
        start = time.perf_counter()
        time.sleep(box["delay"])
        if box["error"] is not None:
            raise box["error"]
        real(fd)
        log.append((start, time.perf_counter()))

    monkeypatch.setattr(db_cli, "_sync_fd", fake)
    return log, box


async def test_a_durable_write_returns_after_an_fsync_that_covers_it(tmp_path, fsyncs):
    log, _ = fsyncs
    db = AsyncDB(tmp_path / "durable.db", "durable", _Durable, synchronous="FULL")
    try:
        await db.count()

        async def transaction():
            async with db.transaction() as conn:
                await db.save(_Durable(v=1), skip_errors=False, conn=conn)

        some = _Durable(v=0)
        await db.save(some, skip_errors=False)
        for op in (
            lambda: db.save(_Durable(v=1), skip_errors=False),
            lambda: db.update_fields(some.id, v=7),
            transaction,
            lambda: db.save_batch([_Durable(v=2), _Durable(v=3)]),
            lambda: db.update_many({"v": 8}, v=7),
            lambda: db.delete(some.id),
        ):
            before = time.perf_counter()
            await op()
            after = time.perf_counter()
            assert any(before <= start and end <= after for start, end in log), (
                "returned before an fsync that started after its commit had finished"
            )
    finally:
        await db.close()


async def test_concurrent_durable_transactions_share_fsyncs(tmp_path, fsyncs):
    log, _ = fsyncs
    db = AsyncDB(tmp_path / "durable.db", "durable", _Durable, synchronous="FULL")
    try:
        await db.count()
        log.clear()

        async def transaction(i):
            async with db.transaction() as conn:
                await db.save(_Durable(v=i), skip_errors=False, conn=conn)

        await asyncio.gather(
            *(transaction(i) for i in range(40)),
            *(db.save(_Durable(v=i), skip_errors=False) for i in range(40)),
        )
        assert await db.count() == 80
        # 80 commits; with one fsync each (20 ms here) this took over 1.6 s.
        assert len(log) <= 10, f"{len(log)} fsyncs for 80 durable commits"
    finally:
        await db.close()


async def test_the_fsync_does_not_freeze_the_loop(tmp_path, fsyncs):
    _, box = fsyncs
    box["delay"] = HOLD
    db = AsyncDB(tmp_path / "durable.db", "durable", _Durable, synchronous="FULL")
    try:
        await db.count()
        async with _heartbeat() as gaps:
            t0 = time.perf_counter()
            await db.save(_Durable(v=1), skip_errors=False)
            waited = time.perf_counter() - t0
        assert waited >= HOLD * 0.8, f"did not wait for the fsync ({waited:.2f}s)"
        assert max(gaps) < MAX_GAP, f"the loop froze for {max(gaps):.2f}s"
    finally:
        box["delay"] = 0.0
        await db.close()


async def test_a_failed_fsync_reaches_the_caller(tmp_path, fsyncs):
    """The commit happened; whether it is on disk is unknown — the caller is told."""
    _, box = fsyncs
    db = AsyncDB(tmp_path / "durable.db", "durable", _Durable, synchronous="FULL")
    try:
        await db.count()
        box["error"] = OSError(5, "Input/output error")
        with pytest.raises(sa_exc.OperationalError, match="fsync"):
            await db.save(_Durable(v=1), skip_errors=False)
        with pytest.raises(sa_exc.OperationalError, match="fsync"):
            async with db.transaction() as conn:
                await db.save(_Durable(v=2), skip_errors=False, conn=conn)
        assert await db.save(_Durable(v=3), skip_errors=True) is False
    finally:
        box["error"] = None
        await db.close()


async def test_full_without_wal_leaves_the_fsync_to_sqlite(tmp_path, monkeypatch, fsyncs):
    log, _ = fsyncs
    monkeypatch.setattr(db_cli, "_PRAGMAS", tuple(
        "PRAGMA journal_mode=DELETE" if p.startswith("PRAGMA journal_mode") else p
        for p in db_cli._PRAGMAS
    ))
    async def _no_wal(_path):
        return None
    monkeypatch.setattr(db_cli, "_ensure_wal", _no_wal)
    db = AsyncDB(tmp_path / "rollback.db", "durable", _Durable, synchronous="FULL")
    try:
        await asyncio.gather(*(db.save(_Durable(v=i), skip_errors=False) for i in range(10)))
        async with db.transaction() as conn:
            assert (await conn.execute(text("PRAGMA journal_mode"))).scalar() == "delete"
            assert (await conn.execute(text("PRAGMA synchronous"))).scalar() == 2
        assert await db.count() == 10
        assert log == []
    finally:
        await db.close()


def test_synchronous_declarations_must_agree(tmp_path):
    path = tmp_path / "agree.db"
    AsyncDB(path, "a", _Durable, synchronous="FULL")
    AsyncDB(path, "b", _Durable)                       # None: takes the file's
    AsyncDB(path, "c", _Durable, synchronous="FULL")
    with pytest.raises(ValueError, match="conflicts"):
        AsyncDB(path, "d", _Durable, synchronous="NORMAL")
    with pytest.raises(ValueError, match="expected one of"):
        AsyncDB(tmp_path / "other.db", "e", _Durable, synchronous="OFF")


async def test_synchronous_cannot_change_once_the_file_is_open(tmp_path):
    path = tmp_path / "open.db"
    first = AsyncDB(path, "a", _Durable)
    try:
        await first.count()                            # opened with NORMAL
        with pytest.raises(ValueError, match="already open"):
            AsyncDB(path, "b", _Durable, synchronous="FULL")
    finally:
        await first.close()


# ─── what a batch saves ───────────────────────────────────────────────────


@pytest.mark.parametrize("write", ["save_batch", "save_each"])
@pytest.mark.parametrize("in_block", [False, True], ids=["alone", "conn="])
async def test_a_batch_of_a_generator(db, write, in_block):
    async with db.transaction() if in_block else contextlib.nullcontext() as conn:
        given = {"conn": conn} if in_block else {}
        assert await getattr(db, write)((_Row(id=str(n), n=n) for n in range(3)), **given) == 3
        assert await getattr(db, write)(iter(()), **given) == 0
    assert sorted(r.n for r in await db.find()) == [0, 1, 2]


@pytest.mark.parametrize("write", ["save_batch", "save_each"])
async def test_a_batch_is_what_the_list_held_at_the_call(db, write):
    """It waits for the file here, and the caller goes on with its list."""
    await db.count()
    items = [_Row(id="a"), _Row(id="b")]
    async with db.transaction():
        saving = asyncio.create_task(getattr(db, write)(items), context=contextvars.Context())
        await asyncio.sleep(0.01)
        items.clear()
        items.append(_Row(id="c"))
    assert await saving == 2
    assert sorted(r.id for r in await db.find()) == ["a", "b"]
