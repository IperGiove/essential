"""The httpx client: `make_request` and `AsyncRequest`."""
from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from functools import lru_cache
from http.cookiejar import Cookie, CookieJar
from typing import TYPE_CHECKING, Union, Optional, Dict, Any, AsyncContextManager
import asyncio
import copy
import json
import ssl
import threading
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
    _decode,
)
from ._retry import _DEFAULT_TOTAL_TIMEOUT, _with_retry
from ._state import _Owner, _req_loop_state
from ._url import _can_be_requested, _extract_domain, _with_params

if TYPE_CHECKING:
    from fake_useragent import UserAgent

# Errors that no new attempt can solve: a redirect to "ftp://" or in a loop, a
# URL that `_can_be_requested` lets through and httpx does not, a redirect to
# port 99999 (the ExceptionGroup, from the library that opens the connection).
_PERMANENT_ERRORS = (
    httpx.UnsupportedProtocol, httpx.TooManyRedirects, httpx.InvalidURL, idna.IDNAError, ExceptionGroup,
)

# Seconds a connection stays open without being used, and so its client: after
# them it has none left to use again.
_KEEPALIVE_SECONDS = 30.0
_LIMITS = httpx.Limits(
    max_connections=20,
    max_keepalive_connections=10,
    keepalive_expiry=_KEEPALIVE_SECONDS,
)
# Clients kept for the domains used last; those of the calls in progress can be more.
_MAX_DOMAIN_CLIENTS = 100

_FALLBACK_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    " (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


# fake_useragent.UserAgent is a sync object with no event-loop binding,
# so its cache stays global and is guarded by a plain threading.Lock.
_user_agent_cache: Dict[str, Optional[UserAgent]] = {"instance": None}
_user_agent_lock = threading.Lock()


async def _get_user_agent() -> str:
    """Get or create cached UserAgent instance to avoid file descriptor leaks."""
    with _user_agent_lock:
        if _user_agent_cache["instance"] is None:
            try:
                from fake_useragent import UserAgent
                _user_agent_cache["instance"] = UserAgent()
            except (OSError, IOError, ImportError) as e:
                # fake_useragent is optional (part of the `scraping` extra); with
                # it absent we simply fall back to a static UA — httpx-only
                # callers on `esuls[http]` keep working.
                logger.warning(f"Failed to initialize UserAgent, using fallback: {e}")
                return _FALLBACK_USER_AGENT

        try:
            return _user_agent_cache["instance"].random
        except (AttributeError, IndexError) as e:
            logger.warning(f"Failed to get random user agent, using fallback: {e}")
            return _FALLBACK_USER_AGENT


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


@dataclass
class _PooledClient:
    """A client of an owner, and what tells whether it can be closed."""
    client: httpx.AsyncClient
    calls: int = 0          # in progress, the waits between attempts included
    last_used: float = 0.0


def _with_cookies(client: httpx.AsyncClient, jar: CookieJar) -> httpx.AsyncClient:
    """The same client, connections and proxies included, with `jar` for cookies.

    httpx keeps in the client the cookies it receives, and needs to: a site can
    set one and redirect to the page that wants it. But the pooled client is of
    every call to that domain, and one would be sent the cookies of another.
    """
    client = copy.copy(client)
    client.cookies = jar
    return client


@contextmanager
def _domain_client(
    owner: _Owner,
    domain: str,
    jar: CookieJar,
    http2: bool = True,
    verify_ssl: bool = True,
) -> Iterator[httpx.AsyncClient]:
    """The HTTP client of `owner` for a domain, for one call, with `jar` for
    cookies. It is not closed until the call leaves the context.

    There is one for each (domain, http2, verify_ssl), so callers that opt out
    of TLS verification get a separate client from the secure default.

    `verify_ssl` defaults to True (full cert + hostname verification). Pass
    False explicitly for scraping targets with malformed certs; see
    `_create_insecure_ssl_context` for the security trade-off.
    """
    pool = owner.domain_clients
    key = f"{domain}:{'h2' if http2 else 'h1'}:{'v' if verify_ssl else 'nv'}"
    pooled = pool.get(key)
    if pooled is None:
        pooled = pool[key] = _PooledClient(httpx.AsyncClient(
            verify=(_create_secure_ssl_context() if verify_ssl
                    else _create_insecure_ssl_context()),
            timeout=60,
            follow_redirects=True,
            http2=http2,
            limits=_LIMITS,
            proxy=owner.proxy,
        ))
    client = _with_cookies(pooled.client, jar)
    pooled.calls += 1
    _close_idle_clients(owner)
    try:
        yield client
    finally:
        pooled.calls -= 1
        pooled.last_used = time.monotonic()
        if pool.get(key) is pooled:
            pool[key] = pool.pop(key)  # last: the pool goes by last use
        elif not pooled.calls:
            # Taken out and closed during the call: an attempt made after that
            # has opened a connection again, and nobody else would close it.
            # Not `pooled.client`: httpx does nothing the second time.
            owner.in_background(client.aclose())


