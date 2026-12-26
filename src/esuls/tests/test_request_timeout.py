"""
How long a call of request_cli can last: `total_timeout`, for all of it.
"""
import asyncio
import inspect
import time

import pytest
from loguru import logger

from esuls.request_cli import AsyncRequest, make_request, make_request_cffi, make_request_playwright
from esuls.tests._server import DRIP


async def _async_request(url, **kwargs):
    async with AsyncRequest() as client:
        return await client.request(url, **kwargs)


@pytest.fixture(params=[make_request, _async_request, make_request_cffi],
                ids=["make_request", "AsyncRequest", "cffi"])
def ask(request):
    """A call, and how many seconds it lasted."""
    async def call(url, **kwargs):
        start = time.monotonic()
        response = await request.param(url, **{"jitter": 0, **kwargs})
        return response, time.monotonic() - start
    return call


@pytest.fixture
def warnings():
    lines = []
    sink = logger.add(lines.append, level="WARNING", format="{message}")
    yield lines
    logger.remove(sink)


@pytest.mark.parametrize("client", [make_request, AsyncRequest.request, make_request_cffi, make_request_playwright])
def test_the_defaults(client):
    parameters = inspect.signature(client).parameters
    assert (parameters["max_attempt"].default, parameters["total_timeout"].default) == (3, 300)


async def test_three_attempts_by_default(server, ask):
    server.answers = [500]
    await ask(server.url, exception_sleep=0)
    assert len(server.seen) == 3


async def test_a_body_that_never_ends(server, ask, warnings):
    """Each byte comes in time for `timeout_request`."""
    server.answers = [DRIP]
    async with asyncio.timeout(5):
        response, seconds = await ask(server.url, params={"key": "SECRET"}, total_timeout=0.3)
    assert response is None and 0.3 <= seconds < 1
    assert len(server.seen) == 1
    [warning] = warnings
    assert "total_timeout=0.3s" in warning and "SECRET" not in warning


async def test_the_attempts_and_the_waits_count(server, ask, warnings):
    server.answers = [500]
    response, seconds = await ask(server.url, max_attempt=30, exception_sleep=0.1, total_timeout=0.35)
    assert response is None and seconds < 0.35
    assert 2 <= len(server.seen) <= 4
    assert len(warnings) == 1 and f"attempt {len(server.seen)}/30" in warnings[0]


async def test_a_wait_that_would_end_too_late_is_not_started(server, ask, warnings):
    server.answers = [503]
    response, seconds = await ask(server.url, exception_sleep=10, total_timeout=5, force_response=True)
    assert response.status_code == 503 and seconds < 1
    assert len(server.seen) == len(warnings) == 1


async def test_the_last_failure_is_returned_if_asked(server, ask):
    server.answers = [503, DRIP]
    async with asyncio.timeout(5):
        response, _ = await ask(server.url, exception_sleep=0, total_timeout=0.3, force_response=True)
    assert response.status_code == 503
    assert len(server.seen) == 2


@pytest.mark.parametrize("total_timeout", [None, 5])
async def test_a_call_in_time(server, ask, warnings, total_timeout):
    server.answers = [500, 200]
    response, _ = await ask(server.url, exception_sleep=0.05, total_timeout=total_timeout)
    assert response.status_code == 200 and not warnings


async def test_the_last_attempt_that_fails_is_not_out_of_time(server, ask, warnings):
    server.answers = [500]
    response, _ = await ask(server.url, max_attempt=2, exception_sleep=0, total_timeout=5)
    assert response is None and not warnings


async def test_the_client_can_be_used_again(server, ask):
    server.answers = [DRIP, 200]
    async with asyncio.timeout(5):
        assert (await ask(server.url, total_timeout=0.1))[0] is None
        assert (await ask(server.url))[0].status_code == 200
