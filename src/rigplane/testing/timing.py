"""Controlled time and real-event waits for tests (MOR-3920, MOR-4075).

One clock, one wait, for the whole suite and for downstream projects (rigplane-pro
imports this module). Do not write another per-file clock class or ``_wait_until``
copy.

This module SHIPS in the ``rigplane`` wheel so a downstream test suite can import it
through its ordinary ``rigplane`` dependency (the repository's ``rigplane_testkit`` does
not ship). It is pure standard-library asyncio with no runtime dependency, and nothing on
the runtime path imports it: ``import rigplane`` must not load ``rigplane.testing``.

* :class:`VirtualClock` is a :class:`ManualClock` (the simulator engine's clock too) plus three ways to put it where the code
  under test reads time:

  - **a ``clock=`` seam**: pass the clock itself, it is a ``Callable[[], float]``;
    ``clock.advance(dt)`` moves it;
  - **the test's own event loop**: ``loop.time`` of THIS loop is the clock, so
    ``asyncio.sleep`` / ``wait_for`` / ``asyncio.timeout`` and every
    ``loop.call_later`` follow it and nothing else does. ``await clock.elapse(dt)``
    moves time forward timer by timer, letting each woken task run to quiescence
    before the next timer fires. Three entry points, one behaviour:

    * :meth:`VirtualClock.on_running_loop`, which a ``virtual_clock`` fixture wraps
      (a three-line fixture in the suite's ``conftest.py``), for an ``async def``
      test run by the suite's asyncio plugin;
    * the :func:`virtual_clock` decorator, for an ``async def test_x(clock)`` that
      should run on its own fresh loop (``asyncio.run`` style suites);
    * :meth:`VirtualClock.run`, which the decorator uses;

  - **a module that calls ``time.monotonic()`` / ``asyncio.sleep()`` itself**:
    ``clock.scope_to(monkeypatch, module)`` swaps that module's own ``time`` and
    ``asyncio`` names for views whose ``monotonic`` reads the clock and whose
    ``sleep(d)`` jumps the clock by ``d`` and yields once.

  Nothing global is touched: ``asyncio.sleep``, ``asyncio.wait``, ``time.monotonic``
  stay the real functions and every other loop or thread keeps real time
  (``tests/testkit/test_timing.py`` pins it). Never patch them process-wide.
* :func:`wait_until` / :func:`await_until` wait for a REAL event (child process,
  socket, worker thread). Polling never advances an installed :class:`VirtualClock`.
  Deadlines use real time unless the caller passes ``clock=`` explicitly
  (``tests/testkit/test_timing.py``).

Inside a :func:`virtual_clock` test, ``run_in_executor`` / ``asyncio.to_thread`` run
inline on the loop thread, so a thread hop cannot make the order depend on
scheduling (switch it off with ``inline_threads=False``).

Real I/O on a virtual loop: ``elapse`` settles the loop's own callbacks, not bytes
still in the kernel. Wait for the delivery condition with ``await_until`` before
advancing time past the timer that depends on it. When the delivery itself may
sit behind a timer of the loop (a throttled broadcast), await it with
:func:`await_until_released`: that wait releases the clock in steps while polling.

Example::

    @virtual_clock
    async def test_gives_up_after_five_seconds(clock):
        task = asyncio.ensure_future(thing_that_waits_five_seconds())
        await clock.elapse(4.9)
        assert not task.done()
        await clock.elapse(0.2)
        assert task.done()
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import math
import threading
import time
import traceback
from collections.abc import AsyncGenerator, Awaitable, Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from math import isfinite
from typing import (
    TYPE_CHECKING,
    Any,
    Concatenate,
    ParamSpec,
    Protocol,
    TypeVar,
    overload,
)

if TYPE_CHECKING:
    import pytest

__all__ = [
    "Clock",
    "ManualClock",
    "VirtualClock",
    "await_until",
    "await_until_released",
    "virtual_clock",
    "wait_until",
]

T = TypeVar("T")
P = ParamSpec("P")

# How many loop turns one settle may take before the loop counts as busy.
_MAX_SETTLE_TURNS = 10_000
_DEFAULT_REAL_TIMEOUT_S = 30.0


class Clock(Protocol):
    def __call__(self) -> float: ...


@dataclass
class ManualClock:
    """Deterministic test clock; ``advance(dt)`` moves and returns time."""

    start: float = 0.0

    def __post_init__(self) -> None:
        start = float(self.start)
        if not isfinite(start):
            raise ValueError(f"ManualClock start must be finite: {start}")
        self._now = start

    def __call__(self) -> float:
        return self._now

    def advance(self, dt: float) -> float:
        step = float(dt)
        if not isfinite(step) or step < 0:
            raise ValueError(f"advance dt must be finite and non-negative: {step}")
        moved = self._now + step
        if not isfinite(moved):
            raise ValueError(f"advance to non-finite time: {self._now} + {step}")
        self._now = moved
        return self._now


class _InlineExecutor(ThreadPoolExecutor):
    """Executor that runs each job at once on the caller's thread."""

    def submit(  # type: ignore[override]
        self, fn: Callable[..., T], /, *args: Any, **kwargs: Any
    ) -> Future[T]:
        future: Future[T] = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as exc:  # same contract as a real executor
            future.set_exception(exc)
        return future


