"""``rigplane.testing.timing``: the one virtual clock and real-event waits (MOR-3920, MOR-4075)."""

from __future__ import annotations

import asyncio
import math
import re
import socket
import threading
import time
import types
from collections.abc import Callable
from unittest.mock import Mock

import pytest

from rigplane_testkit.sim.engine import ManualClock
from rigplane.testing.timing import (
    VirtualClock,
    await_until,
    await_until_released,
    wait_until,
)
from rigplane.testing.timing import virtual_clock as clocked
from rigplane.testing import timing


def _globals() -> tuple[object, ...]:
    return (asyncio.sleep, asyncio.wait, asyncio.wait_for, time.monotonic, time.sleep)


def test_it_is_the_testkit_manual_clock() -> None:
    clock = VirtualClock(start=5.0)
    assert isinstance(clock, ManualClock)
    assert clock() == 5.0
    assert clock.advance(2.5) == 7.5


@pytest.mark.realtime(
    reason="compares the virtual clock with the real one to prove it is not"
)
@pytest.mark.timeout(30)
async def test_time_moves_only_when_the_test_elapses_it(
    virtual_clock: VirtualClock,
) -> None:
    started = virtual_clock()
    woke: list[float] = []

    async def sleeper() -> None:
        await asyncio.sleep(3600.0)
        woke.append(virtual_clock() - started)

    task = asyncio.ensure_future(sleeper())
    for _ in range(50):
        await asyncio.sleep(0)
    assert virtual_clock() == started and not woke  # yielding is not time passing

    wall = time.monotonic()
    await virtual_clock.elapse(3599.9)
    assert not woke
    await virtual_clock.elapse(0.2)
    assert woke == [pytest.approx(3600.0)]
    await task
    assert time.monotonic() - wall < 5.0  # an hour of virtual time, no real hour


@pytest.mark.timeout(30)
async def test_timers_fire_in_order_and_chained_timers_fire_inside_one_elapse(
    virtual_clock: VirtualClock,
) -> None:
    started = virtual_clock()
    seen: list[tuple[str, float]] = []

    async def ticker(name: str, period: float, count: int) -> None:
        for _ in range(count):
            await asyncio.sleep(period)
            seen.append((name, round(virtual_clock() - started, 6)))

    tasks = [
        asyncio.ensure_future(ticker("a", 1.0, 3)),
        asyncio.ensure_future(ticker("b", 1.7, 2)),
    ]
    await virtual_clock.elapse(10.0)
    assert seen == [("a", 1.0), ("b", 1.7), ("a", 2.0), ("a", 3.0), ("b", 3.4)]
    await asyncio.gather(*tasks)


@pytest.mark.timeout(30)
async def test_wait_for_times_out_at_the_virtual_deadline(
    virtual_clock: VirtualClock,
) -> None:
    waiter = asyncio.ensure_future(
        asyncio.wait_for(asyncio.Event().wait(), timeout=2.0)
    )
    await virtual_clock.elapse(1.99)
    assert not waiter.done()
    await virtual_clock.elapse(0.02)
    assert waiter.done()
    with pytest.raises(TimeoutError):
        await waiter


@pytest.mark.realtime(
    reason="reads the real clock to prove other threads keep real time"
)
@pytest.mark.timeout(30)
async def test_the_global_asyncio_and_time_functions_stay_untouched(
    virtual_clock: VirtualClock,
) -> None:
    """The clock lives on this test's loop only; nothing process-wide is patched."""
    real = _globals()
    assert asyncio.get_running_loop().time is virtual_clock
    sibling: dict[str, object] = {}

    def other_thread() -> None:
        async def probe() -> None:
            sibling["time"] = asyncio.get_running_loop().time
            sibling["now"] = asyncio.get_running_loop().time()
            await asyncio.sleep(0.01)  # a real sleep: nobody elapses this loop

        asyncio.run(probe())

    await virtual_clock.elapse(5.0)
    assert _globals() == real
    thread = threading.Thread(target=other_thread)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive()
    # A loop in another thread keeps the real clock and the real sleep.
    assert sibling["time"] is not virtual_clock
    assert abs(float(sibling["now"]) - time.monotonic()) < 60  # type: ignore[arg-type]
    assert _globals() == real


