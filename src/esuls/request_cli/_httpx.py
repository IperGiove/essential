"""The httpx2 client: `make_request` and `AsyncRequest`."""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from functools import lru_cache, partial
from http.cookiejar import Cookie, CookieJar
from typing import Union, Optional, Dict, Any, AsyncContextManager, NoReturn
from urllib.parse import unquote
from urllib.request import getproxies
import asyncio
import copy
import io
import json
import logging
import math
import re
import ssl
import time
from h2.connection import H2Connection
from h2.exceptions import ProtocolError
from loguru import logger
import httpx2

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
from ._sites import _MAX_CONNECTIONS, _PooledClient, _SiteClient, _SitesOwner
from ._state import _Owner, _req_loop_state
from ._turns import _seconds_apart, _Turns
from ._url import (
    _check_url, _environment_proxies, _extract_domain, _is_cut, _site, _split_proxy, _with_params,
)

# Errors that no new attempt can solve: a redirect to "ftp://" or in a loop, a
# URL that `_check_url` lets through and httpx2 does not, a redirect to
# port 99999 (the ExceptionGroup, from the library that opens the connection).
_PERMANENT_ERRORS = (
    httpx2.UnsupportedProtocol, httpx2.TooManyRedirects, httpx2.InvalidURL, ExceptionGroup,
)

# Seconds a connection stays open without being used, and so its client: after
# them it has none left to use again.
_KEEPALIVE_SECONDS = 30.0
_LIMITS = httpx2.Limits(
    max_connections=_MAX_CONNECTIONS,
    max_keepalive_connections=10,
    keepalive_expiry=_KEEPALIVE_SECONDS,
)
# A client that has lost so many of its connections, see `_watch`, is replaced.
_MAX_LOST_CONNECTIONS = 10
# Clients kept for the domains used last; those of the attempts in progress can be more.
_MAX_DOMAIN_CLIENTS = 100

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
    """httpx2 raises an error when it has to send back any other cookie."""

    def set_cookie(self, cookie: Cookie) -> None:
        if f"{cookie.name}{cookie.value}".isascii():
            super().set_cookie(cookie)


def _with_cookies(client: httpx2.AsyncClient, jar: CookieJar) -> httpx2.AsyncClient:
    """The same client, connections and proxies included, with `jar` for cookies.

    httpx2 keeps in the client the cookies it receives, and needs to: a site can
    set one and redirect to the page that wants it. But the pooled client is of
    every call to that domain, and one would be sent the cookies of another.
    """
    client = copy.copy(client)
    client.cookies = jar
    return client


def _client_key(domain: str, http2: bool, verify_ssl: bool) -> str:
    return f"{domain}:{'h2' if http2 else 'h1'}:{'v' if verify_ssl else 'nv'}"


def _hide_socks_credentials(record: logging.LogRecord) -> bool:
    """httpcore2 writes in its debug log the user and the password for a SOCKS proxy."""
    record.msg = re.sub(r"auth=\(.*\)", "auth=(...)", str(record.msg), flags=re.DOTALL)
    return True


logging.getLogger("httpcore2.socks").addFilter(_hide_socks_credentials)


def _httpx_proxy(
    proxy: Union[str, httpx2.URL, httpx2.Proxy, None], name: str = "proxy",
) -> Union[httpx2.URL, httpx2.Proxy, None]:
    """A proxy URL as httpx2 wants it, with the credentials apart. The error for
    one that cannot be is of the type httpx2 has for it, with a text of ours:
    that of httpx2 repeats what is wrong, "host:80:user:password" too."""
    if not isinstance(proxy, str):
        return proxy
    server, user, password = _split_proxy(proxy)
    error: Callable[[str], Exception]
    try:
        made = httpx2.Proxy(server, auth=(unquote(user), unquote(password)) if user or password else None)
        f"{user}{password}".encode()  # as in `_check_proxy`
        return made
    except httpx2.InvalidURL:
        error = httpx2.InvalidURL
    except UnicodeEncodeError:
        error = partial(UnicodeEncodeError, "utf-8", "?", 0, 1)
    except ValueError:
        error = ValueError
    raise error(f"{name} must be a URL as http://host:port or http://user:password@host:port")


