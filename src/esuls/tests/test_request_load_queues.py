"""Loads as those of test_request_load.py: more calls to a site than connections."""
import asyncio

import pytest

from esuls.tests._run_load import files_for_the_servers, nobody_failed, proxy_to, run, sites  # noqa: F401
from esuls.tests._server import Http2Server


async def test_the_queue_of_a_site_that_is_slow_to_connect_and_to_answer():
    """Each of the two takes less than `timeout_request`, together they take more."""
    async with sites(tls=True, handshake=0.6) as (_, [url]):
        result = await run("bursts", urls=[f"{url}?wait=0.5"], calls=22, asked={"timeout_request": 0.9},
                           verify_ssl=False)
        assert nobody_failed(result), result


async def test_a_site_that_redirects_to_one_that_speaks_another_protocol():
    """The first speaks HTTP/1.1 only, the second HTTP/2 only."""
    async with sites(tls=True) as (server, [url]), sites(tls=True, kind=Http2Server) as (_, [place]):
        server.reply = lambda request: (302, [f"Location: {place}"], b"")
        result = await run("bursts", urls=[url], calls=100, verify_ssl=False)
        assert nobody_failed(result), result


async def test_with_http2_100_calls_are_in_progress_at_once():
    """None waits for the others to end, that can take long."""
    async with sites(tls=True, kind=Http2Server, hold=asyncio.Barrier(100)) as (_, urls):
        result = await run("bursts", urls=urls, calls=100, asked={"timeout_request": 10}, verify_ssl=False)
        assert nobody_failed(result), result


@pytest.mark.parametrize("where", ["http", "http proxy", "https proxy"])
async def test_the_calls_to_a_site_that_never_answers_fail_together(where):
    """200 calls, 20 at a time, would be 10 times `timeout_request`."""
    async with (sites(hold=asyncio.Event()) as (_, [url]), proxy_to(url, failure="silent") as (_, tunnel)):
        site, client = {"http": (url, {}),
                        "http proxy": ("http://site.test/", {"kind": "Client", "proxy": url}),
                        "https proxy": ("https://site.test/", {"kind": "Client", "proxy": tunnel})}[where]
        result = await run("bursts", urls=[site], calls=200, asked={"timeout_request": 0.8}, **client)
        assert (result.failed, result.left) == (200, 0), result
        assert result.seconds < 5, result


async def test_sites_that_never_answer_do_not_stop_the_others():
    """Nor do their connections, that are 600."""
    async with sites(30, hold=asyncio.Event()) as (_, silent), sites(20) as (_, urls):
        assert nobody_failed(result := await run("beside", silent=silent, urls=urls, calls=20)), result


async def test_an_https_site_that_never_answers_does_not_stop_the_others_of_an_async_request():
    """The calls to that site wait for one connection only."""
    async with sites(hold=asyncio.Event()) as (_, [silent]), sites(5, tls=True) as (_, urls):
        result = await run("beside", silent=[silent.replace("http:", "https:")], urls=urls * 4, calls=40,
                           kind="AsyncRequest", verify_ssl=False)
        assert nobody_failed(result), result


async def test_http2_through_a_proxy_loses_no_call():
    async with sites(tls=True, kind=Http2Server, streams=10) as (_, [url]), proxy_to(url) as (_, proxy):
        for _ in range(5):
            result = await run("bursts", urls=["https://site.test/?wait=0.02"], calls=100, kind="Client", proxy=proxy,
                               verify_ssl=False)
            assert nobody_failed(result), result


@pytest.mark.parametrize("tls", [False, True])
async def test_a_site_that_redirects_to_one_of_http2_loses_no_call(tls):
    """httpcore 1.0.9 closed a connection that it had just given to a call."""
    async with sites(tls=tls) as (server, [url]), sites(tls=True, kind=Http2Server) as (_, [place]):
        server.reply = lambda request: (302, [f"Location: {place}?wait=0.05"], b"")
        for _ in range(2):
            result = await run("bursts", urls=[url + "?wait=0.05"], calls=300 if tls else 100, verify_ssl=False)
            assert nobody_failed(result), result


async def test_many_calls_at_once_do_not_stop_the_event_loop():
    """1000 to one site, or to 100 with one AsyncRequest: not more than with a client for each
    of the 100, where none waits. With httpcore 1.0.9 it was 6 times as much, for seconds."""
    async with sites(100) as (_, urls):
        urls = [url + "?wait=0.1" for url in urls]
        usual = await run("bursts", urls=urls, domains=100, calls=10)
        for result in (await run("bursts", urls=urls[:1], calls=1000),
                       await run("bursts", urls=urls, domains=100, calls=10, kind="AsyncRequest")):
            assert nobody_failed(result) and result.stop < 2 * usual.stop, (result, usual)


async def test_an_async_request_does_not_have_20_calls_in_progress_only():
    """600 calls of 0.5 s to 100 sites: 20 at a time would be 15 s."""
    async with sites(100) as (_, urls):
        result = await run("bursts", urls=[url + "?wait=0.5" for url in urls], domains=100, calls=6,
                           kind="AsyncRequest")
        assert nobody_failed(result) and result.files < 120 and result.seconds < 10, result


async def test_an_async_request_on_many_https_sites_does_not_stop_the_event_loop():
    """1000 calls to 200. If all of them waited in httpcore2, that looks at all at each step, it was 8 s."""
    async with sites(200, tls=True) as (_, urls):
        result = await run("bursts", urls=[url + "?wait=0.1" for url in urls], domains=200, calls=5,
                           kind="AsyncRequest", verify_ssl=False)
        assert nobody_failed(result) and result.stop < 3, result


async def test_many_async_requests_at_once_on_many_sites():
    """30, with a call to each site: 1800, that are not all in progress. Three have 80 connections, the others 20."""
    async with sites(60) as (_, urls):
        result = await run("sessions", urls=[url + "?wait=0.3" for url in urls], owners=30, kind="AsyncRequest")
        assert nobody_failed(result), result


@pytest.mark.parametrize("tls", [False, True])
async def test_the_calls_that_wait_take_the_connections_that_become_free(tls):
    """With httpcore 1.0.9 each made its own."""
    async with sites(tls=tls) as (server, [url]):
        result = await run("bursts", urls=[url + "?wait=0.05"], calls=400, verify_ssl=False)
        assert nobody_failed(result) and server.accepted <= 40, (result, server.accepted)
