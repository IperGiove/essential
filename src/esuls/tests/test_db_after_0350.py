"""Four cases in which 0.35.0 was wrong, or silent, and its caller did not notice. Each test
fails on the code before its fix."""
import contextlib
import gc
import sqlite3
import weakref
from dataclasses import dataclass, field, make_dataclass

import pytest

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel


@pytest.fixture
def path(tmp_path):
    return tmp_path / "a.db"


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


async def test_a_class_made_for_one_use_is_let_go(path):
    """The file keeps a `Table` for each class, but not the class."""
    async with AsyncDB(path, "t", _Name) as db:
        await db.save(_Name("1"))
        made = []
        for _ in range(3):
            cls = make_dataclass("Once", [("n", int, 0)], bases=(IdModel,))
            made.append(weakref.ref(cls))
            assert await AsyncDB(path, "t", cls).count() == 1
        del cls
        await AsyncDB(path, "t", _Name).count()
        gc.collect()
        assert [ref() for ref in made] == [None] * 3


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