class VirtualClock(ManualClock):
    """A :class:`ManualClock` that can also drive an event loop's timers."""

    def __init__(self, start: float = 0.0) -> None:
        super().__init__(start)
        self.sleeps: list[float] = []
        # The loop resolution `install` replaced; restored by `uninstall`
        # (MOR-3938). ``None`` while nothing is installed.
        self._real_clock_resolution: float | None = None
        # The resolution `install` gave the loop; the bound of `_move_into_resolution`.
        self._installed_resolution: float | None = None

    @property
    def now(self) -> float:
        """The current virtual time (same as calling the clock)."""
        return self()

    # -- the test's own loop -------------------------------------------------

    @classmethod
    @contextlib.asynccontextmanager
    async def on_running_loop(cls) -> AsyncGenerator[VirtualClock, None]:
        """A clock installed on the loop this coroutine runs on, for the ``with`` block.

        It starts at the loop's current time and gives the loop its own clock back on
        exit. Pair the test with a real-time watchdog (``@pytest.mark.timeout``): a
        test that awaits a timer nobody advances waits forever.
        """
        loop = asyncio.get_running_loop()
        clock = cls(start=loop.time())
        clock.install(loop)
        try:
            yield clock
        finally:
            clock.uninstall(loop)

    def install(self, loop: asyncio.AbstractEventLoop) -> None:
        """Make this clock the ``loop.time`` of ``loop`` (that loop only).

        The loop's timer resolution follows (MOR-3938): without it the host
        clock's coarse resolution (Windows: 1/64 s) keeps firing virtual
        timers up to one resolution early during a settle.
        """

        loop.time = self  # type: ignore[method-assign]
        self._real_clock_resolution = loop._clock_resolution  # type: ignore[attr-defined]
        # As fine as possible while still representable at the offset the
        # clock starts from (see _representable_clock_resolution).
        self._installed_resolution = _representable_clock_resolution(self())
        loop._clock_resolution = self._installed_resolution  # type: ignore[attr-defined]

    def uninstall(self, loop: asyncio.AbstractEventLoop) -> None:
        """Give ``loop`` its own clock back."""

        loop.__dict__.pop("time", None)
        real_resolution = self._real_clock_resolution
        self._real_clock_resolution = None
        self._installed_resolution = None
        if real_resolution is not None:
            loop._clock_resolution = real_resolution  # type: ignore[attr-defined]

    async def elapse(self, delta: float) -> None:
        """Move time forward by ``delta``, firing every timer on the way."""
        if delta < 0:
            raise ValueError("a virtual clock cannot run backwards")
        loop = asyncio.get_running_loop()
        if loop.time is not self:
            raise RuntimeError("elapse() needs the loop this clock is installed on")
        target = self() + delta
        await _settle(loop)
        while (next_timer := _next_timer(loop)) is not None and next_timer <= target:
            self.advance(max(0.0, next_timer - self()))
            await _settle(loop)
        # Never back: a timer due within the resolution of now may have moved the clock on.
        remaining = target - self()
        # NaN is not "behind": advance() still refuses it.
        self.advance(0.0 if remaining < 0 else remaining)
        await _settle(loop)

    async def elapse_until(
        self,
        condition: Callable[[], T],
        *,
        limit: float,
        description: str = "the condition",
    ) -> T:
        """Advance one timer at a time until ``condition()`` is truthy and return it.

        The virtual twin of :func:`await_until`, for a condition that only a
        loop timer can make true (a retry backoff, a watchdog tick). The clock
        stops at the timer that made the condition true: what it released runs
        to quiescence and no later timer fires, so the test observes the loop
        exactly at that boundary. A condition that is true already moves nothing.

        ``limit`` bounds the VIRTUAL time this may spend. A run that would need
        more, or that has no timer left to fire (what it waits for is a real
        event: await that with :func:`await_until`), fails with an
        ``AssertionError`` naming ``description`` instead of hanging.
        """
        if not isfinite(limit) or limit < 0:
            raise ValueError(
                f"elapse_until limit must be finite and non-negative: {limit}"
            )
        loop = asyncio.get_running_loop()
        if loop.time is not self:
            raise RuntimeError(
                "elapse_until() needs the loop this clock is installed on"
            )
        deadline = self() + limit
        while True:
            await _settle(loop)
            value = condition()
            if value:
                return value
            next_timer = _next_timer(loop)
            if next_timer is None:
                raise AssertionError(
                    f"nothing is scheduled that could deliver {description}: it awaits "
                    "a real event, wait for it with await_until()"
                )
            if next_timer > deadline:
                raise AssertionError(
                    f"condition not met after {limit}s of virtual time waiting for "
                    f"{description}"
                )
            self.advance(max(0.0, next_timer - self()))
            await _settle(loop)

    def run(
        self,
        scenario: Callable[[], Awaitable[T]],
        *,
        inline_threads: bool = True,
        real_timeout_s: float = _DEFAULT_REAL_TIMEOUT_S,
    ) -> T:
        """Run ``scenario`` on a new event loop whose time is this clock.

        ``real_timeout_s`` is a watchdog on REAL time: a scenario that awaits
        something only an ``elapse`` could release would otherwise hang.
        """

        async def main() -> T:
            loop = asyncio.get_running_loop()
            task = asyncio.current_task()
            assert task is not None
            tripped = False

            def stop_scenario() -> None:
                # Give the loop its own, progressing clock before the cancellation: the
                # scenario's cleanup (a `finally` that sleeps) must not wait on a frozen one.
                self.uninstall(loop)
                task.cancel()

            def trip() -> None:
                nonlocal tripped
                tripped = True
                loop.call_soon_threadsafe(stop_scenario)

            watchdog = threading.Timer(real_timeout_s, trip)
            watchdog.daemon = True
            self.install(loop)
            if inline_threads:
                loop.set_default_executor(_InlineExecutor())
            watchdog.start()
            try:
                result = await scenario()
                if tripped:  # the scenario swallowed the watchdog's cancellation
                    raise asyncio.CancelledError
                return result
            except asyncio.CancelledError:
                if tripped:
                    raise AssertionError(
                        f"virtual-clock scenario still waiting after {real_timeout_s}s of "
                        f"real time (virtual now={self.now}); something awaits an event "
                        "that only clock.elapse() or a real event could deliver"
                    ) from None
                raise
            finally:
                watchdog.cancel()
                self.uninstall(loop)

        return asyncio.run(main())

    # -- a module that reads time itself -------------------------------------

    async def sleep(self, delay: float) -> None:
        """Stand-in for ``asyncio.sleep`` under :meth:`scope_to`.

        Records ``delay`` in :attr:`sleeps`, jumps the clock by it, and yields
        once so parked tasks wake without waiting the jump out in real time.
        """
        self.sleeps.append(delay)
        self.advance(max(0.0, delay))
        await asyncio.sleep(0)

    def scope_to(self, monkeypatch: pytest.MonkeyPatch, module: Any) -> None:
        """Point ``module``'s own ``time`` / ``asyncio`` names at this clock.

        Only the names inside ``module`` are replaced (by views that forward
        everything else to the real module); the process-wide ``time`` and
        ``asyncio`` modules are never modified. ``monkeypatch`` is pytest's.
        """
        clock = self

        class _TimeView:
            monotonic = staticmethod(clock)

            def __getattr__(self, name: str) -> Any:
                return getattr(time, name)

        class _AsyncioView:
            sleep = staticmethod(clock.sleep)

            def __getattr__(self, name: str) -> Any:
                return getattr(asyncio, name)

        monkeypatch.setattr(module, "time", _TimeView())
        monkeypatch.setattr(module, "asyncio", _AsyncioView())