def _close_idle_clients(owner: _Owner) -> None:
    """Close the clients unused for `_KEEPALIVE_SECONDS`, and the least recently
    used of the others while there are more than `_MAX_DOMAIN_CLIENTS`.

    A client looks at its idle connections only when it is used: that of a
    domain never asked again would keep them for ever, one socket each.
    """
    pool = owner.domain_clients
    while (key := next((k for k, p in pool.items() if not p.calls), None)) is not None:
        if (len(pool) <= _MAX_DOMAIN_CLIENTS
                and time.monotonic() - pool[key].last_used < _KEEPALIVE_SECONDS):
            break
        owner.in_background(pool.pop(key).client.aclose())


@asynccontextmanager
async def _through(proxy: Optional[str], owner: _Owner) -> AsyncIterator[_Owner]:
    """`owner` or, for a call with a `proxy`, one that lasts as long as the call."""
    if not proxy:
        yield owner
        return
    owner = _Owner(proxy)
    try:
        yield owner
    finally:
        await owner.close()


async def close_domain_client(url: str, http2: Optional[bool] = None) -> None:
    """Close pooled HTTP client(s) for a specific domain in the current loop.

    Closes every cached variant (verify on/off) for the requested protocol(s);
    if http2 is None, both h1 and h2 variants are closed. The cookies kept with
    `keep_cookies=True` stay until `close_shared_client`.
    """
    owner = _req_loop_state()
    pool = owner.domain_clients
    protocols = ("h1", "h2") if http2 is None else ("h2" if http2 else "h1",)
    prefixes = tuple(f"{_extract_domain(url)}:{protocol}:" for protocol in protocols)
    closings = [owner.in_background(pool.pop(key).client.aclose()) for key in list(pool) if key.startswith(prefixes)]
    if closings:
        await asyncio.wait(closings)


async def _stream_with_body_cap(
    client: httpx.AsyncClient,
    method: HttpMethod,
    url: str,
    params: Optional[Dict[str, Any]],
    request_kwargs: Dict[str, Any],
    max_body_bytes: Optional[int],
) -> Optional[Response]:
    """Issue one request and read its body with a size cap.

    `params` comes apart from `url`, which is logged: it can hold an API key.

    Returns a Response object, or None if the body exceeds `max_body_bytes`
    (either declared via Content-Length or observed during streaming).
    Caps when `max_body_bytes is None` are disabled — caller opts out.
    """
    async with client.stream(method, _with_params(url, params), **request_kwargs) as resp:
        if max_body_bytes is not None:
            cl = resp.headers.get("content-length")
            if cl:
                try:
                    if int(cl) > max_body_bytes:
                        logger.warning(
                            f"Response body Content-Length={cl} exceeds cap "
                            f"{max_body_bytes} — aborting download. URL: {url}"
                        )
                        return None
                except ValueError:
                    pass

        body = bytearray()
        async for chunk in resp.aiter_bytes():
            body.extend(chunk)
            if max_body_bytes is not None and len(body) > max_body_bytes:
                logger.warning(
                    f"Response body exceeded cap {max_body_bytes} during "
                    f"streaming — aborting download. URL: {url}"
                )
                return None

        body_bytes = bytes(body)
        # httpx normally decodes lazily through `.text` against
        # `resp.encoding`; we replicate that here because we own the body.
        text = _decode(body_bytes, resp.encoding or "utf-8")

        return Response(
            status_code=resp.status_code,
            headers=dict(resp.headers),
            _content=body_bytes,
            text=text,
            url=str(resp.url),
        )


