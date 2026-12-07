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
from rigplane.diagnostics.contributors import radio as radio_reports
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
            # A PTT set is an unkey or a key; the data-less ``1C 00`` is the
            # TX-state read a release confirms with (MOR-5293), not a write.
            if parsed.data == b"\x01":
                self.events.append("on")
            elif parsed.data:
                self.events.append("off")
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

        # The fake radio answers at once: no settle window to wait out.
        radio._PTT_READBACK_SETTLE_S = 0.0

        async def write(frame, wait_response=True, *, is_current=None, **kwargs):
            transport = radio._civ_transport
            assert transport is path
            # The real send path accounts every TX-state read in the PTT
            # reply ledger (MOR-3818) and the receive pump pays it; the
            # release confirms only on a reply the ledger credits to its
            # own read, so the fake keeps the same books.
            parsed = parse_civ_frame(frame)
            ledger = radio._civ_runtime._ptt_reply_ledger
            entry = radio._civ_runtime._note_ptt_dispatch(parsed, is_current)
            try:
                await transport.write_civ(frame, is_current=is_current)
            finally:
                ledger.note_written(entry)
            if not wait_response:
                return None
            if parsed.command == 0x1C and parsed.sub == 0 and not parsed.data:
                # MOR-5293: a release confirms on the TX-state read. The
                # data-less ``1C 00`` is that read, and a radio answers it
                # with its real PTT: RX (the unkey just written was honoured).
                reply = CivFrame(
                    to_addr=0xE0,
                    from_addr=radio._radio_addr,
                    command=0x1C,
                    sub=0x00,
                    data=b"\x00",
                )
                ledger.note_reply(reply)
                return reply
            return CivFrame(to_addr=0xE0, from_addr=radio._radio_addr, command=0xFB)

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
        managed = radio_reports.parse_managed_transmit_report(
            report["managed_transmit"]
        )
        assert managed["last_error"] == state.last_error
        assert managed["release_required"] is True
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
async def test_serial_owner_stop_can_release_tx_on_unresponsive_open_io_before_invalidation(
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


class RigctldWire(Path):
    async def connect(self):
        if not self.connected or not hasattr(self, "_writer"):
            self._writer = object()
        self.connected = self.io_available = True

    async def command(self, command, *, is_current=None, **kwargs):
        assert self.connected
        assert is_current is None or is_current()
        if command in ("T 1", "T 0"):
            self.events.append("on" if command == "T 1" else "off")

    async def query_decoded(self, command, *, decode, **kwargs):
        return decode(["0" if command == "t" else "VFOA"])


async def production_backend(tmp_path, kind, *, preconnected=False):
    from rigplane.cli import _ManagedTxRadioSession
    from rigplane.runtime.managed_tx_composition import install_managed_tx_composition

    events = []
    if kind == "rigctld":
        path = RigctldWire(events)
        radio = RigctldClientRadio(host="unused", transport=path)
    else:
        radio = YaesuCatRadio("/nonexistent", profile="ftx1")
        path = radio._transport

        async def connect():
            path._connected = True
            path._writer = SimpleNamespace(close=lambda: None, wait_closed=AsyncMock())

        async def query(command, **kwargs):
            if command == "ID;":
                return "ID" + radio.profile.expected_identity_ids[0]
            if command == "TX;":
                return "TX0"
            raise OSError("unimplemented fake wire query")

        async def write(command, *, is_current=None, **kwargs):
            assert path.io_available
            assert is_current is None or is_current()
            if command in ("TX1;", "TX0;"):
                events.append("on" if command == "TX1;" else "off")

        original_close = path.close

        async def close():
            events.append("close")
            await original_close()

        path.connect = connect
        path.query = query
        path.write = write
        path.close = close
    if preconnected:
        await radio.connect()
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    await _ManagedTxRadioSession(radio, composition).__aenter__()
    return radio, path, composition, events


@virtual_clock
async def test_preconnected_yaesu_session_passes_startup_currency_check(
    clock, tmp_path
):
    from rigplane.cli import _ManagedTxRadioSession

    radio, path, composition, events = await production_backend(
        tmp_path, "yaesu", preconnected=True
    )
    try:
        store = StateStore()
        await composition.bind_state_store(store)
        composition.validate_state_store(store)
        identity = composition.command_path_identity
        await _ManagedTxRadioSession(radio, composition).__aenter__()
        assert composition.command_path_identity is identity
        await composition.authority.ptt_down("operator")
        assert events[-1] == "on"
        await radio.disconnect()
        assert events.index("on") < events.index("off") < events.index("close")
        assert not composition.authority.snapshot_nowait().state.release_required
    finally:
        await radio.disconnect()
        terminal = asyncio.Event()
        terminal.set()
        await composition.shutdown(terminal)


@pytest.mark.parametrize("kind", ["rigctld", "yaesu", "yaesu-recovered"])
@virtual_clock
async def test_production_session_disconnect_uses_registered_identity(
    clock, tmp_path, kind
):
    radio, path, composition, events = await production_backend(tmp_path, kind)
    store = StateStore()
    await composition.bind_state_store(store)
    try:
        if kind == "yaesu-recovered":
            previous_writer = path._writer
            poller = radio.create_observation_poller(callback=lambda observations: None)
            poller.bind_provider_generation(
                capture=lambda: store.provider_generation,
                advance=store.begin_provider_generation,
            )
            for _ in range(5):
                path._stats.record_error("fake lost link")
            reconnect = asyncio.create_task(poller._try_reconnect())
            await clock.elapse(1.0)
            await reconnect
            assert path._writer is not previous_writer
            assert composition.command_path_identity is path._writer
            events.clear()
        await composition.authority.ptt_down("operator")
        assert events[-1] == "on"
        await radio.disconnect()
        assert events.index("on") < events.index("off") < events.index("close")
        assert not composition.authority.snapshot_nowait().state.release_required
    finally:
        terminal = asyncio.Event()
        terminal.set()
        await composition.shutdown(terminal)


class HttpWriter:
    def __init__(self):
        self.buffer = bytearray()

    def write(self, data):
        self.buffer.extend(data)

    async def drain(self):
        pass

    @property
    def status(self):
        return int(self.buffer.split(b" ", 2)[1])

    @property
    def payload(self):
        return json.loads(self.buffer.split(b"\r\n\r\n", 1)[1])


async def http(server, method, path, payload=None):
    body = json.dumps(payload or {}).encode()
    reader = asyncio.StreamReader()
    reader.feed_data(body)
    reader.feed_eof()
    writer = HttpWriter()
    await server._handle_http(
        writer, method, path, headers={"content-length": str(len(body))}, reader=reader
    )
    return writer


async def production_web(tmp_path, kind="rigctld"):
    from rigplane.web.server import WebConfig, WebServer
    from rigplane.web.web_startup import attach_managed_tx_composition

    radio, path, composition, events = await production_backend(tmp_path, kind)
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    server.command_queue.bind_connection_generation(lambda: path)
    await composition.bind_state_store(server.command_state_store)
    attach_managed_tx_composition(server, composition)
    return server, radio, path, composition, events


async def drain_positive_command(server):
    from rigplane.runtime._poller_types import (
        execute_command_queue_entry,
        execute_positive_tx_queue_entry,
        validate_command_queue_entry_currency,
    )

    await server.command_queue.wait()
    entry = server.command_queue.take_entry()
    assert entry is not None
    validate_command_queue_entry_currency(
        entry,
        now=asyncio.get_running_loop().time(),
        provider_generation=server.command_state_store.provider_generation,
        connection_generation=server.command_queue.capture_connection_generation(),
        session_is_live=server.command_queue.session_is_live,
        require_connection_generation=True,
    )
    await execute_command_queue_entry(entry, execute_positive_tx_queue_entry)


@pytest.mark.parametrize("kind", ["rigctld", "yaesu"])
@pytest.mark.parametrize("entry", ["backend", "session"])
@virtual_clock
async def test_production_backend_reconnect_republishes_provider(
    clock, tmp_path, kind, entry
):
    from rigplane.cli import _ManagedTxRadioSession
    from rigplane.runtime.managed_tx_state import ManagedTxOutcome

    radio, path, composition, events = await production_backend(tmp_path, kind)
    await composition.bind_state_store(StateStore())
    try:
        old_identity = composition.command_path_identity
        await composition.authority.ptt_down("before")
        assert events[-1] == "on"
        await radio.disconnect()
        assert not composition.authority.snapshot_nowait().state.release_required
        if entry == "backend":
            await radio.connect()
        else:
            await _ManagedTxRadioSession(radio, composition).__aenter__()
        assert radio.connected
        assert (
            await composition.authority.ptt_down("after") is ManagedTxOutcome.ACCEPTED
        )
        assert events[-1] == "on"
        assert events.count("on") == 2
        assert composition.command_path_identity is not old_identity
        assert not composition.authority.provider_retiring
    finally:
        await radio.disconnect()
        terminal = asyncio.Event()
        terminal.set()
        await composition.shutdown(terminal)


@virtual_clock
async def test_rigctld_reconnect_publishes_writer_reopened_by_startup_ptt_timeout(
    clock, tmp_path, monkeypatch
):
    from rigplane.runtime.managed_tx_composition import install_managed_tx_composition
    from rigplane.runtime.managed_tx_state import ManagedTxOutcome

    class Stream:
        def __init__(self, *, timeout_ptt=False):
            self.closed = False
            self.timeout_ptt = timeout_ptt
            self.writes = []
            self.responses = asyncio.Queue()

        def write(self, data):
            self.writes.append(data)
            reply = b"VFOA\n" if data == b"v\n" else b"RPRT 0\n"
            if data == b"t\n":
                reply = TimeoutError() if self.timeout_ptt else b"0\n"
            self.responses.put_nowait(reply)

        async def readline(self):
            reply = await self.responses.get()
            if isinstance(reply, TimeoutError):
                raise reply
            return reply

        async def drain(self):
            pass

        async def read(self, size):
            raise TimeoutError

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

        async def wait_closed(self):
            pass

    old, timed_out, reopened = Stream(), Stream(timeout_ptt=True), Stream()
    opening = AsyncMock(
        side_effect=[(stream, stream) for stream in (old, timed_out, reopened)]
    )
    monkeypatch.setattr(asyncio, "open_connection", opening)
    radio = RigctldClientRadio(host="unused")
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    store = StateStore()
    radio.bind_provider_generation(advance=store.begin_provider_generation)
    await radio.connect()
    await composition.bind_state_store(store)
    try:
        assert (
            await composition.authority.ptt_down("before") is ManagedTxOutcome.ACCEPTED
        )
        await radio.disconnect()
        generation = store.provider_generation
        await radio.connect()
        assert timed_out.closed
        assert timed_out.writes == [b"v\n", b"t\n"]
        assert store.provider_generation == generation + 1
        assert radio.connected and radio._transport._writer is reopened
        assert composition.command_path_identity is reopened
        assert not composition.authority.provider_retiring
        assert (
            await composition.authority.ptt_down("after") is ManagedTxOutcome.ACCEPTED
        )
        assert reopened.writes[-1] == b"T 1\n"
    finally:
        await radio.disconnect()
        terminal = asyncio.Event()
        terminal.set()
        await composition.shutdown(terminal)


@pytest.mark.parametrize("kind", ["rigctld", "yaesu"])
@virtual_clock
async def test_operator_api_reconnect_republishes_provider(
    clock, tmp_path, kind, monkeypatch
):
    import rigplane.runtime.managed_tx_authority as authority_module
    import rigplane.runtime.managed_tx_effect_lane as lane_module

    clock.scope_to(monkeypatch, authority_module)
    clock.scope_to(monkeypatch, lane_module)
    server, radio, path, composition, events = await production_web(tmp_path, kind)
    drain = None
    try:
        for attempt in range(2):
            if attempt:
                response = await http(server, "POST", "/api/v1/radio/disconnect")
                assert response.status == 200, response.payload
                response = await http(server, "POST", "/api/v1/radio/connect")
                assert response.status == 200, response.payload
                assert radio.connected
            drain = asyncio.create_task(drain_positive_command(server))
            response = await http(
                server,
                "POST",
                "/api/v1/managed-transmit/command",
                {"operation": "transmit_on"},
            )
            assert response.status == 202, (
                attempt,
                response.payload,
                events,
                composition.authority.snapshot_nowait(),
            )
            await drain
            await clock.elapse(0)
            assert events[-1] == "on"
        assert events.count("on") == 2
    finally:
        if drain is not None:
            drain.cancel()
            await asyncio.gather(drain, return_exceptions=True)
        await radio.disconnect()
        terminal = asyncio.Event()
        terminal.set()
        await composition.shutdown(terminal)


@pytest.mark.parametrize("kind", ["rigctld", "yaesu"])
@virtual_clock
async def test_operator_disconnect_after_provider_loss_publishes_warning(
    clock, tmp_path, kind
):
    server, radio, path, composition, events = await production_web(tmp_path, kind)
    try:
        await composition.authority.ptt_down("operator")
        assert events[-1] == "on"
        server.command_state_store.begin_provider_generation()
        await path.close()
        assert composition.command_path_identity is None
        events.clear()
        response = await http(server, "POST", "/api/v1/radio/disconnect")
        assert response.status == 200, response.payload
        assert events == ["close"]
        warning = "unkey unconfirmed; the radio may still be transmitting"
        response = await http(server, "GET", "/api/v1/managed-transmit")
        assert response.payload["managedTransmit"]["releaseRequired"] is True
        assert response.payload["managedTransmit"]["lastError"] == warning
        RadioContributor().contribute(SimpleNamespace(radio=radio), tmp_path)
        report = json.loads((tmp_path / "radio.json").read_text())
        managed = radio_reports.parse_managed_transmit_report(
            report["managed_transmit"]
        )
        assert managed["release_required"] is True
        assert managed["last_error"] == warning
    finally:
        terminal = asyncio.Event()
        terminal.set()
        await composition.shutdown(terminal)


@virtual_clock
async def test_operator_api_disconnect_delivers_unconfirmed_warning(
    clock, tmp_path, monkeypatch
):
    import rigplane.runtime.managed_tx_authority as authority_module
    import rigplane.runtime.managed_tx_effect_lane as lane_module

    clock.scope_to(monkeypatch, authority_module)
    clock.scope_to(monkeypatch, lane_module)
    server, radio, path, composition, events = await production_web(tmp_path)
    drain = asyncio.create_task(drain_positive_command(server))
    response = await http(
        server, "POST", "/api/v1/managed-transmit/command", {"operation": "transmit_on"}
    )
    assert response.status == 202, (
        response.payload,
        events,
        composition.authority.snapshot_nowait(),
    )
    await drain
    await clock.elapse(0)
    assert events[-1] == "on"
    await composition._transition_lock.acquire()
    stop = asyncio.create_task(http(server, "POST", "/api/v1/radio/disconnect"))
    try:
        await clock.elapse(5.1)
        assert stop.done()
        assert (await stop).status == 200
        response = await http(server, "GET", "/api/v1/managed-transmit")
        warning = "unkey unconfirmed; the radio may still be transmitting"
        assert response.status == 200
        assert response.payload["managedTransmit"]["lastError"] == warning
        assert response.payload["managedTransmit"]["releaseRequired"] is True
        assert response.payload["txObservation"]["observedPtt"] == "unknown"
        RadioContributor().contribute(SimpleNamespace(radio=radio), tmp_path)
        report = json.loads((tmp_path / "radio.json").read_text())
        managed = radio_reports.parse_managed_transmit_report(
            report["managed_transmit"]
        )
        assert managed["last_error"] == warning
        assert managed["release_required"] is True
    finally:
        composition._transition_lock.release()
        terminal = asyncio.Event()
        terminal.set()
        await composition.shutdown(terminal)


@virtual_clock
async def test_tot_api_remains_writable_after_operator_disconnect(clock, tmp_path):
    server, radio, path, composition, events = await production_web(tmp_path)
    try:
        assert (await http(server, "POST", "/api/v1/radio/disconnect")).status == 200
        response = await http(
            server, "PUT", "/api/v1/managed-transmit/tot", {"configuredSeconds": 42}
        )
        assert response.status == 200, response.payload
        assert (await composition.authority.get_tot_config()).timeout_seconds == 42
        from rigplane.runtime.managed_tx_config import ManagedTxTotConfigStore

        assert (
            ManagedTxTotConfigStore(tmp_path / "tx.json").config.timeout_seconds == 42
        )
    finally:
        terminal = asyncio.Event()
        terminal.set()
        await composition.shutdown(terminal)


class EofWebSocket:
    outbound_progress = 0

    def __init__(self):
        self.messages = []

    async def send_text(self, text):
        self.messages.append(json.loads(text))

    async def recv(self):
        raise EOFError


@pytest.mark.parametrize("release", ["ptt_up", "owner_disconnect"])
@virtual_clock
async def test_ws_owner_can_release_during_operator_retirement(
    clock, tmp_path, monkeypatch, release
):
    import rigplane.runtime.managed_tx_authority as authority_module
    import rigplane.runtime.managed_tx_effect_lane as lane_module
    from rigplane.web.handlers.control import ControlHandler

    clock.scope_to(monkeypatch, authority_module)
    clock.scope_to(monkeypatch, lane_module)
    server, radio, path, composition, events = await production_web(tmp_path)
    ws = EofWebSocket()
    handler = ControlHandler(
        ws=ws,
        radio=radio,
        server=server,
        server_version="test",
        radio_model=radio.model,
        session_id="owner",
        managed_tx_authority=composition.authority,
    )
    server.command_queue.register_session("owner")
    drain = asyncio.create_task(drain_positive_command(server))
    await handler._handle_text(
        json.dumps({"type": "cmd", "id": "down", "name": "ptt_on", "params": {}})
    )
    await drain
    assert events[-1] == "on"
    await composition._transition_lock.acquire()
    stop = asyncio.create_task(http(server, "POST", "/api/v1/radio/disconnect"))
    try:
        await clock.elapse(0)
        assert composition.authority.provider_retiring
        with pytest.raises(RuntimeError):
            await composition.authority.submit_ptt(True, "new-owner")
        drain = asyncio.create_task(drain_positive_command(server))
        response = await http(
            server,
            "POST",
            "/api/v1/managed-transmit/command",
            {"operation": "transmit_on"},
        )
        await asyncio.gather(drain, return_exceptions=True)
        assert response.status == 503, response.payload
        assert events.count("on") == 1
        if release == "ptt_up":
            await handler._handle_text(
                json.dumps({"type": "cmd", "id": "up", "name": "ptt_off", "params": {}})
            )
            assert ws.messages[-1]["ok"] is True, ws.messages[-1]
        else:
            await handler.run()
        await clock.elapse(0)
        assert events[-1] == "off"
        assert not composition.authority.snapshot_nowait().state.release_required
    finally:
        composition._transition_lock.release()
        await clock.elapse(5.1)
        await stop
        terminal = asyncio.Event()
        terminal.set()
        await composition.shutdown(terminal)


@virtual_clock
async def test_core_lifecycle_and_shutdown_share_one_retirement_budget(clock, tmp_path):
    from rigplane.runtime.session_lifecycle import (
        AttemptOutcome,
        AttemptResult,
        CoreRadioSessionLifecycle,
    )

    radio, path, composition, actuator, events = await assemble(
        tmp_path, "lan", production=True
    )
    radio._session_lifecycle = CoreRadioSessionLifecycle(radio._session_mechanism)
    radio._control_phase.connect_attempt = AsyncMock(
        return_value=AttemptResult(AttemptOutcome.CONNECTED)
    )
    del radio._control_phase.disconnect
    radio._ctrl_transport = SimpleNamespace(
        my_id=1,
        remote_id=2,
        send_tracked=AsyncMock(),
        disconnect=AsyncMock(),
    )
    await radio._session_lifecycle.connect()
    started, gate = asyncio.Event(), asyncio.Event()

    async def retire_provider(event):
        started.set()
        await gate.wait()

    composition._retire_provider = retire_provider
    shutdown = asyncio.create_task(composition.shutdown(asyncio.Event()))
    await clock.elapse(0)
    assert started.is_set()
    stopping = asyncio.create_task(radio.disconnect())
    try:
        await clock.elapse(4.9)
        assert "close" not in events
        await clock.elapse(0.1)
        assert "close" in events, "nested teardown spent a second five-second budget"
        assert stopping.done()
        await stopping
        assert not shutdown.done()
    finally:
        gate.set()
        await clock.elapse(10)
        await asyncio.gather(shutdown, stopping, return_exceptions=True)
