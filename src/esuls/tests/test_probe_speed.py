"""What a run of the probe costs, counted on a local server: connections, requests."""
import asyncio
import gzip
import threading
import time
import tracemalloc
import zlib
from compression import zstd
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from esuls.probe import ProbeOptions, check_auth, check_exposed, run_full_probe
from esuls.probe._http import Session


@contextmanager
def serving(handle, connected: set | None = None):
    """A keep-alive server that runs `handle(request)` for every method and
    yields its URL and the list of (connection, path, headers) received."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def setup(self):
            super().setup()
            if connected is not None:
                connected.add(self.client_address[1])

        def finish(self):
            if connected is not None:
                connected.discard(self.client_address[1])
            super().finish()

        def _any(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.client_address[1], self.path, dict(self.headers)))
            handle(self)

        do_GET = do_POST = do_OPTIONS = do_TRACE = _any

        def handle_one_request(self):
            try:
                super().handle_one_request()
            except ConnectionError:
                self.close_connection = True

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", seen
    finally:
        srv.shutdown()
        srv.server_close()


def reply(h, code, body=b"", extra=()):
    h.send_response(code)
    for k, v in extra:
        h.send_header(k, v)
    h.send_header("Content-Length", str(len(body)))
    h.end_headers()
    h.wfile.write(body)


def not_found(h):
    reply(h, 404, b"not found")


# ── one client for the checks of a full run ───────────────────────────────

LIGHT = ("headers", "exposed", "cors", "methods", "paths")


async def test_full_reuses_connections_between_checks():
    with serving(not_found) as (url, seen):
        rep = await run_full_probe(url, ProbeOptions(concurrency=4), checks=LIGHT,
                                   wordlist=["a", "b", "c", "d", "e", "f"])
    assert rep.errors == []
    assert len(seen) > 60
    assert len({conn for conn, _, _ in seen}) <= 4


async def test_full_does_not_carry_cookies_to_the_next_check():
    def handle(h):
        reply(h, 404, b"not found", [("Set-Cookie", "sid=1; Path=/")])

    with serving(handle) as (url, seen):
        await run_full_probe(url, checks=("headers", "cors"))
    # cors is the second check: its first request has a jar with nothing in it.
    first_cors = next(headers for _, _, headers in seen if "Origin" in headers)
    assert "Cookie" not in first_cors


async def test_full_ratelimit_and_auth_open_their_own_connections():
    """A warm connection could change what a limiter on new connections does."""
    with serving(not_found) as (url, seen):
        await run_full_probe(url, checks=("headers", "cors", "ratelimit", "methods", "auth"),
                             ratelimit_requests=5, auth_max_attempts=3)
    by_check = {}                               # one simulated client IP per check
    for conn, _, headers in seen:
        by_check.setdefault(headers["X-Forwarded-For"], set()).add(conn)
    headers_, cors, ratelimit, methods, auth = by_check.values()
    assert headers_ & cors
    assert not ratelimit & (headers_ | cors | methods)
    assert not auth & (headers_ | cors | ratelimit | methods)


@pytest.mark.parametrize("defense", ["ratelimit", "auth"])
async def test_full_closes_the_shared_connections_before_a_defense_check(defense):
    """Idle ones would count against a limit on open connections."""
    connected, held = set(), []

    def handle(h):
        # The third simulated client is the defense check.
        if h.headers["X-Forwarded-For"].endswith(".13") and not held:
            others = lambda: connected - {h.client_address[1]}
            until = time.monotonic() + 2
            while others() and time.monotonic() < until:
                time.sleep(0.01)
            held.append(len(others()))
        not_found(h)

    with serving(handle, connected) as (url, _):
        await run_full_probe(url, ProbeOptions(concurrency=1), ratelimit_requests=3,
                             auth_max_attempts=3, checks=("headers", "cors", defense))
    assert held == [0]


# ── a target that never answers ───────────────────────────────────────────

def hang_up(h):
    h.close_connection = True                   # no response at all


def say_nothing(h):
    time.sleep(1)                               # past the timeout of these tests
    h.close_connection = True


QUICK = ProbeOptions(timeout=0.2)


async def test_auth_gives_up_on_a_target_that_never_answers():
    with serving(say_nothing) as (url, seen):
        rep = await check_auth(url, QUICK)
    assert [path for _, path, _ in seen] == ["/login"] * 3 + ["/"]
    assert rep.findings == []
    assert rep.errors and "auth: target unreachable" in rep.errors[0]


async def test_auth_goes_on_when_the_base_url_answers():
    """A login that is slow to start: its first attempts time out."""
    posts = []

    def handle(h):
        if h.path == "/login":
            posts.append(1)
            if len(posts) <= 4:
                return say_nothing(h)
        reply(h, 401, b"wrong credentials")

    with serving(handle) as (url, _):
        rep = await check_auth(url, QUICK, max_attempts=8)
    assert rep.stats["auth"]["requests"] == 8 and rep.stats["auth"]["failures"] == 4
    assert rep.findings[0].title.startswith("No login lockout")


async def test_auth_still_says_unreachable_when_only_the_base_url_answers():
    def handle(h):
        if h.path == "/login":
            return say_nothing(h)
        reply(h, 200, b"home")

    with serving(handle) as (url, seen):
        rep = await check_auth(url, QUICK, max_attempts=5)
    assert len(seen) == 6
    assert "auth: target unreachable" in rep.errors[0]


async def test_auth_goes_on_after_attempts_dropped_at_once():
    """A ban that closes the connection costs no time, so nothing is given up."""
    count = []

    def handle(h):
        count.append(1)
        if len(count) <= 4:                     # the base URL would be dropped too
            return hang_up(h)
        reply(h, 401, b"wrong credentials")

    with serving(handle) as (url, _):
        rep = await check_auth(url, max_attempts=8)
    assert rep.stats["auth"]["requests"] == 8
    assert rep.findings[0].title.startswith("No login lockout")


def late_body(h):
    """A status line at once, a body that outlasts the deadline."""
    h.send_response(200)
    h.send_header("Content-Length", "1000")
    h.end_headers()
    time.sleep(1.5)
    h.close_connection = True


def broken_gzip(h):
    reply(h, 200, b"not gzip at all", [("Content-Encoding", "gzip")])


@pytest.mark.parametrize("home", [late_body, broken_gzip])
async def test_auth_takes_a_status_line_on_the_base_url_as_an_answer(home):
    posts = []

    def handle(h):
        if h.path != "/login":
            return home(h)
        posts.append(1)
        if len(posts) <= 3:
            return say_nothing(h)
        reply(h, 401 if len(posts) < 7 else 429, b"no")

    with serving(handle) as (url, _):
        rep = await check_auth(url, QUICK, max_attempts=10)
    assert [f.title for f in rep.findings] == ["Login lockout fired at attempt #4 (429)"]
    assert rep.errors == []


# ── a response that never ends ────────────────────────────────────────────

def drip(h):
    """Headers at once, then a byte every 0.1 s: no single read ever times out."""
    h.send_response(200)
    h.send_header("Content-Length", "1000")
    h.end_headers()
    for _ in range(40):
        h.wfile.write(b".")
        time.sleep(0.1)


async def test_fetch_ends_a_response_that_drips():
    with serving(drip) as (url, _):
        async with Session(url, ProbeOptions(timeout=0.4)) as s:
            t0 = time.monotonic()
            r = await s.fetch("/")
            took = time.monotonic() - t0
    assert took < 2.5                           # 4 s of dripping
    assert r is None and "TimeoutError" in s.errors[0]


async def test_fetch_keeps_a_response_slower_than_one_read_timeout():
    def slow(h):
        for part in (b"HTTP/1.1 200 OK\r\n", b"Content-Length: 0\r\n\r\n"):
            time.sleep(0.9)
            h.wfile.write(part)
        h.close_connection = True

    with serving(slow) as (url, _):
        async with Session(url, ProbeOptions(timeout=1.5)) as s:
            r = await s.fetch("/")
    assert r is not None and r.status == 200


# ── compressed bodies ─────────────────────────────────────────────────────

def raw_deflate(data: bytes) -> bytes:
    c = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return c.compress(data) + c.flush()


def encoded(coding: str, body: bytes):
    return lambda h: reply(h, 200, body, [("Content-Encoding", coding)])


async def fetched(coding: str, wire: bytes, **kwargs):
    """What a fetch keeps of `wire` served as `coding`, and the errors."""
    with serving(encoded(coding, wire)) as (url, _):
        async with Session(url) as s:
            return await s.fetch("/", **kwargs), s.errors


@pytest.mark.parametrize("coding, pack", [
    ("gzip", gzip.compress), ("deflate", zlib.compress), ("deflate", raw_deflate),
    ("identity, gzip", gzip.compress),
], ids=["gzip", "deflate", "raw-deflate", "identity-gzip"])
async def test_fetch_inflates_one_layer_only_as_far_as_it_keeps(coding, pack):
    wire = pack(bytes(100 * 1024 * 1024))
    tracemalloc.start()
    try:
        r, _ = await fetched(coding, wire, max_bytes=4096)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 5 * 1024 * 1024
    assert r.body == bytes(4096) and r.size == len(wire)


@pytest.mark.parametrize("coding, pack", [
    ("gzip", gzip.compress), ("deflate", zlib.compress), ("deflate", raw_deflate),
], ids=["gzip", "deflate", "raw-deflate"])
async def test_fetch_decodes_a_body_that_takes_many_reads(coding, pack):
    text = b"".join(b"line %d\n" % i for i in range(20000))
    whole, _ = await fetched(coding, pack(text))
    start, _ = await fetched(coding, pack(text), max_bytes=100)
    assert whole.body == text and start.body == text[:100]


PLAIN = b"".join(b"line %d\n" % i for i in range(2000))


@pytest.mark.parametrize("coding, wire", [
    ("br", PLAIN), ("zstd", zstd.compress(PLAIN)), ("x-unknown", PLAIN),
    ("gzip, gzip", gzip.compress(gzip.compress(bytes(100 * 1024 * 1024)))),
    ("gzip, br", gzip.compress(PLAIN)), ("br, gzip", gzip.compress(PLAIN)),
    ("gzip, x-gzip", gzip.compress(gzip.compress(PLAIN))),
    ("compress, gzip", gzip.compress(PLAIN)),
], ids=["br", "zstd", "unknown", "gzip-gzip", "gzip-br", "br-gzip", "gzip-xgzip",
        "compress-gzip"])
async def test_fetch_keeps_any_other_coding_as_it_arrived(coding, wire):
    r, errors = await fetched(coding, wire, max_bytes=300)
    assert errors == []
    assert r.body == wire[:300]


async def test_fetch_does_not_hold_the_loop_on_stacked_codings():
    """26 KB of gzip around three million empty zstd frames."""
    wire = gzip.compress(zstd.compress(b"") * 3_000_000)
    longest = 0.0

    async def tick():
        nonlocal longest
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            longest, last = max(longest, now - last), now

    ticker = asyncio.create_task(tick())
    try:
        r, _ = await fetched("zstd, gzip", wire, max_bytes=4096)
    finally:
        await asyncio.sleep(0.05)
        ticker.cancel()
    assert longest < 1.0
    assert r.body == wire[:4096]


async def test_exposed_reads_a_plain_file_that_claims_to_be_zstd():
    def handle(h):
        if h.path != "/.env":
            return not_found(h)
        reply(h, 200, b"DB_PASSWORD=x\nSECRET_KEY=y\n", [("Content-Encoding", "zstd")])

    with serving(handle) as (url, _):
        rep = await check_exposed(url)
    assert [f.title for f in rep.findings] == ["Exposed environment file (.env)"]


async def test_fetch_reports_a_corrupt_body_as_httpx_does():
    r, errors = await fetched("gzip", b"not gzip at all")
    assert r is None and ": DecodingError: " in errors[0]


async def test_fetch_asks_only_for_the_codings_it_decodes():
    with serving(not_found) as (url, seen):
        async with httpx.AsyncClient(headers={"Accept-Encoding": "br, zstd"}) as client:
            async with Session(url, client=client) as s:
                await s.fetch("/")
        async with Session(url, ProbeOptions(headers={"accept-encoding": "identity"})) as s:
            await s.fetch("/")
    assert [{k.lower(): v for k, v in headers.items()}["accept-encoding"]
            for _, _, headers in seen] == ["gzip, deflate", "identity"]


async def test_fetch_stops_at_the_end_of_a_gzip_stream():
    wire = gzip.compress(b"x") + bytes(65 * 1024 * 1024)
    tracemalloc.start()
    try:
        r, errors = await fetched("gzip", wire)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 5 * 1024 * 1024
    assert errors == [] and r.body == b"x"


async def test_fetch_does_not_wait_for_what_follows_a_gzip_stream():
    def handle(h):
        h.send_response(200)
        h.send_header("Content-Encoding", "gzip")
        h.send_header("Content-Length", "1000")
        h.end_headers()
        h.wfile.write(gzip.compress(b"x") + b"junk")
        time.sleep(1.5)
        h.close_connection = True

    with serving(handle) as (url, _):
        async with Session(url, QUICK) as s:
            r = await s.fetch("/")
    assert r is not None and r.body == b"x"


async def test_fetch_reuses_the_connection_after_a_chunked_gzip_body():
    def handle(h):
        body = gzip.compress(b"hello")
        h.send_response(200)
        h.send_header("Content-Encoding", "gzip")
        h.send_header("Transfer-Encoding", "chunked")
        h.end_headers()
        h.wfile.write(b"%x\r\n%s\r\n" % (len(body), body))
        time.sleep(0.05)                        # the end arrives on its own
        h.wfile.write(b"0\r\n\r\n")

    with serving(handle) as (url, seen):
        async with Session(url) as s:
            bodies = [(await s.fetch("/")).body for _ in range(3)]
    assert bodies == [b"hello"] * 3
    assert len({conn for conn, _, _ in seen}) == 1


async def test_fetch_reads_the_first_member_of_a_gzip_body_as_httpx_does():
    wire = gzip.compress(b"first ") + gzip.compress(b"second")
    r, _ = await fetched("gzip", wire)
    assert r.body == httpx.Response(200, headers={"Content-Encoding": "gzip"},
                                    content=iter([wire])).read() == b"first "


@pytest.mark.parametrize("coding, pack", [
    ("gzip, none", gzip.compress), ("utf-8, gzip", gzip.compress),
    ("none, deflate", zlib.compress),
])
async def test_fetch_ignores_a_name_that_is_no_coding(coding, pack):
    r, errors = await fetched(coding, pack(PLAIN), max_bytes=300)
    assert errors == []
    assert r.body == PLAIN[:300]
