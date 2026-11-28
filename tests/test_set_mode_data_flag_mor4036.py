"""MOR-4036: a mode change must not carry DATA into a mode without DATA.

Bench root cause (real IC-705, CI-V wire trace): USB-D -> CW sent
``26 00 03 01 01`` (CW with DATA on); CW cannot carry DATA, so the radio
NAKs and stays in USB-D while the fire-and-forget write still reports
``ok: true``.

This test drives the customer path through the real stack: the recorded
IC-705 LAN personality on :class:`MockIcomRadio` (with its new
``data_capable_modes`` NAK faithfulness), the production ``IcomRadio``
over UDP, and the ``set_mode`` web command through a started
``WebServer``. Only the radio and the network are fake.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any, TypeVar

import pytest

from rigplane.runtime.radio import IcomRadio
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.types import Mode
from rigplane.web.server import WebConfig, WebServer
from rigplane_testkit.icom import MockIcomRadio
from test_web_split_writes import _request
from testkit.ic705_fakes import ic705_lan_fake

#: IC-705 instruction manual: DATA exists in SSB, AM, FM (bench-verified
#: 2026-11-02: ``26 00 03 01 01`` (CW+DATA) is NAKed, ``26 00 03 00 01``
#: is ACKed). Mode bytes of those modes on the CI-V wire.
_IC705_DATA_CAPABLE_MODES = frozenset(
    int(mode) for mode in (Mode.LSB, Mode.USB, Mode.AM, Mode.FM)
)

#: Virtual-time bounds (MOR-4075): the MAIN freq/mode/data-mode acquisition
#: is fast, but the whole startup (connect + first poll round) may take
#: several poller ticks. Budgets bound a stuck run, never the expected wait:
#: elapse is deterministic, so a condition the code will ever meet is met
#: long before the budget. Each wait below is paired with the real-time
#: watchdog from ``@pytest.mark.timeout``.
_STARTUP_BUDGET_S = 60.0
_SETTLE_BUDGET_S = 30.0
_REQUEST_BUDGET_S = 30.0
_ELAPSE_STEP_S = 0.05

#: Real-time slice for the shared ``await_until`` poll inside the drivers
#: below (MOR-4075 round 2). Every iteration first waits for real delivery
#: (socket bytes, task completion) on the REAL clock without consuming
#: virtual time, and only then advances the virtual clock one step for the
#: phases parked on loop timers. Sizing: a delivery delayed by ``R`` real
#: seconds costs ``R / _REAL_SLICE_S`` virtual steps of ``_ELAPSE_STEP_S``;
#: 0.03 s tolerates over a second of loopback scheduling delay before the
#: 2 s HTTP read deadline inside ``_request`` could expire, while a stuck
#: 60 s-budget phase still fails by name after ~36 real seconds, inside the
#: ``@pytest.mark.timeout`` guard.
_REAL_SLICE_S = 0.03

_T = TypeVar("_T")


async def _elapse_until(
    clock: VirtualClock,
    condition: Callable[[], object],
    *,
    budget: float,
    step: float,
    description: str,
) -> None:
    """Wait until ``condition`` holds, mixing real delivery and virtual time.

    The MOR-4075 virtual-clock analogue of ``await_until`` for code parked
    on loop timers. Every iteration first polls ``condition`` with the
    shared ``await_until`` on the REAL clock: already-arriving socket bytes
    are observed without consuming virtual time, so a short virtual
    deadline inside the awaited work (the 2 s HTTP read in ``_request``)
    cannot expire while real delivery is merely delayed. Only when nothing
    arrives in real time does the iteration advance the clock one step
    (firing timers, settling callbacks) for the timer-parked phases — the
    poller cadence between acquisition rounds, CI-V answer timeouts.
    ``budget`` bounds a stuck run, never the expected wait; exhaustion
    raises ``AssertionError`` naming the wait.
    """
    spent = 0.0
    while True:
        try:
            await await_until(condition, timeout=_REAL_SLICE_S, description=description)
            return
        except AssertionError:
            pass  # nothing delivered in real time; timers may be missing
        if spent >= budget:
            raise AssertionError(
                f"{description} not met after {budget:g}s of virtual time; "
                "something awaits an event only a further elapse or a "
                "real event could deliver"
            )
        await clock.elapse(step)
        spent += step


async def _drive(
    clock: VirtualClock,
    coro: Coroutine[Any, Any, _T],
    description: str,
    *,
    budget: float,
    step: float = _ELAPSE_STEP_S,
) -> _T:
    """Run ``coro`` to completion, interleaving real waits and clock elapse.

    The coroutine runs as a task. Every iteration first waits for its
    completion with the shared ``await_until`` on the REAL clock, so no
    virtual time is consumed while bytes are in flight — the HTTP response
    read's 2 s ``wait_for`` measures virtual time and must not expire
    before delayed socket delivery. Only then does the iteration advance
    the clock one step for timer-parked progress (the startup sweep inside
    ``web.start``, CI-V answer timeouts). A stuck coroutine surfaces as a
    named ``AssertionError`` instead of hanging until the watchdog, and the
    task is cancelled and reaped so a failed test leaves nothing pending.
    The task's own result/exception propagates unchanged.
    """
    task: asyncio.Task[_T] = asyncio.ensure_future(coro)
    try:
        spent = 0.0
        while not task.done():
            try:
                await await_until(
                    lambda: task.done(),
                    timeout=_REAL_SLICE_S,
                    description=description,
                )
            except AssertionError:
                pass  # still in flight; advance timers below
            if task.done():
                break
            if spent >= budget:
                raise AssertionError(
                    f"{description} did not finish within {budget:g}s of virtual time"
                )
            await clock.elapse(step)
            spent += step
    except BaseException:  # noqa: BLE001 — must free the orphaned step task
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        raise
    return task.result()


@contextlib.asynccontextmanager
async def _stack(
    clock: VirtualClock,
) -> AsyncIterator[tuple[WebServer, IcomRadio, MockIcomRadio]]:
    sim = ic705_lan_fake(data_capable_modes=_IC705_DATA_CAPABLE_MODES)
    sim._mode = int(Mode.USB)
    sim._data_mode = 1  # the radio starts in USB-D
    radio = IcomRadio(
        host="127.0.0.1",
        port=sim.control_port,
        username="mor4036",
        password="mor4036",
        timeout=1.0,
        model="IC-705",
    )
    web: WebServer | None = None
    cleanup_error: BaseException | None = None
    try:
        await _drive(clock, sim.start(), "the sim to start", budget=_STARTUP_BUDGET_S)
        await _drive(
            clock,
            radio.connect(),
            "the radio to connect",
            budget=_STARTUP_BUDGET_S,
        )
        web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        await _drive(
            clock,
            web.start(),
            "the web server to start",
            budget=_STARTUP_BUDGET_S,
        )
        yield web, radio, sim
    finally:
        # Every teardown step runs even when an earlier one — or the test
        # body — fails: a budget exhaustion raises AssertionError, and a
        # watchdog cancellation raises CancelledError, neither of which a
        # narrow ``suppress(Exception)`` would catch, so ``sim.stop()``
        # (which closes UDP transports and reaps background tasks) must
        # not sit behind a fallible step. A cleanup failure is re-raised
        # only when the body passed, so the original failure is preserved
        # after cleanup was attempted.
        if web is not None:
            try:
                await _drive(
                    clock,
                    web.stop(),
                    "the web server to stop",
                    budget=_SETTLE_BUDGET_S,
                )
            except BaseException as exc:  # noqa: BLE001 — collect, keep cleaning
                cleanup_error = exc
        try:
            await _drive(
                clock,
                radio.disconnect(),
                "the radio to disconnect",
                budget=_SETTLE_BUDGET_S,
            )
        except BaseException as exc:  # noqa: BLE001 — collect, keep cleaning
            if cleanup_error is None:
                cleanup_error = exc
        try:
            await _drive(clock, sim.stop(), "the sim to stop", budget=_SETTLE_BUDGET_S)
        except BaseException as exc:  # noqa: BLE001 — collect, keep cleaning
            if cleanup_error is None:
                cleanup_error = exc
    if cleanup_error is not None:
        raise cleanup_error


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_web_set_mode_drops_data_flag_on_cw(
    virtual_clock: VirtualClock,
) -> None:
    """USB-D -> CW through the web command lands the radio in CW, DATA off."""
    async with _stack(virtual_clock) as (web, radio, sim):
        # The runtime preserves the *observed* MAIN DATA flag, so first wait
        # until the poller has read the radio's USB-D state into the cache.
        await _elapse_until(
            virtual_clock,
            lambda: radio._radio_state.main.data_mode == 1,
            budget=_STARTUP_BUDGET_S,
            step=_ELAPSE_STEP_S,
            description="MAIN observed as USB with DATA on",
        )

        status, result = await _drive(
            virtual_clock,
            _request(web, "http", "set_mode", {"mode": "CW"}),
            "the set_mode request to complete",
            budget=_REQUEST_BUDGET_S,
        )
        assert status == 200
        assert result["ok"] is True

        # The simulated radio must land in CW with DATA off: before the fix
        # the runtime sent ``26 00 03 01 01``, the radio NAKed it and stayed
        # in USB-D (this wait is the failing-first assertion).
        await _elapse_until(
            virtual_clock,
            lambda: sim._mode == int(Mode.CW),
            budget=_SETTLE_BUDGET_S,
            step=_ELAPSE_STEP_S,
            description="simulated radio reached CW",
        )
        assert sim._data_mode == 0

        # Readback through the radio API agrees.
        mode_name, _ = await _drive(
            virtual_clock,
            radio.get_mode(),
            "the mode readback",
            budget=_REQUEST_BUDGET_S,
        )
        assert mode_name == "CW"
        assert (
            await _drive(
                virtual_clock,
                radio.get_data_mode(),
                "the DATA readback",
                budget=_REQUEST_BUDGET_S,
            )
            is False
        )


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_web_set_mode_keeps_data_flag_on_lsb(
    virtual_clock: VirtualClock,
) -> None:
    """USB-D -> LSB keeps DATA: LSB is a DATA-capable mode on the IC-705."""
    async with _stack(virtual_clock) as (web, radio, sim):
        await _elapse_until(
            virtual_clock,
            lambda: radio._radio_state.main.data_mode == 1,
            budget=_STARTUP_BUDGET_S,
            step=_ELAPSE_STEP_S,
            description="MAIN observed as USB with DATA on",
        )

        status, result = await _drive(
            virtual_clock,
            _request(web, "http", "set_mode", {"mode": "LSB"}),
            "the set_mode request to complete",
            budget=_REQUEST_BUDGET_S,
        )
        assert status == 200
        assert result["ok"] is True

        await _elapse_until(
            virtual_clock,
            lambda: sim._mode == int(Mode.LSB),
            budget=_SETTLE_BUDGET_S,
            step=_ELAPSE_STEP_S,
            description="simulated radio reached LSB",
        )
        assert sim._data_mode == 1
        mode_name, _ = await _drive(
            virtual_clock,
            radio.get_mode(),
            "the mode readback",
            budget=_REQUEST_BUDGET_S,
        )
        assert mode_name == "LSB"
        assert (
            await _drive(
                virtual_clock,
                radio.get_data_mode(),
                "the DATA readback",
                budget=_REQUEST_BUDGET_S,
            )
            is True
        )
