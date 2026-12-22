"""Point writes inside `transaction()` run on the sqlite3 connection itself.

SQLAlchemy's Connection is made only when the block asks for it. Either way,
what must not change:

* the bytes in the file, whatever the type of the column;
* the exceptions callers catch, which are SQLAlchemy's;
* all or nothing, also when the two ways are mixed in one block;
* a connection that outlives its block writes nothing.
"""
import asyncio
import datetime as dt
import enum
import sqlite3
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Optional

import pytest
from sqlalchemy import exc as sa_exc
from sqlalchemy import text

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel


class _Side(enum.Enum):
    BUY = "buy"
    SELL = "sell"


@dataclass
class _Row(IdModel):
    name: str = field(default="", metadata={"unique": True})
    n: int = 0


@dataclass
class _Everything(IdModel):
    s: str = "123"
    i: int = 0
    f: float = 0.0
    b: bool = False
    raw: bytes = b""
    at: Optional[dt.datetime] = None
    hour: Optional[dt.time] = None
    price: Decimal = Decimal("0")
    u: Optional[uuid.UUID] = None
    side: _Side = _Side.BUY
    tags: list = field(default_factory=list)
    meta: dict = field(default_factory=dict)


@pytest.fixture(params=["NORMAL", "FULL"])
async def db(tmp_path, request):
    d = AsyncDB(tmp_path / "tx.db", "rows", _Row, synchronous=request.param)
    await d.count()
    yield d
    await d.close()


def _is_direct(conn) -> bool:
    """SQLAlchemy has had no part in the block so far."""
    return conn._sa is None


async def _names(db) -> list:
    return sorted(r.name for r in await db.find())


# ─── the same bytes ──────────────────────────────────────────────────────

_ROME = dt.timezone(dt.timedelta(hours=2))


async def _write_everything(path, through_sqlalchemy: bool) -> list:
    db = AsyncDB(path, "t", _Everything)
    await db.count()
    full = _Everything(
        id="a", s="123", i=7, f=0.1, b=True, raw=b"\x00\xff",
        at=dt.datetime(2026, 12, 21, 9, 30, 1, 5, tzinfo=_ROME), hour=dt.time(8, 1, 2),
        price=Decimal("1.10000000000000000001"), u=uuid.UUID(int=5), side=_Side.SELL,
        tags=["x", 1], meta={"k": [1, None]},
    )
    async with db.transaction() as conn:
        if through_sqlalchemy:
            await conn.execute(text("SELECT 1"))
        await db.save(full, conn=conn, skip_errors=False)
        await db.save(_Everything(id="b"), conn=conn, skip_errors=False)
        assert await db.update_fields(
            "b", conn=conn, b=True, at=dt.datetime(2026, 1, 1, tzinfo=_ROME),
            price=Decimal("0.30"), u=uuid.UUID(int=9), side=_Side.SELL, tags=[{"z": 1}],
            raw=b"\x01",
        )
        assert _is_direct(conn) is not through_sqlalchemy
    assert await db.get_by_id("a") == full
    await db.close()
    raw = sqlite3.connect(path)
    try:
        columns = [c[1] for c in raw.execute("PRAGMA table_info(t)")]
        picked = ", ".join(f'typeof("{c}"), "{c}"' for c in columns)
        return raw.execute(f"SELECT {picked} FROM t ORDER BY id").fetchall()
    finally:
        raw.close()


async def test_every_type_is_stored_as_sqlalchemy_stores_it(tmp_path):
    direct = await _write_everything(tmp_path / "direct.db", False)
    assert len(direct) == 2
    assert direct == await _write_everything(tmp_path / "sqla.db", True)


async def test_a_value_its_type_rejects_is_a_statement_error(tmp_path):
    db = AsyncDB(tmp_path / "bad.db", "t", _Everything)
    await db.count()
    with pytest.raises(sa_exc.StatementError):
        async with db.transaction() as conn:
            await db.save(_Everything(id="ok"), conn=conn, skip_errors=False)
            await db.save(_Everything(at="yesterday"), conn=conn, skip_errors=False)
    assert await db.count() == 0
    await db.close()


# ─── errors ──────────────────────────────────────────────────────────────

