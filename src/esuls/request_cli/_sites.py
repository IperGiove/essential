"""The clients of an `AsyncRequest`: one for each connection, or for each HTTP/2 site, and how many."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Optional
from weakref import WeakKeyDictionary
import asyncio
import threading
import time

import httpx2

from ._state import _Owner

_MAX_CONNECTIONS = 20  # of a client, to a site; and those that an `AsyncRequest` can always have in all
_MAX_IDLE = 10         # as many it always keeps, for the next requests
# It has more than these two while there are so many for all the `AsyncRequest` of the process, 20 or more
# for each, used or not: some tens of them would open all the files that a process can have, often 1024.
_MAX_OF_ALL = 200
# A site gives its connection to one that waits, if it still needs it, after so many seconds. Before, it
# would be opened again for each request when the sites are more than the connections.
_KEPT_SECONDS = 1.0
# Another `AsyncRequest`, that can be of another thread, does not say when it has less: who waits looks.
_LOOK_SECONDS = 0.1

_in_all: WeakKeyDictionary[_SitesOwner, int] = WeakKeyDictionary()  # not those that are closed
_guard = threading.Lock()


@dataclass(eq=False)
class _PooledClient:
    """A client of an owner. Each attempt takes it from the pool and gives it back:
    once it is not there any more, no attempt begins with it."""
    client: httpx2.AsyncClient
    last_used: float = field(default_factory=time.monotonic)
    # Those that have it, and whether they have been given a connection: one that
    # was not has sent nothing.
    attempts: dict[asyncio.Timeout, bool] = field(default_factory=dict)
    given_back: asyncio.Event = field(default_factory=asyncio.Event)
    lost: int = 0           # connections that httpcore2 counts and nobody can use

    async def close(self) -> None:
        """Out of the pool, when the attempts that have it are over: httpx2 forgets
        a connection that is being made."""
        while self.attempts:
            self.given_back.clear()
            await self.given_back.wait()
        await self.client.aclose()

    def leaves(self, attempt: asyncio.Timeout) -> None:
        self.attempts.pop(attempt, None)
        self.last_used = time.monotonic()
        self.given_back.set()


@dataclass(eq=False, kw_only=True)
class _SiteClient(_PooledClient):
    """With one attempt at a time it has one connection; with more, on HTTP/2, one that carries them."""
    key: str
    site: _Site
    opened: float = field(default_factory=time.monotonic)
    shared: bool = False    # an attempt in progress is on HTTP/2: others can join it
    connections: int = 1    # that it can have
    closed_for: Optional[_Site] = None  # it was not used, and that needs its place


@dataclass(eq=False)
class _Site:
    name: str
    http1: bool             # it does not speak HTTP/2; if False, it does or nobody knows
    clients: list[_SiteClient] = field(default_factory=list)  # until they are closed
    waiting: OrderedDict[asyncio.Timeout, asyncio.Future[_SiteClient]] = field(default_factory=OrderedDict)
    closing: int = 0        # clients that are being closed for it


class _SitesOwner(_Owner):
    """That of an `AsyncRequest`. httpcore2 cannot close a connection that is not used of a client that is,
    and is slow with many sites in a client. So an attempt has a client to itself, and what is counted are
    the clients: it does not matter what httpcore2 does inside.

    HTTP/2 is the exception, where a connection carries many requests. The first attempt to a site that could
    speak it goes alone, until it is seen: also if it was seen before, as the connection can be another.
    """

    def __init__(self, new_client: Callable[[], httpx2.AsyncClient], http2: bool) -> None:
        super().__init__()
        self.domain_clients: dict[str, _SiteClient]
        self._new_client = new_client
        self._http2 = http2
        self._first: Optional[httpx2.AsyncClient] = None
        self._timer: Optional[asyncio.TimerHandle] = None
        self._start(None)
        self._counts(0)

    async def close(self, for_good: bool = False) -> None:
        await super().close(for_good)
        if not self._count:
            with _guard:
                _in_all.pop(self, None)

    def _start(self, loop: Optional[asyncio.AbstractEventLoop]) -> None:
        self._loop = loop
        self._made = self._count = 0
        self._sites: dict[str, _Site] = {}
        # Those that wait for the others, as the connections in all are taken, in turns.
        self._hungry: OrderedDict[_Site, None] = OrderedDict()
        self._timer = None
        self.domain_clients.clear()

    def prepare(self) -> None:
        """Make the first client: if it cannot be, for the proxy in the environment, it is not a failed attempt."""
        if self._first is None and not self.domain_clients:
            self._first = self._new_client()

    async def take(self, url: httpx2.URL, attempt: asyncio.Timeout, seconds: Optional[float]) -> _SiteClient:
        """The client for a request to the site of `url`. It is given back with `leave`."""
        loop = asyncio.get_running_loop()
        if self._loop is not loop:  # what was opened in another cannot be used, nor closed
            self._start(loop)
        self.check_open()
        name = f"{url.scheme}://{url.host}:{url.port or ''}"
        site = self._sites.setdefault(name, _Site(name, http1=not self._http2 or url.scheme != "https"))
        place = site.waiting[attempt] = loop.create_future()
        try:
            self._serve(site)
            self._feed()
            async with asyncio.timeout(seconds):
                return await place
        except BaseException as e:
            site.waiting.pop(attempt, None)
            if place.done() and not place.cancelled():
                self.leave(place.result(), attempt)  # given just now
            if not site.waiting:
                self._hungry.pop(site, None)
                self._forget(site)
            self._looks()
            if isinstance(e, TimeoutError):
                raise httpx2.PoolTimeout("no connection was free") from None
            raise

    def leave(self, client: _SiteClient, attempt: asyncio.Timeout, lost: bool = False) -> None:
        """`lost` if the attempt has lost its connection: httpcore2 keeps one of HTTP/2 open, with a
        new one beside it, until the client is closed."""
        client.leaves(attempt)
        if lost and self.domain_clients.get(client.key) is client:
            self.retire(client.key)
        if client.attempts or self.domain_clients.get(client.key) is not client:
            return
        client.shared = False
        self.domain_clients[client.key] = self.domain_clients.pop(client.key)  # last: they go by last use
        site = client.site
        others_wait = len(self._hungry) > (site in self._hungry)
        if (client.connections > 1 or self._too_many()
                or others_wait and (not site.waiting or time.monotonic() - client.opened > _KEPT_SECONDS)):
            self.retire(client.key)
        else:
            self._serve(site)

    def sees(self, client: _PooledClient, event: str, info: dict[str, Any]) -> None:
        if (not event.endswith(".send_request_headers.started")
                or info["request"].method == b"CONNECT"):  # it asks a proxy for the way to the site
            return
        assert isinstance(client, _SiteClient)
        site, http2 = client.site, event.startswith("http2.")
        if site.http1 or client.shared and http2:
            return
        client.shared = http2
        if not http2:
            site.http1 = True
            # The attempts that shared it, if it was seen on HTTP/2: httpcore2 gives them a connection each.
            more = min(_MAX_CONNECTIONS, len(client.attempts)) - client.connections
            client.connections += more
            self._counts(more)
        self._serve(site)

    def retire(self, key: str) -> None:
        client = self.domain_clients.pop(key)
        self.in_background(self._close(client), key)

    def retire_unused(self, key: str) -> None:
        """All of them: a call has those of many sites."""
        for key in list(self.domain_clients):
            super().retire_unused(key)

    async def _close(self, client: _PooledClient) -> None:
        try:
            await client.close()
        finally:
            assert isinstance(client, _SiteClient)
            site = client.site
            if client.closed_for is not None:
                client.closed_for.closing -= 1
            if self._sites.get(site.name) is site:  # not of another event loop
                site.clients.remove(client)
                self._counts(-client.connections)
                if site.waiting:
                    self._hungry.setdefault(site)
                self._feed()
                self._forget(site)

    def _serve(self, site: _Site) -> None:
        """Give their client to those that wait for the site, first come first served."""
        while self._gives(site):
            pass

    def _feed(self) -> None:
        while self._hungry and self._room():
            site, _ = self._hungry.popitem(last=False)
            if self._gives(site) and site.waiting:
                self._hungry[site] = None
        self._looks()

    def _looks(self) -> None:
        """Again after a while, if somebody still waits for the others."""
        if self._timer is not None and not self._hungry:
            self._timer.cancel()
            self._timer = None
        elif self._timer is None and self._hungry:
            self._timer = asyncio.get_running_loop().call_later(_LOOK_SECONDS, self._looks_now)

    def _looks_now(self) -> None:
        self._timer = None
        self._feed()

    def _gives(self, site: _Site) -> bool:
        while site.waiting:
            attempt, place = next(iter(site.waiting.items()))
            if not place.done():
                client = self._client(site)
                if client is None:
                    return False
                client.attempts[attempt] = False
                place.set_result(client)
            del site.waiting[attempt]
            if not place.cancelled():
                return True
        return False

    def _client(self, site: _Site) -> Optional[_SiteClient]:
        there = [client for client in site.clients if self.domain_clients.get(client.key) is client]
        for client in reversed(there):
            if client.shared or not client.attempts:
                return client
        more = _MAX_CONNECTIONS - sum(client.connections for client in site.clients)
        if there and not site.http1 or more <= 0:
            return None
        if not self._room():
            self._hungry.setdefault(site)
            self._looks()
            idle = next((client for client in self.domain_clients.values() if not client.attempts), None)
            if idle is not None and site.closing < min(more if site.http1 else 1, len(site.waiting)):
                site.closing += 1
                idle.closed_for = site
                self.retire(idle.key)
            return None
        self._made += 1
        made, self._first = self._first or self._new_client(), None
        client = _SiteClient(made, key=f"{site.name}#{self._made}", site=site)
        self.domain_clients[client.key] = client
        site.clients.append(client)
        self._counts(1)
        return client

    def _forget(self, site: _Site) -> None:
        if not site.clients and not site.waiting and self._sites.get(site.name) is site:
            del self._sites[site.name]

    def _counts(self, more: int) -> None:
        self._count += more
        with _guard:
            _in_all[self] = max(_MAX_CONNECTIONS, self._count)

    def _room(self) -> bool:
        return self._count < _MAX_CONNECTIONS or self._of_all() < _MAX_OF_ALL

    def _too_many(self) -> bool:
        return self._count > _MAX_IDLE and self._of_all() > _MAX_OF_ALL and (
            self._count > _MAX_CONNECTIONS
            or sum(not client.attempts for client in self.domain_clients.values()) > _MAX_IDLE)

    def _of_all(self) -> int:
        with _guard:
            return sum(_in_all.values())
