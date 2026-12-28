"""
The user and the password of a proxy: what reaches it, however they are written,
and that nothing shows them. The proxies are local; Chromium is a real one, and
without it its tests are skipped.
"""
import asyncio
import base64
import logging
import socket
from pathlib import Path

import pytest
from loguru import logger

from esuls.request_cli import AsyncRequest, Client, NetworkError, Retry, make_request
from esuls.tests._server import Server

every = pytest.mark.parametrize("who", ["httpx", "cffi", "playwright", "make_request", "AsyncRequest"])


@pytest.fixture(autouse=True)
async def chromium(request):
    if request.node.callspec.params["who"] != "playwright":
        return
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).exists():
            pytest.skip("Chromium is not installed: playwright install chromium")


@pytest.fixture(autouse=True)
def no_dns(monkeypatch):
    """A proxy that has a name does not exist here, and is not asked to anyone."""
    known = socket.getaddrinfo

    def getaddrinfo(host, *args, **kwargs):
        if host not in ("127.0.0.1", "::1"):
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return known(host, *args, **kwargs)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


async def ask(who, proxy, url="http://site.test/"):
    if who in ("httpx", "cffi", "playwright"):
        async with Client(who, proxy=proxy, retry=Retry(attempts=1), timeout_request=5) as client:
            return await client.get(url)
    once = {"proxy": proxy, "max_attempt": 1, "timeout_request": 5}
    if who == "make_request":
        return await make_request(url, **once)
    async with AsyncRequest() as session:
        return await session.request(url, **once)


def wants_a_password(request):
    if "proxy-authorization" not in request.headers:
        return 407, ["Proxy-Authenticate: Basic realm=x"], b""
    return 200, [], b"ok"


def credentials(server):
    """What the proxy was sent, of the requests that had them."""
    return [base64.b64decode(request.headers["proxy-authorization"].removeprefix("Basic "))
            for request in server.requests if "proxy-authorization" in request.headers]


@every
@pytest.mark.parametrize("written, sent", [
    ("me:pass", b"me:pass"),
    ("me:pa ss", b"me:pa ss"),
    ("me:p@ss", b"me:p@ss"),
    ("m e@home:p@s:s", b"m e@home:p@s:s"),
    ("me:p%40s%20s", b"me:p@s s"),
    ("me:p%2540", b"me:p%40"),
    ("me:100%", b"me:100%"),
    ("me:%zz%4", b"me:%zz%4"),
    ('me:"<>\\^`{|}+&=', b'me:"<>\\^`{|}+&='),
    ("me:p/a?s#s", b"me:p/a?s#s"),
    ("me:1/pass", b"me:1/pass"),
    ("[me]:p[a]ss]", b"[me]:p[a]ss]"),
    ("me:p\u00e0ss", "me:p\u00e0ss".encode()),
    ("me", b"me:"),
    ("me:", b"me:"),
])
async def test_the_credentials_that_reach_the_proxy(server, who, written, sent):
    server.reply = wants_a_password
    response = await ask(who, server.url.replace("//", f"//{written}@"))
    assert response is not None and response.status_code == 200
    assert credentials(server) == [sent]


@every
async def test_the_credentials_of_a_proxy_with_an_ipv6_address(who):
    server = Server(reply=wants_a_password)
    try:
        listener = await asyncio.start_server(server._handle, "::1", 0)
    except OSError:
        pytest.skip("No IPv6 here")
    assert (await ask(who, f"http://me:p@ss@[::1]:{listener.sockets[0].getsockname()[1]}")).status_code == 200
    assert credentials(server) == [b"me:p@ss"]
    listener.close()


@every
async def test_a_proxy_without_credentials(server, who):
    server.reply = lambda request: (200, [], b"ok")
    for url in (server.url, server.url.replace("//", "//@")):
        assert (await ask(who, url)).status_code == 200
    assert credentials(server) == []


