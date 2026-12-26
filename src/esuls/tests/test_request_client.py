"""
`Client`: the response whatever its status, an exception that says why when there
is none, cookies and connections of its own, and nothing left after the closing.

The rule of what is repeated, the parameters and the browser that hangs are the
same code as the functions: test_request_retry.py, test_request_params.py,
test_request_browser.py. Chromium is a real one, but where its launch or its
driver is what is tested; without it its tests are skipped.
"""
import asyncio
import inspect
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import esuls
from esuls import (
    BodyTooLargeError, Client, ClientClosedError, InvalidURLError, NetworkError, RequestError, Retry, TotalTimeoutError,
    make_request, make_request_cffi,
)
from esuls.request_cli import _client
from esuls.request_cli._state import _req_loop_state
from esuls.tests._server import DRIP, DROP

AT_ONCE = Retry(exception_sleep=0, jitter=0)
every = pytest.mark.parametrize("kind", ["httpx", "cffi", "playwright"])
no_browser = pytest.mark.parametrize("kind", ["httpx", "cffi"])


@pytest.fixture(autouse=True)
async def chromium(request):
    if getattr(request.node, "callspec", None) is None or request.node.callspec.params.get("kind") != "playwright":
        return
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).exists():
            pytest.skip("Chromium is not installed: playwright install chromium")


def client_of(kind, **options):
    return Client(kind, **{"retry": AT_ONCE, "timeout_request": 5, **options})


def children():
    """The processes started by this one, and by them."""
    parents = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            state, parent = stat.read_text().rsplit(")", 1)[1].split()[:2]
        except OSError:
            continue
        if state != "Z":
            parents[int(stat.parent.name)] = int(parent)
    found, size = {os.getpid()}, 0
    while len(found) > size:
        size = len(found)
        found |= {pid for pid, parent in parents.items() if parent in found}
    return found - {os.getpid()}


async def no_connection(server):
    """The server sees them closed a moment later."""
    async with asyncio.timeout(2):
        while server.connections:
            await asyncio.sleep(0.01)


# ─── a response, or why there is none ─────────────────────────────────────


@every
async def test_the_response_whatever_its_status(server, kind):
    server.reply = lambda request: (int(request.target[1:]), [], b"the body")
    async with client_of(kind) as client:
        for status in (200, 403, 404, 500):
            response = await client.get(f"{server.url}{status}")
            assert response.status_code == status and "the body" in response.text
    asked = [request.target for request in server.requests]
    assert [asked.count(f"/{status}") for status in (200, 403, 404, 500)] == [1, 1, 1, 3]


@every
async def test_no_response_network(server, kind):
    server.answers = [DROP]
    async with client_of(kind) as client:
        with pytest.raises(NetworkError, match=server.url) as raised:
            await client.get(server.url)
    assert isinstance(raised.value.__cause__, Exception)
    assert len(server.requests) == 3


@every
async def test_no_response_time_over(server, kind):
    server.answers = [DRIP]
    async with client_of(kind) as client:
        async with asyncio.timeout(5):
            with pytest.raises(TotalTimeoutError, match="total_timeout=1s"):
                await client.get(server.url, total_timeout=1)


@every
async def test_no_response_body_too_large(server, kind):
    server.body = b"x" * 5000
    async with client_of(kind, max_body_bytes=4000) as client:
        with pytest.raises(BodyTooLargeError, match="max_body_bytes=4000"):
            await client.get(server.url)
        assert (await client.get(server.url, max_body_bytes=None)).status_code == 200
    assert len(server.requests) == 2


@every
async def test_no_response_url_that_cannot_work(server, kind):
    server.reply = lambda request: (302, ["Location: /loop"], b"")
    async with client_of(kind) as client:
        with pytest.raises(InvalidURLError):
            await client.get(server.url + "start")
        assert [r.target for r in server.requests].count("/start") == 1
        for url in ("file:///etc/hostname", "http://[bad", "/page"):
            with pytest.raises(InvalidURLError):
                await client.get(url)


