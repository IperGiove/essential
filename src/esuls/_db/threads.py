"""Work off the event loop: a file's writer thread, a thread of its own for a job
that may take long, waiting for either to the end, and the steps given to the loop
by long runs of inline calls.
"""
import _thread
import asyncio
import concurrent.futures
import contextlib
import contextvars
import functools
import queue
import threading
from collections.abc import Callable
from time import monotonic, sleep
from typing import Any


class _Guard(_thread.RLock):            # type: ignore[misc]    # it can be
    """A reentrant lock that a Ctrl-C does not leave held.

    Python looks for signals between the `__enter__` of an RLock and the `with` that gives it
    back. KeyboardInterrupt raised there left it to a thread that had gone on, and the
    others waited for it for ever: the next `close()`, or the end of the process.
    """
    __slots__ = ()

    # Whoever has the lock already does not wait for it: interrupted here, it has taken it
    # once more.
    def __enter__(self) -> bool:            # type: ignore[override]
        try:
            return self.acquire()
        except BaseException:
            if self._is_owned():            # type: ignore[attr-defined]
                self.release()
            raise

    def within(self, timeout: float) -> bool:
        """`acquire()`, for so long."""
        try:
            return self.acquire(True, timeout)
        except BaseException:
            if self._is_owned():            # type: ignore[attr-defined]
                self.release()
            raise


async def _a_step() -> None:
    """For the loop, after a write in a block: 10,000 save(conn=) held it 185 ms. Before
    it, the write went behind those that other tasks began meanwhile, or in the savepoint
    of one.

    A cancellation that comes in it is put off: the write is done, and told cancelled it
    was in the file all the same. A task that ends with the write has done what it had to;
    one that goes on is stopped at its next write in a block or at the COMMIT
    (`_stopped_here`), or where it waits (`_cancel_again`). Or here, the next time: what was
    called since has written nothing, or it would have been stopped before."""
    if _cancel_due():
        _stopped_here()
    _yielded.t = monotonic()
    task = asyncio.current_task()
    assert task is not None
    # One that came as the task ran is counted already, and raised here: a Ctrl-C, under
    # `asyncio.run()`.
    before = task.cancelling() - task._must_cancel      # type: ignore[attr-defined]
    try:
        await asyncio.sleep(0)
    except asyncio.CancelledError as e:
        put_off = _yielded.put_off
        for ended in [t for t in put_off if t.done()]:      # their loop has closed
            del put_off[ended]
        put_off[task] = before, task.cancelling(), e.args
        asyncio.get_running_loop().call_soon(_cancel_again, task)


def _of_a_scope(args: tuple) -> bool:
    """Of an anyio scope, which cancels again by itself, but for what is shielded."""
    return bool(args) and str(args[0]).startswith(
        ("Cancelled via cancel scope", "Cancelled by cancel scope"))


def _cancel_again(task: asyncio.Task) -> None:
    before, asked, args = _yielded.put_off.pop(task, (0, 0, ()))
    # Not if who cancelled took it back meanwhile, as a timeout does when it is left; nor
    # beside a newer one, which is on its way. An `asyncio.timeout()` entered since, and due
    # at its first wait, still takes it for its own.
    if before < task.cancelling() <= asked and not _of_a_scope(args):
        task.cancel(*args)
        task.uncancel()                 # asked for once


def _cancel_due() -> bool:
    """Whether a cancellation of this task was put off, and stands."""
    if not _yielded.put_off:
        return False
    task = asyncio.current_task()
    if task not in _yielded.put_off:
        return False
    return task.cancelling() > _yielded.put_off[task][0]


def _stopped_here() -> None:
    """Raise it (`_cancel_due`). Now: in a step of the loop another could come, and what
    goes out be neither's."""
    task = asyncio.current_task()
    assert task is not None
    args = _yielded.put_off[task][2]
    if _of_a_scope(args):
        import anyio
        if anyio.current_effective_deadline() > float("-inf"):
            return                      # shielded from it here
    del _yielded.put_off[task]
    raise asyncio.CancelledError(*args)


