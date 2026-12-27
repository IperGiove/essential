"""
The clients make_request keeps, one per domain: which ones it closes, and when.
And how more calls than their connections wait.
"""
import asyncio
import sys
from functools import partial
from types import SimpleNamespace

import httpx
import pytest

from esuls.request_cli import (
    AsyncRequest, _httpx, close_domain_client, close_shared_client, make_request, make_request_cffi,
)
from esuls.request_cli._state import _req_loop_state
from esuls.tests._server import DRIP, Http2Server, Tunnel


@pytest.fixture
def limits(monkeypatch):
    def set_limits(*, seconds=30.0, clients=300, connections=500):
        monkeypatch.setattr(_httpx, "_KEEPALIVE_SECONDS", seconds)
        monkeypatch.setattr(_httpx, "_MAX_DOMAIN_CLIENTS", clients)
        monkeypatch.setattr(_httpx, "_MAX_ALL_CONNECTIONS", connections, raising=False)
    return set_limits


def pooled():
    """The domains that have a client."""
    return [key.removesuffix(":h2:v") + "/" for key in _req_loop_state().domain_clients]


async def open_connections(server, expected):
    """Those the server sees, once it has noticed the closed ones."""
    for _ in range(100):
        if server.connections == expected:
            break
        await asyncio.sleep(0.01)
    return server.connections


async def test_an_idle_domain_is_closed(server, limits):
    limits(seconds=0.05)
    old = [server.url, await server.listen(), await server.listen()]
    for url in old:
        await make_request(url)
    await asyncio.sleep(0.1)
    new = await server.listen()
    await make_request(new)
    assert pooled() == [new]
    assert await open_connections(server, 1) == 1


async def test_a_domain_used_a_moment_ago_keeps_its_connection(server, limits):
    limits()
    other = await server.listen()
    for url in (server.url, other) * 3:
        await make_request(url)
    assert pooled() == [server.url, other]
    assert server.accepted == 2


async def test_over_the_cap_the_least_recently_used_is_closed(server, limits):
    limits(clients=3)
    a, b, c, d, e = server.url, *[await server.listen() for _ in range(4)]
    for url in (a, b, c, a, d, e):
        await make_request(url)
    assert pooled() == [a, d, e]
    assert await open_connections(server, 3) == 3


async def test_over_the_connections_the_least_recently_used_are_closed(server, limits):
    """Those of all the domains together; a domain can have many."""
    limits(connections=4)
    server.hold = SimpleNamespace(wait=partial(asyncio.sleep, 0.05))
    a, b, c, d = server.url, *[await server.listen() for _ in range(3)]
    for url, calls in ((a, 1), (b, 2), (a, 1), (c, 1)):
        await asyncio.gather(*[make_request(url) for _ in range(calls)])
    assert sorted(pooled()) == sorted([a, b, c])
    await make_request(d)
    assert sorted(pooled()) == sorted([a, c, d])
    assert await open_connections(server, 3) == 3
    # Calls in progress can have more, and nothing else is kept; at their end 4 again.
    calls = [asyncio.create_task(make_request(url)) for url in (c, d) for _ in range(3)]
    assert await open_connections(server, 6) == 6
    assert sorted(pooled()) == sorted([c, d])
    await asyncio.gather(*calls)
    assert len(pooled()) == 1
    assert await open_connections(server, 3) == 3


async def test_the_connections_are_counted_again_when_the_site_closes_them(server, limits):
    limits(connections=4)
    server.reply = lambda request: (200, ["Connection: close"], b"")
    urls = [server.url, *[await server.listen() for _ in range(5)]]
    for url in urls:
        await asyncio.gather(*[make_request(url) for _ in range(3)])
    assert sorted(pooled()) == sorted(urls)


