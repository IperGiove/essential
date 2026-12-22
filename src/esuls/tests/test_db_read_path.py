"""The compiled read path returns exactly what SQLAlchemy's returned.

`get_by_id` and the common shapes of a bounded `find` run a SELECT compiled
once per shape (`_FastRead`) on the raw sqlite3 connection. Every test here
runs the same read twice — compiled, then with `_FAST_READS` off, through
SQLAlchemy — and compares the results, and checks which path it took.
"""
import enum
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timezone
from decimal import Decimal
from typing import Dict, List, Optional

import pytest
import sqlalchemy.exc as sa_exc

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel


class _Color(enum.Enum):
    RED = "r"
    BLUE = "b"


class _Level(enum.IntEnum):
    LOW = 1
    HIGH = 2


@dataclass
class _Item(IdModel):
    s: str = field(default="", metadata={"index": True})
    i: int = field(default=0, metadata={"index": True})
    f: float = 0.0
    b: bool = False
    by: Optional[bytes] = None
    dt: Optional[datetime] = field(default=None, metadata={"index": True})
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


def _items() -> list[_Item]:
    out = []
    for n in range(12):
        out.append(_Item(
            id=f"r{n:02d}", s=f"name-{n % 4}", i=n, f=n / 2, b=n % 2 == 0,
            by=bytes([n, 255 - n]),
            dt=datetime(2026, 12, 1 + n, 10, 30, tzinfo=timezone.utc),
            naive=datetime(2026, 12, 1 + n, 10, 30), d=date(2026, 12, 1 + n),
            t=dtime(13, n, 0, 500000), dec=Decimal(f"{n}.123456789"),
            u=uuid.UUID(int=n), color=_Color.RED if n % 3 else _Color.BLUE,
            level=_Level.HIGH if n % 2 else _Level.LOW,
            items=list(range(n % 4)), keyed={n: str(n)},
            absent=None if n % 5 else "here",
        ))
    out.append(_Item(id="empty"))          # defaults and NULLs everywhere
    return out


@pytest.fixture
async def db(tmp_path):
    d = AsyncDB(tmp_path / "reads.db", "items", _Item)
    await d.save_batch(_items())
    yield d
    await d.close()


@pytest.fixture
def spy(monkeypatch):
    """Count the reads that took the compiled path."""
    calls = {"fast": 0}
    real = AsyncDB._fast_read_rows

    def counting(self, *args):
        calls["fast"] += 1
        return real(self, *args)

    monkeypatch.setattr(AsyncDB, "_fast_read_rows", counting)
    return calls


async def _both(read, monkeypatch, spy):
    """(compiled result, SQLAlchemy result, whether the first took the compiled path)."""
    before = spy["fast"]
    fast = await read()
    took_fast = spy["fast"] > before
    monkeypatch.setattr(db_cli, "_FAST_READS", False)
    try:
        slow = await read()
    finally:
        monkeypatch.setattr(db_cli, "_FAST_READS", True)
    return fast, slow, took_fast


async def test_get_by_id_returns_what_sqlalchemy_returned(db, monkeypatch, spy):
    for row_id in [*(f"r{n:02d}" for n in range(12)), "empty", "missing"]:
        fast, slow, took_fast = await _both(lambda: db.get_by_id(row_id), monkeypatch, spy)
        assert took_fast
        assert fast == slow, row_id


_COMPILED = [
    dict(s="name-1"),
    dict(i=3), dict(i__neq=3, limit=50), dict(i__gt=3, limit=50), dict(i__gte=3, limit=50),
    dict(i__lt=3, limit=50), dict(i__lte=3, limit=50), dict(i__between=(2, 7)),
    dict(s__like="name-%", order_by="-i", limit=5),
    dict(s="name-2", order_by=["-f", "id"]),
    dict(s="name-2", order_by="i", limit=1, offset=1),
    dict(s="name-0", offset=1),                                  # OFFSET without LIMIT
    dict(limit=3), dict(limit=3, offset=4, order_by="-dt"),
    dict(dt__gte=datetime(2026, 12, 5, tzinfo=timezone.utc), limit=50),
    dict(dt__between=(datetime(2026, 12, 3, tzinfo=timezone.utc),
                      datetime(2026, 12, 6, tzinfo=timezone.utc))),
    dict(b=True, limit=50), dict(by=bytes([4, 251]), limit=5), dict(d=date(2026, 12, 2), limit=5),
    dict(t=dtime(13, 3, 0, 500000), limit=5), dict(dec=Decimal("5.123456789"), limit=5),
    dict(u=uuid.UUID(int=6), limit=5), dict(color=_Color.BLUE, limit=50),
    dict(level=_Level.HIGH, limit=50), dict(naive=datetime(2026, 12, 9, 10, 30), limit=5),
    dict(absent__is_null=True, limit=50), dict(absent__is_null=False, limit=50),
    dict(absent__not_null=True, limit=50),
    dict(f__gt=2.0, limit=50),
    dict(i="7"),                   # a str against an Integer column: neither type converts
]

