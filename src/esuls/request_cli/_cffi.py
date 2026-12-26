"""The curl_cffi client, with a browser's TLS fingerprint: `make_request_cffi`."""
from __future__ import annotations

from typing import Union, Optional, Dict, Any
import asyncio
from loguru import logger

from ._response import (
    _DEFAULT_MAX_BODY_BYTES,
    _SUCCESS_STATUS_RANGE,
    Headers,
    HttpMethod,
    JsonType,
    Response,
    _missing,
)
from ._retry import _apply_jitter
from ._state import _req_loop_state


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
) -> Optional[Response]:
    """HTTP client using curl_cffi for browser TLS impersonation.

    Falls back to this when standard httpx is blocked by TLS fingerprinting
    (Cloudflare, Wix, Akamai, etc.). Returns the same Response object as
    make_request for drop-in compatibility.

    `max_body_bytes` caps the response body. Unlike `make_request`, this
    path cannot abort mid-download (curl_cffi buffers the whole response
    before returning), so the cap is enforced post-read: oversize bodies
    are rejected instead of returned. Pass None to disable.
    """
    session = await _get_session_cffi(verify_ssl=verify_ssl)

    for attempt in range(max_attempt):
        try:
            cffi_resp = await session.request(
                method=method,
                url=url,
                headers=headers,
                cookies=cookies,
                params=params,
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

            response = Response(
                status_code=cffi_resp.status_code,
                headers=dict(cffi_resp.headers),
                _content=content,
                text=cffi_resp.text,
                url=str(cffi_resp.url),
            )

            if response.status_code not in _SUCCESS_STATUS_RANGE:
                logger.debug(
                    f"cffi request: {response.status_code} - {url} "
                    f"- attempt {attempt + 1}/{max_attempt}"
                )

                if (no_retry_status_codes
                        and response.status_code in no_retry_status_codes):
                    return response if force_response else None

                if attempt + 1 == max_attempt:
                    return response if force_response else None

                if response.status_code == 429:
                    backoff = min(120.0, exception_sleep * (2 ** attempt))
                    await asyncio.sleep(_apply_jitter(backoff, jitter))
                else:
                    await asyncio.sleep(_apply_jitter(exception_sleep, jitter))
                continue

            return response

        except Exception as e:
            logger.debug(f"cffi request error: {e} - {url} - attempt {attempt + 1}/{max_attempt}")
            if attempt + 1 == max_attempt:
                return None
            await asyncio.sleep(_apply_jitter(exception_sleep, jitter))

    return None
