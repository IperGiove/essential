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

from h2.events import StreamReset
from h2.exceptions import StreamClosedError
import httpcore2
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


@dataclass(eq=False)
class _Site:
    name: str
    http1: bool             # it does not speak HTTP/2; if False, it does or nobody knows
    clients: list[_SiteClient] = field(default_factory=list)  # until they are closed
    waiting: OrderedDict[asyncio.Timeout, asyncio.Future[_SiteClient]] = field(default_factory=OrderedDict)


def _breaks(event: str, error: BaseException) -> bool:
    """Whether a step that failed leaves a connection that cannot be used, and not only a request that failed."""
    if event == "http2.send_request_body.failed" and isinstance(error, StreamClosedError):
        return False  # the site has answered, or refused, before the end of the body
    return (isinstance(error, Exception)  # not a cancelled call
            and not isinstance(error, httpcore2.ConnectionNotAvailable)  # httpcore2 sends it again
            and not (error.args and isinstance(error.args[0], StreamReset)))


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

    async def close(self, for_good: bool = False) -> None:
        await super().close(for_good)
        if not self._count:
            with _guard:
                _in_all.pop(self, None)

    def _start(self, loop: Optional[asyncio.AbstractEventLoop]) -> None:
        self._loop = loop
        self._made = self._count = 0
        self._sites: dict[str, _Site] = {}
        # Those that could have one more client, as the connections in all are taken, in turns.
        self._hungry: OrderedDict[_Site, None] = OrderedDict()
        self._closing: set[_SiteClient] = set()  # out of the pool: they still have their places
        self.domain_clients.clear()
        self._counts(0)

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
            async with asyncio.timeout(seconds):
                return await place
        except BaseException as e:
            site.waiting.pop(attempt, None)
            if place.done() and not place.cancelled():
                self.leave(place.result(), attempt)  # given just now
            self._serve(site)
            self._forget(site)
            if isinstance(e, TimeoutError):
                raise httpx2.PoolTimeout("no connection was free") from None
            raise

    def leave(self, client: _SiteClient, attempt: asyncio.Timeout) -> None:
        client.leaves(attempt)
        if client.attempts or self.domain_clients.get(client.key) is not client:
            return
        client.shared = False
        self.domain_clients[client.key] = self.domain_clients.pop(client.key)  # last: they go by last use
        if (client.connections > 1 or self._too_many()
                or time.monotonic() - client.opened > _KEPT_SECONDS and self._missing(but=client.site)):
            self.retire(client.key)
        self._serve(client.site)

    def sees(self, client: _PooledClient, event: str, info: dict[str, Any]) -> None:
        assert isinstance(client, _SiteClient)
        site = client.site
        if event.endswith(".failed"):
            # httpcore2 keeps a broken connection of HTTP/2 open, with a new one beside it, until the client is closed.
            if _breaks(event, info["exception"]) and self.domain_clients.get(client.key) is client:
                self.retire(client.key)
                self._serve(site)
        elif event == "http2.send_request_headers.complete":  # not before: if h2 refuses them it is broken
            if not site.http1 and not client.shared:
                client.shared = True
                self._serve(site)
        elif (event == "http11.send_request_headers.started"
                and info["request"].method != b"CONNECT"):  # it asks a proxy for the way to the site
            # The attempts that shared it, if it was seen on HTTP/2: httpcore2 gives them a connection each.
            more = min(_MAX_CONNECTIONS, len(client.attempts)) - client.connections
            if more > 0 or not site.http1:
                site.http1, client.shared = True, False
                client.connections += max(more, 0)
                self._counts(max(more, 0))
                self._serve(site)

    def retire(self, key: str) -> None:
        client = self.domain_clients.pop(key)
        self._closing.add(client)
        self.in_background(self._close(client), key)

    def retire_unused(self, key: str) -> None:
        """All of them: a call has those of many sites."""
        for key in list(self.domain_clients):
            super().retire_unused(key)

    async def _close(self, client: _SiteClient) -> None:
        try:
            await client.close()
        finally:
            site = client.site
            if self._sites.get(site.name) is site:  # not of another event loop
                self._closing.remove(client)
                site.clients.remove(client)
                self._counts(-client.connections)
                self._serve(site)
                self._forget(site)

    def _serve(self, site: Optional[_Site] = None) -> None:
        """To call after every change, with the site that it is of. Then nobody waits who could have a client,
        and if the connections in all are taken, those not used are being closed, as many as are of use."""
        if site is not None:
            while self._waits(site) and (free := self._to_join(site)) is not None:
                self._give(site, free)
            if self._wants(site):
                self._hungry.setdefault(site)
            else:
                self._hungry.pop(site, None)
        while self._hungry and self._places() > 0:
            site, _ = self._hungry.popitem(last=False)
            if self._wants(site):
                self._give(site, self._open(site))
            if self._wants(site):
                self._hungry[site] = None
        while self._missing():
            unused = next((client for client in self.domain_clients.values() if not client.attempts), None)
            if unused is None:
                break
            self.retire(unused.key)
        if self._timer is not None and not self._hungry:
            self._timer.cancel()
            self._timer = None
        elif self._timer is None and self._hungry:
            self._timer = asyncio.get_running_loop().call_later(_LOOK_SECONDS, self._looks)

    def _looks(self) -> None:
        self._timer = None
        self._serve()

    def _waits(self, site: _Site) -> bool:
        while site.waiting and next(iter(site.waiting.values())).done():  # cancelled just now
            site.waiting.popitem(last=False)
        return bool(site.waiting)

    def _give(self, site: _Site, client: _SiteClient) -> None:
        """To the first that waits."""
        attempt, place = site.waiting.popitem(last=False)
        client.attempts[attempt] = False
        place.set_result(client)

    def _there(self, site: _Site) -> list[_SiteClient]:
        return [client for client in site.clients if self.domain_clients.get(client.key) is client]

    def _to_join(self, site: _Site) -> Optional[_SiteClient]:
        return next((client for client in reversed(self._there(site)) if client.shared or not client.attempts), None)

    def _wants(self, site: _Site) -> int:
        """How many more clients can be of use to those that wait for it, now."""
        most = len(site.waiting) if self._waits(site) else 0
        if not site.http1:  # the others wait to see what the first one speaks
            most = 0 if self._there(site) else min(most, 1)
        return max(0, min(most, _MAX_CONNECTIONS - sum(client.connections for client in site.clients)))

    def _missing(self, but: Optional[_Site] = None) -> bool:
        """Whether the hungry sites want more places than those of the clients that are being closed."""
        if not self._hungry:
            return False
        places = self._places() + sum(client.connections for client in self._closing if not client.attempts)
        for site in self._hungry:
            if site is not but:
                places -= self._wants(site)
                if places < 0:
                    return True
        return False

    def _open(self, site: _Site) -> _SiteClient:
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

    def _places(self) -> int:
        """How many connections can be opened; if less than 0, how many it has more than its part."""
        return max(_MAX_CONNECTIONS - self._count, _MAX_OF_ALL - self._of_all())

    def _too_many(self) -> bool:
        return self._count > _MAX_IDLE and self._of_all() > _MAX_OF_ALL and (
            self._count > _MAX_CONNECTIONS
            or sum(not client.attempts for client in self.domain_clients.values()) > _MAX_IDLE)

    def _of_all(self) -> int:
        with _guard:
            return sum(_in_all.values())
