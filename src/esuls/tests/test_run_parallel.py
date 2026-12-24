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


async def test_after_a_failure_nothing_more_starts():
    called = 0

    async def slow():
        nonlocal called
        called += 1
        await asyncio.sleep(0.01)

    async def boom():
        raise ValueError("x")

    with pytest.raises(ValueError):
        await run_parallel(boom, *[slow] * 50, limit=3, return_exceptions=False)
    await asyncio.sleep(0.05)
    assert called <= 3                  # it went on through all of them


async def test_only_limit_at_a_time_is_literal():
    alive = []

    async def look():
        alive.append(len(asyncio.all_tasks()))

    await run_parallel(*[look] * 500, limit=5)
    assert max(alive) <= 2 * 5 + 1      # one per function before, 500
    with pytest.raises(ValueError, match="whole number"):
        await run_parallel(look, limit=2.5)


async def test_each_task_has_a_context_of_its_own():
    import contextvars
    var = contextvars.ContextVar("var", default=0)

    async def add():
        var.set(var.get() + 1)
        return var.get()

    assert await run_parallel(*[add] * 5, limit=1) == [1] * 5


async def test_a_cancelled_task_is_a_result_and_a_cancelled_call_is_not():
    async def cancelled():
        raise asyncio.CancelledError()

    out = await run_parallel(cancelled, lambda: _fetch(2))
    assert isinstance(out[0], asyncio.CancelledError) and out[1] == "Data 2"
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(run_parallel(*[lambda: _fetch(1, 1)] * 9, limit=2), 0.02)
