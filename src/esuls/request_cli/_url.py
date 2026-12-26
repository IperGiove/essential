"""URLs: the domain a client is pooled for, and the query."""
from __future__ import annotations

from typing import Optional, Dict, Any
from urllib.parse import unquote_plus, urlparse, urlsplit
import json

import httpx


def _extract_domain(url: str) -> str:
    """Extract domain from URL for connection pooling."""
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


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
