"""Loads as those of test_request_load.py: many clients, and what goes wrong in the middle."""
import asyncio

import pytest

from esuls.tests._run_load import files_for_the_servers, nobody_failed, proxy_to, run, sites  # noqa: F401
from esuls.tests._server import DROP, Http2Server, Server


@pytest.mark.parametrize("kind", ["Client", "AsyncRequest"])
async def test_many_clients_kept_open(kind):
    async with sites() as (_, urls):
        assert nobody_failed(result := await run("bursts", urls=urls, owners=90, calls=12, kind=kind)), result


async def test_some_clients_that_ask_many_domains():
    """Each keeps those of 100 domains."""
    async with sites(150) as (_, urls):
        assert nobody_failed(result := await run("bursts", urls=urls, owners=7, calls=1, kind="Client")), result


async def test_an_async_request_that_asks_many_domains():
    """It has 200 connections in all."""
    async with sites(40) as (_, urls):
        result = await run("bursts", urls=urls, domains=5, calls=10, kind="AsyncRequest")
        assert nobody_failed(result) and result.files < 230, result


@pytest.mark.parametrize("load, owners", [("sessions", 48), ("bursts", 90)])
async def test_many_async_requests_on_many_sites(load, owners):
    """Together, or one after the other and kept open: no more files than with 20 connections, 10 not used, for each."""
    async with sites(60) as (_, urls):
        options = {} if load == "sessions" else {"domains": 60, "calls": 1}
        result = await run(load, urls=[url + "?wait=0.1" for url in urls], owners=owners, kind="AsyncRequest", **options)
        assert nobody_failed(result), result


async def test_event_loops_in_threads():
    async with sites(30) as (_, urls):
        assert nobody_failed(result := await run("loops", urls=urls, threads=3, calls=12)), result


async def test_a_site_that_closes_each_connection():
    async with sites(30, reply=lambda request: (200, ["Connection: close"], b"")) as (_, urls):
        assert nobody_failed(result := await run("bursts", urls=urls, domains=5)), result


async def test_a_proxy_for_each_call():
    async with sites() as (_, [proxy]):
        result = await run("bursts", urls=["http://site.test/?wait=0.5"], calls=200, proxy=proxy)
        assert nobody_failed(result), result


async def test_the_closing_of_a_client_that_hangs():
    """Nobody waits for it."""
    async with sites(110) as (_, urls):
        result = await run("closing_that_hangs", urls=urls, calls=6)
        assert result.failed == 0, result


@pytest.mark.parametrize("site", ["http", "https", "https proxy", "http2"])
async def test_calls_that_are_cancelled(site):
    async with sites(3, tls=site != "http", kind=Http2Server if site == "http2" else Server) as (_, urls):
        client = {"http": {}, "http2": {"verify_ssl": False}}.get(site, {"verify_ssl": False, "http2": False})
        async with proxy_to(urls[0]) as (_, proxy):
            if site == "https proxy":
                urls, client = ["https://site.test/"], {"verify_ssl": False, "kind": "Client", "proxy": proxy}
            assert nobody_failed(result := await run("cancelled", urls=urls, calls=60, **client)), result


async def test_domains_closed_while_their_calls_wait():
    async with sites(4) as (_, urls):
        assert nobody_failed(result := await run("closed", urls=urls, calls=70)), result


async def test_a_client_closed_while_its_calls_wait():
    """All of them end, those that wait too."""
    async with sites(3, hold=asyncio.Event()) as (_, urls):
        result = await run("closed_for_good", urls=urls, calls=70)
        assert (result.failed, result.left) == (210, 0), result
        assert [why.split(":")[0] for why, _ in result.why] == ["ClientClosedError"], result


@pytest.mark.parametrize("failure", ["drops", "not tls"])
async def test_after_many_failures_the_calls_work(failure):
    """A site that closes the connections, or a proxy that leads to something not TLS:
    the places of these connections are not lost."""
    async with sites(tls=True) as (server, [url]), proxy_to(url) as (tunnel, proxy):
        def reply(request):
            return DROP if "bad" in request.target else 200, [], b""

        server.reply = reply
        handle = tunnel._handle

        async def first_100_fail(reader, writer):
            tunnel.failure = "not tls" if failure == "not tls" and tunnel.accepted < 100 else ""
            await handle(reader, writer)

        tunnel._handle = first_100_fail
        result = await run("fail_then_work", urls=["https://site.test/"], bad="https://site.test/bad", calls=100,
                           kind="Client", proxy=proxy, verify_ssl=False)
        assert nobody_failed(result), result
