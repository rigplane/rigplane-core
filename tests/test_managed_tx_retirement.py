"""MOR-4936: release on the old command path before deliberate retirement."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from rigplane.backends.icom7610 import Icom7610SerialRadio
from rigplane.backends.rigctld_client.radio import RigctldClientRadio
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.state_store import StateStore
from rigplane.core.types import CivFrame
from rigplane.commands import parse_civ_frame
from rigplane.core.tx_observation import ObservedPtt
from rigplane.diagnostics.contributors.radio import RadioContributor
from rigplane.runtime.radio import CoreRadio, RadioConnectionState
from rigplane.runtime._control_phase import ControlPhaseSessionMechanism
from rigplane.runtime.managed_tx_composition import ManagedTxComposition
from rigplane.runtime.managed_tx_state import ActuationOperation, ActuationResult
from rigplane.testing.timing import virtual_clock
from rigplane.web.managed_tx_view import build_managed_tx_view
from datetime import UTC, datetime


class Path:
    def __init__(self, events, available=True):
        self.events = events
        self.send_seq = 0
        self.io_available = available
        self.connected = available
        self._udp_transport = object() if available else None
        self.last_valid_frame_monotonic = None
        self.serial_open_os_error = None
        self._link_health = None

    async def write_civ(self, frame, *, is_current=None):
        assert self.io_available
        assert is_current is None or is_current()
        parsed = parse_civ_frame(frame)
        if parsed.command == 0x1C and parsed.sub == 0:
            self.events.append("on" if parsed.data == b"\x01" else "off")
        await asyncio.sleep(0)

    async def close(self):
        await asyncio.sleep(0)
        self.events.append("close")
        self.io_available = self.connected = False
        self._udp_transport = None

    disconnect = close


class Actuator:
    def __init__(self, path, events, result=ActuationResult.ACCEPTED):
        self.path, self.events, self.result = path, events, result
        self.wedge = False

    async def actuate(self, token, operation, *, is_current):
        if self.wedge:
            await asyncio.Event().wait()
        assert self.path.io_available
        assert is_current()
        if operation is ActuationOperation.FORCE_RECEIVE:
            self.events.append("off")
            return self.result
        return ActuationResult.ACCEPTED


async def assemble(
    tmp_path, kind, *, available=True, result=ActuationResult.ACCEPTED, production=False
):
    events = []
    path = Path(events, available)
    if kind == "yaesu":
        radio = YaesuCatRadio("/nonexistent")
        radio._transport = path
        radio._audio_driver = SimpleNamespace(stop_rx=AsyncMock(), stop_tx=AsyncMock())
        identity = path
    elif kind == "rigctld":
        radio = RigctldClientRadio(host="unused", transport=path)
        identity = path
    else:
        radio = (
            Icom7610SerialRadio(device="/nonexistent")
            if kind == "serial"
            else CoreRadio("unused", model="IC-7610")
        )
        radio._civ_transport = path
        radio._serial_civ_link = path
        radio._conn_state = RadioConnectionState.CONNECTED
        radio._session_lifecycle = SimpleNamespace(
            disconnect=AsyncMock(side_effect=path.close)
        )
        radio._control_phase._stop_watchdog = lambda: None
        radio._control_phase._stop_reconnect = lambda: None

        async def closed():
            await path.close()
            radio._conn_state = RadioConnectionState.DISCONNECTED

        radio._control_phase.disconnect = AsyncMock(side_effect=closed)
        radio._stop_serial_audio_driver = AsyncMock()
        radio._stop_civ_data_watchdog = AsyncMock()
        radio._stop_audio_watchdog = AsyncMock()
        radio._stop_civ_worker = AsyncMock()
        radio._stop_civ_rx_pump = AsyncMock()
        radio._serial_session = SimpleNamespace(
            ready=available,
            disconnect=AsyncMock(side_effect=path.close),
            control_transport=None,
        )
        identity = path
    actuator = Actuator(path, events, result)
    if production:
        actuator = radio
        radio._ensure_civ_runtime = lambda: None
        radio._civ_runtime._ensure_civ_runtime = lambda: None

        async def write(frame, wait_response=True, *, is_current=None, **kwargs):
            transport = radio._civ_transport
            assert transport is path
            await transport.write_civ(frame, is_current=is_current)
            return (
                CivFrame(to_addr=0xE0, from_addr=radio._radio_addr, command=0xFB)
                if wait_response
                else None
            )

        radio._civ_runtime._execute_civ_raw = write
    composition = ManagedTxComposition(actuator, config_path=tmp_path / "tx.json")
    radio._managed_tx_composition = composition
    store = getattr(radio, "_state_store", None) or StateStore()
    store.begin_provider_generation()
    await composition.transport_ready(identity)
    await composition.bind_state_store(store)
    await composition.authority.ptt_down("test")
    return radio, path, composition, actuator, events


@pytest.mark.parametrize("kind", ["lan", "serial", "yaesu", "rigctld"])
@virtual_clock
async def test_deliberate_disconnect_releases_before_yielding_close(
    clock, tmp_path, kind
):
    radio, path, composition, actuator, events = await assemble(tmp_path, kind)
    # A silent serial path remains writable despite connected=False.
    if kind in ("serial", "yaesu"):
        path.connected = False
    await radio.disconnect()
    assert "off" in events
    assert events.index("off") < events.index("close")
    assert not composition.authority.snapshot_nowait().state.release_required
    radio._conn_state = RadioConnectionState.DISCONNECTED
    await composition.authority.close()


@virtual_clock
async def test_lan_soft_disconnect_releases_before_close(clock, tmp_path):
    radio, path, composition, actuator, events = await assemble(tmp_path, "lan")
    await radio.soft_disconnect()
    assert events.index("off") < events.index("close")
    radio._conn_state = RadioConnectionState.DISCONNECTED
    await composition.authority.close()


@pytest.mark.parametrize("caller", ["control", "watchdog"])
@virtual_clock
async def test_stalled_stream_replacement_unkeys_old_transport(clock, tmp_path, caller):
    radio, path, composition, actuator, events = await assemble(
        tmp_path, "lan", production=True
    )
    assert events[-1] == "on"
    events.clear()
    radio._conn_state = RadioConnectionState.RECONNECTING
    radio._last_civ_data_received = -100.0
    radio._ctrl_transport = None

    async def cleanup():
        await path.close()
        radio._civ_transport = None
        events.append("rebuild")

    radio._force_cleanup_civ = cleanup
    radio._control_phase._connect_once = AsyncMock()
    radio._civ_runtime._rearm_data_watchdog_after_recovery = lambda: None
    if caller == "control":
        await radio._control_phase.soft_reconnect()
    else:
        radio.soft_reconnect = AsyncMock()
        await radio._civ_runtime._watchdog_recover()
    assert events.index("off") < events.index("close") < events.index("rebuild")
    radio._conn_state = RadioConnectionState.DISCONNECTED
    await composition.authority.close()


@pytest.mark.parametrize(
    "kind", ["lan", "lan-soft", "lan-shutdown", "serial", "yaesu", "rigctld"]
)
@virtual_clock
async def test_retirement_bound_reports_unconfirmed_release(clock, tmp_path, kind):
    radio, path, composition, actuator, events = await assemble(tmp_path, kind)
    changes = []
    composition.authority.subscribe_changes(
        lambda: changes.append(composition.authority.snapshot_nowait())
    )
    await composition._transition_lock.acquire()
    retire = radio.disconnect
    if kind == "lan-soft":
        retire = radio.soft_disconnect
    elif kind == "lan-shutdown":
        retire = ControlPhaseSessionMechanism(radio._control_phase).release
    stop = asyncio.create_task(retire())
    try:
        await clock.elapse(4.9)
        assert not stop.done()
        assert "close" not in events
        with pytest.raises(RuntimeError):
            await composition.authority.submit_ptt(True, "late-key")
        await clock.elapse(0.2)
        assert stop.done(), "retirement exceeded the shared five-second budget"
        await stop
        assert "close" in events
        state = composition.authority.snapshot_nowait().state
        assert state.release_required
        assert (
            state.last_error == "unkey unconfirmed; the radio may still be transmitting"
        )
        view = build_managed_tx_view(
            composition.authority.snapshot_nowait(),
            ObservedPtt.UNKNOWN,
            sampled_at=datetime.now(UTC),
        )
        assert view["managedTransmit"]["lastError"] == state.last_error
        assert view["txObservation"]["observedPtt"] == "unknown"
        assert any(p.state.last_error == state.last_error for p in changes)
        RadioContributor().contribute(SimpleNamespace(radio=radio), tmp_path)
        report = json.loads((tmp_path / "radio.json").read_text())
        assert report["managed_transmit"]["last_error"] == state.last_error
        assert report["managed_transmit"]["release_required"] is True
    finally:
        composition._transition_lock.release()
        if not stop.done():
            stop.cancel()
        await asyncio.gather(stop, return_exceptions=True)
        radio._conn_state = RadioConnectionState.DISCONNECTED
        terminal = asyncio.Event()
        terminal.set()
        await composition.shutdown(terminal)


@pytest.mark.parametrize("kind", ["lan", "lan-soft", "serial", "yaesu", "rigctld"])
@virtual_clock
async def test_already_down_retirement_adds_no_attempt_or_wait(clock, tmp_path, kind):
    radio, path, composition, actuator, events = await assemble(tmp_path, kind)
    path.io_available = path.connected = False
    path._udp_transport = None
    await composition._transition_lock.acquire()
    try:
        retire = radio.soft_disconnect if kind == "lan-soft" else radio.disconnect
        stop = asyncio.create_task(retire())
        await clock.elapse(0)
        assert stop.done()
        await stop
        assert "off" not in events
        assert "close" in events
        assert composition.authority.snapshot_nowait().state.release_required
    finally:
        composition._transition_lock.release()
        radio._conn_state = RadioConnectionState.DISCONNECTED
        terminal = asyncio.Event()
        terminal.set()
        await composition.shutdown(terminal)


@virtual_clock
async def test_uncertain_release_stays_owed_until_new_provider_confirms(
    clock, tmp_path
):
    radio, path, composition, actuator, events = await assemble(
        tmp_path, "rigctld", result=ActuationResult.UNCERTAIN
    )
    await radio.disconnect()
    snapshot = composition.authority.snapshot_nowait()
    assert snapshot.state.release_required
    assert (
        snapshot.state.last_error
        == "unkey unconfirmed; the radio may still be transmitting"
    )
    assert events.index("off") < events.index("close")
    new_path = Path(events)
    actuator.path = new_path
    actuator.result = ActuationResult.ACCEPTED
    await composition.transport_ready(new_path)
    assert not composition.authority.snapshot_nowait().state.release_required
    assert await composition.authority.ptt_down("new-owner") is not None
    await composition.shutdown(asyncio.Event())


@virtual_clock
async def test_serial_owner_stop_can_unkey_unresponsive_open_io_before_invalidation(
    clock, tmp_path
):
    radio, path, composition, actuator, events = await assemble(
        tmp_path, "serial", production=True
    )
    assert events[-1] == "on"
    events.clear()
    path.connected = False
    radio._conn_state = RadioConnectionState.DISCONNECTED
    await radio.disconnect()
    assert events.index("off") < events.index("close")
    assert not composition.authority.snapshot_nowait().state.release_required
    await composition.authority.close()


@pytest.mark.parametrize(
    "kind", ["lan", "lan-soft", "lan-shutdown", "serial", "yaesu", "rigctld"]
)
@virtual_clock
async def test_cancel_before_off_finishes_owner_close_then_propagates(
    clock, tmp_path, kind
):
    radio, path, composition, actuator, events = await assemble(tmp_path, kind)
    await composition._transition_lock.acquire()
    retire = radio.disconnect
    if kind == "lan-soft":
        retire = radio.soft_disconnect
    elif kind == "lan-shutdown":
        retire = ControlPhaseSessionMechanism(radio._control_phase).release
    stopping = asyncio.create_task(retire())
    try:
        await clock.elapse(0)
        assert not stopping.done()
        stopping.cancel()
        await clock.elapse(0)
        with pytest.raises(asyncio.CancelledError):
            await stopping
        assert "off" not in events
        assert "close" in events
        state = composition.authority.snapshot_nowait().state
        assert state.release_required
        assert (
            state.last_error == "unkey unconfirmed; the radio may still be transmitting"
        )
    finally:
        composition._transition_lock.release()
        radio._conn_state = RadioConnectionState.DISCONNECTED
        terminal = asyncio.Event()
        terminal.set()
        await composition.shutdown(terminal)


@pytest.mark.parametrize("caller", ["control", "watchdog"])
@virtual_clock
async def test_cancel_before_replacement_off_closes_old_path_without_rebuild(
    clock, tmp_path, caller
):
    radio, path, composition, actuator, events = await assemble(tmp_path, "lan")
    radio._conn_state = RadioConnectionState.RECONNECTING
    radio._last_civ_data_received = -100.0
    radio._ctrl_transport = None

    async def cleanup():
        await path.close()
        radio._civ_transport = None

    radio._force_cleanup_civ = cleanup
    radio._control_phase._connect_once = AsyncMock()
    radio.soft_reconnect = AsyncMock()
    radio._civ_runtime._rearm_data_watchdog_after_recovery = lambda: None
    await composition._transition_lock.acquire()
    retire = (
        radio._control_phase.soft_reconnect
        if caller == "control"
        else radio._civ_runtime._watchdog_recover
    )
    stopping = asyncio.create_task(retire())
    try:
        await clock.elapse(0)
        stopping.cancel()
        await clock.elapse(0)
        with pytest.raises(asyncio.CancelledError):
            await stopping
        assert "off" not in events
        assert events == ["close"]
        radio._control_phase._connect_once.assert_not_awaited()
        radio.soft_reconnect.assert_not_awaited()
        assert composition.authority.snapshot_nowait().state.release_required
    finally:
        composition._transition_lock.release()
        radio._conn_state = RadioConnectionState.DISCONNECTED
        terminal = asyncio.Event()
        terminal.set()
        await composition.shutdown(terminal)


@pytest.mark.parametrize("blocked_release", [False, True])
@virtual_clock
async def test_concurrent_shutdown_keeps_its_provider_until_release_drains(
    clock, tmp_path, blocked_release
):
    radio, path, composition, actuator, events = await assemble(tmp_path, "rigctld")
    started, gate = asyncio.Event(), asyncio.Event()
    original = actuator.actuate

    async def release_gate(token, operation, *, is_current):
        if operation is ActuationOperation.FORCE_RECEIVE and blocked_release:
            started.set()
            await gate.wait()
        return await original(token, operation, is_current=is_current)

    actuator.actuate = release_gate
    await composition._transition_lock.acquire()
    shutdown = asyncio.create_task(composition.shutdown(asyncio.Event()))
    await clock.elapse(0)
    stopping = asyncio.create_task(radio.disconnect())
    await clock.elapse(0)
    composition._transition_lock.release()
    try:
        await clock.elapse(0)
        if blocked_release:
            assert started.is_set()
            assert not stopping.done()
            assert composition.authority.snapshot_nowait().provider_generation == 1
            assert composition._active_provider is not None
            gate.set()
        await shutdown
        await stopping
        assert events.index("off") < events.index("close")
        assert not composition.authority.snapshot_nowait().state.release_required
    finally:
        gate.set()
        terminal = composition.authority._shutdown_termination
        if terminal is not None:
            terminal.set()
        await asyncio.gather(shutdown, stopping, return_exceptions=True)
