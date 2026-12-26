"""The curl_cffi client, with a browser's TLS fingerprint: `make_request_cffi`."""
from __future__ import annotations

from typing import Union, Optional, Dict, Any
from loguru import logger

from ._response import (
    _DEFAULT_MAX_BODY_BYTES,
    Headers,
    HttpMethod,
    JsonType,
    Response,
    _missing,
)
from ._retry import _with_retry
from ._state import _req_loop_state
from ._url import _with_params


async def _get_session_cffi(verify_ssl: bool = True) -> AsyncSession:
    """Get or create cached curl_cffi session for the current event loop.

    Two sessions are cached per loop (verify on/off) so callers that opt
    out of TLS verification get a separate session from the secure default.
    """
    state = _req_loop_state()
    async with state["cffi_lock"]:
        sessions: Dict[bool, Optional[AsyncSession]] = state["cffi_sessions"]
        if sessions[verify_ssl] is None:
            try:
                from curl_cffi.requests import AsyncSession
            except ImportError:
                raise _missing("curl_cffi", "scraping")
            sessions[verify_ssl] = AsyncSession(
                impersonate="chrome",
                timeout=30,
                verify=verify_ssl,
            )
        return sessions[verify_ssl]


async def make_request_cffi(
    url: str,
    method: HttpMethod = "GET",
    headers: Optional[Headers] = None,
    cookies: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
    json_data: Optional[JsonType] = None,
    data: Optional[Union[str, bytes]] = None,
    timeout_request: int = 30,
    max_attempt: int = 3,
    force_response: bool = False,
    no_retry_status_codes: Optional[list[int]] = None,
    exception_sleep: float = 5,
    jitter: float = 0.1,
    verify_ssl: bool = True,
    max_body_bytes: Optional[int] = _DEFAULT_MAX_BODY_BYTES,
    retry_status_codes: Optional[list[int]] = None,
    retry_post: bool = False,
) -> Optional[Response]:
    """HTTP client using curl_cffi for browser TLS impersonation.

    Falls back to this when standard httpx is blocked by TLS fingerprinting
    (Cloudflare, Wix, Akamai, etc.). Returns the same Response object as
    make_request for drop-in compatibility.

    Retried like `make_request`: network errors, 408, 429, 5xx and
    `retry_status_codes`; POST and PATCH only with `retry_post=True`. `params`
    are added to the query of `url` in the same way too.

    `max_body_bytes` caps the response body. Unlike `make_request`, this
    path cannot abort mid-download (curl_cffi buffers the whole response
    before returning), so the cap is enforced post-read: oversize bodies
    are rejected instead of returned. Pass None to disable.
    """
    session = await _get_session_cffi(verify_ssl=verify_ssl)

    async def send() -> Optional[Response]:
        cffi_resp = await session.request(
            method=method,
            url=_with_params(url, params),
            headers=headers,
            cookies=cookies,
            json=json_data,
            data=data,
            timeout=timeout_request,
        )

        content = cffi_resp.content
        if max_body_bytes is not None and len(content) > max_body_bytes:
            logger.warning(
                f"cffi response body {len(content)} exceeds cap "
                f"{max_body_bytes} — rejecting. URL: {url}"
            )
            return None

        return Response(
            status_code=cffi_resp.status_code,
            headers=dict(cffi_resp.headers),
            _content=content,
            text=cffi_resp.text,
            url=str(cffi_resp.url),
        )

    return await _with_retry(
        send,
        method=method,
        url=url,
        errors=(Exception,),
        max_attempt=max_attempt,
        exception_sleep=exception_sleep,
        jitter=jitter,
        force_response=force_response,
        no_retry_status_codes=no_retry_status_codes,
        retry_status_codes=retry_status_codes,
        retry_post=retry_post,
    )
