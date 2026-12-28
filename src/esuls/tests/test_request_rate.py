"""
`rate_limit`: how far from each other the requests to a site go, for every client.

What the server sees has the times of a real clock, and no test wants them to be short:
if the limit holds, the request number k arrives k distances after the start or later, on
any machine. The rest goes by a clock that jumps to the next thing to do, and is exact.
"""
import asyncio
import random
import time
from collections import Counter
from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace

import pytest

from esuls.request_cli import (
    AsyncRequest, Client, ClientClosedError, Response, Retry, TotalTimeoutError, close_shared_client, make_request,
    make_request_cffi, make_request_playwright,
)
from esuls.request_cli._retry import _with_retry
from esuls.request_cli._state import _Owner, _req_loop_state
from esuls.tests._server import DROP, Http2Server, Server, Tunnel, _own_certificate

KINDS = ["make_request", "AsyncRequest", "Client httpx", "make_request_cffi", "Client cffi",
         "make_request_playwright", "Client playwright"]


@asynccontextmanager
async def client_of(kind, attempts=1, **options):
    """What asks a URL, once if not told otherwise, and with no pause between the attempts."""
    name, _, of = kind.partition(" ")
    page = {"wait_seconds": 0} if "playwright" in kind else {}
    if name == "Client":
        async with Client(of, retry=Retry(attempts=attempts, exception_sleep=0), **options) as client:
            yield partial(client.get, **page)
        return
    again = {"max_attempt": attempts, "exception_sleep": 0}
    if name == "AsyncRequest":
        async with AsyncRequest(**options) as client:
            yield partial(client.request, **again)
    else:
        yield partial({"make_request": make_request, "make_request_cffi": make_request_cffi,
                       "make_request_playwright": make_request_playwright}[name], **again, **page, **options)


@pytest.fixture
def arrived(server):
    """When each request came to the server, that answers with the statuses in `server.answers`."""
    times = []

    def reply(_):
        times.append(asyncio.get_running_loop().time())
        return server.answers[min(len(times), len(server.answers)) - 1], [], b"{}"

    server.reply = reply
    return times


def one_every(seconds, times, began):
    return [at for k, at in enumerate(sorted(times)) if at < began + k * seconds] == []


@pytest.mark.parametrize("kind", KINDS)
async def test_calls_at_once(server, arrived, browser, kind):
    url = server.url
    if "playwright" in kind:
        url, browser.answers = "https://example.com", [200] * 20
        browser.loaded = SimpleNamespace(append=lambda _: arrived.append(asyncio.get_running_loop().time()))
    began = asyncio.get_running_loop().time()
    async with client_of(kind, rate_limit=50) as ask:
        answers = await asyncio.gather(*[ask(url) for _ in range(20)])
    assert [answer.status_code for answer in answers] == [200] * 20 == [200] * len(arrived)
    assert one_every(1 / 50, arrived, began)


@pytest.mark.parametrize("kind", ["make_request", "AsyncRequest", "Client httpx", "make_request_cffi", "Client cffi"])
async def test_each_attempt_counts(server, arrived, kind):
    server.answers = [500]
    began = asyncio.get_running_loop().time()
    async with client_of(kind, attempts=3, rate_limit=50) as ask:
        await asyncio.gather(*[ask(server.url) for _ in range(5)])
    assert len(arrived) == 15 and one_every(1 / 50, arrived, began)


@pytest.mark.parametrize("kind", ["Client httpx", "Client cffi"])
async def test_a_redirect_is_part_of_its_attempt(server, kind):
    server.reply = lambda request: (302, ["Location: /page"], b"") if request.target == "/" else (200, [], b"{}")
    async with client_of(kind, rate_limit=0.01, total_timeout=30) as ask:
        assert (await ask(server.url)).status_code == 200
    assert [request.target for request in server.requests] == ["/", "/page"]


async def test_the_functions_and_the_proxies_share_the_turns(server, arrived):
    """And who does not pass the option has none."""
    async with asyncio.timeout(30):
        assert (await make_request(server.url, rate_limit=0.01)).status_code == 200
        for call in (partial(make_request, proxy=server.url), make_request_cffi):
            assert await call(server.url, rate_limit=0.01, total_timeout=5) is None
        assert (await make_request(server.url)).status_code == 200
        async with AsyncRequest(rate_limit=0.01) as client:
            assert (await client.request(server.url, proxy=server.url)).status_code == 200
            assert await client.request(server.url, total_timeout=5) is None
    assert len(arrived) == 3


