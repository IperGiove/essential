"""The first call on a table, against the same call later.

What the file has is known at the table's first use: a column of numbers may be
TEXT there, made by an older esuls. SQL written before that compared it as text."""
import enum
import sqlite3
from dataclasses import dataclass, field
from typing import NewType

import pytest

from esuls.db_cli import AsyncDB, IdModel

Cents = NewType("Cents", int)


class _Level(enum.IntEnum):
    LOW = 9
    MID = 10
    HIGH = 100


@dataclass
class _Row(IdModel):
    c: Cents = field(default=0, metadata={"index": True})
    level: _Level = _Level.LOW
    mark: int = 0


@dataclass
class _Other(IdModel):
    n: int = 0


@pytest.fixture
def old_table(tmp_path):
    """A file with the table as esuls made it up to 0.23."""
    def make(name: str):
        path = tmp_path / f"{name}.db"
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE TABLE rows (id TEXT PRIMARY KEY, c TEXT, level TEXT, mark INTEGER)")
            conn.execute("CREATE INDEX idx_rows_c ON rows (c)")
            conn.executemany("INSERT INTO rows VALUES (?, ?, ?, 0)",
                             [("a", "9", "9"), ("b", "10", "10"), ("c", "100", "100")])
        conn.close()
        return path
    return make


def _rows(path):
    with sqlite3.connect(path) as conn:
        found = conn.execute("SELECT c, mark FROM rows ORDER BY id").fetchall()
    conn.close()
    return found


async def _stream(db, **kwargs):
    return [r.c async for r in db.stream(**kwargs)]


READS = {
    "find": (lambda db: db.find(c__lt=50, order_by="-c"), ["10", "9"]),
    "find by enum": (lambda db: db.find(level__lt=_Level.HIGH, order_by="level"), ["9", "10"]),
    "find_columns": (lambda db: db.find_columns(["c"], c__lt=50, order_by="-c"), ["10", "9"]),
    "find_one": (lambda db: db.find_one(c__gte=10, order_by="c"), "10"),
    "count": (lambda db: db.count(c__lt=50), "2"),
    "exists": (lambda db: db.exists(c__gt=100), "False"),
    "stream": (lambda db: _stream(db, c__lt=50, order_by="-c"), ["10", "9"]),
    "aggregate": (lambda db: db.aggregate(max=["c"], count=True, c__lt=50),
                  ["{'count': 2, 'max_c': 10}"]),
    "having": (lambda db: db.aggregate(group_by="mark", max="c", having={"max_c__gt": 50}),
               ["{'mark': 0, 'max_c': 100}"]),
    "grouped": (lambda db: db.aggregate(group_by="c", count=True, order_by="-c", limit=1),
                ["{'c': 100, 'count': 1}"]),
}


def _plain(result):
    def one(x):
        if isinstance(x, _Row):
            return str(x.c)
        return str(x["c"]) if isinstance(x, dict) and list(x) == ["c"] else str(x)
    return [one(x) for x in result] if isinstance(result, list) else one(result)


@pytest.mark.parametrize("name", READS)
async def test_a_read_that_is_the_first_use_compares_numbers(old_table, name):
    read, expected = READS[name]
    async with AsyncDB(old_table("x"), "rows", _Row) as db:
        assert _plain(await read(db)) == expected
        assert _plain(await read(db)) == expected


@pytest.mark.parametrize("many", [False, True], ids=["range", "a long in"])
@pytest.mark.parametrize("block", [False, True], ids=["alone", "in another table's block"])
@pytest.mark.parametrize("what", ["delete", "update"])
async def test_a_filtered_write_that_is_the_first_use_takes_the_right_rows(
        old_table, what, block, many):
    """`delete_many(c__lt=50)` of 9, 10 and 100 deleted 10 and 100."""
    path = old_table("x")
    filters = {"c__in": [9, 10, *range(1000, 2500)]} if many else {"c__lt": 50}

    async def write(db, **kwargs):
        if what == "delete":
            return await db.delete_many(**filters, **kwargs)
        return await db.update_many({"mark": 1}, **filters, **kwargs)

    async with AsyncDB(path, "rows", _Row) as db, AsyncDB(path, "other", _Other) as other:
        if block:
            async with other.transaction() as conn:
                assert await write(db, conn=conn) == 2
        else:
            assert await write(db) == 2
    assert _rows(path) == (
        [("100", 0)] if what == "delete" else [("9", 1), ("10", 1), ("100", 0)])


async def test_an_order_by_cast_is_no_bounded_read(old_table):
    """ORDER BY CAST(c) sorts the table: with a LIMIT it ran on the event loop,
    46 ms for 300,000 rows, as if the index gave the order."""
    async with AsyncDB(old_table("x"), "rows", _Row) as db:
        await db.count()
        assert not db._bounded({}, 10, "c")
        assert db._bounded({}, 10, "id") and db._bounded({"c": 9}, None, rows=False)
    async with AsyncDB(old_table("y").with_name("new.db"), "rows", _Row) as new:
        await new.count()
        assert new._bounded({}, 10, "c")