async def test_errors_are_sqlalchemys(db):
    await db.save(_Row(id="1", name="taken"), skip_errors=False)
    await db.save(_Row(id="2", name="free"), skip_errors=False)
    async with db.transaction() as conn:
        with pytest.raises(sa_exc.IntegrityError) as saved:
            await db.save(_Row(name="taken"), conn=conn, skip_errors=False)
        with pytest.raises(sa_exc.IntegrityError) as updated:
            await db.update_fields("2", name="taken", conn=conn)
        assert _is_direct(conn)
        for e in (saved.value, updated.value):
            assert isinstance(e.orig, sqlite3.IntegrityError)
            assert e.statement and "taken" in e.params
        # One failed statement undoes itself, not the transaction.
        assert not await db.save(_Row(name="taken"), conn=conn, skip_errors=True)
        assert await db.save(_Row(name="new"), conn=conn)
    assert await _names(db) == ["free", "new", "taken"]


async def test_an_exception_undoes_the_block(db):
    with pytest.raises(ZeroDivisionError):
        async with db.transaction() as conn:
            await db.save(_Row(name="a"), conn=conn, skip_errors=False)
            1 / 0
    assert await db.count() == 0
    async with db.transaction() as conn:
        await db.save(_Row(name="b"), conn=conn, skip_errors=False)
    assert await _names(db) == ["b"]


async def test_a_cancelled_block_is_undone_and_frees_the_file(db):
    inside = asyncio.Event()

    async def _stuck():
        async with db.transaction() as conn:
            await db.save(_Row(name="a"), conn=conn, skip_errors=False)
            inside.set()
            await asyncio.sleep(30)

    task = asyncio.create_task(_stuck())
    await inside.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(db.save(_Row(name="b"), skip_errors=False), 5)
    assert await _names(db) == ["b"]


async def test_a_failed_commit_is_reported_and_undone(db):
    """A deferred foreign key is checked by the COMMIT."""
    await db.save(_Row(id="parent", name="p"), skip_errors=False)
    raw = sqlite3.connect(db.db_path)
    raw.executescript(
        "CREATE TABLE child (p TEXT REFERENCES rows(id) DEFERRABLE INITIALLY DEFERRED);"
        "INSERT INTO child VALUES ('parent');"
    )
    raw.close()
    with pytest.raises(sa_exc.IntegrityError):
        async with db.transaction() as conn:
            await db.save(_Row(name="with it"), conn=conn, skip_errors=False)
            assert await db.delete("parent", conn=conn)
            assert _is_direct(conn)
    assert await _names(db) == ["p"]
    await db.save(_Row(name="next"), skip_errors=False)
    assert await _names(db) == ["next", "p"]


@pytest.mark.parametrize("through_sqlalchemy", [False, True])
async def test_a_transaction_sqlite_gave_up_is_never_confirmed(db, through_sqlalchemy):
    """On a full disk SQLite rolls the whole transaction back by itself. Neither
    the writes before nor those after may look committed."""
    writer, _ = db_cli._get_engines(db.db_path)
    dbapi = db_cli._writer_dbapi(writer)
    pages = dbapi.execute("PRAGMA page_count").fetchone()[0]
    dbapi.execute(f"PRAGMA max_page_count={pages + 4}")
    try:
        with pytest.raises(sa_exc.SQLAlchemyError):
            async with db.transaction() as conn:
                assert await db.save(_Row(name="before"), conn=conn)
                if through_sqlalchemy:
                    await conn.execute(text("SELECT 1"))
                assert not await db.save(_Row(name="x" * 100_000), conn=conn)
                assert not dbapi.in_transaction, "SQLite no longer gives up here"
                assert not await db.save(_Row(name="after"), conn=conn)
                with pytest.raises(sa_exc.ResourceClosedError):
                    await conn.execute(text("SELECT 1"))
    finally:
        dbapi.execute("PRAGMA max_page_count=1073741823")
    assert await db.count() == 0
    await db.save(_Row(name="next"), skip_errors=False)
    assert await _names(db) == ["next"]


async def test_a_block_sqlalchemy_could_not_join_is_never_confirmed(db, monkeypatch):
    def _no(self):
        raise sa_exc.OperationalError("begin", None, sqlite3.OperationalError("no"))

    with pytest.raises(sa_exc.OperationalError):
        async with db.transaction() as conn:
            await db.save(_Row(name="before"), conn=conn, skip_errors=False)
            monkeypatch.setattr(db_cli.Connection, "begin", _no)
            with pytest.raises(sa_exc.OperationalError):
                await conn.execute(text("SELECT 1"))
            monkeypatch.undo()
            assert not await db.save(_Row(name="after"), conn=conn, skip_errors=True)
    assert await db.count() == 0
    await db.save(_Row(name="next"), skip_errors=False)
    assert await _names(db) == ["next"]


# ─── with SQLAlchemy in the same block ───────────────────────────────────