@pytest.mark.parametrize("kind, location, error, requests", [
    ("httpx", "ftp://127.0.0.1/", InvalidURLError, 1),
    ("cffi", "ftp://127.0.0.1/", InvalidURLError, 1),
    ("playwright", "ftp://127.0.0.1/", NetworkError, 3),  # Chromium says the same for a 204
    ("httpx", "http://127.0.0.1:99999/", InvalidURLError, 1),
    ("cffi", "http://127.0.0.1:99999/", InvalidURLError, 1),
    ("playwright", "http://127.0.0.1:99999/", InvalidURLError, 1),
])
async def test_no_response_redirect_that_cannot_work(server, kind, location, error, requests):
    server.reply = lambda request: (302, [f"Location: {location}"], b"")
    async with client_of(kind) as client:
        with pytest.raises(error):
            await client.get(server.url + "start")
    assert [r.target for r in server.requests].count("/start") == requests


async def test_no_response_an_answer_that_cannot_be_read(server):
    server.reply = lambda request: (200, ["  folded: 1"], b"")
    for kind in ("httpx", "cffi"):
        async with client_of(kind) as client:
            with pytest.raises(NetworkError):
                await client.get(server.url)


@no_browser
async def test_the_last_attempt_decides(server, kind):
    server.answers = [503, DROP]
    async with client_of(kind, retry=Retry(attempts=2, exception_sleep=0)) as client:
        with pytest.raises(NetworkError):
            await client.get(server.url)


@no_browser
async def test_the_last_response_if_the_time_ends_after_it(server, kind):
    server.answers = [503, DRIP]
    async with client_of(kind, total_timeout=0.3) as client:
        assert (await client.get(server.url)).status_code == 503
    assert len(server.requests) == 2


def test_one_base_class():
    reasons = (NetworkError, TotalTimeoutError, BodyTooLargeError, InvalidURLError, ClientClosedError)
    assert all(issubclass(reason, RequestError) for reason in reasons)
    assert not issubclass(RequestError, (OSError, ValueError))


# ─── a mistake in the call ────────────────────────────────────────────────


@pytest.mark.parametrize("arguments, error, says", [
    ({"kind": "curl"}, ValueError, "httpx, cffi, playwright"),
    ({"kind": "cffi", "http2": False}, ValueError, "http2"),
    ({"proxy": "127.0.0.1:8080"}, ValueError, "http://host:port"),
    ({"timeout": 5}, TypeError, "timeout"),
], ids=["kind", "http2", "proxy", "name"])
def test_a_client_that_cannot_be_made(arguments, error, says):
    with pytest.raises(error, match=says):
        Client(**arguments)


@pytest.mark.parametrize("kind", ["httpx", "cffi", "playwright"])
@pytest.mark.parametrize("proxy, error", [
    ("http://me:secret@host:abc", ValueError),
    ("http://me:secret@host:99999", ValueError),
    ("http://me:secret@host:0", ValueError),
    ("http://me:secret@host:80\n", ValueError),
    ("http://host:80:me:secret", ValueError),
    ("http://[me:secret", ValueError),
    ("http://", ValueError),
    ("ftp://me:secret@host:80", ValueError),
    ("", ValueError),
    (8080, TypeError),
])
def test_a_proxy_that_cannot_be_one(kind, proxy, error):
    """Said when the client is made, for every kind, and without the password."""
    with pytest.raises(error, match="proxy must be") as raised:
        Client(kind, proxy=proxy)
    assert "sec" not in str(raised.value)
    assert raised.value.__context__ is None


@pytest.mark.parametrize("kind, schemes", [
    ("httpx", "http https socks5 socks5h"),
    ("cffi", "http https socks socks4 socks4a socks5 socks5h"),
    ("playwright", "http https socks socks4 socks5"),
])
def test_the_proxies_of_each_kind(kind, schemes):
    for scheme in schemes.split():
        for host in ("host", "host:8080", "me:p%40ss@host:8080", "[::1]:8080"):
            Client(kind, proxy=f"{scheme}://{host}")


