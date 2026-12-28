"""`Client`: the requests that share cookies and connections, and who closes them."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Dict, Literal, Optional, TypedDict, Union, Unpack
import inspect

from ._cffi import _request_cffi
from ._httpx import _request_httpx
from ._playwright import _request_playwright
from ._response import _DEFAULT_MAX_BODY_BYTES, FileData, Headers, HttpMethod, JsonType, Response
from ._retry import _DEFAULT_TOTAL_TIMEOUT, Retry
from ._state import _Owner
from ._turns import _seconds_apart
from ._url import _check_proxy

_DEFAULT_RETRY = Retry()
_REQUESTS = {"httpx": _request_httpx, "cffi": _request_cffi, "playwright": _request_playwright}
_PROXY_SCHEMES = {
    "httpx": ("http", "https", "socks5", "socks5h"),
    "cffi": ("http", "https", "socks", "socks4", "socks4a", "socks5", "socks5h"),
    "playwright": ("http", "https", "socks", "socks4", "socks5"),
}


def _check_type(name: str, value: object, expected: type) -> None:
    if not isinstance(value, expected):
        what = "dict" if expected is Mapping else expected.__name__
        raise TypeError(f"{name} must be a {what}, not {type(value).__name__}")


class RequestOptions(TypedDict, total=False):
    """What a request of a `Client` can be given. Not every kind takes them all."""
    headers: Headers
    cookies: Dict[str, str]
    params: Dict[str, Any]
    json_data: JsonType
    data: Union[str, bytes]
    form_data: Dict[str, Any]
    files: Dict[str, FileData]
    add_user_agent: bool
    follow_redirects: bool
    wait_seconds: float
    # Instead of those of the client, for this request.
    retry: Retry
    timeout_request: float
    total_timeout: Optional[float]
    max_body_bytes: Optional[int]


class Client:
    """Requests that share cookies and connections, or a browser, from the
    first one to the end of the `async with`:

        async with Client() as client:
            page = await client.get("https://example.com")

    A request returns the `Response`, whatever its status: check `status_code`.
    It raises a `RequestError` only if there is none, of the type that says why;
    a mistake in the call raises TypeError or ValueError.

    `kind` is what makes the requests: "httpx"; "cffi", curl_cffi with the TLS
    fingerprint of a browser; "playwright", Chromium, for the pages that need
    JavaScript, GET only.

    `retry` says what is repeated. `total_timeout` is how many seconds a request
    can last, waits and attempts included, None for no limit; `timeout_request`
    is for one attempt, and by default it is 60, 30 or 15 by kind.
    `rate_limit` is how many requests per second go to each site, at most: 50 is
    one every 20 ms, and 0.2 one every 5 s. With it no more than 20 are in progress
    for a site, 10 with "cffi". The wait counts in `total_timeout`.
    `verify_ssl=False` accepts any certificate: never with secrets.
    """

    def __init__(
        self,
        kind: Literal["httpx", "cffi", "playwright"] = "httpx",
        *,
        proxy: Optional[str] = None,
        verify_ssl: bool = True,
        http2: bool = True,
        retry: Retry = _DEFAULT_RETRY,
        timeout_request: Optional[float] = None,
        total_timeout: Optional[float] = _DEFAULT_TOTAL_TIMEOUT,
        max_body_bytes: Optional[int] = _DEFAULT_MAX_BODY_BYTES,
        rate_limit: Optional[float] = None,
    ) -> None:
        if kind not in _REQUESTS:
            raise ValueError(f"kind must be one of {', '.join(_REQUESTS)}, not {kind!r}")
        if proxy is not None:
            _check_proxy(proxy, _PROXY_SCHEMES[kind])
        _seconds_apart(rate_limit)  # a wrong one is an error here
        self.kind = kind
        self._request = _REQUESTS[kind]
        self._takes = RequestOptions.__optional_keys__ & inspect.signature(self._request).parameters.keys()
        self._options: Dict[str, Any] = {
            "verify_ssl": verify_ssl, "retry": retry, "total_timeout": total_timeout, "max_body_bytes": max_body_bytes,
            "rate_limit": rate_limit}
        if kind == "httpx":
            self._options["http2"] = http2
        elif not http2:
            raise ValueError("http2 is of httpx only")
        if timeout_request is not None:
            self._options["timeout_request"] = timeout_request
        self._owner = _Owner(proxy)

    async def request(self, url: str, method: HttpMethod = "GET", **options: Unpack[RequestOptions]) -> Response:
        """Make a request, repeated as `retry` says."""
        if wrong := options.keys() - self._takes:
            if of_all := wrong & self._options.keys():
                raise TypeError(f"{', '.join(sorted(of_all))}: for the constructor of the client, not for a request")
            raise TypeError(f"a client of kind {self.kind} does not take {', '.join(sorted(wrong))}")
        given: Dict[str, Any] = {**self._options, **options}
        _check_type("method", method, str)
        _check_type("retry", given["retry"], Retry)
        for name in ("headers", "cookies", "params", "form_data", "files"):
            if given.get(name) is not None:
                _check_type(name, given[name], Mapping)
        if given["retry"].attempts < 1:
            raise ValueError("attempts must be 1 at least")
        return await self._request(self._owner, url, method=method, keep_cookies=True, **given)

    async def get(self, url: str, **options: Unpack[RequestOptions]) -> Response:
        return await self.request(url, "GET", **options)

    async def post(self, url: str, **options: Unpack[RequestOptions]) -> Response:
        return await self.request(url, "POST", **options)

    async def close(self) -> None:
        """End the requests in progress, with ClientClosedError, close
        everything and forget the cookies. The client cannot be used again."""
        await self._owner.close(for_good=True)

    async def __aenter__(self) -> Client:
        return self

    async def __aexit__(self, *_) -> None:
        await self.close()
