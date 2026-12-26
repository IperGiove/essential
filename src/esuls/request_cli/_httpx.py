"""The httpx client: `make_request` and `AsyncRequest`."""
from __future__ import annotations

from functools import lru_cache
from typing import Union, Optional, Dict, Any, AsyncContextManager
from urllib.parse import urlparse
import asyncio
import json
import ssl
import threading
from loguru import logger
import httpx

from ._response import (
    _DEFAULT_MAX_BODY_BYTES,
    _SUCCESS_STATUS_RANGE,
    FileData,
    Headers,
    HttpMethod,
    JsonType,
    Response,
)
from ._retry import _apply_jitter
from ._state import _req_loop_state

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


def _extract_domain(url: str) -> str:
    """Extract domain from URL for connection pooling."""
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


async def _get_domain_client(
    url: str,
    http2: bool = True,
    verify_ssl: bool = True,
) -> httpx.AsyncClient:
    """Get or create HTTP client for a specific domain with connection pooling.

    The pool is keyed by (domain, http2, verify_ssl) per running event loop,
    so callers that opt out of TLS verification get a separate client from
    the secure default — and clients from a previous (dead) loop are never
    reused.

    `verify_ssl` defaults to True (full cert + hostname verification). Pass
    False explicitly for scraping targets with malformed certs; see
    `_create_insecure_ssl_context` for the security trade-off.
    """
    state = _req_loop_state()
    domain = _extract_domain(url)
    cache_key = f"{domain}:{'h2' if http2 else 'h1'}:{'v' if verify_ssl else 'nv'}"
    async with state["client_lock"]:
        clients: Dict[str, httpx.AsyncClient] = state["domain_clients"]
        if cache_key not in clients or clients[cache_key].is_closed:
            verify: ssl.SSLContext = (
                _create_secure_ssl_context() if verify_ssl
                else _create_insecure_ssl_context()
            )
            clients[cache_key] = httpx.AsyncClient(
                verify=verify,
                timeout=60,
                follow_redirects=True,
                http2=http2,
                limits=httpx.Limits(
                    max_connections=20,
                    max_keepalive_connections=10,
                    keepalive_expiry=30.0
                )
            )
        return clients[cache_key]


async def close_domain_client(url: str, http2: Optional[bool] = None) -> None:
    """Close pooled HTTP client(s) for a specific domain in the current loop.

    Closes every cached variant (verify on/off) for the requested protocol(s);
    if http2 is None, both h1 and h2 variants are closed.
    """
    state = _req_loop_state()
    domain = _extract_domain(url)
    async with state["client_lock"]:
        clients: Dict[str, httpx.AsyncClient] = state["domain_clients"]
        if http2 is None:
            prefixes = (f"{domain}:h1:", f"{domain}:h2:")
        else:
            prefixes = (f"{domain}:{'h2' if http2 else 'h1'}:",)

        keys_to_close = [
            k for k in list(clients.keys())
            if k.startswith(prefixes)
        ]

        for key in keys_to_close:
            if not clients[key].is_closed:
                await clients[key].aclose()
            del clients[key]