@pytest.mark.realtime(reason="reads the real clock to prove the loop got its own back")
async def test_the_loop_gets_its_own_clock_back_after_the_fixture() -> None:
    loop = asyncio.get_running_loop()
    clock = VirtualClock(start=loop.time())
    clock.install(loop)
    assert loop.time is clock
    clock.uninstall(loop)
    assert "time" not in vars(loop)
    assert abs(loop.time() - time.monotonic()) < 60


@pytest.mark.timeout(30)
async def test_install_swaps_the_loop_timer_resolution_and_uninstall_restores_it() -> (
    None
):
    """MOR-3938: the virtual time comes with a virtual timer resolution.

    ``_run_once`` fires a timer while its deadline is inside ``time() +
    _clock_resolution``, so the install must not leave the host clock's
    resolution (Windows: 1/64 s) on the loop, and the uninstall must put the
    real one back.
    """
    loop = asyncio.get_running_loop()
    real_resolution = loop._clock_resolution  # type: ignore[attr-defined]
    clock = VirtualClock(start=0.0)
    clock.install(loop)
    try:
        assert 0 < loop._clock_resolution <= 1e-6  # type: ignore[attr-defined]
    finally:
        clock.uninstall(loop)
    assert loop._clock_resolution == real_resolution  # type: ignore[attr-defined]


@pytest.mark.timeout(30)
async def test_an_exactly_due_timer_completes_at_a_large_clock_offset() -> None:
    """MOR-3938 review follow-up: the resolution must stay representable.

    ``on_running_loop()`` starts at the host monotonic offset, which on a
    long-running host sits at ``2**24`` seconds and beyond. There the float
    ulp (~3.7 ns) exceeds ``1e-9``: ``time() + _clock_resolution`` rounded
    back to ``time()``, so an exactly-due timer stayed scheduled and
    ``elapse()`` kept advancing by zero until the real-time watchdog
    tripped."""
    loop = asyncio.get_running_loop()
    clock = VirtualClock(start=2**24)
    clock.install(loop)
    try:
        assert loop._clock_resolution >= 2 * math.ulp(2**24)  # type: ignore[attr-defined]
        done = asyncio.Event()
        loop.call_later(0.0, done.set)
        await clock.elapse(0.0)
        assert done.is_set()
    finally:
        clock.uninstall(loop)


@pytest.mark.timeout(30)
async def test_a_deadline_a_float_hair_ahead_does_not_spin_at_frozen_time() -> None:
    """A loop that re-arms ``deadline - now`` a few femtoseconds ahead (Pro MOR-5545).

    A hundred 0.05 s steps left 4.9999999999999964, a hair under 5.0. asyncio runs a
    timer due within the clock resolution of now at once, and the frozen virtual clock
    never moved, so the loop re-armed the same timer for ever and ``elapse`` reported
    "a task is spinning on sleep(0)". A real clock moves on while the timer runs.

    Red without ``_move_into_resolution``: ``elapse`` raised "never went quiet".
    """
    loop = asyncio.get_running_loop()
    clock = VirtualClock(start=4.9999999999999964)
    clock.install(loop)
    try:
        deadline = 5.0
        woke: list[float] = []

        async def poll_to_deadline() -> None:
            while (left := deadline - clock()) > 0:
                await asyncio.sleep(left)
            woke.append(clock())

        poller = asyncio.ensure_future(poll_to_deadline())
        await clock.elapse(0)
        await poller
        assert woke == [deadline]
        assert clock() == deadline  # elapse(0) did not set the clock back
    finally:
        clock.uninstall(loop)


@pytest.mark.timeout(30)
async def test_elapse_refuses_a_nan_target() -> None:
    loop = asyncio.get_running_loop()
    clock = VirtualClock(start=0.0)
    clock.install(loop)
    try:
        with pytest.raises(ValueError):
            await clock.elapse(float("nan"))
    finally:
        clock.uninstall(loop)


@pytest.mark.timeout(30)
async def test_a_coarse_host_resolution_does_not_fire_virtual_timers_early() -> None:
    """MOR-3938 regression: a Windows-scale host resolution must not leak
    into virtual time. With the real resolution left on the loop, a settle
    after ``elapse(0.005)`` fires a 10 ms ``wait_for`` inside the coarse
    window; with the virtual resolution it waits for its own deadline."""
    loop = asyncio.get_running_loop()
    real_resolution = loop._clock_resolution  # type: ignore[attr-defined]
    loop._clock_resolution = 0.01  # type: ignore[attr-defined]
    clock = VirtualClock(start=0.0)
    clock.install(loop)
    try:
        waiter = asyncio.ensure_future(
            asyncio.wait_for(asyncio.Event().wait(), timeout=0.01)
        )
        await clock.elapse(0.005)
        assert not waiter.done()
        await clock.elapse(0.006)
        assert waiter.done()
    finally:
        clock.uninstall(loop)
        loop._clock_resolution = real_resolution  # type: ignore[attr-defined]