async def _request(
    owner: _Owner,
    jar: CookieJar,
    url: str,
    *,
    domain: Optional[str],
    method: HttpMethod,
    headers: Optional[Headers],
    cookies: Optional[Dict[str, str]],
    params: Optional[Dict[str, Any]],
    json_data: Optional[JsonType],
    files: Optional[Dict[str, FileData]],
    data: Optional[Union[str, bytes]],
    form_data: Optional[Dict[str, Any]],
    proxy: Optional[str],
    timeout_request: int,
    max_attempt: int,
    force_response: bool,
    json_response: bool,
    json_response_check: Optional[str],
    skip_response: Optional[Union[str, list[str]]],
    exception_sleep: float,
    add_user_agent: bool,
    follow_redirects: bool,
    verify_ssl: bool,
    http2: bool,
    no_retry_status_codes: Optional[list[int]],
    jitter: float,
    max_body_bytes: Optional[int],
    retry_status_codes: Optional[list[int]],
    retry_post: bool,
    total_timeout: Optional[float],
) -> Optional[Response]:
    """What `make_request` and `AsyncRequest.request` do, with the clients of
    `owner`, and `jar` for cookies. `domain` is that of the URL if None.

    When a request is repeated is decided by `_with_retry`, the same for every
    client. What this one adds:
    - `skip_response`: a non-2xx whose body has one of the given patterns
      (string or list of strings) is not repeated.
    - `json_response=True` requires a JSON-parsable body; if
      `json_response_check` is set, the body must be an object with that
      key. A 2xx without it gives None, `force_response` or not,
      and is not repeated: the server has answered.
    - `max_body_bytes` caps the response body. A Content-Length header
      that already exceeds the cap aborts the download before reading
      any body bytes; otherwise the body is streamed and aborted as
      soon as the accumulated size crosses the cap. Body-cap rejections
      short-circuit retries — re-asking the same URL would just download
      the same oversize response. Pass `None` to disable.
    """
    if not _can_be_requested(url):
        return None
    patterns = [skip_response] if isinstance(skip_response, str) else skip_response or []

    def has_skip_pattern(response: Response) -> bool:
        return any(pattern in response.text for pattern in patterns if pattern)

    def is_expected_json(response: Response) -> bool:
        try:
            data = response.json()
        except json.JSONDecodeError:
            return False
        return not json_response_check or (isinstance(data, dict) and json_response_check in data)

    headers = headers.copy() if headers else {}
    if add_user_agent:
        headers["User-Agent"] = await _get_user_agent()
    request_kwargs = {
        "json": json_data,
        "files": {name: (filename, content, content_type)
                  for name, (filename, content, content_type) in (files or {}).items()} or None,
        "headers": headers,
        "timeout": timeout_request,
        "data": form_data or data,
        "cookies": cookies,
        "follow_redirects": follow_redirects,
    }

    async with _through(proxy, owner) as owner:
        with _domain_client(owner, _extract_domain(url) if domain is None else domain,
                            jar, http2, verify_ssl) as client:
            response = await _with_retry(
                owner,
                lambda: _stream_with_body_cap(client, method, url, params, request_kwargs, max_body_bytes),
                method=method,
                url=url,
                errors=(httpx.HTTPError, OSError, *_PERMANENT_ERRORS),
                is_permanent=lambda e: isinstance(e, _PERMANENT_ERRORS),
                max_attempt=max_attempt,
                total_timeout=total_timeout,
                exception_sleep=exception_sleep,
                jitter=jitter,
                force_response=force_response,
                no_retry_status_codes=no_retry_status_codes,
                retry_status_codes=retry_status_codes,
                retry_post=retry_post,
                is_final=has_skip_pattern,
            )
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
        exception_sleep: float = 10,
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

        `max_body_bytes` caps the response body to protect against
        accidentally OOM-ing on a multi-GB download; pass None to
        disable.
        """
        return await _request(
            self._owner,
            self._owner.cookies.setdefault(("httpx", self._verify_ssl), _AsciiCookieJar()),
            url,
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
            max_attempt=max_attempt,
            force_response=force_response,
            json_response=json_response,
            json_response_check=json_response_check,
            skip_response=skip_response,
            exception_sleep=exception_sleep,
            add_user_agent=add_user_agent,
            follow_redirects=follow_redirects,
            verify_ssl=self._verify_ssl,
            http2=self._http2,
            no_retry_status_codes=no_retry_status_codes,
            jitter=jitter,
            max_body_bytes=max_body_bytes,
            retry_status_codes=retry_status_codes,
            retry_post=retry_post,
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
    exception_sleep: float = 10,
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
    those of `_request`, the same as AsyncRequest.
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

    The cookies received are sent again within the call, after a redirect or a
    retry, and then forgotten: calls for different users do not mix. With
    `keep_cookies=True` they are kept, and shared by all the calls that pass it,
    until `close_shared_client`. For one login among many, use an AsyncRequest.

    `max_body_bytes` caps the response body (default 100 MB) to protect
    against accidentally OOM-ing on multi-GB responses from attacker-
    controlled URLs. Pass None to disable, or a larger value when
    legitimately downloading big files.
    """
    owner = _req_loop_state()
    jar = _AsciiCookieJar()
    if keep_cookies:
        jar = owner.cookies.setdefault(("httpx", verify_ssl), jar)
    return await _request(
        owner,
        jar,
        url,
        domain=None,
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
        max_attempt=max_attempt,
        force_response=force_response,
        json_response=json_response,
        json_response_check=json_response_check,
        skip_response=skip_response,
        exception_sleep=exception_sleep,
        add_user_agent=add_user_agent,
        follow_redirects=follow_redirects,
        verify_ssl=verify_ssl,
        http2=http2,
        no_retry_status_codes=no_retry_status_codes,
        jitter=jitter,
        max_body_bytes=max_body_bytes,
        retry_status_codes=retry_status_codes,
        retry_post=retry_post,
        total_timeout=total_timeout,
    )
