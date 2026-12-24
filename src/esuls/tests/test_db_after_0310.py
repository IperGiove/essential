"""What 0.31.0 left open, and a loss found on the way: tasks of one
`transaction()` beside a long batch. One test per defect; each fails on 0.31.0,
but the few marked as guards."""
import asyncio
import contextlib
import gc
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import NewType

import pytest
import sqlalchemy.exc as sa_exc
from loguru import logger
from sqlalchemy import CheckConstraint, select, text

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel

linux = pytest.mark.skipif(not db_cli._TURNS, reason="turns are Linux's")
LONG = db_cli._INLINE_LIMIT + 500           # rows of a batch that goes in the thread


@dataclass
class _Row(IdModel):
    name: str = field(default="", metadata={"unique": True})
    k: int = field(default=0, metadata={"index": True})
    note: str = ""


@dataclass
class _Parent(IdModel):
    code: str = field(default="", metadata={"unique": True})


@dataclass
class _Child(IdModel):
    parent: str = field(default="", metadata={
        "foreign_key": "parents.id", "on_delete": "CASCADE", "index": True})


@dataclass
class _Doc(IdModel):
    body: str = ""


@pytest.fixture
async def db(tmp_path):
    d = AsyncDB(tmp_path / "a.db", "rows", _Row)
    await d.count()
    yield d
    await d.close()


@pytest.fixture
def logs():
    lines = []
    sink = logger.add(lambda m: lines.append(str(m)), level="INFO", format="{level} {message}")
    yield lines
    logger.remove(sink)


@pytest.fixture
def jobs(monkeypatch):
    """What runs in the writer thread."""
    seen = []
    real = db_cli._WriterThread.submit
    monkeypatch.setattr(db_cli._WriterThread, "submit",
                        lambda self, fn: (seen.append(fn), real(self, fn))[1])
    return seen


def _rows(prefix, n):
    return [_Row(id=f"{prefix}{i}", name=f"{prefix}{i}") for i in range(n)]


# ─── the tasks of one block ──────────────────────────────────────────────

@pytest.mark.parametrize("fails", [False, True])
async def test_saves_beside_a_batch_of_the_same_block(db, fails):
    batch = _rows("b", LONG) + ([_Row(id="x", name="b0")] if fails else [])
    told = []

    async def saves(conn):
        for row in _rows("s", 200):
            assert await db.save(row, conn=conn)
            told.append(row.id)
            await asyncio.sleep(0)

    async with db.transaction() as conn:
        done = await asyncio.gather(
            db.save_batch(batch, conn=conn), saves(conn), return_exceptions=True)
    assert done[1] is None
    assert isinstance(done[0], sa_exc.IntegrityError) if fails else done[0] == LONG
    ids = {r.id for r in await db.find()}
    assert not set(told) - ids
    assert len(ids) == len(told) + (0 if fails else LONG)


async def test_a_batch_under_way_when_the_block_ends_is_part_of_it(db):
    async with db.transaction() as conn:
        task = asyncio.create_task(db.save_batch(_rows("b", LONG), conn=conn))
        while not getattr(conn, "_busy", True):
            await asyncio.sleep(0)
    assert await task == LONG
    assert await db.count() == LONG


async def test_a_block_cannot_be_ended_beside_a_batch(db):
    async with db.transaction() as conn:
        task = asyncio.create_task(db.save_batch(_rows("b", LONG), conn=conn))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        with pytest.raises(sa_exc.InvalidRequestError, match="another task"):
            conn.commit()
        assert await task == LONG
    assert await db.count() == LONG


async def test_a_table_prepared_in_a_block_keeps_the_others_out(db, tmp_path, monkeypatch):
    """Part of it runs in a thread, on the block's connection."""
    @dataclass
    class _More(IdModel):
        n: int = 0

    first = AsyncDB(db.db_path, "more", _More)
    await first.count()
    await first.close()
    with db_cli._db_state_guard:
        db_cli._initialized_dbs.discard(first._db_key)
    order = []
    real = db_cli._settle_old_json

    def slow(*args):
        time.sleep(0.05)
        order.append("prepared")
        return real(*args)

    async def other(conn):
        await asyncio.sleep(0.01)
        await db.save(_Row(id="s"), conn=conn)
        order.append("saved")

    async with db.transaction() as conn:
        monkeypatch.setattr(db_cli, "_settle_old_json", slow)
        await asyncio.gather(first.save(_More(n=1), conn=conn), other(conn))
    assert order == ["prepared", "saved"]
    await first.close()


# ─── execute() in a block ────────────────────────────────────────────────

