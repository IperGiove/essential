"""Who owns the clients, the browser and the cookies that calls share, and closes them."""
from __future__ import annotations

from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any, Optional
import asyncio
import threading
import weakref

from loguru import logger

if TYPE_CHECKING:
    from ._httpx import _PooledClient
    from ._playwright import _Chromium


class _Owner:
    """What some calls share, all of the same event loop: httpx, curl_cffi and
    Playwright cannot be used from another.

    Closing takes everything out in one step, before anything else can run: a
    call that starts meanwhile finds nothing, and opens its own. What was taken
    out is closed by tasks of the owner, that get to the end even if whoever
    asked for it is cancelled.
    """

    def __init__(self, proxy: Optional[str] = None) -> None:
        self.proxy = proxy
        self.domain_clients: dict[str, _PooledClient] = {}  # from the least recently used
        self.cffi_sessions: dict[bool, Any] = {}            # by verify_ssl
        self.chromium: Optional[_Chromium] = None
        # The cookies kept, by client and verify_ssl: one that came over an
        # unverified connection is not sent on the others.
        self.cookies: dict[tuple[str, bool], Any] = {}
        self.attempts: set[asyncio.Timeout] = set()         # in progress, see `_with_retry`
        self.background: set[asyncio.Task] = set()

    def in_background(self, work: Coroutine) -> asyncio.Task:
        """Run what has to be finished even if the caller leaves: is cancelled,
        or out of time. It must end by itself, as `close` waits for it."""
        task = asyncio.ensure_future(work)
        self.background.add(task)
        task.add_done_callback(self._ended)
        return task

    def _ended(self, task: asyncio.Task) -> None:
        self.background.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.debug(f"closing failed (ignored): {task.exception()!r}")

    async def close(self) -> None:
        """Close everything and forget the cookies. The attempts in progress end
        here, those that wait for a free connection too: in a client that has
        been closed nobody would ever give them one."""
        closings = [pooled.client.aclose() for pooled in self.domain_clients.values()]
        closings += [session.close() for session in self.cffi_sessions.values()]
        self.domain_clients.clear()
        self.cffi_sessions.clear()
        self.cookies.clear()
        for limit in self.attempts:
            if not limit.expired():
                limit.reschedule(asyncio.get_running_loop().time())
        self.attempts.clear()
        if self.chromium is not None:
            self.chromium.discard()
        for closing in closings:
            self.in_background(closing)
        if self.background:
            await asyncio.wait(self.background)


_owner_by_loop: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Owner]" = weakref.WeakKeyDictionary()
_owner_guard = threading.Lock()


def _req_loop_state() -> _Owner:
    """The owner for the calls that do not have one of their own, one for each
    event loop: a process can call `asyncio.run()` more than once."""
    loop = asyncio.get_running_loop()
    with _owner_guard:
        owner = _owner_by_loop.get(loop)
        if owner is None:
            owner = _owner_by_loop[loop] = _Owner()
        return owner


async def close_shared_client() -> None:
    """Close all per-loop resources (HTTP clients, cffi sessions, playwright browser)
    bound to the *current* event loop, and forget the cookies kept with
    `keep_cookies=True`. An attempt in progress ends, as if the connection was
    lost: the next one, if the call has any left, opens its own client.
    Resources owned by other loops (if any) are untouched and will be GC'd with
    the loop they belong to.
    """
    await _req_loop_state().close()