#: The timer resolution a virtual install puts on the loop (MOR-3938).
#:
#: :meth:`BaseEventLoop._run_once` moves a timer to the ready queue while its
#: deadline is inside ``time() + _clock_resolution``, so the REAL clock's
#: resolution carried over a virtual install fires sub-resolution virtual
#: timers early -- on Windows (1/64 s) a settle after ``elapse(0.005)``
#: fires a 10 ms timer. A tiny positive value keeps an exactly-due timer
#: firing (its deadline stays inside the window) while future ones wait for
#: an ``elapse``, matching the fine-grained hosts the suite otherwise runs on.
_VIRTUAL_CLOCK_RESOLUTION_S = 1e-9


def _representable_clock_resolution(at_seconds: float) -> float:
    """The floor above, but still representable at the clock's offset.

    MOR-3938 review follow-up: ``on_running_loop()`` inherits the host
    monotonic offset, and a long-running host can carry ``2**24`` seconds,
    where the float ulp (~3.7 ns) exceeds ``1e-9``: ``time() + resolution``
    then rounded back to ``time()`` and an exactly-due timer stayed
    scheduled forever, ``elapse()`` advancing by zero until the real-time
    watchdog tripped.
    """
    return max(_VIRTUAL_CLOCK_RESOLUTION_S, 2.0 * math.ulp(at_seconds))


