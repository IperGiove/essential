"""What the second audit, of 0.27.0, found.

Rows built positionally past an InitVar, long IN lists compared as the wrong
type, a migration committed behind esuls's back, a date check that reopened a
closed file, an fsync error another descriptor saw first, a raw COMMIT
reported as a rollback, hangs from the tasks a transaction starts, the loop
held by `conn=` batches, state kept for every file ever opened.
"""
import asyncio
import errno
import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from dataclasses import InitVar, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal as D
from typing import Literal, NewType, Optional

import pytest
import sqlalchemy.exc as sa_exc
from sqlalchemy import text

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, BaseModel, IdModel
from esuls.tests._common import files_kept


@dataclass
class _Row(IdModel):
    name: str = field(default="", metadata={"index": True})
    n: int = 0


def _q(path, sql):
    c = sqlite3.connect(path)
    try:
        return c.execute(sql).fetchall()
    finally:
        c.close()


def _migration(d, n, body, name="m"):
    m = d / "migrations"
    m.mkdir(exist_ok=True)
    (m / f"{n:03d}_{name}.py").write_text(
        "from sqlalchemy import text\n"
        f"version = {n}\ndescription = {name!r}\n"
        "async def upgrade(conn):\n" + textwrap.indent(textwrap.dedent(body), "    ") + "\n"
    )


# ─── values ──────────────────────────────────────────────────────────────


@dataclass
class _Wallet(IdModel):
    owner: str = ""
    note: InitVar[Optional[str]] = None
    balance: int = 0
    currency: str = "EUR"

    def __post_init__(self, note):
        pass


async def test_a_row_is_built_right_past_an_initvar(tmp_path):
    """0.27.0 built rows positionally: an InitVar shifted every value after it."""
    db = AsyncDB(tmp_path / "x.db", "wallet", _Wallet)
    await db.save(_Wallet(id="w", owner="ann", balance=100, currency="USD"), skip_errors=False)
    for got in (await db.get_by_id("w"), (await db.find(id="w"))[0], await db.find_one(owner="ann")):
        assert (got.owner, got.balance, got.currency) == ("ann", 100, "USD")
    await db.close()


_User = NewType("_User", str)


@dataclass
class _Session(IdModel):
    user: _User = _User("")
    side: Literal["buy", "sell"] = "buy"
    amount: D = D(0)


async def test_a_long_in_list_compares_as_the_column_stores(tmp_path):
    """Past 1000 values (json_each) the values were compared raw: a JSON
    column holds '"u1"', and `delete_many(__not_in=keep)` deleted every row."""
    db = AsyncDB(tmp_path / "x.db", "sess", _Session)
    await db.save_batch([_Session(id=f"s{i}", user=_User(f"u{i}"), amount=D(i) / 4)
                         for i in range(5)])
    keep = [_User(f"u{i}") for i in range(3)] + [_User(f"x{i}") for i in range(1000)]
    assert await db.count(user__in=keep) == 3
    assert await db.count(side__in=["buy"] * 1001) == 5
    assert await db.count(amount__in=[D("0.25"), D("0.5")] + [D(1000 + i) for i in range(1000)]) == 2
    assert await db.delete_many(user__not_in=keep) == 2
    assert await db.count() == 3
    await db.close()


@dataclass
class _Maybe(IdModel):
    closed_at: Optional[str] = None


async def test_a_null_test_is_not_cached_by_the_type_of_its_flag(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "m", _Maybe)
    await db.save_batch([_Maybe(id="open"), _Maybe(id="open2"), _Maybe(id="done", closed_at="x")])
    assert await db.count(closed_at__is_null=True) == 2
    assert await db.count(closed_at__is_null=1) == 2
    assert await db.count(closed_at__is_null=0) == 1     # 0.27.0: the plan of 1, 2
    assert [r.id for r in await db.find(closed_at__is_null=0)] == ["done"]
    assert [r.id for r in await db.find(closed_at__is_null=False)] == ["done"]
    await db.close()


_No = NewType("_No", int)


@dataclass
class _Member:
    id: Optional[_No] = field(default=None, metadata={"primary_key": True})
    name: str = ""


async def test_an_integer_key_under_a_newtype_counts_up(tmp_path):
    """It got a UUID, which SQLite refused: every new row lost."""
    db = AsyncDB(tmp_path / "x.db", "member", _Member)
    assert await db.save(_Member(name="ann"), skip_errors=False)
    assert await db.save_batch([_Member(name="bob"), _Member(name="cy")]) == 2
    assert sorted((r.id, r.name) for r in await db.find()) == [(1, "ann"), (2, "bob"), (3, "cy")]
    await db.close()


@dataclass
class _Amount(IdModel):
    v: D = D(0)


async def test_an_extreme_exponent_does_not_blow_up_a_sum(tmp_path):
    """The exact context had no precision limit: 1e-20000000 made a sum of
    twenty million digits."""
    db = AsyncDB(tmp_path / "x.db", "a", _Amount)
    await db.save_batch([_Amount(id="a", v=D("1e-20000000")), _Amount(id="b", v=D("1"))])
    t = time.perf_counter()
    total = (await db.aggregate(sum="v"))[0]
    assert time.perf_counter() - t < 1
    assert len(str(next(iter(total.values())))) < 2000
    await db.close()