async def _stream_with_body_cap(
    client: httpx.AsyncClient,
    method: HttpMethod,
    url: str,
    request_kwargs: Dict[str, Any],
    max_body_bytes: Optional[int],
) -> Optional[Response]:
    """Issue one request and read its body with a size cap.

    Returns a Response object, or None if the body exceeds `max_body_bytes`
    (either declared via Content-Length or observed during streaming).
    Caps when `max_body_bytes is None` are disabled — caller opts out.
    """
    async with client.stream(method, url, **request_kwargs) as resp:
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
        encoding = resp.encoding or "utf-8"
        try:
            text = body_bytes.decode(encoding, errors="replace")
        except LookupError:
            text = body_bytes.decode("utf-8", errors="replace")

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
    request_kwargs: Dict[str, Any],
    max_attempt: int,
    exception_sleep: float,
    jitter: float,
    force_response: bool,
    no_retry_status_codes: Optional[list[int]],
    json_response: bool,
    json_response_check: Optional[str],
    skip_response: Optional[Union[str, list[str]]],
    max_body_bytes: Optional[int] = _DEFAULT_MAX_BODY_BYTES,
) -> Optional[Response]:
    """Execute an HTTP request with retry, backoff, skip-pattern, and JSON validation.

    Single source of truth for retry semantics across `make_request` and
    `AsyncRequest.request`. Both wrappers should differ only in how they
    obtain the `client`; the retry/backoff/skip/json-validation contract
    lives here.

    Behaviour:
    - Up to `max_attempt` attempts on httpx.HTTPError, OSError, or non-2xx.
    - 429 → exponential backoff capped at 120s; other failures sleep
      `exception_sleep`. Every sleep is jittered via `_apply_jitter`.
    - `no_retry_status_codes` short-circuits retries for the listed codes.
    - `skip_response` short-circuits when the body matches one of the
      given patterns (string or list of strings).
    - `json_response=True` requires a JSON-parsable body; if
      `json_response_check` is set, that key must be present in the
      decoded body.
    - `max_body_bytes` caps the response body. A Content-Length header
      that already exceeds the cap aborts the download before reading
      any body bytes; otherwise the body is streamed and aborted as
      soon as the accumulated size crosses the cap. Body-cap rejections
      short-circuit retries — re-asking the same URL would just download
      the same oversize response. Pass `None` to disable.
    - On final failure returns None unless `force_response=True`, in
      which case the last failing Response is returned.
    """
    for attempt in range(max_attempt):
        try:
            response = await _stream_with_body_cap(
                client, method, url, request_kwargs, max_body_bytes,
            )
            if response is None:
                # Body cap hit — re-asking won't help, surface as failure.
                return None

            if response.status_code not in _SUCCESS_STATUS_RANGE:
                logger.debug(
                    f"Request: {response.status_code}\n"
                    f"Attempt {attempt + 1}/{max_attempt}\n"
                    f"Url: {url}\n"
                    f"Response: {response.text[:1000]}"
                )

                if (no_retry_status_codes
                        and response.status_code in no_retry_status_codes):
                    return response if force_response else None

                if skip_response:
                    patterns = (
                        [skip_response]
                        if isinstance(skip_response, str)
                        else skip_response
                    )
                    if patterns and any(
                        pattern in response.text
                        for pattern in patterns if pattern
                    ):
                        return response if force_response else None

                if attempt + 1 == max_attempt:
                    return response if force_response else None

                if response.status_code == 429:
                    backoff = min(120.0, exception_sleep * (2 ** attempt))
                    logger.debug(
                        f"Rate limited (429), backing off for {backoff:.1f}s"
                    )
                    await asyncio.sleep(_apply_jitter(backoff, jitter))
                else:
                    await asyncio.sleep(_apply_jitter(exception_sleep, jitter))
                continue

            if json_response:
                try:
                    response_data = response.json()
                    if json_response_check and json_response_check not in response_data:
                        if attempt + 1 == max_attempt:
                            return None
                        await asyncio.sleep(_apply_jitter(exception_sleep, jitter))
                        continue
                except json.JSONDecodeError:
                    if attempt + 1 == max_attempt:
                        return None
                    await asyncio.sleep(_apply_jitter(exception_sleep, jitter))
                    continue

            return response

        except (httpx.HTTPError, OSError) as e:
            logger.debug(f"Request error: {e} - {url} - attempt {attempt + 1}/{max_attempt}")
            if attempt + 1 == max_attempt:
                return None
            await asyncio.sleep(_apply_jitter(exception_sleep, jitter))
            continue

    return None


