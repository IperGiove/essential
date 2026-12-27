"""
"Upgrading from 0.33" of docs/requests.md: what the last column says gives the
old behaviour does, and without it there is the new one.

Rows proved elsewhere:
- POST and PATCH: test_request_retry.py, test_a_post_is_sent_once and
  test_a_post_is_retried_if_asked;
- `max_attempt` 3 and `total_timeout` 300 by default: test_request_timeout.py,
  test_the_defaults;
- cookies that do not reach the next call: test_request_cookies.py,
  test_the_next_call_starts_without_cookies and test_cookies_kept_if_asked;
- AsyncRequest and `proxy`: test_request_cookies.py,
  test_async_request_keeps_its_cookies_with_a_proxy_too (they are shared) and
  test_cookies_kept_by_a_proxied_call (make_request shares none by default);
- the growing wait of Playwright after a 429: test_request_waits.py,
  test_what_the_caller_says;
- redirect loops, URLs that cannot be requested, mistakes in the call and what
  `json_response_check` accepts: test_request_failures.py.
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from esuls import request_cli
from esuls.request_cli import (
    AsyncRequest,
    _httpx,
    _playwright,
    _retry,
    make_request,
    make_request_cffi,
    make_request_playwright,
)


async def _async_request(url, **kwargs):
    async with AsyncRequest() as client:
        return await client.request(url, **kwargs)


every = pytest.mark.parametrize(
    "client", [make_request, _async_request, make_request_cffi], ids=["make_request", "AsyncRequest", "cffi"])
httpx_only = pytest.mark.parametrize(
    "client", [make_request, _async_request], ids=["make_request", "AsyncRequest"])


async def pages_opened(status, **kwargs):
    """How many pages Playwright opens for a page that stays on `status`."""
    pages = []

    async def new_page():
        pages.append(MagicMock(url="https://example.com", close=AsyncMock(), content=AsyncMock(return_value="")))
        pages[-1].goto = AsyncMock(return_value=MagicMock(status=status, headers={}))
        return pages[-1]

    with (patch.object(_playwright, "_get_playwright_browser", AsyncMock(return_value=MagicMock(new_page=new_page))),
          patch("esuls.request_cli._playwright._hide_headless", AsyncMock())):
        await make_request_playwright(
            "https://example.com", wait_seconds=0, exception_sleep=0, jitter=0, **kwargs)
    return len(pages)


# ─── every status that was not 2xx was repeated ───────────────────────────

EVERY_STATUS = list(range(300, 600))


@pytest.mark.parametrize("status", [300, 304, 400, 404, 499])
@every
async def test_every_failed_status_repeated_again(server, client, status):
    server.reply = lambda request: (status, [], b"")  # a 3xx with nowhere to go
    await client(server.url, exception_sleep=0)
    assert len(server.seen) == 1
    server.requests.clear()
    await client(server.url, exception_sleep=0, retry_status_codes=EVERY_STATUS)
    assert len(server.seen) == 3


@httpx_only
async def test_a_redirect_not_followed_repeated_again(server, client):
    server.answers = [301]
    await client(server.url, follow_redirects=False, exception_sleep=0, retry_status_codes=EVERY_STATUS)
    assert len(server.seen) == 3


async def test_playwright_repeats_every_status_again():
    assert await pages_opened(404) == 1
    assert await pages_opened(404, retry_status_codes=EVERY_STATUS) == 3


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_playwright_repeats_a_3xx_again(status):
    assert await pages_opened(status, timeout_request=0.01) == 1
    again = await pages_opened(status, timeout_request=0.01, retry_status_codes=[301, 302, 303, 307, 308])
    assert again == 3


# ─── a 2xx without the expected JSON was repeated ─────────────────────────


@httpx_only
async def test_a_wrong_json_is_asked_again_by_the_caller(server, client):
    server.reply = lambda request: (200, [], b'{"data": 1}' if len(server.seen) == 3 else b"{}")
    for _ in range(10):
        response = await client(server.url, json_response=True, json_response_check="data")
        if response is not None:
            break
    assert response.json() == {"data": 1}
    assert len(server.seen) == 3  # one request for each call


@httpx_only
@pytest.mark.parametrize("body", [b'["data"]', b'"the data"'])
async def test_the_key_checked_by_the_caller(server, client, body):
    server.body = body
    response = await client(server.url, json_response=True)
    assert "data" in response.json()


# ─── NaN, that make_request_cffi sent ─────────────────────────────────────


async def test_nan_sent_with_data(server):
    bodies = []
    server.reply = lambda request: (bodies.append(request.headers["content-length"]) or (200, [], b""))
    body = json.dumps({"a": float("nan")})
    response = await make_request_cffi(
        server.url, method="PUT", data=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 200 and bodies == [str(len(body))]


def test_the_old_reset_of_the_browser_is_gone():
    assert not hasattr(_playwright, "_reset_playwright_browser")


# ─── attempts and time ────────────────────────────────────────────────────


@httpx_only
async def test_ten_attempts_again(server, client):
    server.answers = [500]
    await client(server.url, max_attempt=10, exception_sleep=0)
    assert len(server.seen) == 10


@every
async def test_no_total_limit_again(server, client, monkeypatch):
    """The waits are of 400 s, and not waited."""
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(_retry, "asyncio", SimpleNamespace(
        get_running_loop=asyncio.get_running_loop, timeout_at=asyncio.timeout_at, sleep=sleep))
    server.answers = [500]
    await client(server.url, exception_sleep=400, jitter=0)
    assert (len(server.seen), waits) == (1, [])
    server.requests.clear()
    await client(server.url, exception_sleep=400, jitter=0, total_timeout=None)
    assert (len(server.seen), waits) == (3, [400, 400])


# ─── params ───────────────────────────────────────────────────────────────


async def query(server, client, path, params):
    await client(server.url + path, params=params, max_attempt=1)
    return server.requests[-1].target.partition("?")[2]


@httpx_only
async def test_empty_values_left_out_again(server, client):
    params = {"a": 0, "b": False, "c": "", "d": [], "e": {}, "f": 0.0, "g": 1}
    assert await query(server, client, "", params) == "a=0&b=false&c=&e=%7B%7D&f=0.0&g=1"
    assert await query(server, client, "", {"g": params["g"]}) == "g=1"  # 0.32 sent this


async def test_cffi_sends_the_text_none_again(server):
    assert await query(server, make_request_cffi, "", {"key": None}) == ""
    assert await query(server, make_request_cffi, "", {"key": "None"}) == "key=None"


@every
async def test_the_query_of_the_url_dropped_again(server, client):
    assert await query(server, client, "?x=1", {"g": 1}) == "x=1&g=1"
    assert await query(server, client, "", {"g": 1}) == "g=1"


# ─── cookies ──────────────────────────────────────────────────────────────


async def test_cffi_keeps_the_cookies_passed_again(server):
    server.reply = lambda request: (200, [], request.headers.get("cookie", "").encode())
    await make_request_cffi(server.url, cookies={"mine": "1"})
    assert (await make_request_cffi(server.url)).text == ""
    await make_request_cffi(server.url, cookies={"mine": "1"}, keep_cookies=True)
    assert (await make_request_cffi(server.url, keep_cookies=True)).text == "mine=1"


# ─── private names ────────────────────────────────────────────────────────


@pytest.mark.parametrize("module, name", [
    (_httpx, "_domain_client"),
    (_playwright, "_get_playwright_browser"),
    (_retry, "_apply_jitter"),
])
def test_private_names_are_in_the_modules(module, name):
    assert hasattr(module, name) and not hasattr(request_cli, name)


@pytest.mark.parametrize("module", [
    "_httpx", "_cffi", "_playwright", "_client", "_errors", "_retry", "_state", "_url", "_response"])
def test_the_modules_the_guide_names(module):
    __import__(f"esuls.request_cli.{module}")