def test_scope_to_changes_only_the_named_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = types.ModuleType("fake_runtime_module")
    module.time = time  # type: ignore[attr-defined]
    module.asyncio = asyncio  # type: ignore[attr-defined]
    clock = VirtualClock(start=10.0)
    real = _globals()

    clock.scope_to(monkeypatch, module)

    assert module.time.monotonic() == 10.0  # type: ignore[attr-defined]
    assert module.time.perf_counter is time.perf_counter  # type: ignore[attr-defined]
    assert module.asyncio.wait_for is asyncio.wait_for  # type: ignore[attr-defined]
    assert _globals() == real  # the real modules were never touched

    async def run() -> None:
        await module.asyncio.sleep(0.25)  # type: ignore[attr-defined]
        await module.asyncio.sleep(0.5)  # type: ignore[attr-defined]

    asyncio.run(run())
    assert clock() == 10.75
    assert clock.sleeps == [0.25, 0.5]
    monkeypatch.undo()
    assert module.time is time and module.asyncio is asyncio  # type: ignore[attr-defined]


async def test_elapse_outside_an_installed_loop_is_refused() -> None:
    with pytest.raises(RuntimeError, match="installed"):
        await VirtualClock().elapse(1.0)
    with pytest.raises(RuntimeError, match="installed"):
        await VirtualClock().elapse_until(lambda: True, limit=1.0)


@pytest.mark.timeout(30)
async def test_elapse_until_stops_at_the_timer_that_made_the_condition_true(
    virtual_clock: VirtualClock,
) -> None:
    started = virtual_clock()
    seen: list[str] = []

    async def ticker(name: str, period: float) -> None:
        while True:
            await asyncio.sleep(period)
            seen.append(name)

    def both() -> bool:
        return "a" in seen and "b" in seen

    tasks = [
        asyncio.ensure_future(ticker("a", 1.0)),
        asyncio.ensure_future(ticker("b", 1.7)),
    ]
    try:
        assert await virtual_clock.elapse_until(both, limit=10.0) is True
        # The 1.7 s tick made it true: the next one of "a" (2.0 s) has not fired.
        assert seen == ["a", "b"]
        assert virtual_clock() == pytest.approx(started + 1.7)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.timeout(30)
async def test_elapse_until_moves_nothing_for_a_condition_already_true(
    virtual_clock: VirtualClock,
) -> None:
    started = virtual_clock()
    assert await virtual_clock.elapse_until(lambda: "here", limit=5.0) == "here"
    assert virtual_clock() == started


@pytest.mark.timeout(30)
async def test_elapse_until_stops_at_the_virtual_limit_and_names_the_wait(
    virtual_clock: VirtualClock,
) -> None:
    started = virtual_clock()

    async def ticks() -> None:
        for _ in range(10):
            await asyncio.sleep(1.0)

    task = asyncio.ensure_future(ticks())
    try:
        with pytest.raises(
            AssertionError, match="2.5s of virtual time waiting for the bell"
        ):
            await virtual_clock.elapse_until(
                lambda: False, limit=2.5, description="the bell"
            )
        # The ticks at 1.0 s and 2.0 s fired; the one at 3.0 s is past the limit.
        assert virtual_clock() == pytest.approx(started + 2.0)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.timeout(30)
async def test_elapse_until_without_a_timer_names_the_real_event_it_needs(
    virtual_clock: VirtualClock,
) -> None:
    started = virtual_clock()
    with pytest.raises(AssertionError, match="the reply.*real event"):
        await virtual_clock.elapse_until(
            lambda: False, limit=5.0, description="the reply"
        )
    assert virtual_clock() == started


@pytest.mark.timeout(30)
async def test_elapse_until_refuses_a_limit_that_is_not_a_non_negative_number(
    virtual_clock: VirtualClock,
) -> None:
    for limit in (-1.0, math.inf, math.nan):
        with pytest.raises(ValueError, match="limit"):
            await virtual_clock.elapse_until(lambda: True, limit=limit)


