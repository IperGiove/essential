"""Shared HTTP plumbing for the probe checks.

Probing needs raw status codes, NO redirect following, NO retries on 4xx/5xx
and exact request headers. ``esuls.request_cli`` (AsyncRequest/make_request)
follows redirects and retries by design, so the probe talks to ``httpx2``
directly (the ``http`` extra already provides it).
"""
from __future__ import annotations

import asyncio
import time
import zlib
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlsplit

import httpx2

from ..request_cli._httpx import _check_environment_proxies

DEFAULT_USER_AGENT = "esuls-probe/1 (self-assessment)"
# `timeout` bounds each connect and read, so a response that drips a byte at a
# time never ends: a whole request is given this many times `timeout`.
DEADLINE_FACTOR = 3


@dataclass
class ProbeOptions:
    """Options shared by every check."""

    concurrency: int = 10
    timeout: float = 10.0
    delay: float = 0.0                       # seconds slept before each request
    headers: dict = field(default_factory=dict)
    cookie: Optional[str] = None
    user_agent: str = DEFAULT_USER_AGENT
    insecure: bool = False                   # skip TLS verification


@dataclass
class Resp:
    url: str
    status: int
    headers: httpx2.Headers
    body: bytes
    size: int                                # Content-Length if sent, else len(body)

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


# The names that stand for a layer of compression; any other is no coding.
_CODINGS = {"gzip", "x-gzip", "deflate", "compress", "x-compress", "br", "zstd"}


async def _read_body(r: httpx2.Response, max_bytes: int) -> bytes:
    """The first `max_bytes` of the body, inflated if it is one layer of gzip or deflate.

    The server chooses Content-Encoding, and httpx2 would expand a whole network
    chunk at once (64 KB of gzip can be 64 MB): anything else is kept as it arrived."""
    codings = r.headers.get_list("content-encoding", split_commas=True)
    codings = [c.strip().lower() for c in codings]
    codings = [c for c in codings if c in _CODINGS]
    inflate = None
    if codings in (["gzip"], ["deflate"]):
        wbits = zlib.MAX_WBITS | 16 if codings == ["gzip"] else zlib.MAX_WBITS
        inflate = zlib.decompressobj(wbits)
    if r.is_stream_consumed:            # a caller's client has read, and decoded, it all
        chunks, inflate = r.aiter_bytes(), None
    else:
        chunks = r.aiter_raw()
    body = bytearray()
    try:
        async for chunk in chunks:
            if inflate:
                try:
                    chunk = inflate.decompress(chunk, max_bytes - len(body))
                except zlib.error:
                    if codings != ["deflate"] or body:
                        raise
                    inflate = zlib.decompressobj(-zlib.MAX_WBITS)    # deflate with no header
                    chunk = inflate.decompress(chunk, max_bytes)
            body += chunk
            # What follows the end of the stream would pile up in unused_data.
            # (The end itself is not enough to stop: a chunked answer still has
            # its last chunk to be read, or the connection is not used again.)
            if inflate and inflate.unused_data:
                break
            if len(body) >= max_bytes:
                break
    except zlib.error as e:
        raise httpx2.DecodingError(str(e)) from e
    return bytes(body[:max_bytes])


def normalize_target(target: str) -> str:
    target = target.strip()
    if "://" not in target:
        target = "https://" + target
    return target.rstrip("/")


def new_client(options: ProbeOptions) -> httpx2.AsyncClient:
    _check_environment_proxies()
    return httpx2.AsyncClient(
        follow_redirects=False,
        verify=not options.insecure,
        timeout=options.timeout,
        limits=httpx2.Limits(max_connections=max(options.concurrency, 1) * 2),
    )