def _check_environment_proxies() -> None:
    """Raise for a proxy of the environment that is wrong, before httpx2 does and repeats it."""
    taken = getproxies()  # as httpx2 does
    if "*" in (host.strip() for host in taken.get("no", "").split(",")):
        return  # it does not read them
    for name, url in _environment_proxies():
        if taken.get(name.lower().removesuffix("_proxy")) != url:
            continue
        error: Optional[Exception] = None
        try:
            _httpx_proxy(url if "://" in url else f"http://{url}", name)
        except (httpx2.InvalidURL, ValueError) as e:
            error = e
        if error is None and _is_cut(url):
            error = httpx2.InvalidURL(
                f"{name} must be a URL as http://user:password@host:port, with / ? # of the password as %2F %3F %23")
        if error is not None:  # raised here: loguru shows the values in the lines of a traceback, and `url` is one
            raise error.with_traceback(None)


def _new_client(proxy: Optional[str], http2: bool, verify_ssl: bool) -> httpx2.AsyncClient:
    if proxy is None:
        _check_environment_proxies()
    client = httpx2.AsyncClient(
        verify=(_create_secure_ssl_context() if verify_ssl
                else _create_insecure_ssl_context()),
        timeout=60,
        follow_redirects=True,
        http2=http2,
        limits=_LIMITS,
        proxy=_httpx_proxy(proxy),
    )
    # The sites see the header that httpx sent: a new one is another client for them.
    client.headers["Accept-Encoding"] = client.headers["Accept-Encoding"].replace(", zstd", "")
    return client


def _pooled_client(owner: _Owner, key: str, http2: bool, verify_ssl: bool) -> _PooledClient:
    """The client for the next attempt, made if there is none."""
    pooled = owner.domain_clients.get(key)
    if pooled is None:
        owner.check_open()
        pooled = owner.domain_clients[key] = _PooledClient(_new_client(owner.proxy, http2, verify_ssl))
    return pooled