def test_wait_until_returns_the_value_once_a_real_thread_delivers_it() -> None:
    box: list[int] = []
    threading.Timer(0.05, lambda: box.append(41)).start()
    assert wait_until(lambda: box and box[0] + 1, timeout=10.0) == 42


def test_wait_until_names_what_it_waited_for_when_the_bound_runs_out() -> None:
    with pytest.raises(AssertionError, match="the radio to answer"):
        wait_until(lambda: False, timeout=0.05, description="the radio to answer")


async def test_await_until_polls_real_time_on_a_real_loop() -> None:
    box: list[int] = []
    threading.Timer(0.05, lambda: box.append(1)).start()
    assert await await_until(lambda: box and box[0], timeout=10.0) == 1


@pytest.mark.parametrize("synchronous", [False, True], ids=["async", "sync"])
async def test_default_wait_keeps_real_deadline_when_virtual_time_advances(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    synchronous: bool,
) -> None:
    monkeypatch.setattr(
        timing,
        "time",
        types.SimpleNamespace(monotonic=lambda: 10.0, sleep=lambda _: None),
    )
    samples: list[float] = []

    def delivered() -> int:
        samples.append(virtual_clock.advance(0.5))
        return 42 if len(samples) == 3 else 0

    if synchronous:
        assert wait_until(delivered, timeout=0.25) == 42
    else:
        assert await await_until(delivered, timeout=0.25) == 42
    assert len(samples) == 3


@pytest.mark.timeout(30)
async def test_await_until_delivers_real_socket_io_without_advancing_virtual_time(
    virtual_clock: VirtualClock,
) -> None:
    started = virtual_clock()
    timer_fired = asyncio.Event()
    loop = asyncio.get_running_loop()
    handle = loop.call_later(0.01, timer_fired.set)
    reader, writer = socket.socketpair()
    reader.setblocking(False)
    received = asyncio.create_task(loop.sock_recv(reader, 1))
    loop.call_soon(writer.sendall, b"x")
    try:
        assert await await_until(received.done, description="the socket byte")
        assert await received == b"x"
        assert virtual_clock() == started
        assert not timer_fired.is_set()
    finally:
        handle.cancel()
        received.cancel()
        await asyncio.gather(received, return_exceptions=True)
        reader.close()
        writer.close()


@pytest.mark.timeout(30)
async def test_await_until_observes_explicit_elapse_without_driving_the_clock(
    virtual_clock: VirtualClock,
) -> None:
    started = virtual_clock()
    delivered: list[int] = []
    handle = asyncio.get_running_loop().call_later(0.25, delivered.append, 42)
    waiter = asyncio.create_task(
        await_until(lambda: delivered and delivered[0], clock=virtual_clock)
    )
    try:
        await asyncio.sleep(0)
        assert virtual_clock() == started
        assert not waiter.done()
        await virtual_clock.elapse(0.25)
        assert await waiter == 42
        assert virtual_clock() - started == pytest.approx(0.25)
    finally:
        handle.cancel()
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.parametrize("synchronous", [False, True], ids=["async", "sync"])
async def test_virtual_wait_observes_explicit_clock_advances_and_deadline(
    virtual_clock: VirtualClock,
    synchronous: bool,
) -> None:
    started = virtual_clock()

    def missing_event() -> bool:
        virtual_clock.advance(0.125)
        return False

    with pytest.raises(
        AssertionError,
        match=r"condition not met.*a missing event.*virtual clock not advanced\?",
    ):
        if synchronous:
            wait_until(
                missing_event,
                timeout=0.25,
                description="a missing event",
                clock=virtual_clock,
            )
        else:
            await await_until(
                missing_event,
                timeout=0.25,
                description="a missing event",
                clock=virtual_clock,
            )
    assert virtual_clock() - started == pytest.approx(0.25)


@pytest.mark.parametrize("synchronous", [False, True], ids=["async", "sync"])
async def test_opt_in_virtual_deadline_does_not_read_wall_time(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    synchronous: bool,
) -> None:
    started = virtual_clock()
    wall = Mock(side_effect=AssertionError("virtual bound read wall time"))
    monkeypatch.setattr(
        timing, "time", types.SimpleNamespace(monotonic=wall, sleep=lambda _: None)
    )

    def delivered() -> bool:
        virtual_clock.advance(0.125)
        return virtual_clock() - started >= 0.25

    if synchronous:
        assert wait_until(delivered, timeout=0.5, clock=virtual_clock)
    else:
        assert await await_until(delivered, timeout=0.5, clock=virtual_clock)
    wall.assert_not_called()


