"""
The program of test_request_load.py: it makes a load of calls with the httpx2 clients,
and prints what its user sees of it. `python -m esuls.tests._load`, the name of a
coroutine below, and what it takes, in JSON.

It can open 1024 files, as most programs can. A call has one attempt, so that no
failure is hidden.
"""
import asyncio
import json
import os
import random
import sys
import threading
import time
from collections import Counter
from functools import partial

import httpx2
from loguru import logger

from esuls.request_cli import (
    AsyncRequest, Client, RequestError, Retry, close_domain_client, close_shared_client, make_request,
)

OPEN_FILES = 1024


def opened(kind="make_request", **options):
    """A client that stays open: what asks it a URL, and what closes it."""
    if kind == "make_request":
        return partial(make_request, max_attempt=1, **options), close_shared_client
    if kind == "Client":
        client = Client(retry=Retry(attempts=1), **options)
        return client.get, client.close
    session = AsyncRequest(**options)
    return partial(session.request, max_attempt=1), partial(session.__aexit__, None, None, None)


class Count:
    """Of the calls, and of those that failed, by reason if there is one."""

    def __init__(self):
        self.calls = 0
        self.failed = Counter()

    async def ask(self, get, url, **options):
        self.calls += 1
        try:
            if await get(url, **options) is None:
                self.failed["None"] += 1
        except RequestError as error:
            self.failed[f"{type(error).__name__}: {error}".split(" - http")[0]] += 1


async def bursts(count, urls, owners=1, domains=1, calls=20, asked=None, **client):
    """`owners` clients, that stay open. Each asks all the URLs, `domains` at a
    time, with `calls` at once for each."""
    clients = [opened(**client) for _ in range(owners)]
    for get, _ in clients:
        some = asyncio.Semaphore(domains)

        async def burst(url):
            async with some:
                await asyncio.gather(*[count.ask(get, url, **asked or {}) for _ in range(calls)])

        await asyncio.gather(*[burst(url) for url in urls])
    return [close for _, close in clients]


async def sessions(count, urls, owners, **client):
    """`owners` clients at once, each with a call at once to each URL."""
    clients = [opened(**client) for _ in range(owners)]
    await asyncio.gather(*[count.ask(get, url) for get, _ in clients for url in urls])
    return [close for _, close in clients]


async def busy(count, urls, moving, calls, **client):
    """Each domain has always some calls in progress, and `moving` bursts of `calls`
    go from one to another, until each has had one."""
    get, close = opened(**client)
    chance = random.Random(1)
    left = chance.sample(urls, len(urls))

    async def always(url):
        while left:
            await count.ask(get, f"{url}?wait={chance.uniform(0.5, 1.5):.3f}")

    async def move():
        while left:
            url = left.pop()
            await asyncio.gather(*[count.ask(get, f"{url}?wait=0.1") for _ in range(calls)])

    await asyncio.gather(*[always(url) for url in urls * 3], *[move() for _ in range(moving)])
    return [close]


async def long_calls(count, urls, calls, lasting, **client):
    """To each domain, one after the other, a call that is answered at the end, when
    `lasting` seconds have passed, and a burst."""
    get, close = opened(**client)
    long, end = [], time.monotonic() + lasting
    for url in urls:
        long.append(asyncio.create_task(count.ask(get, f"{url}?wait={max(0, end - time.monotonic()):.3f}")))
        await asyncio.gather(*[count.ask(get, url) for _ in range(calls)])
    await asyncio.gather(*long)
    return [close]


async def beside(count, silent, urls, calls, **client):
    """A call to each of `urls`, while `calls` at once wait for each of `silent`,
    that never answer. These are not counted."""
    get, close = opened(**client)
    lost = [asyncio.create_task(Count().ask(get, url)) for url in silent for _ in range(calls)]
    await asyncio.sleep(1)
    await asyncio.gather(*[count.ask(get, url, total_timeout=4) for url in urls])
    for call in lost:
        call.cancel()
    await asyncio.wait(lost)
    return [close]