def _next_timer(loop: asyncio.AbstractEventLoop) -> float | None:
    """When the earliest live timer of ``loop`` is due (CPython: ``loop._scheduled``)."""
    due = [h.when() for h in loop._scheduled if not h.cancelled()]  # type: ignore[attr-defined]
    return min(due) if due else None


#: Settle turns after which a still-busy loop is taken to be spinning on a sub-resolution timer.
#: The longest settle in the Pro and Core suites takes 199 turns (measured 2026-12-17), the failing
#: loop cycles every 5 turns, and the give-up limit is 10 000: 1000 keeps a wide margin each way.
#: Pro (tests/timing.py) and Core (rigplane/testing/timing.py) use the same rule and number.
_SPIN_TURNS = 1000


def _move_into_resolution(loop: asyncio.AbstractEventLoop) -> None:
    """Let the clock reach a timer that asyncio has already taken as due.

    asyncio runs every timer due within the loop's clock resolution of now. A real
    clock has moved on by the time that timer runs; this one is frozen, so a loop that
    re-arms ``deadline - now`` a float rounding error short of its deadline (a hundred
    0.05 s steps sum to 4.9999999999999964, not 5.0) would run the same sub-resolution
    timer for ever and ``_settle`` would report a spinning task (Pro MOR-5545). Move
    the clock to that timer instead, but only once ``_settle`` has been spinning for
    ``_SPIN_TURNS`` turns: a timer that fires a resolution early and then settles is a
    behaviour tests pin on purpose (a reply timer dispatched one ulp before its deadline),
    and only a spin used to fail. A timer taken as due waits in ``loop._ready``
    until the end of the iteration that took it. Only a timer inside the resolution that
    ``install`` gives the loop counts (not the loop's current one: a test may set a coarser
    resolution on purpose to see timers fire early), so the clock never moves more than
    that in one turn.
    """
    clock = loop.time
    if not isinstance(clock, VirtualClock) or clock._installed_resolution is None:
        return
    now = clock()
    horizon = now + clock._installed_resolution
    due = [
        handle.when()
        for handle in list(loop._ready)  # type: ignore[attr-defined]
        if isinstance(handle, asyncio.TimerHandle)
        and not handle.cancelled()
        and now < handle.when() <= horizon
    ]
    if due:
        clock.advance(max(due) - now)