@pytest.mark.timeout(30)
@pytest.mark.parametrize("synchronous", [False, True], ids=["async", "sync"])
async def test_virtual_wait_returns_a_real_thread_event_without_advancing_time(
    virtual_clock: VirtualClock,
    synchronous: bool,
) -> None:
    started = virtual_clock()
    delivered = threading.Event()
    worker = threading.Timer(0.02, delivered.set)
    worker.start()
    try:
        if synchronous:
            assert wait_until(delivered.is_set, clock=virtual_clock)
        else:
            assert await await_until(delivered.is_set, clock=virtual_clock)
        assert virtual_clock() == started
    finally:
        worker.cancel()
        worker.join()


@pytest.mark.timeout(30)
async def test_await_until_timeout_observes_an_explicit_elapse(
    virtual_clock: VirtualClock,
) -> None:
    waiter = asyncio.create_task(
        await_until(
            lambda: False,
            timeout=0.25,
            description="a missing event",
            clock=virtual_clock,
        )
    )
    try:
        await asyncio.sleep(0)
        await virtual_clock.elapse(0.25)
        with pytest.raises(
            AssertionError, match=r"condition not met.*virtual clock not advanced\?"
        ):
            await waiter
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


# -- await_until_released: a real event waiting on the virtual clock ------------------


@pytest.mark.timeout(30)
async def test_await_until_released_fires_a_timer_the_loop_is_waiting_on(
    virtual_clock: VirtualClock,
) -> None:
    """A delivery the code under test deferred to a loop timer (a throttled
    broadcast) comes once the wait has moved the clock past that timer."""
    started = virtual_clock()
    delivered: list[int] = []
    handle = asyncio.get_running_loop().call_later(0.25, delivered.append, 42)
    try:
        assert (
            await await_until_released(
                lambda: delivered and delivered[0], virtual_clock
            )
            == 42
        )
    finally:
        handle.cancel()
    # Released in steps up to the timer, and never beyond one step past it. The
    # loop fires a timer that is due within its clock resolution, and a sum of
    # steps added to a large clock value carries a rounding error: the lower
    # bound is the timer's delay minus a microsecond, not the delay itself.
    elapsed = virtual_clock() - started
    assert 0.25 - 1e-6 <= elapsed < 0.31


@pytest.mark.timeout(30)
async def test_await_until_released_moves_no_time_for_an_event_already_there(
    virtual_clock: VirtualClock,
) -> None:
    started = virtual_clock()
    assert await await_until_released(lambda: 7, virtual_clock) == 7
    assert virtual_clock() == started


@pytest.mark.timeout(30)
async def test_await_until_released_sees_what_a_released_timer_sends_over_a_socket(
    virtual_clock: VirtualClock,
) -> None:
    """The release only fires the timer; what it then puts on the wire is
    read the real way while the wait keeps polling."""
    loop = asyncio.get_running_loop()
    reader, writer = socket.socketpair()
    reader.setblocking(False)
    received: list[bytes] = []

    async def collect() -> None:
        received.append(await loop.sock_recv(reader, 4))

    task = asyncio.create_task(collect())
    handle = loop.call_later(0.1, writer.sendall, b"read")
    try:
        assert (
            await await_until_released(lambda: received and received[0], virtual_clock)
            == b"read"
        )
    finally:
        handle.cancel()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        reader.close()
        writer.close()


async def test_await_until_released_names_the_released_time_when_it_gives_up(
    virtual_clock: VirtualClock,
) -> None:
    started = virtual_clock()
    with pytest.raises(
        AssertionError,
        match=r"timed out after 0\.1s and \d+(\.\d+)?s of released "
        r"virtual time waiting for a missing event",
    ) as failure:
        await await_until_released(
            lambda: False,
            virtual_clock,
            timeout=0.1,
            step=0.5,
            description="a missing event",
        )
    # The message reports exactly the virtual time the clock moved, whether a
    # slow host let the wait release once or many times before the deadline.
    match = re.search(r"(?P<released>\d+(\.\d+)?)s of released", str(failure.value))
    assert match is not None
    assert float(match.group("released")) == pytest.approx(virtual_clock() - started)