@pytest.mark.parametrize("read_only", [False, True])
async def test_a_scan_in_a_block_leaves_the_loop(db, read_only):
    await db.save_batch(_rows("r", 50))
    where = []

    async def run(conn, sql, **params):
        where.clear()
        rows = (await conn.execute(text(sql), params)).fetchall()
        return len(rows), {name == "MainThread" for name in where}

    async with db.transaction(read_only=read_only) as conn:
        conn.connection.dbapi_connection.create_function(
            "here", 0, lambda: where.append(threading.current_thread().name))
        assert await run(conn, "SELECT here() FROM rows WHERE note = ''") == (50, {False})
        assert await run(conn, "SELECT here() FROM rows WHERE k = :k", k=0) == (50, {False})
        assert await run(conn, "SELECT here() FROM rows WHERE id = :i", i="r1") == (1, {True})
        assert await run(conn, "SELECT here() FROM rows WHERE name = :n", n="r1") == (1, {True})
        rows = (await conn.execute(select(db._table.c.id))).scalars().all()
        assert len(rows) == 50


async def test_which_statements_may_be_long(db, tmp_path):
    parents = AsyncDB(db.db_path, "parents", _Parent)
    children = AsyncDB(db.db_path, "children", _Child)
    await parents.count(), await children.count()
    path = str(tmp_path / "a.db")
    raw = sqlite3.connect(path)
    long = {sql: db_cli._plans_many_rows(raw, path, sql) for sql in (
        "SELECT * FROM rows", "SELECT max(k) FROM rows", "SELECT * FROM rows WHERE k > :k",
        "SELECT * FROM rows WHERE id = :i AND k IN (SELECT k FROM rows)",
        "INSERT INTO rows (id) SELECT id || 'x' FROM rows", "UPDATE rows SET k = 1",
        "DELETE FROM rows WHERE k = 1", "DELETE FROM parents WHERE id = :i",
        "CREATE INDEX more ON rows (note)", "PRAGMA integrity_check", "nonsense",
        "-- SELECT 1\nSELECT * FROM rows",
    )}
    assert long == dict.fromkeys(long, True)
    short = {sql: db_cli._plans_many_rows(raw, path, sql) for sql in (
        "SELECT * FROM rows WHERE id = :i", "SELECT * FROM rows WHERE name = :n AND k > 3",
        "SELECT r.id FROM rows r LEFT JOIN rows s ON s.name = r.id WHERE r.id = :i",
        "INSERT INTO rows (id, k) VALUES (:i, 1)", "UPDATE rows SET k = k + 1 WHERE id = :i",
        "INSERT INTO rows (id) VALUES (:i) ON CONFLICT (id) DO UPDATE SET k = 2",
        "DELETE FROM rows WHERE id = :i", "DELETE FROM children WHERE id = :i",
        "SAVEPOINT one", "ROLLBACK TO one", "/* a */ select 1",
    )}
    assert short == dict.fromkeys(short, False)
    raw.close()
    await parents.close()
    await children.close()


async def test_rows_read_ahead_and_after(db, monkeypatch):
    """Guard: all the rows, once each and in order, whoever reads them and when."""
    await db.save_batch(_rows("r", 60))
    want = sorted(f"r{i}" for i in range(60))
    monkeypatch.setattr(db_cli, "_ROWS_AHEAD", 20, raising=False)
    sql = text("SELECT id FROM rows WHERE note = '' ORDER BY id")

    async def result(conn, **options):
        return await conn.execute(sql.execution_options(**options))

    async with db.transaction() as conn:
        assert [r[0] for r in await result(conn)] == want
        assert [r[0] for r in await result(conn, yield_per=7)] == want
        some = await result(conn)
        assert [some.fetchone()[0], *(r[0] for r in some.fetchmany(30)),
                *(r[0] for r in some.fetchall())] == want
        parts = (await result(conn)).partitions(25)
        assert [len(p) for p in parts] == [25, 25, 10]
        left, per = await result(conn), await result(conn, yield_per=7)
        assert left.fetchone()[0] == want[0] and per.fetchone()[0] == want[0]
    assert [r[0] for r in left] == want[1:]
    assert [r[0] for r in per] == want[1:]


async def test_a_long_run_of_execute_gives_the_loop_steps(db):
    steps = 0

    async def tick():
        nonlocal steps
        while True:
            await asyncio.sleep(0)
            steps += 1

    task = asyncio.create_task(tick())
    async with db.transaction() as conn:
        start, before = time.monotonic(), steps
        while time.monotonic() - start < 0.1:
            await conn.execute(text("SELECT id FROM rows WHERE id = :i"), {"i": "x"})
        assert steps - before >= 3
    task.cancel()