async def test_a_connection_is_opened_after_those_that_make_room_are_closed(server, limits, monkeypatch):
    limits(connections=1)
    closed, close = asyncio.Event(), httpx.AsyncClient.aclose

    async def slow_close(client):
        await closed.wait()
        await close(client)

    await make_request(server.url)
    monkeypatch.setattr(httpx.AsyncClient, "aclose", slow_close)
    calls = [asyncio.create_task(make_request(await server.listen())) for _ in range(2)]
    try:
        await asyncio.sleep(0.2)
        assert server.accepted == 1
    finally:
        closed.set()
    assert [(await call).status_code for call in calls] == [200, 200]


OPEN_FILES = """
import asyncio, resource, sys
from loguru import logger
from esuls.request_cli import make_request
logger.remove()
resource.setrlimit(resource.RLIMIT_NOFILE, (1024, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))

async def main():
    some = asyncio.Semaphore(30)
    async def ask(url):
        async with some:
            return await asyncio.gather(*[make_request(url, max_attempt=1) for _ in range(20)])
    answers = await asyncio.gather(*[ask(url) for url in sys.argv[1:]])
    print(sum(answer is None for twenty in answers for answer in twenty))

asyncio.run(main())
"""


async def test_60_domains_with_1024_open_files(server):
    """30 at a time, each with 20 calls at once. With 20 connections kept for each
    there was no file left for the others."""
    resource = pytest.importorskip("resource")
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    try:
        server.hold = SimpleNamespace(wait=partial(asyncio.sleep, 0.05))
        urls = [await server.listen() for _ in range(60)]
        program = await asyncio.create_subprocess_exec(
            sys.executable, "-c", OPEN_FILES, *urls, stdout=asyncio.subprocess.PIPE)
        failed, _ = await program.communicate()
        assert int(failed) == 0
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


async def test_an_attempt_in_progress_keeps_its_client(server, limits):
    limits(seconds=0, clients=1)
    server.hold = asyncio.Event()
    slow = asyncio.create_task(make_request(server.url, max_attempt=1))
    async with asyncio.timeout(5):
        while not server.requests:
            await asyncio.sleep(0.01)
    held, server.hold = server.hold, None
    others = [await server.listen() for _ in range(3)]
    for url in others:
        await make_request(url)
        assert pooled() == [server.url, url]
    held.set()
    assert (await slow).status_code == 200
    assert server.accepted == 1 + len(others)
    await make_request(others[0])
    assert pooled() == [others[0]]


@pytest.mark.parametrize("closed", [False, True])
async def test_a_new_attempt_takes_the_client_there_is(server, limits, closed):
    """That of the attempt before, with its connection, if it was not closed
    meanwhile. The cookies are of the call."""
    server.reply = lambda request: (503 if len(server.requests) == 1 else 200, ["Set-Cookie: a=1"],
                                    request.headers.get("cookie", "").encode())
    limits(clients=1 if closed else 100)
    call = asyncio.create_task(make_request(server.url, exception_sleep=0.2, jitter=0))
    async with asyncio.timeout(5):
        while not server.requests:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    other = await server.listen()
    server.requests.append(None)
    await make_request(other)
    assert pooled() == ([other] if closed else [server.url, other])
    assert (await call).text == "a=1"
    assert server.accepted == (3 if closed else 2)


async def test_calls_together_over_the_cap(server, limits):
    """No call loses its client, and in the end the pool is back to the cap."""
    limits(clients=2)
    urls = [server.url, *[await server.listen() for _ in range(9)]]
    responses = await asyncio.gather(*[make_request(url, max_attempt=1) for url in urls * 5])
    assert all(r is not None and r.status_code == 200 for r in responses)
    await make_request(urls[0])
    assert len(pooled()) == 2


async def test_kept_cookies_outlive_the_client(server, limits):
    limits(clients=1)
    server.reply = lambda request: (200, ["Set-Cookie: user=A; Path=/"], request.headers.get("cookie", "").encode())
    await make_request(server.url, keep_cookies=True)
    await make_request(await server.listen())
    assert server.url not in pooled()
    assert (await make_request(server.url, keep_cookies=True)).text == "user=A"


async def test_a_client_that_fails_to_close_does_not_fail_the_call(server, limits):
    limits(clients=1)
    await make_request(server.url)
    [entry] = _req_loop_state().domain_clients.values()
    close = entry.client.aclose

    async def broken_close():
        await close()
        raise OSError("already gone")

    entry.client.aclose = broken_close
    assert (await make_request(await server.listen())).status_code == 200


