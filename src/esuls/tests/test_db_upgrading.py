"""
"Upgrading" of docs/db.md: what each row says there is now, and that what its last column
says gives the old behaviour does.

What there was before has been seen by running it on the old source: "From 0.36.0" on 0.35.0,
that has the same database; "From 0.34.2" on 0.34.2; the rows of "From 0.34.0" on 0.34.0; those of
"From 0.32" on 0.32.0, and the wait without end of two transactions and the 30 s of
`checkpoint("TRUNCATE")` on 0.28.4 too; those of "From 0.28" on 0.28.4, and the CHECK, the UUID, the
primary key and the rows a block adds on 0.30.0 too.

Rows proved elsewhere:
- a loop of calls that all fail: test_db_steps.py;
- the order of the writes, what a `save` waits for, and what is in the file of one that is
  cancelled: test_db_write_order.py;
- a default that esuls had added, of a `bool` or of a text: test_db_change_default.py;
- the others of "From 0.36.0": test_db_after_0350.py;
- `save` that raises, and `skip_errors=True`: test_db_save_errors.py;
- a `bool`, an `int` and a `float` in a TEXT column: test_db_after_split.py,
  test_a_plain_bool_in_a_text_column_reads_as_it_was_saved and
  test_plain_numbers_in_a_text_column_are_numbers;
- `conn=None` on a table with a column of that name: test_db_after_split.py,
  test_none_for_a_column_named_conn_is_a_filter and
  test_none_for_a_column_named_conn_is_a_value;
- a datetime in a `time`: test_db_after_split.py,
  test_a_time_and_a_datetime_do_not_take_each_other, test_nor_do_they_in_a_filter and
  test_a_row_with_a_datetime_in_a_time_is_put_right_by_its_id;
- `on_conflict` with columns not unique together: test_db_after_split.py,
  test_columns_that_are_not_unique_together_are_no_on_conflict and
  test_on_conflict_takes_what_is_unique;
- `updated_at` with an expression: test_db_after_split.py,
  test_update_fields_always_sets_updated_at;
- `COMMIT` after a `;` or a U+FEFF: test_db_after_split.py,
  test_nothing_hides_the_end_of_a_block and test_the_same_in_a_migration; that the block goes
  on, and `conn.commit()`: test_db_claims.py, test_ending_a_block_early;
- two transactions, each writing to the other's file: test_db_after_split.py,
  test_two_transactions_that_wait_for_each_other_give_up;
- the 10 s of `checkpoint()`: test_db_claims.py, test_the_limits and
  test_a_checkpoint_waits_for_the_reads_so_long;
- a child process: test_db_loops.py,
  test_a_child_refuses_a_file_the_program_has_open_with_sqlite3 and
  test_a_child_refuses_a_file_that_a_read_still_has_open;
- the rows a block adds as it goes through a SELECT: test_db_after_split.py,
  test_the_rows_of_a_statement_are_those_of_when_it_ran.
"""
import asyncio
import contextlib
import enum
import gc
import importlib.metadata
import re
import sqlite3
import uuid
from dataclasses import field, make_dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import NewType
from unittest import mock

import pytest
import sqlalchemy.exc as sa_exc
from loguru import logger
from sqlalchemy import text

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel, TimestampedModel


@pytest.fixture
def path(tmp_path) -> Path:
    return tmp_path / "a.db"


def _class(*fields, base=IdModel, **names):
    return make_dataclass("Row", fields, bases=(base,), namespace=names)


def _run(path, script):
    with contextlib.closing(sqlite3.connect(path)) as other:
        other.executescript(script)


def _column(path, name):
    with contextlib.closing(sqlite3.connect(path)) as other:
        return [value for value, in other.execute(f"SELECT {name} FROM t ORDER BY id")]


async def _all(path, Row, name, **options):
    async with AsyncDB(path, "t", Row, **options) as db:
        return [getattr(row, name) for row in await db.find(order_by="id")]


# ─── From 0.34.2 ─────────────────────────────────────────────────────────

