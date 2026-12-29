"""
The clients of make_request and AsyncRequest: how many calls go at once, when
their connections are closed, and the proxy of HTTPS_PROXY.

The closing of idle clients and of those over the cap is in test_request_pool.py,
with smaller numbers; here are the numbers themselves. HTTP_PROXY is in
test_request_cookies.py, test_the_proxy_of_the_environment_is_used.
"""
import asyncio
import random
import re
from contextlib import asynccontextmanager
from functools import partial
from itertools import count
from types import SimpleNamespace

import httpcore2
import pytest
from h2.config import H2Configuration
from h2.connection import H2Connection
from loguru import logger

from esuls.request_cli import (
    AsyncRequest,
    Client,
    NetworkError,
    Retry,
    _httpx,
    _sites,
    close_domain_client,
    make_request,
    make_request_cffi,
)
from esuls.request_cli._state import _req_loop_state
from esuls.tests._run_load import sites
from esuls.tests._server import DRIP, Http2Server


def pooled():
    """The domains that have a client, one for each variant."""
    return [key.rsplit(":", 2)[0] + "/" for key in _req_loop_state().domain_clients]


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


# ─── close_domain_client ──────────────────────────────────────────────────


async def test_close_domain_client_closes_every_client_of_the_domain(server):
    other = await server.listen()
    for options in ({}, {"http2": False}, {"verify_ssl": False}):
        await make_request(server.url, **options)
    await make_request(other)
    await close_domain_client(server.url + "any/path")
    assert pooled() == [other]
    await until(lambda: server.connections == 1)
    assert (await make_request(server.url)).status_code == 200


async def test_close_domain_client_of_one_protocol(server):
    for http2 in (True, False):
        await make_request(server.url, http2=http2)
    await close_domain_client(server.url, http2=False)
    assert [key.rsplit(":", 2)[1] for key in _req_loop_state().domain_clients] == ["h2"]
    await until(lambda: server.connections == 1)


async def test_close_domain_client_during_a_call(server):
    """After each step of the event loop: the attempt ends as if its connection
    was lost, also if it was being made, and nothing is left open."""
    for steps in range(40):
        call = asyncio.create_task(make_request(server.url, max_attempt=2, exception_sleep=0))
        for _ in range(steps):
            await asyncio.sleep(0)
        await close_domain_client(server.url)
        assert (await call).status_code == 200, steps
        await close_domain_client(server.url)
        await until(lambda: not server.connections)


async def test_close_domain_client_keeps_the_cookies(server):
    server.reply = lambda request: (200, ["Set-Cookie: user=A; Path=/"], request.headers.get("cookie", "").encode())
    await make_request(server.url, keep_cookies=True)
    await close_domain_client(server.url)
    assert (await make_request(server.url, keep_cookies=True)).text == "user=A"


# ─── 30 s and 100 domains ─────────────────────────────────────────────────


@pytest.fixture
def clock(monkeypatch):
    """The time the pool goes by, moved by hand."""
    now = SimpleNamespace(seconds=1000.0)
    for module in (_httpx, _sites):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now.seconds))
    return now


async def test_a_client_is_closed_after_30_seconds_unused(server, clock):
    second, third = await server.listen(), await server.listen()
    await make_request(server.url)
    clock.seconds += 29.9
    await make_request(second)
    assert pooled() == [server.url, second]
    clock.seconds += 0.1
    await make_request(third)
    assert pooled() == [second, third]


async def test_100_domains_keep_their_client(server, clock):
    urls = [server.url, *[await server.listen() for _ in range(100)]]
    for url in urls[:100]:
        await make_request(url)
    assert pooled() == urls[:100]
    await make_request(urls[100])
    assert pooled() == urls[1:]


# ─── 20 connections ───────────────────────────────────────────────────────


@asynccontextmanager
async def twenty_busy(server, call):
    """20 calls that never get the end of their body; the next one gets 200."""
    server.answers = [DRIP] * 20 + [200]
    busy = [asyncio.create_task(call(server.url, max_attempt=1, total_timeout=None))
            for _ in range(20)]
    try:
        await until(lambda: len(server.seen) == 20)
        yield busy
    finally:
        for task in busy:
            task.cancel()
        await asyncio.gather(*busy, return_exceptions=True)


@pytest.fixture(params=["make_request", "AsyncRequest"])
async def pool(request, server):
    if request.param == "make_request":
        yield make_request
    else:
        async with AsyncRequest() as client:
            yield client.request


