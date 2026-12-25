"""What the review of the branch that divided `db_cli` found. One test per defect; each
fails on the code before its fix."""
import asyncio
import sqlite3
import time
from dataclasses import dataclass, field

import pytest
import sqlalchemy.exc as sa_exc
from sqlalchemy import text

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel


@dataclass
class _Row(IdModel):
    name: str | None = field(default=None, metadata={"unique": True})
    n: int = 0


@pytest.fixture
async def db(tmp_path):
    d = AsyncDB(tmp_path / "a.db", "rows", _Row)
    await d.count()
    yield d
    await d.close()


# ─── the end of a block ──────────────────────────────────────────────────

@pytest.mark.parametrize("how", ["save", "save_batch", "execute", "run_sync", "nested"])
async def test_a_write_as_the_block_ends_is_refused_and_not_there(tmp_path, monkeypatch, how):
    """By another task of the block, while its COMMIT runs in the thread: told it had
    failed, a batch was in the file all the same, and tried again it was there twice."""
    db = AsyncDB(tmp_path / "a.db", "rows", _Row, synchronous="FULL")
    await db.count()
    real = db_cli._TransactionConn.commit_now

    def commit_now(conn):
        time.sleep(0.02)
        real(conn)
        time.sleep(0.02)
    monkeypatch.setattr(db_cli._TransactionConn, "commit_now", commit_now)
    insert = "INSERT INTO rows (id, name, n) VALUES (:id, :id, 0)"

    async def _write(conn, id):
        if how == "save":
            await db.save(_Row(id=id), conn=conn)
        elif how == "save_batch":
            await db.save_batch([_Row(id=id)], conn=conn)
        elif how == "execute":
            await conn.execute(text(insert), {"id": id})
        elif how == "run_sync":
            await conn.run_sync(lambda c: c.execute(text(insert), {"id": id}))
        else:
            with conn.begin_nested():
                await db.save(_Row(id=id), conn=conn)

    told = {}

    async def _go_on(conn):
        for i in range(200):
            late = conn.done
            try:
                await _write(conn, str(i))
                told[str(i)] = "late" if late else "saved"
            except Exception:
                told[str(i)] = "refused"
                if late:
                    return
            await asyncio.sleep(0.0005)

    async with db.transaction() as conn:
        await conn.execute(text("SELECT 1"))
        others = asyncio.create_task(_go_on(conn))
        await asyncio.sleep(0.005)
    await others
    there = {row.id for row in await db.find()}
    await db.close()
    assert "late" not in told.values()
    assert there == {id for id, what in told.items() if what == "saved"}