@pytest.mark.parametrize("kind, options, error, says", [
    ("httpx", {"wait_seconds": 1}, TypeError, "wait_seconds"),
    ("httpx", {"verify_ssl": False}, TypeError, "verify_ssl"),
    ("cffi", {"files": {}, "form_data": {}}, TypeError, "files, form_data"),
    ("playwright", {"headers": {}}, TypeError, "headers"),
    ("playwright", {"method": "POST"}, ValueError, "GET"),
    ("httpx", {"json_data": {"a": {1}}}, TypeError, "JSON"),
    ("cffi", {"json_data": {"a": float("nan")}}, ValueError, "JSON"),
    ("httpx", {"retry": Retry(attempts=0)}, ValueError, "attempts"),
    *((kind, {name: value}, TypeError, f"{name} must be .*, not {type(value).__name__}$")
      for kinds, name, values in [
          ("httpx cffi playwright", "retry", (None, 3)),
          ("httpx cffi playwright", "method", (None, 5)),
          ("httpx cffi", "headers", (5, "a: b")),
          ("httpx cffi", "params", ("a=1", [("a", 1)])),
          ("httpx cffi", "cookies", ("a=1",)),
          ("httpx", "files", ([b"a"],)),
          ("httpx", "form_data", (["a"],)),
      ] for kind in kinds.split() for value in values),
])
async def test_a_request_that_cannot_be_made(server, kind, options, error, says):
    async with client_of(kind) as client:
        with pytest.raises(error, match=says):
            await client.request(server.url, **options)
        with pytest.raises(TypeError, match="url"):
            await client.get(None)
    assert not server.requests


async def test_a_client_whose_retry_is_not_one(server):
    async with Client(retry=3) as client:
        with pytest.raises(TypeError, match="retry must be a Retry, not int"):
            await client.get(server.url)


def test_every_option_is_of_some_kind():
    taken = [Client(kind)._takes for kind in ("httpx", "cffi", "playwright")]
    assert frozenset.union(*map(frozenset, taken)) == _client.RequestOptions.__optional_keys__


# ─── what is repeated ─────────────────────────────────────────────────────


@no_browser
async def test_a_post_is_sent_once_unless_asked(server, kind):
    server.answers = [500, 500, 200]
    async with client_of(kind) as client:
        assert (await client.post(server.url, json_data={"order": 1})).status_code == 500
        assert server.seen == ["POST"]
        repeat = Retry(exception_sleep=0, retry_post=True)
        assert (await client.post(server.url, json_data={"query": 1}, retry=repeat)).status_code == 200
        assert server.seen == ["POST"] * 3
        assert (await client.request(server.url, method="PUT", data=b"x")).status_code == 200


@every
async def test_retry(server, kind):
    server.answers, server.body = [403, 403, 200, 500], b"sold out"
    async with client_of(kind, retry=Retry(exception_sleep=0, retry_status_codes=[403])) as client:
        assert (await client.get(server.url)).status_code == 200
        pages = len(server.requests)
        for retry in (Retry(attempts=1), Retry(no_retry_status_codes=[500]), Retry(skip_response="sold out")):
            assert (await client.get(server.url, retry=retry)).status_code == 500
    if kind != "playwright":  # that asks for a /favicon.ico too
        assert (pages, len(server.requests)) == (3, 6)


def test_the_defaults():
    defaults = {name: p.default for name, p in inspect.signature(Client).parameters.items()}
    assert (defaults["kind"], defaults["total_timeout"], defaults["max_body_bytes"]) == ("httpx", 300, 100 * 1024 * 1024)
    assert defaults["retry"] == Retry(attempts=3, exception_sleep=10, jitter=0.1, retry_post=False)
    timeouts = [inspect.signature(_client._REQUESTS[kind]).parameters["timeout_request"].default
                for kind in ("httpx", "cffi", "playwright")]
    assert timeouts == [60, 30, 15]


# ─── cookies ──────────────────────────────────────────────────────────────


def session(request):
    """/login sets a cookie, /busy does it with a 503 the first time, /logout
    deletes it. The body is what was received."""
    sent = request.headers.get("cookie", "nothing")
    if request.target == "/login":
        return 200, ["Set-Cookie: user=A; Path=/"], b""
    if request.target == "/busy" and sent == "nothing":
        return 503, ["Set-Cookie: user=B; Path=/"], b""
    if request.target == "/logout":
        return 200, ["Set-Cookie: user=; Path=/; Max-Age=0"], b""
    return 200, [], f"[{sent}]".encode()