async def test_the_21st_call_waits_for_a_connection(server, pool):
    async with twenty_busy(server, pool) as busy:
        last = asyncio.create_task(pool(server.url, max_attempt=1, timeout_request=10))
        await asyncio.sleep(0.2)
        assert not last.done() and len(server.seen) == 20
        busy[0].cancel()
        async with asyncio.timeout(5):
            assert (await last).status_code == 200


async def test_the_21st_call_fails_after_timeout_request(server, pool):
    lines = []
    sink = logger.add(lines.append, level="DEBUG")
    try:
        async with twenty_busy(server, pool):
            start = asyncio.get_running_loop().time()
            async with asyncio.timeout(5):
                assert await pool(server.url, max_attempt=1, timeout_request=0.3) is None
            assert 0.3 <= asyncio.get_running_loop().time() - start
            assert len(server.seen) == 20
    finally:
        logger.remove(sink)
    assert any("PoolTimeout" in line for line in lines)


# ─── HTTPS_PROXY ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("client", [make_request, make_request_cffi])
async def test_https_goes_through_the_proxy_of_the_environment(server, client, monkeypatch):
    """The server is the proxy. It refuses the tunnel: what counts is that it
    was asked for one."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("HTTPS_PROXY", server.url)
    server.answers = [403]
    assert await client("https://site.test/page", max_attempt=1) is None
    assert [(r.method, r.target) for r in server.requests] == [("CONNECT", "site.test:443")]


async def test_a_cancelled_call_does_not_stop_the_others_on_its_http2_connection():
    """Cancelled as it begins the connection, after no step of the event loop, then after one, two...
    httpcore2 closes it, and gives an error of h2 to a call that waited for it."""
    async with sites(tls=True, kind=Http2Server) as (_, [url]):
        for steps in count():
            async with AsyncRequest(verify_ssl=False) as client:
                first, *others = [asyncio.create_task(client.request(url, exception_sleep=0.001)) for _ in range(5)]
                for _ in range(steps):
                    await asyncio.sleep(0)
                first.cancel()
                assert all(await asyncio.gather(*others)), steps
                if not (await asyncio.wait([first]))[0].pop().cancelled():
                    break
        assert steps > 10


@pytest.mark.parametrize("method, sent", [("GET", 3), ("POST", 1)])
async def test_a_body_that_breaks_http2_is_a_failure_of_the_network(method, sent):
    """It is shorter than the site said: httpcore2 lets the error of h2 through, once it has the headers."""
    from h2.events import RequestReceived

    class Short(Http2Server):
        async def _handle(self, reader, writer):
            http2 = H2Connection(H2Configuration(client_side=False))
            http2.initiate_connection()
            while data := await reader.read(65536):
                for event in http2.receive_data(data):
                    if isinstance(event, RequestReceived):
                        self.requests.append(event)
                        http2.send_headers(event.stream_id, [(":status", "200"), ("content-length", "100")])
                        writer.write(http2.data_to_send())
                        await asyncio.sleep(0.05)
                        http2.send_data(event.stream_id, b"{}", end_stream=True)
                writer.write(http2.data_to_send())
            writer.close()

    async with sites(tls=True, kind=Short) as (server, [url]), AsyncRequest(verify_ssl=False) as client:
        assert await client.request(url, method, exception_sleep=0.001) is None
        assert len(server.requests) == sent


# ─── headers that HTTP/2 does not allow ───────────────────────────────────


@pytest.mark.parametrize("wrong", [
    {"TE": "gzip"}, {"": "1"}, {"X-A": "a\nb"}, {"X A": "1"}, {"Content-Length": "abc"}, {"Content-Length": "-1"},
], ids=["te", "empty name", "line break", "space in a name", "length", "length less than 0"])
@pytest.mark.parametrize("who", ["make_request", "Client", "AsyncRequest"])
async def test_a_call_with_a_wrong_header_fails_alone(who, wrong):
    """The first call of all is a wrong one, and the others go with it on the connection that it opens."""
    async with (sites(tls=True, kind=Http2Server) as (server, [url]), AsyncRequest(verify_ssl=False) as several,
                Client(verify_ssl=False, retry=Retry(attempts=1), total_timeout=10) as client):
        ask = {"make_request": partial(make_request, verify_ssl=False, max_attempt=1, total_timeout=10),
               "Client": client.get, "AsyncRequest": partial(several.request, max_attempt=1, total_timeout=10)}[who]
        for _ in range(2):
            wrongs, good = [], []
            for i in range(20):
                wrongs.append(asyncio.ensure_future(ask(url, headers={"X-New": "one", **wrong})))
                good.append(asyncio.ensure_future(ask(url, headers={"X-New": str(i)})))
            assert all(await asyncio.gather(*good))
            assert {type(e) for e in await asyncio.gather(*wrongs, return_exceptions=True)} == {
                NetworkError if who == "Client" else type(None)}
        assert sorted(request.headers["x-new"] for request in server.requests) == sorted([*map(str, range(20))] * 2)
        assert server.accepted == 1


async def test_a_site_of_http1_is_sent_the_header_that_http2_refuses():
    async with sites(tls=True) as (server, [url]), Client(verify_ssl=False) as client:
        assert await client.get(url, headers={"TE": "gzip"})
        assert server.requests[0].headers["te"] == "gzip"


@pytest.mark.parametrize("options, says", [
    ({"headers": {"": "1"}}, "Illegal header name b''"),
    ({"headers": {"X A": "1"}}, "Illegal header name b'X A'"),
    ({"headers": {"X-A": "a\r\nb"}}, r"Illegal header value b'a\r\nb'"),
    ({"cookies": {"a": "b\nc"}}, r"Illegal header value b'a=b\nc'"),
])
@pytest.mark.parametrize("site", [{}, {"kind": Http2Server}], ids=["http1", "http2"])
async def test_a_wrong_header_is_the_same_error_with_http1_and_http2(site, options, says):
    async with sites(tls=True, **site) as (server, [url]), Client(verify_ssl=False, retry=Retry(attempts=1)) as client:
        with pytest.raises(NetworkError) as raised:
            await client.get(url, **options)
        assert says in str(raised.value) and not server.requests


async def test_the_spaces_around_a_header_are_no_error_with_http2():
    """h2 takes them off: a token read from a file has a line break at its end."""
    async with sites(tls=True, kind=Http2Server) as (server, [url]), Client(verify_ssl=False) as client:
        assert await client.get(url, headers={" X-A ": " token\n"})
        assert server.requests[0].headers["x-a"] == "token"


def _with_h2(method, headers):
    """Whether h2 sends them, as httpcore2 gives them to it, and h2 as a site takes them."""
    site, client = H2Connection(H2Configuration(client_side=False, header_encoding=None)), H2Connection()
    client.initiate_connection()
    try:
        client.send_headers(1, [(b":method", method), (b":authority", b"site.test"), (b":scheme", b"https"),
                                (b":path", b"/"), *(h for h in headers if h[0].lower() != b"host")])
        site.receive_data(client.data_to_send())
    except Exception:
        return False
    return True


def test_what_h2_refuses_is_refused_before():
    """And nothing else. If a new h2 refuses more, and this fails, `_check_http2_headers` has to refuse it too: h2
    does it too late."""
    draw = random.Random(1)
    names = [b"te", b"TE", b" Te ", b"host", b" Host", b"x-a", b"connection", b"upgrade", b"transfer-encoding",
             b"", b" ", b":", b":path", b" :authority", b":status", b":protocol", b":x", b"content-length"]
    values = [b"", b" ", b"trailers", b" Trailers ", b"gzip", b"trailers, gzip", b"site.test", b"5", b"-1", b"a; b=c",
              b"a\tb", b"a\0b", b"\xe8", b"x" * 1200, b"0", b" 007 "]

    def ours_alone(name, value):
        """What h2 takes, or takes off, and is refused all the same."""
        bare = name.strip().lower()
        return (bare == b"host" != name.lower() or bare == b"content-length" and not value.strip().isdigit()
                or bare in (b"host", b"connection", b"upgrade", b"transfer-encoding")
                and re.search(rb"[\0\r\n]", value.strip()))

    def some(known):
        return draw.choice(known) if draw.random() < 0.7 else bytes(
            draw.choice([draw.randrange(256), draw.randrange(97, 123)]) for _ in range(draw.randrange(5)))

    taken = 0
    for _ in range(5_000):
        method = draw.choice([b"GET", b"POST", b"HEAD", b"OPTIONS", b"CONNECT"])
        headers = [(some(names), some(values)) for _ in range(draw.randrange(1, 4))]
        request = httpcore2.Request(method, "https://site.test/", headers=[(b"Host", b"site.test"), *headers])
        try:
            _httpx._check_http2_headers(request)
        except httpcore2.LocalProtocolError:
            assert (method == b"CONNECT" or any(ours_alone(*header) for header in headers)
                    or not _with_h2(method, headers)), (method, headers)
            continue
        assert _with_h2(method, headers), (method, headers)
        taken += 1
    assert taken > 500