async def test_where_save_gave_false(path, caplog):
    Row = _class(("email", str, field(default="", metadata={"unique": True})), ("n", int, 0))
    old, twice = Row("1", "a", 1), Row("2", "a", 2)
    async with AsyncDB(path, "t", Row) as db:
        await db.save(old)
        # A loop that goes on, and a gather.
        assert await db.save_each([Row("3", "b"), twice, Row("4", "c")]) == 2
        with pytest.raises(sa_exc.IntegrityError):
            await asyncio.gather(db.save(Row("5", "d")), db.save(twice))
        # A duplicate.
        assert await db.save(twice, skip_errors=True) is False
        assert await db.find(email="a") == [old]
        assert await db.save(twice, on_conflict="email")
        assert await db.find(email="a") == [Row("1", "a", 2)]
        # A task that nobody awaits.
        task = asyncio.create_task(db.save(twice), name="nobody awaits it")
        await asyncio.wait([task])
        del task
        gc.collect()
    said, = [record for record in caplog.records if "nobody awaits it" in record.message]
    assert said.name == "asyncio" and said.message.startswith("Task exception was never retrieved")
    assert isinstance(said.exc_info[1], sa_exc.IntegrityError)


async def test_skip_errors_none_is_as_false(path):
    Row = _class(("n", int, 0), __table_constraints__=["CHECK (n < 10)"])

    async def _mine(item, skip_errors=None):
        return await db.save(item, skip_errors)
    async with AsyncDB(path, "t", Row) as db:
        for call in (db.save(Row("1", 10), skip_errors=None), db.save(Row("1", 10), None), _mine(Row("1", 10))):
            with pytest.raises(sa_exc.IntegrityError):
                await call
        assert await _mine(Row("1", 10), True) is False


@pytest.mark.parametrize("how, skip_errors, saved", [
    ("TaskGroup", False, []), ("TaskGroup", True, ["1", "2"]),
    ("gather", False, []), ("gather", True, ["1", "2"]),
    ("gather, and goes on", False, ["1", "2"]),
])
def test_tasks_that_work_together(path, how, skip_errors, saved):
    """Three that fetch and save, the first a bad row: 0.34.2 saved the other two."""
    Row = _class(("n", int, 0), __table_constraints__=["CHECK (n < 10)"])

    async def _main():
        fetched = asyncio.Event()

        async def _fetch_and_save(row):
            if row.n != 10:
                await fetched.wait()
            return await db.save(row, skip_errors=skip_errors)
        db = AsyncDB(path, "t", Row)
        await db.count()
        rows = Row("bad", 10), Row("1", 1), Row("2", 1)
        asyncio.get_running_loop().call_later(0.2, fetched.set)
        if how == "TaskGroup":
            async with asyncio.TaskGroup() as group:
                for row in rows:
                    group.create_task(_fetch_and_save(row))
            return
        tasks = [asyncio.create_task(_fetch_and_save(row)) for row in rows]
        try:
            await asyncio.gather(*tasks)
        except sa_exc.IntegrityError:
            if how == "gather":
                raise
            assert await asyncio.gather(*tasks[1:]) == [True, True]

    if skip_errors or how == "gather, and goes on":
        asyncio.run(_main())
    else:
        with pytest.raises((sa_exc.IntegrityError, ExceptionGroup)) as info:
            asyncio.run(_main())
        errors = getattr(info.value, "exceptions", [info.value])
        assert [type(error) for error in errors] == [sa_exc.IntegrityError]
    with contextlib.closing(sqlite3.connect(path)) as other:
        assert [id for id, in other.execute("SELECT id FROM t ORDER BY id")] == saved


