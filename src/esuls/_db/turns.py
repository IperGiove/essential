"""The queue among the processes that write to a file, in the kernel.
"""
import asyncio
import contextlib
import functools
import os
import struct
import sys
import threading
import weakref
from collections.abc import Callable
from time import monotonic
from typing import TYPE_CHECKING, Any

from loguru import logger

from .threads import _Guard, _wake

if TYPE_CHECKING:
    from .files import _File
    from .locks import _WriteLock


# ─── processes take turns ────────────────────────────────────────────────
#
# SQLite has no queue: who finds the file locked can only try again later, and a
# process with more writes to do frees it for ~50 µs at a time. Trying seldom keeps
# missing that moment; trying often burns CPU.
#
# So the processes queue in the kernel, on two locks of their own. They are taken on
# the -wal, where SQLite locks nothing, at offsets no WAL reaches:
#
#   * TURN is held by the process that is writing;
#   * NEXT by the one that comes after it, asleep until TURN is free. The others
#     sleep on NEXT, and Linux wakes them in order of arrival.
#
# A process keeps its turn while it has writes ready, up to `_TURN_SECONDS`, and in
# a series of writes for two more steps of its event loop, in case another follows.
# Then, if somebody holds NEXT, it goes to the back of the queue.
#
# A process that does not run (SIGSTOP, a paused container, a debugger) keeps the
# locks it holds. So one that waits looks at the queue, `_TURN_LOOK` after it lined
# up and every `_TURN_PATIENCE` after that. Whoever holds the locks does not run if:
#
#   * NEXT is held with TURN free, and still so at two more looks (`_TURN_RELOOKS`);
#   * TURN is held with the file free, after `_TURN_STUCK` as the next in line;
#   * both are held with the file free, at two looks in a row.
#
# It then gives its place up (`_Place`, a descriptor whose locks go with it) and
# moves to a new pair of locks, the next GENERATION of the queue, two bytes further
# on. A process that finds a newer generation in use follows it there: at its next
# turn, when the file turns out locked during one, or once it runs again.
#
# This is good manners, not what keeps the data safe: that is still `BEGIN
# IMMEDIATE`. A process that does not queue (the sqlite3 shell) is met there, by
# `_retry_while_busy`. The kernel frees all these locks when their process dies.
#
# They are OFD locks, owned by the open file and not by the process: the POSIX ones
# would be dropped whenever this process closes any descriptor of the -wal. Only
# Linux has them, with this layout of `struct flock`; elsewhere every turn is free
# and processes meet at `BEGIN`.
try:
    import fcntl
    _TURNS = sys.platform == "linux" and struct.calcsize("P") == 8
except ImportError:                     # pragma: no cover  (Windows)
    _TURNS = False

# The kernel's numbers (asm-generic/fcntl.h), not `fcntl.F_OFD_*`: uv's builds of
# Python are compiled against headers older than these locks and lack the names.
_OFD_GETLK, _OFD_SETLK, _OFD_SETLKW = 36, 37, 38

# How long an event loop goes on writing while others wait. Each change costs ~0.5 ms or
# more: the new one starts from an empty page cache. Four loops that never stop wrote
# 40,000 rows a second with 10 ms and waited 42 ms at worst; 36,000 and 18 ms with 4;
# 33,000 and 11 ms with 2.
_TURN_SECONDS = 0.004
# The first look at the queue after lining up; and how long after a look that finds
# NEXT held and TURN free come those that confirm it. Between two turns that is so
# for a moment: at intervals as long as a turn, the looks kept falling on it.
_TURN_LOOK = 0.010
_TURN_RELOOKS = (0.003, 0.007)
# Without a turn for this long, try `BEGIN IMMEDIATE` all the same, and again
# each time it passes: the process whose turn it is may be stuck between two
# writes, with the file free.
_TURN_PATIENCE = 0.1
# The next in line knows more: a turn is over after `_TURN_SECONDS`, or with the
# transaction under way. It tries after this, then twice as long each time, up to
# `_TURN_PATIENCE`.
_TURN_STUCK = 0.02
# A turn that arrives while the event loop is stuck is passed on after this.
_TURN_ANSWER = 0.1
# TURN of generation 0, where every esuls since 0.22 queues; NEXT is the byte
# after it, and generation n is 2n bytes further on.
_TURN_AT = 1 << 60


