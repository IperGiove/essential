"""What the clients share: the Response they return, types and constants."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, TypeAlias, Union, Dict, Any, Literal
import json

from ._errors import BodyTooLargeError

# Type definitions
JsonType: TypeAlias = Dict[str, Any]
FileData: TypeAlias = tuple[str, Union[bytes, str], str]
Headers: TypeAlias = Dict[str, str]
HttpMethod: TypeAlias = Literal["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]

_SUCCESS_STATUS_RANGE = range(200, 300)

# Default cap on response body size. Servers (or attacker-controlled URLs
# fed to make_request via user input) can otherwise hand us a multi-GB
# response that httpx2 will load fully into memory. 100 MB covers normal
# HTML/JSON/PDF/icon payloads with headroom; callers that legitimately
# need larger downloads pass `max_body_bytes` explicitly (None = unlimited).
_DEFAULT_MAX_BODY_BYTES = 100 * 1024 * 1024


def _missing(pkg: str, extra: str) -> ModuleNotFoundError:
    """Build an actionable error for a missing optional dependency."""
    return ModuleNotFoundError(
        f"esuls: '{pkg}' is required for this feature — install it with "
        f"`pip install 'esuls[{extra}]'`."
    )


def _decode(body: bytes, charset: str) -> str:
    """The text of a body. If the server names a `charset` that does not exist,
    or is not one of text, as utf-8."""
    try:
        return body.decode(charset, errors="replace")
    except (LookupError, UnicodeError):
        return body.decode("utf-8", errors="replace")


def _check_size(size: int, max_body_bytes: Optional[int], url: str) -> None:
    if max_body_bytes is not None and size > max_body_bytes:
        raise BodyTooLargeError(f"Response body of {size} bytes or more exceeds max_body_bytes={max_body_bytes} - {url}")


@dataclass(frozen=True)
class Response:
    """Immutable response object with strong typing"""
    status_code: int
    headers: Headers
    _content: bytes
    text: str
    url: str = ""  # final URL after redirects

    @classmethod
    def _received(cls, status_code: int, headers: Headers, content: bytes, charset: str, url: str) -> Response:
        """What a server sent. `text` is made when it is first read: for an image or
        a PDF, that nobody reads as text, it would stop the event loop for 30 ms a
        MB, and take up to four times the memory of the body."""
        response = object.__new__(cls)
        response.__dict__.update(status_code=status_code, headers=headers, _content=content, url=url, _charset=charset)
        return response

    def __getattr__(self, name: str) -> str:
        """Called for what is not there: `text`, until it is read."""
        if name != "text" or "_charset" not in self.__dict__:
            raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")
        text = self.__dict__["text"] = _decode(self._content, self.__dict__["_charset"])
        return text

    def __getstate__(self) -> dict[str, Any]:
        """For pickle and copy: what 0.34.1 had, that so can read it. The JSON already
        parsed is of one object only: it can be changed."""
        state = {**self.__dict__, "text": self.text}
        for private in ("_charset", "_parsed"):
            state.pop(private, None)
        return state

    @property
    def content(self) -> bytes:
        """Return the raw response body as bytes."""
        return self._content

    def json(self) -> JsonType:
        """Parse the response text as JSON. Each time: what it gives can be changed."""
        try:
            return self.__dict__.pop("_parsed")
        except KeyError:
            return json.loads(self.text)