@pytest.mark.parametrize("skip_errors", [False, True])
async def test_an_error_that_nobody_looks_at(path, caplog, skip_errors):
    Row = _class(("n", int, 0), __table_constraints__=["CHECK (n < 10)"])

    async def _caught():
        with contextlib.suppress(Exception):
            await save()

    async def _return_exceptions():
        results = await asyncio.gather(save(), return_exceptions=True)
        assert all(results) is not skip_errors and (False in results) is skip_errors

    async def _from_a_thread():
        loop = asyncio.get_running_loop()
        future = await asyncio.to_thread(asyncio.run_coroutine_threadsafe, save(), loop)
        while not future.done():
            await asyncio.sleep(0.001)

    async def _after_the_first():
        tasks = [asyncio.create_task(save()) for _ in range(3)]
        with contextlib.suppress(sa_exc.IntegrityError):
            await asyncio.gather(*tasks)
        await asyncio.wait(tasks)
    lines = []
    sink = logger.add(lambda m: lines.append(m.record["message"]), level="WARNING")
    try:
        async with AsyncDB(path, "t", Row) as db:
            await db.count()

            def save():
                return db.save(Row("1", 10), skip_errors=skip_errors)
            for call, errors in (_caught, 1), (_return_exceptions, 1), (_from_a_thread, 1), (_after_the_first, 3):
                lines.clear()
                await call()
                gc.collect()
                await asyncio.sleep(0)
                assert len(lines) == (errors if skip_errors else 0), call
                assert all("CHECK constraint failed" in line for line in lines)
    finally:
        logger.remove(sink)
    assert [record.message for record in caplog.records if record.name == "asyncio"] == []


# ─── From 0.34.0 ─────────────────────────────────────────────────────────

async def test_a_number_in_a_text_column(path):
    _run(path, """CREATE TABLE t (id TEXT NOT NULL PRIMARY KEY, n TEXT);
                  INSERT INTO t VALUES ('1', '10'), ('2', '9');""")
    assert await _all(path, _class(("n", int, 0)), "n") == [10, 9]
    assert await _all(path, _class(("n", str, "")), "n") == ["10", "9"]


# ─── From 0.32 ───────────────────────────────────────────────────────────

async def test_execute_lets_no_other_task_run(path):
    ran = []

    async def _other():
        ran.append(1)
    async with AsyncDB(path, "t", _class(("n", int, 0))) as db:
        await db.count()
        async with db.transaction() as conn:
            other = asyncio.create_task(_other())
            await conn.execute(text("SELECT count(*) FROM t WHERE n > 0"))
            assert ran == []
            await other


async def test_where_the_log_lines_come_from(path):
    Row = _class(("n", int, field(default=0, metadata={"unique": True})))
    lines = {"esuls.db_cli": [], "esuls": []}
    sinks = [logger.add(kept.append, filter=name, level="WARNING") for name, kept in lines.items()]
    async with AsyncDB(path, "t", Row) as db:
        await db.save(Row("1", 1))
        assert await db.save(Row("2", 1), skip_errors=True) is False
    for sink in sinks:
        logger.remove(sink)
    assert lines["esuls.db_cli"] == [] and len(lines["esuls"]) == 1


async def test_where_a_name_is_patched(path):
    Row, then = _class(("n", int, 0), base=TimestampedModel), datetime(2000, 1, 1, tzinfo=UTC)
    async with AsyncDB(path, "t", Row) as db:
        # In its `__dict__`: conftest.py makes an attribute set there reach the parts.
        with mock.patch.dict(vars(db_cli), utcnow=lambda: then):
            await db.save(Row(id="1"))
        assert (await db.get_by_id("1")).updated_at > then
        with mock.patch("esuls._db.writing.utcnow", lambda: then):
            await db.save(Row(id="1"))
        assert (await db.get_by_id("1")).updated_at == then


def test_the_names_of_an_import_star():
    names: dict = {}
    exec("from esuls.db_cli import *", names)
    assert names.keys() - {"__builtins__"} == set(db_cli.__all__) and len(db_cli.__all__) == 10


def test_what_is_installed_with_esuls():
    always = [name for name in importlib.metadata.requires("esuls") if "extra ==" not in name]
    assert {re.match(r"[\w-]+(\[.*\])?", name)[0] for name in always} == {"sqlalchemy", "loguru"}


# ─── From 0.28 ───────────────────────────────────────────────────────────

Money = NewType("Money", Decimal)