@pytest.mark.parametrize("other", ["another port", "another name"])
async def test_another_site_does_not_wait(server, arrived, other):
    url = await server.listen() if other == "another port" else server.url.replace("127.0.0.1", "localhost")
    async with client_of("Client httpx", rate_limit=0.01) as ask, asyncio.timeout(30):
        await ask(server.url)
        waiting = asyncio.create_task(ask(server.url + "page"))
        assert (await ask(url)).status_code == 200
        assert not waiting.done() and len(arrived) == 2
        waiting.cancel()


@pytest.mark.parametrize("kind", KINDS)
async def test_a_turn_that_does_not_fit_in_total_timeout(server, arrived, browser, kind):
    """The call ends without waiting for it; the 30 s are for a slow machine, and the turn is after 100."""
    url, browser.answers = "https://example.com" if "playwright" in kind else server.url, [200]
    async with client_of(kind, rate_limit=0.01, total_timeout=90) if kind != "AsyncRequest" else client_of(
            kind, rate_limit=0.01) as ask, asyncio.timeout(30):
        assert (await ask(url)).status_code == 200
        if "Client" in kind:
            with pytest.raises(TotalTimeoutError, match="total_timeout=90s would be over .* in 100s.*rate_limit=0.01"):
                await ask(url)
        else:
            assert await ask(url, total_timeout=90) is None
    assert len(arrived) + len(browser.loaded) == 1


@pytest.mark.parametrize("value, error", [
    (0, ValueError), (-1, ValueError), (float("nan"), ValueError), (float("inf"), ValueError),
    (5e-324, ValueError), pytest.param(10 ** 400, ValueError, id="10 ** 400"),
    (True, TypeError), ("5", TypeError), ([5], TypeError),
])
@pytest.mark.parametrize("kind", KINDS)
async def test_the_values_refused(server, browser, kind, value, error):
    with pytest.raises(error, match="rate_limit"):
        async with client_of(kind, rate_limit=value) as ask:
            assert not kind.startswith(("Client", "AsyncRequest")), "the constructor takes it"
            await ask(server.url)
    assert not server.seen and not browser.loaded


async def test_a_request_of_a_client_does_not_take_it(server):
    async with Client(rate_limit=50) as client:
        with pytest.raises(TypeError, match="rate_limit: for the constructor"):
            await client.get(server.url, rate_limit=5)
    assert not server.seen


async def test_closing_for_good_ends_those_that_wait(server):
    client = Client(rate_limit=0.01)
    async with asyncio.timeout(30):
        await client.get(server.url)
        waiting = [asyncio.create_task(client.get(server.url)) for _ in range(3)]
        await asyncio.sleep(0.05)
        await client.close()
        ends = await asyncio.gather(*waiting, return_exceptions=True)
    assert [type(end) for end in ends] == [ClientClosedError] * 3 and len(server.seen) == 1


async def test_the_other_closings_do_not(server, arrived):
    """Nor do they take an attempt, or forget the last request."""
    began = asyncio.get_running_loop().time()
    await make_request(server.url, rate_limit=5)
    waiting = asyncio.create_task(make_request(server.url, rate_limit=5, max_attempt=1))
    await asyncio.sleep(0)
    await close_shared_client()
    assert (await waiting).status_code == 200
    await close_shared_client()
    assert (await make_request(server.url, rate_limit=5)).status_code == 200
    assert one_every(1 / 5, arrived, began)


# ─── The attempts in progress ─────────────────────────────────────────────

AT_ONCE = {"make_request": 20, "AsyncRequest": 20, "Client httpx": 20, "make_request_cffi": 10, "Client cffi": 10}


class Site:
    """Of the requests to `server`, when each one came, and when each was answered: after `seconds`,
    and not before the site is `free`."""

    def __init__(self, server, seconds=0.0):
        self.came, self.answered, self.seconds, self.free = [], [], seconds, asyncio.Event()
        self.clock = asyncio.get_running_loop().time
        server.hold, server.reply = self, self.reply

    async def wait(self):
        self.came.append(self.clock())
        await asyncio.sleep(self.seconds)
        await self.free.wait()

    def reply(self, _):
        self.answered.append(self.clock())
        return 200, [], b"{}"

    def kept_waiting(self, places, seconds):
        """Whether the site never had more than `places` requests, and each time it gave an answer while it
        had them all, as no other could be on its way, the next ones came by their turns, from then on."""
        there = [sum(came <= at for came in self.came) - i for i, at in enumerate(self.answered)]
        return max(there) <= places and all(
            one_every(seconds, [came for came in self.came if came > at], at)
            for at, many in zip(self.answered, there) if many == places)