@every
async def test_the_cookies_are_kept_and_of_one_client(server, kind):
    server.reply = session
    async with client_of(kind) as client, client_of(kind) as other:
        await client.get(server.url + "login")
        assert "[user=A]" in (await client.get(server.url)).text
        assert "[nothing]" in (await other.get(server.url)).text
        assert (await make_request(server.url, keep_cookies=True)).text == "[nothing]"
        assert "[user=B]" in (await other.get(server.url + "busy")).text
        await client.get(server.url + "logout")
        assert "[nothing]" in (await client.get(server.url)).text


def who_deletes(how, where):
    """A site that gives five cookies, two of a path each, and deletes one."""
    def reply(request):
        if request.target == "/login":
            return 200, [f"Set-Cookie: {cookie}" for cookie in (
                "gone=1; Path=/; HttpOnly", "stays=2; Path=/", "gone=3; Path=/a", "stays=4; Path=/b; Max-Age=1000")], b""
        if request.target == "/logout":
            deleted = f"Set-Cookie: gone=; Path=/; {how}"
            if where == "a redirect":
                return 302, [deleted, "Location: /"], b""
            return 200, [deleted], b""
        return 200, [], f"[{'; '.join(sorted(request.headers.get('cookie', '').split('; ')))}]".encode()
    return reply


deletions = pytest.mark.parametrize("how, where", [
    ("Max-Age=0", "the answer"), ("Max-Age=0", "a redirect"),
    ("Expires=Thu, 01 Jan 2015 00:00:00 GMT", "the answer"), ("Expires=Thu, 01 Jan 2015 00:00:00 GMT", "a redirect"),
])


@every
@deletions
async def test_a_cookie_that_the_site_deletes(server, kind, how, where):
    """And only that one: not another, nor the same name on another path or host."""
    server.reply = who_deletes(how, where)
    elsewhere = server.url.replace("127.0.0.1", "localhost")
    async with client_of(kind) as client:
        await client.get(server.url + "login")
        await client.get(elsewhere + "login")
        assert "[gone=1; stays=2]" in (await client.get(server.url)).text
        await client.get(server.url + "logout")
        for _ in range(2):
            assert "[stays=2]" in (await client.get(server.url)).text
            assert "[gone=3; stays=2]" in (await client.get(server.url + "a")).text
            assert "[stays=2; stays=4]" in (await client.get(server.url + "b")).text
            assert "[gone=1; stays=2]" in (await client.get(elsewhere)).text


@deletions
async def test_a_kept_cookie_that_the_site_deletes(server, how, where):
    server.reply = who_deletes(how, where)

    async def ask(path):
        return (await make_request_cffi(server.url + path, keep_cookies=True)).text

    await ask("login")
    assert await ask("") == "[gone=1; stays=2]"
    await ask("logout")
    assert await ask("") == "[stays=2]"
    assert await ask("a") == "[gone=3; stays=2]"


@every
async def test_a_cookie_deleted_while_another_request_goes_on(server, kind):
    """That one was sent it, and does not put it back."""
    server.reply = who_deletes("Max-Age=0", "the answer")
    async with client_of(kind) as client:
        await client.get(server.url + "login")
        server.hold = answer = asyncio.Event()
        slow = asyncio.create_task(client.get(server.url))
        async with asyncio.timeout(5):
            while len(server.requests) < 2:
                await asyncio.sleep(0.01)
        server.hold = None
        await client.get(server.url + "logout")
        answer.set()
        assert "[gone=1; stays=2]" in (await slow).text
        assert "[stays=2]" in (await client.get(server.url)).text


async def test_the_cookies_passed(server):
    """Of that request only with httpx; with curl_cffi they are kept."""
    server.reply = session
    for kind, later in (("httpx", "[nothing]"), ("cffi", "[mine=1]")):
        async with client_of(kind) as client:
            assert (await client.get(server.url, cookies={"mine": "1"})).text == "[mine=1]"
            assert (await client.get(server.url)).text == later