@asynccontextmanager
async def _domain_client(
    owner: _Owner,
    domain: str,
    jar: CookieJar,
    http2: bool = True,
    verify_ssl: bool = True,
) -> AsyncIterator[tuple[httpx2.AsyncClient, Callable[..., Coroutine[Any, Any, None]]]]:
    """The HTTP client of `owner` for a domain, for one attempt, with `jar` for
    cookies, and the `trace` to give to its request. It is not closed until the
    attempt leaves the context.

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
    pooled = _pooled_client(owner, key, http2, verify_ssl)
    waiting = asyncio.timeout_at(None)
    try:
        async with waiting:
            pooled.attempts[waiting] = False
            _close_idle_clients(owner, _MAX_DOMAIN_CLIENTS)
            yield _with_cookies(pooled.client, jar), _watch(owner, key, pooled, waiting)
    except TimeoutError:
        if not waiting.expired():
            raise
    finally:
        pooled.leaves(waiting)
        if pool.get(key) is pooled:
            pool[key] = pool.pop(key)  # last: the pool goes by last use


@asynccontextmanager
async def _stream_by_site(
    owner: _SitesOwner, jar: CookieJar, apart: Optional[float], method: str, url: str, *,
    follow_redirects: bool, timeout: float, **kwargs: Any,
) -> AsyncIterator[httpx2.Response]:
    """As `stream` of a client, but each request of a redirect goes with a client for its site."""
    request: Optional[httpx2.Request] = None
    redirects = 0
    while True:  # as in `_domain_client`, again if the client was replaced before it had sent anything
        waiting = asyncio.timeout_at(None)
        pooled: Optional[_SiteClient] = None
        try:
            async with waiting:
                pooled = await owner.take(
                    httpx2.URL(url) if request is None else request.url, waiting, httpx2.Timeout(timeout).pool)
                _close_idle_clients(owner, math.inf)  # it has a limit of its own
                client, trace = _with_cookies(pooled.client, jar), _watch(owner, pooled.key, pooled, waiting)
                if request is None:
                    request = client.build_request(method, url, timeout=timeout, **kwargs)
                if apart is not None and not redirects:
                    trace = _at_a_distance(client, trace, owner.turns, _site(url), apart)
                if pooled.shared:
                    _check_http2_headers(request)
                request.extensions = {**request.extensions, "trace": trace}
                # Not the credentials in the URL of a redirect: httpx2 does not send them.
                response = await client.send(
                    request, stream=True, follow_redirects=False, **({"auth": httpx2.Auth()} if redirects else {}))
                try:
                    if not (follow_redirects and response.has_redirect_location):
                        yield response
                        return
                    if response.next_request is None:
                        await _raise_bad_location(request, response)
                    if redirects == client.max_redirects:
                        raise httpx2.TooManyRedirects("Exceeded maximum allowed redirects.", request=request)
                    await response.aread()
                    request = response.next_request
                    redirects += 1
                finally:
                    await response.aclose()
        except TimeoutError:
            if not waiting.expired():
                raise
        finally:
            if pooled is not None:
                owner.leave(pooled, waiting)


def _check_http2_headers(request: httpx2.Request) -> None:
    """The error of h2 for the headers that it refuses, as `TE: gzip`, before the connection has them. There, those
    that come before the wrong one would already be in its compression table and not in the site's: the next
    requests, of other calls, would arrive with wrong headers, or be the end of the connection."""
    headers = [(name.lower(), value) for name, value in request.headers.raw
               if name.lower() not in (b"host", b"transfer-encoding")]  # that httpcore2 does not send
    try:
        H2Connection().send_headers(1, [
            (b":method", request.method.encode()), (b":authority", request.url.netloc),
            (b":scheme", request.url.raw_scheme), (b":path", request.url.raw_path), *headers])
    except ProtocolError as e:
        raise httpx2.LocalProtocolError(str(e), request=request) from e


async def _raise_bad_location(request: httpx2.Request, response: httpx2.Response) -> NoReturn:
    """The error of httpx2, that raises it only if it follows the redirects: here it does, with the same answer."""
    same = httpx2.MockTransport(lambda _: httpx2.Response(response.status_code, headers=response.headers))
    async with httpx2.AsyncClient(transport=same, trust_env=False) as client:
        await client.send(request, follow_redirects=True)
    raise AssertionError("httpx2 followed it")


def _close_idle_clients(owner: _Owner, most: float) -> None:
    """Close the clients unused for `_KEEPALIVE_SECONDS`, and the least recently
    used of the others while there are more than `most`.

    A client looks at its idle connections only when it is used: that of a
    domain never asked again would keep them for ever, one socket each.
    """
    pool = owner.domain_clients
    while (key := next((k for k, p in pool.items() if not p.attempts), None)) is not None:
        if (len(pool) <= most
                and time.monotonic() - pool[key].last_used < _KEEPALIVE_SECONDS):
            break
        owner.retire(key)


@asynccontextmanager
async def _through(proxy: Optional[str], owner: _Owner) -> AsyncIterator[_Owner]:
    """`owner` or, for a call with a `proxy`, one that lasts as long as the call,
    with the same cookies, and the same turns for `rate_limit`."""
    if not proxy:
        yield owner
        return
    once = _Owner(proxy)
    once.cookies = owner.cookies
    once.turns = owner.turns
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
    """The `trace` that httpcore2 calls at each step of an attempt with `pooled`,
    the client `key`, from when it is given a connection. In httpcore2 2.18.3,
    through a proxy, a connection whose TLS handshake fails keeps its place in the
    client for ever, one of 20. When half are lost the client is replaced, and the
    attempts that still wait for a connection go to the new one.
    """
    async def trace(event: str, info: Dict[str, Any]) -> None:
        if pooled.attempts.get(waiting) is False:
            pooled.attempts[waiting] = True
            waiting.reschedule(None)  # if it was about to go to another client, it does not
        owner.sees(pooled, event, info)
        if event == "proxy.start_tls.failed":
            pooled.lost += 1
            if pooled.lost >= _MAX_LOST_CONNECTIONS and owner.domain_clients.get(key) is pooled:
                owner.retire(key)
                for attempt, connected in pooled.attempts.items():
                    if not connected:
                        attempt.reschedule(asyncio.get_running_loop().time())

    return trace


def _at_a_distance(
    client: httpx2.AsyncClient, trace: Callable[..., Coroutine[Any, Any, None]], turns: _Turns, site: str, apart: float,
) -> Callable[..., Coroutine[Any, Any, None]]:
    """The `trace` for an attempt with a `rate_limit`: it holds the request, when it has its
    connection, until it is `apart` seconds after the last one to the site. httpcore2 gives a
    connection that is being made to many requests, for HTTP/2; if it is not, they all get another, and
    together. Not a redirect, that is part of its attempt.

    Not in HTTP/2, where a request already has its number when httpcore2 calls the trace: if it waited
    there, another could take the same one.
    """
    requests = 0

    async def begins(_: httpx2.Request) -> None:
        nonlocal requests
        requests += 1

    async def at_a_distance(event: str, info: Dict[str, Any]) -> None:
        await trace(event, info)
        if (event == "http11.send_request_headers.started" and requests == 1
                and info["request"].method != b"CONNECT"):  # it asks a proxy for the way to the site
            await turns.write(site, apart)

    client.event_hooks = {"request": [begins]}
    return at_a_distance


async def _read_with_body_cap(
    stream: AsyncContextManager[httpx2.Response], url: str, max_body_bytes: Optional[int],
) -> Response:
    """The response of `stream`, with its body: BodyTooLargeError if it exceeds
    `max_body_bytes`, either declared via Content-Length or observed during
    streaming. None for no cap.

    `url` is logged: without the `params`, that can hold an API key.
    """
    async with stream as resp:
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
    rate_limit: Optional[float] = None,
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
    apart = _seconds_apart(rate_limit)
    jar = _AsciiCookieJar()
    if keep_cookies:
        jar = owner.cookies.setdefault(("httpx", verify_ssl), jar)
    sent = httpx2.Headers(headers or None)  # any mapping, or pairs: a dict would keep one of two with the same name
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
    if domain is None:
        domain = _extract_domain(url)
    key = _client_key(domain, http2, verify_ssl)
    full_url = _with_params(url, params)
    # Now: a proxy that cannot be one is not a failed attempt.
    by_site = owner if isinstance(owner, _SitesOwner) else None
    if by_site is not None:
        by_site.prepare()
    else:
        _pooled_client(owner, key, http2, verify_ssl)

    async def send() -> Response:
        if by_site is not None:
            return await _read_with_body_cap(
                _stream_by_site(by_site, jar, apart, method, full_url, **request_kwargs), url, max_body_bytes)
        while True:  # again if the client was replaced before it had sent anything
            async with _domain_client(owner, domain, jar, http2, verify_ssl) as (client, trace):
                if apart is not None:
                    trace = _at_a_distance(client, trace, owner.turns, _site(url), apart)
                return await _read_with_body_cap(
                    client.stream(method, full_url, extensions={"trace": trace}, **request_kwargs), url, max_body_bytes)

    closings = owner.closings
    try:
        return await _with_retry(
            owner,
            send,
            method=method,
            url=url,
            # That of h2, that httpcore2 lets through: of a connection closed as it began, if the call that
            # began it was cancelled, and of a body that breaks HTTP/2.
            errors=(httpx2.HTTPError, OSError, ProtocolError, *_PERMANENT_ERRORS),
            is_permanent=lambda e: isinstance(e, _PERMANENT_ERRORS),
            retry=retry,
            total_timeout=total_timeout,
            rate_limit=rate_limit,
            at_once=_MAX_CONNECTIONS,
            client=key,
        )
    finally:
        # The closing may have been the last: what this call opened after it
        # would stay open.
        if owner.closings != closings:
            owner.retire_unused(key)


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
    """Context manager for HTTP requests that share connections and cookies.

    It keeps its connections for the next calls: 20 for each site, and 200 in
    all, or fewer if other AsyncRequest are open in the process.
    Per-call values for headers, cookies, proxy, etc. are honoured: pass
    them to `.request()` and they apply to that call only.

    The cookies received are kept for the next calls, as in a browser: it is
    the client for a site with a login.

    Client-level config (verify_ssl, http2) is set at construction time, and
    `rate_limit`: how many requests per second go to each site, at most.
    Passing `proxy` to a per-request call creates a one-shot client for
    that call; the persistent instance client is unaffected, but the cookies
    are the same.
    """

    def __init__(
        self,
        verify_ssl: bool = True,
        http2: bool = True,
        rate_limit: Optional[float] = None,
    ) -> None:
        # Default: full TLS verification. Pass verify_ssl=False explicitly
        # only for scraping targets with malformed/self-signed certs —
        # MUST NOT be used on routes that carry credentials.
        self._verify_ssl = verify_ssl
        self._http2 = http2
        _seconds_apart(rate_limit)  # a wrong one is an error here
        self._rate_limit = rate_limit
        self._owner = _SitesOwner(partial(_new_client, None, http2, verify_ssl), http2)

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
            rate_limit=self._rate_limit,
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
    rate_limit: Optional[float] = None,
) -> Optional[Response]:
    """Execute an HTTP request via a per-domain pooled client (or a one-shot
    client when `proxy` is set). Retry/backoff/skip-pattern semantics are
    the same as AsyncRequest.
    The client of a domain is closed when others are asked and it was not for
    30 s, or when it is the oldest of more than 100.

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

    `rate_limit` is how many requests per second go to the site, at most, of all
    the calls that pass it in this event loop: 50 is one every 20 ms, and 0.2 one
    every 5 s. With it no more than 20 are in progress. The wait counts in
    `total_timeout`.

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
        rate_limit=rate_limit,
    )
