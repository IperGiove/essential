"""
How long a call waits before it is repeated, the same for every client: what the
server asks with `Retry-After`, what the caller says, or 2, 4, 8 and 10 seconds.
"""
import time
from email.utils import formatdate
from functools import partial

import pytest

from esuls.request_cli import (
    AsyncRequest, Client, Retry, _retry, make_request, make_request_cffi, make_request_playwright,
)
from esuls.tests._server import DROP


async def _async_request(url, **options):
    async with AsyncRequest() as session:
        return await session.request(url, **options)


async def _client(kind, url, max_attempt=3, total_timeout=300, force_response=True, **options):
    """`wait_seconds` is of the page, the others of `Retry`."""
    page = {"wait_seconds": options.pop("wait_seconds")} if kind == "playwright" else {}
    async with Client(kind, retry=Retry(attempts=max_attempt, **options), total_timeout=total_timeout) as client:
        return await client.get(url, **page)


CLIENTS = {
    "make_request": make_request, "AsyncRequest": _async_request, "Client httpx": partial(_client, "httpx"),
    "make_request_cffi": make_request_cffi, "Client cffi": partial(_client, "cffi"),
    "make_request_playwright": partial(make_request_playwright, wait_seconds=0),
    "Client playwright": partial(_client, "playwright", wait_seconds=0),
}


@pytest.fixture(params=CLIENTS)
def ask(request, server, browser):
    """Make a request to who answers with `answers` in turn, and `Retry-After` if
    given: the response, and how many times it was sent."""
    client = CLIENTS[request.param]

    async def with_a_server(answers, retry_after=None, **options):
        # One connection each: if one that was used is dropped, curl sends the request again by itself.
        lines = ["Connection: close", *([] if retry_after is None else [f"Retry-After: {retry_after}"])]
        server.reply = lambda _: (answers[len(server.requests) - 1], lines, b"{}")
        return await client(server.url, force_response=True, **options), len(server.requests)

    async def with_a_browser(answers, retry_after=None, **options):
        browser.answers = [OSError("crash") if answer == DROP else answer for answer in answers]
        browser.headers = {} if retry_after is None else {"retry-after": retry_after}
        return await client("https://example.com", force_response=True, **options), len(browser.loaded)

    return with_a_browser if "playwright" in request.param else with_a_server


@pytest.fixture
def waits(monkeypatch):
    """Those before each new attempt, that here does not wait."""
    seconds = []
    monkeypatch.setattr(_retry, "_apply_jitter", lambda delay, jitter: seconds.append(delay) or 0)
    return seconds


async def test_when_nobody_says(ask, waits):
    response, times = await ask([500, DROP, 429, 408, 503, 429, 200], max_attempt=7)
    assert (response.status_code, times) == (200, 7)
    assert waits == [2, 4, 8, 10, 10, 10]


async def test_what_the_server_asks(ask, waits):
    """With any status that is repeated. An attempt without an answer has the wait
    of its place."""
    await ask([429, 503, DROP, 500, 403, 200], "3", max_attempt=6, retry_status_codes=[403])
    assert waits == [3, 3, 8, 3, 3]


async def test_a_date_the_server_asks_for(ask, waits):
    await ask([503, 200], formatdate(time.time() + 60, usegmt=True))
    assert 30 < waits[0] <= 60


async def test_what_the_caller_says(ask, waits):
    """That. After a 429 it doubles with each attempt made, up to 120 s: the site is
    limiting who asks."""
    await ask([429, 429, 500, DROP, 429, 200], max_attempt=6, exception_sleep=20)
    assert waits == [20, 40, 20, 20, 120]


@pytest.mark.parametrize("retry_after, expected", [("3", [5, 10, 5]), ("7", [7, 10, 7]), ("300", [300] * 3)])
async def test_the_caller_and_the_server(ask, waits, retry_after, expected):
    """The longer."""
    await ask([429, 429, 503, 200], retry_after, max_attempt=4, exception_sleep=5, total_timeout=None)
    assert waits == expected


async def test_a_429_for_ever(server, waits):
    """2 to the number of the attempt was too large for a float."""
    server.answers = [429]
    response = await make_request(
        server.url, force_response=True, max_attempt=1100, exception_sleep=0.5, total_timeout=None)
    assert response.status_code == 429 and waits[:10] == [0.5, 1, 2, 4, 8, 16, 32, 64, 120, 120]
    assert waits[-1] == 120 and len(waits) == 1099


async def test_a_wait_that_does_not_fit_in_the_call(ask):
    """The call ends at once, with the answer it has."""
    began = time.monotonic()
    response, times = await ask([503, 503, 200], "60", exception_sleep=0, total_timeout=30)
    assert (response.status_code, times) == (503, 1)
    assert time.monotonic() - began < 10


