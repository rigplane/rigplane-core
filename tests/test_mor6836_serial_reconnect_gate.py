"""MOR-6836: serial port ownership, cancellation and managed TX retirement."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from rigplane import RadioConnectionState
from rigplane.backends._icom_serial_base import _IcomSerialRadioBase
from rigplane.backends.ic705 import Ic705SerialRadio
from rigplane.core.state_store import StateStore
from rigplane.exceptions import ConnectionError
from rigplane.runtime import _civ_rx, managed_tx_authority, managed_tx_effect_lane
from rigplane.runtime import radio as radio_runtime
from rigplane.runtime._audio_recovery import AudioRecoveryState
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.runtime.managed_tx_state import ManagedTxOutcome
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
@pytest.mark.parametrize("automatic", [False, True])
async def test_three_operator_connects_after_disconnect_share_the_open(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    automatic: bool,
) -> None:
    from rigplane.web.server import WebConfig, WebServer
    from test_web_server_coverage import _FakeWriter, _response_json

    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    link.model_id = 0xA4
    radio = Ic705SerialRadio(
        device="/dev/null", civ_link=link, _enumerate_serial_ports_fn=lambda: []
    )
    await _connect_driven(radio, virtual_clock)
    await _disconnect_driven(radio, virtual_clock)
    server = WebServer(radio, WebConfig(port=0))
    link.hold_opens = True
    writers = [_FakeWriter() for _ in range(3)]
    # Queue every request before the first port task can publish CONNECTING.
    # Either automatic recovery or the first button press owns the open.
    tasks = [asyncio.create_task(radio.soft_reconnect())] if automatic else []
    tasks.extend(
        asyncio.create_task(
            server._handle_radio_control("/api/v1/radio/connect", writer)  # type: ignore[arg-type]
        )
        for writer in writers
    )
    try:
        await _until(virtual_clock, link.open_entered.is_set, "one serial open")
        assert link.opens == 2  # initial connect and exactly one reopen
        assert not tasks[0].done()
        followers = writers if automatic else writers[1:]
        for writer in followers:
            assert _response_json(writer) == (200, {"status": "reconnecting"})
        link.open_release.set()
        await _until(virtual_clock, tasks[0].done, "the port owner to finish")
        await asyncio.gather(*tasks)
        if not automatic:
            assert _response_json(writers[0]) == (200, {"status": "connecting"})
        assert radio.connected and link.opens == 2 and link.identity_queries == 2
        assert not any(
            record.levelno >= logging.ERROR
            and "/api/v1/radio/connect" in record.getMessage()
            for record in caplog.records
        )
    finally:
        link.open_release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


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
        assert radio._serial_attempt is not None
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
        assert radio._serial_attempt is None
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
            assert radio._serial_attempt is not None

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
            assert radio._serial_attempt is None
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
        assert radio._serial_attempt is None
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
    assert radio._serial_attempt is None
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
        assert radio._serial_attempt is not None
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert radio._serial_attempt is None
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
    assert radio._serial_attempt is None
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


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_late_reconnect_cannot_report_success_during_checking(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_time_to_clock(monkeypatch, virtual_clock)
    radio = _gate_radio(_GateSerialLink())
    gate = _IdentityGate(radio)

    async def fail_read() -> bytes:
        await gate._read()
        raise OSError("unplugged")

    monkeypatch.setattr(radio, "_read_serial_identity_payload", fail_read)
    first = asyncio.create_task(radio.soft_reconnect())
    try:
        await _until(virtual_clock, gate.entered.is_set, "checking identity")
        connect = AsyncMock()
        reconnect = AsyncMock()
        monkeypatch.setattr(radio, "_serial_connect", connect)
        monkeypatch.setattr(radio, "_soft_reconnect_attempt", reconnect)
        for open_port in (radio.connect, radio.soft_reconnect):
            with pytest.raises(ConnectionError):
                await open_port()
        # Refusal must not even construct a coroutine that nobody will await.
        connect.assert_not_called()
        reconnect.assert_not_called()
        gate.release.set()
        with pytest.raises(ConnectionError, match="unplugged"):
            await first
        assert gate.reads == 1
    finally:
        gate.release.set()
        await asyncio.gather(first, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("initial", [False, True])
async def test_close_joins_late_writer_before_returning(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, initial: bool
) -> None:
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    radio = _gate_radio(link)
    if not initial:
        await _connect_driven(radio, virtual_clock)
    _vanish(link)
    unwinding = asyncio.Event()
    original_open = link.connect

    async def late_open() -> None:
        try:
            await original_open()
        except asyncio.CancelledError:
            unwinding.set()
            await link.open_release.wait()
            await _GateSerialLink.connect(link)

    monkeypatch.setattr(link, "connect", late_open)
    caller = (
        asyncio.create_task(radio.connect())
        if initial
        else radio._civ_runtime._get_or_start_fast_reconnect_task()
    )
    await _until(virtual_clock, link.open_entered.is_set, "blocked open")
    await virtual_clock.elapse(radio._SERIAL_WATCHDOG_INTERVAL_S * 2)
    with pytest.raises(ConnectionError):
        await radio.soft_reconnect()
    close = asyncio.create_task(radio.disconnect())
    try:
        await _until(virtual_clock, unwinding.is_set, "opener cancellation")
        close.cancel()
        await virtual_clock.elapse(0)
        assert not close.done()
        link.open_release.set()
        await _until(virtual_clock, close.done, "physical close")
        with pytest.raises(asyncio.CancelledError):
            await close
        with pytest.raises(ConnectionError):
            await caller
        assert caller.cancelling() == 0
        assert not link.connected and not radio.control_connected
        assert radio.conn_state is RadioConnectionState.DISCONNECTED
        assert radio._civ_transport is None and radio._civ_rx_task is None
        assert link.opens == (1 if initial else 2)
        link.hold_opens = False
        await _connect_driven(radio, virtual_clock)
        assert radio.connected
    finally:
        link.open_release.set()
        await asyncio.gather(caller, close, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_cancelled_command_opener_leaves_watchdog_retrying(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)
    watchdog = radio._civ_data_watchdog_task
    _vanish(link)
    kick = radio._civ_runtime._get_or_start_fast_reconnect_task()
    try:
        await _until(virtual_clock, link.open_entered.is_set, "command opener")
        await virtual_clock.elapse(2 * radio._SERIAL_WATCHDOG_INTERVAL_S)
        assert link.opens == 2
        kick.cancel()
        with pytest.raises(asyncio.CancelledError):
            await kick
        link.open_release.set()
        await _until(virtual_clock, lambda: radio.connected, "watchdog retry", limit=5)
        assert link.opens == 3
        assert watchdog is not None and not watchdog.done()
    finally:
        link.open_release.set()
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize("connected", [False, True])
@pytest.mark.parametrize("cancel_early", [False, True])
async def test_overlapping_stops_fence_opens_and_interrupt_only_the_pump(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    connected: bool,
    cancel_early: bool,
) -> None:
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)
    await radio._stop_civ_data_watchdog()
    await radio._civ_runtime.stop_pump()
    if not connected:
        radio._conn_state = RadioConnectionState.RECONNECTING
    cleaning, resume = asyncio.Event(), asyncio.Event()
    joining, blocked = asyncio.Event(), asyncio.Event()
    cleanups = 0

    async def cleanup() -> None:
        nonlocal cleanups
        cleanups += 1
        cleaning.set()
        await resume.wait()

    async def pump() -> None:
        try:
            await blocked.wait()
        except asyncio.CancelledError:
            joining.set()
            await blocked.wait()

    monkeypatch.setattr(radio, "_stop_serial_audio_driver", cleanup)
    radio._civ_rx_task = asyncio.create_task(pump())
    first = asyncio.create_task(radio.disconnect())
    await _until(virtual_clock, cleaning.is_set, "audio cleanup")
    second = asyncio.create_task(radio.disconnect())
    try:
        await virtual_clock.elapse(0)
        _vanish(link)
        late = radio._civ_runtime._get_or_start_fast_reconnect_task()
        await virtual_clock.elapse(0)
        assert late.done()
        with pytest.raises(ConnectionError):
            await late
        with pytest.raises(ConnectionError):
            await radio.connect()
        if not cancel_early:
            resume.set()
            await _until(virtual_clock, joining.is_set, "pump join")
        first.cancel()
        await virtual_clock.elapse(0)
        if cancel_early:
            first.cancel()
            await virtual_clock.elapse(0)
            assert not first.done() and not second.done()
            resume.set()
        await _until(virtual_clock, second.done, "shared close")
        await second
        with pytest.raises(asyncio.CancelledError):
            await first
        link.open_release.set()
        await virtual_clock.elapse(0)
        assert joining.is_set() and radio._civ_rx_task is None
        assert cleanups == 1 and link.opens == 1
        assert not link.connected
        assert radio.conn_state is RadioConnectionState.DISCONNECTED
    finally:
        blocked.set()
        resume.set()
        link.open_release.set()
        await asyncio.gather(first, second, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.asyncio
@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    "scenario",
    ["binding", "cancelled_kick", "shutdown", "lost_during_shutdown", "timeout"],
)
async def test_owed_off_reaches_replacement_before_close(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    scenario: str,
) -> None:
    """Disconnect races either an unbound command recovery or server shutdown."""
    from rigplane.cli import _ManagedTxRadioSession

    _pin_time_to_clock(monkeypatch, virtual_clock)
    for module in (
        _civ_rx,
        managed_tx_authority,
        managed_tx_effect_lane,
        radio_runtime,
    ):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=virtual_clock))
    link = _HoldingSerialLink()
    events: list[tuple[str, object | None]] = []
    link.lifecycle_events = events
    radio = _gate_radio(link)
    tx = ManagedTxComposition(
        radio, config_path=tmp_path / "managed-tx.json", previous_exit_clean=True
    )
    install_managed_tx_composition(radio, tx)
    store = StateStore()
    store.begin_provider_generation()
    await tx.bind_state_store(store)
    await _connect_driven(radio, virtual_clock)
    scope, resume = asyncio.Event(), asyncio.Event()
    prior = None
    if scenario == "shutdown":
        # Another USB loss while the previous attempt is still starting scope.
        async def stalled_scope() -> None:
            if not scope.is_set():
                scope.set()
                await resume.wait()

        monkeypatch.setattr(radio, "_scope_session_ready", stalled_scope)
        _vanish(link)
        link.open_release.set()
        prior = asyncio.create_task(radio.soft_reconnect())
        await _until(virtual_clock, scope.is_set, "scope after first rebind")
        link.open_entered.clear()
        link.open_release.clear()
    key = asyncio.create_task(tx.authority.ptt_down("serial-owner"))
    await _until(virtual_clock, key.done, "PTT ON")
    assert await key is ManagedTxOutcome.ACCEPTED
    assert tx.release_required
    events.clear()
    off = bytes(radio._commands.ptt_off(to_addr=radio._radio_addr))
    if scenario == "lost_during_shutdown":
        # The first OFF leaves over the old path but gets no acknowledgement.
        link.ptt_off_answer = None
    else:
        _vanish(link)
        store.begin_provider_generation()  # Lost the old provider with TX still owed.
    binding, allow_bind = asyncio.Event(), asyncio.Event()
    rearm = radio.rearm_managed_tx

    async def delayed_rearm() -> None:
        binding.set()
        await allow_bind.wait()
        await rearm()

    monkeypatch.setattr(radio, "rearm_managed_tx", delayed_rearm)
    terminate = asyncio.Event()
    shutdown = None
    kick = None
    if scenario in ("shutdown", "lost_during_shutdown"):
        # First signal starts shutdown while the web server still accepts Disconnect.
        shutdown = _ManagedTxRadioSession(radio, tx).begin_shutdown()
        if scenario == "lost_during_shutdown":
            await _until(virtual_clock, lambda: ("send", off) in events, "old OFF")
        await virtual_clock.elapse(0)
        assert not shutdown.done()
    else:
        await radio._stop_civ_data_watchdog()
        link.open_release.set()
        kick = radio._civ_runtime._get_or_start_fast_reconnect_task()
        await _until(virtual_clock, binding.is_set, "pending bind")
        assert radio.connected and tx.command_path_identity is None
        if scenario == "cancelled_kick":
            kick.cancel()
            await virtual_clock.elapse(0)
            assert kick.cancelled()
            assert radio._serial_attempt is not None

    close = asyncio.create_task(radio.disconnect())
    try:
        await virtual_clock.elapse(0)
        assert tx.release_required and not close.done()
        if shutdown is not None:
            if scenario == "lost_during_shutdown":
                assert tx.command_path_identity is radio._civ_transport
                _vanish(link)
            await _until(virtual_clock, link.open_entered.is_set, "watchdog reopen")
            link.ptt_off_answer = 0xFB
            link.open_release.set()
            if scenario == "shutdown":
                # The reopened port carries the owed OFF at once, before the
                # rearm that follows the identity read (MOR-6465).
                await _until(virtual_clock, lambda: ("send", off) in events, "owed OFF")
            else:
                await _until(virtual_clock, binding.is_set, "shutdown rebind")
        elif scenario == "timeout":
            await virtual_clock.elapse(4.9)
            assert not close.done() and link.connected
            await virtual_clock.elapse(0.2)
            assert close.done()
            await close
            assert tx.release_required and not link.connected
            assert ("send", off) not in events
            return
        else:
            close.cancel()
            await virtual_clock.elapse(0)
            assert not close.done()
        if scenario == "shutdown":
            del events[: events.index(("send", off))]
        else:
            events.clear()
        allow_bind.set()
        await _until(virtual_clock, close.done, "close after OFF", limit=4)
        if shutdown is not None:
            await close
            await _until(virtual_clock, shutdown.done, "drained server shutdown")
            assert await shutdown is True
        else:
            with pytest.raises(asyncio.CancelledError):
                await close
        assert events.index(("send", off)) < events.index(("disconnect", None))
        assert not tx.release_required and not link.connected
        assert link.opens == (3 if prior is not None else 2)
        if prior is not None:
            assert not prior.done()
    finally:
        resume.set()
        if prior is not None:
            await asyncio.gather(prior, return_exceptions=True)
        link.open_release.set()
        allow_bind.set()
        terminate.set()
        await virtual_clock.elapse(6)
        await asyncio.gather(close, return_exceptions=True)
        if kick is not None:
            await asyncio.gather(kick, return_exceptions=True)
        if shutdown is not None:
            await asyncio.gather(shutdown, return_exceptions=True)
        await tx.shutdown(terminate)
