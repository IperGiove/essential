"""The connections of an `AsyncRequest`, one client for all the sites: how many, and 20 to each site."""
from __future__ import annotations

from typing import Optional
from weakref import WeakKeyDictionary, WeakValueDictionary
import asyncio
import math
import threading

import httpx2

_MAX_CONNECTIONS = 20  # of a client, or to a site
# More, for the first clients that are open at the same time: with as many for each, some tens of
# them would open all the files that a process can have, often 1024.
_MORE = 60
_MAX_MORE = 180
_have_more: WeakKeyDictionary[_Sites, int] = WeakKeyDictionary()
_guard = threading.Lock()


class _Site(asyncio.Semaphore):
    http2 = False          # seen: a connection carries many of its requests
    answered = -math.inf   # when it last did, in HTTP/2 and in the time of the event loop


class _Sites:
    """Those of a client, that can have `connections` in all."""

    def __init__(self) -> None:
        with _guard:
            _have_more[self] = more = min(_MORE, _MAX_MORE - sum(_have_more.values()))
        self.connections = _MAX_CONNECTIONS + more
        self.all = asyncio.Semaphore(self.connections)
        self._sites: WeakValueDictionary[tuple, _Site] = WeakValueDictionary()  # as long as a request has it

    def of(self, url: httpx2.URL) -> _Site:
        key = url.scheme, url.host, url.port
        site = self._sites.get(key)
        if site is None:
            site = self._sites[key] = _Site(_MAX_CONNECTIONS)
        return site

    def close(self) -> None:
        with _guard:
            _have_more.pop(self, None)


class _Turn:
    """That of an attempt to have a connection, for one request at a time: a redirect is one more.

    It is over when the request is on a connection of HTTP/2, and never before: until then httpcore2
    can always make a connection for it, if that which it was to share is closed, or is HTTP/1.1.
    """

    def __init__(self, sites: _Sites) -> None:
        self._sites = sites
        self._site: Optional[_Site] = None
        self._held: list[asyncio.Semaphore] = []

    async def begins(self, request: httpx2.Request) -> None:
        """The hook of httpx2 for each request."""
        self.ends()
        site = self._site = self._sites.of(request.url)
        since, seconds = asyncio.get_running_loop().time(), request.extensions["timeout"]["pool"]
        await self._take(site, site, since, seconds)  # before that in all: nobody waits for who waits for him
        # Not in HTTP/2: those that wait there for the site to begin them would stop the other sites.
        if not site.http2:
            await self._take(self._sites.all, site, since, seconds)
            if site.http2:  # seen while it waited
                self._held.pop().release()

    async def _take(self, places: asyncio.Semaphore, site: _Site, since: float, seconds: Optional[float]) -> None:
        while True:
            try:
                async with asyncio.timeout_at(None if seconds is None else since + seconds):
                    await places.acquire()
                    self._held.append(places)
                    return
            except TimeoutError:
                # In HTTP/2 a site has many requests, and answers so many at a time: not a wait for a connection.
                if site.answered <= since:
                    raise httpx2.PoolTimeout("no connection was free") from None
                since = site.answered

    def sees(self, event: str) -> None:
        """What the `trace` of httpx2 tells."""
        if self._site is not None and event == "http2.send_request_headers.started":
            self._site.http2 = True
            self.ends()
        elif self._site is not None and event == "http2.receive_response_headers.complete":
            self._site.answered = asyncio.get_running_loop().time()

    def ends(self) -> None:
        """The request that was in progress, if there was, needs no connection any more."""
        while self._held:
            self._held.pop().release()