@pytest.mark.parametrize("value, wait", [
    ("0.5", 0.5), (" 7 ", 7),
    # As if there was none.
    ("", 2), ("0", 2), ("-5", 2), ("soon", 2), ("nan", 2), ("inf", 2), ("5, 5", 2), ("9" * 400, 2),
    ("Wed, 21 Oct 2015 07:28:00 GMT", 2), ("Wed, 41 Oct 2065 07:28:00 GMT", 2), ("Wed, 21 Oct 99999 07:28:00 GMT", 2),
    ("Wed, 21 Oct 2065 07:28:00 +99999999999999999999", 2), ("0, 0 Jan 0 0:0", 2),
])
async def test_the_values_of_the_header(server, waits, value, wait):
    server.reply = lambda _: ([429, 200][len(server.requests) - 1], [f"Retry-After: {value}"], b"{}")
    assert (await make_request(server.url)).status_code == 200
    assert waits == [wait]


@pytest.mark.parametrize("form", [
    "%a, %d %b %Y %H:%M:%S GMT", "%A, %d-%b-%y %H:%M:%S GMT", "%a %b %d %H:%M:%S %Y",  # the last two are old
])
async def test_the_dates_of_the_header(server, waits, form):
    date = time.strftime(form, time.gmtime(time.time() + 60))
    server.reply = lambda _: ([429, 200][len(server.requests) - 1], [f"Retry-After: {date}"], b"{}")
    assert (await make_request(server.url)).status_code == 200
    assert 30 < waits[0] <= 60


@pytest.mark.parametrize("client", [make_request, make_request_cffi])
@pytest.mark.parametrize("ahead", [3600, -3600, 0])
async def test_a_server_with_another_clock(server, waits, client, ahead):
    """The date is of its clock, and so is the one in `Date`."""
    now = time.time() + ahead
    lines = [f"Retry-After: {formatdate(now + 5, usegmt=True)}", f"Date: {formatdate(now, usegmt=True)}"]
    server.reply = lambda _: ([429, 200][len(server.requests) - 1], lines, b"{}")
    assert (await client(server.url)).status_code == 200
    assert waits == [5]


@pytest.mark.parametrize("client", [make_request, make_request_cffi])
@pytest.mark.parametrize("age, expected", [
    ("240", 60), ("0", 300), ("", 300), ("-240", 300), ("4 minutes", 300), ("nan", 300),
    pytest.param("9" * 5000, 2, id="too large"),
])
async def test_an_answer_that_a_cache_has_kept(server, waits, client, age, expected):
    """Its `Date` is of 240 s ago, and it says so in `Age`. Without a valid one it
    counts as an answer of now. An `Age` with no end leaves a date that is past."""
    sent = time.time() - 240
    lines = [f"Retry-After: {formatdate(sent + 300, usegmt=True)}", f"Date: {formatdate(sent, usegmt=True)}", f"Age: {age}"]
    server.reply = lambda _: ([503, 200][len(server.requests) - 1], lines, b"{}")
    assert (await client(server.url, total_timeout=None)).status_code == 200
    assert waits == [expected]


@pytest.mark.parametrize("date", ["", "now", "0", "Wed, 41 Oct 2065 07:28:00 GMT"])
async def test_a_server_with_a_clock_that_is_not_valid(server, waits, date):
    lines = [f"Retry-After: {formatdate(time.time() + 60, usegmt=True)}", f"Date: {date}"]
    server.reply = lambda _: ([429, 200][len(server.requests) - 1], lines, b"{}")
    assert (await make_request(server.url)).status_code == 200
    assert 30 < waits[0] <= 60


@pytest.mark.parametrize("header", ["Retry-After", "Date"])
async def test_a_date_too_large_for_python(server, waits, monkeypatch, header):
    """Python 3.14.0 lets this error out; 3.14.7 makes it a `ValueError`."""
    large, parse = "Wed, 21 Oct 99999999999999999999 07:28:00 GMT", _retry.parsedate_to_datetime

    def old(value):
        if value == large:
            raise OverflowError("Python int too large to convert to C int")
        return parse(value)

    monkeypatch.setattr(_retry, "parsedate_to_datetime", old)
    dates = {"Retry-After": formatdate(time.time() + 60, usegmt=True), "Date": formatdate(usegmt=True), header: large}
    server.reply = lambda _: ([429, 200][len(server.requests) - 1], [f"{k}: {v}" for k, v in dates.items()], b"{}")
    assert (await make_request(server.url)).status_code == 200
    assert waits == [2] if header == "Retry-After" else 30 < waits[0] <= 60


@pytest.mark.parametrize("retry_after, expected", [((), [2, 4]), (["Retry-After: 7"], [7, 7])])
async def test_download_icon(server, waits, retry_after, expected):
    """It has no parameter for the waits, and the guide says which they are."""
    from esuls import download_icon

    server.reply = lambda _: (429, retry_after, b"")
    assert await download_icon(server.url + "icon.png") is None
    assert waits == expected


async def test_the_wait_is_not_shorter_than_asked(server):
    """For real: the jitter only adds to it."""
    server.reply = lambda _: ([429, 200][len(server.requests) - 1], ["Retry-After: 1"], b"{}")
    began = time.monotonic()
    assert (await make_request(server.url, exception_sleep=0)).status_code == 200
    assert 1 <= time.monotonic() - began < 5
