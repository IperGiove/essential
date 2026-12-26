"""
The browser that all the make_request_playwright share: when an attempt hangs,
only what hangs is closed. The browser is a fake: with a real one an attempt is
given up after 15 s at least.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest_asyncio

from esuls.request_cli import _playwright, close_shared_client, make_request_playwright


async def hang():
    """What the end of the time for an attempt does to the page it finds stuck."""
    raise TimeoutError


class Browser:
    """Its pages load, but for the first ones, that do as `loads` says."""

    def __init__(self) -> None:
        self.loads: list = []
        self.pages: list[MagicMock] = []
        self.wedged = False
        self.closed = False

    def is_connected(self) -> bool:
        return not self.closed

    async def new_context(self):
        if self.wedged:
            await asyncio.sleep(3600)
        return MagicMock(close=AsyncMock())

    async def new_page(self):
        page = MagicMock(url="https://example.com", close=AsyncMock(), content=AsyncMock(return_value="<html></html>"))

        async def goto(*_, **__):
            if self.loads:
                await self.loads.pop(0)()
            return MagicMock(status=200, headers={})

        page.goto = goto
        self.pages.append(page)
        return page

    async def close(self) -> None:
        self.closed = True


@pytest_asyncio.fixture
async def browsers(monkeypatch):
    """The browsers launched so far. The first is there already."""
    launched = []

    async def launch(**_):
        launched.append(Browser())
        return launched[-1]

    driver = MagicMock(stop=AsyncMock())
    driver.chromium.launch = launch
    monkeypatch.setattr(_playwright, "_ANSWER_SECONDS", 0.05, raising=False)
    with (patch("playwright.async_api.async_playwright", lambda: MagicMock(start=AsyncMock(return_value=driver))),
          patch("playwright_stealth.stealth_async", AsyncMock())):
        await _playwright._get_playwright_browser()
        yield launched
        await close_shared_client()


async def ask(max_attempt=2, **kwargs):
    response = await make_request_playwright(
        "https://example.com", max_attempt=max_attempt, wait_seconds=0, exception_sleep=0, jitter=0, **kwargs)
    return response and response.status_code


async def test_a_page_that_hangs_is_closed_and_the_browser_stays(browsers):
    [browser] = browsers
    finish = asyncio.Event()
    browser.loads = [finish.wait, hang]
    other = asyncio.create_task(ask(max_attempt=1))
    while not browser.pages:
        await asyncio.sleep(0)
    assert await ask() == 200
    assert browsers == [browser] and not browser.closed
    browser.pages[1].close.assert_awaited_once()
    browser.pages[0].close.assert_not_awaited()
    finish.set()
    assert await other == 200


async def test_a_browser_that_hangs_is_replaced(browsers):
    browsers[0].wedged = True
    browsers[0].loads = [hang]
    assert await ask() == 200
    assert [b.closed for b in browsers] == [True, False]


async def test_a_late_timeout_spares_the_browser_that_replaced_it(browsers):
    [wedged] = browsers
    replaced = asyncio.Event()

    async def hang_longer():
        await replaced.wait()
        await hang()

    wedged.wedged = True
    wedged.loads = [hang_longer, hang]
    late = asyncio.create_task(ask(max_attempt=1))
    while not wedged.pages:
        await asyncio.sleep(0)
    assert await ask() == 200
    replaced.set()
    assert await late is None
    assert [b.closed for b in browsers] == [True, False]


async def test_a_browser_that_opens_no_page_is_replaced(browsers):
    browsers[0].new_page = hang
    assert await ask() == 200
    assert [b.closed for b in browsers] == [True, False]


async def test_a_launch_that_hangs_is_tried_again(browsers):
    with patch("esuls.request_cli._playwright._get_playwright_browser",
               AsyncMock(side_effect=[TimeoutError(), browsers[0]])):
        assert await ask() == 200
    assert not browsers[0].closed


async def test_the_end_of_the_call_is_not_a_browser_that_hangs(browsers):
    """`total_timeout` closes the page and does not judge the browser, even one
    that would not answer: the time is that of the caller."""
    [browser] = browsers
    browser.wedged = True
    browser.loads = [asyncio.Event().wait]
    async with asyncio.timeout(5):
        assert await ask(total_timeout=0.05) is None
    browser.pages[0].close.assert_awaited_once()
    assert browsers == [browser] and not browser.closed
