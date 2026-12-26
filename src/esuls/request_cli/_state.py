"""Resources bound to an event loop (clients, sessions, browser), and their closing."""
from __future__ import annotations

from collections.abc import Awaitable, Coroutine, Iterable
from http.cookiejar import Cookie, CookieJar
import asyncio
import threading
import weakref

from loguru import logger

# Seconds a browser, a page or a driver has to close: one that hangs never does.
_CLOSE_SECONDS = 5


# ─── per-loop registry ────────────────────────────────────────────────────
#
# httpx.AsyncClient, curl_cffi.AsyncSession, and Playwright browsers are all
# bound to the event loop they were created in: reuse from another loop
# fails (asyncio.Lock raises 'bound to a different event loop'; httpx
# schedules futures on the dead loop and hangs/raises). Storing every
# loop-bound resource in a per-loop dict (keyed by the loop in a
# WeakKeyDictionary) lets a process safely call `asyncio.run()` more than
# once and lets each loop have its own pool.

_req_state_by_loop: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict]" = weakref.WeakKeyDictionary()
_req_state_guard = threading.Lock()


class _AsciiCookieJar(CookieJar):
    """For httpx, that raises an error when it has to send back any other cookie."""

    def set_cookie(self, cookie: Cookie) -> None:
        if f"{cookie.name}{cookie.value}".isascii():
            super().set_cookie(cookie)


def _req_loop_state() -> dict:
    """Return per-loop state: client pool, cffi sessions, playwright."""
    loop = asyncio.get_running_loop()
    with _req_state_guard:
        state = _req_state_by_loop.get(loop)
        if state is None:
            state = {
                "domain_clients": {},                 # cache_key -> _httpx._PooledClient
                # What `keep_cookies=True` keeps, by verify_ssl: a cookie that
                # came over an unverified connection is not sent on the others.
                "cookies": {True: _AsciiCookieJar(), False: _AsciiCookieJar()},
                "cffi_sessions": {True: None, False: None},
                "cffi_cookies": {},                   # verify_ssl -> curl_cffi Cookies
                "playwright_lock": asyncio.Lock(),
                "playwright_browser": None,
                "playwright_instance": None,
                "playwright_answered": 0.0,           # when the last good check began
                "background": set(),                  # the tasks of `_in_background`
            }
            _req_state_by_loop[loop] = state
        return state


def _in_background(work: Coroutine | asyncio.Task) -> asyncio.Task:
    """Run what has to be finished even if the caller leaves: is cancelled, or
    out of time. To wait for it, `asyncio.wait`: `await` would cancel it with
    the caller. `close_shared_client` does not leave it running.
    """
    tasks = _req_loop_state()["background"]
    task = asyncio.ensure_future(work)
    tasks.add(task)

    def ended(_) -> None:
        tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.debug(f"failed in the background: {task.exception()!r}")

    task.add_done_callback(ended)
    return task


async def _close_all(closings: Iterable[Awaitable[None]]) -> None:
    """Close them together: one that fails does not leave the others open.

    What is closed must be out of the state already: a call that starts during
    an await would use it, or put there something that nobody closes.
    """
    for error in await asyncio.gather(*closings, return_exceptions=True):
        if error is not None:
            logger.debug(f"closing failed (ignored): {error!r}")


async def _close_browser(browser, instance) -> None:
    """Close a browser, then stop its driver even if the browser hangs."""
    for close in (browser and browser.close, instance and instance.stop):
        if close:
            try:
                async with asyncio.timeout(_CLOSE_SECONDS):
                    await close()
            except Exception as e:
                logger.debug(f"closing the browser failed (ignored): {e!r}")


def _take_browser() -> tuple:
    """Empty the slot of the browser, so that the next call launches another:
    what was there, for `_close_browser`. To be called under the lock."""
    state = _req_loop_state()
    taken = state["playwright_browser"], state["playwright_instance"]
    state["playwright_browser"] = state["playwright_instance"] = None
    return taken


async def close_shared_client() -> None:
    """Close all per-loop resources (HTTP clients, cffi sessions, playwright browser)
    bound to the *current* event loop, and forget the cookies kept with
    `keep_cookies=True`. Resources owned by other loops (if any) are
    untouched and will be GC'd with the loop they belong to.
    """
    state = _req_loop_state()
    closings = [pooled.client.aclose() for pooled in state["domain_clients"].values()]
    closings += [session.close() for session in state["cffi_sessions"].values() if session is not None]
    state["domain_clients"].clear()
    state["cffi_sessions"].update({True: None, False: None})
    state["cffi_cookies"].clear()
    for jar in state["cookies"].values():
        jar.clear()
    await _close_all(closings)
    # The lock waits for a launch or a check in progress to end. After that the
    # slot is empty, and no task of that browser can start another.
    async with state["playwright_lock"]:
        browser_and_driver = _take_browser()
    await _close_browser(*browser_and_driver)
    if state["background"]:
        await asyncio.wait(state["background"])
