"""
Tests for request_cli HTTP utilities.
"""
import asyncio
import json
from contextlib import nullcontext
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock, patch, MagicMock

from esuls.request_cli import (
    Response,
    AsyncRequest,
    make_request,
    make_request_cffi,
    make_request_playwright,
    close_shared_client,
)
from esuls.request_cli._httpx import _get_user_agent, _PooledClient
from esuls.request_cli._playwright import _get_playwright_browser
from esuls.request_cli._retry import _apply_jitter
from esuls.request_cli._state import _req_loop_state
from esuls.request_cli._url import _extract_domain


async def test_response_object():
    """Test Response dataclass creation and accessors."""
    resp = Response(
        status_code=200,
        headers={"content-type": "application/json"},
        _content=b'{"key": "value"}',
        text='{"key": "value"}',
        url="https://example.com",
    )
    assert resp.status_code == 200
    assert resp.content == b'{"key": "value"}'
    assert resp.json() == {"key": "value"}
    assert resp.url == "https://example.com"
    assert resp.headers["content-type"] == "application/json"
    print("  [PASS] Response object creation and accessors")


async def test_response_json_error():
    """Test Response.json() raises on invalid JSON."""
    resp = Response(
        status_code=200,
        headers={},
        _content=b"not json",
        text="not json",
    )
    try:
        resp.json()
        assert False, "Should have raised JSONDecodeError"
    except json.JSONDecodeError:
        pass
    print("  [PASS] Response.json() raises on invalid JSON")


async def test_extract_domain():
    """Test domain extraction from URLs."""
    assert _extract_domain("https://example.com/path") == "https://example.com"
    assert _extract_domain("http://api.test.io:8080/v1") == "http://api.test.io:8080"
    assert _extract_domain("https://a.b.c/x?q=1") == "https://a.b.c"
    print("  [PASS] Domain extraction")


async def test_apply_jitter():
    """Test jitter calculation."""
    assert _apply_jitter(10.0, 0) == 10.0
    assert _apply_jitter(10.0, -1) == 10.0

    result = _apply_jitter(10.0, 0.5)
    assert 10.0 <= result <= 15.0
    print("  [PASS] Jitter calculation")


async def test_get_user_agent_fallback():
    """Test that _get_user_agent returns fallback on failure."""
    with patch("esuls.request_cli._httpx._user_agent_cache", {"instance": None}):
        # UserAgent is imported function-local (fake_useragent is an optional
        # `scraping` dep), so patch it at its source module, not on request_cli.
        with patch(
            "fake_useragent.UserAgent",
            side_effect=OSError("test"),
        ):
            agent = await _get_user_agent()
            assert "Mozilla" in agent
    print("  [PASS] UserAgent fallback on error")


# ─── streaming-mock helpers ───────────────────────────────────────────────
#
# `_run_with_retry` now drives requests through `client.stream(...)`, an
# async context manager that yields a response whose body is consumed via
# `aiter_bytes()`. These helpers impersonate that surface so the existing
# tests don't need to know about it individually. Two flavours:
#   - `_make_streaming_mock_client` for happy/non-2xx paths
#   - `_make_failing_mock_client`   for transport-error retry paths


def _make_streaming_mock_client(
    status_code: int = 200,
    body: bytes = b"ok",
    encoding: str = "utf-8",
    headers: Optional[Dict[str, str]] = None,
):
    """Mock httpx.AsyncClient whose .stream(...) yields a one-chunk response.

    Returns (mock_client, captured) — `captured` accumulates one dict per
    call with the stream kwargs, so tests can assert the per-call payload
    that was forwarded.
    """
    captured: list[Dict[str, Any]] = []

    response_headers = dict(headers or {"content-type": "text/html"})
    # If Content-Length is not provided we leave it absent so the cap
    # check falls through to streaming — closer to real-world chunked
    # transfer behaviour. Tests that need a specific CL can pass headers.

    def fake_stream(method, url, **kwargs):
        captured.append({"method": method, "url": url, **kwargs})

        class _StreamResp:
            def __init__(self):
                self.status_code = status_code
                self.encoding = encoding
                self.headers = response_headers
                self.url = url

            async def aiter_bytes(self):
                yield body

        class _CM:
            async def __aenter__(self):
                return _StreamResp()

            async def __aexit__(self, *a):
                return False

        return _CM()

    mock_client = MagicMock()
    mock_client.stream = MagicMock(side_effect=fake_stream)
    mock_client.aclose = AsyncMock()
    mock_client.is_closed = False
    return mock_client, captured