_SQLALCHEMY = [
    dict(i__in=[1, 2, 3]), dict(i__not_in=[1, 2], limit=50), dict(i=None, limit=50),
    dict(s=None, limit=50), dict(limit="3"),
    dict(f__gt=2, limit=50),       # an int against Float: Float converts it, Integer would not
]


@pytest.mark.parametrize("kwargs", _COMPILED, ids=repr)
async def test_find_returns_what_sqlalchemy_returned(db, monkeypatch, spy, kwargs):
    fast, slow, took_fast = await _both(lambda: db.find(**kwargs), monkeypatch, spy)
    assert took_fast, "expected the compiled path"
    if "order_by" not in kwargs:
        fast, slow = sorted(fast, key=lambda r: r.id), sorted(slow, key=lambda r: r.id)
    assert fast == slow


@pytest.mark.parametrize("kwargs", [k for k in _COMPILED if "order_by" not in k
                                    and "offset" not in k], ids=repr)
async def test_count_exists_find_one_return_what_sqlalchemy_returned(db, monkeypatch, spy, kwargs):
    """The same compiled path, for count(), exists() and find_one()."""
    filters = {k: v for k, v in kwargs.items() if k != "limit"}
    same_value = lambda a, b: a == b
    same_presence = lambda a, b: (a is None) == (b is None)   # which row: unordered
    for read, same in ((lambda: db.count(**filters), same_value),
                       (lambda: db.exists(**filters), same_value),
                       (lambda: db.find_one(**filters), same_presence)):
        fast, slow, took_fast = await _both(read, monkeypatch, spy)
        assert took_fast, "expected the compiled path"
        assert same(fast, slow), (fast, slow)


@pytest.mark.parametrize("kwargs", _SQLALCHEMY, ids=repr)
async def test_shapes_it_cannot_match_take_the_sqlalchemy_path(db, monkeypatch, spy, kwargs):
    try:
        fast, slow, took_fast = await _both(lambda: db.find(**kwargs), monkeypatch, spy)
    except sa_exc.SQLAlchemyError:
        return                  # `limit="3"`: SQLAlchemy refuses it, on both runs alike
    assert not took_fast
    assert sorted(fast, key=lambda r: r.id) == sorted(slow, key=lambda r: r.id)


async def test_a_column_as_the_value_takes_the_sqlalchemy_path(db, spy):
    rows = await db.find(i__lt=db.col("f"), limit=50)
    assert spy["fast"] == 0
    assert {r.id for r in rows} == set()       # i < i/2 never holds for i >= 0


async def test_bad_arguments_raise_what_they_raised(db):
    with pytest.raises(ValueError, match="Unknown column"):
        await db.find(nope=1, limit=1)
    with pytest.raises(ValueError, match="unknown operator"):
        await db.find(i__near=1, limit=1)
    with pytest.raises(ValueError, match="between"):
        await db.find(i__between=(1, 2, 3), limit=1)
    with pytest.raises(ValueError, match="Unknown column"):
        await db.find(order_by="-nope", limit=1)


async def test_a_value_its_type_rejects_raises_the_same_error(db, monkeypatch, spy):
    async def read():
        with pytest.raises(sa_exc.SQLAlchemyError) as raised:
            await db.find(dec="not a decimal", limit=1)
        return type(raised.value)

    fast, slow, took_fast = await _both(read, monkeypatch, spy)
    assert took_fast
    assert fast is slow


async def test_a_read_sees_the_latest_commit_and_holds_no_snapshot(db, tmp_path):
    other = sqlite3.connect(tmp_path / "reads.db", isolation_level=None)
    try:
        for n in range(3):
            other.execute("UPDATE items SET i = ? WHERE id = 'r00'", (100 + n,))
            assert (await db.get_by_id("r00")).i == 100 + n
            assert [r.i for r in await db.find(id="r00")] == [100 + n]
    finally:
        other.close()
    conn = db_cli._db_loop_state()["read_conns"][str(db.db_path)]
    assert not conn.connection.dbapi_connection.in_transaction
