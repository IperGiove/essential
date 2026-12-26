"""
The retry rule of request_cli, the same for every client: what is repeated,
what is not, and how many times the server is really asked.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from esuls.request_cli import (
    AsyncRequest,
    close_shared_client,
    make_request,
    make_request_cffi,
    make_request_playwright,
)

DROP = 0  # the server closes the connection without answering


class Server:
    """Answers with the statuses in `answers`, one per request, the last one
    for ever; `seen` holds the methods it was asked with."""

    def __init__(self) -> None:
        self.answers: list[int] = [200]
        self.body = b"{}"
        self.seen: list[str] = []
        self.url = ""

    async def handle(self, reader, writer) -> None:
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode("latin1").lower()
                if "content-length: " in head:
                    await reader.readexactly(int(head.split("content-length: ")[1].split("\r\n")[0]))
                status = self.answers[min(len(self.seen), len(self.answers) - 1)]
                self.seen.append(head.split(" ")[0].upper())
                if status == DROP:
                    break
                location = "Location: /elsewhere\r\n" if 300 <= status < 400 else ""
                writer.write(f"HTTP/1.1 {status} X\r\n{location}Content-Length: {len(self.body)}\r\n\r\n".encode()
                             + self.body)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


@pytest_asyncio.fixture
async def server():
    s = Server()
    listener = await asyncio.start_server(s.handle, "127.0.0.1", 0)
    s.url = f"http://127.0.0.1:{listener.sockets[0].getsockname()[1]}/"
    yield s
    await close_shared_client()
    listener.close()


async def _async_request(url, **kwargs):
    async with AsyncRequest() as client:
        return await client.request(url, **kwargs)


@pytest.fixture(params=[make_request, _async_request, make_request_cffi],
                ids=["make_request", "AsyncRequest", "cffi"])
def ask(request):
    """A client that makes up to 4 attempts, without waiting between them."""
    async def call(url, **kwargs):
        return await request.param(url, **{"max_attempt": 4, "exception_sleep": 0, "jitter": 0, **kwargs})
    return call


@pytest.mark.parametrize("status", [400, 401, 403, 404, 410])
async def test_an_answer_that_would_not_change_is_asked_once(server, ask, status):
    server.answers = [status]
    assert await ask(server.url) is None
    assert len(server.seen) == 1
    response = await ask(server.url, force_response=True)
    assert response.status_code == status


@pytest.mark.parametrize("answer", [408, 429, 500, 503, DROP])
async def test_a_passing_failure_is_retried(server, ask, answer):
    server.answers = [answer, answer, 200]
    response = await ask(server.url)
    assert response.status_code == 200
    assert len(server.seen) == 3


@pytest.mark.parametrize("answer", [500, DROP])
async def test_the_attempts_end(server, ask, answer):
    server.answers = [answer]
    assert await ask(server.url) is None
    assert len(server.seen) == 4


@pytest.mark.parametrize("answer", [408, 429, 500, DROP])
@pytest.mark.parametrize("method", ["POST", "PATCH"])
async def test_a_post_is_sent_once(server, ask, method, answer):
    """The server may have carried it out before failing."""
    server.answers = [answer, 200]
    assert await ask(server.url, method=method, json_data={"order": 1}) is None
    assert server.seen == [method]


@pytest.mark.parametrize("answer", [500, DROP])
async def test_a_post_is_retried_if_asked(server, ask, answer):
    server.answers = [answer, answer, 200]
    response = await ask(server.url, method="POST", json_data={"query": 1}, retry_post=True)
    assert response.status_code == 200
    assert server.seen == ["POST"] * 3


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
async def test_what_can_be_repeated_safely_is_retried(server, ask, method):
    server.answers = [500, 200]
    assert (await ask(server.url, method=method)).status_code == 200
    assert server.seen == [method] * 2


async def test_other_statuses_are_retried_if_asked(server, ask):
    server.answers = [403, 403, 200]
    assert (await ask(server.url, retry_status_codes=[403])).status_code == 200
    assert len(server.seen) == 3


async def test_a_status_not_to_retry_wins(server, ask):
    server.answers = [500]
    assert await ask(server.url, retry_status_codes=[500], no_retry_status_codes=[500]) is None
    assert len(server.seen) == 1


async def test_the_wait_doubles_only_on_429(server, ask):
    server.answers = [429, 429, 500, 429, 200]
    waits = []
    with patch("esuls.request_cli._retry._apply_jitter", side_effect=lambda delay, _: waits.append(delay) or 0):
        await ask(server.url, max_attempt=5, exception_sleep=20)
    assert waits == [20, 40, 20, 120]


@pytest.mark.parametrize("client", [make_request, _async_request])
async def test_a_redirect_not_followed_is_asked_once(server, client):
    server.answers = [301]
    response = await client(server.url, follow_redirects=False, force_response=True, exception_sleep=0)
    assert response.status_code == 301
    assert len(server.seen) == 1


@pytest.mark.parametrize("body", [b"<html>", b'{"error": 1}'])
@pytest.mark.parametrize("client", [make_request, _async_request])
async def test_a_body_that_is_not_the_json_expected_is_asked_once(server, client, body):
    options = {"json_response": True, "json_response_check": "data", "exception_sleep": 0}
    server.body = body
    assert await client(server.url, **options) is None
    assert len(server.seen) == 1
    # A failure before it is retried as always.
    server.seen.clear()
    server.answers, server.body = [500, 200], b'{"data": 1}'
    assert (await client(server.url, **options)).json() == {"data": 1}
    assert len(server.seen) == 2
    # The body of a failure is not looked at.
    server.seen.clear()
    server.answers, server.body = [404], body
    assert (await client(server.url, force_response=True, **options)).status_code == 404


@pytest.mark.parametrize("client", [make_request, _async_request])
async def test_a_failure_to_skip_is_asked_once(server, client):
    server.answers, server.body = [500], b"sold out"
    assert await client(server.url, skip_response=["sold out"], exception_sleep=0) is None
    assert len(server.seen) == 1


async def test_errors_no_attempt_can_solve(server):
    with patch("esuls.request_cli._retry._apply_jitter", return_value=0) as waited:
        assert await make_request("ftp://example.com/") is None
        waited.assert_not_called()
        server.answers = [301]  # for ever
        assert await make_request(server.url) is None
        waited.assert_not_called()


# ─── Playwright, with a fake browser ──────────────────────────────────────


async def _render(answers, **kwargs):
    """Ask a browser that opens a page per answer: a status, or an exception.
    Returns the result and how many pages were opened, all of them closed."""
    pages = []

    async def new_page():
        answer = answers[min(len(pages), len(answers) - 1)]
        page = MagicMock(url="https://example.com")
        page.goto = AsyncMock(side_effect=[answer if isinstance(answer, Exception)
                                           else MagicMock(status=answer, headers={})])
        page.content = AsyncMock(return_value="<html></html>")
        page.close = AsyncMock()
        pages.append(page)
        return page

    browser = MagicMock(new_page=new_page)
    with (patch("esuls.request_cli._playwright._get_playwright_browser", return_value=browser),
          patch("playwright_stealth.stealth_async", AsyncMock())):
        response = await make_request_playwright(
            "https://example.com", wait_seconds=0, exception_sleep=0, jitter=0, **kwargs)
    for page in pages:
        page.close.assert_awaited_once()
    return response, len(pages)


async def test_playwright_follows_the_same_rule():
    assert await _render([404]) == (None, 1)
    assert await _render([500]) == (None, 3)
    response, pages = await _render([503, OSError("crash"), 200])
    assert (response.status_code, pages) == (200, 3)
    response, pages = await _render([403, 200], retry_status_codes=[403])
    assert (response.status_code, pages) == (200, 2)


async def test_playwright_waits_for_the_page_behind_a_challenge():
    """The first answer is a 307 whose script sets a cookie and reloads. A new
    attempt would start it again, without the cookie."""
    page = MagicMock(url="https://example.com", close=AsyncMock(), wait_for_load_state=AsyncMock())
    page.content = AsyncMock(return_value="<html>real</html>")
    handlers = {}
    page.on = lambda event, handler: handlers.__setitem__(event, handler)

    def answer(status):
        response = MagicMock(status=status, headers={}, frame=page.main_frame)
        handlers["response"](response)
        handlers["domcontentloaded"](page)
        return response

    async def goto(*_, **__):
        asyncio.get_running_loop().call_later(0.05, answer, 200)
        return answer(307)

    page.goto = goto
    browser = MagicMock(new_page=AsyncMock(return_value=page))
    with (patch("esuls.request_cli._playwright._get_playwright_browser", return_value=browser),
          patch("playwright_stealth.stealth_async", AsyncMock())):
        response = await make_request_playwright("https://example.com", timeout_request=5)
    assert (response.status_code, response.text) == (200, "<html>real</html>")
    browser.new_page.assert_awaited_once()


async def test_playwright_does_not_repeat_a_challenge_that_never_ends():
    assert await _render([307], timeout_request=0.05) == (None, 1)
    response, pages = await _render([307], timeout_request=0.05, force_response=True)
    assert (response.status_code, pages) == (307, 1)


async def test_playwright_restarts_a_browser_that_hangs():
    with patch("esuls.request_cli._playwright._reset_playwright_browser", AsyncMock()) as reset:
        response, pages = await _render([TimeoutError(), 200])
        assert (response.status_code, pages) == (200, 2)
        reset.assert_awaited_once()
