"""
Every client fails in the same way: None at once for a request that cannot
succeed, an exception for a mistake in the call, another attempt for a failure
of the network. Chromium is a real one, as Playwright tells its errors apart
only by their text; without it those tests are skipped.
"""
import asyncio
import gc
import os
import socket
import subprocess
import sys
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx2
import pytest
import pytest_asyncio
from loguru import logger

from esuls.request_cli import (
    AsyncRequest, Client, ClientClosedError, NetworkError, RequestError, Retry, TotalTimeoutError,
    close_domain_client, close_shared_client, make_request, make_request_cffi, make_request_playwright,
)
from esuls.request_cli._playwright import _hide_headless
from esuls.request_cli._httpx import _USER_AGENT
from esuls.request_cli._state import _req_loop_state
from esuls.tests._server import DRIP, DROP, Tunnel


async def _async_request(url, verify_ssl=True, **kwargs):
    async with AsyncRequest(verify_ssl) as client:
        return await client.request(url, **kwargs)


async def _playwright(url, **kwargs):
    return await make_request_playwright(url, wait_seconds=0, timeout_request=5, **kwargs)


def clients(*functions):
    names = {make_request: "make_request", _async_request: "AsyncRequest",
             make_request_cffi: "cffi", _playwright: "playwright"}
    return pytest.mark.parametrize("client", functions, ids=[names[f] for f in functions])


every = clients(make_request, _async_request, make_request_cffi, _playwright)
no_browser = clients(make_request, _async_request, make_request_cffi)
on_httpx = clients(make_request, _async_request)
AGAIN = {"max_attempt": 3, "exception_sleep": 0, "jitter": 0}


@pytest_asyncio.fixture
async def chromium(request):
    """Skips the tests of Playwright where its browser is not installed."""
    if request.node.callspec.params.get("client", _playwright) is not _playwright:
        return
    from playwright.async_api import Error

    from esuls.request_cli._playwright import _get_playwright_browser
    try:
        await _get_playwright_browser(_req_loop_state())
    except Error as e:
        if "Executable doesn't exist" not in str(e):
            raise
        pytest.skip("Chromium is not installed: playwright install chromium")


@pytest.fixture
def warnings():
    lines = []
    sink = logger.add(lambda line: lines.append(line.record["message"]), level="WARNING")
    yield lines
    logger.remove(sink)


@every
@pytest.mark.parametrize("url", [
    "ftp://127.0.0.1/x", "file:///etc/hostname", "data:text/html,x", "javascript:void(0)", "mailto:a@site.test",
    "", "/page", "//127.0.0.1/page", "127.0.0.1", "http://", "https:///page",
    "http://[bad", "http://[bad]/", "http://127.0.0.1:99999/", "http://127.0.0.1:0/", "http://127.0.0.1:port/", "http://127.0.0.1/\ud800",
])
async def test_a_url_that_cannot_be_requested(client, url, warnings):
    """Whoever takes URLs from a page must not have to look at them first; and
    curl and Chromium would open a file of this machine."""
    async with asyncio.timeout(20):
        assert await client(url, force_response=True, **AGAIN) is None
    assert len(warnings) == 1 and repr(url) in warnings[0]


@clients(make_request, _async_request, _playwright)
async def test_a_url_that_only_the_library_refuses(client, chromium, warnings):
    assert await client("http://999.1.1.1/", **AGAIN) is None
    assert len(warnings) == 1 and "http://999.1.1.1/" in warnings[0]