# ─── schema and migrations ───────────────────────────────────────────────


@dataclass
class _Account(IdModel):
    balance: int = 0


@pytest.mark.parametrize("how", [
    "conn.connection.dbapi_connection.executescript('UPDATE account SET balance = balance * 10; COMMIT; BEGIN')",
    "conn.connection.dbapi_connection.execute('UPDATE account SET balance = balance * 10'); conn.connection.dbapi_connection.commit()",
    "await conn.execute(text('UPDATE account SET balance = balance * 10')); await conn.execute(text('/* x */ COMMIT'))",
])
async def test_a_migration_cannot_commit_by_itself(tmp_path, how):
    """A migration that committed was applied, then rolled back in part, and run
    again at the next start: 500 became 50000, then 5000000."""
    path = tmp_path / "x.db"
    db = AsyncDB(path, "account", _Account)
    await db.save(_Account(id="a", balance=5), skip_errors=False)
    await db.close()
    _migration(tmp_path, 1, how + "\nraise RuntimeError('and then fails')")
    db = AsyncDB(path, "account", _Account)
    with pytest.raises(Exception):
        await db.count()
    await db.close()
    assert _q(path, "SELECT balance FROM account") == [(5,)]
    assert _q(path, "PRAGMA user_version") == [(0,)]


async def test_a_migration_may_roll_back_to_a_savepoint(tmp_path):
    path = tmp_path / "x.db"
    db = AsyncDB(path, "account", _Account)
    await db.save(_Account(id="a", balance=5), skip_errors=False)
    await db.close()
    _migration(tmp_path, 1, """
        await conn.execute(text("SAVEPOINT s"))
        await conn.execute(text("UPDATE account SET balance = 0"))
        await conn.execute(text("ROLLBACK TO s"))
        await conn.execute(text("RELEASE s"))
    """)
    db = AsyncDB(path, "account", _Account)
    assert await db.count() == 1
    await db.close()
    assert _q(path, "SELECT balance FROM account") == [(5,)]
    assert _q(path, "PRAGMA user_version") == [(1,)]


async def test_an_old_broken_reference_does_not_stop_the_migrations(tmp_path):
    path = tmp_path / "x.db"
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE account (id TEXT PRIMARY KEY NOT NULL, balance INTEGER);
        CREATE TABLE entry (id TEXT PRIMARY KEY NOT NULL, account TEXT REFERENCES account(id));
        INSERT INTO entry VALUES ('e', 'gone');
    """)
    c.close()
    _migration(tmp_path, 1, 'await conn.execute(text("UPDATE account SET balance = 1"))')
    db = AsyncDB(path, "account", _Account)
    assert await db.count() == 0
    await db.close()
    assert _q(path, "PRAGMA user_version") == [(1,)]


async def test_a_migration_refuses_an_asyncdb_from_a_task_it_starts(tmp_path):
    """From `gather`: it waited for the migration it was part of, for good."""
    path = tmp_path / "x.db"
    db = AsyncDB(path, "account", _Account)
    await db.count()
    await db.close()
    _migration(tmp_path, 1, f"""
        import asyncio
        from esuls.db_cli import AsyncDB
        from esuls.tests.test_db_audit_0270 import _Row
        rows = AsyncDB({str(path)!r}, "rows", _Row)
        await asyncio.gather(rows.count())
    """)
    db = AsyncDB(path, "account", _Account)
    with pytest.raises(RuntimeError, match="migration"):
        await asyncio.wait_for(db.count(), 10)
    await db.close()
    assert _q(path, "PRAGMA user_version") == [(0,)]


@dataclass
class _Pay(IdModel):
    __unique_together__ = (("account", "ref"),)
    __table_constraints__ = ("CHECK (cents > 0)",)
    account: str = ""
    ref: str = ""
    cents: int = 0


@dataclass
class _PayView(IdModel):
    account: str = ""
    ref: str = ""
    cents: int = 0


async def test_a_table_is_made_from_its_own_declaration_not_a_read_model(tmp_path):
    """A sibling table was made from whichever declaration came last: a read
    model, without CHECK and UNIQUE."""
    path = tmp_path / "x.db"
    pays = AsyncDB(path, "payment", _Pay)
    AsyncDB(path, "payment", _PayView)          # a read model, declared last
    other = AsyncDB(path, "rows", _Row)
    await other.count()                         # the first table made in the file
    await pays.save(_Pay(id="1", account="a", ref="R", cents=1), skip_errors=False)
    with pytest.raises(sa_exc.IntegrityError):
        await pays.save(_Pay(id="2", account="a", ref="R", cents=1), skip_errors=False)
    sql = _q(path, "SELECT sql FROM sqlite_master WHERE name = 'payment'")[0][0]
    assert "cents > 0" in sql
    await pays.close()
    await other.close()


@dataclass
class _Page(IdModel):
    title: str = ""


@dataclass
class _PageV2(IdModel):
    title: str = ""
    slug: str = field(default="home", metadata={"unique": True})


async def test_a_new_unique_field_does_not_get_one_default_for_every_row(tmp_path):
    path = tmp_path / "x.db"
    v1 = AsyncDB(path, "page", _Page)
    await v1.save_batch([_Page(id="1"), _Page(id="2")])
    await v1.close()
    v2 = AsyncDB(path, "page", _PageV2, strict_schema=True)
    await v2.count()
    assert _q(path, "SELECT slug FROM page") == [(None,), (None,)]
    await v2.save(_PageV2(id="3", slug="home"), skip_errors=False)
    with pytest.raises(sa_exc.IntegrityError):
        await v2.save(_PageV2(id="4", slug="home"), skip_errors=False)
    await v2.close()


@dataclass
class _Item(IdModel):
    code: str = field(default="", metadata={"unique": True})


async def test_an_index_name_taken_by_another_shape_gets_another_name(tmp_path):
    """IF NOT EXISTS made nothing and said it had: UNIQUE never enforced."""
    path = tmp_path / "x.db"
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE item (id TEXT PRIMARY KEY NOT NULL, code TEXT, other TEXT);
        CREATE INDEX idx_item_code_unique ON item (other);
    """)
    c.close()
    db = AsyncDB(path, "item", _Item)
    await db.save(_Item(id="1", code="X"), skip_errors=False)
    with pytest.raises(sa_exc.IntegrityError):
        await db.save(_Item(id="2", code="X"), skip_errors=False)
    await db.close()