@pytest.mark.parametrize("kind, tls", [*[(kind, False) for kind in AT_ONCE], ("Client httpx", True)])
async def test_nothing_piles_up_behind_a_site_that_hangs(server, kind, tls):
    """When it answers again it has what was sent before, and then the others by their turns: in the
    second in which it hangs those of 100 more come."""
    async with asyncio.timeout(60), client_of(kind, rate_limit=100, **{"verify_ssl": False} if tls else {}) as ask:
        site, other = Site(server), Http2Server()
        url = server.url
        if tls:
            url, site = await other.listen(tls=True), Site(other)
        calls = [asyncio.create_task(ask(url)) for _ in range(150)]
        while len(site.came) < AT_ONCE[kind]:
            await asyncio.sleep(0.01)
        await asyncio.sleep(1)
        assert len(site.came) == AT_ONCE[kind]
        site.free.set()
        answers = await asyncio.gather(*calls)
        other.close()
    assert [answer.status_code for answer in answers] == [200] * 150 == [200] * len(site.came)
    assert site.kept_waiting(AT_ONCE[kind], 1 / 100)


async def test_no_more_than_20_pages_at_once(browser):
    """They never load."""
    async with client_of("Client playwright", rate_limit=1000) as ask:
        calls = [asyncio.create_task(ask("https://example.com")) for _ in range(40)]
        while len(browser.loaded) < 20:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.3)
        assert len(browser.loaded) == 20
        for call in calls:
            call.cancel()
        await asyncio.wait(calls)


async def test_a_site_slower_than_the_rate(server):
    """20 at a time, for the whole of a long queue. Some answers come at once, as those of a site
    that refuses: what waited behind the connections went with them, all together."""
    site = Site(server, 0.5)
    site.free.set()

    async def wait():
        site.came.append(site.clock())
        await asyncio.sleep(0 if len(site.came) > 20 and len(site.came) % 3 else site.seconds)

    site.wait = wait
    async with asyncio.timeout(60), client_of("Client httpx", rate_limit=200) as ask:
        answers = await asyncio.gather(*[ask(server.url) for _ in range(400)])
    assert [answer.status_code for answer in answers] == [200] * 400
    assert site.kept_waiting(20, 1 / 200)


@pytest.mark.parametrize("kind", ["Client httpx", "Client cffi"])
@pytest.mark.parametrize("failure", ["lost connection", "status", "body too large", "timeout", "total_timeout",
                                     "cancelled"])
async def test_a_failed_attempt_gives_its_place_back(server, kind, failure):
    """Of 30 that fail, more than the places; the next one goes."""
    server.answers = {"lost connection": [DROP], "status": [500]}.get(failure, [200])
    options = {"body too large": {"max_body_bytes": 1}, "timeout": {"timeout_request": 0.05},
               "total_timeout": {"total_timeout": 0.05}}.get(failure, {})
    if failure in ("timeout", "total_timeout", "cancelled"):
        server.hold = asyncio.Event()

    async with asyncio.timeout(60), client_of(kind, rate_limit=1000) as ask:
        async def fail():
            call = asyncio.create_task(ask(server.url, **options))
            if failure == "cancelled":
                seen = len(server.seen)
                while len(server.seen) == seen:
                    await asyncio.sleep(0.001)
                call.cancel()
            [end] = await asyncio.gather(call, return_exceptions=True)
            assert isinstance(end, BaseException) or end.status_code == 500

        for _ in range(30):
            await fail()
        server.answers, server.hold = [200], None
        assert (await ask(server.url)).status_code == 200


# ─── The connections ──────────────────────────────────────────────────────