@on_httpx
async def test_a_name_that_the_rules_for_international_ones_refuse(client, server, monkeypatch):
    """Some are in use, as those with an emoji: they are asked for as any other."""
    real, asked = socket.getaddrinfo, []

    def resolver(host, *args, **kwargs):
        asked.append(host if isinstance(host, str) else host.decode())
        return real("127.0.0.1", *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    url = server.url.replace("127.0.0.1", "xn--ls8h.test")
    assert (await client(url, **AGAIN)).status_code == 200
    assert "xn--ls8h.test" in asked and server.requests[0].headers["host"].startswith("xn--ls8h.test:")


@every
async def test_a_redirect_loop(client, server, chromium, warnings):
    server.reply = lambda request: (302, ["Location: /loop"], b"")
    assert await client(server.url + "start", **AGAIN) is None
    assert [r.target for r in server.requests].count("/start") == 1
    assert len(warnings) == 1


@no_browser
async def test_a_redirect_to_another_protocol(client, server):
    """curl would go on by FTP."""
    server.reply = lambda request: (302, ["Location: ftp://127.0.0.1/x"], b"")
    assert await client(server.url, **AGAIN) is None
    assert len(server.requests) == 1


@every
async def test_a_lost_connection_is_tried_again(client, server, chromium):
    server.answers = [DROP, DROP, 200]
    assert (await client(server.url, **AGAIN)).status_code == 200
    assert len(server.requests) == 3


@no_browser
@pytest.mark.parametrize("mistake, error", [
    ({"json_data": {"a": {1}}}, TypeError),
    ({"json_data": {"a": float("nan")}}, ValueError),
    ({"data": 5}, TypeError),
], ids=["json", "nan", "data"])
async def test_a_mistake_in_the_call_raises(client, server, mistake, error):
    with pytest.raises(error):
        await client(server.url, method="PUT", **mistake, **AGAIN)
    assert not server.requests


class _Headers(Mapping):
    """A Mapping has no `copy`."""
    def __getitem__(self, name):
        return {"X-A": "1"}[name]

    def __iter__(self):
        return iter(["X-A"])

    def __len__(self):
        return 1


@pytest.mark.parametrize("client", [make_request, _async_request], ids=["make_request", "AsyncRequest"])
@pytest.mark.parametrize("add_user_agent", [False, True])
@pytest.mark.parametrize("headers, sent", [
    (_Headers(), "1"),
    ([("X-A", "1"), ("X-A", "2")], "1, 2"),
    ({"X-A": "1"}, "1"),
], ids=["Mapping", "pairs", "dict"])
async def test_headers_that_are_not_a_dict(client, server, headers, sent, add_user_agent):
    await client(server.url, headers=headers, add_user_agent=add_user_agent)
    assert server.requests[0].headers["x-a"] == sent
    assert (server.requests[0].headers["user-agent"] == _USER_AGENT) is add_user_agent


@on_httpx
async def test_the_headers_that_a_site_sees(client, server):
    """It can tell the clients by them. If a new httpx2 changes them, somebody has to know."""
    await client(server.url)
    assert list(server.requests[0].headers.items()) == [
        ("host", server.url.removeprefix("http://").rstrip("/")), ("accept", "*/*"),
        ("accept-encoding", "gzip, deflate"), ("connection", "keep-alive"),
        ("user-agent", f"python-httpx2/{httpx2.__version__}")]


@every
async def test_a_url_that_is_not_text_raises(client):
    with pytest.raises(TypeError, match="url"):
        await client(None, **AGAIN)


@on_httpx
@pytest.mark.parametrize("body, found", [
    (b'{"key": null}', True), (b'{"other": 1}', False),
    (b"5", False), (b"null", False), (b'"the key"', False), (b'["key"]', False),
])
async def test_the_key_is_looked_for_in_an_object(client, server, body, found):
    server.body = body
    response = await client(server.url, json_response=True, json_response_check="key", **AGAIN)
    assert (response is not None) is found
    assert await client(server.url, json_response=True, **AGAIN) is not None
    assert len(server.requests) == 2


@no_browser
@pytest.mark.parametrize("charset", ["wrong", "\xe8", "base64", "idna", "undefined"])
async def test_a_charset_that_is_not_one(client, server, charset):
    server.reply = lambda request: (200, [f"Content-Type: text/html; charset={charset}"], b"caff\xe8")
    assert (await client(server.url, **AGAIN)).text == "caff\ufffd"
    assert len(server.requests) == 1


@no_browser
async def test_a_cookie_that_is_not_text(client, server):
    server.reply = lambda request: (
        (302, ["Set-Cookie: \xe8=1", "Set-Cookie: good=1", "Location: /next"], b"") if request.target == "/"
        else (200, [], request.headers.get("cookie", "").encode()))
    assert "good=1" in (await client(server.url, **AGAIN)).text


@no_browser
@pytest.mark.parametrize("place", ["http://\xe8.invalid/", "http://127.0.0.1:99999/"])
async def test_a_redirect_to_a_wrong_url(client, server, place):
    """The mistake is of the server: it is not the caller that gets an exception."""
    server.reply = lambda request: (302, [f"Location: {place}"], b"")
    assert await client(server.url, **AGAIN) is None


@no_browser
@pytest.mark.parametrize("header", ["  folded: 1", "X: a\rb", "HTTP/x: 1\r\n  folded: 1"], ids=["folded", "cr", "http"])
@pytest.mark.parametrize("status", [200, 302])
async def test_headers_that_cannot_be_read(client, server, status, header):
    """curl takes them, and it is curl_cffi that fails on what it has received.
    The mistake is of the server here too: None, or the page for who can."""
    server.reply = lambda request: (status, [header, "Location: /"], b"")
    response = await client(server.url, **AGAIN)
    assert response is None or response.status_code == 200


@no_browser
@pytest.mark.parametrize("answer", [b"\0\1\2\r\n\r\n", b"HTTP/1.1 abc X\r\n\r\n", b"\r\n"], ids=["garbage", "status", "empty"])
async def test_an_answer_that_is_not_http(client, answer):
    """A server in trouble, or not the server: repeated like a lost connection.
    curl gives the same error for this and for a redirect to ftp://."""
    answers = [answer, b"HTTP/1.1 200 X\r\nContent-Length: 2\r\n\r\nok"]

    async def reply(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(answers.pop(0))
        writer.close()

    async with await asyncio.start_server(reply, "127.0.0.1", 0) as server:
        response = await client(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/", **AGAIN)
    assert response is not None and response.text == "ok"


@clients(make_request, make_request_cffi)
@pytest.mark.parametrize("during_the_wait", [True, False])
async def test_everything_is_closed_during_the_call(client, server, during_the_wait):
    """The next attempt has another client."""
    reached = asyncio.Event()

    async def slow_answer(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        reached.set()
        await asyncio.sleep(5)

    if during_the_wait:
        server.answers, url = [503, 200], server.url
        server.reply = lambda request: (reached.set(), (503 if len(server.requests) == 1 else 200, [], b""))[1]
    else:
        listener = await asyncio.start_server(slow_answer, "127.0.0.1", 0)
        port = listener.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}/"
    call = asyncio.create_task(client(url, max_attempt=3, exception_sleep=0.2, jitter=0))
    async with asyncio.timeout(5):
        await reached.wait()
        await asyncio.sleep(0.05)
        await close_shared_client()
        if not during_the_wait:
            listener.close()
            server._listeners.append(await asyncio.start_server(server._handle, "127.0.0.1", port))
        assert (await call).status_code == 200


@clients(make_request, make_request_cffi)
async def test_a_call_that_waits_for_a_place_when_everything_is_closed(client, server):
    """httpx2 makes 20 requests at a time for a domain, curl_cffi 10: the place
    the others wait for is never freed in a client that has been closed."""
    server.answers = [DRIP]
    calls = [asyncio.create_task(client(server.url, max_attempt=1)) for _ in range(25)]
    async with asyncio.timeout(5):
        while len(server.seen) < (20 if client is make_request else 10):
            await asyncio.sleep(0.01)
        await close_shared_client()
        assert await asyncio.gather(*calls) == [None] * 25


def open_sockets():
    names = []
    for link in Path("/proc/self/fd").iterdir():
        try:
            names.append(os.readlink(link))
        except OSError:  # the one of the folder itself
            pass
    return sum(name.startswith("socket:") for name in names)


@no_browser
@pytest.mark.parametrize("tls", [False, True], ids=["http", "https"])
async def test_a_call_that_ends_while_it_connects(client, server, tls):
    """After each step of the event loop: it ends at once, and with no help from
    the garbage collector its socket is closed. anyio lost the end of the call
    or the socket, httpcore2 the socket when it was in the TLS handshake."""
    server.answers = [DRIP]
    url = await server.listen(tls)
    wrong = {}
    gc.collect()
    gc.disable()
    try:
        before = open_sockets()
        for steps in range(40):
            call = asyncio.create_task(client(url, verify_ssl=False))
            for _ in range(steps):
                await asyncio.sleep(0)
            call.cancel()
            if not (await asyncio.wait([call], timeout=0.5))[0]:
                wrong[steps] = "it goes on"
                call.cancel()
            await asyncio.wait([call])
            await close_shared_client()
            for _ in range(100):
                if open_sockets() <= before:
                    break
                await asyncio.sleep(0.005)
            else:
                wrong.setdefault(steps, "a socket is open")
                before = open_sockets()
    finally:
        gc.enable()
    assert not wrong


@pytest.mark.parametrize("failure", ["silent", "not tls"])
@pytest.mark.parametrize("who", ["Client", "AsyncRequest", "make_request"])
async def test_a_proxy_that_fails_does_not_stop_the_calls_after(server, monkeypatch, who, failure):
    """httpcore2 never gives back the place, one of 20, of a tunnel whose TLS
    handshake failed. A call in progress on the same client gets to its end."""
    tunnel = Tunnel(urlsplit(await server.listen(tls=True)).port)
    proxy = await tunnel.listen()
    for name in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy", "https_proxy", "HTTPS_PROXY"):
        monkeypatch.delenv(name, raising=False)
    if who != "Client":
        monkeypatch.setenv("HTTPS_PROXY", proxy)

    async def open_tunnels(expected):
        for _ in range(200):
            if tunnel.connections == expected:
                break
            await asyncio.sleep(0.01)
        return tunnel.connections

    async with (Client(proxy=proxy, verify_ssl=False, retry=Retry(attempts=1)) as client,
                AsyncRequest(verify_ssl=False) as session):
        async def ask(total_timeout):
            if who == "Client":
                try:
                    return (await client.get("https://site.test/", total_timeout=total_timeout)).status_code
                except RequestError as e:
                    return type(e)
            call = session.request if who == "AsyncRequest" else partial(make_request, verify_ssl=False)
            response = await call("https://site.test/", max_attempt=1, total_timeout=total_timeout)
            return response and response.status_code

        server.hold = finish = asyncio.Event()
        slow = asyncio.create_task(ask(60))
        async with asyncio.timeout(5):
            while not server.requests:
                await asyncio.sleep(0.01)
        server.hold = None

        tunnel.failure = failure
        expected = TotalTimeoutError if failure == "silent" else NetworkError
        for _ in range(25):
            assert await ask(0.05 if failure == "silent" else 5) is (expected if who == "Client" else None)
        assert await open_tunnels(1) == 1

        tunnel.failure = ""
        assert await ask(5) == 200
        finish.set()
        assert await slow == 200
    await close_shared_client()
    assert await open_tunnels(0) == 0
    tunnel.close()


@pytest_asyncio.fixture
async def tunnel(server, monkeypatch):
    """The proxy that the environment names, for https://site.test/."""
    tunnel = Tunnel(urlsplit(await server.listen(tls=True)).port)
    for name in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", await tunnel.listen())
    yield tunnel
    await close_shared_client()
    tunnel.close()


async def soon(condition):
    for _ in range(1000):
        if condition():
            return True
        await asyncio.sleep(0.005)
    return False


@pytest.mark.parametrize("who", ["Client", "AsyncRequest", "close_shared_client", "close_domain_client"])
async def test_a_closing_reaches_the_client_of_a_proxy_that_failed(server, tunnel, who):
    """No call will get that client again, but two attempts still have it."""
    client = Client(proxy=os.environ["HTTPS_PROXY"], verify_ssl=False, retry=Retry(attempts=2, exception_sleep=30))
    session = AsyncRequest(verify_ssl=False)
    url = "https://site.test/"

    def ask():
        if who == "Client":
            return asyncio.create_task(client.get(url))
        if who == "AsyncRequest":
            return asyncio.create_task(session.request(url, max_attempt=2, exception_sleep=30))
        return asyncio.create_task(make_request(url, verify_ssl=False, max_attempt=2, exception_sleep=30))

    server.hold = asyncio.Event()
    calls = [ask(), ask()]
    assert await soon(lambda: len(server.requests) == 2)
    tunnel.failure = "not tls"
    calls += [ask() for _ in range(10)]
    assert await soon(lambda: tunnel.accepted == 12 and tunnel.connections == 2)

    # A call that starts now has another client, that the closing reaches too.
    server.hold, tunnel.failure = None, ""
    assert (await ask()).status_code == 200
    assert tunnel.connections == 3 and not any(call.done() for call in calls)
    await {
        "Client": client.close,
        "AsyncRequest": lambda: session.__aexit__(None, None, None),
        "close_shared_client": close_shared_client,
        "close_domain_client": lambda: close_domain_client(url),
    }[who]()
    assert await soon(lambda: tunnel.connections == 0)
    if who == "Client":
        assert [type(e) for e in await asyncio.gather(*calls, return_exceptions=True)] == [ClientClosedError] * 12
    else:
        assert not any(call.done() for call in calls)
        for call in calls:
            call.cancel()
        await asyncio.wait(calls)


async def test_a_client_that_was_replaced_is_closed_when_its_attempts_are_over(server, tunnel):
    ask = partial(make_request, "https://site.test/", verify_ssl=False, max_attempt=1)
    server.hold = asyncio.Event()
    good = [asyncio.create_task(ask()) for _ in range(2)]
    assert await soon(lambda: len(server.requests) == 2)
    tunnel.failure = "not tls"
    assert await asyncio.gather(*[ask() for _ in range(10)]) == [None] * 10
    assert await soon(lambda: tunnel.connections == 2)
    server.hold.set()
    assert [(await call).status_code for call in good] == [200, 200]
    assert await soon(lambda: tunnel.connections == 0)
    assert not _req_loop_state().background


async def test_the_calls_that_wait_leave_a_proxy_that_failed(server, tunnel):
    """More than the 20 connections, sent once, and one goes on for all the time:
    those that were waiting are not lost with the places of the connections that
    failed, nor do they wait for ever. They had sent nothing."""
    ask = partial(make_request, "https://site.test/", "POST", verify_ssl=False, max_attempt=1, timeout_request=20)
    server.hold = asyncio.Event()
    slow = asyncio.create_task(ask())
    assert await soon(lambda: len(server.requests) == 1)
    held, server.hold = server.hold, None
    tunnel.failure = "not tls"
    calls = [asyncio.create_task(ask()) for _ in range(60)]
    assert await soon(lambda: sum(call.done() for call in calls) >= 19)
    tunnel.failure = ""
    async with asyncio.timeout(10):
        answered = [answer for answer in await asyncio.gather(*calls) if answer is not None]
    assert len(answered) >= 20 and len(server.requests) == 1 + len(answered)
    held.set()
    assert (await slow).status_code == 200


async def test_a_handshake_that_fails_costs_nothing_to_the_others(server, tunnel):
    """The other sites of an AsyncRequest keep their connections."""
    async with AsyncRequest(verify_ssl=False) as session:
        ask = partial(session.request, "https://site.test/", max_attempt=1)
        for count in range(1, 6):
            server.hold, tunnel.failure = asyncio.Event(), ""
            good = asyncio.create_task(ask())
            assert await soon(lambda: len(server.requests) == count)
            tunnel.failure = "not tls"
            assert await session.request("https://other.test/", max_attempt=1) is None
            server.hold.set()
            assert (await good).status_code == 200
        assert tunnel.accepted == 1 + 5 and tunnel.connections == 1


@pytest.mark.parametrize("whole", [True, False])
async def test_two_closings_while_a_call_connects_again(server, tunnel, whole):
    """After each step of the event loop, and each number of them between the
    two: a connection that was being made was left open, and nobody had it."""
    url = "https://site.test/"
    for before in range(8):
        for between in range(12):
            tunnel.failure, accepted = "not tls", tunnel.accepted
            call = asyncio.create_task(
                make_request(url, verify_ssl=False, max_attempt=30, exception_sleep=0, jitter=0, timeout_request=5))
            async with asyncio.timeout(5):
                while tunnel.accepted == accepted:
                    await asyncio.sleep(0)
            tunnel.failure = ""  # the next attempts open a good one
            closings = []
            for steps in (before, between):
                for _ in range(steps):
                    await asyncio.sleep(0)
                closings.append(asyncio.create_task(close_shared_client() if whole else close_domain_client(url)))
            answer = (await asyncio.gather(call, *closings))[0]
            assert answer is not None and answer.status_code == 200
            await close_domain_client(url)
            assert await soon(lambda: not tunnel.connections), (before, between)


@pytest.mark.parametrize("client, module", [(make_request_cffi, "curl_cffi"), (_playwright, "playwright.async_api")])
async def test_a_missing_extra_says_what_to_install(client, module, server):
    await close_shared_client()
    with patch.dict(sys.modules, {module: None}), pytest.raises(ModuleNotFoundError, match=r"esuls\[scraping\]"):
        await client(server.url, **AGAIN)


def _kill(what):
    """The browser of make_request_playwright, or the driver it runs on."""
    if what == "driver":
        subprocess.run(["pkill", "-KILL", "-P", str(os.getpid()), "-f", "run-driver"], check=True)
        return

    async def crash(browser):
        await (await browser.new_browser_cdp_session()).send("Browser.crash")

    asyncio.create_task(crash(_req_loop_state().chromium.browser)).add_done_callback(lambda crash: crash.exception())


@pytest.mark.parametrize("when", ["before", "at the start", "during"])
@pytest.mark.parametrize("dead", ["browser", "driver"])
async def test_a_crash_is_not_a_failure_of_the_page(dead, when, server, chromium, monkeypatch):
    """Playwright has no type for the error of a driver that has died, and since
    1.66 none when a page closes. It costs one attempt, not two."""
    killing = [dead]
    if when == "before":
        _kill(killing.pop())

    async def hide(page):
        if when == "at the start" and killing:
            _kill(killing.pop())
        await _hide_headless(page)

    monkeypatch.setattr("esuls.request_cli._playwright._hide_headless", hide)
    if when == "during":
        server.hold = asyncio.Event()
    call = asyncio.create_task(_playwright(server.url, max_attempt=2, exception_sleep=0, jitter=0))
    if when == "during":
        async with asyncio.timeout(10):
            while not server.requests:
                await asyncio.sleep(0.01)
        _kill(killing.pop())
        server.hold.set()
    response = await call
    assert not killing and response is not None and response.status_code == 200


@pytest.mark.parametrize("step", range(4))
async def test_a_call_cancelled_before_its_page_is_opened(step, server, chromium, monkeypatch):
    """While Chromium is told what to say: the page is closed, the browser goes on."""
    from playwright.async_api import CDPSession

    browser, send, steps = _req_loop_state().chromium.browser, CDPSession.send, iter(range(4))

    async def sending(self, *args):
        for sent in (False, True):
            if next(steps) == step:
                call.cancel()
            if not sent:
                answer = await send(self, *args)
        return answer

    with monkeypatch.context() as patched:
        patched.setattr(CDPSession, "send", sending)
        call = asyncio.create_task(_playwright(server.url, **AGAIN))
        await asyncio.wait([call])
    assert call.cancelled()
    assert (await _playwright(server.url, **AGAIN)).status_code == 200
    assert _req_loop_state().chromium.browser is browser and not browser.contexts