@dataclass
class _Coupon(IdModel):
    pct: int = 0


@dataclass
class _RowV2(IdModel):
    name: str = field(default="", metadata={"index": True})
    n: int = 0
    note: str = ""


async def test_a_new_table_or_field_reads_inside_a_transaction(tmp_path):
    """Made in the block's transaction, read from a reader: "no such table"."""
    path = tmp_path / "x.db"
    rows = AsyncDB(path, "rows", _Row)
    await rows.save(_Row(id="1"), skip_errors=False)
    await rows.close()
    rows, coupons, v2 = AsyncDB(path, "rows", _Row), AsyncDB(path, "coupon", _Coupon), None
    async with rows.transaction() as conn:
        assert await coupons.get_by_id("x") is None
        assert await coupons.find() == []
        assert [c async for c in coupons.stream()] == []
        await rows.save(_Row(id="2"), conn=conn, skip_errors=False)
    await rows.close()
    await coupons.close()
    rows, v2 = AsyncDB(path, "rows", _Row), AsyncDB(path, "rows", _RowV2)
    async with coupons.transaction():
        assert sorted(r.id for r in await v2.find(n__gte=0)) == ["1", "2"]
    await rows.close()
    await v2.close()
    await coupons.close()


async def test_reads_after_a_first_use_inside_a_transaction(tmp_path, monkeypatch):
    """Marked ready without a reader: a read then raised TypeError."""
    path = tmp_path / "x.db"
    rows, other = AsyncDB(path, "rows", _Row), AsyncDB(path, "coupon", _Coupon)
    await rows.count()
    for k in range(2):
        async with rows.transaction() as conn:
            await other.save(_Coupon(id=f"c{k}"), conn=conn, skip_errors=False)
    assert other._reader is None
    monkeypatch.setattr(db_cli._yielded, "t", time.monotonic())   # a step just given
    assert (await other.get_by_id("c0")).id == "c0"
    assert await other.count() == 2
    assert await other.exists(id="c1")
    await rows.close()
    await other.close()


@dataclass
class _Stamp(BaseModel):
    what: str = ""


async def test_dates_are_rewritten_after_a_first_use_in_a_transaction(tmp_path):
    path = tmp_path / "x.db"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE ev (id TEXT PRIMARY KEY NOT NULL, created_at TEXT, updated_at TEXT, what TEXT)")
    c.execute("INSERT INTO ev VALUES ('old', '2020-06-01T10:30:00+01:00', '2020-06-01T10:30:00+01:00', '')")
    c.commit()
    c.close()
    rows, ev = AsyncDB(path, "rows", _Row), AsyncDB(path, "ev", _Stamp)
    async with rows.transaction() as conn:
        await ev.save(_Stamp(id="new"), conn=conn, skip_errors=False)
    await ev.count()
    await ev._datetimes_fixed
    cut = datetime(2020, 6, 1, 9, 45, tzinfo=timezone.utc)
    assert [r.id for r in await ev.find(created_at__lt=cut)] == ["old"]
    await rows.close()
    await ev.close()


async def test_close_does_not_leave_the_date_check_running(tmp_path):
    """It reopened the file after its last close(): a restored backup was then
    overwritten by the old WAL."""
    path = tmp_path / "x.db"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE ev (id TEXT PRIMARY KEY NOT NULL, created_at TEXT, updated_at TEXT, what TEXT)")
    c.execute("INSERT INTO ev VALUES ('old', '2020-06-01T10:30:00+01:00', '2020-06-01T10:30:00+01:00', '')")
    c.commit()
    c.close()
    async with AsyncDB(path, "ev", _Stamp) as ev:
        await ev.count()
    await asyncio.sleep(0.2)
    assert ev._file.opened.reader is None
    assert ev._reader is None


