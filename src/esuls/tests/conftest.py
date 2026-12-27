"""
Shared pytest fixtures for the esuls test suite.

`asyncio_mode = "auto"` (in pyproject.toml) auto-marks `async def test_*`
functions, so no per-function decorators are needed. Function-scoped
event loops match the per-loop registry semantics relied upon by
`test_cross_loop.py` and the cross-loop assertions in `test_db_advanced.py`.
"""
import asyncio
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

import esuls.db_cli as db_cli
from esuls._db import PARTS
from esuls.db_cli import AsyncDB
from esuls.tests._common import TestItem


class _Everywhere(types.ModuleType):
    """`monkeypatch.setattr(db_cli, name, ...)` in each part that has the name:
    the tests need not know where a thing is defined, nor who imports it."""

    def __setattr__(self, name, value):
        parts = [part for part in PARTS if name in vars(part)]
        if not parts:
            super().__setattr__(name, value)
        for part in parts:
            setattr(part, name, value)


db_cli.__class__ = _Everywhere


@pytest.fixture
def temp_db(tmp_path: Path) -> Path:
    """Per-test isolated SQLite path. `tmp_path` is pytest's built-in."""
    return tmp_path / "test.db"


@pytest_asyncio.fixture
async def db(temp_db: Path):
    """An AsyncDB bound to a TestItem schema, closed automatically on teardown."""
    instance = AsyncDB(temp_db, "items", TestItem)
    try:
        yield instance
    finally:
        await instance.close()


@pytest_asyncio.fixture
async def server():
    """A local HTTP server; the clients pooled by request_cli are closed at the end."""
    from esuls.request_cli import close_shared_client
    from esuls.tests._server import Server

    instance = Server()
    instance.url = await instance.listen()
    yield instance
    await close_shared_client()
    instance.close()


@pytest_asyncio.fixture
async def browser(monkeypatch):
    """A fake Chromium. Its pages load with `answers`, one each, a status or an
    exception, and with `headers`; without any, they never do."""
    from esuls.request_cli import close_shared_client

    fake = types.SimpleNamespace(answers=[], headers={}, loaded=[])

    async def new_page():
        page = MagicMock(url="https://example.com", close=AsyncMock(), content=AsyncMock(return_value=""))
        page.context.cookies = AsyncMock(return_value=[])
        answer = fake.answers.pop(0) if fake.answers else None

        async def goto(*_, **__):
            fake.loaded.append(page)
            if answer is None:
                await asyncio.Event().wait()
            if isinstance(answer, Exception):
                raise answer
            return MagicMock(status=answer, headers=fake.headers)

        page.goto = goto
        return page

    driver = MagicMock(stop=AsyncMock())
    driver.chromium.launch = AsyncMock(return_value=MagicMock(new_page=new_page, close=AsyncMock()))
    monkeypatch.setattr("playwright.async_api.async_playwright",
                        lambda: MagicMock(start=AsyncMock(return_value=driver)))
    monkeypatch.setattr("esuls.request_cli._playwright._hide_headless", AsyncMock())
    yield fake
    await close_shared_client()


@pytest.fixture
def comparisons(monkeypatch):
    """Those that httpcore makes, one item each time a request begins or ends: of
    each request that waits with each connection. They stop the event loop."""
    import httpcore

    counts = []
    assign = httpcore.AsyncConnectionPool._assign_requests_to_connections

    def counted(pool):
        counts.append(sum(request.is_queued() for request in pool._requests) * len(pool.connections))
        return assign(pool)

    monkeypatch.setattr(httpcore.AsyncConnectionPool, "_assign_requests_to_connections", counted)
    return counts


@pytest.fixture
def no_disk(monkeypatch):
    """For tests that time esuls: an fsync takes 15 ms on this disk or 250 ms on a
    busy one, and a write waits for it. What a slow disk does has its own tests."""
    monkeypatch.setattr(db_cli, "_fsync_wal", lambda opened, sync_dir: None)
