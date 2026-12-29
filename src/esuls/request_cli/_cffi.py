"""The curl_cffi client, with a browser's TLS fingerprint: `make_request_cffi`."""
from __future__ import annotations

from typing import Union, Optional, Dict, Any
from urllib.parse import unquote_to_bytes
import copy
import json
import os
import re
from loguru import logger

from .._proxy import environment_proxies
from ._response import (
    _check_size,
    _DEFAULT_MAX_BODY_BYTES,
    Headers,
    HttpMethod,
    JsonType,
    Response,
    _missing,
)
from ._retry import _DEFAULT_TOTAL_TIMEOUT, Retry, _or_none, _with_retry
from ._state import _Owner, _req_loop_state, _take_cookies
from ._url import _check_url, _split_proxy, _with_params

_MAX_REQUESTS = 10  # at once, of a session


def _get_session_cffi(owner: _Owner, verify_ssl: bool) -> Any:
    """The AsyncSession of `owner`, made the first time.

    There are two (verify on/off), so callers that opt out of TLS verification
    get a separate session from the secure default. A session keeps no cookies,
    as it is of every call: with each response it gives all those curl holds,
    and `_request_cffi` decides.
    """
    if verify_ssl not in owner.cffi_sessions:
        owner.check_open()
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

        # Or a redirect could go on by FTP.
        options: Dict[CurlOpt, Union[str, bytes]] = {CurlOpt.PROTOCOLS_STR: "http,https"}
        proxy = None
        if owner.proxy:
            proxy, user, password = _split_proxy(owner.proxy)
            if user or password:
                options[CurlOpt.PROXYUSERNAME] = unquote_to_bytes(user)
                options[CurlOpt.PROXYPASSWORD] = unquote_to_bytes(password)
        owner.cffi_sessions[verify_ssl] = Session(
            impersonate="chrome",
            timeout=30,
            verify=verify_ssl,
            discard_cookies=True,
            curl_infos=[CurlInfo.COOKIELIST],
            curl_options=options,
            proxy=proxy,
            max_clients=_MAX_REQUESTS,
        )
    return owner.cffi_sessions[verify_ssl]


def _hide_proxies(text: str) -> str:
    """An error of curl without the proxies of the environment. It quotes one that
    it does not take, up to 256 bytes of text, and shows as the host what it takes
    for it, that can be a part of the password."""
    def as_shown(value: Union[str, bytes]) -> str:
        return os.fsencode(value).decode(errors="backslashreplace")

    for name, url in environment_proxies():
        url = as_shown(url)
        whole = f"'{url}'"
        before, *quoted = text.split(whole[:100])
        for rest in quoted:
            before += f"'{name}=...'" + rest[len(os.path.commonprefix([rest, whole[100:]])):]
        _, user, password = _split_proxy(url)
        parts = {user, password, *re.split("[/?#@:]", f"{user}:{password}")}
        parts |= {as_shown(unquote_to_bytes(part)) for part in parts}
        shown = "|".join(re.escape(part[:100]) + r"\S*" * (len(part) > 100)
                         for part in sorted(parts, key=len, reverse=True) if part)
        text = re.sub(rf"(?<!\w)(?:{shown})(?!\w)", "...", before, flags=re.IGNORECASE) if shown else before
    return text


