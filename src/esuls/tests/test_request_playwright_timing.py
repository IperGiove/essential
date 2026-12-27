"""
When an attempt of make_request_playwright that hangs is cut. A fake browser, and
no real waits.
"""
import asyncio
from types import SimpleNamespace

from esuls.request_cli import _playwright, make_request_playwright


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