def _make_failing_mock_client(exc: BaseException):
    """Mock httpx.AsyncClient whose .stream(...) raises on enter."""
    def fake_stream(method, url, **kwargs):
        class _CM:
            async def __aenter__(self):
                raise exc
            async def __aexit__(self, *a):
                return False
        return _CM()

    mock_client = MagicMock()
    mock_client.stream = MagicMock(side_effect=fake_stream)
    mock_client.aclose = AsyncMock()
    mock_client.is_closed = False
    return mock_client


async def test_make_request_success():
    """Test make_request with a mocked successful response."""
    mock_client, _ = _make_streaming_mock_client(
        status_code=200, body=b"<html>OK</html>",
    )

    with patch(
        "esuls.request_cli._httpx._domain_client",
        return_value=nullcontext(mock_client),
    ):
        resp = await make_request("https://example.com", method="GET")

    assert resp is not None
    assert resp.status_code == 200
    assert resp.text == "<html>OK</html>"
    print("  [PASS] make_request success")


async def test_make_request_retry_on_error():
    """Test make_request retries on HTTP errors then returns None."""
    mock_client = _make_failing_mock_client(OSError("connection refused"))

    with patch(
        "esuls.request_cli._httpx._domain_client",
        return_value=nullcontext(mock_client),
    ):
        resp = await make_request(
            "https://example.com",
            max_attempt=2,
            exception_sleep=0,
            jitter=0,
        )

    assert resp is None
    assert mock_client.stream.call_count == 2
    print("  [PASS] make_request retry on error")


async def test_make_request_force_response():
    """Test make_request returns response on failure when force_response=True."""
    mock_client, _ = _make_streaming_mock_client(
        status_code=500, body=b"error",
    )

    with patch(
        "esuls.request_cli._httpx._domain_client",
        return_value=nullcontext(mock_client),
    ):
        resp = await make_request(
            "https://example.com",
            max_attempt=1,
            force_response=True,
            exception_sleep=0,
            jitter=0,
        )

    assert resp is not None
    assert resp.status_code == 500
    print("  [PASS] make_request force_response on failure")


async def test_make_request_no_retry_status():
    """Test make_request exits immediately for no-retry status codes."""
    mock_client, _ = _make_streaming_mock_client(
        status_code=404, body=b"not found",
    )

    with patch(
        "esuls.request_cli._httpx._domain_client",
        return_value=nullcontext(mock_client),
    ):
        resp = await make_request(
            "https://example.com",
            max_attempt=5,
            no_retry_status_codes=[404],
            force_response=True,
            exception_sleep=0,
            jitter=0,
        )

    assert resp is not None
    assert resp.status_code == 404
    assert mock_client.stream.call_count == 1
    print("  [PASS] make_request no-retry status code")


async def test_close_shared_client():
    """Test close_shared_client cleans up the current loop's clients."""
    mock_client = AsyncMock()
    mock_client.is_closed = False

    pool = _req_loop_state().domain_clients
    pool["https://a.com:h2:nv"] = _PooledClient(mock_client)
    try:
        await close_shared_client()
        mock_client.aclose.assert_awaited_once()
        assert "https://a.com:h2:nv" not in pool
    finally:
        # Defensive: ensure no leak even if assertion fails
        pool.pop("https://a.com:h2:nv", None)
    print("  [PASS] close_shared_client")