async def test_a_migration_in_a_running_process_brings_the_index_back(tmp_path):
    path = tmp_path / "x.db"
    items = AsyncDB(path, "item", _Item)
    await items.save(_Item(id="1", code="A"), skip_errors=False)
    _migration(tmp_path, 1, """
        await conn.execute(text("CREATE TABLE item2 (id TEXT PRIMARY KEY NOT NULL, code TEXT)"))
        await conn.execute(text("INSERT INTO item2 SELECT id, code FROM item"))
        await conn.execute(text("DROP TABLE item"))
        await conn.execute(text("ALTER TABLE item2 RENAME TO item"))
    """)
    runner = AsyncDB(path, "rows", _Row)        # a table of the file not used yet
    runner._file.opened.ready.discard(runner._db_key)
    await runner.count()                        # runs the migration
    with pytest.raises(sa_exc.IntegrityError):
        await items.save(_Item(id="2", code="A"), skip_errors=False)
    await items.close()
    await runner.close()


# ─── durability ──────────────────────────────────────────────────────────


async def test_the_wal_is_fsynced_through_one_descriptor_kept_open(tmp_path, monkeypatch):
    """Linux reports a writeback error to each descriptor open when it happened:
    one opened per round missed what another process, or the checkpoint, saw
    first, and confirmed commits a power cut then lost."""
    db = AsyncDB(tmp_path / "x.db", "rows", _Row, synchronous="FULL")
    synced = []
    real = db_cli._sync_fd
    monkeypatch.setattr(db_cli, "_sync_fd", lambda fd: (synced.append(fd), real(fd)))
    for i in range(3):
        await db.save(_Row(id=str(i)), skip_errors=False)
    kept = db._file.opened.wal_fd
    assert synced and set(synced) == {kept.fd}
    await db.close()
    assert kept.fd is None and db._file.opened.wal_fd.fd is None


async def test_a_checkpoint_io_error_counts_as_a_failed_fsync(tmp_path, monkeypatch):
    db = AsyncDB(tmp_path / "x.db", "rows", _Row, synchronous="FULL")
    await db.save(_Row(id="a"), skip_errors=False)

    def _eio(path, *rest):
        e = sqlite3.OperationalError("disk I/O error")
        e.sqlite_errorcode = 10 | (4 << 8)          # SQLITE_IOERR_FSYNC
        raise e

    monkeypatch.setattr(db_cli, "_checkpoint_file", _eio)
    monkeypatch.setattr(db_cli, "_CHECKPOINT_FRAMES", 1)
    await db_cli._run_checkpoint(db._file)
    with pytest.raises(sa_exc.OperationalError, match="fsync"):
        await db.save(_Row(id="b"), skip_errors=False)
    await db.close()


async def test_running_out_of_descriptors_once_does_not_distrust_the_file(tmp_path, monkeypatch):
    """An EMFILE opening the WAL made every later durable write fail, while
    committing, until the process restarted."""
    db = AsyncDB(tmp_path / "x.db", "rows", _Row, synchronous="FULL")
    await db.save(_Row(id="a"), skip_errors=False)
    db._file.opened.wal_fd.drop()
    real, fail = os.open, [True, True]     # right after the commit, then in the round

    def _once(p, *a, **k):
        if fail and str(p).endswith("-wal"):
            fail.pop()
            raise OSError(errno.EMFILE, "Too many open files")
        return real(p, *a, **k)

    monkeypatch.setattr(db_cli.os, "open", _once)
    with pytest.raises(sa_exc.OperationalError, match="not confirmed"):
        await db.save(_Row(id="b"), skip_errors=False)
    assert await db.save(_Row(id="c"), skip_errors=False)
    async with db.transaction() as conn:
        await db.save(_Row(id="d"), conn=conn, skip_errors=False)
    await db.close()


@pytest.mark.parametrize("sql", ["COMMIT", "END", "ROLLBACK", "-- done\nCOMMIT"])
async def test_sql_that_ends_the_transaction_is_refused_in_the_block(tmp_path, sql):
    """It committed, and the block then said it had been rolled back."""
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    await db.save(_Row(id="a", n=100), skip_errors=False)
    with pytest.raises(sa_exc.InvalidRequestError, match="conn.commit"):
        async with db.transaction() as conn:
            await db.update_fields("a", n=50, conn=conn)
            await conn.execute(text(sql))
    assert (await db.get_by_id("a")).n == 100
    async with db.transaction() as conn:
        await conn.execute(text("SAVEPOINT s"))
        await conn.execute(text("ROLLBACK TO s"))
        await conn.execute(text("RELEASE s"))
    await db.close()


