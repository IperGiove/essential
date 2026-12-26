"""HTTP request utilities with connection pooling, retry logic, and browser impersonation.

One module per kind of client: `_httpx`, `_cffi` and `_playwright`; `_client` has
the `Client` that uses any of them. What they share is in `_response` (Response,
types), `_errors`, `_retry` and `_state` (who owns the clients and the browser,
and closes them). Import from here: the modules inside are private.
"""
# curl_cffi, fake_useragent and playwright_stealth are the heavy, OPTIONAL
# transports (browser TLS impersonation / JS rendering). They are imported
# lazily inside the functions that use them, so importing this package — and the
# httpx-only `make_request` path — never pulls the ~170 MB scraping stack.
# Install them with `pip install 'esuls[scraping]'`.
from ._cffi import make_request_cffi
from ._client import Client
from ._errors import (
    BodyTooLargeError, ClientClosedError, InvalidURLError, NetworkError, RequestError, TotalTimeoutError,
)
from ._httpx import AsyncRequest, close_domain_client, make_request
from ._playwright import make_request_playwright
from ._response import FileData, Headers, HttpMethod, JsonType, Response
from ._retry import Retry
from ._state import close_shared_client

__all__ = [
    "AsyncRequest", "Client", "FileData", "Headers", "HttpMethod", "JsonType", "Response", "Retry",
    "BodyTooLargeError", "ClientClosedError", "InvalidURLError", "NetworkError", "RequestError", "TotalTimeoutError",
    "close_domain_client", "close_shared_client",
    "make_request", "make_request_cffi", "make_request_playwright",
]