async def test_closing_a_domain_while_a_call_closes_its_idle_clients(server, limits):
    """Both have the second client of the domain to close."""
    other = await server.listen()
    await make_request(server.url)
    await make_request(server.url, http2=False)
    limits(clients=1)
    _, response = await asyncio.gather(close_domain_client(server.url), make_request(other))
    assert response.status_code == 200
    assert pooled() == [other]
    assert await open_connections(server, 1) == 1


@pytest.mark.parametrize("client", [make_request, make_request_cffi])
async def test_a_call_that_starts_during_the_closing(server, client):
    """It gets a client of its own, that is not closed under it nor lost, and
    keeps its cookie; the next closing finds them."""
    server.reply = lambda request: (200, ["Set-Cookie: user=A; Path=/"], request.headers.get("cookie", "").encode())
    first, second, third = server.url, await server.listen(), await server.listen()
    for url in (first, second):
        await make_request(url)
        await client(url, keep_cookies=True)
    _, response = await asyncio.gather(close_shared_client(), client(third, keep_cookies=True, max_attempt=1))
    assert response is not None and response.text == ""
    assert (await client(third, keep_cookies=True)).text == "user=A"
    assert await open_connections(server, 1) == 1
    await close_shared_client()
    assert await open_connections(server, 0) == 0


CLOSINGS = ["close_shared_client", "close_domain_client", "AsyncRequest"]


@pytest.mark.parametrize("who", CLOSINGS)
@pytest.mark.parametrize("closings", [1, 2])
async def test_a_client_closed_during_a_call(server, who, closings):
    """Between two attempts: the call goes on, and what it opens after that is
    closed by the next closing or, if there is none, at its end."""
    server.answers = [503] * closings + [200]
    session = AsyncRequest()
    call = asyncio.create_task(
        (session.request if who == "AsyncRequest" else make_request)(server.url, exception_sleep=0.3, jitter=0))
    for attempt in range(1, closings + 1):
        async with asyncio.timeout(5):
            while len(server.requests) < attempt:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        await {"close_shared_client": close_shared_client,
               "close_domain_client": lambda: close_domain_client(server.url),
               "AsyncRequest": lambda: session.__aexit__(None, None, None)}[who]()
        assert await open_connections(server, 0) == 0
        assert not call.done()
    assert (await call).status_code == 200
    assert server.accepted == closings + 1
    assert await open_connections(server, 0) == 0
    owner = session._owner if who == "AsyncRequest" else _req_loop_state()
    assert not owner.domain_clients and not owner.background


async def test_a_client_that_fails_to_close_does_not_leave_the_others_open(server):
    urls = [server.url, await server.listen(), await server.listen()]
    for url in urls:
        await make_request(url)
    first = next(iter(_req_loop_state().domain_clients.values()))
    close = first.client.aclose

    async def broken_close():
        await close()
        raise OSError("already gone")

    first.client.aclose = broken_close
    await close_shared_client()
    assert pooled() == []
    assert await open_connections(server, 0) == 0


@pytest.mark.parametrize("who", ["close_shared_client", "a call that closes the idle ones", "AsyncRequest"])
async def test_a_closing_that_is_cancelled_gets_to_the_end(server, limits, who):
    """Whoever asked for it leaves at its first wait, as at the end of a time
    limit; nobody else has those clients any more."""
    urls = [server.url, *[await server.listen() for _ in range(9)]]
    another = await server.listen()
    session = AsyncRequest()
    for url in urls:
        assert await (session.request(url) if who == "AsyncRequest" else make_request(url))
    limits(clients=1)
    closing = asyncio.create_task(
        close_shared_client() if who == "close_shared_client"
        else session.__aexit__(None, None, None) if who == "AsyncRequest"
        else make_request(another))
    await asyncio.sleep(0)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert await open_connections(server, 0) == 0


# ─── more calls than connections ──────────────────────────────────────────


