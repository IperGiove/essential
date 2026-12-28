"""The connections of an `AsyncRequest`, one client for all the sites: how many, and 20 to each site."""
from __future__ import annotations

from typing import Optional
from weakref import WeakKeyDictionary, WeakValueDictionary
import asyncio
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
    http2 = False  # one connection carries all its requests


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
    """That of an attempt to have a connection, for one request at a time: a redirect is one more."""

    def __init__(self, sites: _Sites) -> None:
        self._sites = sites
        self._site: Optional[_Site] = None
        self._held: list[asyncio.Semaphore] = []

    async def begins(self, request: httpx2.Request) -> None:
        """The hook of httpx2 for each request."""
        self.ends()
        self._site = self._sites.of(request.url)
        try:
            async with asyncio.timeout(request.extensions["timeout"]["pool"]):
                for places in (self._site, self._sites.all):  # in this order: nobody waits for who waits for him
                    await places.acquire()
                    self._held.append(places)
        except TimeoutError:
            raise httpx2.PoolTimeout("no connection was free") from None
        if self._site.http2:
            self.ends()

    def sees(self, event: str) -> None:
        """What the `trace` of httpx2 tells."""
        if event == "http2.send_request_headers.started" and self._site is not None:
            self._site.http2 = True
            self.ends()

    def ends(self) -> None:
        """The request that was in progress, if there was, needs no connection any more."""
        while self._held:
            self._held.pop().release()