class SlowToConnect(Server):
    """An https site of HTTP/1.1. Of each request, when it came and the first moment in which it could be
    sent: as the TLS of its connection began, or as the answer before it was given there. A connection
    ends with an answer if `closes` says so, from how many requests have come; or without one if `drops`
    does, from how many it has answered."""

    async def listen(self, tls=True):
        self.clock, self.free, self.could, self.came = asyncio.get_running_loop().time, {}, [], []
        self.hold, self.reply, self.answered = self, self.answer, Counter()
        self.closes = self.drops = lambda _: False

        async def connected(reader, writer):
            await asyncio.sleep(0.1 + 0.05 * (len(self.free) % 4))
            self.free[asyncio.current_task()] = self.clock()
            await writer.start_tls(_own_certificate(self.protocol))
            await self._handle(reader, writer)

        self._listeners.append(await asyncio.start_server(connected, "127.0.0.1", 0, backlog=1024))
        return f"https://127.0.0.1:{self._listeners[-1].sockets[0].getsockname()[1]}/"

    async def wait(self):
        self.came.append(self.clock())
        self.could.append(self.free[asyncio.current_task()])

    def answer(self, _):
        connection = asyncio.current_task()
        if self.drops(self.answered[connection]):
            return DROP, [], b""
        self.free[connection] = self.clock()
        self.answered[connection] += 1
        return 200, ["Connection: close"] if self.closes(len(self.came)) else [], b"{}"

    def one_every(self, seconds):
        """Not a pair of requests less than their distance from each other, for what the server can tell."""
        return all(one_every(seconds, self.came[i:], could) for i, could in enumerate(sorted(self.could)))


@pytest.mark.parametrize("kind, options, when", [
    ("make_request", {}, "the first connection"), ("AsyncRequest", {}, "the first connection"),
    ("Client httpx", {}, "the first connection"), ("Client httpx", {}, "connections made again"),
    ("Client httpx", {"http2": False}, "connections made again"),
    ("Client httpx", {"http2": False}, "a request sent again"),
])
async def test_those_that_waited_for_a_connection_do_not_arrive_together(kind, options, when):
    """httpcore2 gives a connection that is being made to many requests, as it could be of HTTP/2. And not
    all the connections take the same time."""
    site = SlowToConnect()
    url = await site.listen()
    if when == "connections made again":
        site.closes = lambda came: came // 20 % 2
    elif when == "a request sent again":
        site.drops = lambda answered: answered == 1 and len(site.came) <= 60
    try:
        async with asyncio.timeout(60), client_of(
                kind, attempts=61, rate_limit=50, verify_ssl=False, **options) as ask:
            answers = await asyncio.gather(*[ask(url) for _ in range(80)])
        assert [answer.status_code for answer in answers] == [200] * 80
        assert site.accepted > (1 if when == "the first connection" else 20)
        assert len(site.came) > 80 or when != "a request sent again"
        assert site.one_every(1 / 50)
    finally:
        site.close()


async def test_the_way_to_a_site_through_a_proxy_is_not_a_request():
    site = Server()
    tunnel = Tunnel(int((await site.listen(tls=True)).split(":")[-1][:-1]))
    async with asyncio.timeout(30), client_of(
            "Client httpx", rate_limit=0.01, verify_ssl=False, proxy=await tunnel.listen()) as ask:
        assert (await ask("https://site.test/")).status_code == 200
    assert tunnel.accepted == len(site.seen) == 1
    tunnel.close()
    site.close()


# ─── Event loops ──────────────────────────────────────────────────────────


async def test_each_event_loop_has_its_turns(server, arrived):
    """In threads at once, and one after the other in the same one, where the first leaves
    calls that wait: the loop cancels them."""
    async def program():
        assert (await make_request(server.url, rate_limit=0.01)).status_code == 200
        waiting = [asyncio.create_task(make_request(server.url, rate_limit=0.01)) for _ in range(3)]
        await asyncio.sleep(0.05)
        assert not any(call.done() for call in waiting)
        await close_shared_client()

    def twice():
        asyncio.run(program())
        asyncio.run(program())

    async with asyncio.timeout(30):
        await asyncio.gather(*[asyncio.to_thread(twice) for _ in range(3)])
    assert len(arrived) == 6


# ─── The turns, by a clock that jumps ─────────────────────────────────────