async def test_make_request_cffi_mocked():
    """Test make_request_cffi with mocked curl_cffi session."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.headers = {"content-type": "text/html"}
    mock_response.content = b"<html>cffi</html>"
    mock_response.encoding = "utf-8"
    mock_response.url = "https://example.com"

    mock_session = MagicMock()
    mock_session.request = AsyncMock(return_value=mock_response)

    with patch(
        "esuls.request_cli._cffi._get_session_cffi",
        return_value=mock_session,
    ):
        result = await make_request_cffi("https://example.com")

    assert result is not None
    assert result.status_code == 200
    assert result.text == "<html>cffi</html>"
    print("  [PASS] make_request_cffi success")


async def test_make_request_cffi_error():
    """Test make_request_cffi returns None on error."""
    mock_session = MagicMock()
    mock_session.request = AsyncMock(side_effect=OSError("fail"))

    with patch(
        "esuls.request_cli._cffi._get_session_cffi",
        return_value=mock_session,
    ):
        result = await make_request_cffi(
            "https://example.com",
            max_attempt=1,
            exception_sleep=0,
            jitter=0,
        )

    assert result is None
    print("  [PASS] make_request_cffi returns None on error")


def _make_mock_client(status_code=200, body=b"ok", text=None):
    """Build a MagicMock httpx.AsyncClient that records stream() kwargs.

    Back-compat shim over `_make_streaming_mock_client` so the existing
    AsyncRequest tests don't need to know that the transport surface is
    `.stream(...)` rather than `.request(...)`. `text` is ignored: the
    streaming response derives text from `body` via the configured
    encoding (utf-8), so a caller asking for a specific text body should
    pass it as `body` bytes.
    """
    return _make_streaming_mock_client(status_code=status_code, body=body)


async def test_async_request_per_call_headers_cookies():
    """REGRESSION: AsyncRequest must pass per-call headers/cookies on every
    call. Pre-fix the values from the FIRST call were baked into the client
    and subsequent calls' values were silently ignored.
    """
    mock_client, captured = _make_mock_client()

    with patch(
        "esuls.request_cli._httpx.httpx.AsyncClient",
        return_value=mock_client,
    ):
        async with AsyncRequest() as req:
            await req.request(
                "https://example.com",
                headers={"X-Call": "1"},
                cookies={"session": "first"},
                max_attempt=1, exception_sleep=0, jitter=0,
            )
            await req.request(
                "https://example.com",
                headers={"X-Call": "2"},
                cookies={"session": "second"},
                max_attempt=1, exception_sleep=0, jitter=0,
            )

    assert captured[0]["headers"] == {"X-Call": "1"}, captured
    assert captured[0]["cookies"] == {"session": "first"}, captured
    assert captured[1]["headers"] == {"X-Call": "2"}, captured
    assert captured[1]["cookies"] == {"session": "second"}, captured
    print("  [PASS] AsyncRequest applies per-call headers and cookies")


async def test_async_request_proxy_uses_one_shot_client():
    """When proxy is given, AsyncRequest creates and closes a one-shot client
    for that call only — the persistent instance client stays untouched.
    """
    persistent_client, _ = _make_mock_client()
    one_shot_client, captured = _make_mock_client()

    constructed = []

    def fake_constructor(*args, **kwargs):
        constructed.append(kwargs)
        # First call: persistent client (no proxy)
        # Second call: one-shot client (with a proxy)
        return one_shot_client if kwargs["proxy"] else persistent_client

    with patch(
        "esuls.request_cli._httpx.httpx.AsyncClient",
        side_effect=fake_constructor,
    ):
        req = AsyncRequest()
        # First call uses persistent client (no proxy)
        await req.request(
            "https://example.com",
            max_attempt=1, exception_sleep=0, jitter=0,
        )
        # The one-shot must NOT be closed yet (only persistent has run)
        one_shot_client.aclose.assert_not_called()
        persistent_client.aclose.assert_not_called()

        # Second call uses one-shot client (proxy set)
        await req.request(
            "https://example.com",
            proxy="http://proxy:8080",
            max_attempt=1, exception_sleep=0, jitter=0,
        )
        # The one-shot is closed after its single use; persistent stays open.
        one_shot_client.aclose.assert_awaited_once()
        persistent_client.aclose.assert_not_called()

    # Two AsyncClient instances were constructed
    assert len(constructed) == 2, constructed
    assert constructed[0]["proxy"] is None
    assert constructed[1]["proxy"].url == "http://proxy:8080"
    print("  [PASS] AsyncRequest with proxy creates and closes a one-shot client")


async def test_async_request_no_retry_status_codes():
    """AsyncRequest must support no_retry_status_codes (was missing pre-refactor)."""
    mock_client, _ = _make_mock_client(status_code=404, body=b"nf", text="nf")

    with patch(
        "esuls.request_cli._httpx.httpx.AsyncClient",
        return_value=mock_client,
    ):
        async with AsyncRequest() as req:
            resp = await req.request(
                "https://example.com",
                max_attempt=5,
                no_retry_status_codes=[404],
                force_response=True,
                exception_sleep=0,
                jitter=0,
            )

    assert resp is not None and resp.status_code == 404
    # Without no_retry_status_codes the loop would have done 5 calls;
    # with it, it bails out after the first attempt.
    assert mock_client.stream.call_count == 1, mock_client.stream.call_count
    print("  [PASS] AsyncRequest honours no_retry_status_codes")


async def test_async_request_jitter_applied():
    """AsyncRequest must apply jitter on retry sleeps (was missing pre-refactor).

    We patch _apply_jitter and assert it gets called with the configured
    jitter when AsyncRequest retries on a 500.
    """
    mock_client, _ = _make_mock_client(status_code=500, body=b"err", text="err")

    with patch(
        "esuls.request_cli._httpx.httpx.AsyncClient",
        return_value=mock_client,
    ), patch(
        "esuls.request_cli._retry._apply_jitter",
        wraps=_apply_jitter,
    ) as jitter_spy:
        async with AsyncRequest() as req:
            await req.request(
                "https://example.com",
                max_attempt=2,
                exception_sleep=0,
                jitter=0.42,
            )

    # _apply_jitter is called with (delay, 0.42) at least once on retry sleep.
    assert any(
        call.args[1] == 0.42 or call.kwargs.get("jitter") == 0.42
        for call in jitter_spy.call_args_list
    ), jitter_spy.call_args_list
    print("  [PASS] AsyncRequest applies jitter on retry sleeps")


async def test_async_request_persistent_client_reused():
    """Across many .request() calls without proxy, the same persistent
    httpx client is reused (the whole point of AsyncRequest)."""
    mock_client, captured = _make_mock_client()

    constructed = []

    def constructor(*args, **kwargs):
        constructed.append(kwargs)
        return mock_client

    with patch(
        "esuls.request_cli._httpx.httpx.AsyncClient",
        side_effect=constructor,
    ):
        async with AsyncRequest() as req:
            for _ in range(4):
                await req.request(
                    "https://example.com",
                    max_attempt=1, exception_sleep=0, jitter=0,
                )

    # Only ONE AsyncClient was constructed across 4 calls
    assert len(constructed) == 1, constructed
    assert mock_client.stream.call_count == 4
    print("  [PASS] AsyncRequest reuses the persistent client across calls")


async def test_playwright_browser_refresh_on_dead_process():
    """A disconnected (crashed) cached browser is replaced on next request.

    Pre-fix: `_get_playwright_browser` returned the dead handle forever,
    poisoning every subsequent call.
    """
    owner = _req_loop_state()
    dead_browser = MagicMock()
    dead_browser.is_connected = MagicMock(return_value=True)
    dead_browser.close = AsyncMock()
    dead_instance = MagicMock()
    dead_instance.stop = AsyncMock()
    dead_instance.chromium.launch = AsyncMock(return_value=dead_browser)

    fresh_browser = MagicMock()
    fresh_browser.is_connected = MagicMock(return_value=True)
    fresh_browser.close = AsyncMock()
    fresh_instance = MagicMock()
    fresh_instance.stop = AsyncMock()
    fresh_instance.chromium.launch = AsyncMock(return_value=fresh_browser)

    # Patch the playwright import so we don't need a real browser binary.
    fake_pw = MagicMock()
    fake_pw.start = AsyncMock(side_effect=[dead_instance, fresh_instance])
    fake_pw_factory = MagicMock(return_value=fake_pw)

    fake_module = MagicMock()
    fake_module.async_playwright = fake_pw_factory

    try:
        with patch.dict(
            "sys.modules",
            {"playwright.async_api": fake_module},
        ):
            assert await _get_playwright_browser(owner) is dead_browser
            dead_browser.is_connected.return_value = False  # the process dies
            result = await _get_playwright_browser(owner)
            if owner.background:
                await asyncio.wait(owner.background)

        # Dead browser was closed and a fresh one was launched.
        dead_browser.close.assert_awaited_once()
        dead_instance.stop.assert_awaited_once()
        assert result is fresh_browser, "should return the freshly launched browser"
        assert owner.chromium.browser is fresh_browser
    finally:
        await close_shared_client()
    print("  [PASS] _get_playwright_browser refreshes the dead browser")


async def test_playwright_networkidle_wait_used_and_timeout_tolerated():
    """make_request_playwright awaits networkidle (bounded by wait_seconds)
    and proceeds gracefully if the network never settles within budget.
    """
    success_resp = MagicMock()
    success_resp.status = 200
    success_resp.headers = {"content-type": "text/html"}

    page = MagicMock()
    page.set_default_timeout = MagicMock()
    page.add_init_script = AsyncMock()
    page.set_extra_http_headers = AsyncMock()
    page.goto = AsyncMock(return_value=success_resp)
    # Simulate a page with endless background traffic — wait_for_load_state
    # raises a TimeoutError-shaped exception. We must NOT abort the request;
    # the partial render is good enough.
    page.wait_for_load_state = AsyncMock(
        side_effect=Exception("Timeout 1500ms exceeded waiting for networkidle"),
    )
    page.content = AsyncMock(return_value="<html>partial</html>")
    page.url = "https://example.com"
    page.close = AsyncMock()

    browser = MagicMock()
    browser.is_connected = MagicMock(return_value=True)
    browser.new_page = AsyncMock(return_value=page)

    with patch(
        "esuls.request_cli._playwright._get_playwright_browser",
        AsyncMock(return_value=browser),
    ):
        resp = await make_request_playwright(
            "https://example.com",
            max_attempt=1,
            wait_seconds=1.5,
            exception_sleep=0,
            jitter=0,
        )

    # The wait was attempted with the configured budget converted to ms.
    page.wait_for_load_state.assert_awaited_once_with(
        "networkidle",
        timeout=1500,
    )
    # Despite the timeout, we returned the rendered content.
    assert resp is not None and resp.status_code == 200
    assert resp.text == "<html>partial</html>"
    # And we did NOT use the old fixed-sleep API.
    assert not hasattr(page, "wait_for_timeout") or not page.wait_for_timeout.called
    print("  [PASS] make_request_playwright uses networkidle and tolerates its timeout")


async def test_playwright_skips_wait_when_wait_seconds_zero():
    """wait_seconds=0 must skip the networkidle call entirely (no infinite wait)."""
    success_resp = MagicMock()
    success_resp.status = 200
    success_resp.headers = {}

    page = MagicMock()
    page.set_default_timeout = MagicMock()
    page.add_init_script = AsyncMock()
    page.set_extra_http_headers = AsyncMock()
    page.goto = AsyncMock(return_value=success_resp)
    page.wait_for_load_state = AsyncMock()
    page.content = AsyncMock(return_value="ok")
    page.url = "https://example.com"
    page.close = AsyncMock()

    browser = MagicMock()
    browser.is_connected = MagicMock(return_value=True)
    browser.new_page = AsyncMock(return_value=page)

    with patch(
        "esuls.request_cli._playwright._get_playwright_browser",
        AsyncMock(return_value=browser),
    ):
        resp = await make_request_playwright(
            "https://example.com",
            max_attempt=1,
            wait_seconds=0,
            exception_sleep=0,
            jitter=0,
        )

    assert resp is not None and resp.status_code == 200
    page.wait_for_load_state.assert_not_called()
    print("  [PASS] make_request_playwright skips networkidle when wait_seconds=0")


async def test_playwright_page_close_failure_does_not_abort_retry():
    """If page.close() raises during cleanup, the retry loop must continue."""

    # Page that succeeds on goto/wait but fails on close() the first time.
    fail_count = {"close": 0, "goto": 0}

    page1 = MagicMock()
    page1.set_default_timeout = MagicMock()
    page1.add_init_script = AsyncMock()
    page1.set_extra_http_headers = AsyncMock()
    page1.goto = AsyncMock(side_effect=Exception("simulated goto failure"))
    page1.content = AsyncMock(return_value="<html/>")
    page1.url = "https://example.com"

    async def failing_close():
        fail_count["close"] += 1
        raise RuntimeError("close failed too")
    page1.close = failing_close

    # On the second attempt, return success.
    success_resp = MagicMock()
    success_resp.status = 200
    success_resp.headers = {}

    page2 = MagicMock()
    page2.set_default_timeout = MagicMock()
    page2.add_init_script = AsyncMock()
    page2.set_extra_http_headers = AsyncMock()
    page2.goto = AsyncMock(return_value=success_resp)
    page2.wait_for_timeout = AsyncMock()
    page2.content = AsyncMock(return_value="<html>ok</html>")
    page2.url = "https://example.com/final"
    page2.close = AsyncMock()

    pages = iter([page1, page2])
    browser = MagicMock()
    browser.is_connected = MagicMock(return_value=True)
    browser.new_page = AsyncMock(side_effect=lambda **kw: next(pages))

    with patch(
        "esuls.request_cli._playwright._get_playwright_browser",
        AsyncMock(return_value=browser),
    ):
        resp = await make_request_playwright(
            "https://example.com",
            max_attempt=2,
            wait_seconds=0,
            exception_sleep=0,
            jitter=0,
        )

    assert resp is not None and resp.status_code == 200, resp
    assert fail_count["close"] == 1, (
        "first attempt's failing close() must have been called and swallowed"
    )
    page2.close.assert_awaited_once()
    print("  [PASS] make_request_playwright survives a failing page.close()")


async def test_playwright_stealth_applied_to_every_page():
    """tf-playwright-stealth owns the fingerprint surface, so every page
    produced by make_request_playwright must have stealth applied — i.e.
    add_init_script awaited and stealth's HTTP headers set. Without this
    test, a refactor that drops `await stealth_async(page)` would silently
    revert us to a vanilla, easily-fingerprinted browser.
    """
    success_resp = MagicMock()
    success_resp.status = 200
    success_resp.headers = {}

    page = MagicMock()
    page.set_default_timeout = MagicMock()
    page.add_init_script = AsyncMock()
    page.set_extra_http_headers = AsyncMock()
    page.goto = AsyncMock(return_value=success_resp)
    page.wait_for_load_state = AsyncMock()
    page.content = AsyncMock(return_value="ok")
    page.url = "https://example.com"
    page.close = AsyncMock()

    browser = MagicMock()
    browser.is_connected = MagicMock(return_value=True)
    browser.new_page = AsyncMock(return_value=page)

    with patch(
        "esuls.request_cli._playwright._get_playwright_browser",
        AsyncMock(return_value=browser),
    ):
        await make_request_playwright(
            "https://example.com",
            max_attempt=1,
            wait_seconds=0,
            exception_sleep=0,
            jitter=0,
        )

    page.add_init_script.assert_awaited_once()
    page.set_extra_http_headers.assert_awaited_once()
    # No UA passed to new_page — stealth is the single source of truth.
    browser.new_page.assert_awaited_once_with()
    print("  [PASS] make_request_playwright applies stealth to every page")


if __name__ == "__main__":
    from esuls.tests._common import run_test_suite

    async def run_all_tests():
        tests = [
            ("Response object", test_response_object),
            ("Response JSON error", test_response_json_error),
            ("Extract domain", test_extract_domain),
            ("Apply jitter", test_apply_jitter),
            ("UserAgent fallback", test_get_user_agent_fallback),
            ("make_request success", test_make_request_success),
            ("make_request retry", test_make_request_retry_on_error),
            ("make_request force_response", test_make_request_force_response),
            ("make_request no-retry status", test_make_request_no_retry_status),
            ("close_shared_client", test_close_shared_client),
            ("make_request_cffi success", test_make_request_cffi_mocked),
            ("make_request_cffi error", test_make_request_cffi_error),
            ("AsyncRequest per-call headers/cookies",
             test_async_request_per_call_headers_cookies),
            ("AsyncRequest proxy one-shot",
             test_async_request_proxy_uses_one_shot_client),
            ("AsyncRequest no_retry_status_codes",
             test_async_request_no_retry_status_codes),
            ("AsyncRequest jitter applied",
             test_async_request_jitter_applied),
            ("AsyncRequest persistent client reused",
             test_async_request_persistent_client_reused),
            ("playwright browser refresh on dead handle",
             test_playwright_browser_refresh_on_dead_process),
            ("playwright page.close failure does not abort retry",
             test_playwright_page_close_failure_does_not_abort_retry),
            ("playwright networkidle wait + timeout tolerated",
             test_playwright_networkidle_wait_used_and_timeout_tolerated),
            ("playwright wait_seconds=0 skips networkidle",
             test_playwright_skips_wait_when_wait_seconds_zero),
            ("playwright stealth applied to every page",
             test_playwright_stealth_applied_to_every_page),
        ]
        await run_test_suite("REQUEST CLI TESTS", tests)

    asyncio.run(run_all_tests())