async def _settle(loop: asyncio.AbstractEventLoop) -> None:
    """Yield until no callback is left ready (CPython: ``loop._ready``)."""
    for turn in range(_MAX_SETTLE_TURNS):
        await asyncio.sleep(0)
        if not loop._ready:  # type: ignore[attr-defined]
            return
        if turn >= _SPIN_TURNS:
            _move_into_resolution(loop)
    raise AssertionError(
        "the event loop never went quiet; a task is spinning on sleep(0)\n"
        + _spinning_task_stacks()
    )


def _spinning_task_stacks() -> str:
    """Stacks of the tasks still pending when the loop never goes quiet.

    Names the spinner instead of leaving the guess to the reader: the
    assertion text carries each pending task's name, coroutine and the
    frame it is parked at, so a product-code poll loop without a pause is
    told apart from a test-side wait in one run (MOR-6056).
    """
    lines: list[str] = []
    try:
        tasks = [t for t in asyncio.all_tasks() if not t.done()]
    except RuntimeError:
        return ""
    for task in tasks:
        coro = task.get_coro()
        lines.append(
            f"--- pending task {task.get_name()!r} "
            f"({getattr(coro, '__qualname__', coro)!r}):"
        )
        # Walk the await chain to the INNERMOST parked frame: a suspended
        # task's stack shows only the outer coroutine, which names the
        # loop, never the line it spins on.
        inner = coro
        seen = 0
        while seen < 50:
            nxt = getattr(inner, "cr_await", None) or getattr(
                inner, "gi_yieldfrom", None
            )
            if nxt is None:
                break
            inner = nxt
            seen += 1
        frame = getattr(inner, "cr_frame", None) or getattr(inner, "gi_frame", None)
        if frame is not None:
            lines.extend(
                f"    {line}" for line in traceback.format_stack(frame, limit=6)
            )
    return "\n".join(lines)


@overload
def virtual_clock(
    test: Callable[Concatenate[VirtualClock, P], Awaitable[None]],
    *,
    start: float = 0.0,
    inline_threads: bool = True,
    real_timeout_s: float = _DEFAULT_REAL_TIMEOUT_S,
) -> Callable[P, None]: ...


@overload
def virtual_clock(
    test: None = None,
    *,
    start: float = 0.0,
    inline_threads: bool = True,
    real_timeout_s: float = _DEFAULT_REAL_TIMEOUT_S,
) -> Callable[
    [Callable[Concatenate[VirtualClock, P], Awaitable[None]]], Callable[P, None]
]: ...