@pytest.fixture
async def clock(monkeypatch):
    """The time of the event loop. When there is nothing to do it jumps to the next thing, and `late`
    seconds more, as on a slow machine. Not with a socket, whose data can come after a jump."""
    loop, now = asyncio.get_running_loop(), SimpleNamespace(seconds=1000.0, late=0.0)
    select = loop._selector.select

    def jump(timeout):
        assert timeout is not None, "everybody waits, and nobody is going to wake them"
        if timeout:
            now.seconds += timeout + now.late
        return select(timeout and 0)

    monkeypatch.setattr(loop._selector, "select", jump)
    monkeypatch.setattr(loop, "time", lambda: now.seconds)
    return now


@pytest.fixture
def sent(clock):
    """The seconds at which the requests went, and the name each call had."""
    return []


@pytest.fixture
def ask(clock, sent):
    """A call that sends to nobody, and fails with a 503 the times that `fails` says."""
    owner = _Owner()

    async def call(rate_limit, name="", site="http://site.test/", total_timeout=None, fails=0, lasts=0, at_once=20,
                   connects=None):
        async def send():
            nonlocal fails
            if connects is not None:  # in so many seconds, and only then it is written
                await asyncio.sleep(connects)
                connected = clock.seconds
                await owner.turns.write("http://site.test:80", 1 / rate_limit)
                call.held.append(clock.seconds - connected)
            sent.append((round(clock.seconds - 1000, 6), name))
            await asyncio.sleep(lasts)
            fails -= 1
            return Response(503 if fails >= 0 else 200, {}, b"", "")

        return await _with_retry(
            owner, send, method="GET", url=site, errors=(OSError,), is_permanent=lambda _: False,
            retry=Retry(exception_sleep=0), total_timeout=total_timeout, rate_limit=rate_limit,
            at_once=at_once)

    call.owner, call.held = owner, []  # how long each one waited with its connection
    return call


async def test_the_requests_are_evenly_spaced(ask, sent):
    """First come, first served; an attempt that is repeated comes last."""
    await asyncio.gather(ask(50, "a", fails=1), ask(50, "b"), ask(50, "c"))
    assert sent == [(0, "a"), (0.02, "b"), (0.04, "c"), (0.06, "a")]


async def test_the_time_without_requests_gives_no_credit(ask, sent):
    await ask(50)
    await asyncio.sleep(10)
    await asyncio.gather(*[ask(50) for _ in range(3)])
    assert [at for at, _ in sent] == [0, 10, 10.02, 10.04]


async def test_a_slow_machine_only_makes_them_rarer(ask, sent, clock):
    clock.late = 0.015
    await asyncio.gather(*[ask(50) for _ in range(100)])
    times = [at for at, _ in sent]
    assert min(after - before for before, after in zip(times, times[1:])) >= 0.02


async def test_each_call_has_its_distance_from_the_one_before(ask, sent):
    await asyncio.gather(ask(10, "a"), ask(1, "b"), ask(10, "c"), ask(0.2, "d"), ask(None, "free"))
    assert sorted(sent) == [(0, "a"), (0, "free"), (1, "b"), (1.1, "c"), (6.1, "d")]


async def test_those_that_do_not_fit_in_total_timeout_end_at_once(ask, sent, clock):
    """At 2 per second, 600 in 300 s."""
    ended = []

    async def one():
        try:
            await ask(2, total_timeout=300)
        except TotalTimeoutError:
            ended.append(clock.seconds)

    await asyncio.gather(*[one() for _ in range(1000)])
    assert len(sent) == 600 and ended == [1000] * 400


async def test_total_timeout_is_the_limit_also_if_the_turns_are_late(ask, sent, clock):
    clock.late = 0.1
    calls = [asyncio.create_task(ask(1, total_timeout=10)) for _ in range(10)]
    ends = await asyncio.gather(*calls, return_exceptions=True)
    assert [type(end) for end in ends] == [Response] * 10 and len(sent) == 10
    clock.late = 0.5
    calls = [asyncio.create_task(ask(1, total_timeout=10, site="http://other.test/")) for _ in range(10)]
    ends = await asyncio.gather(*calls, return_exceptions=True)
    lost = [end for end in ends if isinstance(end, TotalTimeoutError)]
    assert lost and "total_timeout=10s is over" in str(lost[0]) and len(sent) == 20 - len(lost)


async def test_a_response_there_was_is_returned_if_the_next_turn_does_not_fit(ask, sent):
    response = await ask(0.1, total_timeout=5, fails=1)
    assert response.status_code == 503 and len(sent) == 1


