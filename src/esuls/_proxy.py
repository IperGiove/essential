"""The proxies of the environment, that the libraries read by themselves, and what must not be shown of them.

Out of `request_cli`, as the probe uses it too, and would load all of that."""
from __future__ import annotations

from collections.abc import Iterator
from urllib.request import getproxies
import logging
import os
import re

import httpx2


def environment_proxies() -> Iterator[tuple[str, str]]:
    """The variables with a proxy, and what they have. All: each library has its
    rule for which one it takes, of those in lowercase and in uppercase."""
    for name, url in os.environ.items():
        if url and name.lower() in ("http_proxy", "https_proxy", "all_proxy"):
            yield name, url


def proxy_error(error: Exception, name: str) -> Exception:
    """An error of httpx2 for a proxy, that can repeat it, as one of the same type that does not."""
    text = f"{name} must be a URL as http://host:port or http://user:password@host:port"
    if isinstance(error, UnicodeEncodeError):
        return UnicodeEncodeError("utf-8", "?", 0, 1, text)
    return httpx2.InvalidURL(text) if isinstance(error, httpx2.InvalidURL) else ValueError(text)


def check_environment_proxies() -> None:
    """Raise what httpx2 would, as it makes a client, for a proxy of the environment, without repeating it."""
    taken = getproxies()  # as httpx2 does
    if "*" in (host.strip() for host in taken.get("no", "").split(",")):
        return  # it does not read them
    for name, url in environment_proxies():
        if taken.get(name.lower().removesuffix("_proxy")) != url:
            continue
        error = None
        try:
            httpx2.Proxy(url if "://" in url else f"http://{url}").raw_auth
        except (httpx2.InvalidURL, ValueError) as e:
            error = proxy_error(e, name)
        # After a `/`, `?` or `#` there is still "@host:port": they are of the password, and httpx2
        # would connect to what is before them, "user:12" of "user:12/34@host:80".
        if error is None and re.search(r"[/?#].*@[^@/?#]+:\w+/?$", url.partition("://")[2] or url, re.DOTALL):
            error = httpx2.InvalidURL(
                f"{name} must be a URL as http://user:password@host:port, with / ? # of the password as %2F %3F %23")
        if error is not None:  # out of the `except`, or it would have the other as its `__context__`
            raise error


def _hide_socks_credentials(record: logging.LogRecord) -> bool:
    """httpcore2 writes in its debug log the user and the password for a SOCKS proxy."""
    record.msg = re.sub(r"auth=\(.*\)", "auth=(...)", str(record.msg), flags=re.DOTALL)
    return True


logging.getLogger("httpcore2.socks").addFilter(_hide_socks_credentials)
