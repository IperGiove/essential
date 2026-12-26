"""URLs: the domain a client is pooled for, and the query."""
from __future__ import annotations

from typing import Optional, Dict, Any
from urllib.parse import unquote_plus, urlparse, urlsplit
import json

import httpx
from loguru import logger


def _extract_domain(url: str) -> str:
    """Extract domain from URL for connection pooling."""
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _can_be_requested(url: str) -> bool:
    """Whether `url` is of http or https, with a host. If not, a warning says why.

    Every client asks it first. Left to the libraries, "http://[bad" is an
    exception for one and a failure to repeat for another, and "file:///etc/x"
    is opened by curl and Chromium: a URL can come from the page of a stranger.
    """
    if not isinstance(url, str):
        raise TypeError(f"url must be a str, not {type(url).__name__}")
    try:
        url.encode()
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            why = "not http:// or https://"
        elif not parts.hostname:
            why = "no host"
        elif parts.port == 0:  # ValueError if it is not a number, or is over 65535
            why = "port 0"
        else:
            return True
    except ValueError as e:
        why = str(e)
    logger.warning(f"Not a URL to request: {url[:200]!r}: {why}")
    return False


def _with_params(url: str, params: Optional[Dict[str, Any]]) -> str:
    """Add `params` to the query of `url`.

    Only None values are left out: 0, False and "" are sent. The query already
    in the URL stays as it is written, since a signed one is no longer valid if
    `%20` becomes `+`; of its keys, those that `params` gives again are replaced.
    """
    given = {str(k): json.dumps(v) if isinstance(v, dict) else v
             for k, v in (params or {}).items() if v is not None}
    if not given:
        return url
    parts = urlsplit(url)
    kept = [pair for pair in parts.query.split("&")
            if pair and unquote_plus(pair.partition("=")[0]) not in given]
    if added := str(httpx.QueryParams(given)):  # "" for an empty list
        kept.append(added)
    return parts._replace(query="&".join(kept)).geturl()
