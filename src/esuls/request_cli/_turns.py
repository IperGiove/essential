"""`rate_limit`: when each request can go to its site."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from itertools import islice
from typing import Optional
import asyncio
import math


# The turn of a request comes at most so long before it could be written, see `write`: it waits with a
# connection, that the site can close, and a POST is not sent again. Not less, as the connections do not
# take all the same time, and the request that finds its moment gone waits for the next one.
_HELD_SECONDS = 0.1


def _seconds_apart(rate_limit: Optional[float]) -> Optional[float]:
    """The distance between two requests; None if there is no limit."""
    if rate_limit is None:
        return None
    if isinstance(rate_limit, bool) or not isinstance(rate_limit, (int, float)):
        raise TypeError(f"rate_limit must be a number, not {type(rate_limit).__name__}")
    apart = 1 / rate_limit if rate_limit > 0 else 0
    if not 0 < apart < math.inf:  # infinite for 5e-324 too, and 0 for 10 ** 400
        raise ValueError("rate_limit must be over 0, and so must 1 / rate_limit, both finite")
    return apart


@dataclass(eq=False)
class _Site:
    last: float = -math.inf  # when its last request went, in the time of the event loop
    running: int = 0         # the attempts in progress
    # The calls that wait, with how many attempts they want in progress at most, their own included.
    waiting: OrderedDict[asyncio.Future, int] = field(default_factory=OrderedDict)
    seconds: float = 0.0     # the distances of all those in `waiting`
    # Seconds after its last request it is forgotten: the longest distance asked so far, as the next
    # call can want it from that request, whatever the last one wanted.
    kept: float = 60.0
    apart: float = math.inf  # the distance that its last request asked

    def wake(self) -> None:
        """The first of those that wait, if there is a place for it."""
        first, at_once = next(iter(self.waiting.items()), (None, 0))
        if first is not None and self.running < at_once and not first.done():
            first.set_result(None)


class _Turns:
    """Of the requests with a `rate_limit`. First come, first served.

    Of the calls that wait for a site, the first one waits for a place, as an attempt in progress
    ends, and then for its distance from the last request; and it wakes the next one when it goes or
    leaves. So each turn wakes one call, and one that is cancelled leaves no hole. Without the places,
    the requests whose turn has come wait for a connection of a site that hangs, and then go together.

    It is not an asyncio.Lock for each site, that looks for who leaves in the whole queue: 10,000 calls
    cancelled stop the event loop for 1 s.
    """

    def __init__(self) -> None:
        self.sites: OrderedDict[str, _Site] = OrderedDict()

    async def enter(self, name: str, apart: float, at_once: int, deadline: Optional[float]) -> None:
        """Return when an attempt can go to the site, that has less than `at_once`, `apart` seconds
        after the last one. The place is given back with `leave`. If the turn is after `deadline`
        it is a TimeoutError at once, with how many seconds from now."""
        clock = asyncio.get_running_loop().time

        def turn() -> float:
            site = self.sites.get(name)
            return clock() if site is None else max(clock(), site.last + site.seconds + apart)

        if deadline is not None and turn() >= deadline:
            await asyncio.sleep(0)  # the calls that have just been cancelled leave now
            if turn() >= deadline:
                raise TimeoutError(turn() - clock())
        for other, site in list(islice(self.sites.items(), 2)):  # two for each that comes: they do not grow
            self.sites.move_to_end(other)
            if not site.running and not site.waiting and site.last + site.kept <= clock():
                del self.sites[other]
        site = self.sites.setdefault(name, _Site())
        site.kept = max(site.kept, apart)
        place = asyncio.get_running_loop().create_future()
        site.waiting[place] = at_once
        site.seconds += apart
        try:
            site.wake()
            await place
            while (left := max(site.last, self._written(name) - _HELD_SECONDS) + apart - clock()) > 0:
                await asyncio.sleep(left)
            site.last, site.apart = clock(), apart
            site.running += 1
        finally:
            del site.waiting[place]
            site.seconds -= apart
            site.wake()

    def leave(self, name: str) -> None:
        site = self.sites[name]
        site.running -= 1
        site.wake()

    def _written(self, name: str) -> float:
        """When the last one is written to the site, of the requests that have gone to `write`."""
        written = self.sites.get(f"{name} written", _Site())
        return written.last + written.seconds

    async def write(self, name: str, apart: float) -> None:
        """Return when a request, that has had its turn and now has its connection, can be written:
        `apart` seconds after the last one written to the site. The turns are not enough, as many that
        wait for a connection can get it together. Nor are they the same moments: a request that takes
        its time to connect would use two, and a site that closes every connection get half of them."""
        # Not its own distance, if another with a shorter one came after it, and has been written first.
        apart = min(apart, self.sites[name].apart)
        await self.enter(f"{name} written", apart, 1, None)
        self.leave(f"{name} written")