async def test_point_writes_leave_sqlalchemy_out(db):
    await db.save(_Row(id="gone", name="gone"), skip_errors=False)
    async with db.transaction() as conn:
        await db.save(_Row(id="1", name="a"), conn=conn, skip_errors=False)
        assert await db.update_fields("1", n=5, conn=conn)
        assert not await db.update_fields("none", n=5, conn=conn)
        assert await db.delete("gone", conn=conn)
        assert not await db.delete("gone", conn=conn)
        assert _is_direct(conn)
    assert [(r.name, r.n) for r in await db.find()] == [("a", 5)]


@pytest.mark.parametrize("fail", [False, True])
async def test_both_ways_are_one_transaction(db, fail):
    try:
        async with db.transaction() as conn:
            await db.save(_Row(id="1", name="a"), conn=conn, skip_errors=False)
            seen = (await conn.execute(text("SELECT name FROM rows"))).scalars().all()
            assert seen == ["a"], "its own write, still uncommitted"
            await conn.execute(text("UPDATE rows SET n = n + 1"))
            await db.save_batch([_Row(id="2", name="b")], conn=conn)
            assert await db.update_fields("1", name="c", conn=conn)
            if fail:
                raise ZeroDivisionError
    except ZeroDivisionError:
        assert await db.count() == 0
    else:
        assert [(r.name, r.n) for r in await db.find(order_by="id")] == [("c", 1), ("b", 0)]
    await db.save(_Row(name="next"), skip_errors=False)


async def test_a_savepoint_takes_the_point_writes_with_it(db):
    async with db.transaction() as conn:
        await db.save(_Row(name="kept"), conn=conn, skip_errors=False)
        nested = conn.begin_nested()
        await db.save(_Row(name="undone"), conn=conn, skip_errors=False)
        nested.rollback()
        await db.save(_Row(name="also kept"), conn=conn, skip_errors=False)
    assert await _names(db) == ["also kept", "kept"]


async def test_the_caller_may_end_the_transaction(db):
    async with db.transaction() as conn:
        await db.save(_Row(name="undone"), conn=conn, skip_errors=False)
        conn.rollback()
    async with db.transaction() as conn:
        await db.save(_Row(name="kept"), conn=conn, skip_errors=False)
        conn.commit()
    assert await _names(db) == ["kept"]


async def test_what_follows_the_callers_rollback_does_not_commit_by_itself(db):
    """It would belong to a transaction nobody commits, as in SQLAlchemy: so it
    fails, instead of being thrown away at the end of the block (the 0.23.1
    audit, C7)."""
    with pytest.raises(sa_exc.InvalidRequestError, match="ended"):
        async with db.transaction() as conn:
            await db.save(_Row(name="a"), conn=conn, skip_errors=False)
            conn.rollback()
            await db.save(_Row(name="b"), conn=conn, skip_errors=False)
    assert await db.count() == 0
    await db.save(_Row(name="next"), skip_errors=False)
    assert await _names(db) == ["next"]


# ─── after the block ─────────────────────────────────────────────────────

async def test_a_connection_that_outlives_its_block_writes_nothing(db):
    async with db.transaction() as old:
        await db.save(_Row(name="a"), conn=old, skip_errors=False)
    with pytest.raises(sa_exc.ResourceClosedError):
        await db.save(_Row(name="late"), conn=old, skip_errors=False)
    with pytest.raises(sa_exc.ResourceClosedError):
        await old.execute(text("SELECT 1"))
    # Above all not in the next transaction, on the same sqlite3 connection.
    with pytest.raises(ZeroDivisionError):
        async with db.transaction() as conn:
            assert not await db.save(_Row(name="late"), conn=old, skip_errors=True)
            await db.save(_Row(name="b"), conn=conn, skip_errors=False)
            1 / 0
    # Nor after a block that failed.
    with pytest.raises(sa_exc.ResourceClosedError):
        await db.save(_Row(name="late"), conn=conn, skip_errors=False)
    assert await _names(db) == ["a"]


async def test_no_update_is_lost_between_tasks(db):
    """Each reads through the reader and writes back, 10 tasks on one row."""
    await db.save(_Row(id="x", name="x"), skip_errors=False)

    async def _add():
        for _ in range(20):
            async with db.transaction() as conn:
                now = (await db.get_by_id("x")).n
                await asyncio.sleep(0)
                await db.update_fields("x", n=now + 1, conn=conn)

    await asyncio.gather(*(_add() for _ in range(10)))
    assert (await db.get_by_id("x")).n == 200