async def soon(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.001)


async def test_many_calls_at_once(server, comparisons):
    """Each one costs the same as when they are few."""
    responses = await asyncio.gather(*[make_request(server.url, max_attempt=1) for _ in range(300)])
    assert {response.status_code for response in responses} == {200}
    assert sum(comparisons) / 300 < 100


async def test_a_connection_that_is_free_is_for_a_call_that_waits(server):
    """Beyond 10 it was closed, and the call opened another."""
    server.hold = SimpleNamespace(wait=partial(asyncio.sleep, 0.02))  # a site that takes a moment
    responses = await asyncio.gather(*[make_request(server.url, max_attempt=1) for _ in range(60)])
    assert {response.status_code for response in responses} == {200}
    assert server.accepted == 20


@pytest.mark.parametrize("tls", [False, True])
async def test_the_queue_goes_on_as_long_as_the_site_answers(server, tls):
    """However long it is: the last calls wait 1.4 s, with a `timeout_request` of 1 s."""
    server.hold = SimpleNamespace(wait=partial(asyncio.sleep, 0.2))
    url = await server.listen(tls=tls)
    calls = [make_request(url, verify_ssl=False, max_attempt=1, timeout_request=1) for _ in range(160)]
    responses = await asyncio.gather(*calls)
    assert sum(response is None for response in responses) == 0
    assert server.accepted == 20


@pytest.mark.parametrize("attempts, seconds", [(1, 1.5), (3, 6)])
async def test_the_queue_of_a_site_that_never_answers_ends_together(server, attempts, seconds):
    """Not 20 calls at a time, that for 200 would be 10 times `timeout_request`."""
    server.hold = asyncio.Event()
    calls = [make_request(server.url, max_attempt=attempts, exception_sleep=0, timeout_request=0.4) for _ in range(200)]
    start = asyncio.get_running_loop().time()
    assert set(await asyncio.gather(*calls)) == {None}
    assert asyncio.get_running_loop().time() - start < seconds
    server.hold.set()


async def test_the_queue_of_a_site_that_stops_answering_ends(server):
    """`timeout_request` after its last answer, not after the call began."""
    server.answers, loop = [200] * 20 + [DRIP], asyncio.get_running_loop()
    server.hold = SimpleNamespace(wait=partial(asyncio.sleep, 0.3))
    calls = [asyncio.create_task(make_request(server.url, max_attempt=1, timeout_request=0.5, total_timeout=3))
             for _ in range(41)]
    start = loop.time()
    await calls[-1]
    assert 0.9 < loop.time() - start < 2
    for call in calls:
        call.cancel()
    await asyncio.wait(calls)


async def test_a_call_that_waited_sends_the_cookies_received_meanwhile(server):
    server.reply = lambda request: (200, ["Set-Cookie: session=1"], request.headers.get("cookie", "").encode())
    server.hold = asyncio.Event()
    calls = [asyncio.create_task(make_request(server.url, keep_cookies=True, max_attempt=1)) for _ in range(21)]
    assert await settled(server, 20) == 20
    server.hold.set()
    assert [(await call).text for call in calls] == [""] * 20 + ["session=1"]


async def test_a_call_that_had_its_turn_has_no_more_alarms(server):
    errors, loop = [], asyncio.get_running_loop()
    loop.set_exception_handler(lambda loop, context: errors.append(context))
    server.hold = SimpleNamespace(wait=partial(asyncio.sleep, 0.02))
    responses = await asyncio.gather(*[make_request(server.url, max_attempt=1, timeout_request=0.3) for _ in range(40)])
    assert {response.status_code for response in responses} == {200}
    await asyncio.sleep(0.5)
    assert errors == []


async def settled(server, expected):
    """How many requests the server has, some time after it got the `expected` ones."""
    deadline = asyncio.get_running_loop().time() + 2
    while len(server.requests) < expected and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.001)
    await asyncio.sleep(0.02)
    return len(server.requests)


