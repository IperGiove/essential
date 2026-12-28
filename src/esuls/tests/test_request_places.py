"""How many requests of an AsyncRequest are in progress at once (`_places.py`), and that no
place is lost. A call has one attempt: nothing is the work of a retry."""
import asyncio
from contextlib import asynccontextmanager
from itertools import count

import pytest

from esuls.request_cli import AsyncRequest, _places
from esuls.tests._run_load import proxy_to, sites
from esuls.tests._server import Http2Server, Server, _own_certificate


async def soon(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.fixture
def nobody_has_a_place(monkeypatch):
    """Of any site or client, that is there or was."""
    made = []

    def note(kind):
        real = kind.__init__

        def noted(self, *args):
            real(self, *args)
            places = getattr(self, "all", self)
            made.append((places, places._value))

        monkeypatch.setattr(kind, "__init__", noted)

    note(_places._Site)
    note(_places._Sites)
    return lambda: made and all(places._value == at_first for places, at_first in made)


def asked(client, url, **options):
    """A place that is lost makes a test fail, not wait for ever."""
    return asyncio.create_task(client.request(url, max_attempt=1, **{"total_timeout": 10, **options}))


async def asked_again(client, url):
    """A call that fails, and at once another."""
    await asked(client, url)
    return await asked(client, url)


@asynccontextmanager
async def http2_then_http1():
    """A site with its two servers, and what makes it go from the first to the second."""
    http2, http1, writers = Http2Server(hold=asyncio.Event()), Server(hold=asyncio.Event()), []
    certificate = _own_certificate.__wrapped__("h2")

    async def handle(reader, writer):
        if writer.get_extra_info("ssl_object").selected_alpn_protocol() == "h2":
            writers.append(writer)
            await http2._handle(reader, writer)
        else:
            await http1._handle(reader, writer)

    def go_back():
        certificate.set_alpn_protocols(["http/1.1"])
        for writer in writers:
            writer.close()

    listener = await asyncio.start_server(handle, "127.0.0.1", 0, backlog=1024, ssl=certificate)
    yield f"https://127.0.0.1:{listener.sockets[0].getsockname()[1]}/", http2, http1, go_back
    listener.close()


async def test_a_site_has_20_connections_and_does_not_stop_the_others():
    async with sites(hold=asyncio.Event()) as (slow, [url]), sites(5) as (_, others), AsyncRequest() as client:
        calls = [asked(client, url) for _ in range(100)]  # more than those in all
        await soon(lambda: len(slow.requests) == 20)
        async with asyncio.timeout(5):
            assert all(await asyncio.gather(*[asked(client, other) for other in others * 20]))
        assert (slow.connections, len(slow.requests)) == (20, 20)
        slow.hold.set()
        assert all(await asyncio.gather(*calls))


async def test_a_site_where_many_redirect_has_20_connections():
    async with sites(10) as (server, urls), sites(hold=asyncio.Event()) as (place, [url]), AsyncRequest() as client:
        server.reply = lambda request: (302, [f"Location: {url}"], b"")
        calls = [asked(client, other) for other in urls * 10]
        await soon(lambda: len(server.requests) == 100 and len(place.requests) >= 20)
        await asyncio.sleep(0.1)
        assert (place.connections, len(place.requests)) == (20, 20)
        place.hold.set()
        assert all(await asyncio.gather(*calls))


async def test_calls_that_redirect_to_each_other_do_not_stop(monkeypatch):
    """Each has a place, and wants one of those of the other."""
    monkeypatch.setattr(_places, "_MAX_CONNECTIONS", 2)
    monkeypatch.setattr(_places, "_MORE", 0)
    async with sites(2, reply=lambda request: (200, [], b"")) as (server, urls), AsyncRequest() as client:
        other = {url.split("/")[2]: there for url, there in zip(urls, reversed(urls), strict=True)}
        server.reply = lambda request: (
            (302, [f"Location: {other[request.headers['host']]}end"], b"") if request.target == "/" else (200, [], b""))
        async with asyncio.timeout(10):
            assert all(await asyncio.gather(*[asked(client, url, timeout_request=3) for url in urls * 20]))


async def test_the_first_three_clients_have_80_connections_in_all_and_the_others_20(monkeypatch):
    monkeypatch.setattr(_places, "_have_more", _places.WeakKeyDictionary())
    async with sites(30, hold=asyncio.Event()) as (server, urls), AsyncRequest() as last:
        calls, clients = [], [AsyncRequest() for _ in range(3)]
        for client, in_all in zip([*clients, last], (80, 160, 240, 260), strict=True):
            calls += [asked(client, url) for url in urls * 5]
            await soon(lambda in_all=in_all: len(server.requests) == in_all)
        await asyncio.sleep(0.1)
        assert server.connections == len(server.requests) == 260
        assert all(sites.all.locked() for sites in _places._have_more)  # they wait with us, not in httpcore2
        server.hold.set()
        assert all(await asyncio.gather(*calls))
        still_there = list(_places._have_more)  # what is closed counts no more, also if somebody has it
        for client in clients:
            await client.__aexit__(None, None, None)
        assert still_there and sum(_places._have_more.values()) == 0
        server.hold.clear()
        server.requests.clear()
        async with AsyncRequest() as client:
            calls = [asked(client, url) for url in urls * 5]
            await soon(lambda: len(server.requests) == 80)
            server.hold.set()
            assert all(await asyncio.gather(*calls))


async def test_a_call_with_a_proxy_takes_none_of_the_60_more(monkeypatch):
    """It has a client of its own, for one request."""
    monkeypatch.setattr(_places, "_have_more", _places.WeakKeyDictionary())
    async with (sites(hold=asyncio.Event()) as (server, [url]), sites(tls=True) as (_, [behind]),
                proxy_to(behind) as (_, proxy), AsyncRequest(verify_ssl=False) as client):
        server.hold.clear()
        calls = [asked(client, url, proxy=url) for _ in range(3)]
        await soon(lambda: len(server.requests) == 3)
        assert sum(_places._have_more.values()) == 0
        assert await client.request(behind, proxy=proxy, max_attempt=1)
        server.hold.set()
        assert all(await asyncio.gather(*calls))


@pytest.mark.parametrize("asked_before", [False, True])
async def test_with_http2_nobody_waits(asked_before):
    """The site answers the 50 when it has them all: one connection carries them."""
    async with sites(tls=True, kind=Http2Server) as (server, [url]), AsyncRequest(verify_ssl=False) as client:
        if asked_before:
            await client.request(url)
        server.hold = asyncio.Barrier(50)
        assert all(await asyncio.gather(*[asked(client, url, timeout_request=5) for _ in range(50)]))
        assert server.accepted == 1


async def test_with_http2_nobody_waits_for_those_that_the_site_has_not_begun():
    """10 at a time on its connection: the last ones wait more than `timeout_request` for their turn."""
    async with sites(tls=True, kind=Http2Server, streams=10) as (_, [url]), AsyncRequest(verify_ssl=False) as client:
        assert all(await asyncio.gather(*[
            asked(client, url + "?wait=0.3", timeout_request=1) for _ in range(100)]))


async def test_a_site_that_goes_back_to_http1_has_20_connections():
    """As when the servers of a name are not all alike."""
    async with (http2_then_http1() as (url, http2, http1, go_back), sites() as (_, [other]),
                AsyncRequest(verify_ssl=False) as client):
        calls = [asyncio.create_task(asked_again(client, url)) for _ in range(100)]
        await soon(lambda: len(http2.requests) == 100)
        go_back()
        await soon(lambda: len(http1.requests) >= 20)
        await asyncio.sleep(0.3)
        assert (http1.connections, len(http1.requests)) == (20, 20)
        async with asyncio.timeout(3):
            assert all(await asyncio.gather(*[asked(client, other) for _ in range(50)]))
        http1.hold.set()
        assert all(await asyncio.gather(*calls))


async def test_a_site_that_closes_its_http2_connections_has_20_tunnels(monkeypatch):
    """Through a proxy, httpcore2 gives a connection that is being made to one request only."""
    class Closing(Http2Server):
        async def _handle(self, reader, writer):
            writers.append(writer)
            await super()._handle(reader, writer)

    writers = []
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    async with (sites(tls=True, kind=Closing, handshake=0.2, hold=asyncio.Event()) as (server, [url]),
                proxy_to(url) as (tunnel, proxy)):
        monkeypatch.setenv("HTTPS_PROXY", proxy)
        async with AsyncRequest(verify_ssl=False) as client:
            calls = [asyncio.create_task(asked_again(client, "https://site.test/")) for _ in range(100)]
            await soon(lambda: len(server.requests) == 100)
            before = tunnel.accepted
            for writer in writers:
                writer.close()
            await soon(lambda: len(server.requests) == 200)
            assert before <= 20 and tunnel.accepted - before <= 20
            server.hold.set()
            assert all(await asyncio.gather(*calls))


async def test_a_site_on_http2_goes_on_when_the_80_connections_are_taken():
    async with (sites(tls=True, kind=Http2Server) as (server, [url]), AsyncRequest(verify_ssl=False) as client,
                sites(4, hold=asyncio.Event()) as (slow, urls)):
        first = asked(client, url + "?wait=1.5")
        await soon(lambda: server.requests)
        calls = [asked(client, other) for other in urls * 20]
        await soon(lambda: len(slow.requests) == 79)  # httpcore2 has 80 with that of HTTP/2
        async with asyncio.timeout(1):
            assert all(await asyncio.gather(*[asked(client, url) for _ in range(50)]))
        slow.hold.set()
        assert all(await asyncio.gather(first, *calls))


async def test_http2_sites_that_hang_with_few_requests_do_not_stop_the_others():
    """5 at a time for each: 15 more of its calls are given its connection, and wait there."""
    async with (sites(6, tls=True, kind=Http2Server, streams=5, hold=asyncio.Event()) as (server, urls),
                sites() as (_, [other]), AsyncRequest(verify_ssl=False) as client):
        calls = [asked(client, url) for url in urls * 50]
        await soon(lambda: len(server.requests) == 30)
        async with asyncio.timeout(3):
            assert all(await asyncio.gather(*[asked(client, other) for _ in range(50)]))
        server.hold.set()
        assert all(await asyncio.gather(*calls))


async def test_redirects_with_http2_take_no_place_with_them(nobody_has_a_place):
    async with sites(tls=True, kind=Http2Server) as (server, [url]), AsyncRequest(verify_ssl=False) as client:
        server.reply = lambda request: (302, ["Location: /end"], b"") if request.target == "/" else (200, [], b"")
        assert all(await asyncio.gather(*[asked(client, url) for _ in range(50)]))
        assert nobody_has_a_place()


@pytest.mark.parametrize("site", [{}, {"tls": True, "kind": Http2Server, "streams": 20}], ids=["http", "http2"])
async def test_those_that_wait_for_a_silent_site_fail_together(site):
    async with sites(hold=asyncio.Event(), **site) as (server, [url]), AsyncRequest(verify_ssl=False) as client:
        async with asyncio.timeout(3):
            assert not any(await asyncio.gather(*[asked(client, url, timeout_request=0.7) for _ in range(200)]))
        assert len(server.requests) == 20


@pytest.mark.parametrize("which", [0, 3], ids=["the first", "one that waits"])
@pytest.mark.parametrize("site", ["http", "https", "http2", "some"])
async def test_a_call_cancelled_at_any_step_takes_no_place_with_it(monkeypatch, nobody_has_a_place, site, which):
    """5 calls and 2 connections. One is cancelled after no step of the event loop, then
    after one, two... until it ends before: the others have their answer, with all the places."""
    monkeypatch.setattr(_places, "_MAX_CONNECTIONS", 2)
    monkeypatch.setattr(_places, "_MORE", 1)
    kind = Http2Server if site == "http2" else Server
    async with sites(5 if site == "some" else 1, tls=site in ("https", "http2"), kind=kind) as (_, urls):
        for steps in count():
            async with AsyncRequest(verify_ssl=False, http2=site == "http2" or which == 0) as client:
                calls = [asked(client, url) for url in (urls * 5)[:5]]
                for _ in range(steps):
                    await asyncio.sleep(0)
                calls[which].cancel()
                async with asyncio.timeout(5):
                    results = await asyncio.gather(*calls, return_exceptions=True)
            if site != "http2":  # with it, a call cancelled as it writes closes the connection of all: httpcore2
                assert all(results[:which] + results[which + 1:]), steps
            assert nobody_has_a_place(), steps
            if not isinstance(results[which], asyncio.CancelledError):
                break
        assert steps > 10


def test_an_event_loop_after_another():
    """What the calls wait with is of one event loop."""
    client = AsyncRequest()

    async def many_calls():
        async with sites() as (_, [url]), client:
            assert all(await asyncio.gather(*[asked(client, url + "?wait=0.01") for _ in range(50)]))

    async def stopped_in_the_middle():
        async with sites(hold=asyncio.Event()) as (_, [url]):
            async with asyncio.timeout(0.2):
                await asyncio.gather(*[asked(client, url) for _ in range(50)])

    asyncio.run(many_calls())
    with pytest.raises(TimeoutError):
        asyncio.run(stopped_in_the_middle())
    asyncio.run(many_calls())


async def test_with_a_rate_limit_a_site_where_many_redirect_has_20_connections():
    async with (sites(10) as (server, urls), sites(hold=asyncio.Event()) as (place, [url]),
                AsyncRequest(rate_limit=1000) as client):
        server.reply = lambda request: (302, [f"Location: {url}"], b"")
        calls = [asked(client, other) for other in urls * 10]
        await soon(lambda: len(server.requests) == 100 and len(place.requests) >= 20)
        await asyncio.sleep(0.1)
        assert (place.connections, len(place.requests)) == (20, 20)
        place.hold.set()
        assert all(await asyncio.gather(*calls))