# ─── rows that take others with them, rows of a megabyte ─────────────────

@pytest.fixture
async def family(tmp_path):
    parents = AsyncDB(tmp_path / "f.db", "parents", _Parent)
    children = AsyncDB(tmp_path / "f.db", "children", _Child)
    await parents.save_batch([_Parent(id=f"p{i}", code=f"c{i}") for i in range(9)])
    await children.save_batch(
        [_Child(id=f"{p}-{i}", parent=p) for p in ("p0", "p1", "p2") for i in range(200)]
        + [_Child(id=f"{p}-{i}", parent=p) for p in ("p3", "p4") for i in range(3)])
    yield parents, children
    await parents.close()
    await children.close()


async def test_a_delete_with_many_children_leaves_the_loop(family, jobs):
    parents, children = family
    jobs.clear()
    assert await parents.delete("p0")
    assert len(jobs) == 1
    async with parents.transaction() as conn:
        assert await parents.delete("p1", conn=conn)
        assert len(jobs) == 2
        # Few, or none: at once, as any other point write.
        assert await parents.delete("p3", conn=conn)
        assert await children.delete("p2-0", conn=conn)
    assert await parents.delete("p4")
    assert await parents.delete("p5")
    assert not await parents.delete("nobody")
    assert len(jobs) == 2 or db_cli._commits_off_loop(parents._path_str)
    assert await children.count() == 199
    assert {r.id for r in await parents.find()} == {"p2", "p6", "p7", "p8"}


async def test_what_a_write_moves(family):
    """By an index and by the key: countable. Else long, as far as one can tell."""
    parents, children = family
    path = parents._path_str
    raw = sqlite3.connect(path)
    for name, ddl in {
        "blind": 'x TEXT REFERENCES "blind_p"(id)',                         # no index
        "kept": 'x TEXT PRIMARY KEY REFERENCES "kept_p"(id)',
        "code": 'x TEXT REFERENCES "code_p"(code) ON UPDATE CASCADE',
        "deep": 'id TEXT PRIMARY KEY, x TEXT REFERENCES "deep_p"(id) ON DELETE CASCADE',
        "tree_p": 'id TEXT PRIMARY KEY, x TEXT REFERENCES "tree_p"(id) ON DELETE CASCADE',
    }.items():
        if name != "tree_p":
            raw.execute(f'CREATE TABLE "{name}_p" (id TEXT PRIMARY KEY, code TEXT UNIQUE)')
        raw.execute(f'CREATE TABLE "{name}" ({ddl})')
        if name in ("code", "deep", "tree_p"):
            raw.execute(f'CREATE INDEX "ix_{name}" ON "{name}" (x)')
    raw.execute("CREATE TABLE deeper (x TEXT REFERENCES deep(id) ON DELETE CASCADE)")
    raw.commit()

    def moves(table):
        m = db_cli._moves(raw, path, table)
        return m.deleting, len(m.probes), m.columns

    assert moves("parents") == (True, 1, frozenset())
    assert moves("CHILDREN") == (False, 0, frozenset())
    assert moves("blind_p") == (True, 0, {"id"})
    assert moves("kept_p") == (False, 0, frozenset())
    assert moves("code_p") == (False, 0, {"code"})
    assert moves("deep_p") == (True, 0, frozenset())
    assert moves("tree_p") == (True, 0, frozenset())
    raw.execute("CREATE TRIGGER gone AFTER DELETE ON kept_p BEGIN SELECT 1; END")
    db_cli._forget_plans(path)
    assert moves("kept_p") == (True, 0, frozenset())
    raw.close()


async def test_changing_a_key_others_refer_to_leaves_the_loop(tmp_path, jobs):
    @dataclass
    class _Ref(IdModel):
        code: str = field(default="", metadata={"foreign_key": "parents.code"})  # no index

    parents = AsyncDB(tmp_path / "f.db", "parents", _Parent)
    refs = AsyncDB(tmp_path / "f.db", "refs", _Ref)
    await parents.save(_Parent(id="p", code="a"))
    await refs.count()
    jobs.clear()
    assert await parents.update_fields("p", code="b")
    assert len(jobs) == 1
    async with parents.transaction() as conn:
        assert await parents.update_fields("p", code="c", conn=conn)
        assert len(jobs) == 2
    assert (await parents.get_by_id("p")).code == "c"
    await parents.close()
    await refs.close()


