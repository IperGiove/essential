"""The curl_cffi client, with a browser's TLS fingerprint: `make_request_cffi`."""
from __future__ import annotations

from typing import Union, Optional, Dict, Any
import json
from loguru import logger

from ._response import (
    _decode,
    _DEFAULT_MAX_BODY_BYTES,
    Headers,
    HttpMethod,
    JsonType,
    Response,
    _missing,
)
from ._retry import _DEFAULT_TOTAL_TIMEOUT, _with_retry
from ._state import _Owner, _req_loop_state
from ._url import _can_be_requested, _with_params


def _get_session_cffi(owner: _Owner, verify_ssl: bool) -> Any:
    """The AsyncSession of `owner`, made the first time.

    There are two (verify on/off), so callers that opt out of TLS verification
    get a separate session from the secure default. A session keeps no cookies,
    as it is of every call: with each response it gives all those curl holds,
    and `make_request_cffi` decides.
    """
    if verify_ssl not in owner.cffi_sessions:
        from curl_cffi import CurlInfo, CurlOpt
        from curl_cffi.requests import AsyncSession, exceptions

        class Session(AsyncSession):
            def _parse_response(self, *args: Any, **kwargs: Any) -> Any:
                """The line between who calls and the server. Before the transfer
                curl_cffi raises for a mistake in the call; here it reads what
                the server sent, and fails with whatever its code runs into."""
                try:
                    return super()._parse_response(*args, **kwargs)
                except Exception as e:
                    raise exceptions.RequestException(f"answer that cannot be read: {e!r}") from e

        owner.cffi_sessions[verify_ssl] = Session(
            impersonate="chrome",
            timeout=30,
            verify=verify_ssl,
            discard_cookies=True,
            curl_infos=[CurlInfo.COOKIELIST],
            # Or a redirect could go on by FTP.
            curl_options={CurlOpt.PROTOCOLS_STR: "http,https"},
        )
    return owner.cffi_sessions[verify_ssl]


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
    keep_cookies: bool = False,
    total_timeout: Optional[float] = _DEFAULT_TOTAL_TIMEOUT,
) -> Optional[Response]:
    """HTTP client using curl_cffi for browser TLS impersonation.

    Falls back to this when standard httpx is blocked by TLS fingerprinting
    (Cloudflare, Wix, Akamai, etc.). Returns the same Response object as
    make_request for drop-in compatibility.

    Fails like `make_request`: None, or an exception for a mistake in the call.
    Retried like it too: network errors, 408, 429, 5xx and
    `retry_status_codes`; POST and PATCH only with `retry_post=True`. `params`
    are added to the query of `url` in the same way too. `timeout_request` is
    for each attempt, `total_timeout` for the whole call; None for no limit.

    The cookies received are forgotten at the end of the call, as in
    `make_request`. With `keep_cookies=True` they are kept, and so are those
    passed in `cookies`, for the next calls to this function that pass it.

    `max_body_bytes` caps the response body. Unlike `make_request`, this
    path cannot abort mid-download (curl_cffi buffers the whole response
    before returning), so the cap is enforced post-read: oversize bodies
    are rejected instead of returned. Pass None to disable.
    """
    if not _can_be_requested(url):
        return None
    if json_data is not None:
        json.dumps(json_data, allow_nan=False)  # raises as httpx does: curl_cffi would send NaN
    try:
        from curl_cffi import CurlError, CurlInfo
        from curl_cffi.requests import exceptions
        from curl_cffi.requests.cookies import Cookies, CurlMorsel
    except ImportError:
        raise _missing("curl_cffi", "scraping")
    owner = _req_loop_state()
    jar = Cookies()
    if keep_cookies:
        jar = owner.cookies.setdefault(("cffi", verify_ssl), jar)

    async def send() -> Optional[Response]:
        # At each attempt: the one before may have been closed in the meantime.
        session = _get_session_cffi(owner, verify_ssl)
        sent = Cookies(jar)
        sent.update(cookies)
        cffi_resp = await session.request(
            method=method,
            url=_with_params(url, params),
            headers=headers,
            cookies=sent,
            json=json_data,
            data=data,
            timeout=timeout_request,
        )
        if not cffi_resp.status_code:
            raise exceptions.SessionClosed("Session closed during the request.")
        for line in cffi_resp.infos[CurlInfo.COOKIELIST]:
            try:
                jar.update_cookies_from_curl([CurlMorsel.from_curl_format(line)])
            except UnicodeDecodeError:
                logger.debug(f"cookie that is not utf-8, ignored - {url}")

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
            text=_decode(content, cffi_resp.encoding),
            url=str(cffi_resp.url),
        )

    return await _with_retry(
        owner,
        send,
        method=method,
        url=url,
        errors=(CurlError, OSError),
        is_permanent=lambda e: isinstance(
            e, (exceptions.InvalidSchema, exceptions.InvalidURL, exceptions.TooManyRedirects)),
        max_attempt=max_attempt,
        total_timeout=total_timeout,
        exception_sleep=exception_sleep,
        jitter=jitter,
        force_response=force_response,
        no_retry_status_codes=no_retry_status_codes,
        retry_status_codes=retry_status_codes,
        retry_post=retry_post,
    )
