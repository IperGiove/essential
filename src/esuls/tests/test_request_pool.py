"""
The clients make_request keeps, one per domain: which ones it closes, and when.
"""
import asyncio

import pytest

from esuls.request_cli import _httpx, make_request
from esuls.request_cli._state import _req_loop_state


@pytest.fixture
def limits(monkeypatch):
    def set_limits(*, seconds=30.0, clients=100):
        monkeypatch.setattr(_httpx, "_KEEPALIVE_SECONDS", seconds)
        monkeypatch.setattr(_httpx, "_MAX_DOMAIN_CLIENTS", clients)
    return set_limits


def pooled():
    """The domains that have a client, from the least recently used."""
    return [key.removesuffix(":h2:v") + "/" for key in _req_loop_state()["domain_clients"]]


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


async def test_a_call_in_progress_keeps_its_client(server, limits):
    """The wait before a new attempt is part of the call."""
    limits(seconds=0, clients=1)
    server.reply = lambda request: (503 if request.target == "/slow" and server.seen.count("PUT") == 1 else 200, [], b"")
    slow = asyncio.create_task(make_request(server.url + "slow", method="PUT", exception_sleep=0.3, jitter=0))
    while "PUT" not in server.seen:
        await asyncio.sleep(0.01)
    others = [await server.listen() for _ in range(3)]
    for url in others:
        await make_request(url)
        assert pooled() == [server.url, url]
    assert (await slow).status_code == 200
    # The second attempt found the connection of the first.
    assert server.accepted == 1 + len(others)
    await make_request(others[0])
    assert pooled() == [others[0]]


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
    [entry] = _req_loop_state()["domain_clients"].values()
    close = entry.client.aclose

    async def broken_close():
        await close()
        raise OSError("already gone")

    entry.client.aclose = broken_close
    assert (await make_request(await server.listen())).status_code == 200