class Session:
    """Counts requests, applies options, never raises on transport errors."""

    def __init__(self, target: str, options: Optional[ProbeOptions] = None,
                 client: Optional[httpx2.AsyncClient] = None) -> None:
        self.target = normalize_target(target)
        self.options = options or ProbeOptions()
        self._client = client
        self._own = client is None
        self.requests = 0
        self.failures = 0
        self.timeouts = 0                    # the failures that cost the whole timeout
        self.answered = False                # a status line has arrived
        self.errors: list[str] = []
        self._t0 = time.monotonic()

    async def __aenter__(self) -> "Session":
        if self._client is None:
            self._client = new_client(self.options)
        self._t0 = time.monotonic()
        return self

    async def __aexit__(self, *exc) -> None:
        if self._own and self._client is not None:
            await self._client.aclose()

    def url(self, path: str = "") -> str:
        if path.startswith(("http://", "https://")):
            return path
        return self.target + "/" + path.lstrip("/")

    def _headers(self, extra: Optional[dict]) -> dict:
        o = self.options
        h = {"User-Agent": o.user_agent, "Accept": "*/*"}
        h.update(o.headers)
        if o.cookie:
            h["Cookie"] = o.cookie
        if extra:
            h.update(extra)
        if not any(k.lower() == "accept-encoding" for k in o.headers):
            h["Accept-Encoding"] = "gzip, deflate"     # what _read_body inflates
        return h

    async def fetch(self, path: str = "", *, method: str = "GET",
                    headers: Optional[dict] = None, data: Optional[str | bytes] = None,
                    max_bytes: int = 262144) -> Optional[Resp]:
        """One request; returns None on transport failure (recorded in errors)."""
        assert self._client is not None, "use `async with Session(...)`"
        if self.options.delay > 0:
            await asyncio.sleep(self.options.delay)
        url = self.url(path)
        self.requests += 1
        try:
            async with asyncio.timeout(self.options.timeout * DEADLINE_FACTOR), self._client.stream(
                method, url, headers=self._headers(headers), content=data,
                timeout=self.options.timeout,
            ) as r:
                self.answered = True
                body = await _read_body(r, max_bytes)
                cl = r.headers.get("content-length")
                size = int(cl) if cl and cl.isdigit() else len(body)
                return Resp(url, r.status_code, r.headers, body, size)
        except Exception as e:  # noqa: BLE001 - probing must never abort on one URL
            self.failures += 1
            if isinstance(e, (TimeoutError, httpx2.TimeoutException)):
                self.timeouts += 1
            if len(self.errors) < 5:
                self.errors.append(f"{method} {url}: {type(e).__name__}: {e}")
            return None

    async def base_answers(self) -> bool:
        """Whether the base URL sends a status line, whatever becomes of the body.
        Not counted among this session's requests."""
        async with Session(self.target, self.options, self._client) as other:
            await other.fetch("/", max_bytes=4096)
            return other.answered

    def finalize(self, report, check: str) -> None:
        """Record per-check stats; flag a fully unreachable target as an error."""
        report.stats[check] = {
            "requests": self.requests,
            "failures": self.failures,
            "duration_s": round(time.monotonic() - self._t0, 3),
        }
        if self.requests and self.failures == self.requests:
            report.errors.append(f"{check}: target unreachable ({self.errors[0] if self.errors else 'no response'})")


def host_of(url: str) -> str:
    return urlsplit(url).hostname or ""


def split_host_port(target: str, default_port: Optional[int] = None) -> tuple[str, Optional[int]]:
    """Host and port from a URL ('https://h:8443/x') or a bare host ('h', 'h:22')."""
    t = target.strip()
    parts = urlsplit(t if "://" in t else "//" + t)
    return parts.hostname or "", parts.port or default_port


def is_ip_or_local(host: str) -> bool:
    """True for IP literals and localhost: names with no registrable domain."""
    import ipaddress
    h = host.lower().strip("[]")
    if h == "localhost" or h.endswith(".localhost") or "." not in h and ":" not in h:
        return True
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        return False


_MULTI_SUFFIX = {"co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au", "co.nz",
                 "co.jp", "com.br", "co.za", "com.mx", "co.in", "com.tr", "com.ar"}


def registrable_domain(host: str) -> str:
    """Best-effort registrable domain (no public-suffix list: last two labels,
    three for a few well-known multi-part suffixes)."""
    labels = host.lower().strip(".").split(".")
    if len(labels) <= 2:
        return ".".join(labels)
    n = 3 if ".".join(labels[-2:]) in _MULTI_SUFFIX else 2
    return ".".join(labels[-n:])


def record_stats(report, check: str, requests: int, failures: int, t0: float) -> None:
    report.stats[check] = {"requests": requests, "failures": failures,
                           "duration_s": round(time.monotonic() - t0, 3)}
