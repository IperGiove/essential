"""
Sentences of docs/requests.md that are not true of every client the same way.
Chromium is a real one; without it its tests are skipped.
"""
import asyncio
import shutil
import subprocess
from pathlib import Path

import httpx2
import pytest

from esuls.request_cli import (
    AsyncRequest,
    close_shared_client,
    make_request,
    make_request_cffi,
    make_request_playwright,
)


async def _async_request(url, **kwargs):
    async with AsyncRequest() as client:
        return await client.request(url, **kwargs)


async def _playwright(url, **kwargs):
    return await make_request_playwright(url, **{"wait_seconds": 0, "exception_sleep": 0, **kwargs})


every = pytest.mark.parametrize(
    "client", [make_request, _async_request, make_request_cffi, _playwright],
    ids=["make_request", "AsyncRequest", "cffi", "playwright"])


@pytest.fixture
async def chromium():
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).exists():
            pytest.skip("Chromium is not installed: playwright install chromium")


# ─── cookies within a call ────────────────────────────────────────────────


async def test_playwright_sends_cookies_after_a_redirect_not_a_retry(server, chromium):
    def reply(request):
        cookie = request.headers.get("cookie", "")
        if request.target == "/login":
            return 302, ["Set-Cookie: seen=1; Path=/", "Location: /page"], b""
        if request.target == "/busy" and len([r for r in server.requests if r.target == "/busy"]) == 1:
            return 503, ["Set-Cookie: seen=1; Path=/"], b""
        return 200, [], f"got[{cookie}]".encode()

    server.reply = reply
    assert "got[seen=1]" in (await _playwright(server.url + "login")).text
    assert "got[]" in (await _playwright(server.url + "busy")).text


# ─── the proxy of the environment ─────────────────────────────────────────

_DESKTOP = ("XDG_CURRENT_DESKTOP", "DESKTOP_SESSION", "GNOME_DESKTOP_SESSION_ID", "KDE_FULL_SESSION")


@pytest.fixture
async def environment_proxy(server, monkeypatch):
    """The server is the proxy of the environment, and there is no desktop."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    for name in _DESKTOP:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTP_PROXY", server.url)
    monkeypatch.setenv("http_proxy", server.url)
    await close_shared_client()  # a browser reads the environment when it starts


async def proxied(server, client):
    await client("http://nope.invalid/", max_attempt=1)
    return [r.target for r in server.requests] == ["http://nope.invalid/"]


@every
async def test_the_proxy_of_the_environment_without_a_desktop(client, server, environment_proxy, chromium):
    assert await proxied(server, client)


async def test_playwright_ignores_it_in_gnome(server, environment_proxy, chromium, monkeypatch):
    mode = shutil.which("gsettings") and subprocess.run(
        ["gsettings", "get", "org.gnome.system.proxy", "mode"], capture_output=True, text=True).stdout.strip()
    if mode != "'none'":
        pytest.skip("needs gsettings, with no proxy set for the desktop")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "GNOME")
    assert not await proxied(server, _playwright)


# ─── what 0.32 opened: it gave `url` to Chromium as it was ────────────────


async def test_what_chromium_opens_without_a_check(server, chromium):
    from playwright.async_api import Error, async_playwright

    address = server.url.removeprefix("http://")
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page()
        await page.goto("data:text/html,x")
        assert (await page.goto(address)).status == 200
        with pytest.raises(Error, match="invalid URL"):
            await page.goto("example.com")
        await browser.close()


# ─── None, also with force_response ───────────────────────────────────────


@every
async def test_no_response_for_a_redirect_loop_or_a_refused_url(client, server, chromium):
    server.reply = lambda request: (302, ["Location: /loop"], b"")
    assert await client(server.url, force_response=True) is None
    assert await client("file:///etc/hostname", force_response=True) is None


@pytest.mark.parametrize("headers, status, body", [
    ([], 204, b""),
    (["Content-Disposition: attachment; filename=a", "Content-Type: application/octet-stream"], 200, b"x"),
], ids=["204", "download"])
async def test_playwright_repeats_what_is_not_a_page(server, chromium, headers, status, body):
    server.reply = lambda request: (status, headers, body)
    assert await _playwright(server.url, force_response=True) is None
    assert len(server.requests) == 3


# ─── mistakes in the call, params, limits ─────────────────────────────────


@pytest.mark.parametrize("client", [make_request, _async_request, make_request_cffi],
                         ids=["make_request", "AsyncRequest", "cffi"])
async def test_a_circular_json_data_raises(client, server):
    data = {}
    data["itself"] = data
    with pytest.raises(ValueError):
        await client(server.url, method="PUT", json_data=data)


@every
async def test_an_httpx_url_raises(client, server):
    with pytest.raises(TypeError, match="url"):
        await client(httpx2.URL(server.url))


@pytest.mark.parametrize("client", [make_request, _async_request, make_request_cffi],
                         ids=["make_request", "AsyncRequest", "cffi"])
async def test_an_empty_list_removes_the_key_of_the_url(client, server):
    await client(server.url + "?id=1&a=2", params={"id": []})
    assert server.requests[-1].target == "/?a=2"


async def test_cffi_has_10_requests_for_each_verify_ssl():
    now = peak = 0

    async def slow(reader, writer):
        nonlocal now, peak
        await reader.readuntil(b"\r\n\r\n")
        now += 1
        peak = max(peak, now)
        await asyncio.sleep(0.3)
        now -= 1
        writer.write(b"HTTP/1.1 200 X\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()

    listener = await asyncio.start_server(slow, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{listener.sockets[0].getsockname()[1]}/"
    try:
        for verify, expected in (((True,), 10), ((True, False), 20)):
            peak = 0
            await asyncio.gather(*[make_request_cffi(url, verify_ssl=v) for v in verify for _ in range(15)])
            assert peak == expected
    finally:
        await close_shared_client()
        listener.close()