def _flock(kind: str, offset: int, length: int = 1) -> bytes:
    """A `struct flock`; l_pid must be 0 for an OFD lock. Length 0: to the end."""
    return struct.pack("hhqqi4x", getattr(fcntl, kind), os.SEEK_SET, offset, length, 0)


def _found_at(answer: bytes) -> int | None:
    """Where the lock `_OFD_GETLK` found starts; None if it found none."""
    kind, _, start, _, _ = struct.unpack("hhqqi4x", answer)
    return None if kind == fcntl.F_UNLCK else start


class _Generation:
    """The locks of one generation of the queue."""
    __slots__ = ("number", "next_at", "take_turn", "free_turn", "take_next",
                 "free_next", "ahead", "newer")

    def __init__(self, number: int) -> None:
        turn = _TURN_AT + 2 * number
        self.number, self.next_at = number, turn + 1
        self.take_turn, self.free_turn = _flock("F_WRLCK", turn), _flock("F_UNLCK", turn)
        self.take_next = _flock("F_WRLCK", turn + 1)
        self.free_next = _flock("F_UNLCK", turn + 1)
        self.ahead = _flock("F_WRLCK", turn + 1, 0)     # NEXT and every newer one
        self.newer = _flock("F_WRLCK", turn + 2, 0)


@functools.lru_cache(maxsize=64)
def _generation(number: int) -> _Generation:
    return _Generation(number)


def _generation_at(offset: int) -> int:
    return (offset - _TURN_AT) // 2


if _TURNS:
    _TAKE_TURN, _FREE_TURN = _generation(0).take_turn, _generation(0).free_turn
    _TAKE_NEXT, _FREE_NEXT = _generation(0).take_next, _generation(0).free_next

# Every descriptor of a -wal the queue has open, for a forked child to close: a copy
# would keep the turn of a parent that died taken. The lock is reentrant: the garbage
# collector may close one (`_Turn._close`) in a thread that is opening another.
_turn_fds: set[int] = set()
_turn_fds_guard = _Guard()


def _open_turn_fd(path: str) -> int | None:
    with _turn_fds_guard:
        try:
            fd = os.open(path + "-wal", os.O_RDWR | os.O_CLOEXEC)
        except OSError:
            return None                 # not there yet, or not a WAL file
        _turn_fds.add(fd)
        return fd


def _close_turn_fd(fd: int) -> None:
    """Close it: its locks go with it."""
    with _turn_fds_guard:
        if fd in _turn_fds:
            _turn_fds.discard(fd)
            os.close(fd)


def _detach(finalizer: weakref.finalize[Any, Any] | None) -> None:
    if finalizer is not None:
        finalizer.detach()


class _Place:
    """One wait for the turn: a descriptor of its own, and a thread asleep on it.

    The request asleep in the kernel cannot be taken back, but whatever it gets
    goes with the descriptor, closed by the thread when it wakes. Until then the
    next one of this process to queue takes it over (`_place_given_up`).
    """
    __slots__ = ("file", "fd", "gen", "loop", "future", "arrived", "mutex", "answered",
                 "has_next", "next_since", "got", "dropped", "over", "born", "looked",
                 "suspect", "next_try", "tries")

    def __init__(self, file: _File, fd: int, gen: _Generation, loop: asyncio.AbstractEventLoop,
                 arrived: Callable[[_Place], None]) -> None:
        self.file, self.gen = file, gen
        self.fd: int | None = fd
        # Reentrant, as `_turn_fds_guard`: the task waiting here may be destroyed by the
        # garbage collector in the place's own thread, and `drop()` it.
        self.mutex = _Guard()
        self.answered = threading.Event()
        self.has_next = self.got = self.dropped = False
        self.over = False               # the thread has nothing left to do
        self._begin(loop, arrived)

    def _begin(self, loop: asyncio.AbstractEventLoop, arrived: Callable[[_Place], None]) -> None:
        self.loop: asyncio.AbstractEventLoop | None = loop
        self.arrived: Callable[[_Place], None] | None = arrived
        self.future: asyncio.Future[None] | None = loop.create_future()
        self.born = self.next_since = monotonic()
        self.looked = False
        self.suspect = 0                # looks in a row that found the queue stuck
        self.next_try = self.born + _TURN_PATIENCE
        self.tries = 0                  # of `BEGIN`, as the next in line

    def take_over(self, loop: asyncio.AbstractEventLoop, arrived: Callable[[_Place], None]) -> bool:
        """Wait in it again, for somebody else, if its thread is still asleep."""
        with self.mutex:
            if not self.dropped or self.fd is None or self.got or self.over:
                return False
            try:
                wal, mine = os.stat(self.file.path + "-wal"), os.fstat(self.fd)
                if (wal.st_dev, wal.st_ino) != (mine.st_dev, mine.st_ino):
                    return False        # of a database since replaced
                if self.has_next:       # let go by `drop()`
                    fcntl.fcntl(self.fd, _OFD_SETLK, self.gen.take_next)
            except BlockingIOError:
                # Another is next now. Its thread sleeps on the turn all the same: left
                # there, every write that gave up beside a long one left a thread more.
                self.has_next = False
            except OSError:
                return False
            self.dropped = False
            self._begin(loop, arrived)
            return True

    def close(self) -> None:
        """Once, under `mutex`: the number may be another file's by the second."""
        fd, self.fd = self.fd, None
        if fd is not None:
            _close_turn_fd(fd)
        if self.file.given_up:
            with _turn_fds_guard, contextlib.suppress(ValueError):
                self.file.given_up.remove(self)

    def next_look(self, now: float) -> float:
        if not self.looked:
            return self.born + _TURN_LOOK - now
        if self.suspect:
            return _TURN_RELOOKS[self.suspect - 1]
        return self.next_try - now

    def drop(self) -> None:
        """Give it up: NEXT goes now, anything else when the thread wakes."""
        with self.mutex:
            self.dropped = True
            if self.over:
                self.close()
            elif self.has_next and self.fd is not None:
                with contextlib.suppress(OSError):
                    fcntl.fcntl(self.fd, _OFD_SETLK, self.gen.free_next)
            self.loop = self.arrived = self.future = None
            if self.fd is None:
                return
        with _turn_fds_guard:
            if self.fd is not None:     # its thread may just have woken
                self.file.given_up.append(self)


