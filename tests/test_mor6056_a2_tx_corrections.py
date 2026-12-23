"""MOR-6056 A2 corrections: no leg without a lease after a failed
settling, and the ``tx_without_audio_during_rx_repair`` line counts only
the time the radio really transmitted without the held lease's sound.
"""

import asyncio
import contextlib
import re

import pytest
from test_audio_session_health import _ManualClock
from test_mor6056_tx_during_repair import (
    _ClosableUsbRadio,
    _WarningLines,
    _dead_capture,
    _lan_recovering,
    _listening,
    _lock_holder,
    _no_lock,
    _refuse_opens,
)

from rigplane.audio.session import AudioSession, AudioSessionState
from rigplane.testing.timing import await_until, virtual_clock

_FRAME = b"\x27\x10" * 960


class _RepairUsbRadio(_ClosableUsbRadio):
    """USB stub with the repair facts; the link reads down so the repair
    loop itself never runs — only the session's log line is exercised."""

    def __init__(self) -> None:
        super().__init__()
        self.ptt = False

    def rx_repair_link_up(self) -> bool:
        return False

    def rx_repair_connection_generation(self) -> tuple[int, int]:
        return (1, 1)

    def rx_repair_transmitting(self) -> bool:
        return self.ptt

    async def rx_repair_teardown_transport(self) -> None:
        return None

    async def rx_repair_rebuild_transport(self) -> None:
        return None

    def rx_repair_tx_admission(self):
        return contextlib.nullcontext()

    def rx_repair_report_failed(self) -> None:
        return None

    async def rx_repair_wait_device_list(self) -> None:
        return None


def _seconds(lines: list[str]) -> list[float]:
    found = []
    for line in lines:
        match = re.search(r"tx_without_audio_during_rx_repair seconds=(\d+\.\d)", line)
        if match is not None:
            found.append(float(match.group(1)))
    return found


async def test_release_beside_holder_failed_receive_settling_leaves_no_leg(
    monkeypatch,
):
    """A release beside a lock holder, then the settling fails on RECEIVE
    alone: the leg that was up when the release came must be DOWN after,
    not re-opened by the retry."""
    radio, session, sub = await _lan_recovering()
    lease = await session.acquire_tx("web")
    assert radio.state == "transmitting"

    async def fail_restart(*args, **kwargs):
        raise RuntimeError("receive gone")

    monkeypatch.setattr(session.bus, "restart_rx", fail_restart)
    holder, entered, gate = _lock_holder(session)
    try:
        await entered.wait()
        await lease.release()
        assert session.tx_demand == 0
        assert radio.state == "transmitting", "the leg was not up at the release"
        gate.set()
        await asyncio.gather(holder)
        assert radio.state != "transmitting", "a leg without a lease"
    finally:
        gate.set()
        await asyncio.gather(holder, return_exceptions=True)
        with contextlib.suppress(Exception):
            await sub.release()


@virtual_clock(real_timeout_s=300)
@pytest.mark.parametrize("personality", ["yaesu", "icom"])
async def test_release_beside_holder_failed_receive_leaves_no_leg_real(
    clock, monkeypatch, personality
):
    """Same as above on the real serial rigs (Yaesu, serial Icom)."""
    rig = await _listening(clock, monkeypatch, personality)
    rig.refused = _refuse_opens(rig, monkeypatch)
    session, pump = rig.session, rig.pump
    try:
        rig.refused.add("open_rx")
        await _dead_capture(rig, "one")
        await _no_lock(rig)
        lease = await pump.finish(session.acquire_tx("web"), "the press")
        assert rig.driver.tx_running, "the leg was not up before the release"

        async def fail_restart(*args, **kwargs):
            raise RuntimeError("receive gone")

        monkeypatch.setattr(session.bus, "restart_rx", fail_restart)
        holder, entered, gate = _lock_holder(session)
        await pump.wait_for(lambda: entered.is_set() or None, "the holder in")
        await pump.finish(lease.release(), "the release beside the holder")
        assert rig.driver.tx_running, "the leg was not up at the release"
        gate.set()
        await pump.wait_for(lambda: holder.done() or None, "the holder done")
        assert session.tx_demand == 0
        assert not rig.driver.tx_running, "a leg without a lease"
    finally:
        from test_mor6056_tx_during_repair import _close

        await _close(rig)