async def test_a_full_disk_fails_only_the_write_that_did_not_fit(tmp_path):
    """The whole group was told "no such savepoint", the disk's error hidden."""
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    await db.save(_Row(id="seed"), skip_errors=False)
    dbapi = db._file.here().lock.writer().dbapi
    pages = dbapi.execute("PRAGMA page_count").fetchone()[0]
    dbapi.execute(f"PRAGMA max_page_count={pages + 2}")
    release = asyncio.Event()

    async def holder():
        async with db.transaction():
            await release.wait()

    h = asyncio.create_task(holder())
    await asyncio.sleep(0.01)
    writes = [asyncio.create_task(db.save(_Row(id=f"r{k}", name="x" * size), skip_errors=False))
              for k, size in enumerate([100, 100, 300_000, 100])]
    await asyncio.sleep(0.01)
    release.set()
    await h
    told = await asyncio.gather(*writes, return_exceptions=True)
    dbapi.execute("PRAGMA max_page_count=1073741823")
    assert told[0] is told[1] is told[3] is True
    assert isinstance(told[2], sa_exc.OperationalError) and "full" in str(told[2])
    assert sorted(r.id for r in await db.find()) == ["r0", "r1", "r3", "seed"]
    await db.close()


async def test_a_durable_commit_does_not_wait_behind_long_reads(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "rows", _Row, synchronous="FULL")
    await db.save(_Row(id="a"), skip_errors=False)
    loop = asyncio.get_running_loop()
    release = threading.Event()
    blockers = [loop.run_in_executor(None, release.wait) for _ in range(64)]
    try:
        assert await asyncio.wait_for(db.save(_Row(id="b"), skip_errors=False), 5)
    finally:
        release.set()
        await asyncio.gather(*blockers)
    await db.close()


# ─── tasks, loops, threads ───────────────────────────────────────────────


@pytest.mark.parametrize("what", ["save", "save_batch", "transaction", "close"])
async def test_a_task_the_block_starts_does_not_wait_for_the_block(tmp_path, what):
    """`gather(db.save(a), db.save(b))` in a block waited for it, for good."""
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    await db.count()
    calls = {
        "save": lambda: db.save(_Row(id="x"), skip_errors=False),
        "save_batch": lambda: db.save_batch([_Row(id="x")]),
        "transaction": lambda: db.transaction().__aenter__(),
        "close": db.close,
    }
    with pytest.raises(RuntimeError, match="task it started"):
        async with db.transaction():
            await asyncio.wait_for(asyncio.gather(calls[what]()), 5)
    assert await db.save(_Row(id="after"), skip_errors=False)
    await db.close()


@dataclass
class _Order(IdModel):
    amount: int = 0


async def test_first_uses_on_two_files_do_not_wait_for_each_other(tmp_path):
    """One init lock per loop: a first use of cache.db inside a transaction of
    main.db waited for an init that waited for that transaction."""
    main, cache = tmp_path / "main.db", tmp_path / "cache.db"
    code = textwrap.dedent(f"""
        import asyncio
        from esuls.db_cli import AsyncDB
        from esuls.tests.test_db_audit_0270 import _Row, _Order, _Coupon
        async def boot():
            for db in (AsyncDB({str(main)!r}, "rows", _Row), AsyncDB({str(main)!r}, "orders", _Order),
                       AsyncDB({str(cache)!r}, "coupon", _Coupon)):
                await db.count(); await db.close()
        asyncio.run(boot())
    """)
    subprocess.run([sys.executable, "-c", code], check=True)
    rows, orders, coupons = (AsyncDB(main, "rows", _Row), AsyncDB(main, "orders", _Order),
                             AsyncDB(cache, "coupon", _Coupon))
    await rows.count()

    async def t1():
        async with rows.transaction() as conn:
            await rows.save(_Row(id="a"), conn=conn, skip_errors=False)
            await asyncio.sleep(0.01)
            await coupons.get_by_id("k")
        return "committed"

    async def t2():
        await asyncio.sleep(0.005)
        return await orders.count()

    assert await asyncio.wait_for(asyncio.gather(t1(), t2()), 10) == ["committed", 0]
    for db in (rows, orders, coupons):
        await db.close()


async def test_the_turn_passes_on_from_a_loop_that_does_not_run(tmp_path):
    """Handed to a stopped loop, it stayed there: every other loop's writes
    failed after 30 s with the file free."""
    path = tmp_path / "x.db"
    db = AsyncDB(path, "rows", _Row)
    await db.count()
    stopped, release = threading.Event(), threading.Event()

    def worker():
        loop = asyncio.new_event_loop()
        mine = AsyncDB(path, "rows", _Row)
        with pytest.raises(TimeoutError):
            loop.run_until_complete(asyncio.wait_for(mine.save(_Row(id="w"), skip_errors=False), 0.2))
        stopped.set()
        release.wait()
        loop.close()

    th = threading.Thread(target=worker, daemon=True)
    async with db.transaction() as conn:
        await db.save(_Row(id="m1"), conn=conn, skip_errors=False)
        th.start()
        await asyncio.to_thread(stopped.wait)
    t = time.monotonic()
    assert await db.save(_Row(id="m2"), skip_errors=False)
    async with db.transaction() as conn:
        await db.save(_Row(id="m3"), conn=conn, skip_errors=False)
    assert time.monotonic() - t < 2
    release.set()
    await asyncio.to_thread(th.join)
    assert await asyncio.wait_for(db.save(_Row(id="m4"), skip_errors=False), 2)
    await db.close()