def _place_given_up(
    file: _File, gen: _Generation, loop: asyncio.AbstractEventLoop,
    arrived: Callable[[_Place], None],
) -> _Place | None:
    found, kept = None, []
    while found is None and file.given_up:
        # One at a time: a loop that found the list empty meanwhile started a thread more.
        with _turn_fds_guard:
            place = file.given_up.pop() if file.given_up else None
        if place is None:
            break
        if place.gen is gen and place.take_over(loop, arrived):
            found = place
        else:
            kept.append(place)
    if kept:
        kept = [place for place in kept if place.fd is not None]
        with _turn_fds_guard:
            file.given_up += kept
    return found


def _line_up(place: _Place, fd: int) -> None:
    """In a thread: sleep until the turn is ours, then tell the loop."""
    gen, got = place.gen, False
    try:
        fcntl.fcntl(fd, _OFD_SETLKW, gen.take_next)
        with place.mutex:
            if place.dropped:
                place.close()
                return
            place.has_next, place.next_since = True, monotonic()
        fcntl.fcntl(fd, _OFD_SETLKW, gen.take_turn)
        got = True
        fcntl.fcntl(fd, _OFD_SETLK, gen.free_next)
    except OSError as e:
        logger.debug(f"no turn on {fd}: {e}")
    with place.mutex:
        place.has_next = False
        place.got, place.over = got, not got
        loop, arrived = place.loop, place.arrived
        if place.dropped:               # looked at last: see `mutex`
            place.close()
            return
    assert loop is not None and arrived is not None         # not dropped
    try:
        loop.call_soon_threadsafe(arrived, place)
    except RuntimeError:                # the loop is closed
        with place.mutex:
            place.dropped = True
            place.close()
        return
    if got and not place.answered.wait(_TURN_ANSWER):
        with place.mutex:
            if place.answered.is_set():
                return
            # The loop is stuck: on to the next one.
            place.got, place.over = False, True
            with contextlib.suppress(OSError):
                fcntl.fcntl(fd, _OFD_SETLK, gen.free_turn)
            if place.dropped or loop.is_closed():       # nobody will close it
                place.dropped = True
                place.close()


# What a look at the queue says to do (`_Turn.look`).
_WAIT = "wait"              # go on waiting
_AGAIN = "again"            # the place is gone: try `take()` again
_TRY = "try"                # try `BEGIN IMMEDIATE`; if the file is free, write
_TRY_PAST = "try past"      # the same; if the file is free, move on as well:
                            # next in line, the turn's holder does not run


