"""The httpx client: `make_request` and `AsyncRequest`."""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import lru_cache, partial
from http.cookiejar import Cookie, CookieJar
from typing import Union, Optional, Dict, Any, AsyncContextManager
from urllib.parse import unquote
import asyncio
import copy
import io
import json
import math
import ssl
import time
from loguru import logger
import httpx
import idna

from ._response import (
    _DEFAULT_MAX_BODY_BYTES,
    _SUCCESS_STATUS_RANGE,
    FileData,
    Headers,
    HttpMethod,
    JsonType,
    Response,
    _check_size,
)
from ._retry import _DEFAULT_TOTAL_TIMEOUT, Retry, _or_none, _with_retry
from ._state import _Owner, _req_loop_state
from ._url import _check_url, _extract_domain, _split_proxy, _with_params

# Errors that no new attempt can solve: a redirect to "ftp://" or in a loop, a
# URL that `_check_url` lets through and httpx does not, a redirect to
# port 99999 (the ExceptionGroup, from the library that opens the connection).
_PERMANENT_ERRORS = (
    httpx.UnsupportedProtocol, httpx.TooManyRedirects, httpx.InvalidURL, idna.IDNAError, ExceptionGroup,
)

# Seconds a connection stays open without being used, and so its client: after
# them it has none left to use again.
_KEEPALIVE_SECONDS = 30.0
_MAX_CONNECTIONS = 20
_LIMITS = httpx.Limits(
    max_connections=_MAX_CONNECTIONS,
    max_keepalive_connections=_MAX_CONNECTIONS,  # with fewer, one that is free is closed while calls wait
    keepalive_expiry=_KEEPALIVE_SECONDS,
)
# A client that has lost so many of its connections, see `_watch`, is replaced.
_MAX_LOST_CONNECTIONS = 10
# Clients kept for the domains used last, and connections of all of them together:
# each is an open file, and a program can often have 1024. The attempts in progress
# can have more of both, and then those that no attempt uses are closed.
_MAX_DOMAIN_CLIENTS = 300
_MAX_ALL_CONNECTIONS = 500

# That of the most used browser, for `add_user_agent`. The connection still is the
# one of Python: where it matters, `make_request_cffi` has Chrome's. A test asks
# for a new version here when curl_cffi has one.
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    " (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
)


@lru_cache(maxsize=1)
def _create_secure_ssl_context() -> ssl.SSLContext:
    """Create the default SSL context — full cert verification + hostname
    check — with two performance tweaks layered on top:
      - ALPN pinned to http/1.1 to skip h2 negotiation in flight
      - post-handshake auth enabled (saves a round-trip when the server
        renegotiates auth mid-stream)

    This is what `verify_ssl=True` (the default) routes to.
    """
    ctx = ssl.create_default_context()
    ctx.set_alpn_protocols(['http/1.1'])
    ctx.post_handshake_auth = True
    return ctx