@pytest.mark.parametrize("kind", ["playwright"])
async def test_the_cookies_outlive_the_browser(server, kind):
    server.reply = session
    async with client_of(kind) as client:
        await client.get(server.url + "login")
        first = client._owner.chromium
        crash = await first.browser.new_browser_cdp_session()
        asyncio.ensure_future(crash.send("Browser.crash")).add_done_callback(lambda sent: sent.exception())
        assert "[user=A]" in (await client.get(server.url)).text
        assert client._owner.chromium is not first


# ─── proxy and certificates ───────────────────────────────────────────────


@every
async def test_every_request_goes_through_the_proxy(server, kind):
    """The server is the proxy, and it wants a password. The cookies are kept too."""
    def reply(request):
        if request.headers.get("proxy-authorization") != "Basic dXNlcjpwQHNz":
            return 407, ["Proxy-Authenticate: Basic realm=x"], b""
        cookie = request.headers.get("cookie", "nothing")
        return 200, ["Set-Cookie: seen=1"], f"[{request.target} {cookie}]".encode()

    server.reply = reply
    proxy = server.url.replace("http://", "http://user:p%40ss@")
    async with client_of(kind, proxy=proxy) as client:
        assert "[http://site.test/a nothing]" in (await client.get("http://site.test/a")).text
        assert "[http://site.test/b seen=1]" in (await client.get("http://site.test/b")).text


@every
async def test_a_certificate_that_is_not_valid(server, kind):
    url = await server.listen(tls=True)
    async with client_of(kind) as client:
        with pytest.raises(NetworkError):
            await client.get(url, retry=Retry(attempts=1))
    async with client_of(kind, verify_ssl=False) as client:
        assert (await client.get(url)).status_code == 200


# ─── closing ──────────────────────────────────────────────────────────────


@every
async def test_nothing_is_left_after_the_end(server, kind):
    others = [await server.listen() for _ in range(5)]
    before = children()
    async with client_of(kind) as client:
        assert (await client.get(server.url)).status_code == 200
        opened = server.accepted
        assert (await client.get(server.url)).status_code == 200
        if kind != "playwright":
            assert server.accepted == opened == 1
        await asyncio.gather(*[client.get(url) for url in others * 3])
        assert (len(children()) > len(before)) is (kind == "playwright")
    await no_connection(server)
    assert children() <= before
    for url in (server.url, others[0]):
        with pytest.raises(ClientClosedError):
            await client.get(url)
    assert children() <= before and not server.connections


async def test_the_clients_of_the_functions_are_not_touched(server):
    await make_request(server.url)
    async with client_of("httpx") as client:
        await client.get(server.url)
    assert len(_req_loop_state().domain_clients) == 1
    assert (await make_request(server.url)).status_code == 200
    assert server.accepted == 2


@every
async def test_a_request_in_progress_ends(server, kind):
    """In the middle of an answer, or while it waits for a free place."""
    server.answers = [DRIP]
    client = client_of(kind, total_timeout=None, timeout_request=60)
    calls = [asyncio.create_task(client.get(server.url)) for _ in range(25 if kind != "playwright" else 3)]
    async with asyncio.timeout(10):
        while len(server.requests) < {"httpx": 20, "cffi": 10, "playwright": 3}[kind]:
            await asyncio.sleep(0.01)
        await client.close()
        results = await asyncio.gather(*calls, return_exceptions=True)
    assert {type(result) for result in results} == {ClientClosedError}
    await no_connection(server)


@no_browser
async def test_a_request_between_two_attempts_ends(server, kind):
    server.answers = [503]
    client = client_of(kind, retry=Retry(exception_sleep=60))
    call = asyncio.create_task(client.get(server.url))
    async with asyncio.timeout(5):
        while not server.requests:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        await client.close()
        with pytest.raises(ClientClosedError):
            await call
    await no_connection(server)