class _Turn:
    """One event loop's place in the queue of processes writing to a file.

    Every method runs on the loop; the waiting happens in `_line_up`.
    """
    __slots__ = ("file", "fd", "gen", "held", "holder", "since", "place", "missed",
                 "passed", "_free", "_close", "_let_go", "__weakref__")

    def __init__(self, file: _File) -> None:
        self.file = file
        self.fd: int | None = None
        if _TURNS:                      # without, nothing here looks at it
            self.gen = _generation(file.generation)
        self.held = False
        # The descriptor that holds the turn: `fd`, or the one of the `_Place`
        # it came to, and how to let it go.
        self.holder: int | None = None
        self._free = b""
        self._let_go: weakref.finalize[Any, Any] | None = None
        self.since = 0.0                # when the current turn began
        self.place: _Place | None = None     # while waiting for the turn
        self.missed = False             # it came while the loop was busy, and went on
        self.passed = 0                 # `got_past()` in a row
        self._close: weakref.finalize[Any, Any] | None = None

    @property
    def line(self) -> asyncio.Future | None:
        """Pending while queued."""
        place = self.place
        return None if place is None else place.future

    def _open(self) -> None:
        """Open the -wal: the one there is as long as the loop's writer is open, which
        closes this with it (`_WriteLock`)."""
        fd = _open_turn_fd(self.file.path)
        if fd is None:
            return
        self.fd = fd
        self._close = weakref.finalize(self, _close_turn_fd, fd)
        _open_turns.add(self)

    def close(self) -> None:
        """Let the file go, once the turn and the place are given up."""
        if self._close is not None:
            self._close()
        self.fd = self._close = None

    def take(self) -> bool:
        """Take the turn if nobody is ahead; False means `queue()` for it."""
        if self.held or not _TURNS:
            return True
        if self.place is not None:
            return False
        if self.fd is None:
            self._open()
            if self.fd is None:
                return True
        try:
            now = monotonic()
            if now - self.since > _TURN_SECONDS:
                while True:
                    ahead = _found_at(fcntl.fcntl(self.fd, _OFD_GETLK, self.gen.ahead))
                    if ahead is None:
                        break
                    if ahead <= self.gen.next_at:
                        return False    # somebody is next
                    # The others queue in a newer generation: there.
                    self.move(_generation_at(ahead))
                self.since = now
            fcntl.fcntl(self.fd, _OFD_SETLK, self.gen.take_turn)
        except BlockingIOError:
            return False
        except OSError:                 # a file system without these locks
            return True
        self.held, self.holder, self._free = True, self.fd, self.gen.free_turn
        return True

    def expired(self) -> bool:
        return monotonic() - self.since > _TURN_SECONDS

    def end(self) -> None:
        if not self.held:
            return
        self.held = False
        holder, self.holder = self.holder, None
        let_go, self._let_go = self._let_go, None
        if let_go is not None:
            let_go()                    # the place's descriptor, and its lock with it
        elif holder is not None:
            with contextlib.suppress(OSError):
                fcntl.fcntl(holder, _OFD_SETLK, self._free)

    async def queue(self, lock: _WriteLock, deadline: float) -> bool:
        """Wait for the turn until the next look at the queue, at most until
        `deadline` (loop time); `held` tells if it came. False: this process
        cannot queue."""
        loop = asyncio.get_running_loop()
        place = self.place
        if place is None:
            arrived = functools.partial(self._arrived, lock)
            place = self.place = _place_given_up(self.file, self.gen, loop, arrived)
        if place is None:
            fd = _open_turn_fd(self.file.path)
            if fd is None:
                return False
            place = self.place = _Place(self.file, fd, self.gen, loop, arrived)
            try:
                # Daemon: it sleeps in the kernel until another process is
                # done, and this one must be able to exit meanwhile.
                threading.Thread(
                    target=_line_up, args=(place, fd), name="esuls-turn", daemon=True,
                ).start()
            except RuntimeError as e:
                # No more threads, or memory. Left there, a place nobody waits
                # in was waited for by every later write, 30 s each.
                logger.debug(f"no queue on {self.file.path}: {e}")
                self.place = None
                with place.mutex:
                    place.close()
                return False
        timeout = min(place.next_look(monotonic()), deadline - loop.time())
        assert place.future is not None                         # not dropped
        await asyncio.wait((place.future,), timeout=max(0.0, timeout))
        return True

    def _arrived(self, lock: _WriteLock, place: _Place) -> None:
        try:
            self._take_from(lock, place)
        except BaseException:           # a Ctrl-C: the turn is nobody's
            if self.place is place:
                self.place = None
            with place.mutex:
                place.answered.set()    # first: its thread still uses the descriptor
                place.close()
            raise
        _wake(place.future)
        lock.settle()                   # whoever wanted it may have given up

    def _take_from(self, lock: _WriteLock, place: _Place) -> None:
        with lock.mutex:
            with place.mutex:
                place.answered.set()
                fd = None
                if place.got and not place.dropped and not self.held:
                    fd, place.fd = place.fd, None
                else:
                    place.close()
            if self.place is place:
                self.place = None
                self.missed = fd is None
            if fd is not None:
                self.held, self.holder, self.since = True, fd, monotonic()
                self.passed = 0
                self._free = place.gen.free_turn
                self._let_go = weakref.finalize(self, _close_turn_fd, fd)

    def look(self, final: bool = False) -> str:
        """While waiting for the turn: what to do about the queue. `final`: the
        caller's deadline has passed."""
        place = self.place
        if place is None:
            if self.missed or final:
                # A loop whose steps last longer than `_TURN_ANSWER` misses each turn, and
                # would always be back at the end of the queue.
                self.missed = False
                return _TRY
            return _AGAIN               # it came, or it could not: take() tells
        now = monotonic()
        with place.mutex:
            if place.got or place.dropped:
                return _TRY if final else _WAIT         # the answer is on its way
            has_next, fd = place.has_next, place.fd
            assert fd is not None       # its thread is asleep on it
            try:
                newer = _found_at(fcntl.fcntl(fd, _OFD_GETLK, place.gen.newer))
                turn_held = _found_at(
                    fcntl.fcntl(fd, _OFD_GETLK, place.gen.take_turn)) is not None
                next_held = not has_next and _found_at(
                    fcntl.fcntl(fd, _OFD_GETLK, place.gen.take_next)) is not None
            except OSError:
                place.looked, place.next_try = True, now + _TURN_PATIENCE
                return _TRY
        place.looked = True
        if newer is not None:           # the others moved on: follow them
            self.move(_generation_at(newer))
            return _AGAIN
        if next_held and not turn_held and not final:
            if place.suspect < len(_TURN_RELOOKS):
                place.suspect += 1
                return _WAIT            # confirmed or not by the next looks
            logger.debug(
                f"queue on {self.file.path}, generation {self.gen.number}: the next in "
                f"line does not take the turn"
            )
            self.move()
            return _AGAIN
        place.suspect = 0
        if has_next and not place.tries:
            # Patient with the turn's holder from when it had somebody next, not
            # from when we lined up: after a long queue, the first gap between
            # two of its transactions passed for a holder that does not run.
            place.next_try = place.next_since + _TURN_STUCK
        if turn_held and (final or now >= place.next_try):
            if not has_next:
                place.next_try = now + _TURN_PATIENCE
                return _TRY
            place.tries += 1
            place.next_try = now + min(_TURN_STUCK * 2 ** place.tries, _TURN_PATIENCE)
            return _TRY_PAST
        if not turn_held:               # about to come: not a look per loop step
            place.next_try = max(place.next_try, now + _TURN_LOOK)
        return _TRY if final else _WAIT

    def got_past(self, what: str) -> None:
        """`BEGIN` found the file free without the turn, on the `what` of a look."""
        if self.place is None:
            return
        self.passed += 1
        # Next in line, and the turn's holder idle. Or further back, twice in a
        # row: neither it nor the next in line runs (with both stopped, every
        # transaction of the others waited 0.1 s).
        if what is _TRY_PAST or self.passed > 1:
            self.move()

    def drop(self) -> None:
        """Give up the place in the queue."""
        place, self.place = self.place, None
        if place is not None:
            place.drop()

    def move(self, number: int | None = None) -> None:
        """Queue from now on in a newer generation: the next one, or `number`."""
        self.end()
        self.drop()
        self.passed = 0
        number = max(self.gen.number + 1, number or 0)
        self.gen = _generation(number)
        self.since = 0.0
        if self.file.generation < number:
            self.file.generation = number
            logger.debug(f"queue on {self.file.path}: generation {number}")

    def newer(self) -> bool:
        """With the turn, and the file locked: do the others queue in a newer
        generation? If so, follow them there."""
        if not self.held or self.holder is None:
            return False
        try:
            at = _found_at(fcntl.fcntl(self.holder, _OFD_GETLK, self.gen.newer))
        except OSError:
            return False
        if at is None:
            return False
        self.move(_generation_at(at))
        return True


_open_turns: weakref.WeakSet[_Turn] = weakref.WeakSet()
