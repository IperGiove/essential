"""
The browser that all the make_request_playwright share: when an attempt hangs,
only what hangs is closed. The browser is a fake: with a real one an attempt is
given up after 15 s at least.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from esuls.request_cli import _playwright, close_shared_client, make_request_playwright
from esuls.request_cli._state import _req_loop_state

forever = asyncio.Event  # its wait() never ends


async def hang():
    """What the end of the time for an attempt does to the page it finds stuck."""
    raise TimeoutError


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.001)


class Browser:
    """Its pages load, but for the first ones, that do as `loads` says. Once
    `wedged` it does nothing it is asked, and closes only after a while."""

    def __init__(self) -> None:
        self.loads: list = []
        self.pages: list[MagicMock] = []
        self.wedged = False
        self.closed = False

    def is_connected(self) -> bool:
        return not self.closed

    async def _obey(self) -> None:
        await asyncio.sleep(0)
        if self.wedged:
            await forever().wait()

    async def new_page(self):
        await self._obey()
        page = MagicMock(url="https://example.com", content=AsyncMock(return_value="<html></html>"))

        async def goto(*_, **__):
            if self.loads:
                await self.loads.pop(0)()
            return MagicMock(status=200, headers={})

        page.goto = goto
        page.close = AsyncMock(side_effect=self._obey)
        self.pages.append(page)
        return page

    async def wedge(self) -> None:
        """A page that takes the whole browser with it."""
        self.wedged = True
        await forever().wait()

    async def close(self) -> None:
        if self.wedged:
            await asyncio.sleep(0.1)
        self.closed = True


@pytest.fixture
def driver():
    return MagicMock(stop=AsyncMock())


@pytest_asyncio.fixture
async def browsers(monkeypatch, driver):
    """The browsers launched so far. The first is there already."""
    launched = []

    async def launch(**_):
        launched.append(Browser())
        return launched[-1]

    driver.chromium.launch = launch
    monkeypatch.setattr(_playwright, "_ANSWER_SECONDS", 0.05)
    monkeypatch.setattr(_playwright, "_CLOSE_SECONDS", 0.3)
    with (patch("playwright.async_api.async_playwright", lambda: MagicMock(start=AsyncMock(return_value=driver))),
          patch("esuls.request_cli._playwright._hide_headless", AsyncMock())):
        await _playwright._get_playwright_browser(_req_loop_state())
        yield launched
        async with asyncio.timeout(5):
            await close_shared_client()


async def ask(max_attempt=2, **kwargs):
    async with asyncio.timeout(5):
        response = await make_request_playwright(
            "https://example.com", max_attempt=max_attempt, wait_seconds=0, exception_sleep=0, jitter=0, **kwargs)
    return response and response.status_code


async def end_of_the_time(browser):
    assert await ask(total_timeout=0.03) is None


async def cancelled(browser):
    call = asyncio.create_task(ask())
    await until(lambda: browser.wedged or not browser.loads)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call


who_ends = pytest.mark.parametrize("end", [end_of_the_time, cancelled])


async def test_a_page_that_hangs_is_closed_and_the_browser_stays(browsers):
    [browser] = browsers
    finish = asyncio.Event()
    browser.loads = [finish.wait, hang]
    other = asyncio.create_task(ask(max_attempt=1))
    await until(lambda: browser.pages)
    assert await ask() == 200
    assert browsers == [browser] and not browser.closed
    browser.pages[1].close.assert_awaited_once()
    browser.pages[0].close.assert_not_awaited()
    finish.set()
    assert await other == 200


async def test_a_browser_that_hangs_is_replaced(browsers):
    async def wedge():
        browsers[0].wedged = True
        await hang()

    browsers[0].loads = [wedge]
    assert await ask() == 200
    await until(lambda: [b.closed for b in browsers] == [True, False])


async def test_a_late_timeout_spares_the_browser_that_replaced_it(browsers):
    [first] = browsers
    replaced = asyncio.Event()

    async def wedge():
        first.wedged = True
        await hang()

    async def hang_longer():
        await replaced.wait()
        await hang()

    first.loads = [hang_longer, wedge]
    late = asyncio.create_task(ask(max_attempt=1))
    await until(lambda: first.pages)
    assert await ask() == 200
    replaced.set()
    assert await late is None
    await until(lambda: [b.closed for b in browsers] == [True, False])


async def test_a_browser_that_opens_no_page_is_replaced(browsers):
    browsers[0].new_page = hang
    assert await ask() == 200
    await until(lambda: [b.closed for b in browsers] == [True, False])


async def test_a_page_is_told_who_it_is_before_it_opens_anything(browsers):
    """Every one, of each attempt. What it says then: test_request_headless.py."""
    done = []

    async def hide(page):
        done.append("told")

    async def opens():
        done.append("opens")

    async def fails():
        done.append("opens")
        raise OSError

    browsers[0].loads = [fails, opens, opens]
    with patch.object(_playwright, "_hide_headless", hide):
        assert [await ask(), await ask()] == [200, 200]
    assert done == ["told", "opens"] * 3


async def test_a_launch_that_hangs_is_tried_again(browsers):
    with patch("esuls.request_cli._playwright._get_playwright_browser",
               AsyncMock(side_effect=[TimeoutError(), browsers[0]])):
        assert await ask() == 200
    assert not browsers[0].closed


@who_ends
async def test_a_call_that_ends_closes_its_page_and_the_browser_stays(browsers, end):
    [browser] = browsers
    browser.loads = [forever().wait]
    await end(browser)
    await until(lambda: browser.pages[0].close.await_count)
    assert await ask() == 200
    assert browsers == [browser] and not browser.closed


@who_ends
async def test_a_call_that_ends_does_not_leave_a_browser_that_hangs(browsers, driver, end):
    """Who ended the call does not wait for the browser to be judged; the next
    one does, and it does not get the one that hangs."""
    [wedged] = browsers
    wedged.loads = [wedged.wedge]
    await end(wedged)
    assert browsers == [wedged] and not wedged.closed
    assert await ask(max_attempt=1) == 200
    assert len(browsers) == 2
    await until(lambda: wedged.closed and driver.stop.await_count == 1)


async def test_many_calls_that_end_together_share_the_check(browsers):
    [browser] = browsers
    browser.loads = [forever().wait] * 20
    assert await asyncio.gather(*[ask(total_timeout=0.05) for _ in range(20)]) == [None] * 20
    await until(lambda: all(page.close.await_count for page in browser.pages))
    browser.loads.clear()  # a slow machine: some calls did not get to load theirs
    assert await ask() == 200
    assert len(browser.pages) < 20 + 10  # one each would be 41


async def test_a_page_that_does_not_close_gives_away_the_browser(browsers):
    """The call has its answer; the next one must not find out the hard way."""
    [browser] = browsers

    async def wedge_after():
        browser.wedged = True

    browser.loads = [wedge_after]
    assert await ask(max_attempt=1) == 200
    assert await ask(max_attempt=1) == 200
    assert len(browsers) == 2


@pytest.mark.parametrize("max_attempt", [1, 3])
@pytest.mark.parametrize("closes", [True, False], ids=["closing", "end of the time"])
async def test_a_page_that_was_read_is_not_lost(browsers, max_attempt, closes):
    """The end of the time, or a closing, comes when only the tab is left to close."""
    [browser] = browsers
    closing, finish = asyncio.Event(), asyncio.Event()

    async def load():
        browser.pages[-1].close = AsyncMock(side_effect=close)

    async def close():
        closing.set()
        await finish.wait()

    browser.loads = [load]
    call = asyncio.create_task(ask(max_attempt, total_timeout=300 if closes else 0.1))
    await closing.wait()
    if closes:
        end = asyncio.create_task(close_shared_client())
    async with asyncio.timeout(1):
        assert await call == 200
    assert sum(len(b.pages) for b in browsers) == 1
    finish.set()
    if closes:
        await end
        assert browser.closed


async def test_a_page_opened_after_the_end_of_the_call_is_closed(browsers):
    [browser] = browsers
    open_page, started = browser.new_page, asyncio.Event()

    async def slow_new_page():
        started.set()
        await asyncio.sleep(0.02)
        return await open_page()

    browser.new_page = slow_new_page
    call = asyncio.create_task(ask())
    await started.wait()
    call.cancel()
    await until(lambda: len(browser.pages) == 2 and all(page.close.await_count for page in browser.pages))
    assert not browser.closed


async def test_the_driver_is_stopped_even_if_the_time_ends_meanwhile(browsers, driver):
    """The time ends while the browser that hangs is being closed."""
    [wedged] = browsers

    async def wedge():
        wedged.wedged = True
        await hang()

    wedged.loads = [wedge]
    assert await ask(max_attempt=1, total_timeout=0.1) is None
    await until(lambda: wedged.closed and driver.stop.await_count == 1)


async def test_the_time_that_ends_during_the_launch_does_not_lose_the_driver(browsers, driver):
    await close_shared_client()
    driver.stop.reset_mock()
    starts = []

    async def slow_start():
        starts.append(1)
        await asyncio.sleep(0.05)
        return driver

    with patch("playwright.async_api.async_playwright", lambda: MagicMock(start=slow_start)):
        assert await ask(total_timeout=0.02) is None
        assert await ask() == 200
        await close_shared_client()
    assert len(starts) == driver.stop.await_count == 1


@who_ends
async def test_closing_leaves_nothing_running(browsers, driver, end):
    [wedged] = browsers
    wedged.loads = [wedged.wedge]
    await end(wedged)
    await close_shared_client()
    assert wedged.closed and driver.stop.await_count == 1
    assert asyncio.all_tasks() == {asyncio.current_task()}


async def test_closing_a_browser_that_hangs_ends(browsers, driver):
    browsers[0].close = forever().wait
    async with asyncio.timeout(2):
        await close_shared_client()
    driver.stop.assert_awaited_once()


@pytest.mark.parametrize("hangs", [True, False], ids=["hangs", "fails"])
async def test_calls_that_give_up_leave_no_launch_behind(browsers, driver, hangs):
    """They all wait for the same launch, and closing does not wait for it."""
    await close_shared_client()
    driver.stop.reset_mock()
    launches = []

    async def launch(**_):
        launches.append(1)
        await (forever().wait() if hangs else asyncio.sleep(0.2))
        raise OSError("launch failed")

    driver.chromium.launch = launch
    assert await asyncio.gather(*[ask(total_timeout=0.03) for _ in range(5)]) == [None] * 5
    async with asyncio.timeout(0.15):
        await close_shared_client()
    assert len(launches) == driver.stop.await_count == 1
    assert asyncio.all_tasks() == {asyncio.current_task()}


async def test_a_launch_that_fails_fails_for_all_who_wait(browsers, driver):
    """Each attempt of theirs is one launch, not one each."""
    await close_shared_client()
    driver.stop.reset_mock()
    launches = []

    async def launch(**_):
        launches.append(1)
        await asyncio.sleep(0.01)
        raise OSError("launch failed")

    driver.chromium.launch = launch
    assert await asyncio.gather(*[ask(max_attempt=2) for _ in range(5)]) == [None] * 5
    assert len(launches) == driver.stop.await_count == 2


async def test_a_browser_that_is_dead_when_the_launch_ends(browsers, driver):
    """It is an attempt that failed, for all who wait for it."""
    await close_shared_client()
    launches = []

    async def launch(**_):
        await asyncio.sleep(0)
        launches.append(Browser())
        launches[-1].closed = True
        return launches[-1]

    driver.chromium.launch = launch
    assert await asyncio.gather(*[ask(max_attempt=2, total_timeout=1) for _ in range(5)]) == [None] * 5
    assert len(launches) == 2


async def test_a_call_that_waits_for_the_launch_when_everything_is_closed(browsers, driver):
    """That launch is over; the next attempt has another."""
    await close_shared_client()
    launch, launching = driver.chromium.launch, asyncio.Event()

    async def stuck(**_):
        driver.chromium.launch = launch
        launching.set()
        await forever().wait()

    driver.chromium.launch = stuck
    call = asyncio.create_task(ask())
    await launching.wait()
    async with asyncio.timeout(1):
        await close_shared_client()
        assert await call == 200


async def test_a_closing_cut_short_still_stops_the_driver(browsers, driver):
    """The caller has a time limit, shorter than that of a browser that hangs."""
    browsers[0].close = forever().wait
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await close_shared_client()
    await until(lambda: driver.stop.await_count == 1)
