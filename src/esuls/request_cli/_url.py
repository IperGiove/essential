"""URLs: what can be requested, the domain a client is pooled for, and the query."""
from __future__ import annotations

from collections.abc import Collection, Iterator
from typing import Optional, Dict, Any
from urllib.parse import unquote_plus, urlparse, urlsplit
import json
import os
import re

import httpx2

from ._errors import InvalidURLError


def _extract_domain(url: str) -> str:
    """Extract domain from URL for connection pooling."""
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _site(url: str) -> str:
    """Scheme, host and port, however they are written; without the credentials."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname}:{parts.port or (443 if parts.scheme == 'https' else 80)}"


def _check_url(url: str) -> None:
    """Raise InvalidURLError if `url` is not of http or https, with a host.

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
            return
    except ValueError as e:
        why = str(e)
    raise InvalidURLError(f"Not a URL to request: {url[:200]!r}: {why}")


def _split_proxy(proxy: str) -> tuple[str, str, str]:
    """The URL of a proxy without the credentials; the user; the password.

    Every client is given them apart, as the libraries can. In the URL, curl
    refuses some characters that a password can have, and shows it in the error.
    They are as written, percent-encoded or not: who sends them decodes them.
    """
    match = re.match(r"([^:/@]*://)?(?:(.*)@)?", proxy, re.DOTALL)
    assert match is not None  # it can be empty
    scheme, credentials = match.groups("")
    user, _, password = credentials.partition(":")
    return scheme.lower() + proxy[match.end():], user, password


def _check_proxy(proxy: str, schemes: Collection[str]) -> None:
    """Raise ValueError if `proxy` is not a URL of one of `schemes`, without
    repeating it: it can have a password. This one can be anything."""
    if not isinstance(proxy, str):
        raise TypeError(f"proxy must be a str, not {type(proxy).__name__}")
    server, _, _ = _split_proxy(proxy)
    try:
        proxy.encode()  # not possible with a lone surrogate, as os.environ gives for a byte that is not UTF-8
        parts = urlsplit(server)
        httpx2.URL(server)  # refuses "http://host:80\n", as in a line of a file
        good = parts.scheme in schemes and parts.hostname and parts.port != 0
    except (ValueError, httpx2.InvalidURL):
        good = False
    if not good:
        raise ValueError(f"proxy must be a URL as http://host:port, with a scheme among {', '.join(schemes)}")


def _environment_proxies() -> Iterator[tuple[str, str]]:
    """The variables with a proxy, that the libraries read by themselves, and what
    they have, which an error must not repeat. All: each library has its rule for
    which one it takes, of those in lowercase and in uppercase."""
    for name, url in os.environ.items():
        if url and name.lower() in ("http_proxy", "https_proxy", "all_proxy"):
            yield name, url


def _is_cut(proxy: str) -> bool:
    """Whether a library that is given `proxy` whole stops before the end of the
    password, and takes a part of it for the host or the port."""
    _, user, password = _split_proxy(proxy)
    return re.search(r"[/?#\x00-\x1f\x7f]", user + password) is not None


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
    if added := str(httpx2.QueryParams(given)):  # "" for an empty list
        kept.append(added)
    return parts._replace(query="&".join(kept)).geturl()