async def cancelled(count, urls, calls, before=True, **client):
    """As many calls as those that stay are cancelled, each at any moment. Then all the
    domains are asked again."""
    get, close = opened(**client)
    chance = random.Random(1)
    if before:  # httpcore2 2.18.3 can lose a connection that calls share while it is made
        await asyncio.gather(*[count.ask(get, url) for url in urls])

    async def leave(url):
        call = asyncio.create_task(Count().ask(get, url))
        await asyncio.sleep(chance.uniform(0, 0.5))
        call.cancel()
        await asyncio.wait([call])

    slow = [url + "?wait=0.05" for url in urls for _ in range(calls)]
    await asyncio.gather(*[count.ask(get, url) for url in slow], *[leave(url) for url in slow])
    await asyncio.gather(*[count.ask(get, url) for url in urls for _ in range(40)])
    return [close]


async def closed(count, urls, calls):
    """The clients of the domains are closed twice, while the calls are in progress or
    wait: these have more attempts."""
    get, close = opened()
    asked = [asyncio.create_task(count.ask(get, f"{url}?wait=0.05", max_attempt=5, exception_sleep=0))
             for url in urls for _ in range(calls)]
    for _ in range(2):
        await asyncio.sleep(0.15)
        for url in urls:
            await close_domain_client(url)
    await asyncio.gather(*asked)
    return [close]


async def closed_for_good(count, urls, calls):
    get, close = opened("Client")
    asked = [asyncio.create_task(count.ask(get, url)) for url in urls for _ in range(calls)]
    await asyncio.sleep(0.3)
    await close()
    await asyncio.gather(*asked)
    return []


async def closing_that_hangs(count, urls, calls):
    """That of the clients of httpx2, one for each domain."""
    async def aclose(client):
        await asyncio.Event().wait()

    httpx2.AsyncClient.aclose = aclose
    await bursts(count, urls, domains=10, calls=calls, asked={"total_timeout": 5})
    return []


async def loops(count, urls, threads, calls):
    """The same bursts at once in some threads, each with its event loop."""
    everybody = threading.Barrier(threads)

    async def thread():
        [close] = await bursts(count, urls, calls=calls)
        await asyncio.to_thread(everybody.wait)
        await close()

    await asyncio.gather(*[asyncio.to_thread(asyncio.run, thread()) for _ in range(threads)])
    return []


async def fail_then_work(count, urls, bad, calls, **client):
    """`calls` at once to `bad`, that are not counted, and then to the URLs."""
    get, close = opened(**client)
    await asyncio.gather(*[Count().ask(get, bad) for _ in range(calls)])
    await asyncio.gather(*[count.ask(get, url) for url in urls for _ in range(calls)])
    return [close]


def open_files():
    return len(os.listdir("/dev/fd"))


async def program(load, options):
    count, most, over = Count(), 0, threading.Event()

    def watch():
        nonlocal most
        while not over.wait(0.005):
            try:
                most = max(most, open_files())
            except OSError:  # there is none left for this either
                most = OPEN_FILES

    async def tick():
        nonlocal stop
        while True:
            began = time.monotonic()
            await asyncio.sleep(0.01)
            stop = max(stop, time.monotonic() - began)

    before, stop = open_files(), 0.0
    watcher = threading.Thread(target=watch)
    watcher.start()
    ticking = asyncio.create_task(tick())
    start = time.monotonic()
    try:
        closings = await globals()[load](count, **options)
        seconds = time.monotonic() - start
    finally:
        ticking.cancel()
        over.set()
        watcher.join()
    for close in closings:
        await close()
    await asyncio.sleep(0.05)
    print(json.dumps({"calls": count.calls, "failed": count.failed.total(), "why": count.failed.most_common(3),
                      "files": most, "left": open_files() - before, "seconds": round(seconds, 2), "stop": round(stop, 2)}))


if __name__ == "__main__":
    import resource

    logger.remove()
    resource.setrlimit(resource.RLIMIT_NOFILE, (OPEN_FILES, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
    asyncio.run(program(sys.argv[1], json.loads(sys.argv[2])))