async def test_a_site_is_one_however_it_is_written(ask, sent):
    for site in ("http://site.test", "http://SITE.test:80/page", "http://alice:secret@site.test/?a=1"):
        await ask(1, site=site)
    await ask(1, site="https://site.test")
    assert [at for at, _ in sent] == [0, 1, 2, 2]
    assert set(ask.owner.turns.sites) == {"http://site.test:80", "https://site.test:443"}


async def test_those_connected_together_are_written_at_their_distance(ask, sent):
    await asyncio.gather(*[ask(10, connects=1 - n / 10) for n in range(10)])
    assert [at for at, _ in sent] == pytest.approx([1 + n / 10 for n in range(10)])


async def test_a_site_that_closes_every_connection_gets_the_rate_asked(ask, sent):
    """13 requests connect while one is written."""
    await asyncio.gather(*[ask(45, connects=0.3) for _ in range(200)])
    assert sent[-1][0] == pytest.approx(0.3 + 199 / 45, abs=0.001)


@pytest.mark.parametrize("connects", [(0.35, 0, 0.35, 0), (3, 0, 0, 0), (3, 3, 0, 0)])
async def test_a_request_does_not_wait_with_its_connection(ask, sent, connects):
    """More than 0.1 s, as the site could close it, but for those that had their turn while others were
    connecting. All of them go."""
    await asyncio.gather(*[ask(1, connects=connects[n] if n < 4 else 0) for n in range(12)])
    times = [at for at, _ in sent]
    assert len(times) == 12 and min(after - before for before, after in zip(times, times[1:])) >= 0.99999
    assert max(ask.held[5:]) <= 0.10001 and times[-1] <= 12 + max(connects)


async def test_a_long_distance_does_not_stop_those_after_it(ask, sent):
    """The one that asked it is written after another, that came later and was connected before."""
    await ask(1, "first", connects=0)
    await asyncio.gather(ask(0.01, "slow", connects=2.5), *[ask(1, "fast", connects=0) for _ in range(5)])
    assert [(round(at), name) for at, name in sent] == [
        (0, "first"), (101, "fast"), (102, "fast"), (103, "slow"), (104, "fast"), (105, "fast"), (106, "fast")]


async def test_a_place_and_then_a_turn(ask, sent):
    """With 2 places: who waits for one goes as it is given back, if the distance has passed. A call
    that is repeated gives it back before its pause."""
    await asyncio.gather(
        ask(1, "a", lasts=5, fails=1, at_once=2), ask(1, "b", lasts=1.5, at_once=2), ask(1, "c", lasts=9, at_once=2),
        ask(1, "d", at_once=2), ask(1, "e", at_once=2))
    assert sent == [(0, "a"), (1, "b"), (2.5, "c"), (5, "d"), (6, "e"), (7, "a")]


async def test_a_site_that_answers_in_a_second_gets_20_per_second(ask, sent):
    """Also if more are asked. The turns stay at their distance."""
    await asyncio.gather(*[ask(45, lasts=1) for _ in range(400)])
    times = [at for at, _ in sent]
    assert len(times) == 400 and all(later - before >= 0.99999 for before, later in zip(times, times[20:]))
    assert all(later - before >= 0.02222 for before, later in zip(times, times[1:]))
    assert times[-1] == pytest.approx(19 + 19 / 45, abs=0.001)


async def test_total_timeout_counts_the_wait_for_a_place(ask, sent, clock):
    calls = [asyncio.create_task(ask(100, lasts=50)) for _ in range(20)]
    await asyncio.sleep(1)
    with pytest.raises(TotalTimeoutError, match="total_timeout=10s is over.*rate_limit=100"):
        await ask(100, total_timeout=10)
    assert clock.seconds == 1011 and len(sent) == 20
    await asyncio.wait(calls)


@pytest.mark.parametrize("who", ["has the place and waits for the turn", "waits for a place", "is in progress"])
async def test_a_cancelled_call_leaves_no_place_taken(ask, sent, who):
    """With 1 place. The one after it goes when it would have gone without it."""
    first = asyncio.create_task(ask(1, "first", lasts=0 if "turn" in who else 5, at_once=1))
    await asyncio.sleep(0)
    calls = [asyncio.create_task(ask(1, name, at_once=1)) for name in ("cancelled", "next")]
    await asyncio.sleep(0.5)
    (first if who == "is in progress" else calls[0]).cancel()
    await asyncio.wait([first, *calls])
    assert [name for _, name in sent] == ["first", *["cancelled"] * (who == "is in progress"), "next"]
    assert sent[1][0] == (5 if who == "waits for a place" else 1)