@pytest.mark.parametrize("step", [0.0, -0.05, math.nan, math.inf])
async def test_await_until_released_rejects_a_step_that_releases_nothing(
    virtual_clock: VirtualClock,
    step: float,
) -> None:
    started = virtual_clock()
    with pytest.raises(
        ValueError, match="virtual release step must be finite and positive"
    ):
        await await_until_released(lambda: False, virtual_clock, step=step)
    assert virtual_clock() == started


@pytest.mark.timeout(5)
async def test_cancelling_a_virtual_wait_releases_its_real_poll_timer(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timers: list[threading.Timer] = []

    def timer(
        interval: float,
        function: Callable[..., object],
        *,
        args: tuple[Callable[[], None]],
    ) -> threading.Timer:
        result = threading.Timer(interval, function, args=args)
        timers.append(result)
        return result

    monkeypatch.setattr(timing, "threading", types.SimpleNamespace(Timer=timer))
    waiter = asyncio.create_task(
        await_until(lambda: False, interval=10.0, clock=virtual_clock)
    )
    await asyncio.sleep(0)
    try:
        assert timers
    finally:
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    assert all(not timer.is_alive() for timer in timers)


async def test_await_until_real_loop_timeout_keeps_wall_semantics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wall = Mock(wraps=time.monotonic)
    monkeypatch.setattr(timing, "time", types.SimpleNamespace(monotonic=wall))
    with pytest.raises(AssertionError, match="waiting for a missing event"):
        await await_until(lambda: False, timeout=0.01, description="a missing event")
    assert wall.call_count >= 2


# -- MOR-5212: a timed-out real wait says how long it was stopped between two checks ----


@pytest.mark.parametrize("synchronous", [False, True], ids=["async", "sync"])
@pytest.mark.parametrize(
    ("timeout", "interval", "check_seconds", "suffix"),
    [
        pytest.param(2.5, 0.01, [0.5] * 5, "", id="no-stall"),
        pytest.param(2.5, 0.01, [3.0], "", id="no-second-check"),
        pytest.param(
            2.5,
            0.5,
            [1.5, 0.5, 0.5],
            "",
            id="not-more-than-a-second-past-the-interval",
        ),
        pytest.param(
            2.5,
            0.01,
            [0.5, 1.5, 0.5],
            "; longest pause between checks 1.5 s (the loop was stopped or blocked)",
            id="stalled",
        ),
        pytest.param(
            15.0,
            0.01,
            [0.5, 12.5, 0.5, 2.0],
            "; longest pause between checks 12.5 s (the loop was stopped or blocked)",
            id="stopped-for-long",
        ),
    ],
)
async def test_a_real_timeout_names_a_stall_between_two_checks(
    monkeypatch: pytest.MonkeyPatch,
    synchronous: bool,
    timeout: float,
    interval: float,
    check_seconds: list[float],
    suffix: str,
) -> None:
    """The fake clock moves only while a check runs, by that check's ``check_seconds``
    entry, so an entry is the gap from that check's start to the next check's start.
    The wait gives up at ``timeout``; the check that reaches it has no next check and
    no gap. Only a gap of more than a second beyond ``interval`` is named."""
    wall = [0.0]
    monkeypatch.setattr(
        timing,
        "time",
        types.SimpleNamespace(monotonic=lambda: wall[0], sleep=lambda _: None),
    )
    costs = iter(check_seconds)

    def late() -> bool:
        wall[0] += next(costs, 0.5)
        return False

    with pytest.raises(AssertionError) as raised:
        if synchronous:
            wait_until(
                late, timeout=timeout, interval=interval, description="the frame"
            )
        else:
            await await_until(
                late, timeout=timeout, interval=interval, description="the frame"
            )
    assert str(raised.value) == (
        f"timed out after {timeout}s waiting for the frame{suffix}"
    )


@pytest.mark.realtime(
    reason="stops the loop for real: a real stall must be seen as one"
)
@pytest.mark.timeout(30)
async def test_await_until_names_a_loop_that_really_was_stopped() -> None:
    """The loop is stopped after the first check and before the second, for longer
    than the whole timeout: the second check starts 2.5 s after the first."""
    checks = 0

    def stalled() -> bool:
        nonlocal checks
        checks += 1
        return False

    # The waiter first yields at the poll sleep after its first check: the loop
    # runs this then, and nothing else runs until it returns.
    asyncio.get_running_loop().call_soon(time.sleep, 2.5)
    with pytest.raises(AssertionError) as raised:
        await await_until(stalled, timeout=1.0, description="the frame")
    assert checks == 2
    named = re.fullmatch(
        r"timed out after 1\.0s waiting for the frame; longest pause between checks"
        r" (?P<seconds>\d+\.\d) s \(the loop was stopped or blocked\)",
        str(raised.value),
    )
    assert named is not None, str(raised.value)
    assert float(named.group("seconds")) >= 2.5


@pytest.mark.parametrize("interval", [0.0, -0.01, math.nan, math.inf])
@pytest.mark.parametrize("synchronous", [False, True], ids=["async", "sync"])
async def test_virtual_wait_rejects_invalid_poll_intervals(
    virtual_clock: VirtualClock,
    interval: float,
    synchronous: bool,
) -> None:
    started = virtual_clock()
    with pytest.raises(ValueError, match="finite and positive"):
        if synchronous:
            wait_until(lambda: False, interval=interval, clock=virtual_clock)
        else:
            await await_until(lambda: False, interval=interval, clock=virtual_clock)
    assert virtual_clock() == started


# -- the decorator entry point (rigplane-pro style, one fresh loop per test) ------------


@clocked
async def test_decorator_runs_the_test_on_a_virtual_loop(clock: VirtualClock) -> None:
    assert asyncio.get_running_loop().time is clock
    task = asyncio.ensure_future(asyncio.sleep(3600.0))
    await clock.elapse(3599.9)
    assert not task.done()
    await clock.elapse(0.2)
    assert task.done()
    assert clock.now == pytest.approx(3600.1)


@clocked
async def test_to_thread_runs_inline_so_thread_hops_cannot_reorder(
    clock: VirtualClock,
) -> None:
    thread_names: list[str] = []

    def work() -> int:
        thread_names.append(threading.current_thread().name)
        return 7

    assert await asyncio.to_thread(work) == 7
    assert thread_names == [threading.current_thread().name]


def test_the_global_functions_are_restored_after_a_run() -> None:
    before = _globals()
    clock = VirtualClock()
    loops: list[asyncio.AbstractEventLoop] = []

    async def scenario() -> None:
        loops.append(asyncio.get_running_loop())
        await clock.elapse(1.0)

    clock.run(scenario)
    assert _globals() == before
    assert "time" not in vars(loops[0])  # the loop's own clock was put back


@pytest.mark.parametrize("period", [0.5, 2.0])
@clocked
async def test_decorator_keeps_pytest_parametrize_and_fixtures(
    clock: VirtualClock, period: float, tmp_path: object
) -> None:
    assert tmp_path is not None
    task = asyncio.ensure_future(asyncio.sleep(period))
    await clock.elapse(period)
    assert task.done()


def test_a_scenario_that_waits_for_the_impossible_fails_instead_of_hanging() -> None:
    clock = VirtualClock()

    async def scenario() -> None:
        await asyncio.Event().wait()

    with pytest.raises(AssertionError, match="still waiting"):
        clock.run(scenario, real_timeout_s=0.2)


def test_a_scenario_that_swallows_the_watchdog_still_fails() -> None:
    clock = VirtualClock()

    async def scenario() -> str:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return "swallowed"  # e.g. a reconnect loop that absorbs cancellation
        return "never"

    with pytest.raises(AssertionError, match="still waiting"):
        clock.run(scenario, real_timeout_s=0.2)


def test_the_decorator_hands_the_clock_in_and_keeps_the_other_parameters_typed() -> (
    None
):
    seen: list[float] = []

    @clocked
    async def scenario(clock: VirtualClock, period: float) -> None:
        await clock.elapse(period)
        seen.append(clock.now)

    scenario(2.5)  # type-checks only because the clock parameter was stripped
    assert seen == [2.5]


@pytest.mark.realtime(reason="after the watchdog fires the loop runs on the real clock")
@pytest.mark.timeout(30)
def test_cleanup_that_sleeps_after_the_watchdog_fired_still_completes() -> None:
    clock = VirtualClock()
    cleaned: list[bool] = []

    async def scenario() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(
                0.01
            )  # the virtual clock is frozen; cleanup must still end
            cleaned.append(True)

    with pytest.raises(AssertionError, match="still waiting"):
        clock.run(scenario, real_timeout_s=0.2)
    assert cleaned == [True]


def test_the_first_parameter_must_be_the_clock() -> None:
    with pytest.raises(TypeError, match="first parameter"):

        @clocked
        async def scenario(other: object) -> None:  # pragma: no cover - never runs
            pass
