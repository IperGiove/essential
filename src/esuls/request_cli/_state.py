"""Who owns the clients, the browser and the cookies that calls share, and closes them."""
from __future__ import annotations

from collections.abc import Coroutine, Iterable
from typing import TYPE_CHECKING, Any, Optional
import asyncio
import threading
import weakref

from loguru import logger

from ._errors import ClientClosedError
from ._turns import _Turns

if TYPE_CHECKING:
    from ._sites import _PooledClient
    from ._playwright import _Chromium


class _Owner:
    """What some calls share, all of the same event loop: httpx2, curl_cffi and
    Playwright cannot be used from another.

    Closing takes everything out in one step, before anything else can run: a
    call that starts meanwhile finds nothing, and opens its own. What was taken
    out is closed by tasks of the owner, that get to the end even if whoever
    asked for it is cancelled.

    A `Client` closes its owner for good: nothing is opened after, and what is
    about to asks `check_open`.
    """

    def __init__(self, proxy: Optional[str] = None) -> None:
        self.proxy = proxy
        # The httpx2 clients for the next attempts, from the least recently used.
        self.domain_clients: dict[str, _PooledClient] = {}
        self.closings = 0  # of those clients: a call can tell if there was one meanwhile
        self.cffi_sessions: dict[bool, Any] = {}            # by verify_ssl
        self.chromium: Optional[_Chromium] = None
        # The cookies kept, by client and verify_ssl: one that came over an
        # unverified connection is not sent on the others.
        self.cookies: dict[tuple[str, bool], Any] = {}
        # Of the attempts in progress, that a closing ends, with the key of the
        # httpx2 client, "" if it has none.
        self.limits: dict[asyncio.Timeout, str] = {}
        self.pauses: set[asyncio.Timeout] = set()   # between two attempts, or before: only closing for good does
        self.turns = _Turns()  # a closing does not forget when the last requests went
        # What has to be finished, with the key of the httpx2 client it closes, or "".
        self.background: dict[asyncio.Task, str] = {}
        self.closed = False

    def check_open(self) -> None:
        if self.closed:
            raise ClientClosedError("The client is closed")

    def end(self, limits: Iterable[asyncio.Timeout]) -> None:
        for limit in list(limits):
            self.limits.pop(limit, None)  # not there: `_with_retry` knows it was not the time
            if not limit.expired():
                limit.reschedule(asyncio.get_running_loop().time())

    def retire(self, key: str) -> None:
        """Take a client away from the attempts to come: the next one makes
        another. It is closed when those that have it are over."""
        self.in_background(self.domain_clients.pop(key).close(), key)

    def retire_unused(self, key: str) -> None:
        """That client, if no attempt has it."""
        if key in self.domain_clients and not self.domain_clients[key].attempts:
            self.retire(key)

    def sees(self, client: _PooledClient, event: str, info: dict[str, Any]) -> None:
        """What the `trace` of an attempt with `client` tells."""

    def close_domain_clients(self, prefixes: tuple[str, ...]) -> list[asyncio.Task]:
        """End the attempts in progress with the clients whose key begins with
        one of `prefixes`, and close these clients: the tasks that do it, also
        for those that were taken away before."""
        self.closings += 1
        self.end([limit for limit, key in self.limits.items() if key.startswith(prefixes)])
        for key in [key for key in self.domain_clients if key.startswith(prefixes)]:
            self.retire(key)
        return [task for task, key in self.background.items() if key.startswith(prefixes)]

    def in_background(self, work: Coroutine, key: str = "") -> asyncio.Task:
        """Run what has to be finished even if the caller leaves: is cancelled,
        or out of time. It must end by itself, as `close` waits for it."""
        task = asyncio.ensure_future(work)
        self.background[task] = key
        task.add_done_callback(self._ended)
        return task

    def _ended(self, task: asyncio.Task) -> None:
        del self.background[task]
        if not task.cancelled() and task.exception() is not None:
            logger.debug(f"closing failed (ignored): {task.exception()!r}")

    async def close(self, for_good: bool = False) -> None:
        """Close everything and forget the cookies. The attempts in progress end
        here, those that wait for a free connection too: in a client that has
        been closed nobody would ever give them one."""
        self.closed = self.closed or for_good
        closings = [session.close() for session in self.cffi_sessions.values()]
        self.cffi_sessions.clear()
        self.cookies = {}  # the old ones may still be in use: see `_through`
        self.close_domain_clients(("",))  # every key begins so: all the attempts end
        if for_good:
            self.end(self.pauses)
        if self.chromium is not None:
            self.chromium.discard()
        for closing in closings:
            self.in_background(closing)
        if self.background:
            await asyncio.wait(self.background)


def _take_cookies(jar: dict[tuple, Any], sent: dict[tuple, Any], left: dict[tuple, Any]) -> None:
    """Take to `jar` what a request did to the cookies it was `sent`, given
    those `left` at its end: one that is not there was deleted. The others are
    not touched: another request may have changed them in the meantime."""
    for key in sent.keys() - left.keys():
        jar.pop(key, None)
    jar.update((key, cookie) for key, cookie in left.items() if sent.get(key) != cookie)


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
