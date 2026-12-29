"""The connections of an AsyncRequest (`_sites.py`): how many to a site and in all, who waits for whom,
and that none is lost. A call has one attempt: nothing is the work of a retry."""
import asyncio
import random
import time
from contextlib import asynccontextmanager
from itertools import count
from types import SimpleNamespace

import httpcore2
import httpx2
import pytest
from h2.config import H2Configuration
from h2.connection import H2Connection
from h2.events import RequestReceived
from loguru import logger

from esuls.request_cli import AsyncRequest, _httpx, _sites, close_shared_client, make_request
from esuls.tests._run_load import proxy_to, sites
from esuls.tests._server import DROP, Http2Server, Server, _own_certificate

HTTP2 = {"tls": True, "kind": Http2Server}


async def soon(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


def asked(client, url, **options):
    """A connection that is lost makes a test fail, not wait for ever."""
    return asyncio.create_task(client.request(url, max_attempt=1, **{"total_timeout": 10, **options}))


@pytest.fixture(autouse=True)
def nobody_else(monkeypatch):
    """The `AsyncRequest` that other tests left open count too."""
    monkeypatch.setattr(_sites, "_in_all", _sites.WeakKeyDictionary())


@pytest.fixture
def at_most(monkeypatch):
    def set_limits(site, in_all):
        monkeypatch.setattr(_sites, "_MAX_CONNECTIONS", site)
        monkeypatch.setattr(_sites, "_MAX_OF_ALL", in_all)
        monkeypatch.setattr(_httpx, "_LIMITS", httpx2.Limits(max_connections=site))
    return set_limits


@asynccontextmanager
async def twenty_in_all():
    """One of ten: there are not more for any of them."""
    others = [AsyncRequest(verify_ssl=False) for _ in range(9)]
    async with AsyncRequest(verify_ssl=False) as client:
        yield client
    del others


def is_empty(owner):
    return not (owner._count or owner._sites or owner._hungry or owner.domain_clients or owner.background)


# ─── a site ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("tls", [False, True])
async def test_a_site_has_20_connections_and_does_not_stop_the_others(tls):
    async with (sites(tls=tls, hold=asyncio.Event()) as (slow, [url]), sites(5) as (_, others),
                AsyncRequest(verify_ssl=False) as client):
        calls = [asked(client, url) for _ in range(100)]
        await soon(lambda: len(slow.requests) == 20)
        async with asyncio.timeout(5):
            assert all(await asyncio.gather(*[asked(client, other) for other in others * 20]))
        assert (slow.connections, len(slow.requests)) == (20, 20)
        slow.hold.set()
        assert all(await asyncio.gather(*calls))


@pytest.mark.parametrize("rate_limit", [None, 1000])
async def test_a_site_where_many_redirect_has_20_connections(rate_limit):
    async with (sites(10) as (server, urls), sites(hold=asyncio.Event()) as (place, [url]),
                AsyncRequest(rate_limit=rate_limit) as client):
        server.reply = lambda request: (302, [f"Location: {url}"], b"")
        calls = [asked(client, other) for other in urls * 10]
        await soon(lambda: len(server.requests) == 100 and len(place.requests) >= 20)
        await asyncio.sleep(0.1)
        assert (place.connections, len(place.requests)) == (20, 20)
        place.hold.set()
        assert all(await asyncio.gather(*calls))


async def test_those_that_wait_for_a_silent_site_fail_together():
    async with sites(hold=asyncio.Event()) as (server, [url]), AsyncRequest() as client:
        async with asyncio.timeout(3):
            assert not any(await asyncio.gather(*[asked(client, url, timeout_request=0.7) for _ in range(200)]))
        assert len(server.requests) == 20


# ─── HTTP/2 ───────────────────────────────────────────────────────────────


async def test_with_http2_one_connection_carries_the_calls():
    """The site answers the 50 when it has them all."""
    async with sites(**HTTP2) as (server, [url]), AsyncRequest(verify_ssl=False) as client:
        for _ in range(2):
            server.hold = asyncio.Barrier(50)
            assert all(await asyncio.gather(*[asked(client, url, timeout_request=5) for _ in range(50)]))
        assert server.accepted == 1


async def test_with_http2_nobody_fails_as_the_site_has_not_begun_it():
    """10 at a time: the last ones wait more than `timeout_request`."""
    async with sites(**HTTP2, streams=10) as (_, [url]), AsyncRequest(verify_ssl=False) as client:
        assert all(await asyncio.gather(*[
            asked(client, url + "?wait=0.3", timeout_request=1) for _ in range(100)]))


async def test_with_http2_one_tunnel_carries_the_calls(monkeypatch):
    """Also when the first has been closed: httpcore2 gives a tunnel that is being made to one request only."""
    monkeypatch.setattr(_httpx, "_LIMITS", httpx2.Limits(max_connections=20, keepalive_expiry=0.05))
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    async with sites(**HTTP2) as (_, [url]), proxy_to(url) as (tunnel, proxy):
        monkeypatch.setenv("HTTPS_PROXY", proxy)
        async with AsyncRequest(verify_ssl=False) as client:
            for tunnels in (1, 2):
                assert all(await asyncio.gather(*[asked(client, "https://site.test/") for _ in range(50)]))
                assert tunnel.accepted == tunnels
                await asyncio.sleep(0.1)


async def test_the_http2_connections_that_a_site_closes_are_closed(monkeypatch):
    """httpcore2 finds it out at the next request, and keeps them open."""
    class Closing(Http2Server):
        async def _handle(self, reader, writer):
            writers.append(writer)
            await super()._handle(reader, writer)

    async def noted(*args, **options):
        stream = await connect(*args, **options)
        sockets.append(stream.get_extra_info("socket"))
        return stream

    writers, sockets, connect = [], [], httpcore2.AnyIOBackend.connect_tcp
    monkeypatch.setattr(httpcore2.AnyIOBackend, "connect_tcp", noted)
    async with sites(tls=True, kind=Closing) as (_, [url]), AsyncRequest(verify_ssl=False) as client:
        for _ in range(5):
            assert await client.request(url, exception_sleep=0)
            writers[-1].close()
            await asyncio.sleep(0.05)
        assert (len(sockets), sum(sock.fileno() != -1 for sock in sockets)) == (5, 1)


async def test_an_http2_request_that_fails_alone_leaves_the_connection_to_the_others():
    async with sites(**HTTP2) as (server, [url]), AsyncRequest(verify_ssl=False) as client:
        server.reply = lambda request: (DROP if request.target == "/bad" else 200, [], b"")
        for _ in range(3):
            assert not await asked(client, url + "bad")
            assert await asked(client, url)
        assert server.accepted == 1


@pytest.mark.parametrize("bad", [
    {"headers": {"X-New": "one", "TE": "gzip"}}, {"method": "POST", "json_data": "x" * 50_000}, {"params": {"to": "bad"}},
], ids=["a header that h2 refuses", "an upload that the site stops", "a bad Location"])
async def test_a_call_that_fails_alone_does_not_open_a_connection(bad):
    """While others are in progress. h2 would have compressed the header before the wrong one, that arrives later."""
    def reply(request):
        if "to=bad" in request.target:
            return 302, ["Location: http://[bad"], b""
        return DROP if request.method == "POST" else 200, [], b""

    async with sites(**HTTP2, reply=reply) as (server, [url]), AsyncRequest(verify_ssl=False) as client:
        long = asked(client, url + "?wait=0.5")
        await soon(lambda: server.requests)
        for _ in range(3):
            assert not await asked(client, url, **bad)
            assert await asked(client, url, headers={"X-New": "one"})
            assert server.requests[-1].headers["x-new"] == "one"
        assert await long
        assert server.accepted == 1


async def test_a_silent_http2_site_takes_one_of_the_connections_in_all():
    """19, that take one request at a time, and 20 connections."""
    async with (sites(19, **HTTP2, streams=1, hold=asyncio.Event()) as (server, urls), sites() as (_, [other]),
                twenty_in_all() as client):
        calls = [asked(client, url) for url in urls * 20]
        await soon(lambda: len(server.requests) == 19)
        async with asyncio.timeout(3):
            assert all(await asyncio.gather(*[asked(client, other) for _ in range(20)]))
        server.hold.set()
        assert all(await asyncio.gather(*calls))


async def test_a_site_that_goes_back_to_http1_has_20_connections():
    """It says that it closes and has begun one of the 100 requests, so httpcore2 sends the others again:
    as when a site is updated."""
    http1, conversations, began = Server(hold=asyncio.Event()), [], []
    certificate = _own_certificate.__wrapped__("h2")

    async def handle(reader, writer):
        if writer.get_extra_info("ssl_object").selected_alpn_protocol() != "h2":
            return await http1._handle(reader, writer)
        http2 = H2Connection(H2Configuration(client_side=False))
        http2.initiate_connection()
        conversations.append((http2, writer))
        writer.write(http2.data_to_send())
        while (data := await reader.read(65536)) and len(began) < 100:
            began.extend(event for event in http2.receive_data(data) if isinstance(event, RequestReceived))
            writer.write(http2.data_to_send())

    listener = await asyncio.start_server(handle, "127.0.0.1", 0, backlog=1024, ssl=certificate)
    url = f"https://127.0.0.1:{listener.sockets[0].getsockname()[1]}/"
    async with sites() as (_, [other]), AsyncRequest(verify_ssl=False) as client:
        calls = [asked(client, url) for _ in range(100)]
        await soon(lambda: len(began) == 100)
        certificate.set_alpn_protocols(["http/1.1"])
        [(http2, writer)] = conversations
        http2.close_connection(last_stream_id=1)
        writer.write(http2.data_to_send())
        await soon(lambda: len(http1.requests) == 20)
        calls += [asked(client, url) for _ in range(50)]
        assert await asked(client, other)
        await asyncio.sleep(0.2)
        assert (http1.connections, len(http1.requests)) == (20, 20)
        http1.hold.set()
        assert sum(response is None for response in await asyncio.gather(*calls)) == 1
    listener.close()


# ─── in all ───────────────────────────────────────────────────────────────


async def test_the_connections_in_all():
    """200, for as long as 20 for each AsyncRequest that is not closed are less."""
    closed = []
    async with sites(30, hold=asyncio.Event()) as (server, urls), AsyncRequest() as client:
        for others, expected in ((12, 20), (5, 100), (0, 200)):
            there = [AsyncRequest() for _ in range(others)]
            server.hold.clear()
            server.requests.clear()
            calls = [asked(client, url) for url in urls * 10]
            await soon(lambda expected=expected: len(server.requests) == expected)
            await asyncio.sleep(0.1)
            assert len(server.requests) == expected
            server.hold.set()
            assert all(await asyncio.gather(*calls))
            for other in there:
                await other.__aexit__(None, None, None)
            closed += there  # somebody has them still


async def test_with_many_others_open_10_connections_stay_unused():
    async with sites(20) as (server, urls), twenty_in_all() as client, AsyncRequest():
        assert all(await asyncio.gather(*[asked(client, url + "?wait=0.1") for url in urls]))
        await asyncio.sleep(0.1)
        assert (server.accepted, server.connections) == (20, 10)


async def test_a_site_that_always_has_calls_does_not_keep_all_the_connections(monkeypatch):
    monkeypatch.setattr(_sites, "_KEPT_SECONDS", 0.2)
    async with sites(3) as (_, [busy, *others]), twenty_in_all() as client:
        async def caller():
            while True:
                await client.request(busy + "?wait=0.05")

        callers = [asyncio.create_task(caller()) for _ in range(60)]
        await asyncio.sleep(0.3)
        assert all(await asyncio.gather(*[asked(client, url, timeout_request=3) for url in others * 5]))
        for call in callers:
            call.cancel()


async def test_the_connections_of_a_site_go_to_another_that_waits(at_most):
    at_most(5, 5)
    async with (sites(hold=asyncio.Event()) as (first, [url]), sites(hold=asyncio.Event()) as (second, [other]),
                AsyncRequest() as client):
        calls = [asked(client, url) for _ in range(5)]
        await soon(lambda: len(first.requests) == 5)
        calls += [asked(client, other) for _ in range(20)]
        await asyncio.sleep(0.05)
        first.hold.set()
        await soon(lambda: len(second.requests) == 5)
        second.hold.set()
        assert all(await asyncio.gather(*calls))


async def test_the_connections_that_another_async_request_gives_back():
    """Nobody tells it to the calls that wait: here the second to a site that is found to speak HTTP/1.1."""
    async with (sites(9, hold=asyncio.Event()) as (server, urls), sites(hold=asyncio.Event()) as (slow, [url]),
                sites(tls=True, hold=asyncio.Event()) as (found, [last]),
                AsyncRequest() as other, AsyncRequest(verify_ssl=False) as client):
        others = [asked(other, there) for there in urls * 20]
        await soon(lambda: len(server.requests) == 180)
        calls = [asked(client, url) for _ in range(19)]
        await soon(lambda: len(slow.requests) == 19)
        calls += [asked(client, last) for _ in range(2)]
        await soon(lambda: found.requests)
        await asyncio.sleep(0.05)
        assert len(found.requests) == 1
        server.hold.set()
        assert all(await asyncio.gather(*others))
        await other.__aexit__(None, None, None)
        await soon(lambda: len(found.requests) == 2)
        assert client._owner._timer is None
        for site in (slow, found):
            site.hold.set()
        assert all(await asyncio.gather(*calls))


async def test_no_timer_is_left_when_those_that_wait_leave():
    async with sites(hold=asyncio.Event()) as (server, [url]), sites() as (_, [other]), twenty_in_all() as client:
        calls = [asked(client, url) for _ in range(20)]
        await soon(lambda: len(server.requests) == 20)
        assert not await asked(client, other, timeout_request=0.05)
        assert client._owner._timer is None
        calls.append(asked(client, other))
        await asyncio.sleep(0.05)
        await client.__aexit__(None, None, None)
        assert not any(await asyncio.gather(*calls)) and client._owner._timer is None


async def test_only_the_unused_connections_that_are_needed_are_closed(at_most):
    """20 calls can have 2."""
    at_most(2, 10)
    async with sites(10) as (server, urls), sites() as (new, [url]), AsyncRequest() as client:
        assert all(await asyncio.gather(*[asked(client, there + "?wait=0.1") for there in urls]))
        long = asked(client, url + "?wait=0.3")
        await asyncio.sleep(0.05)
        assert server.connections == 9
        assert all(await asyncio.gather(*[asked(client, url, timeout_request=0.2) for _ in range(20)]))
        assert await long
        await asyncio.sleep(0.05)
        assert (server.connections, new.connections, new.accepted) == (8, 2, 2)


async def test_a_new_https_site_has_its_connections_when_the_others_are_not_used(at_most):
    """They wait to see if it speaks HTTP/2: when it does not, all together."""
    at_most(5, 10)
    async with (sites(10) as (_, urls), sites(tls=True, hold=asyncio.Event()) as (new, [url]),
                AsyncRequest(verify_ssl=False) as client):
        assert all(await asyncio.gather(*[asked(client, there + "?wait=0.1") for there in urls]))
        calls = [asked(client, url) for _ in range(20)]
        await soon(lambda: len(new.requests) == 5)
        new.hold.set()
        assert all(await asyncio.gather(*calls))


async def test_an_async_request_with_more_than_its_part_gives_back_what_it_does_not_use(at_most):
    """The others came later: it closes more than one connection to open one."""
    at_most(2, 10)
    async with sites(10) as (server, urls), sites() as (_, [new]), AsyncRequest() as client:
        assert all(await asyncio.gather(*[asked(client, url + "?wait=0.1") for url in urls]))
        others = [AsyncRequest() for _ in range(4)]
        assert await asked(client, new, timeout_request=1)
        assert server.connections == 1
        del others


async def test_a_redirect_does_not_wait_for_the_rate_limit(server):
    async with AsyncRequest(rate_limit=0.2) as client:
        server.reply = lambda request: (
            (200, [], b"") if request.target == "/end" else (302, ["Location: /end"], b""))
        async with asyncio.timeout(3):
            assert await asked(client, server.url)


async def test_calls_that_redirect_to_each_other_do_not_stop(at_most):
    """Each has the only connection, and wants that of the other."""
    at_most(1, 1)
    async with sites(2) as (server, urls), AsyncRequest() as client:
        other = {url.split("/")[2]: there for url, there in zip(urls, reversed(urls), strict=True)}
        server.reply = lambda request: (
            (302, [f"Location: {other[request.headers['host']]}end"], b"") if request.target == "/" else (200, [], b""))
        assert all(await asyncio.gather(*[asked(client, url, timeout_request=3) for url in urls * 20]))


async def test_the_sites_used_once_are_closed(at_most):
    at_most(2, 5)
    async with sites(30) as (server, urls), AsyncRequest() as client:
        for url in urls:
            assert await asked(client, url)
        await soon(lambda: server.connections == 5)
        assert len(client._owner._sites) == len(client._owner.domain_clients) == 5


async def test_a_connection_not_used_for_30_seconds_is_closed(monkeypatch):
    monkeypatch.setattr(_httpx, "_KEEPALIVE_SECONDS", 0.05)
    async with sites(2) as (server, [first, second]), AsyncRequest() as client:
        await asked(client, first)
        await asyncio.sleep(0.1)
        await asked(client, second)
        await soon(lambda: server.connections == 1)


# ─── nothing is lost ──────────────────────────────────────────────────────


@pytest.mark.parametrize("which", [0, 3], ids=["the first", "one that waits"])
@pytest.mark.parametrize("site", ["http", "https", "http2", "some"])
async def test_a_call_cancelled_at_any_step(at_most, site, which):
    """5 calls and 2 connections. One is cancelled after no step of the event loop, then
    after one, two... until it ends before: the others have their answer."""
    at_most(2, 3)
    kind = Http2Server if site == "http2" else Server
    async with sites(5 if site == "some" else 1, tls=site in ("https", "http2"), kind=kind) as (_, urls):
        for steps in count():
            async with AsyncRequest(verify_ssl=False) as client:
                calls = [asked(client, url) for url in (urls * 5)[:5]]
                for _ in range(steps):
                    await asyncio.sleep(0)
                calls[which].cancel()
                results = await asyncio.gather(*calls, return_exceptions=True)
            if site != "http2":  # with it, a call cancelled as it writes closes the connection of all: httpcore2
                assert all(results[:which] + results[which + 1:]), steps
            assert is_empty(client._owner), steps
            if not isinstance(results[which], asyncio.CancelledError):
                break
        assert steps > 10


async def test_a_client_closed_while_its_calls_wait():
    async with sites(3, hold=asyncio.Event()) as (server, urls), AsyncRequest() as client:
        calls = [asked(client, url) for url in urls * 30]
        await soon(lambda: len(server.requests) == 60)
        await client.__aexit__(None, None, None)
        assert not any(await asyncio.gather(*calls))
        await soon(lambda: is_empty(client._owner))


def test_an_event_loop_after_another():
    """Without `async with`: the connections left open to the site are of the first one."""
    client, port = AsyncRequest(), 0

    async def main(hold=None):
        nonlocal port
        listener = await asyncio.start_server(Server(hold=hold)._handle, "127.0.0.1", port, backlog=1024)
        port = listener.sockets[0].getsockname()[1]
        try:
            async with asyncio.timeout(None if hold is None else 0.2):
                url = f"http://127.0.0.1:{port}/?wait=0.01"
                assert all(await asyncio.gather(*[asked(client, url) for _ in range(50)]))
        finally:
            listener.close()

    asyncio.run(main())
    with pytest.raises(TimeoutError):
        asyncio.run(main(asyncio.Event()))
    asyncio.run(main())


class NoClient:
    async def aclose(self):
        for _ in range(random.randrange(4)):
            await asyncio.sleep(0)


def nobody_waits_for_nothing(owner):
    in_pool = set(owner.domain_clients.values())
    clients = [client for site in owner._sites.values() for client in site.clients]
    assert owner._count == sum(client.connections for client in clients)
    useful = 0
    for site in owner._sites.values():
        there = in_pool.intersection(site.clients)
        used = sum(client.connections for client in site.clients)
        # More if a client had many attempts on HTTP/2, that pass to HTTP/1.1, as another is not closed yet.
        assert used <= _sites._MAX_CONNECTIONS or any(client.connections > 1 for client in site.clients)
        if waiting := sum(not place.done() for place in site.waiting.values()):
            assert not any(client.shared or not client.attempts for client in there)
            most = waiting if site.http1 else int(not there)
            useful += max(0, min(most, _sites._MAX_CONNECTIONS - used))
    if useful:
        excess = min(owner._count - _sites._MAX_CONNECTIONS, sum(_sites._in_all.values()) - _sites._MAX_OF_ALL)
        assert excess >= 0, "there is a free place"
        closing = sum(client.connections for client in clients if client not in in_pool and not client.attempts)
        assert closing >= useful + excess or all(client.attempts for client in in_pool), "one is not used"


@pytest.mark.parametrize("seed", [1, 2, 93])
async def test_nobody_waits_who_could_have_a_connection(at_most, seed):
    """After any step of calls that come, are answered, fail and are cancelled, as others take the connections
    in all and sites pass from HTTP/2 to HTTP/1.1."""
    at_most(4, 10)
    random.seed(seed)
    owner, other = _sites._SitesOwner(NoClient, http2=True), _sites._SitesOwner(NoClient, http2=True)
    urls = [httpx2.URL(f"{scheme}://site{n}/") for n in range(6) for scheme in ("http", "https")]
    http2 = set(urls[1::4])
    steps, calls, wrong = [], [], []

    async def step():
        steps.append(done := asyncio.get_running_loop().create_future())
        await done

    async def may_fail(client, event):
        if random.random() < 0.1:
            owner.sees(client, event, {"exception": httpcore2.ReadError()})
            await step()
            raise httpcore2.ReadError

    async def call(url):
        client = await owner.take(url, attempt := asyncio.timeout_at(None), None)
        try:
            await step()
            await may_fail(client, "connection.connect_tcp.failed")
            if url in http2:
                owner.sees(client, "http2.send_request_headers.complete", {})
            else:
                owner.sees(client, "http11.send_request_headers.started", {"request": SimpleNamespace(method=b"GET")})
                assert client.connections >= min(_sites._MAX_CONNECTIONS, len(client.attempts))
            await step()
            await may_fail(client, "http2.receive_response_headers.failed")
        finally:
            owner.leave(client, attempt)

    def ended(task):
        calls.remove(task)
        if not (task.cancelled() or isinstance(task.exception(), httpcore2.ReadError | None)):
            wrong.append(task.exception())

    for turn in range(3000):
        match random.choices(["calls", "step", "cancel", "others", "protocol"], [3, 12, 1, 0.3, 0.6])[0]:
            case "calls" if len(calls) < (60 if turn % 400 < 200 else 4):  # with 4 some are not used
                url = random.choice(urls)
                new = [asyncio.create_task(call(url)) for _ in range(random.choice([1, 1, 8]))]
                calls += new
                for task in new:
                    task.add_done_callback(ended)
            case "step" if steps:
                done = steps.pop(random.randrange(len(steps)))
                if not done.done():
                    done.set_result(None)
            case "cancel" if calls:
                random.choice(calls).cancel()
            case "others":
                other._counts(random.randrange(11) - other._count)
                owner._serve()  # as it does by itself every 0.1 s
            case "protocol":
                http2 ^= {random.choice(urls[1::2])}
        for _ in range(random.randrange(3)):
            await asyncio.sleep(0)
            nobody_waits_for_nothing(owner)
    while calls:
        for done in steps:
            if not done.done():
                done.set_result(None)
        steps.clear()
        await asyncio.sleep(0)
        nobody_waits_for_nothing(owner)
    await owner.close()
    assert is_empty(owner) and not wrong


# ─── the same as httpx2 with one client ───────────────────────────────────


@pytest.mark.parametrize("location, answers", [
    ("http://user:password@{host}/end", True),  # the credentials are not sent
    ("http://{host}bad/", False), ("mailto:a@b", False), ("ftp://{host}/", False), ("/again", False), ("//{host}/end", True)])
async def test_the_redirects_of_make_request(server, location, answers):
    """The errors in the log too."""
    seen, lines = [], []
    sink = logger.add(lambda line: lines.append(line.record["message"]), level="DEBUG")
    async with AsyncRequest() as client:
        for ask in (client.request, make_request):
            lines.clear()
            server.requests.clear()
            server.reply = lambda request: (
                (200, [], b"") if request.target == "/end" else
                (302, ["Set-Cookie: a=b", f"Location: {location.format(host=request.headers['host'])}"], b""))
            answer = await ask(server.url, max_attempt=1, headers={"Authorization": "mine"}, cookies={"c": "d"})
            assert (answer is not None) == answers
            seen.append((server.requests[:], lines[:]))
    logger.remove(sink)
    assert seen[0] == seen[1]
    await close_shared_client()


async def test_the_proxy_of_the_environment_and_no_proxy(monkeypatch):
    """Of a redirect too."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    async with sites(tls=True) as (behind, [there]), proxy_to(there) as (tunnel, proxy), sites() as (server, [url]):
        monkeypatch.setenv("HTTPS_PROXY", proxy)
        monkeypatch.setenv("HTTP_PROXY", proxy)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        server.reply = lambda request: (302, ["Location: https://site.test/page"], b"")
        async with AsyncRequest(verify_ssl=False) as client:
            assert await asked(client, url)
        assert (len(server.requests), len(behind.requests), tunnel.accepted) == (1, 1, 1)


async def test_through_a_proxy_that_fails_a_site_is_not_lost(monkeypatch):
    """httpcore2 keeps the place of a connection whose handshake fails, for ever."""
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    async with sites(tls=True) as (_, [there]), proxy_to(there, failure="not tls") as (tunnel, proxy):
        monkeypatch.setenv("HTTPS_PROXY", proxy)
        async with AsyncRequest(verify_ssl=False) as client:
            assert not any(await asyncio.gather(*[asked(client, "https://site.test/") for _ in range(100)]))
            tunnel.failure = ""
            start = time.monotonic()
            assert all(await asyncio.gather(*[asked(client, "https://site.test/") for _ in range(40)]))
            assert time.monotonic() - start < 5
