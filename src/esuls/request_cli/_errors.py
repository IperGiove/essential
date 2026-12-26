"""Why there is no response: what a `Client` raises, and the functions turn into None."""


class RequestError(Exception):
    """There is no response. Each reason has a type of its own, below."""


class NetworkError(RequestError):
    """The last attempt failed: no connection or a lost one, no such host, a
    certificate that is not valid, `timeout_request`, an answer that cannot be
    read, a browser that crashes. `__cause__` is the error of the library."""


class TotalTimeoutError(RequestError):
    """`total_timeout` was over, or would have been before another attempt."""


class BodyTooLargeError(RequestError):
    """The body is over `max_body_bytes`."""


class InvalidURLError(RequestError):
    """The URL cannot work, or the one it redirects to: not of http or https, no
    host, redirects without end."""


class ClientClosedError(RequestError):
    """The `Client` was closed, before the request or during it."""