async def test_rows_of_a_megabyte_are_checkpointed_in_time(tmp_path):
    """The WAL was 40 MB long before anything looked at it."""
    db = AsyncDB(tmp_path / "d.db", "docs", _Doc)
    await db.count()
    longest = 0
    for i in range(40):
        await db.save(_Doc(id=str(i), body="x" * 1_300_000), skip_errors=False)
        longest = max(longest, os.path.getsize(f"{db.db_path}-wal"))
        await asyncio.sleep(0)
    assert longest < 28 << 20
    await db.close()


# ─── the queue ───────────────────────────────────────────────────────────

@linux
def test_writes_given_up_share_a_thread(tmp_path):
    """Behind a process stopped inside a transaction, one `asyncio.run()` a write."""
    path = tmp_path / "a.db"
    db = AsyncDB(path, "rows", _Row)
    asyncio.run(db.count())
    other = sqlite3.connect(path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    fd = os.open(f"{path}-wal", os.O_RDWR)
    db_cli.fcntl.fcntl(fd, db_cli._OFD_SETLK, db_cli._generation(0).take_turn)

    async def give_up():
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(0.02):
                await db.save(_Row(name="no"))

    def asleep():
        return sum(t.name == "esuls-turn" for t in threading.enumerate())

    for _ in range(12):
        asyncio.run(give_up())
    assert asleep() <= 2
    os.close(fd)
    other.execute("COMMIT")
    other.close()
    end = time.monotonic() + 5
    while asleep() and time.monotonic() < end:
        time.sleep(0.01)
    assert not asleep()

    async def after():
        assert await db.save(_Row(name="yes"), skip_errors=False)
        assert [r.name for r in await db.find()] == ["yes"]
        await db.close()
    asyncio.run(after())


async def _two_loops(db, before=None):
    """This loop writes, one in a thread waits to: when each one's turn began."""
    began, ready = [], threading.Event()

    def _turn():
        return db_cli._write_lock(db_cli._db_loop_state(), db._path_str).turn

    async def _other():
        mine = AsyncDB(db.db_path, "rows", _Row)
        await mine.count()
        ready.set()
        async with mine.transaction() as conn:
            began.append(_turn().since)
            await mine.save(_Row(name="other"), conn=conn)
        await mine.close()

    async with db.transaction() as conn:
        await db.save(_Row(name="this"), conn=conn)
        thread = threading.Thread(target=asyncio.run, args=(_other(),))
        thread.start()
        while not (ready.is_set() and _turn_of(db).baton._waiting):
            await asyncio.sleep(0.001)
        # As if just taken: the wait above is longer than a turn.
        _turn().since = time.monotonic()
        began.append(_turn().since)
        if before is not None:
            before(_turn_of(db).baton)
    await asyncio.to_thread(thread.join)
    assert await db.count() == 2
    return began


def _turn_of(db):
    return db_cli._write_lock(db_cli._db_loop_state(), db._path_str)


@linux
async def test_the_turn_goes_to_the_next_loop_of_the_process(db):
    first, second = await _two_loops(db)
    assert first == second


@linux
async def test_the_turn_does_not_go_to_a_loop_slow_to_answer(db):
    """Guard: the file would lie idle until it did."""
    first, second = await _two_loops(db, lambda baton: setattr(baton, "_answer", 0.005))
    assert first < second


@linux
async def test_a_turn_nobody_takes_is_let_go():
    """Guard: the loop it was for has closed."""
    baton, fd = db_cli._Baton(), os.open("/dev/null", os.O_RDONLY)
    db_cli._turn_fds.add(fd)
    me, gone = object(), asyncio.new_event_loop()
    assert baton.try_take(me)
    baton._waiting.append((object(), gone, None))
    gone.close()
    baton.give(me, (fd, db_cli._generation(0), 0.0))
    with pytest.raises(OSError):
        os.fstat(fd)
    assert baton.try_take(me) and baton.turn() is None


async def test_a_queued_save_that_fails_leaves_no_noise(db, monkeypatch):
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.05)
    said = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, what: said.append(what))
    another = object()
    baton = _turn_of(db).baton
    assert baton.try_take(another)
    with pytest.raises(sa_exc.OperationalError, match="database is locked"):
        await db.save(_Row(name="a"), skip_errors=False)
    await asyncio.sleep(0)
    gc.collect()
    baton.give(another)
    assert await db.save(_Row(name="b"), skip_errors=False)
    assert said == []


async def test_close_does_not_wait_long_behind_a_stream(tmp_path):
    db = AsyncDB(tmp_path / "a.db", "rows", _Row)
    await db.save_batch(_rows("r", 3000))
    rows = db.stream(batch_size=10)
    await anext(rows)
    await db.save(_Row(name="later"))
    start = time.monotonic()
    await db.close()
    assert time.monotonic() - start < 3.5
    await rows.aclose()


