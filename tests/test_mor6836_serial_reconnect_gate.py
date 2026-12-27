"""MOR-6836: one serial ``soft_reconnect`` at a time (a plain flag).

Field event: after a USB serial port vanished and came back, two callers —
the serial watchdog and a command waiter's fast reconnect — each ran the
serial ``soft_reconnect`` on their own and opened the port six times within
0.48 s.  A second caller that arrives while one attempt is tearing the link
down, opening the port or gating the identity now gets the connection error
a failed attempt gives: the watchdog backs off, a command waiter waits as it
does for a failed attempt.  The two no-op returns that existed before are
unchanged — a link that already recovered, and a link the identity phase
owns (MOR-3064).

The tests drive the real IC-7300 serial radio on the fake link and the
virtual clock only.  On the old code the open counts are higher (each caller
opened the port on its own), the flag does not exist, and the identity-hold
warning carries no generations.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

import pytest

from rigplane import RadioConnectionState
from rigplane.backends._icom_serial_base import _IcomSerialRadioBase
from rigplane.exceptions import ConnectionError
from rigplane.runtime._audio_recovery import AudioRecoveryState
from rigplane.testing.timing import VirtualClock
from rigplane.types import AudioCodec
from test_icom7610_serial_radio import (
    _FakeSerialCivLink,
    _FakeUsbAudioDriver,
    _GateSerialLink,
    _connect_driven,
    _disconnect_driven,
    _drive_task,
    _gate_radio,
    _pin_time_to_clock,
)

_HOLD_LOGGER = "rigplane.backends._icom_serial_base"
_REFUSED = "another reconnect is already in progress"


class _HoldingSerialLink(_GateSerialLink):
    """A fake link whose port opens wait for the test.

    ``hold_opens`` parks every later port open on ``open_release`` and
    sets ``open_entered`` first, so a reconnect stays in flight while
    other callers arrive.  ``opens`` counts every open at entry, blocked
    or not: the initial connect is the first.
    """

    def __init__(self) -> None:
        super().__init__()
        self.hold_opens = False
        self.opens = 0
        self.open_entered = asyncio.Event()
        self.open_release = asyncio.Event()

    async def connect(self) -> None:
        self.opens += 1
        if self.hold_opens:
            self.open_entered.set()
            await self.open_release.wait()
        await super().connect()


class _IdentityGate:
    """Parks the identity gate's read until the test releases it.

    Installed after the initial connect, so ``reads`` counts only the
    gates of recoveries — one ``19 00`` read per port reopen.
    """

    def __init__(self, radio: _IcomSerialRadioBase) -> None:
        self.reads = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        radio._read_serial_identity_payload = self._read  # type: ignore[assignment]

    async def _read(self) -> bytes | None:
        self.reads += 1
        self.entered.set()
        await self.release.wait()
        return b"\x94"


def _vanish(link: _HoldingSerialLink) -> None:
    """The port vanished, and its return is slow to open."""
    link.ready = False
    link.healthy = False
    link.hold_opens = True


async def _until(
    clock: VirtualClock,
    condition: Callable[[], object],
    what: str,
    *,
    limit: float = 2.0,
) -> None:
    await clock.elapse_until(condition, limit=limit, description=what)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_two_soft_reconnects_open_the_port_once_and_gate_once(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two callers at once: one port open, one identity gate, one refusal."""
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)
    await radio._stop_civ_data_watchdog()  # only the two callers act
    gate = _IdentityGate(radio)
    _vanish(link)

    first = asyncio.create_task(radio.soft_reconnect())
    second = asyncio.create_task(radio.soft_reconnect())
    try:
        await _until(virtual_clock, link.open_entered.is_set, "the port open")
        await virtual_clock.elapse(0.0)
        # The first caller holds the port open; the second was refused
        # with the connection error a failed attempt gives.
        assert second.done(), "the second caller was not refused"
        with pytest.raises(ConnectionError) as exc_info:
            await second
        assert _REFUSED in str(exc_info.value)
        assert exc_info.value.serial_open_os_error is None
        assert link.opens == 2  # the initial connect + this one reopen
        assert not first.done()
        assert radio._serial_soft_reconnect_running is True
        assert radio.conn_state is RadioConnectionState.RECONNECTING

        link.open_release.set()
        await _until(virtual_clock, gate.entered.is_set, "the identity gate")
        assert link.opens == 2
        assert gate.reads == 1
        gate.release.set()
        await _until(virtual_clock, first.done, "the first caller to return", limit=5.0)
        await first
        assert radio.connected
        assert radio.conn_state is RadioConnectionState.CONNECTED
        assert link.opens == 2
        assert gate.reads == 1
        assert radio.serial_reconnects_total == 1
        assert radio._serial_soft_reconnect_running is False
    finally:
        link.open_release.set()
        gate.release.set()
        for caller in (first, second):
            if not caller.done():
                caller.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_watchdog_tick_during_a_command_waiters_recovery_opens_once(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The field event: the watchdog ticks while a waiter's kick is opening.

    A command waiter's fast reconnect (``_civ_rx``) holds the port open;
    the running serial watchdog must not open the port a second time: its
    tick gets the connection error, it backs off, and the waiter's own
    recovery finishes the job.
    """
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)  # the watchdog stays running
    watchdog = radio._civ_data_watchdog_task
    assert watchdog is not None and not watchdog.done()
    gate = _IdentityGate(radio)
    _vanish(link)

    with caplog.at_level(logging.WARNING, logger=_HOLD_LOGGER):
        kick = radio._civ_runtime._get_or_start_fast_reconnect_task()
        try:
            await _until(virtual_clock, link.open_entered.is_set, "the port open")
            assert link.opens == 2
            assert radio._serial_soft_reconnect_running is True

            # Past many watchdog ticks: the first is refused, then the loop
            # backs off.
            await virtual_clock.elapse(radio._SERIAL_WATCHDOG_INTERVAL_S * 100)
            assert link.opens == 2  # no second open
            assert not watchdog.done()
            refused = [
                record.getMessage()
                for record in caplog.records
                if record.levelno == logging.WARNING
                if "soft reconnect failed" in record.getMessage()
            ]
            assert len(refused) == 1
            assert _REFUSED in refused[0]

            link.open_release.set()
            await _until(virtual_clock, gate.entered.is_set, "the identity gate")
            assert gate.reads == 1
            gate.release.set()
            await _until(virtual_clock, kick.done, "the waiter's recovery", limit=5.0)
            assert kick.result() is None
            assert radio.connected
            assert link.opens == 2
            assert gate.reads == 1
            assert not watchdog.done()
            assert radio._serial_soft_reconnect_running is False
        finally:
            link.open_release.set()
            gate.release.set()
            if not kick.done():
                kick.cancel()
            await asyncio.gather(kick, return_exceptions=True)
            await _disconnect_driven(radio, virtual_clock)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_watchdog_reopens_while_previous_reconnect_audio_is_stalled(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _GateSerialLink()
    radio = _gate_radio(link)
    driver = _FakeUsbAudioDriver()
    monkeypatch.setattr(radio, "_serial_audio_driver", driver)
    monkeypatch.setattr(radio, "_audio_codec", AudioCodec.PCM_1CH_16BIT)
    events: list[AudioRecoveryState] = []
    radio._on_audio_recovery = events.append
    await _connect_driven(radio, virtual_clock)
    await radio._stop_civ_data_watchdog()
    sub = await radio.audio_session.subscribe_rx("held-rx")
    await radio._declare_serial_link_down()

    audio_entered = asyncio.Event()
    audio_release = asyncio.Event()
    start_rx = driver.start_rx

    async def hold_first_start(
        callback: Callable[[bytes], None], **kwargs: int
    ) -> None:
        if not audio_entered.is_set():
            audio_entered.set()
            await audio_release.wait()
            raise RuntimeError("the previous link's USB audio open failed")
        await start_rx(callback, **kwargs)

    monkeypatch.setattr(driver, "start_rx", hold_first_start)
    first = asyncio.create_task(radio.soft_reconnect())
    try:
        await _until(virtual_clock, audio_entered.is_set, "the stalled USB audio open")
        first_epoch = radio._civ_epoch
        link.ready = link.healthy = False
        radio._start_civ_data_watchdog()

        await _until(
            virtual_clock,
            lambda: link.connect_calls == 3 and radio.connected,
            "the watchdog to restore CI-V with USB audio still stalled",
        )
        assert radio._civ_epoch != first_epoch
        assert not first.done()

        audio_release.set()
        await _until(
            virtual_clock,
            lambda: AudioRecoveryState.RECOVERED in events,
            "audio recovery for the replacement link",
        )
        await first
        assert events == [
            AudioRecoveryState.RECOVERING,
            AudioRecoveryState.RECOVERING,
            AudioRecoveryState.RECOVERED,
        ]
        assert driver.rx_running
        assert radio.connected
    finally:
        audio_release.set()
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        await sub.release()
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_the_gate_clears_after_a_failed_reopen(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed attempt leaves no gate behind: the next caller is admitted."""
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _FakeSerialCivLink(fail_connect_calls={2})  # only the reopen fails
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)
    await radio._stop_civ_data_watchdog()
    link.ready = False
    link.healthy = False

    failed = asyncio.create_task(radio.soft_reconnect())
    try:
        await _drive_task(
            virtual_clock,
            failed,
            total=2.0,
            step=0.01,
            description="the failing reopen",
        )
        with pytest.raises(ConnectionError) as exc_info:
            await failed
        assert isinstance(exc_info.value.__cause__, OSError)
        assert radio.conn_state is RadioConnectionState.RECONNECTING
        assert radio._serial_soft_reconnect_running is False
    finally:
        if not failed.done():
            failed.cancel()
        await asyncio.gather(failed, return_exceptions=True)

    # The next caller is admitted again: it opens the port and reconnects.
    recovered = asyncio.create_task(radio.soft_reconnect())
    await _drive_task(
        virtual_clock,
        recovered,
        total=3.0,
        step=0.01,
        description="the next reconnect",
    )
    await recovered
    assert link.connect_calls == 3
    assert radio.connected
    assert radio._serial_soft_reconnect_running is False
    await _disconnect_driven(radio, virtual_clock)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_the_gate_clears_after_a_cancelled_reconnect(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled attempt leaves no gate behind: the next caller is admitted."""
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)
    await radio._stop_civ_data_watchdog()
    _vanish(link)

    cancelled = asyncio.create_task(radio.soft_reconnect())
    try:
        await _until(virtual_clock, link.open_entered.is_set, "the held port open")
        assert radio._serial_soft_reconnect_running is True
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert radio._serial_soft_reconnect_running is False
    finally:
        if not cancelled.done():
            cancelled.cancel()
        await asyncio.gather(cancelled, return_exceptions=True)

    # The next caller is admitted again: it opens the port and reconnects.
    link.hold_opens = False
    link.open_release.set()
    recovered = asyncio.create_task(radio.soft_reconnect())
    await _drive_task(
        virtual_clock,
        recovered,
        total=3.0,
        step=0.01,
        description="the next reconnect",
    )
    await recovered
    assert link.opens == 3  # the initial connect, the cancelled open, this one
    assert radio.connected
    assert radio._serial_soft_reconnect_running is False
    await _disconnect_driven(radio, virtual_clock)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_identity_hold_warning_carries_the_generations(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The hold's warning names the CI-V generation, the pump's, the I/O flag."""
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _GateSerialLink(answer_identity=False)
    radio = _gate_radio(link)
    with caplog.at_level(logging.WARNING, logger=_HOLD_LOGGER):
        await _connect_driven(radio, virtual_clock)  # held on silence
    holds = [
        record.getMessage()
        for record in caplog.records
        if "identity not accepted on" in record.getMessage()
    ]
    assert len(holds) == 1
    assert f"civ_gen={radio._civ_epoch} pump_gen=" in holds[0]
    assert f"pump_gen={radio._civ_runtime._pump_source_generation} " in holds[0]
    assert "io_failed=False" in holds[0]
    await _disconnect_driven(radio, virtual_clock)
