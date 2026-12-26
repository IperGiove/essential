"""The httpx client: `make_request` and `AsyncRequest`."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import lru_cache
from http.cookiejar import CookieJar
from typing import Union, Optional, Dict, Any, AsyncContextManager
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
from ._state import _AsciiCookieJar, _close_all, _req_loop_state
from ._url import _can_be_requested, _extract_domain, _with_params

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


@dataclass
class _PooledClient:
    """The client of a domain, and what tells whether it can be closed."""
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


@asynccontextmanager
async def _domain_client(
    url: str,
    jar: CookieJar,
    http2: bool = True,
    verify_ssl: bool = True,
) -> AsyncIterator[httpx.AsyncClient]:
    """The pooled HTTP client of a domain, for one call, with `jar` for cookies.

    The pool is keyed by (domain, http2, verify_ssl) per running event loop,
    so callers that opt out of TLS verification get a separate client from
    the secure default — and clients from a previous (dead) loop are never
    reused. The client is not closed until the call leaves the context.

    `verify_ssl` defaults to True (full cert + hostname verification). Pass
    False explicitly for scraping targets with malformed certs; see
    `_create_insecure_ssl_context` for the security trade-off.
    """
    pool: Dict[str, _PooledClient] = _req_loop_state()["domain_clients"]
    cache_key = f"{_extract_domain(url)}:{'h2' if http2 else 'h1'}:{'v' if verify_ssl else 'nv'}"
    # No lock: there is no await between the look at the pool and `calls`.
    pooled = pool.get(cache_key)
    if pooled is None or pooled.client.is_closed:
        verify: ssl.SSLContext = (
            _create_secure_ssl_context() if verify_ssl
            else _create_insecure_ssl_context()
        )
        pooled = pool[cache_key] = _PooledClient(httpx.AsyncClient(
            verify=verify,
            timeout=60,
            follow_redirects=True,
            http2=http2,
            limits=_LIMITS,
        ))
    client = _with_cookies(pooled.client, jar)
    pooled.calls += 1
    try:
        await _close_idle_clients(pool)
        yield client
    finally:
        pooled.calls -= 1
        pooled.last_used = time.monotonic()
        if pool.get(cache_key) is pooled:
            pool[cache_key] = pool.pop(cache_key)  # last: the pool goes by last use
        elif not pooled.calls:
            # Taken out and closed during the call: an attempt made after that
            # has opened a connection again, and nobody else would close it.
            await _close_all([client.aclose()])


async def _close_idle_clients(pool: Dict[str, _PooledClient]) -> None:
    """Close the clients unused for `_KEEPALIVE_SECONDS`, and the least recently
    used of the others while there are more than `_MAX_DOMAIN_CLIENTS`.

    A client looks at its idle connections only when it is used: that of a
    domain never asked again would keep them for ever, one socket each.
    """
    idle = []
    while (key := next((k for k, p in pool.items() if not p.calls), None)) is not None:
        if (len(pool) <= _MAX_DOMAIN_CLIENTS
                and time.monotonic() - pool[key].last_used < _KEEPALIVE_SECONDS):
            break
        idle.append(pool.pop(key).client)
    if idle:
        await _close_all(client.aclose() for client in idle)


async def close_domain_client(url: str, http2: Optional[bool] = None) -> None:
    """Close pooled HTTP client(s) for a specific domain in the current loop.

    Closes every cached variant (verify on/off) for the requested protocol(s);
    if http2 is None, both h1 and h2 variants are closed. The cookies kept with
    `keep_cookies=True` stay until `close_shared_client`.
    """
    pool: Dict[str, _PooledClient] = _req_loop_state()["domain_clients"]
    protocols = ("h1", "h2") if http2 is None else ("h2" if http2 else "h1",)
    prefixes = tuple(f"{_extract_domain(url)}:{protocol}:" for protocol in protocols)
    closed = [pool.pop(key).client for key in list(pool) if key.startswith(prefixes)]
    await _close_all(client.aclose() for client in closed)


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


async def _run_with_retry(
    client: httpx.AsyncClient,
    *,
    method: HttpMethod,
    url: str,
    params: Optional[Dict[str, Any]],
    request_kwargs: Dict[str, Any],
    max_attempt: int,
    total_timeout: Optional[float],
    exception_sleep: float,
    jitter: float,
    force_response: bool,
    no_retry_status_codes: Optional[list[int]],
    json_response: bool,
    json_response_check: Optional[str],
    skip_response: Optional[Union[str, list[str]]],
    max_body_bytes: Optional[int] = _DEFAULT_MAX_BODY_BYTES,
    retry_status_codes: Optional[list[int]] = None,
    retry_post: bool = False,
) -> Optional[Response]:
    """Execute an HTTP request for `make_request` and `AsyncRequest.request`,
    which differ only in how they obtain the `client`.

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
    patterns = [skip_response] if isinstance(skip_response, str) else skip_response or []

    def has_skip_pattern(response: Response) -> bool:
        return any(pattern in response.text for pattern in patterns if pattern)

    def is_expected_json(response: Response) -> bool:
        try:
            data = response.json()
        except json.JSONDecodeError:
            return False
        return not json_response_check or (isinstance(data, dict) and json_response_check in data)

    response = await _with_retry(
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


def _build_request_kwargs(
    *,
    json_data: Optional[JsonType],
    files: Optional[Dict[str, FileData]],
    headers: Headers,
    timeout_request: int,
    request_data: Optional[Union[str, bytes, Dict[str, Any]]],
    cookies: Optional[Dict[str, str]],
    follow_redirects: bool,
) -> Dict[str, Any]:
    """Bundle the per-call kwargs that make_request and AsyncRequest forward
    to httpx.AsyncClient.request. Centralised so both wrappers stay in sync.
    """
    files_dict = None
    if files:
        files_dict = {
            field_name: (filename, content, content_type)
            for field_name, (filename, content, content_type) in files.items()
        }
    return {
        "json": json_data,
        "files": files_dict,
        "headers": headers,
        "timeout": timeout_request,
        "data": request_data,
        "cookies": cookies,
        "follow_redirects": follow_redirects,
    }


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
        # Client-level config baked into the persistent AsyncClient.
        # Default: full TLS verification. Pass verify_ssl=False explicitly
        # only for scraping targets with malformed/self-signed certs —
        # MUST NOT be used on routes that carry credentials.
        self._verify: ssl.SSLContext = (
            _create_secure_ssl_context() if verify_ssl
            else _create_insecure_ssl_context()
        )
        self._http2 = http2
        self._client: Optional[httpx.AsyncClient] = None
        self._cookies = _AsciiCookieJar()

    async def _ensure_client(self) -> httpx.AsyncClient:
        """Lazily create the persistent client on first use."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                verify=self._verify,
                http2=self._http2,
                cookies=self._cookies,
                follow_redirects=True,
                limits=_LIMITS,
            )
        return self._client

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
        if not _can_be_requested(url):
            return None
        one_shot: Optional[httpx.AsyncClient] = None
        try:
            if proxy:
                one_shot = httpx.AsyncClient(
                    verify=self._verify,
                    timeout=timeout_request,
                    follow_redirects=follow_redirects,
                    proxy=proxy,
                    http2=self._http2,
                    cookies=self._cookies,
                    limits=_LIMITS,
                )
                client = one_shot
            else:
                client = await self._ensure_client()

            request_headers = dict(headers or {})
            if add_user_agent:
                request_headers["User-Agent"] = await _get_user_agent()

            request_data = form_data if form_data else data

            return await _run_with_retry(
                client,
                method=method,
                url=url,
                params=params,
                request_kwargs=_build_request_kwargs(
                    json_data=json_data,
                    files=files,
                    headers=request_headers,
                    timeout_request=timeout_request,
                    request_data=request_data,
                    cookies=cookies,
                    follow_redirects=follow_redirects,
                ),
                max_attempt=max_attempt,
                total_timeout=total_timeout,
                exception_sleep=exception_sleep,
                jitter=jitter,
                force_response=force_response,
                no_retry_status_codes=no_retry_status_codes,
                json_response=json_response,
                json_response_check=json_response_check,
                skip_response=skip_response,
                max_body_bytes=max_body_bytes,
                retry_status_codes=retry_status_codes,
                retry_post=retry_post,
            )
        finally:
            if one_shot:
                await one_shot.aclose()

    async def __aenter__(self) -> 'AsyncRequest':
        """Context manager entry. Client is created lazily on first request."""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        """Context manager exit. Closes the persistent client if open."""
        if self._client:
            await self._client.aclose()
            self._client = None
        self._cookies.clear()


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
    delegated to `_run_with_retry` so they stay identical to AsyncRequest.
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
    if not _can_be_requested(url):
        return None
    jar = _req_loop_state()["cookies"][verify_ssl] if keep_cookies else _AsciiCookieJar()
    client_of_call: AsyncContextManager[httpx.AsyncClient]
    if proxy:
        client_of_call = httpx.AsyncClient(
            verify=(_create_secure_ssl_context() if verify_ssl
                    else _create_insecure_ssl_context()),
            timeout=timeout_request,
            follow_redirects=follow_redirects,
            proxy=proxy,
            http2=http2,
            cookies=jar,
            limits=_LIMITS,
        )
    else:
        client_of_call = _domain_client(url, jar, http2=http2, verify_ssl=verify_ssl)

    async with client_of_call as client:
        request_headers = headers.copy() if headers else {}
        if add_user_agent:
            request_headers["User-Agent"] = await _get_user_agent()

        request_data = form_data if form_data else data

        return await _run_with_retry(
            client,
            method=method,
            url=url,
            params=params,
            request_kwargs=_build_request_kwargs(
                json_data=json_data,
                files=files,
                headers=request_headers,
                timeout_request=timeout_request,
                request_data=request_data,
                cookies=cookies,
                follow_redirects=follow_redirects,
            ),
            max_attempt=max_attempt,
            total_timeout=total_timeout,
            exception_sleep=exception_sleep,
            jitter=jitter,
            force_response=force_response,
            no_retry_status_codes=no_retry_status_codes,
            json_response=json_response,
            json_response_check=json_response_check,
            skip_response=skip_response,
            max_body_bytes=max_body_bytes,
            retry_status_codes=retry_status_codes,
            retry_post=retry_post,
        )