# How long inline work may keep the event loop before giving it a step (`_step_if_due`), and
# when it last did.
_YIELD_EVERY = 0.010


class _YieldClock(threading.local):
    """When this thread's loop last got a step from esuls. One per
    process let a loop in another thread reset it: this one then stopped
    yielding, 140 ms stalls."""
    t = 0.0

    def __init__(self) -> None:         # in each thread
        # The cancellations that `_a_step` has put off: the task's `cancelling()` before
        # and after, and the exception's `args`.
        self.put_off: dict[asyncio.Task, tuple[int, int, tuple]] = {}


_yielded = _YieldClock()


async def _step_if_due() -> None:
    """For the loop: point reads and short writes await nothing, so `for x in xs: await
    db.save(x)` would hold it to the end. In a write never before it has its place among the
    others: what they call in that step went in first."""
    if monotonic() - _yielded.t > _YIELD_EVERY:
        _yielded.t = monotonic()
        await asyncio.sleep(0)


def _wake(fut: asyncio.Future | None) -> None:
    if fut is not None and not fut.done():
        fut.set_result(None)


async def _own_thread_to_the_end[T](fn: Callable[..., T], *args: Any) -> T:
    """`fn(*args)` in a thread of its own (`_in_own_thread`), where a
    cancellation waits for the thread first: for work on a connection, or for
    one that waits for the disk."""
    try:
        fut = _in_own_thread(fn, *args)
        cancelled = await _wait_out(fut)
    except _CTRL_C:
        _wait_for_threads_of(asyncio.get_running_loop())
        raise
    if cancelled is not None:
        fut.exception()                 # retrieved: the cancellation wins
        raise asyncio.CancelledError(*cancelled.args)
    return fut.result()


async def _in_thread_to_the_end[T](fn: Callable[..., T], *args: Any) -> T:
    """`asyncio.to_thread`, where a cancellation waits for the thread first.

    For work on a connection that goes back to the pool afterwards: a cancelled
    `stream()` gave it back while the thread still read on it, and the next
    readers got its old snapshot."""
    fut = asyncio.get_running_loop().run_in_executor(None, functools.partial(fn, *args))
    cancelled = await _wait_out(fut)
    if cancelled is not None:
        if not fut.cancelled():
            fut.exception()             # retrieved: the cancellation wins
        raise asyncio.CancelledError(*cancelled.args)
    return fut.result()


async def _wait_out(
    fut: asyncio.Future, came: _Cancellations | None = None,
) -> asyncio.CancelledError | None:
    """Wait for `fut` even if the caller is cancelled meanwhile: a thread working on the
    writer connection cannot be stopped, and must not lose the write lock. Returns the
    cancellation, if one came, for the caller to raise one like it.
    """
    came = came or _Cancellations()
    while not fut.done():
        try:
            await asyncio.wait((fut,))
        except asyncio.CancelledError as e:
            came.add(e)
    return came.error


class _Cancellations:
    """Those that come as a task waits for something to its end, and the one to raise then.

    An anyio scope knows its own by the message, and cancels again at every step of the
    loop. Without a pause those steps left no time to the thread: 600 requests took 20-90 s,
    for 1. A `cancel()` of somebody else's among them, a timeout or a server that stops, has
    no message: raised with none, the scope lets it go on. A message that differs is of
    another scope, around the first or inside.
    """
    __slots__ = ("task", "count", "error")

    def __init__(self) -> None:
        self.task = asyncio.current_task()
        self.count = self._asked()
        self.error: asyncio.CancelledError | None = None

    def _asked(self) -> int:
        return 0 if self.task is None else self.task.cancelling()

    def add(self, e: asyncio.CancelledError) -> None:
        first, before, self.count = self.error, self.count, self._asked()
        if first is not None:
            sleep(0.001)
        # Of two in one step of the loop, the exception is the first; the task has the second.
        both = self.count - before > 1
        if not e.args or both and self.task._cancel_message is None:    # type: ignore
            self.error = asyncio.CancelledError()
        elif first is None:             # not `e`: its traceback refers here
            self.error = asyncio.CancelledError(*e.args)


