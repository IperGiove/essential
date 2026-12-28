"""What the test_request_load*.py share: the servers, and _load.py run in a process of its own."""
import asyncio
import json
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from esuls.tests._load import OPEN_FILES
from esuls.tests._server import Server, Tunnel


async def run(load, **options):
    """What happened in the program: the `calls`, those that `failed` and `why`, the
    most `files` it had open, those `left` when its clients are closed, the `seconds`, and
    the longest `stop` of its event loop."""
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "esuls.tests._load", load, json.dumps(options), stdout=asyncio.subprocess.PIPE)
    try:
        async with asyncio.timeout(90):
            out, _ = await child.communicate()
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    assert child.returncode == 0
    return SimpleNamespace(**json.loads(out))


@pytest.fixture(autouse=True)
def files_for_the_servers():
    resource = pytest.importorskip("resource")
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard < 4 * OPEN_FILES:
        pytest.skip(f"the servers need more than {hard} open files")
    resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    yield
    resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@asynccontextmanager
async def sites(domains=1, tls=False, kind=Server, **options):
    """A server, and a URL for each of its domains."""
    server = kind(**options)
    urls = [await server.listen(tls=tls) for _ in range(domains)]
    try:
        yield server, urls
    finally:
        server.close()


@asynccontextmanager
async def proxy_to(url, **options):
    tunnel = Tunnel(int(url.rsplit(":", 1)[1].strip("/")), **options)
    try:
        yield tunnel, await tunnel.listen()
    finally:
        tunnel.close()


def nobody_failed(result):
    return (result.failed, result.left) == (0, 0)
