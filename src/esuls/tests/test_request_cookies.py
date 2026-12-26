"""
Which cookies request_cli sends back: those of the call, unless asked to keep them.
"""
import asyncio
from urllib.parse import urlsplit

import pytest

from esuls.request_cli import AsyncRequest, close_shared_client, make_request, make_request_cffi


def site(request):
    """`/set?a=1` sets a cookie; `/gate` sets one and redirects to itself, until
    it gets it; `/busy?1` does so with a 503. The body is what was received."""
    path, query = urlsplit(request.target)[2:4]
    sent = request.headers.get("cookie", "")
    if path == "/set":
        return 200, [f"Set-Cookie: {query}; Path=/"], sent.encode()
    if path == "/gate" and "gate=" not in sent:
        return 302, [f"Set-Cookie: gate={query}; Path=/", f"Location: {request.target}"], b""
    if path == "/busy" and "busy=" not in sent:
        return 503, [f"Set-Cookie: busy={query}; Path=/"], b""
    return 200, [], sent.encode()


@pytest.fixture
def web(server):
    server.reply = site
    return server


async def _async_request(url, **kwargs):
    async with AsyncRequest() as client:
        return await client.request(url, **kwargs)


both = pytest.mark.parametrize("client", [make_request, make_request_cffi])
every = pytest.mark.parametrize("client", [make_request, _async_request, make_request_cffi])


@every
async def test_a_redirect_that_wants_its_cookie(web, client):
    response = await client(web.url + "gate?1", max_attempt=1)
    assert response.text == "gate=1"


@every
async def test_a_retry_that_wants_the_cookie_of_the_failure(web, client):
    response = await client(web.url + "busy?1", max_attempt=2, exception_sleep=0)
    assert response.text == "busy=1"


@both
async def test_the_next_call_starts_without_cookies(web, client):
    for path in ("set?user=A", "gate?A"):
        await client(web.url + path, cookies={"mine": "1"})
        assert (await client(web.url)).text == ""


@both
@pytest.mark.parametrize("path", ["gate", "busy"])
async def test_calls_at_the_same_time_do_not_mix(web, client, path):
    """After a 503 the others have the time to receive their cookies too."""
    responses = await asyncio.gather(*[
        client(f"{web.url}{path}?{i}", max_attempt=2, exception_sleep=0.1, jitter=0) for i in range(20)])
    assert [r.text for r in responses] == [f"{path}={i}" for i in range(20)]


@both
async def test_cookies_kept_if_asked(web, client):
    await client(web.url + "set?user=A", keep_cookies=True)
    assert (await client(web.url)).text == ""
    assert (await client(web.url, keep_cookies=True)).text == "user=A"
    # Not those that came without verifying the server, or the other way round.
    assert (await client(web.url, keep_cookies=True, verify_ssl=False)).text == ""
    await close_shared_client()
    assert (await client(web.url, keep_cookies=True)).text == ""


async def test_cookies_kept_by_a_proxied_call(web):
    """The server is the proxy here: a plain HTTP one gets the whole URL."""
    options = {"proxy": web.url, "max_attempt": 1}
    await make_request("http://site.test/set?user=A", keep_cookies=True, **options)
    assert (await make_request("http://site.test/", **options)).text == ""
    assert (await make_request("http://site.test/", keep_cookies=True, **options)).text == "user=A"
    assert (await make_request("http://other.test/", keep_cookies=True, **options)).text == ""


@pytest.mark.parametrize("login, page", [(True, True), (True, False), (False, True)])
async def test_async_request_keeps_its_cookies_with_a_proxy_too(web, login, page):
    host = web.url.removeprefix("http://")
    async with AsyncRequest() as client:
        await client.request(f"http://{host}set?user=A", proxy=web.url if login else None)
        response = await client.request(f"http://{host}", proxy=web.url if page else None)
        assert response.text == "user=A"
    async with client:
        assert (await client.request(web.url)).text == ""


@both
async def test_calls_share_their_connection(web, client):
    for path in ("set?a=1", "gate?1", ""):
        await client(web.url + path)
    assert web.accepted == 1


async def test_the_proxy_of_the_environment_is_used(web, monkeypatch):
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTP_PROXY", web.url)
    await make_request("http://site.test/page", max_attempt=1)
    assert [r.target for r in web.requests] == ["http://site.test/page"]