async def _round_setup():
    radio = _RepairUsbRadio()
    clock = _ManualClock(start=1000.0)
    session = AudioSession(radio, watchdog_interval=3600.0, monotonic=clock)
    sub = await session.subscribe_rx("web")
    lease = await session.acquire_tx("bridge")
    assert radio.tx_running
    session._state = AudioSessionState.RECOVERING
    radio.tx_running = False  # the round closed the held output
    return radio, clock, session, sub, lease


async def _cleanup(session, sub, lease, tasks) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    with contextlib.suppress(Exception):
        await lease.release()
    with contextlib.suppress(Exception):
        await sub.release()
    task = session._watchdog_task
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_tx_without_audio_press_at_round_start():
    radio, clock, session, sub, lease = await _round_setup()
    caught = _WarningLines()
    holder, entered, gate = _lock_holder(session)
    tasks = [holder]
    try:
        await entered.wait()
        radio.ptt = True
        first = asyncio.create_task(lease.push(_FRAME))
        tasks.append(first)
        assert await await_until(lambda: session._tx_without_audio_since is not None)
        clock.advance(2.0)
        await lease.push(_FRAME)
        clock.advance(4.0)
        gate.set()
        await asyncio.gather(first)
        assert _seconds(caught.lines) == [6.0], caught.lines
    finally:
        gate.set()
        caught.detach()
        await _cleanup(session, sub, lease, tasks)


async def test_tx_without_audio_press_three_seconds_into_round():
    radio, clock, session, sub, lease = await _round_setup()
    caught = _WarningLines()
    holder, entered, gate = _lock_holder(session)
    tasks = [holder]
    try:
        await entered.wait()
        clock.advance(3.0)
        radio.ptt = True
        first = asyncio.create_task(lease.push(_FRAME))
        tasks.append(first)
        assert await await_until(lambda: session._tx_without_audio_since is not None)
        clock.advance(2.0)
        await lease.push(_FRAME)
        clock.advance(4.0)
        gate.set()
        await asyncio.gather(first)
        assert _seconds(caught.lines) == [6.0], caught.lines
    finally:
        gate.set()
        caught.detach()
        await _cleanup(session, sub, lease, tasks)


async def test_tx_without_audio_press_and_release_inside_round():
    radio, clock, session, sub, lease = await _round_setup()
    caught = _WarningLines()
    holder, entered, gate = _lock_holder(session)
    tasks = [holder]
    try:
        await entered.wait()
        clock.advance(2.0)
        radio.ptt = True
        first = asyncio.create_task(lease.push(_FRAME))
        tasks.append(first)
        assert await await_until(lambda: session._tx_without_audio_since is not None)
        clock.advance(2.0)
        await lease.push(_FRAME)
        clock.advance(1.0)
        radio.ptt = False
        await lease.release()
        clock.advance(4.0)
        gate.set()
        await asyncio.gather(holder)
        await asyncio.gather(first, return_exceptions=True)
        assert _seconds(caught.lines) == [2.0], caught.lines
    finally:
        gate.set()
        caught.detach()
        await _cleanup(session, sub, lease, tasks)


async def test_tx_without_audio_held_bridge_lease_without_transmission():
    radio, clock, session, sub, lease = await _round_setup()
    caught = _WarningLines()
    holder, entered, gate = _lock_holder(session)
    tasks = [holder]
    try:
        await entered.wait()
        first = asyncio.create_task(lease.push(_FRAME))
        tasks.append(first)
        assert await await_until(lambda: session._tx_audio_while_restoring_noted)
        clock.advance(2.0)
        await lease.push(_FRAME)
        clock.advance(4.0)
        gate.set()
        await asyncio.gather(first)
        assert _seconds(caught.lines) == [], caught.lines
    finally:
        gate.set()
        caught.detach()
        await _cleanup(session, sub, lease, tasks)