@pytest.mark.parametrize("order", ["first to last", "last to first", "at random"])
async def test_the_calls_cancelled_leave_no_empty_place(ask, sent, order):
    await ask(1)
    calls = [asyncio.create_task(ask(1, "cancelled")) for _ in range(1000)]
    last = asyncio.create_task(ask(1, "last"))
    await asyncio.sleep(0.5)
    {"first to last": lambda calls: None, "last to first": list.reverse,
     "at random": random.Random(1).shuffle}[order](calls)
    for call in calls:
        call.cancel()
    # Their places are free at once: with them this one would not fit in 5 s.
    await ask(1, "new", total_timeout=5)
    await last
    assert sent == [(0, ""), (1, "last"), (2, "new")]


async def test_a_call_cancelled_as_its_turn_comes_does_not_take_it(ask, sent, clock):
    """At any step of the event loop."""
    for steps in range(8):
        sent.clear()
        site, began = f"http://site{steps}.test/", clock.seconds - 1000
        await ask(1, site=site)
        leaves, stays = [asyncio.create_task(ask(1, name, site=site)) for name in ("leaves", "stays")]
        await asyncio.sleep(1 - 1e-9)
        for _ in range(steps):
            await asyncio.sleep(0)
        leaves.cancel()
        await stays
        went = [at - began for at, name in sent if name != "leaves"]
        assert went == pytest.approx([0, 1 if len(sent) == 2 else 2], abs=1e-5), steps


async def test_those_out_of_time_leave_no_empty_place(ask, sent):
    async def impatient():
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.5):
                await ask(1, "impatient")

    await ask(1)
    await asyncio.gather(*[impatient() for _ in range(100)], ask(1, "patient"))
    assert sent == [(0, ""), (1, "patient")]


async def test_a_site_nobody_asks_is_forgotten(ask, sent):
    """A minute after its last request, or later if a call to it has asked for a longer distance. Each
    request to any site looks at two of them, and those in use since before do not stop it."""
    sites = ask.owner.turns.sites
    await ask(1e-9, site="http://long0.test:80")
    used = {f"http://long{i}.test:80" for i in range(3)}
    long = [asyncio.create_task(ask(50, site=site, lasts=1000)) for site in used]
    await asyncio.sleep(1)
    await asyncio.gather(*[ask(50, site=f"http://site{i}.test/") for i in range(100)])
    await asyncio.sleep(50)
    for _ in range(100):
        await ask(50)
    assert len(sites) == 104
    await asyncio.sleep(10)
    for _ in range(100):
        await ask(50)
    assert set(sites) == {*used, "http://site.test:80"}
    await ask(0.01)
    await asyncio.sleep(90)
    for _ in range(10):
        await ask(50, site="http://other.test/")
    assert len(sites) == 5
    await asyncio.wait(long)


async def test_the_last_request_is_not_forgotten(ask, sent):
    """Also if who made it asked for less, and others have been asked in the meantime."""
    await ask(50)
    await asyncio.sleep(5)
    await ask(50, site="http://other.test/")
    await ask(0.1)
    assert [at for at, _ in sent] == [0, 5, 10]


async def test_without_the_option_nothing_is_kept(server):
    await make_request(server.url)
    assert not _req_loop_state().turns.sites


async def test_the_work_for_a_call_does_not_grow_with_those_that_wait(ask, sent):
    """Of 10,000 that wait, half are cancelled, at random. The time is of the CPU, the best of
    three: ten times the calls take ten times as much, or a hundred if each one looks at the others."""
    async def work(calls):
        waiting = [asyncio.create_task(ask(1)) for _ in range(calls)]
        await asyncio.sleep(0.5)
        for call in random.Random(1).sample(waiting, calls // 2):
            call.cancel()
        await asyncio.wait(waiting)

    async def least(calls):
        times = []
        for _ in range(3):
            began = time.thread_time()
            await work(calls)
            times.append(time.thread_time() - began)
        return min(times)

    few, many = await least(1000), await least(10_000)
    assert len(sent) >= 3 * 5500
    assert many < 40 * few
