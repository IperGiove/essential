"""
The httpx2 clients under load, in a program that can open 1024 files, as most can.

The program is _load.py, in a process of its own: only its files count, not those of
the servers, that are in this one. The tests look at what its user sees: how many
calls failed, and whether the clients that were closed left files open.

A machine can be ten times slower than another: no test looks at how fast a load is,
only whether the calls that have to end together do.

Here are those of many domains; test_request_load_clients.py has those of many clients
and of what goes wrong in the middle, test_request_load_queues.py more calls to a site
than connections.
"""
from esuls.tests._run_load import files_for_the_servers, nobody_failed, run, sites  # noqa: F401


async def test_domains_one_after_the_other():
    async with sites(90) as (_, urls):
        assert nobody_failed(result := await run("bursts", urls=urls, domains=3, calls=12)), result


async def test_domains_one_after_the_other_through_a_proxy():
    async with sites() as (_, [proxy]):
        urls = [f"http://site{i}.test/" for i in range(90)]
        result = await run("bursts", urls=urls, domains=3, calls=12, kind="Client", proxy=proxy)
        assert nobody_failed(result), result


async def test_https_domains_at_the_same_time():
    """httpcore2 makes the connections to each of them one at a time, as the first could be
    enough for all: 20 at once to each would be 1200."""
    async with sites(60, tls=True) as (_, urls):
        result = await run("bursts", urls=urls, domains=60, calls=20, verify_ssl=False)
        assert nobody_failed(result), result


async def test_domains_that_always_have_calls_in_progress():
    async with sites(55) as (_, urls):
        assert nobody_failed(result := await run("busy", urls=urls, moving=15, calls=20)), result


async def test_long_calls_while_others_come():
    async with sites(80) as (_, urls):
        assert nobody_failed(result := await run("long_calls", urls=urls, calls=13, lasting=3)), result
