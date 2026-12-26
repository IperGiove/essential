"""Resources bound to an event loop (clients, sessions, browser), and their closing."""
from __future__ import annotations

from http.cookiejar import CookieJar
import asyncio
import threading
import weakref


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


def _req_loop_state() -> dict:
    """Return per-loop state: client lock+pool, cffi sessions, playwright."""
    loop = asyncio.get_running_loop()
    with _req_state_guard:
        state = _req_state_by_loop.get(loop)
        if state is None:
            state = {
                "client_lock": asyncio.Lock(),
                "domain_clients": {},                 # cache_key -> _httpx._PooledClient
                # What `keep_cookies=True` keeps, by verify_ssl: a cookie that
                # came over an unverified connection is not sent on the others.
                "cookies": {True: CookieJar(), False: CookieJar()},
                "cffi_lock": asyncio.Lock(),
                "cffi_sessions": {True: None, False: None},
                "cffi_cookies": {},                   # verify_ssl -> curl_cffi Cookies
                "playwright_lock": asyncio.Lock(),
                "playwright_browser": None,
                "playwright_instance": None,
            }
            _req_state_by_loop[loop] = state
        return state


async def close_shared_client() -> None:
    """Close all per-loop resources (HTTP clients, cffi sessions, playwright browser)
    bound to the *current* event loop, and forget the cookies kept with
    `keep_cookies=True`. Resources owned by other loops (if any) are
    untouched and will be GC'd with the loop they belong to.
    """
    state = _req_loop_state()
    async with state["client_lock"]:
        for pooled in list(state["domain_clients"].values()):
            if not pooled.client.is_closed:
                await pooled.client.aclose()
        state["domain_clients"].clear()
        for jar in state["cookies"].values():
            jar.clear()
    async with state["cffi_lock"]:
        for verify_flag, session in list(state["cffi_sessions"].items()):
            if session is not None:
                await session.close()
                state["cffi_sessions"][verify_flag] = None
        state["cffi_cookies"].clear()
    async with state["playwright_lock"]:
        if state["playwright_browser"] is not None:
            await state["playwright_browser"].close()
            state["playwright_browser"] = None
        if state["playwright_instance"] is not None:
            await state["playwright_instance"].stop()
            state["playwright_instance"] = None