async def _request_cffi(
    owner: _Owner,
    url: str,
    *,
    keep_cookies: bool,
    retry: Retry,
    method: HttpMethod = "GET",
    headers: Optional[Headers] = None,
    cookies: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
    json_data: Optional[JsonType] = None,
    data: Optional[Union[str, bytes]] = None,
    timeout_request: float = 30,
    verify_ssl: bool = True,
    max_body_bytes: Optional[int] = _DEFAULT_MAX_BODY_BYTES,
    total_timeout: Optional[float] = _DEFAULT_TOTAL_TIMEOUT,
    rate_limit: Optional[float] = None,
) -> Response:
    """A request with the session of `owner`; a RequestError if there is no response."""
    _check_url(url)
    if json_data is not None:
        json.dumps(json_data, allow_nan=False)  # raises as httpx2 does: curl_cffi would send NaN
    try:
        from curl_cffi import CurlError, CurlInfo
        from curl_cffi.requests import exceptions
        from curl_cffi.requests.cookies import Cookies, CurlMorsel
    except ImportError:
        raise _missing("curl_cffi", "scraping")
    # The cookies kept, by name, domain and path, as curl lists them.
    jar: Dict[tuple, CurlMorsel] = owner.cookies.setdefault(("cffi", verify_ssl), {}) if keep_cookies else {}

    permanent = False  # the last error

    async def send() -> Response:
        nonlocal permanent
        permanent = False
        # At each attempt: the one before may have been closed in the meantime.
        session = _get_session_cffi(owner, verify_ssl)
        sent = dict(jar)
        given = Cookies()
        given.update_cookies_from_curl(list(sent.values()))
        given.update(cookies)
        failure = None
        try:
            cffi_resp = await session.request(
                method=method,
                url=_with_params(url, params),
                headers=headers,
                cookies=given,
                json=json_data,
                data=data,
                timeout=timeout_request,
            )
        except CurlError as e:
            permanent = is_permanent(e)
            if (text := _hide_proxies(str(e))) == str(e):
                raise
            failure = copy.copy(e)
            failure.args = (text, *e.args[1:])
        if failure is not None:  # raised here, or it would have the other as its `__context__`
            raise failure
        if not cffi_resp.status_code:
            raise exceptions.SessionClosed("Session closed during the request.")
        left = {}
        for line in cffi_resp.infos[CurlInfo.COOKIELIST]:
            try:
                # Without the mark of HttpOnly, that curl_cffi does not give back.
                cookie = CurlMorsel.from_curl_format(line.removeprefix(b"#HttpOnly_"))
            except UnicodeDecodeError:
                logger.debug(f"cookie that is not utf-8, ignored - {url}")
            else:
                left[cookie.name, cookie.hostname, cookie.path] = cookie
        _take_cookies(jar, sent, left)

        content = cffi_resp.content
        _check_size(len(content), max_body_bytes, url)
        return Response._received(
            cffi_resp.status_code, dict(cffi_resp.headers), content, cffi_resp.encoding, str(cffi_resp.url))

    def is_permanent(error: Exception) -> bool:
        # InvalidSchema is for an answer that is not HTTP too: only the text says
        # which. The scheme of `url` is good, `_check_url` has seen it.
        if isinstance(error, exceptions.InvalidSchema):
            return "redirect" in str(error)
        return isinstance(error, (exceptions.InvalidURL, exceptions.TooManyRedirects))

    return await _with_retry(
        owner,
        send,
        method=method,
        url=url,
        errors=(CurlError, OSError),
        is_permanent=lambda _: permanent,
        retry=retry,
        total_timeout=total_timeout,
        rate_limit=rate_limit,
        at_once=_MAX_REQUESTS,
    )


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
    exception_sleep: Optional[float] = None,
    jitter: float = 0.1,
    verify_ssl: bool = True,
    max_body_bytes: Optional[int] = _DEFAULT_MAX_BODY_BYTES,
    retry_status_codes: Optional[list[int]] = None,
    retry_post: bool = False,
    keep_cookies: bool = False,
    total_timeout: Optional[float] = _DEFAULT_TOTAL_TIMEOUT,
    rate_limit: Optional[float] = None,
) -> Optional[Response]:
    """HTTP client using curl_cffi for browser TLS impersonation.

    Falls back to this when standard httpx2 is blocked by TLS fingerprinting
    (Cloudflare, Wix, Akamai, etc.). Returns the same Response object as
    make_request for drop-in compatibility.

    Fails like `make_request`: None, or an exception for a mistake in the call.
    Retried like it too: network errors, 408, 429, 5xx and
    `retry_status_codes`; POST and PATCH only with `retry_post=True`. `params`
    are added to the query of `url` in the same way too. `timeout_request` is
    for each attempt, `total_timeout` for the whole call; None for no limit.
    `rate_limit`, requests per second to the site, is shared with `make_request`.

    The cookies received are forgotten at the end of the call, as in
    `make_request`. With `keep_cookies=True` they are kept, and so are those
    passed in `cookies`, for the next calls to this function that pass it.

    `max_body_bytes` caps the response body. Unlike `make_request`, this
    path cannot abort mid-download (curl_cffi buffers the whole response
    before returning), so the cap is enforced post-read: oversize bodies
    are rejected instead of returned. Pass None to disable.
    """
    return await _or_none(_request_cffi(
        _req_loop_state(),
        url,
        keep_cookies=keep_cookies,
        retry=Retry(
            attempts=max_attempt,
            exception_sleep=exception_sleep,
            jitter=jitter,
            retry_status_codes=retry_status_codes or (),
            no_retry_status_codes=no_retry_status_codes or (),
            retry_post=retry_post,
        ),
        method=method,
        headers=headers,
        cookies=cookies,
        params=params,
        json_data=json_data,
        data=data,
        timeout_request=timeout_request,
        verify_ssl=verify_ssl,
        max_body_bytes=max_body_bytes,
        total_timeout=total_timeout,
        rate_limit=rate_limit,
    ), force_response)
