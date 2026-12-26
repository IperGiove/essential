"""When a request is repeated, and after how long: one rule for every client."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection
from typing import Optional
import asyncio
import random
from loguru import logger

from ._response import _SUCCESS_STATUS_RANGE, Response
from ._state import _Owner

# Answers that can change when the same request is sent again: a timeout, a
# rate limit, a server in trouble. Any other (404, 403, a redirect that was not
# followed) would come back the same.
_RETRY_STATUS_CODES = frozenset({408, 429, *range(500, 600)})

# Sent twice, these can act twice: after a 500 or a lost connection nobody
# knows whether the first one was carried out.
_SENT_ONCE_METHODS = frozenset({"POST", "PATCH"})

# Seconds a whole call can last, for who does not say.
_DEFAULT_TOTAL_TIMEOUT = 300.0


def _apply_jitter(delay: float, jitter: float) -> float:
    """Add random jitter to delay to prevent thundering herd."""
    if jitter <= 0:
        return delay
    return delay + random.uniform(0, delay * jitter)


async def _with_retry(
    owner: _Owner,
    send: Callable[[], Awaitable[Optional[Response]]],
    *,
    method: str,
    url: str,
    errors: tuple[type[Exception], ...],
    is_permanent: Callable[[Exception], bool],
    max_attempt: int,
    total_timeout: Optional[float],
    exception_sleep: float,
    jitter: float,
    force_response: bool,
    no_retry_status_codes: Optional[Collection[int]] = None,
    retry_status_codes: Optional[Collection[int]] = None,
    retry_post: bool = False,
    is_final: Optional[Callable[[Response], bool]] = None,
) -> Optional[Response]:
    """Call `send` until it gives a good answer, at most `max_attempt` times.

    `send` makes one attempt, with what belongs to `owner`: it returns the
    Response, or None to give up at once (a body over the cap would be over it
    again).

    - Repeated: `errors`, those of the network, except the ones no attempt can
      solve, that `is_permanent` recognizes; the statuses in
      `_RETRY_STATUS_CODES` and in `retry_status_codes`, except those in
      `no_retry_status_codes`.
    - Not repeated: any other status, and a failure that `is_final` recognizes.
    - Any other exception is a mistake, in the call or here, and is raised.
    - POST and PATCH are sent once, whatever happens, unless `retry_post`.
    - Between attempts it sleeps `exception_sleep`; on 429 that doubles each
      time, up to 120 s. Every sleep is jittered.
    - It all lasts `total_timeout` seconds at most, None for no limit: an
      attempt still running is cancelled, and a wait that would end later is
      not started. The timeouts of the clients are not enough: that of httpx is
      for each read, and a server that sends a byte at a time never ends.
    - If `owner` is closed, the attempt in progress ends like one that lost its
      connection.
    - After a failure it returns None or, with `force_response`, the last
      Response if that is what failed and it is not a 2xx. When the time is
      over, the last non-2xx Response there was.
    """
    clock = asyncio.get_running_loop().time
    deadline = None if total_timeout is None else clock() + total_timeout
    failed: Optional[Response] = None

    def out_of_time(attempt: int) -> Optional[Response]:
        # A warning: a caller that asked for many attempts would not know why
        # it got fewer.
        logger.warning(
            f"Gave up at attempt {attempt + 1}/{max_attempt}: total_timeout={total_timeout}s "
            f"is over, or would be before the next one - {url}"
        )
        return failed if force_response else None

    if method.upper() in _SENT_ONCE_METHODS and not retry_post:
        max_attempt = min(max_attempt, 1)
    repeated = _RETRY_STATUS_CODES.union(retry_status_codes or ()).difference(no_retry_status_codes or ())

    for attempt in range(max_attempt):
        last = attempt + 1 == max_attempt
        delay = exception_sleep
        limit = asyncio.timeout_at(deadline)
        try:
            async with limit:
                owner.attempts.add(limit)
                response = await send()
        except Exception as e:
            error = e
            if limit.expired():
                if limit in owner.attempts:
                    return out_of_time(attempt)
                error = ConnectionAbortedError("the client was closed during the attempt")
            if not isinstance(error, errors):
                raise
            if is_permanent(error):
                logger.warning(f"Request that cannot succeed: {type(error).__name__}: {error} - {url}")
                return None
            logger.debug(
                f"Request error: {type(error).__name__}: {error} - {url} "
                f"- attempt {attempt + 1}/{max_attempt}"
            )
            if last:
                return None
        else:
            if response is None:
                return None
            if response.status_code in _SUCCESS_STATUS_RANGE:
                return response
            logger.debug(
                f"Request: {response.status_code}\n"
                f"Attempt {attempt + 1}/{max_attempt}\n"
                f"Url: {url}\n"
                f"Response: {response.text[:1000]}"
            )
            if (last or response.status_code not in repeated
                    or (is_final is not None and is_final(response))):
                return response if force_response else None
            failed = response
            if response.status_code == 429:
                delay = min(120.0, exception_sleep * (2 ** attempt))
                logger.debug(f"Rate limited (429), backing off for {delay:.1f}s")
        finally:
            owner.attempts.discard(limit)

        wait = _apply_jitter(delay, jitter)
        if deadline is not None and clock() + wait >= deadline:
            return out_of_time(attempt)
        await asyncio.sleep(wait)

    return None
