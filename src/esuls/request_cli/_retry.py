"""When a request is repeated, and after how long: one rule for every client."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from functools import partial
from typing import Optional, Union
import asyncio
import math
import random
import time
from loguru import logger

from ._errors import InvalidURLError, NetworkError, RequestError, TotalTimeoutError
from ._response import _SUCCESS_STATUS_RANGE, Response
from ._state import _Owner
from ._turns import _seconds_apart
from ._url import _site

# Answers that can change when the same request is sent again: a timeout, a
# rate limit, a server in trouble. Any other (404, 403, a redirect that was not
# followed) would come back the same.
_RETRY_STATUS_CODES = frozenset({408, 429, *range(500, 600)})

# Sent twice, these can act twice: after a 500 or a lost connection nobody
# knows whether the first one was carried out.
_SENT_ONCE_METHODS = frozenset({"POST", "PATCH"})

# Seconds before the second attempt, the third and so on, the last one for all
# the others: when neither the caller nor the server says.
_WAITS = (2.0, 4.0, 8.0, 10.0)

# Seconds a whole call can last, for who does not say.
_DEFAULT_TOTAL_TIMEOUT = 300.0


@dataclass(frozen=True)
class Retry:
    """When a request is repeated.

    Network errors, 408, 429 and 5xx are, up to `attempts` times, the first one
    included. POST and PATCH are sent once, as they could act twice, unless
    `retry_post`: pass it when repeating is harmless (a search, a query).
    """
    attempts: int = 3
    exception_sleep: Optional[float] = None     # seconds between attempts, after a 429 they double, up to 120; or
    #                                             `Retry-After` if it asks for more. None: `Retry-After`, and
    #                                             without it 2, 4, 8, then 10
    jitter: float = 0.1                         # up to this part more, at random
    retry_status_codes: Collection[int] = ()    # repeated too
    no_retry_status_codes: Collection[int] = ()
    retry_post: bool = False
    skip_response: Union[str, Collection[str]] = ()  # a failure whose body has one of these is not


def _apply_jitter(delay: float, jitter: float) -> float:
    """Add random jitter to delay to prevent thundering herd."""
    if jitter <= 0:
        return delay
    return delay + random.uniform(0, delay * jitter)


def _seconds(date: str) -> Optional[float]:
    """The time of a date of HTTP; None if it is not valid."""
    try:
        parsed = parsedate_to_datetime(date)
    except (ValueError, OverflowError):
        return None
    return parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).timestamp()


def _retry_after(response: Response) -> float:
    """The seconds the server asks to wait, with a number or a date; 0 if it does
    not, or if that is not valid or is past. The date is of its clock, that can be
    far from ours: the time there is in `Date`, plus the seconds in `Age` if a cache
    had the answer."""
    value = response.headers.get("retry-after", "")
    try:
        wait = float(value)
    except ValueError:
        until, sent = _seconds(value), _seconds(response.headers.get("date", ""))
        age = response.headers.get("age", "")
        now = time.time() if sent is None else sent + (float(age) if age.isdecimal() else 0)
        wait = 0 if until is None else until - now
    return wait if 0 < wait < math.inf else 0


async def _pause(owner: _Owner, wait: Callable[[], Awaitable[None]], deadline: Optional[float] = None) -> None:
    """Between two attempts, or before one. If `owner` is closed for good, it ends
    with a ClientClosedError; at `deadline`, with a TimeoutError."""
    owner.check_open()
    limit = asyncio.timeout_at(deadline)
    try:
        async with limit:
            owner.pauses.add(limit)
            await wait()
    except TimeoutError:
        owner.check_open()
        raise
    finally:
        owner.pauses.discard(limit)


async def _with_retry(
    owner: _Owner,
    send: Callable[[], Awaitable[Response]],
    *,
    method: str,
    url: str,
    errors: tuple[type[Exception], ...],
    is_permanent: Callable[[Exception], bool],
    retry: Retry,
    total_timeout: Optional[float],
    rate_limit: Optional[float],
    at_once: int,
    client: str = "",
) -> Response:
    """The response of the last attempt, whatever its status; a RequestError if
    it had none.

    `send` makes one attempt, with what belongs to `owner`, and `client` is the
    key of the one it uses, if it is of a domain. `at_once` is how many attempts
    to a site its client can send together.

    - Repeated: `errors`, those of the network, except the ones no attempt can
      solve, that `is_permanent` recognizes; the statuses in
      `_RETRY_STATUS_CODES` and in `retry_status_codes`, except those in
      `no_retry_status_codes`.
    - Not repeated: any other status, and a failure whose body has one of the
      texts in `skip_response`.
    - Any other exception is a RequestError of `send`, or a mistake, in the call
      or here, and is raised.
    - POST and PATCH are sent once, whatever happens, unless `retry_post`.
    - Between attempts it sleeps what `Retry` says. Every sleep is jittered.
    - With a `rate_limit` each attempt waits its turn, one of so many per second to
      the site of `url` for all those that share the turns of `owner`, and no more
      than `at_once` are in progress.
    - It all lasts `total_timeout` seconds at most, None for no limit: an
      attempt still running is cancelled, and a wait that would end later is
      not started. The timeouts of the clients are not enough: that of httpx2 is
      for each read, and a server that sends a byte at a time never ends. The
      response is then the last there was, even if an attempt after it had none.
    - If `owner`, or that client, is closed, the attempt in progress ends like one that lost its
      connection; if it is for good, it all ends with a ClientClosedError.
    """
    apart = _seconds_apart(rate_limit)
    site = "" if apart is None else _site(url)
    clock = asyncio.get_running_loop().time
    deadline = None if total_timeout is None else clock() + total_timeout
    attempts = retry.attempts
    if method.upper() in _SENT_ONCE_METHODS and not retry.retry_post:
        attempts = min(attempts, 1)
    repeated = _RETRY_STATUS_CODES.union(retry.retry_status_codes).difference(retry.no_retry_status_codes)
    skipped = [retry.skip_response] if isinstance(retry.skip_response, str) else retry.skip_response
    failed: Optional[Response] = None
    error: Optional[Exception] = None

    def out_of_time(attempt: int, why: str = "is over") -> Response:
        message = f"Gave up at attempt {attempt + 1}/{attempts}: total_timeout={total_timeout}s {why} - {url}"
        if failed is None:
            raise TotalTimeoutError(message) from error
        # A warning: a caller that asked for many attempts would not know why
        # it got fewer.
        logger.warning(message)
        return failed

    for attempt in range(attempts):
        if apart is not None:
            try:
                await _pause(owner, partial(owner.turns.enter, site, apart, at_once, deadline), deadline)
            except TimeoutError as e:
                why = f"would be over before its turn, in {e.args[0]:.0f}s" if e.args else "is over before its turn"
                return out_of_time(attempt, f"{why}, with rate_limit={rate_limit}")
        last = attempt + 1 == attempts
        delay = _WAITS[min(attempt, len(_WAITS) - 1)] if retry.exception_sleep is None else retry.exception_sleep
        limit = asyncio.timeout_at(deadline)
        try:
            async with limit:
                owner.limits[limit] = client
                response = await send()
        except Exception as e:
            if limit.expired() and limit in owner.limits:
                return out_of_time(attempt)
            owner.check_open()
            error = ConnectionAbortedError("the client was closed during the attempt") if limit.expired() else e
            if not isinstance(error, errors):
                raise
            what = f"{type(error).__name__}: {error} - {url}"
            if is_permanent(error):
                raise InvalidURLError(f"Request that cannot succeed: {what}") from error
            logger.debug(f"Request error: {what} - attempt {attempt + 1}/{attempts}")
            if last:
                raise NetworkError(what) from error
        else:
            if response.status_code in _SUCCESS_STATUS_RANGE:
                return response
            logger.debug(
                f"Request: {response.status_code}\n"
                f"Attempt {attempt + 1}/{attempts}\n"
                f"Url: {url}\n"
                f"Response: {response.text[:1000]}"
            )
            if (last or response.status_code not in repeated
                    or any(text in response.text for text in skipped if text)):
                return response
            failed = response
            if response.status_code == 429 and retry.exception_sleep is not None:
                delay = min(120.0, delay * 2 ** min(attempt, 1000))  # 2 ** 1024 is too large for a float
            if asked := _retry_after(response):
                logger.debug(f"The server asks to wait {asked:.1f}s")
                delay = asked if retry.exception_sleep is None else max(asked, delay)
        finally:
            owner.limits.pop(limit, None)
            if apart is not None:
                owner.turns.leave(site)

        wait = _apply_jitter(delay, retry.jitter)
        if deadline is not None and clock() + wait >= deadline:
            return out_of_time(attempt, f"would be over before the next one, in {wait:.0f}s")
        await _pause(owner, partial(asyncio.sleep, wait))

    raise NetworkError(f"No attempt was made: {attempts} asked - {url}")


async def _or_none(request: Awaitable[Response], force_response: bool) -> Optional[Response]:
    """What the functions return: None if there is no response, with the reason
    in the log, and for one that is not a 2xx unless `force_response`."""
    try:
        response = await request
    except NetworkError:
        return None  # each attempt is in the log already
    except RequestError as e:
        logger.warning(str(e))
        return None
    if force_response or response.status_code in _SUCCESS_STATUS_RANGE:
        return response
    return None
