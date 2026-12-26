"""What a run of the probe costs, counted on a local server: connections, requests."""
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from esuls.probe import ProbeOptions, check_auth, run_full_probe
from esuls.probe._http import Session


@contextmanager
def serving(handle):
    """A keep-alive server that runs `handle(request)` for every method and
    yields its URL and the list of (connection, path, headers) received."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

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
            time.sleep(0.25)
            h.wfile.write(part)
        h.close_connection = True

    with serving(slow) as (url, _):
        async with Session(url, ProbeOptions(timeout=0.4)) as s:
            r = await s.fetch("/")
    assert r is not None and r.status == 200