# Raised by a signal in the code that is running, not at an `await` alone. What waits for a
# thread of its own then blocks until it has ended: whoever is above would undo the
# transaction under it. For the writer thread the ROLLBACK does (`wait_for_thread`).
_CTRL_C = (KeyboardInterrupt, SystemExit)


def _tell(
    loop: asyncio.AbstractEventLoop, fut: asyncio.Future, result: Any,
    error: BaseException | None,
) -> None:
    """In a thread: give who awaits `fut` the outcome of its job."""
    def _set() -> None:
        if fut.done():                  # its caller was cancelled
            return
        if error is not None:
            fut.set_exception(error)
        else:
            fut.set_result(result)

    with contextlib.suppress(RuntimeError):         # the loop is closed
        loop.call_soon_threadsafe(_set)
        # Again: a Ctrl-C raised inside the first ends it, and the task, which
        # `asyncio.run()` then waits for, would wait for ever.
        loop.call_soon_threadsafe(_set)


def _join(thread: threading.Thread) -> None:
    """To its end, whatever signal comes: one is being raised already."""
    while thread.is_alive():
        with contextlib.suppress(*_CTRL_C):
            thread.join()


# How long a `_WriterThread` stays without work before it ends by itself.
_WRITER_THREAD_IDLE = 1.0


class _WriterThread:
    """Runs what takes the writer connection off the loop: durable COMMITs, batches,
    scans. One per file and event loop, like the `_WriteLock` its callers hold, so it
    never has more than one job.

    Not `asyncio.to_thread`: a thread that already waits for the next job costs half
    as much, all time under the write lock, and does not queue behind long reads.

    It starts with the first job and ends with the loop, with `close()` or when it has
    been idle for a while: an idle thread makes a later `os.fork()` unsafe.
    """
    __slots__ = ("_jobs", "_guard", "_thread", "_name", "_left")

    def __init__(self, name: str = "esuls-writer") -> None:
        self._name = name
        self._jobs: queue.SimpleQueue = queue.SimpleQueue()
        self._guard = _Guard()
        self._thread: threading.Thread | None = None
        self._left = 0                  # the jobs that have not ended

    def submit(self, fn: Callable[[], Any]) -> asyncio.Future:
        """Hand over `fn`, which runs in the caller's context, as `to_thread`
        does; the future has its outcome."""
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        job = loop, fut, functools.partial(contextvars.copy_context().run, fn)
        with self._guard:
            if self._thread is None:
                # Daemon: idle, it must not hold up the interpreter's exit.
                thread = threading.Thread(
                    target=self._work, name=self._name, daemon=True,
                )
                thread.start()
                self._thread = thread
            self._left += 1
            self._jobs.put(job)
        return fut

    async def run(self, fn: Callable[[], Any]) -> Any:
        """`fn()` in the thread, waited for to its end even by a cancelled caller:
        for why, see `_wait_out`."""
        fut, came = self.submit(fn), _Cancellations()
        try:
            return await fut
        except asyncio.CancelledError as e:
            came.add(e)
        # The future was cancelled with its caller, the job cannot be. The next one starts
        # when it is over. Not raised in the handler: a scope takes for its own what is
        # raised while one of its own is handled.
        cancelled = await _wait_out(self.submit(lambda: None), came)
        assert cancelled is not None
        raise asyncio.CancelledError(*cancelled.args)

    def wait(self) -> None:
        """Block until the job under way, if there is one, has ended. Not in the job."""
        if not self._left:
            return
        ended: queue.SimpleQueue = queue.SimpleQueue()
        with self._guard:
            if self._thread is None or self._thread is threading.current_thread():
                return
            self._jobs.put((None, None, functools.partial(ended.put, None)))
        ended.get()

    def stop(self, wait: bool = True) -> None:
        """End the thread, after the job it may be running."""
        with self._guard:
            thread, self._thread = self._thread, None
            if thread is None:
                return
            self._jobs.put(None)
        if wait:
            thread.join()

    def _work(self) -> None:
        # No local names for the job: they would keep it, the loop and the
        # engine alive for as long as the thread is idle.
        while self._do_next():
            pass

    def _do_next(self) -> bool:
        try:
            job = self._jobs.get(timeout=_WRITER_THREAD_IDLE)
        except queue.Empty:
            with self._guard:
                if not self._jobs.empty():
                    return True         # it arrived just now
                self._thread = None
                return False
        if job is None:
            return False
        loop, fut, fn = job
        if loop is None:                # `wait()`
            fn()
            return True
        result = error = None
        try:
            result = fn()
        except BaseException as e:
            error = e
        with self._guard:
            self._left -= 1
        _tell(loop, fut, result, error)
        return True