async def test_a_cancelled_stream_gives_its_connection_back_after_its_thread(tmp_path, monkeypatch):
    """Given back while the thread still read on it: the next readers got its
    old snapshot."""
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    await db.save_batch([_Row(id=str(i)) for i in range(50)])
    in_thread, done = threading.Event(), []
    real = db_cli._in_thread_to_the_end

    async def slow(fn, *args):
        def _slow(*a):
            in_thread.set()
            time.sleep(0.3)
            done.append(True)
            return fn(*a)
        return await real(_slow, *args)

    monkeypatch.setattr(db_cli, "_in_thread_to_the_end", slow)

    async def consume():
        async for _ in db.stream():
            pass

    task = asyncio.create_task(consume())
    await asyncio.to_thread(in_thread.wait)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert done == [True]                  # the thread had finished
    await db.close()


async def test_a_durable_commit_is_no_part_of_the_block_for_its_tasks(tmp_path):
    """While the COMMIT ran in the thread, a task the block started used the
    connection being committed."""
    path = tmp_path / "x.db"
    rows = AsyncDB(path, "rows", _Row, synchronous="FULL")
    await rows.count()
    await AsyncDB(path, "coupon", _Coupon, synchronous="FULL").count()
    coupons = AsyncDB(path, "coupon", _Coupon)
    coupons._file.opened.ready.discard(coupons._db_key)
    async with rows.transaction() as conn:
        await conn.execute(text("UPDATE rows SET n = n"))
        await rows.save(_Row(id="a"), conn=conn, skip_errors=False)
        child = asyncio.create_task(coupons.get_by_id("nope"))
    assert await child is None
    await rows.close()
    await coupons.close()


async def test_the_yield_clock_is_one_per_thread(monkeypatch):
    # Put back afterwards: left at 123.0 it was in the future on a CI runner
    # booted two minutes before (the clock counts from the boot), and the
    # tests after this one gave the loop no step at all (0.28.0-0.28.3).
    monkeypatch.setattr(db_cli._yielded, "t", 123.0)
    seen = []
    th = threading.Thread(target=lambda: seen.append(db_cli._yielded.t))
    th.start()
    th.join()
    assert seen == [0.0]
    assert db_cli._yielded.t == 123.0