@pytest.mark.parametrize("who, scheme, version", [
    *(("cffi", scheme, scheme[5:6] or "4") for scheme in ("socks", "socks4", "socks4a", "socks5", "socks5h")),
    *(("playwright", scheme, scheme[5:6] or "5") for scheme in ("socks", "socks4", "socks5")),
])
async def test_the_kinds_of_socks(who, scheme, version):
    """The proxy is reached, and spoken to in its protocol: "socks" is not the
    same one for curl and for Chromium. It then hangs up."""
    versions = []

    async def handle(reader, writer):
        versions.extend(await reader.read(1))
        writer.close()

    proxy = await asyncio.start_server(handle, "127.0.0.1", 0)
    with pytest.raises(NetworkError):
        await ask(who, f"{scheme}://127.0.0.1:{proxy.sockets[0].getsockname()[1]}", "http://127.0.0.2/")
    assert versions[0] == int(version)
    proxy.close()


@every
@pytest.mark.parametrize("proxy", [
    "http://me:SECRET@127.0.0.1:1",
    "http://me:SECRET @ho st:80",
    "http://me:SEC@RET@127.0.0.1:1",
    "http://me:SECRET@",
    "http://me:SECRET@[bad",
    "http://me:SECRET@host:abc",
    "http://me:SECRET@host:99999",
    "http://me:SECRET@host:80\n",
    "http://host:80:me:SECRET",
    "host:80:me:SECRET",
    "me:SECRET@host:80",
    "me:SEC://RET@host:80",
    "ftp://me:SECRET@host:80",
    "http://me:SEC\udce9RET@127.0.0.1:1",
    "http://m\udce9:SECRET@127.0.0.1:1",
    "http://me:SECRET@h\udce9st:80",
])
async def test_an_error_does_not_show_the_password(who, proxy, caplog):
    await check_nothing_shows_it(who, proxy, caplog)


@every
async def test_a_password_that_cannot_be_sent_is_refused(server, who):
    """os.environ gives a lone surrogate for a byte that is not UTF-8. The types
    are those of 0.34."""
    proxy = server.url.replace("//", f"//me:{b'p\xe9ss'.decode('utf-8', 'surrogateescape')}@")
    with pytest.raises(ValueError, match="proxy must be a URL") as caught:
        if who in ("make_request", "AsyncRequest"):
            await ask(who, proxy)
        else:
            Client(who, proxy=proxy)
    assert caught.type is (UnicodeEncodeError if who in ("make_request", "AsyncRequest") else ValueError)
    assert not server.requests


@every
@pytest.mark.parametrize("answer", ["407", "not http", "not tls"])
async def test_a_proxy_that_answers_wrong_does_not_show_the_password(who, answer, caplog):
    async def handle(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write({
                "407": b"HTTP/1.1 407 X\r\nProxy-Authenticate: Basic realm=x\r\nContent-Length: 0\r\n\r\n",
                "not http": b"what?\r\n\r\n",
                "not tls": b"HTTP/1.1 200 X\r\n\r\nwhat?",
            }[answer])
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    proxy = await asyncio.start_server(handle, "127.0.0.1", 0)
    await check_nothing_shows_it(
        who, f"http://me:SEC RET@127.0.0.1:{proxy.sockets[0].getsockname()[1]}", caplog, "https://site.test/")
    proxy.close()


async def check_nothing_shows_it(who, proxy, caplog, url="http://site.test/"):
    """Neither the exceptions, with those they come from, nor any line of the
    log: ours, and that of httpx2 and httpcore2."""
    shown = []
    caplog.set_level(logging.DEBUG)
    ours = logger.add(shown.append, level="TRACE", format="{message}")
    error = None
    try:
        await ask(who, proxy, url)
    except Exception as e:
        error = e
    finally:
        logger.remove(ours)
    while error is not None:
        shown.append(f"{error!r} {error}")
        error = error.__cause__ or error.__context__
    assert shown
    assert not [line for line in [*shown, *caplog.messages] if "SEC" in line or "RET" in line]