@pytest.mark.parametrize("cancelled", [False, True], ids=["closed", "closing cancelled"])
@no_browser
async def test_closing_at_any_moment(server, kind, cancelled):
    """After each step of the event loop: the request ends, with a response or
    ClientClosedError, and nothing is left."""
    server.answers = [503, 503, 200] * 100
    at_rest = asyncio.all_tasks()
    seen = set()
    for steps in range(80):
        client = client_of(kind)
        call = asyncio.create_task(client.get(server.url))
        for _ in range(steps):
            await asyncio.sleep(0)
        closing = asyncio.create_task(client.close())
        if cancelled:
            await asyncio.sleep(0)
            closing.cancel()
        async with asyncio.timeout(5):
            [result] = await asyncio.gather(call, return_exceptions=True)
            await asyncio.gather(closing, return_exceptions=True)
            while client._owner.background:
                await asyncio.sleep(0)
        seen.add(getattr(result, "status_code", type(result)))
        assert not client._owner.domain_clients and not client._owner.cffi_sessions
    assert ClientClosedError in seen and seen <= {ClientClosedError, 200, 503}
    await no_connection(server)
    async with asyncio.timeout(5):
        while asyncio.all_tasks() - at_rest - {t for t in asyncio.all_tasks() if "_handle" in repr(t)}:
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("kind", ["playwright"])
async def test_a_page_that_was_read_is_not_lost(server, kind, monkeypatch):
    """The client is closed when only the tab is left to close."""
    from playwright.async_api import Page

    closing, close = asyncio.Event(), Page.close

    async def tell_and_close(page):
        closing.set()
        await close(page)

    monkeypatch.setattr(Page, "close", tell_and_close)
    client = client_of(kind, retry=Retry(attempts=1))
    call = asyncio.create_task(client.get(server.url, wait_seconds=0))
    await closing.wait()
    await client.close()
    assert (await call).status_code == 200


async def test_closing_during_the_launch(monkeypatch):
    """At any moment of it: there is one launch, the request ends, and the
    driver that was started is stopped."""
    monkeypatch.setattr("playwright_stealth.stealth_async", AsyncMock())
    for steps in range(30):
        launches = []
        driver = MagicMock(stop=AsyncMock())

        async def launch(**_):
            launches.append(1)
            await asyncio.sleep(0)
            page = MagicMock(url="https://example.com", content=AsyncMock(return_value=""), close=AsyncMock(),
                             goto=AsyncMock(return_value=MagicMock(status=200, headers={})))
            page.context.cookies = AsyncMock(return_value=[])
            return MagicMock(close=AsyncMock(), new_page=AsyncMock(return_value=page))

        async def start():
            await asyncio.sleep(0)
            return driver

        driver.chromium.launch = launch
        starts = []
        monkeypatch.setattr("playwright.async_api.async_playwright",
                            lambda: starts.append(1) or MagicMock(start=start))
        at_rest = asyncio.all_tasks()
        client = client_of("playwright")
        calls = [asyncio.create_task(client.get("https://example.com", wait_seconds=0)) for _ in range(3)]
        for _ in range(steps):
            await asyncio.sleep(0)
        async with asyncio.timeout(5):
            await client.close()
            results = await asyncio.gather(*calls, return_exceptions=True)
        assert {getattr(r, "status_code", type(r)) for r in results} <= {200, ClientClosedError}, results
        assert len(starts) <= 1 and len(launches) <= 1 and driver.stop.await_count == len(starts)
        await asyncio.sleep(0)
        assert asyncio.all_tasks() == at_rest


async def test_closing_twice(server):
    client = client_of("httpx")
    await client.get(server.url)
    await asyncio.gather(client.close(), client.close())
    await client.close()
    await no_connection(server)


# ─── importing ────────────────────────────────────────────────────────────


def test_a_client_loads_only_what_it_uses():
    code = """
import sys
heavy = ("httpx", "curl_cffi", "playwright", "playwright_stealth")
import esuls
assert not [m for m in heavy if m in sys.modules]
esuls.Client("cffi"), esuls.Retry(), esuls.RequestError
assert [m for m in heavy if m in sys.modules] == ["httpx"]
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_the_names_are_public():
    for name in ("Client", "Retry", "RequestError", "NetworkError", "TotalTimeoutError", "BodyTooLargeError",
                 "InvalidURLError", "ClientClosedError"):
        assert name in esuls.__all__ and name in esuls.request_cli.__all__