async def test_an_alias_is_stored_as_its_type(path, monkeypatch):
    """In a table made by 0.28, where the values are JSON. They are rewritten in a
    transaction that writes, which the others wait for."""
    ran, real = [], db_cli._register_decimal_sql

    def _traced(dbapi):
        real(dbapi)
        dbapi.set_trace_callback(ran.append)
    monkeypatch.setattr(db_cli, "_register_decimal_sql", _traced)
    _run(path, """CREATE TABLE t (id TEXT NOT NULL PRIMARY KEY, price TEXT);
                  INSERT INTO t VALUES ('1', '"9.50"'), ('2', '"10"');""")
    Row = _class(("price", Money, Money(Decimal(0))))
    async with AsyncDB(path, "t", Row) as db:
        assert [row.id for row in await db.find(order_by="price")] == ["1", "2"]
        assert await db.aggregate(sum="price") == [{"sum_price": Decimal("19.50")}]
        words = [sql.split()[0] for sql in ran]
        begin, update = words.index("BEGIN"), words.index("UPDATE")
        assert ran[begin] == "BEGIN IMMEDIATE" and begin < update < words.index("COMMIT")
        await db.save(Row("3", Money(Decimal("1.50"))))
    assert _column(path, "price") == ["9.50", "10", "1.50"]
    with contextlib.closing(sqlite3.connect(path)) as other:
        assert other.execute("SELECT 1 FROM sqlite_master WHERE name = '_esuls_old_json'").fetchone()


async def test_a_bool_in_a_text_column_does_not_go_back(path):
    _run(path, "CREATE TABLE t (id TEXT NOT NULL PRIMARY KEY, flag TEXT);"
               "INSERT INTO t VALUES ('1', 'true'), ('2', 'false');")
    flag, words = _class(("flag", bool, False)), _class(("flag", str, ""))
    assert await _all(path, flag, "flag") == [True, False]
    assert await _all(path, words, "flag") == ["1", "0"]


async def test_an_enum_of_ints_is_compared_as_numbers(path):
    Level = enum.Enum("Level", {"LOW": 2, "HIGH": 10})
    Row = _class(("level", Level, Level.LOW))
    async with AsyncDB(path, "t", Row) as db:
        await db.save_batch([Row("1", Level.HIGH), Row("2", Level.LOW)])
        assert [row.id for row in await db.find(order_by="level")] == ["2", "1"]


async def test_a_tuple_comes_back_as_its_annotation_says(path):
    value = Decimal("1.5"), date(2026, 1, 1)
    typed, bare = _class(("v", tuple[Decimal, date], ())), _class(("v", tuple, ()))
    async with AsyncDB(path, "t", typed) as db:
        await db.save(typed("1", value))
    assert await _all(path, typed, "v") == [list(value)]
    assert await _all(path, bare, "v") == [["1.5", "2026-01-01"]]


async def test_a_check_added_to_the_class(path, tmp_path):
    """With a SQLite that cannot: test_db_claims.py, test_a_new_check."""
    plain = _class(("n", int, 0))
    checked = _class(("n", int, 0), __table_constraints__=["CHECK (n > 0)"])
    ignored = sqlite3.sqlite_version_info < (3, 53)
    for file, Row, saved in ((path, checked, ignored), (tmp_path / "b.db", plain, True)):
        await _all(file, plain, "n")
        async with AsyncDB(file, "t", Row) as db:
            assert await db.save(Row("1", 0), skip_errors=True) is saved


async def test_text_that_is_not_a_uuid(path):
    strict, free = _class(("key", uuid.UUID, None)), _class(("key", str, None))
    async with AsyncDB(path, "t", strict) as db:
        with pytest.raises(ValueError):
            await db.save(strict("1", "abc"))
    async with AsyncDB(path, "t", free) as db:
        assert await db.save(free("1", "abc"))
    assert await _all(path, free, "key") == ["abc"]


async def test_strict_schema_and_a_missing_primary_key(path):
    _run(path, "CREATE TABLE t (id TEXT NOT NULL, n INTEGER)")
    Row = _class(("n", int, 0))
    with pytest.raises(RuntimeError, match="strict_schema"):
        await _all(path, Row, "n", strict_schema=True)
    assert await _all(path, Row, "n") == []
