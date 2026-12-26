"""
The query that request_cli really sends: `params`, and what `url` already has.
"""
import pytest
from loguru import logger

from esuls.request_cli import AsyncRequest, make_request, make_request_cffi


async def _async_request(url, **kwargs):
    async with AsyncRequest() as client:
        return await client.request(url, **kwargs)


@pytest.fixture(params=[make_request, _async_request, make_request_cffi],
                ids=["make_request", "AsyncRequest", "cffi"])
def query(request, server):
    """The query the server receives, for that of the URL and the `params`."""
    async def call(in_url, params):
        await request.param(f"{server.url}{in_url}", params=params, max_attempt=1)
        return server.requests[-1].target.partition("?")[2]
    return call


async def test_only_none_is_left_out(query):
    params = {"page": 0, "all": False, "q": "", "sort": None, "size": 10}
    assert await query("", params) == "page=0&all=false&q=&size=10"
    assert await query("", {"sort": None}) == ""


async def test_what_is_encoded(query):
    assert await query("", {"q": "a b&c", "id": [1, 2], "f": {"k": 1}}) == "q=a+b%26c&id=1&id=2&f=%7B%22k%22%3A+1%7D"


@pytest.mark.parametrize("params", [None, {}, {"b": None}])
async def test_the_query_in_the_url_stays_without_params(query, params):
    assert await query("?a=1", params) == "a=1"


async def test_the_query_in_the_url_stays_as_written(query):
    """A signature covers the text: `%20` must not become `+`."""
    signed = "?sig=x%2Fy%20z&flag&empty="
    assert await query(signed, {"page": 2}) == "sig=x%2Fy%20z&flag&empty=&page=2"


async def test_a_key_given_again_is_replaced(query):
    assert await query("?page=1&a=1&page=3&my%20key=1", {"page": 2, "my key": 5}) == "a=1&page=2&my+key=5"


async def test_an_empty_list_adds_nothing(query):
    """It still replaces the key of the URL, as any other value does."""
    assert await query("?a=1", {"id": []}) == "a=1"
    assert await query("?id=3&a=1", {"id": []}) == "a=1"
    assert await query("?id=3", {"id": [], "b": 2}) == "b=2"
    assert await query("", {"id": []}) == ""


async def test_params_do_not_reach_the_log(server):
    server.answers = [500]
    lines = []
    sink = logger.add(lines.append, level="DEBUG")
    try:
        for client in (make_request, _async_request, make_request_cffi):
            await client(server.url, params={"key": "SECRET"}, max_attempt=2, exception_sleep=0)
            await client(server.url, params={"key": "SECRET"}, max_body_bytes=1)
    finally:
        logger.remove(sink)
    assert len(lines) >= 9 and "key=SECRET" in server.requests[-1].target
    assert not any("SECRET" in line for line in lines)