async def test_a_call_that_gives_up_leaves_its_turn(server):
    """At each step of the event loop after a turn is given back, that may already
    be of the call that is cancelled."""
    ask = partial(make_request, server.url, max_attempt=1)
    for steps in range(6):
        server.hold, first = asyncio.Event(), len(server.requests)
        busy = [asyncio.create_task(ask()) for _ in range(20)]
        assert await settled(server, first + 20) - first == 20, f"a turn was lost, {steps}"
        waiting = [asyncio.create_task(ask()) for _ in range(6)]
        await asyncio.sleep(0)
        busy[0].cancel()
        for _ in range(steps):
            await asyncio.sleep(0)
        for call in waiting[:3]:
            call.cancel()
        # One turn is free: the first of the others has it, and nobody else.
        assert await settled(server, first + 21) - first == 21, f"turns after {steps} steps"
        server.hold.set()
        assert [(await call).status_code for call in waiting[3:]] == [200] * 3, steps
        await asyncio.gather(*busy[1:])
    # There are still 20.
    server.hold, first = asyncio.Event(), len(server.requests)
    calls = [asyncio.create_task(ask()) for _ in range(25)]
    assert await settled(server, first + 20) - first == 20
    server.hold.set()
    await asyncio.gather(*calls)


@pytest.mark.parametrize("before, proxied", [(0, False), (1, False), (1, True)])
async def test_with_http2_one_connection_carries_them_all(monkeypatch, before, proxied):
    """Up to 100 at once, whether the first ones come together or one is alone.
    Through a proxy, once it has answered."""
    server = Http2Server()
    url = await server.listen(tls=True)
    tunnel = Tunnel(int(url.rsplit(":", 1)[1].strip("/")))
    if proxied:
        monkeypatch.setenv("HTTPS_PROXY", await tunnel.listen())
    ask = partial(make_request, "https://site.test/" if proxied else url, verify_ssl=False, max_attempt=1)
    for _ in range(before):
        assert (await ask()).status_code == 200
    server.hold = asyncio.Event()
    calls = [asyncio.create_task(ask()) for _ in range(100)]
    assert await settled(server, before + 100) == before + 100
    assert (server.accepted, tunnel.accepted) == (1, int(proxied))
    server.hold.set()
    assert {(await call).status_code for call in calls} == {200}
    await close_shared_client()
    if proxied:
        tunnel.close()
    server.close()


@pytest.mark.parametrize("streams", [1, 2, 10])
async def test_with_http2_through_a_proxy_and_few_requests_at_a_time(monkeypatch, streams):
    """A connection that has just been made does not know yet how many it can carry:
    who waited for a turn goes to it after the first answer."""
    server = Http2Server(streams=streams, hold=SimpleNamespace(wait=partial(asyncio.sleep, 0.02)))
    url = await server.listen(tls=True)
    tunnel = Tunnel(int(url.rsplit(":", 1)[1].strip("/")))
    monkeypatch.setenv("HTTPS_PROXY", await tunnel.listen())
    calls = [make_request("https://site.test/", "POST", verify_ssl=False, max_attempt=1) for _ in range(100)]
    responses = await asyncio.gather(*calls)
    assert sum(response is None for response in responses) == 0
    assert len(server.requests) == 100
    await close_shared_client()
    tunnel.close()
    server.close()


async def test_with_http2_the_wait_for_a_place_has_no_limit(monkeypatch):
    """Of the calls beyond 100: `timeout_request` is for a connection, and they
    have one. With as many as ours, slow answers, they would fail."""
    server = Http2Server(hold=asyncio.Event())
    ask = partial(make_request, await server.listen(tls=True), "POST", verify_ssl=False, max_attempt=1)
    calls = [asyncio.create_task(ask(timeout_request=60)) for _ in range(100)]
    await soon(lambda: len(server.requests) == 100)
    last = [asyncio.create_task(ask(timeout_request=0.2)) for _ in range(30)]
    await asyncio.sleep(0.5)
    assert not any(call.done() for call in last)
    server.hold.set()
    assert {(await call).status_code for call in [*calls, *last]} == {200}
    await close_shared_client()
    server.close()