def virtual_clock(
    test: Callable[..., Awaitable[None]] | None = None,
    *,
    start: float = 0.0,
    inline_threads: bool = True,
    real_timeout_s: float = _DEFAULT_REAL_TIMEOUT_S,
) -> Any:
    """Decorator: run an ``async def test_x(clock, ...)`` on a virtual clock.

    The first parameter must be named ``clock``; the decorator supplies it.
    The remaining parameters stay pytest fixtures / parametrize arguments.
    """

    def decorate(fn: Callable[..., Awaitable[None]]) -> Callable[..., None]:
        signature = inspect.signature(fn)
        params = list(signature.parameters.values())
        if not params or params[0].name != "clock":
            raise TypeError(f"{fn.__name__}: the first parameter must be named 'clock'")

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> None:
            clock = VirtualClock(start)
            clock.run(
                lambda: fn(clock, *args, **kwargs),
                inline_threads=inline_threads,
                real_timeout_s=real_timeout_s,
            )

        wrapper.__signature__ = signature.replace(parameters=params[1:])  # type: ignore[attr-defined]
        return wrapper

    return decorate if test is None else decorate(test)


def _wait_clock(clock: VirtualClock | None, interval: float) -> Clock:
    if clock is not None:
        if not isfinite(interval) or interval <= 0:
            raise ValueError("virtual wait interval must be finite and positive")
        return clock
    return time.monotonic


async def _real_poll_delay(delay: float) -> None:
    """Park on real time without adding a timer to the virtual loop."""
    loop = asyncio.get_event_loop()
    ready: asyncio.Future[None] = loop.create_future()

    def wake() -> None:
        if not ready.done():
            ready.set_result(None)

    timer = threading.Timer(delay, loop.call_soon_threadsafe, args=(wake,))
    timer.daemon = True
    timer.start()
    try:
        await ready
    finally:
        timer.cancel()
        timer.join()


#: A real wait was stopped or blocked when two of its checks start further apart
#: than its poll interval by more than this (MOR-5212).
_STALLED_PAUSE_S = 1.0


def _stall_suffix(longest_pause: float, interval: float) -> str:
    """What a real timeout says about a stall between two of its checks (MOR-5212).

    ``longest_pause`` is the longest gap between the starts of two consecutive
    checks. A gap is a stall only when it exceeds the poll ``interval`` by more
    than ``_STALLED_PAUSE_S``: a caller's long interval is a chosen pace.
    """
    if longest_pause <= interval + _STALLED_PAUSE_S:
        return ""
    return (
        f"; longest pause between checks {longest_pause:.1f} s "
        "(the loop was stopped or blocked)"
    )


def wait_until(
    condition: Callable[[], T],
    timeout: float = 5.0,
    *,
    interval: float = 0.01,
    description: str = "the condition",
    clock: VirtualClock | None = None,
) -> T:
    """Block until ``condition()`` is truthy and return its value.

    For an event that really happens elsewhere (child process, socket, worker
    thread). Fails with an ``AssertionError`` naming ``description`` when the
    ``timeout`` runs out. Give the timeout generously: it is a bound for a
    stuck run, not the expected wait.

    The default deadline uses real monotonic time, including on a virtual loop.
    Pass ``clock=`` to measure the bound only in virtual time; the caller must
    advance that clock. Polling never advances it. An opt-in wait requires a
    finite, positive ``interval``. This synchronous form sleeps in real time and
    cannot run loop callbacks; use :func:`await_until` for loop-delivered events.

    A real timeout ends with ``; longest pause between checks N s (the loop was
    stopped or blocked)`` when two consecutive checks started more than
    ``interval + 1 s`` apart: such a timeout does not say the event itself was
    late (MOR-5212). The gap runs from the start of one check to the start of
    the next: a wait that times out on its first check has none, and a long
    ``interval`` is the caller's pace, not a stall.
    """
    now = _wait_clock(clock, interval)
    deadline = now() + timeout
    previous_check: float | None = None  # when the check before this one started
    longest_pause = 0.0
    while True:
        if clock is None:  # only a real deadline reads the wall clock
            started = time.monotonic()
            if previous_check is not None:
                longest_pause = max(longest_pause, started - previous_check)
            previous_check = started
        value = condition()
        if value:
            return value
        if now() >= deadline:
            if clock is not None:
                raise AssertionError(
                    f"condition not met after {timeout}s of virtual time waiting for "
                    f"{description}; virtual clock not advanced?"
                )
            raise AssertionError(
                f"timed out after {timeout}s waiting for {description}"
                + _stall_suffix(longest_pause, interval)
            )
        time.sleep(interval)