# ─── the schema ──────────────────────────────────────────────────────────

async def _use(path, checks, *rows, strict=False):
    @dataclass
    class _Checked(IdModel):
        n: int = 0
        s: str = ""
        __table_constraints__ = list(checks)

    db = AsyncDB(path, "checked", _Checked, strict_schema=strict)
    out = []
    try:
        await db.count()
        for row in rows:
            out.append(await db.save(_Checked(**row)))
    finally:
        await db.close()
    return out


async def test_a_check_declared_later(tmp_path, logs):
    path = tmp_path / "a.db"
    await _use(path, [], dict(id="a", n=1))
    checks = ["CHECK (n >= 0)", CheckConstraint("s <> 'none'", name="some")]
    took = await _use(path, checks, dict(id="b", n=-1), dict(id="c", s="none"), dict(id="d"))
    if sqlite3.sqlite_version_info >= (3, 53):
        assert took == [False, False, True]
        logs.clear()
        # Written otherwise, it is the same.
        await _use(path, ['CHECK ( ("N">=0) )', checks[1]], strict=True)
        assert not [line for line in logs if "CHECK" in line]
        # Rows that break one: said, and an error only if asked for.
        await _use(path, [*checks, "CHECK (n > 0)"])
        assert any("CHECK (n > 0) declared but not enforced" in line for line in logs)
        with pytest.raises(RuntimeError, match="strict_schema"):
            await _use(path, [*checks, "CHECK (n > 0)"], strict=True)
    else:
        assert took == [True, True, True]
        assert sum("declared but not in the table" in line for line in logs) == 2


def test_the_checks_of_a_table():
    ddl = """CREATE TABLE "check" (id TEXT, n INT CHECK(n>0), s TEXT DEFAULT 'check (x)', -- check (y)
        CONSTRAINT c CHECK ((s IN ('a','B') AND length("S") > 1)), CHECK (n <> ')' /* ) */))"""
    assert db_cli._checks_in(ddl) == [
        db_cli._sql_tokens("N > 0"), db_cli._sql_tokens("s in ('a', 'B') and length(s) > 1"),
        db_cli._sql_tokens("n <> ')'")]
    assert db_cli._sql_tokens("(a) or (b)") == ("(", "a", ")", "or", "(", "b", ")")
    assert db_cli._sql_tokens("s = 'a'") != db_cli._sql_tokens("s = 'A'")


async def test_a_default_stored_as_json_becomes_native(tmp_path, logs):
    """As 0.28 added the column: a process of the application's older version
    inserts without naming it, and what it got was read with its quotes."""
    Currency, Price = NewType("Currency", str), NewType("Price", Decimal)

    @dataclass
    class _Order(IdModel):
        currency: Currency = Currency("EUR")
        price: Price = Price(Decimal("9.50"))
        quoted: Currency = Currency("'")

    path = tmp_path / "a.db"
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE orders (id TEXT NOT NULL, note TEXT DEFAULT 'DEFAULT', PRIMARY KEY (id))")
    raw.execute("INSERT INTO orders (id) VALUES ('old')")
    for column, default in (("currency", '\'"EUR"\''), ("price", '\'"9.50"\''), ("quoted", "'\"''\"'")):
        raw.execute(f'ALTER TABLE orders ADD COLUMN "{column}" TEXT DEFAULT {default}')
    raw.commit()
    db = AsyncDB(path, "orders", _Order)
    await db.count()
    raw.execute("INSERT INTO orders (id) VALUES ('new')")
    raw.commit()
    want = ("EUR", Decimal("9.50"), "'")
    assert {r.id: (r.currency, r.price, r.quoted) for r in await db.find()} == {
        "old": want, "new": want}
    assert raw.execute("SELECT note, currency, price, quoted FROM orders WHERE id = 'new'"
                       ).fetchone() == ("DEFAULT", "EUR", "9.50", "'")
    assert raw.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert raw.execute("PRAGMA writable_schema").fetchone() == (0,)
    raw.close()
    await db.close()
    # Not a default with quotes of its own.
    raw = sqlite3.connect(tmp_path / "b.db")
    raw.execute("CREATE TABLE orders (id TEXT PRIMARY KEY)")
    raw.execute("ALTER TABLE orders ADD COLUMN \"currency\" TEXT DEFAULT '\"other\"'")
    raw.commit()
    db = AsyncDB(tmp_path / "b.db", "orders", _Order)
    await db.count()
    assert [r[4] for r in raw.execute("PRAGMA table_info(orders)") if r[1] == "currency"] == [
        "'\"other\"'"]
    raw.close()
    await db.close()