def _in_own_thread[T](fn: Callable[..., T], *args: Any, outlives: bool = False) -> asyncio.Future:
    """Run `fn` in a thread that ends with it. In the loop's shared pool a checkpoint
    could wait, holding the write lock, for a long read to free a thread; a pool of
    its own would leave idle threads, which make a later `os.fork()` unsafe.
    `outlives`: the clean-up of the loop, once ended, does not wait for it.
    """
    done: concurrent.futures.Future = concurrent.futures.Future()
    loop = asyncio.get_running_loop()
    fut = loop.create_future()

    def _run() -> None:
        if not done.set_running_or_notify_cancel():
            return
        result = error = None
        try:
            result = fn(*args)
        except BaseException as e:
            error = e
        done.set_result(None)
        _tell(loop, fut, result, error)

    try:
        _OwnThread(None if outlives else loop, _run).start()
    except BaseException:
        # A Ctrl-C, in `start()`: the thread may be there all the same, at work on a
        # connection that the caller now gives back. One that outlives the loop goes on: it
        # is the one that closes the connections, and nobody else would.
        if not outlives and not done.cancel():
            concurrent.futures.wait((done,))
        raise
    return fut


class _OwnThread(threading.Thread):
    """A thread of `_in_own_thread`, and the loop that waits for it."""

    def __init__(self, loop: asyncio.AbstractEventLoop | None, run: Callable[[], None]) -> None:
        super().__init__(target=run, name="esuls-checkpoint")
        self.loop = loop


async def _ends_within(fn: Callable[[], None], timeout: float) -> bool:
    """Run `fn`, which may never end, in a thread that keeps nobody waiting. Whether it ended
    in time, however it did."""
    loop = asyncio.get_running_loop()
    ended = loop.create_future()

    def _run() -> None:
        try:
            with contextlib.suppress(Exception):
                fn()
        finally:
            with contextlib.suppress(RuntimeError):         # the loop is closed
                loop.call_soon_threadsafe(_wake, ended)
    threading.Thread(target=_run, name="esuls-try", daemon=True).start()
    await asyncio.wait((ended,), timeout=timeout)
    return ended.done()


def _start_thread(fn: Callable[[], None]) -> None:
    """`fn()` in a thread that nobody waits for; here if there can be none."""
    try:
        threading.Thread(target=fn, name="esuls-end").start()
    except RuntimeError:                # the interpreter is exiting
        fn()


def _wait_for_threads_of(loop: asyncio.AbstractEventLoop) -> None:
    """Those a loop that has ended left at work."""
    for thread in threading.enumerate():
        if isinstance(thread, _OwnThread) and thread.loop is loop:
            _join(thread)


# The largest LIMIT a read may run with on the event loop (`AsyncDB._bounded`).
_INLINE_LIMIT = 1000
