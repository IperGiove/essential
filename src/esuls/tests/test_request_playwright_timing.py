"""
The times of make_request_playwright: the wait after a 429, and when an attempt
that hangs is cut. A fake browser, and no real waits.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from esuls.request_cli import _playwright, _retry, close_shared_client, make_request_playwright


@pytest.fixture
async def browser(monkeypatch):
    """Its pages load with `answers`, one each; without any, they never do."""
    fake = SimpleNamespace(answers=[], loaded=[])

    async def new_page():
        page = MagicMock(url="https://example.com", close=AsyncMock(), content=AsyncMock(return_value=""))
        if fake.answers:
            answer = MagicMock(status=fake.answers.pop(0), headers={})
        else:
            answer = None

        async def goto(*_, **__):
            fake.loaded.append(page)
            if answer is None:
                await asyncio.Event().wait()
            return answer

        page.goto = goto
        return page

    driver = MagicMock(stop=AsyncMock())
    driver.chromium.launch = AsyncMock(return_value=MagicMock(new_page=new_page, close=AsyncMock()))
    monkeypatch.setattr("playwright.async_api.async_playwright",
                        lambda: MagicMock(start=AsyncMock(return_value=driver)))
    monkeypatch.setattr("esuls.request_cli._playwright._hide_headless", AsyncMock())
    yield fake
    await close_shared_client()


async def test_the_wait_grows_after_a_429(browser, monkeypatch):
    waits = []
    monkeypatch.setattr(_retry, "_apply_jitter", lambda delay, _: waits.append(delay) or 0)
    browser.answers = [429, 429, 500, 429, 200]
    response = await make_request_playwright(
        "https://example.com", max_attempt=5, wait_seconds=0, exception_sleep=20)
    assert response.status_code == 200
    assert waits == [20, 40, 20, 120]


async def test_an_attempt_that_hangs_is_cut(browser, monkeypatch):
    """After 2 × (timeout_request + wait_seconds) + 15 seconds, that here are
    made to last a moment; any other time stays as it is."""
    budget = 2 * (7 + 3) + 15
    cuts = []

    def timeout(seconds):
        if seconds != budget:
            return asyncio.timeout(seconds)
        cuts.append(seconds)
        return asyncio.timeout(0.05)

    monkeypatch.setattr(_playwright, "asyncio", SimpleNamespace(**{**vars(asyncio), "timeout": timeout}))
    async with asyncio.timeout(5):
        response = await make_request_playwright(
            "https://example.com", timeout_request=7, wait_seconds=3, max_attempt=2,
            exception_sleep=0, total_timeout=None)
    assert response is None
    assert cuts == [budget, budget] and len(browser.loaded) == 2
    for page in browser.loaded:
        page.close.assert_awaited_once()