async def test_a_group_waits_for_the_file_until_its_first_deadline(tmp_path, monkeypatch):
    """Until its last: the oldest write waited up to twice its limit."""
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 1.0)
    path = tmp_path / "x.db"
    db = AsyncDB(path, "rows", _Row)
    await db.count()
    other = sqlite3.connect(path, timeout=0, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    took = {}

    async def save(name, at):
        await asyncio.sleep(at)
        t = time.monotonic()
        with pytest.raises(sa_exc.OperationalError):
            await db.save(_Row(id=name), skip_errors=False)
        took[name] = time.monotonic() - t

    async def tx():
        with pytest.raises(sa_exc.OperationalError):
            async with db.transaction():
                pass

    try:
        await asyncio.gather(tx(), save("A", 0.05), save("B", 0.9))
    finally:
        other.execute("ROLLBACK")
        other.close()
    assert took["A"] < 1.5 and took["B"] < 1.5
    await db.close()


def test_a_loop_closed_by_hand_gives_back_what_it_held(tmp_path):
    """Without `shutdown_asyncgens()` its read connection and state stayed:
    200 such loops kept 600 descriptors."""
    path = tmp_path / "x.db"
    db = AsyncDB(path, "rows", _Row)
    before = len(db_cli._loops)
    for _ in range(20):
        loop = asyncio.new_event_loop()
        loop.run_until_complete(db.get_by_id("x"))
        loop.close()
    assert len(db_cli._loops) <= before + 1
    asyncio.run(db.close())


async def test_nothing_is_kept_for_files_no_asyncdb_refers_to(tmp_path):
    """40 KB stayed in the process for every file ever opened."""
    for i in range(30):
        async with AsyncDB(tmp_path / f"t{i}.db", "rows", _Row) as db:
            await db.save(_Row(id="x"), skip_errors=False)
    del db
    assert await files_kept(tmp_path) == []


# ─── the event loop ──────────────────────────────────────────────────────


async def test_long_conn_writes_run_in_the_writer_thread(tmp_path, monkeypatch):
    """`save_batch(50k, conn=)` held the loop 959 ms, `save_each(20k, conn=)` 5.7 s."""
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    await db.count()
    loop_thread, seen = threading.get_ident(), []
    real = db._item_to_row
    monkeypatch.setattr(db, "_item_to_row", lambda *a, **k: (seen.append(threading.get_ident()), real(*a, **k))[1])
    async with db.transaction() as conn:
        await db.save_batch([_Row(id=str(i)) for i in range(2000)], conn=conn)
        assert set(seen) != {loop_thread}
        seen.clear()
        await db.save_batch([_Row(id=f"s{i}") for i in range(5)], conn=conn)
        assert set(seen) == {loop_thread}
    assert await db.count() == 2005
    await db.close()


async def test_save_with_conn_gives_the_loop_a_step(tmp_path, monkeypatch):
    """Every 10 ms. By a clock of its own, 3 ms a save: the one of a busy machine
    leaves time for few of them."""
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    await db.count()
    steps = [0]

    async def ticker():
        while True:
            await asyncio.sleep(0)
            steps[0] += 1

    t = asyncio.create_task(ticker())
    await asyncio.sleep(0)
    async with db.transaction() as conn:
        now = [time.monotonic()]
        monkeypatch.setattr(db_cli, "monotonic", lambda: now[0])
        # Put back too: left ahead of the real clock, the next test got no step.
        monkeypatch.setattr(db_cli._yielded, "t", now[0])
        before = steps[0]
        for i in range(50):
            now[0] += 0.003
            await db.save(_Row(id=str(i)), conn=conn, skip_errors=False)
        assert steps[0] - before == 12         # at every fourth
    t.cancel()
    await db.close()


@dataclass
class _Line(IdModel):
    qty: int = 0
    price: D = D(0)
    total: D = D(0)


async def test_decimal_arithmetic_is_exact_with_the_decimal_on_the_right(tmp_path):
    """`col("qty") * col("price")` multiplied as REAL: 15 digits of a total."""
    db = AsyncDB(tmp_path / "x.db", "line", _Line)
    await db.save_batch([_Line(id="a", qty=3, price=D("12345678901234567.89")),
                         _Line(id="b", qty=1, price=D("-Infinity")),
                         _Line(id="c", qty=10**16, price=D("10000000000000000.01"))])
    await db.update_many({"total": db.col("qty") * db.col("price")}, id="a")
    assert (await db.get_by_id("a")).total == D("37037036703703703.67")
    assert await db.count(total=db.col("qty") * db.col("price"), id="a") == 1
    assert sorted(r.id for r in await db.find(price__gt=db.col("qty"), id__in=["b", "c"])) == ["c"]
    assert [r.id for r in await db.find(price__lt=db.col("qty"), id__in=["b", "c"])] == ["b"]
    await db.close()


_City = NewType("_City", str)


@dataclass
class _Place(IdModel):
    tags: list = field(default_factory=list)
    city: _City = _City("")


async def test_like_on_json_columns_matches_what_was_stored(tmp_path):
    """'%café%' found nothing in a list (stored as \\u00e9), and one row that is
    not JSON failed every LIKE with "malformed JSON"."""
    path = tmp_path / "x.db"
    db = AsyncDB(path, "p", _Place)
    await db.save(_Place(id="a", tags=["café", "naïve"], city=_City("Forlì")), skip_errors=False)
    await db.save(_Place(id="b", tags=["python", "rust"], city=_City("Roma")), skip_errors=False)
    assert [r.id for r in await db.find(tags__like="%café%")] == ["a"]
    assert [r.id for r in await db.find(city__like="Forl%")] == ["a"]
    assert [r.id for r in await db.find(tags__like='%"python", "rust"%')] == ["b"]
    c = sqlite3.connect(path)
    c.execute("INSERT INTO p (id, tags, city) VALUES ('c', 'plain', 'Bari')")
    c.commit()
    c.close()
    assert [r.id for r in await db.find(city__like="B%")] == ["c"]
    assert await db.find(tags__like="%x%") == []
    assert (await db.get_by_id("c")).city == "Bari"
    await db.close()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork")
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_a_fork_while_another_thread_holds_the_guard_does_not_hang_the_child():
    held, release = threading.Event(), threading.Event()

    def holder():
        with db_cli._db_state_guard:
            held.set()
            release.wait()

    th = threading.Thread(target=holder)
    th.start()
    held.wait()
    pid = os.fork()
    if pid == 0:                                    # the child
        os._exit(0)
    release.set()
    th.join()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            assert os.waitstatus_to_exitcode(status) == 0
            return
        time.sleep(0.01)
    os.kill(pid, 9)
    os.waitpid(pid, 0)
    pytest.fail("the child hung in the fork handler")


# ─── the disk's waits stay off the loop (L10, and the CI of 0.28.0) ─────


async def test_the_checkpoint_starts_the_wal_over_itself(tmp_path, monkeypatch):
    """After a checkpoint the next commit starts the WAL over and fsyncs its
    header: on the loop, 0.3-1.5 s on a CI runner's disk. The checkpoint's
    thread does it now, so the commits after it append to a WAL already
    started over."""
    path = tmp_path / "x.db"
    db = AsyncDB(path, "rows", _Row)
    for i in range(300):
        await db.save(_Row(name=str(i)), skip_errors=False)
    key = str(path)
    before = db_cli._wal_salts_at(key, 1)
    with monkeypatch.context() as short:
        short.setattr(db_cli, "_CHECKPOINT_FRAMES", 1)
        await db_cli._run_checkpoint(db._file)
    after = db_cli._wal_salts_at(key, 1)
    assert before is not None and after != before          # started over already
    assert db._file.opened.checkpointed == (after, 0)
    await db.save(_Row(name="next"), skip_errors=False)
    assert db_cli._wal_salts_at(key, 1) == after             # appended, no restart
    assert await db.count() == 301
    await db.close()


async def test_the_first_use_waits_for_the_disk_in_threads(tmp_path, monkeypatch):
    """A new file's switch to WAL and its first commit fsync four or five
    times: on the loop they held it 0.64 s with a 100 ms fsync. An index made
    for an existing table read the whole table there."""
    ran = []
    real = db_cli._own_thread_to_the_end

    async def spy(fn, *args):
        ran.append(" ".join([getattr(fn, "__qualname__", repr(fn)), *map(str, args)]))
        return await real(fn, *args)

    monkeypatch.setattr(db_cli, "_own_thread_to_the_end", spy)
    path = tmp_path / "x.db"
    db = AsyncDB(path, "rows", _Row)
    await db.save(_Row(name="a"), skip_errors=False)
    assert any("<lambda>" in r for r in ran), ran            # the switch to WAL
    assert any("commit" in r.lower() for r in ran), ran      # the first commit
    await db.close()

    @dataclass
    class _Indexed(IdModel):
        name: str = field(default="", metadata={"index": True})
        n: int = field(default=0, metadata={"index": True})

    ran.clear()
    db = AsyncDB(path, "rows", _Indexed)
    assert await db.count() == 1
    assert any("CREATE INDEX" in r for r in ran), ran
    await db.close()


def _where_commits_ran(monkeypatch):
    """The threads `_run_group` and `_inline_write` ran in."""
    seen = []
    for name in ("_run_group", "_inline_write"):
        real = getattr(db_cli, name)

        def spy(*args, _real=real, _name=name):
            seen.append((_name, threading.current_thread().name))
            return _real(*args)

        monkeypatch.setattr(db_cli, name, spy)
    return seen


async def test_on_a_slow_disk_the_commits_leave_the_loop(tmp_path, monkeypatch):
    """A COMMIT's write() waits for a slow disk: on GitHub's runners the loop
    stood still 1.0-1.5 s in 12,000 saves. A disk that shows itself slow — an
    fsync over `_SLOW_DISK` — sends the file's COMMITs to the writer thread,
    for `_DISK_CALM`; a fast one keeps them on the loop."""
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    await db.count()
    opened = db._file.opened
    seen = _where_commits_ran(monkeypatch)
    opened.off_loop_until = 0.0           # whatever this disk did just now
    await db.save(_Row(name="fast"), skip_errors=False)
    assert seen == [("_inline_write", "MainThread")]

    timed = []
    real_timed = db_cli._timed

    def spy_timed(file, fn, *args):
        timed.append((getattr(fn, "__name__", ""), threading.current_thread().name))
        return real_timed(file, fn, *args)

    monkeypatch.setattr(db_cli, "_timed", spy_timed)
    db_cli._note_fsync_time(opened, db_cli._SLOW_DISK * 2)
    seen.clear()
    await db.save(_Row(name="slow"), skip_errors=False)
    async with db.transaction() as conn:
        await db.save(_Row(name="in a block"), conn=conn)
    assert seen == [("_run_group", "esuls-writer")]
    assert [t for _, t in timed] == ["esuls-writer", "esuls-writer"]
    assert timed[1][0] == "commit_now"                  # the block's COMMIT
    assert {r.name for r in await db.find()} == {"fast", "slow", "in a block"}

    monkeypatch.setattr(db_cli, "_DISK_CALM", 0.0)
    opened.off_loop_until = 0.0
    seen.clear()
    await db.save(_Row(name="calm again"), skip_errors=False)
    assert seen == [("_inline_write", "MainThread")]
    await db.close()
    assert db._file.opened.off_loop_until == 0.0


async def test_a_slow_commit_or_fsync_shows_the_disk_slow(tmp_path, monkeypatch):
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    await db.count()
    file, opened = db._file, db._file.opened
    real = db_cli._inline_write

    def slow(*args):
        time.sleep(db_cli._YIELD_EVERY * 2)
        return real(*args)

    monkeypatch.setattr(db_cli, "_inline_write", slow)
    await db.save(_Row(name="a"), skip_errors=False)
    assert db_cli._commits_off_loop(file)
    monkeypatch.setattr(db_cli, "_inline_write", real)
    opened.off_loop_until = 0.0

    def slow_fsync(opened, sync_dir):
        assert db_cli._commits_off_loop(file)      # a disk not known yet
        time.sleep(db_cli._SLOW_DISK * 1.5)

    monkeypatch.setattr(db_cli, "_fsync_wal", slow_fsync)
    db_cli._sync_wal(opened, b"salts", 1)
    assert db_cli._commits_off_loop(file) and not opened.disk_fast

    opened.off_loop_until = 0.0
    monkeypatch.setattr(db_cli, "_fsync_wal", lambda opened, sync_dir: None)
    db_cli._sync_wal(opened, b"salts", 1)
    assert opened.disk_fast and not db_cli._commits_off_loop(file)
    opened.flushing = time.monotonic()           # a fast disk, fsyncing
    assert not db_cli._commits_off_loop(file)
    opened.flushing = time.monotonic() - db_cli._SLOW_DISK * 2
    assert db_cli._commits_off_loop(file)               # this fsync is slow
    opened.flushing = None
    await db.close()