@lru_cache(maxsize=1)
def _create_insecure_ssl_context() -> ssl.SSLContext:
    """Create an SSL context with cert verification AND hostname check
    DISABLED. Intended for scraping targets with malformed, expired, or
    self-signed certificates, or when traversing a TLS-intercepting proxy
    whose CA is not in the system trust store.

    DO NOT use on routes that carry credentials (cookies, API keys,
    OAuth tokens, basic auth) — without verification an active MITM can
    impersonate the server, decrypt the request body, and forward it
    transparently. Callers opt in explicitly via `verify_ssl=False`.
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.set_alpn_protocols(['http/1.1'])
    ctx.post_handshake_auth = True
    return ctx


class _AsciiCookieJar(CookieJar):
    """httpx raises an error when it has to send back any other cookie."""

    def set_cookie(self, cookie: Cookie) -> None:
        if f"{cookie.name}{cookie.value}".isascii():
            super().set_cookie(cookie)


@dataclass(eq=False)
class _PooledClient:
    """A client of an owner. Each attempt takes it from the pool and gives it back:
    once it is not there any more, no attempt begins with it."""
    client: httpx.AsyncClient
    last_used: float = field(default_factory=time.monotonic)
    # Those that have it, and whether they have been given a connection: one that
    # was not has sent nothing.
    attempts: dict[asyncio.Timeout, bool] = field(default_factory=dict)
    given_back: asyncio.Event = field(default_factory=asyncio.Event)
    lost: int = 0           # connections that httpcore counts and nobody can use
    sockets: list[Any] = field(default_factory=list)  # of its connections, the closed ones too
    connections: int = 0    # that it has, or its attempts can ask for: see `_count_connections`
    answered: float = -math.inf  # when the site last did, in the time of the event loop
    turns: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(_MAX_CONNECTIONS))
    turns_are_over: bool = False

    def __post_init__(self) -> None:
        self.client.event_hooks = {"response": [self._answer]}

    async def _answer(self, response: httpx.Response) -> None:
        self.answered = asyncio.get_running_loop().time()
        if response.http_version == "HTTP/2":
            self.end_turns()

    async def turn(self, seconds: Optional[float]) -> None:
        """Wait until there is a connection for one more attempt, that gives the turn
        back. Here and not in httpcore, that compares each request that waits with
        each connection every time one begins or ends: 1000 calls at once stopped the
        event loop for most of a second.

        It gives up when the site has answered nobody for `seconds`. As long as it
        does the queue goes on, however long: the alarm looks at the last answer, and
        is set again."""
        if self.turns_are_over:
            return
        if self.turns.locked():
            loop, patience = asyncio.get_running_loop(), math.inf if seconds is None else seconds
            began = loop.time()

            def look() -> None:
                nonlocal alarm
                end = max(began, self.answered) + patience
                if end > loop.time():
                    alarm = loop.call_at(end, look)
                else:
                    limit.reschedule(end)

            alarm = loop.call_later(patience, look)
            try:
                async with asyncio.timeout(None) as limit:
                    await self.turns.acquire()
            except TimeoutError as e:
                raise httpx.PoolTimeout(f"no connection was free, and no answer came for {seconds} s") from e
            finally:
                alarm.cancel()
        else:
            await self.turns.acquire()  # at once
        if self.turns_are_over:
            self.turns.release()  # the next one that waits does the same, up to the last

    def end_turns(self) -> None:
        """Nobody has to wait any more: the client is closed, or its connection carries
        all the requests."""
        if not self.turns_are_over:
            self.turns_are_over = True
            self.turns.release()

    async def close(self) -> None:
        """Out of the pool, when the attempts that have it are over: httpx forgets
        a connection that is being made. Those that wait for a turn go to another
        client."""
        self.end_turns()
        while self.attempts:
            self.given_back.clear()
            await self.given_back.wait()
        await self.client.aclose()


def _with_cookies(client: httpx.AsyncClient, jar: CookieJar) -> httpx.AsyncClient:
    """The same client, connections and proxies included, with `jar` for cookies.

    httpx keeps in the client the cookies it receives, and needs to: a site can
    set one and redirect to the page that wants it. But the pooled client is of
    every call to that domain, and one would be sent the cookies of another.
    """
    client = copy.copy(client)
    client.cookies = jar
    return client


def _client_key(domain: str, http2: bool, verify_ssl: bool) -> str:
    return f"{domain}:{'h2' if http2 else 'h1'}:{'v' if verify_ssl else 'nv'}"


def _httpx_proxy(proxy: Union[str, httpx.URL, httpx.Proxy, None]) -> Union[httpx.URL, httpx.Proxy, None]:
    """A proxy URL as httpx wants it, with the credentials apart. The error for
    one that cannot be is of the type httpx has for it, with a text of ours:
    that of httpx repeats what is wrong, "host:80:user:password" too."""
    if not isinstance(proxy, str):
        return proxy
    server, user, password = _split_proxy(proxy)
    error: Callable[[str], Exception]
    try:
        made = httpx.Proxy(server, auth=(unquote(user), unquote(password)) if user or password else None)
        f"{user}{password}".encode()  # as in `_check_proxy`
        return made
    except httpx.InvalidURL:
        error = httpx.InvalidURL
    except UnicodeEncodeError:
        error = partial(UnicodeEncodeError, "utf-8", "?", 0, 1)
    except ValueError:
        error = ValueError
    raise error("proxy must be a URL as http://host:port or http://user:password@host:port")


def _pooled_client(owner: _Owner, key: str, http2: bool, verify_ssl: bool) -> _PooledClient:
    """The client for the next attempt, made if there is none."""
    pooled = owner.domain_clients.get(key)
    if pooled is None:
        owner.check_open()
        pooled = owner.domain_clients[key] = _PooledClient(httpx.AsyncClient(
            verify=(_create_secure_ssl_context() if verify_ssl
                    else _create_insecure_ssl_context()),
            timeout=60,
            follow_redirects=True,
            http2=http2,
            limits=_LIMITS,
            proxy=_httpx_proxy(owner.proxy),
        ))
    return pooled


@asynccontextmanager
async def _domain_client(
    owner: _Owner,
    domain: str,
    jar: CookieJar,
    http2: bool = True,
    verify_ssl: bool = True,
    timeout: Optional[float] = None,
) -> AsyncIterator[tuple[httpx.AsyncClient, Callable[..., Coroutine[Any, Any, None]]]]:
    """The HTTP client of `owner` for a domain, for one attempt, with `jar` for
    cookies, and the `trace` to give to its request. It is not closed until the
    attempt leaves the context, and waits `timeout` seconds at most to be free.

    If the client is replaced while the attempt still waits for a connection, the
    context ends there, with no error: the attempt has sent nothing, and can be
    made with the new one.

    There is one for each (domain, http2, verify_ssl), so callers that opt out
    of TLS verification get a separate client from the secure default.

    `verify_ssl` defaults to True (full cert + hostname verification). Pass
    False explicitly for scraping targets with malformed certs; see
    `_create_insecure_ssl_context` for the security trade-off.
    """
    pool, key = owner.domain_clients, _client_key(domain, http2, verify_ssl)
    while True:
        pooled = _pooled_client(owner, key, http2, verify_ssl)
        await pooled.turn(timeout)
        if pool.get(key) is pooled:
            break
    owner.idle.pop(key, None)
    waiting = asyncio.timeout_at(None)
    try:
        async with waiting:
            pooled.attempts[waiting] = False
            _count_connections(owner, pooled)
            _close_idle_clients(owner)
            yield _with_cookies(pooled.client, jar), _watch(owner, key, pooled, waiting)
    except TimeoutError:
        if not waiting.expired():
            raise
    finally:
        pooled.attempts.pop(waiting, None)
        pooled.last_used = time.monotonic()
        pooled.given_back.set()
        pooled.turns.release()
        if pool.get(key) is pooled:
            _count_connections(owner, pooled)
            if not pooled.attempts:
                owner.idle[key] = None
                if owner.connections > _MAX_ALL_CONNECTIONS:
                    _close_idle_clients(owner)


def _close_idle_clients(owner: _Owner) -> None:
    """Close the clients unused for `_KEEPALIVE_SECONDS`, and those unused for
    longest while there are more than `_MAX_DOMAIN_CLIENTS`, or all have more than
    `_MAX_ALL_CONNECTIONS`.

    A client looks at its idle connections only when it is used: that of a
    domain never asked again would keep them for ever, one socket each.
    """
    while owner.idle:
        key, too_many = next(iter(owner.idle)), owner.connections > _MAX_ALL_CONNECTIONS
        if (not too_many and len(owner.domain_clients) <= _MAX_DOMAIN_CLIENTS
                and time.monotonic() - owner.domain_clients[key].last_used < _KEEPALIVE_SECONDS):
            break
        closing = owner.retire(key)
        if too_many:  # those about to be opened wait for it: see `_watch`
            owner.making_room.add(closing)
            closing.add_done_callback(owner.making_room.discard)


def _count_connections(owner: _Owner, pooled: _PooledClient) -> None:
    """Count again those of a client in the pool, when an attempt begins or ends: the
    open ones, or one for each attempt if these are more."""
    pooled.sockets = [socket for socket in pooled.sockets if socket.fileno() != -1][-_MAX_CONNECTIONS:]
    connections = max(len(pooled.sockets), min(len(pooled.attempts), _MAX_CONNECTIONS))
    owner.connections += connections - pooled.connections
    pooled.connections = connections


@asynccontextmanager
async def _through(proxy: Optional[str], owner: _Owner) -> AsyncIterator[_Owner]:
    """`owner` or, for a call with a `proxy`, one that lasts as long as the call,
    with the same cookies."""
    if not proxy:
        yield owner
        return
    once = _Owner(proxy)
    once.cookies = owner.cookies
    try:
        yield once
    finally:
        await once.close()


async def close_domain_client(url: str, http2: Optional[bool] = None) -> None:
    """Close pooled HTTP client(s) for a specific domain in the current loop.

    Closes every cached variant (verify on/off) for the requested protocol(s);
    if http2 is None, both h1 and h2 variants are closed. The cookies kept with
    `keep_cookies=True` stay until `close_shared_client`. An attempt in progress
    ends as it does there.
    """
    protocols = ("h1", "h2") if http2 is None else ("h2" if http2 else "h1",)
    prefixes = tuple(f"{_extract_domain(url)}:{protocol}:" for protocol in protocols)
    if closings := _req_loop_state().close_domain_clients(prefixes):
        await asyncio.wait(closings)


def _watch(
    owner: _Owner, key: str, pooled: _PooledClient, waiting: asyncio.Timeout,
) -> Callable[..., Coroutine[Any, Any, None]]:
    """The `trace` that httpcore calls at each step of an attempt with `pooled`,
    the client `key`, from when it is given a connection. It takes note of the
    sockets, opens none before those that make room for it are closed, and ends the turns when httpcore gives everybody the same connection:
    with HTTP/2, as soon as it is made. Through a proxy each request makes one of its
    own instead, until the first answer: a connection that has just been made cannot
    take many, it does not know yet how many the server accepts.

    And it does what httpcore, up to 1.0.9, the last, does not when the TLS handshake
    fails:

    - it closes the connection, that a cancellation leaves open;
    - through a proxy, the connection keeps its place in the client for ever, one
      of 20. When half are lost the client is replaced, and the attempts that
      still wait for a connection go to the new one.
    """
    connection: Any = None
    tunnel = False

    async def trace(event: str, info: Dict[str, Any]) -> None:
        nonlocal connection, tunnel
        if pooled.attempts.get(waiting) is False:
            pooled.attempts[waiting] = True
            waiting.reschedule(None)  # if it was about to go to another client, it does not
        layer, _, step = event.partition(".")
        tunnel = tunnel or layer == "proxy"
        if step == "connect_tcp.complete":
            connection = info["return_value"]
            pooled.sockets.append(connection.get_extra_info("socket"))
        elif step == "connect_tcp.started" and owner.making_room:
            await asyncio.wait(owner.making_room)
        elif step == "start_tls.failed":
            pooled.lost += layer != "connection"
            if pooled.lost >= _MAX_LOST_CONNECTIONS and owner.domain_clients.get(key) is pooled:
                owner.retire(key)
                for attempt, connected in pooled.attempts.items():
                    if not connected:
                        attempt.reschedule(asyncio.get_running_loop().time())
            await connection.aclose()
        elif event == "http2.send_connection_init.started" and not tunnel:
            pooled.end_turns()

    return trace


async def _stream_with_body_cap(
    client: httpx.AsyncClient,
    method: HttpMethod,
    url: str,
    params: Optional[Dict[str, Any]],
    request_kwargs: Dict[str, Any],
    max_body_bytes: Optional[int],
) -> Response:
    """Issue one request and read its body with a size cap: BodyTooLargeError
    if it exceeds `max_body_bytes`, either declared via Content-Length or
    observed during streaming. None for no cap.

    `params` comes apart from `url`, which is logged: it can hold an API key.
    """
    async with client.stream(method, _with_params(url, params), **request_kwargs) as resp:
        try:
            declared = int(resp.headers.get("content-length") or 0)
        except ValueError:
            declared = 0
        _check_size(declared, max_body_bytes, url)

        body = io.BytesIO()  # that gives its bytes without a copy
        async for chunk in resp.aiter_bytes():
            body.write(chunk)
            _check_size(body.tell(), max_body_bytes, url)

        return Response._received(
            resp.status_code, dict(resp.headers), body.getvalue(), resp.encoding or "utf-8", str(resp.url))


async def _request_httpx(
    owner: _Owner,
    url: str,
    *,
    keep_cookies: bool,
    retry: Retry,
    domain: Optional[str] = None,
    method: HttpMethod = "GET",
    headers: Optional[Headers] = None,
    cookies: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
    json_data: Optional[JsonType] = None,
    files: Optional[Dict[str, FileData]] = None,
    data: Optional[Union[str, bytes]] = None,
    form_data: Optional[Dict[str, Any]] = None,
    timeout_request: float = 60,
    add_user_agent: bool = False,
    follow_redirects: bool = True,
    verify_ssl: bool = True,
    http2: bool = True,
    max_body_bytes: Optional[int] = _DEFAULT_MAX_BODY_BYTES,
    total_timeout: Optional[float] = _DEFAULT_TOTAL_TIMEOUT,
) -> Response:
    """A request with the clients of `owner`; a RequestError if there is no
    response.

    `domain` is that of the URL if None: each has a client of its own.

    `max_body_bytes` caps the response body. A Content-Length header that
    already exceeds the cap aborts the download before reading any body bytes;
    otherwise the body is streamed and aborted as soon as the accumulated size
    crosses the cap. It is not repeated: re-asking the same URL would just
    download the same oversize response.
    """
    _check_url(url)
    jar = _AsciiCookieJar()
    if keep_cookies:
        jar = owner.cookies.setdefault(("httpx", verify_ssl), jar)
    sent = httpx.Headers(headers or None)  # any mapping, or pairs: a dict would keep one of two with the same name
    if add_user_agent:
        sent["User-Agent"] = _USER_AGENT
    request_kwargs = {
        "json": json_data,
        "files": {name: (filename, content, content_type)
                  for name, (filename, content, content_type) in (files or {}).items()} or None,
        "headers": sent,
        "timeout": timeout_request,
        "data": form_data or data,
        "cookies": cookies,
        "follow_redirects": follow_redirects,
    }
    timeout = httpx.Timeout(timeout_request)
    if domain is None:
        domain = _extract_domain(url)
    key = _client_key(domain, http2, verify_ssl)
    _pooled_client(owner, key, http2, verify_ssl)  # now: a proxy that cannot be one is not a failed attempt

    async def send() -> Response:
        while True:  # again if the client was replaced before it had sent anything
            async with _domain_client(owner, domain, jar, http2, verify_ssl, timeout.pool) as (client, trace):
                return await _stream_with_body_cap(
                    client, method, url, params, {**request_kwargs, "extensions": {"trace": trace}}, max_body_bytes)

    closings = owner.closings
    try:
        return await _with_retry(
            owner,
            send,
            method=method,
            url=url,
            errors=(httpx.HTTPError, OSError, *_PERMANENT_ERRORS),
            is_permanent=lambda e: isinstance(e, _PERMANENT_ERRORS),
            retry=retry,
            total_timeout=total_timeout,
            client=key,
        )
    finally:
        # The closing may have been the last: what this call opened after it
        # would stay open.
        if owner.closings != closings and key in owner.domain_clients and not owner.domain_clients[key].attempts:
            owner.retire(key)


async def _response_or_none(
    owner: _Owner,
    url: str,
    *,
    proxy: Optional[str],
    force_response: bool,
    json_response: bool,
    json_response_check: Optional[str],
    **request: Any,
) -> Optional[Response]:
    """What `make_request` and `AsyncRequest.request` add to `_request_httpx`:
    a proxy for this call only, and None for a failure.

    `json_response=True` requires a JSON-parsable body; if `json_response_check`
    is set, the body must be an object with that key. A 2xx without it gives
    None, `force_response` or not, and is not repeated: the server has answered.
    """
    def is_expected_json(response: Response) -> bool:
        try:
            data = response.json()
        except json.JSONDecodeError:
            return False
        response.__dict__["_parsed"] = data  # for the first `json()` of the caller
        return not json_response_check or (isinstance(data, dict) and json_response_check in data)

    async with _through(proxy, owner) as owner:
        response = await _or_none(_request_httpx(owner, url, **request), force_response)
    if (json_response and response is not None
            and response.status_code in _SUCCESS_STATUS_RANGE
            and not is_expected_json(response)):
        logger.debug(f"Not the JSON expected - {url}\nResponse: {response.text[:1000]}")
        return None
    return response


class AsyncRequest(AsyncContextManager['AsyncRequest']):
    """Context manager for HTTP requests with a long-lived pooled client.

    Use AsyncRequest when you want one persistent httpx.AsyncClient across
    many request calls (avoids the per-call client setup of make_request).
    Per-call values for headers, cookies, proxy, etc. are honoured: pass
    them to `.request()` and they apply to that call only.

    The cookies received are kept for the next calls, as in a browser: it is
    the client for a site with a login.

    Client-level config (verify_ssl, http2) is set at construction time.
    Passing `proxy` to a per-request call creates a one-shot client for
    that call; the persistent instance client is unaffected, but the cookies
    are the same.
    """

    def __init__(
        self,
        verify_ssl: bool = True,
        http2: bool = True,
    ) -> None:
        # Default: full TLS verification. Pass verify_ssl=False explicitly
        # only for scraping targets with malformed/self-signed certs —
        # MUST NOT be used on routes that carry credentials.
        self._verify_ssl = verify_ssl
        self._http2 = http2
        self._owner = _Owner()

    async def request(
        self,
        url: str,
        method: HttpMethod = "GET",
        headers: Optional[Headers] = None,
        cookies: Optional[Dict[str, str]] = None,
        params: Optional[Dict[str, Any]] = None,
        json_data: Optional[JsonType] = None,
        files: Optional[Dict[str, FileData]] = None,
        data: Optional[Union[str, bytes]] = None,
        form_data: Optional[Dict[str, Any]] = None,
        proxy: Optional[str] = None,
        timeout_request: int = 60,
        max_attempt: int = 3,
        force_response: bool = False,
        json_response: bool = False,
        json_response_check: Optional[str] = None,
        skip_response: Optional[Union[str, list[str]]] = None,
        exception_sleep: Optional[float] = None,
        add_user_agent: bool = False,
        follow_redirects: bool = True,
        no_retry_status_codes: Optional[list[int]] = None,
        jitter: float = 0.1,
        max_body_bytes: Optional[int] = _DEFAULT_MAX_BODY_BYTES,
        retry_status_codes: Optional[list[int]] = None,
        retry_post: bool = False,
        total_timeout: Optional[float] = _DEFAULT_TOTAL_TIMEOUT,
    ) -> Optional[Response]:
        """Execute an HTTP request with retry/backoff against the persistent client.

        Per-call headers/cookies/proxy/timeout are applied to this call only.
        When `proxy` is set, a one-shot client is created and closed for
        that single call (the instance's persistent client is untouched).

        None if it fails, also for a URL that cannot be requested (a warning says
        why); a mistake in the call, as a `json_data` that is not JSON, raises.

        Network errors, 408, 429 and 5xx are retried; any other status only if
        listed in `retry_status_codes`. POST and PATCH are sent once, as they could
        act twice, unless `retry_post=True`: pass it when repeating is harmless
        (a search, a query).

        `params` are added to the query of `url`, except the None ones.

        `total_timeout` is how many seconds the whole call can last, the waits
        between attempts included; `timeout_request` is for each connection, read
        or write. Raise it, or pass None, for a long download or many attempts.

        `exception_sleep` is how many seconds pass between attempts, doubled each
        time after a 429, or what the server asks with `Retry-After` if it is
        more; None for what it asks, or 2, 4, 8, then 10.

        `max_body_bytes` caps the response body to protect against
        accidentally OOM-ing on a multi-GB download; pass None to
        disable.
        """
        return await _response_or_none(
            self._owner,
            url,
            keep_cookies=True,
            domain="",  # one client for all of them
            method=method,
            headers=headers,
            cookies=cookies,
            params=params,
            json_data=json_data,
            files=files,
            data=data,
            form_data=form_data,
            proxy=proxy,
            timeout_request=timeout_request,
            retry=Retry(
                attempts=max_attempt,
                exception_sleep=exception_sleep,
                jitter=jitter,
                retry_status_codes=retry_status_codes or (),
                no_retry_status_codes=no_retry_status_codes or (),
                retry_post=retry_post,
                skip_response=skip_response or (),
            ),
            force_response=force_response,
            json_response=json_response,
            json_response_check=json_response_check,
            add_user_agent=add_user_agent,
            follow_redirects=follow_redirects,
            verify_ssl=self._verify_ssl,
            http2=self._http2,
            max_body_bytes=max_body_bytes,
            total_timeout=total_timeout,
        )

    async def __aenter__(self) -> 'AsyncRequest':
        """Context manager entry. Client is created lazily on first request."""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        """Context manager exit. Closes the client and forgets the cookies; a
        request made later starts again without either."""
        await self._owner.close()


async def make_request(
    url: str,
    method: HttpMethod = "GET",
    headers: Optional[Headers] = None,
    cookies: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
    json_data: Optional[JsonType] = None,
    files: Optional[Dict[str, FileData]] = None,
    data: Optional[Union[str, bytes]] = None,
    form_data: Optional[Dict[str, Any]] = None,
    proxy: Optional[str] = None,
    timeout_request: int = 60,
    max_attempt: int = 3,
    force_response: bool = False,
    json_response: bool = False,
    json_response_check: Optional[str] = None,
    skip_response: Optional[Union[str, list[str]]] = None,
    exception_sleep: Optional[float] = None,
    add_user_agent: bool = False,
    follow_redirects: bool = True,
    verify_ssl: bool = True,
    no_retry_status_codes: Optional[list[int]] = None,
    http2: bool = True,
    jitter: float = 0.1,
    max_body_bytes: Optional[int] = _DEFAULT_MAX_BODY_BYTES,
    retry_status_codes: Optional[list[int]] = None,
    retry_post: bool = False,
    keep_cookies: bool = False,
    total_timeout: Optional[float] = _DEFAULT_TOTAL_TIMEOUT,
) -> Optional[Response]:
    """Execute an HTTP request via a per-domain pooled client (or a one-shot
    client when `proxy` is set). Retry/backoff/skip-pattern semantics are
    the same as AsyncRequest.
    The client of a domain is closed when others are asked and it was not for
    30 s, or when it is the oldest of more than 300.

    None if it fails, also for a URL that cannot be requested (a warning says
    why); a mistake in the call, as a `json_data` that is not JSON, raises.

    Network errors, 408, 429 and 5xx are retried; any other status only if
    listed in `retry_status_codes`. POST and PATCH are sent once, as they could
    act twice, unless `retry_post=True`: pass it when repeating is harmless
    (a search, a query).

    `params` are added to the query of `url`, except the None ones.

    `total_timeout` is how many seconds the whole call can last, the waits
    between attempts included; `timeout_request` is for each connection, read
    or write. Raise it, or pass None, for a long download or many attempts.

    `exception_sleep` is how many seconds pass between attempts, doubled each
    time after a 429, or what the server asks with `Retry-After` if it is
    more; None for what it asks, or 2, 4, 8, then 10.

    The cookies received are sent again within the call, after a redirect or a
    retry, and then forgotten: calls for different users do not mix. With
    `keep_cookies=True` they are kept, and shared by all the calls that pass it,
    until `close_shared_client`. For one login among many, use an AsyncRequest.

    `max_body_bytes` caps the response body (default 100 MB) to protect
    against accidentally OOM-ing on multi-GB responses from attacker-
    controlled URLs. Pass None to disable, or a larger value when
    legitimately downloading big files.
    """
    return await _response_or_none(
        _req_loop_state(),
        url,
        keep_cookies=keep_cookies,
        method=method,
        headers=headers,
        cookies=cookies,
        params=params,
        json_data=json_data,
        files=files,
        data=data,
        form_data=form_data,
        proxy=proxy,
        timeout_request=timeout_request,
        retry=Retry(
            attempts=max_attempt,
            exception_sleep=exception_sleep,
            jitter=jitter,
            retry_status_codes=retry_status_codes or (),
            no_retry_status_codes=no_retry_status_codes or (),
            retry_post=retry_post,
            skip_response=skip_response or (),
        ),
        force_response=force_response,
        json_response=json_response,
        json_response_check=json_response_check,
        add_user_agent=add_user_agent,
        follow_redirects=follow_redirects,
        verify_ssl=verify_ssl,
        http2=http2,
        max_body_bytes=max_body_bytes,
        total_timeout=total_timeout,
    )
