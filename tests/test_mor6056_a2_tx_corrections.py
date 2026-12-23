"""MOR-6056 A2 corrections: no leg without a lease after a failed
settling, and the ``tx_without_audio_during_rx_repair`` line counts only
the time the radio really transmitted without the held lease's sound.
"""

import asyncio
import contextlib
import re

import pytest
from test_audio_session_health import _ManualClock
from test_audio import _make_audio_bytes
from test_mor6056_tx_during_repair import (
    _ClosableUsbRadio,
    _WarningLines,
    _close_lan_radio,
    _dead_capture,
    _gated,
    _lan_recovering,
    _listening,
    _lock_holder,
    _no_lock,
    _real_lan_radio,
    _refuse_opens,
)

from rigplane.audio import AudioState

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


@pytest.mark.parametrize("edge", ["press", "release"])
async def test_an_edge_beside_a_holder_cancelled_while_it_settles(edge, monkeypatch):
    """A press, and a last release, beside a holder cancelled WHILE its
    settling is in the device I/O (not before it): after the next
    watchdog tick the leg is up, respectively closed."""
    radio, session, sub = await _lan_recovering()
    lease = None
    if edge == "release":
        lease = await session.acquire_tx("web")
        assert radio.state == "transmitting"
    holder, entered, gate = _lock_holder(session)
    try:
        await entered.wait()
        if edge == "press":
            lease = await session.acquire_tx("web")
            assert radio.state == "receiving"
            held, open_gate = _gated(monkeypatch, radio, "start_tx")
        else:
            assert lease is not None
            await lease.release()
            assert radio.state == "transmitting", "the leg closed at once"
            held, open_gate = _gated(monkeypatch, radio, "stop_tx")
        gate.set()
        assert await await_until(lambda: held.is_set())
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        open_gate.set()
        expected = "transmitting" if edge == "press" else "receiving"
        assert await await_until(lambda: radio.state == expected), radio.state
        if edge == "press":
            assert lease is not None and not lease.released
            await lease.push(_FRAME)
    finally:
        gate.set()
        await asyncio.gather(holder, return_exceptions=True)
        if lease is not None and not lease.released:
            await lease.release()
        await sub.release()


async def test_lan_listener_after_failed_restore_with_tx_only_client():
    """A new listener beside a transmit-only client after a failed
    restoration: receive cannot join the running LAN stream, so the
    released order runs (transmit down, receive up, transmit up)."""
    radio, session, sub = await _lan_recovering()
    session.mark_rx_restore_failed()
    await sub.release()
    assert session.state is AudioSessionState.IDLE
    lease = await session.acquire_tx("tx-only")
    await lease.push(_FRAME)
    assert session.state is AudioSessionState.TX_ONLY
    new = await session.subscribe_rx("web")
    assert session.bus.rx_active
    await lease.push(_FRAME)
    await new.release()
    await lease.release()


async def test_real_lan_listener_after_failed_restore_with_tx_only_client(
    monkeypatch,
):
    """The same order on the real LAN radio and its audio stream."""
    radio, session, clock = await _real_lan_radio(monkeypatch)
    try:
        sub = await session.subscribe_rx("web")
        session.mark_rx_restore_failed()
        await sub.release()
        lease = await session.acquire_tx("tx-only")
        await lease.push(b"\x00" * 1920)
        assert radio._audio_stream.state is AudioState.TRANSMITTING
        new = await session.subscribe_rx("web")
        radio._audio_transport._handle_packet(_make_audio_bytes(b"new", send_seq=1))
        packet = await new.get(timeout=2.0)
        assert packet is not None and packet.data == b"new"
        await new.release()
        await lease.release()
    finally:
        await _close_lan_radio(radio, session)


@pytest.mark.parametrize("drop", [False, True])
@pytest.mark.parametrize("failed", [False, True])
async def test_lan_leg_lost_while_restoring_lock_free(drop, failed):
    """A held browser lease whose leg went down while the receive audio
    is being restored, with the session lock FREE: its next frames bring
    the leg back up on a network radio, whether the lease drops its
    frames while the lock is held or not, and whether the restoration
    has already failed or is still running."""
    radio, session, sub = await _lan_recovering()
    lease = await session.acquire_tx("web", never_waits=drop)
    assert radio.state == "transmitting"
    try:
        if failed:
            session.mark_rx_restore_failed()
        radio.state = "receiving"
        assert session._restoring() and not session._lock.locked()
        for _ in range(5):
            await lease.push(_FRAME)
        assert radio.state == "transmitting", "held browser lease stays silent"
    finally:
        with contextlib.suppress(Exception):
            await lease.release()
        with contextlib.suppress(Exception):
            await sub.release()


@pytest.mark.parametrize("drop", [False, True])
async def test_real_lan_failed_reestablish_then_frames(monkeypatch, drop):
    """The same on the real LAN radio: a failed re-establish leaves the
    stream down, and the held lease's next frames bring transmit back,
    for a lease with and without the drop-while-locked property."""
    radio, session, clock = await _real_lan_radio(monkeypatch)
    try:
        sub = await session.subscribe_rx("web")
        lease = await session.acquire_tx("web", never_waits=drop)
        assert radio._audio_stream.state is AudioState.TRANSMITTING

        async def boom(*args, **kwargs):
            raise RuntimeError("receive gone")

        monkeypatch.setattr(session.bus, "restart_rx", boom)
        session._state = AudioSessionState.RECOVERING
        with contextlib.suppress(Exception):
            await session.reestablish()
        if radio._audio_stream.state is AudioState.TRANSMITTING:
            await radio.stop_tx()
        for _ in range(5):
            await lease.push(b"\x00" * 1920)
        assert radio._audio_stream.state is AudioState.TRANSMITTING
        with contextlib.suppress(Exception):
            await sub.release()
    finally:
        await _close_lan_radio(radio, session)


@pytest.mark.parametrize("drop", [False, True])
async def test_failed_listener_arm_after_failed_restore_next_frame_recovers(
    monkeypatch, drop
):
    """A transmit-only client after a failed restoration, then a new
    listener whose receive arm fails: its ``subscribe_rx`` raises, the
    transmit leg is down, and the transmit client's next frame brings
    the leg up again — ``_exclusive`` is the only place that settles
    transmit after a failure. For a lease with and without the
    drop-while-locked property."""
    radio, session, sub = await _lan_recovering()
    session.mark_rx_restore_failed()
    await sub.release()
    assert session.state is AudioSessionState.IDLE
    lease = await session.acquire_tx("tx-only", never_waits=drop)
    try:
        await lease.push(_FRAME)
        assert radio.state == "transmitting"
        original_start_rx = radio.start_rx

        async def fail_rx(callback, *, jitter_depth=None):
            raise RuntimeError("receive gone")

        monkeypatch.setattr(radio, "start_rx", fail_rx)
        with pytest.raises(RuntimeError):
            await session.subscribe_rx("web")
        assert radio.state != "transmitting", "the failed arm left the leg up"
        monkeypatch.setattr(radio, "start_rx", original_start_rx)
        await lease.push(_FRAME)
        assert radio.state == "transmitting", "the next frame lost the leg"
    finally:
        with contextlib.suppress(Exception):
            await lease.release()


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