def _build_request_kwargs(
    *,
    params: Optional[Dict[str, Any]],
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
    if params:
        params = {k: v for k, v in params.items() if v}
    return {
        "params": params,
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

    Client-level config (verify_ssl, http2) is set at construction time.
    Passing `proxy` to a per-request call creates a one-shot client for
    that call; the persistent instance client is unaffected.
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

    async def _ensure_client(self) -> httpx.AsyncClient:
        """Lazily create the persistent client on first use."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                verify=self._verify,
                http2=self._http2,
                follow_redirects=True,
                limits=httpx.Limits(
                    max_connections=20,
                    max_keepalive_connections=10,
                    keepalive_expiry=30.0,
                ),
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
        max_attempt: int = 10,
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
    ) -> Optional[Response]:
        """Execute an HTTP request with retry/backoff against the persistent client.

        Per-call headers/cookies/proxy/timeout are applied to this call only.
        When `proxy` is set, a one-shot client is created and closed for
        that single call (the instance's persistent client is untouched).

        `max_body_bytes` caps the response body to protect against
        accidentally OOM-ing on a multi-GB download; pass None to
        disable.
        """
        one_shot: Optional[httpx.AsyncClient] = None
        try:
            if proxy:
                one_shot = httpx.AsyncClient(
                    verify=self._verify,
                    timeout=timeout_request,
                    follow_redirects=follow_redirects,
                    proxy=proxy,
                    http2=self._http2,
                    limits=httpx.Limits(
                        max_connections=20,
                        max_keepalive_connections=10,
                        keepalive_expiry=30.0,
                    ),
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
                request_kwargs=_build_request_kwargs(
                    params=params,
                    json_data=json_data,
                    files=files,
                    headers=request_headers,
                    timeout_request=timeout_request,
                    request_data=request_data,
                    cookies=cookies,
                    follow_redirects=follow_redirects,
                ),
                max_attempt=max_attempt,
                exception_sleep=exception_sleep,
                jitter=jitter,
                force_response=force_response,
                no_retry_status_codes=no_retry_status_codes,
                json_response=json_response,
                json_response_check=json_response_check,
                skip_response=skip_response,
                max_body_bytes=max_body_bytes,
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
    max_attempt: int = 10,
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
) -> Optional[Response]:
    """Execute an HTTP request via a per-domain pooled client (or a one-shot
    client when `proxy` is set). Retry/backoff/skip-pattern semantics are
    delegated to `_run_with_retry` so they stay identical to AsyncRequest.

    `max_body_bytes` caps the response body (default 100 MB) to protect
    against accidentally OOM-ing on multi-GB responses from attacker-
    controlled URLs. Pass None to disable, or a larger value when
    legitimately downloading big files.
    """
    own_client: Optional[httpx.AsyncClient] = None
    try:
        if proxy:
            ssl_context: ssl.SSLContext = (
                _create_secure_ssl_context() if verify_ssl
                else _create_insecure_ssl_context()
            )
            own_client = httpx.AsyncClient(
                verify=ssl_context,
                timeout=timeout_request,
                follow_redirects=follow_redirects,
                proxy=proxy,
                http2=http2,
                limits=httpx.Limits(
                    max_connections=20,
                    max_keepalive_connections=10,
                    keepalive_expiry=30.0,
                ),
            )
            client = own_client
        else:
            client = await _get_domain_client(url, http2=http2, verify_ssl=verify_ssl)

        request_headers = headers.copy() if headers else {}
        if add_user_agent:
            request_headers["User-Agent"] = await _get_user_agent()

        request_data = form_data if form_data else data

        return await _run_with_retry(
            client,
            method=method,
            url=url,
            request_kwargs=_build_request_kwargs(
                params=params,
                json_data=json_data,
                files=files,
                headers=request_headers,
                timeout_request=timeout_request,
                request_data=request_data,
                cookies=cookies,
                follow_redirects=follow_redirects,
            ),
            max_attempt=max_attempt,
            exception_sleep=exception_sleep,
            jitter=jitter,
            force_response=force_response,
            no_retry_status_codes=no_retry_status_codes,
            json_response=json_response,
            json_response_check=json_response_check,
            skip_response=skip_response,
            max_body_bytes=max_body_bytes,
        )
    finally:
        if own_client:
            await own_client.aclose()