async def await_until(
    condition: Callable[[], T],
    timeout: float = 5.0,
    *,
    interval: float = 0.01,
    description: str = "the condition",
    clock: VirtualClock | None = None,
) -> T:
    """:func:`wait_until` for async tests, including loop callbacks.

    Defaults retain real deadlines. On a virtual loop the default pause is a
    short blocking sleep plus a bare loop turn so I/O callbacks still run.
    With explicit ``clock=``, real poll timers let a concurrent ``clock.elapse()``
    settle the loop without the waiter spinning. Only that clock bounds the wait;
    pair opt-in tests with a real-time watchdog, as for :class:`VirtualClock`.

    A real timeout names a stall between the starts of two consecutive checks
    by the rule of :func:`wait_until` (MOR-5212); an opt-in virtual one reads
    no wall time and stays as it was.
    """
    virtual = isinstance(asyncio.get_running_loop().time, VirtualClock)
    now = _wait_clock(clock, interval)
    deadline = now() + timeout
    previous_check: float | None = None  # when the check before this one started
    longest_pause = 0.0
    while True:
        if clock is None:  # only a real deadline reads the wall clock
            started = time.monotonic()
            if previous_check is not None:
                longest_pause = max(longest_pause, started - previous_check)
            previous_check = started
        value = condition()
        if value:
            return value
        if now() >= deadline:
            if clock is not None:
                raise AssertionError(
                    f"condition not met after {timeout}s of virtual time waiting for "
                    f"{description}; virtual clock not advanced?"
                )
            raise AssertionError(
                f"timed out after {timeout}s waiting for {description}"
                + _stall_suffix(longest_pause, interval)
            )
        if clock is not None:
            await _real_poll_delay(interval)
        elif virtual:
            time.sleep(interval)
            await asyncio.sleep(0)
        else:
            await asyncio.sleep(interval)


async def await_until_released(
    condition: Callable[[], T],
    clock: VirtualClock,
    *,
    timeout: float = 5.0,
    step: float = 0.05,
    interval: float = 0.01,
    description: str = "the condition",
) -> T:
    """:func:`await_until` for a real event that waits on ``clock`` to move.

    The code under test may hold the event back behind a timer on the
    virtual loop (a delivery the server's throttle deferred): only
    ``clock.elapse`` fires that timer, and :func:`await_until` never moves
    the clock. This wait polls ``condition`` on a real-time deadline and,
    after every poll that found nothing, advances ``clock`` by ``step`` and
    lets real time pass for ``interval``, so what the released timers
    produced travels the real way (socket, thread) before the next poll.
    The first release comes after the first poll, so an event that already
    happened returns without moving time. Every timer due inside the released
    span fires, so this wait is not for a test that needs a later timer to
    stay unfired.

    The deadline is real time, as for :func:`await_until`; the failure
    names how much virtual time was released without the event appearing.
    """
    if not isfinite(step) or step <= 0:
        raise ValueError("virtual release step must be finite and positive")
    _wait_clock(clock, interval)
    deadline = time.monotonic() + timeout
    released = 0.0
    while True:
        value = condition()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"timed out after {timeout}s and {released:g}s of released virtual "
                f"time waiting for {description}"
            )
        await clock.elapse(step)
        released += step
        time.sleep(interval)
        await asyncio.sleep(0)
