"""run_parallel: coroutines, or functions returning one, `limit` at a time."""
import asyncio

import pytest

from esuls import run_parallel


async def _fetch(i, delay=0.001):
    await asyncio.sleep(delay)
    return f"Data {i}"


async def test_the_readmes_example_works():
    """The README passed lambdas, and every result was a TypeError: 'function'
    object can't be awaited, returned in the list since exceptions are."""
    assert await run_parallel(
        lambda: _fetch(1), lambda: _fetch(2), lambda: _fetch(3), limit=20,
    ) == ["Data 1", "Data 2", "Data 3"]


async def test_coroutines_too_and_the_order_is_kept():
    assert await run_parallel(_fetch(1, 0.02), _fetch(2, 0.0), _fetch(3, 0.01)) == [
        "Data 1", "Data 2", "Data 3"]


async def test_functions_are_called_only_when_their_turn_comes():
    running = made = most = 0

    def task(i):
        nonlocal made
        made += 1
        assert made - done[0] <= 3          # never more than `limit` made at once

        async def go():
            nonlocal running, most
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.001)
            running -= 1
            done[0] += 1
            return i
        return go()

    done = [0]
    assert await run_parallel(*[lambda i=i: task(i) for i in range(30)], limit=3) == list(range(30))
    assert most == 3


async def test_failures_come_back_in_the_list():
    async def boom():
        raise ValueError("x")

    out = await run_parallel(lambda: _fetch(1), boom, lambda: _fetch(3))
    assert out[0] == "Data 1" and isinstance(out[1], ValueError) and out[2] == "Data 3"
    with pytest.raises(ValueError):
        await run_parallel(boom, return_exceptions=False)


async def test_nonsense_is_refused_at_once():
    with pytest.raises(ValueError, match="limit"):
        await run_parallel(lambda: _fetch(1), limit=0)
    with pytest.raises(TypeError, match="coroutines or functions"):
        await run_parallel(42)
