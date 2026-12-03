"""MOR-4936: disconnect() at the RX-pump join must not drop an owed PTT-off.

Ports only the owed-PTT-off race from
``origin/claude/stop-connect-races`` (``test_disconnect_at_recovery_pump_join_writes_off``).
The two sibling races from that branch — stop joining control retirement and
connect joining a running recovery — are deliberately NOT ported here.
"""

from __future__ import annotations

import asyncio
import struct
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _helpers import wrap_civ_in_udp
from test_radio_connect import (
    ConnectMockTransport,
    _build_conninfo,
    _build_login_response,
    _build_status,
    _FakeSocket,
)

from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.core import transport
from rigplane.core.transport import ConnectionState, IcomTransport, _UdpProtocol
from rigplane.core.tx_safety import TxOutcome, TxOwner, TxSource
from rigplane.runtime import (
    _civ_rx,
    _control_phase,
    managed_radio_runtime,
    radio as radio_module,
    radio_reconnect,
    session_lifecycle,
)
from rigplane.runtime.radio import CoreRadio
from rigplane.runtime.managed_tx_composition import ManagedTxComposition
from rigplane.runtime.managed_tx_state import ManagedTxOutcome
from rigplane.testing.timing import VirtualClock

pytestmark = pytest.mark.timeout(10)


class ControlEndpoint(asyncio.DatagramTransport):
    def __init__(self, protocol: _UdpProtocol, close_delay: float) -> None:
        super().__init__()
        self.protocol = protocol
        self.close_delay = close_delay
        self.closing = False
        self.closed = False
        self.packets: list[bytes] = []

    def sendto(self, data: bytes, addr: object = None) -> None:
        self.packets.append(data)

    def close(self) -> None:
        self.closing = True
        asyncio.get_running_loop().call_later(self.close_delay, self._finish_close)

    def _finish_close(self) -> None:
        self.closed = True
        self.protocol.connection_lost(None)


class Control(IcomTransport):
    """Mock endpoint and radio replies, with production discovery and close."""

    def __init__(self) -> None:
        super().__init__()
        self.endpoints: list[ControlEndpoint] = []
        self.logins: list[asyncio.Task[None] | None] = []
        self.close_delay = 0.0
        self.park_next_open: asyncio.Event | None = None

    async def connect(self, host: str, port: int, **kwargs: object) -> None:
        self.state = ConnectionState.CONNECTING
        self.my_id = 0x10000 + len(self.endpoints) + 1
        self._udp_close_event = asyncio.Event()
        protocol = _UdpProtocol(self)
        endpoint = ControlEndpoint(protocol, self.close_delay)
        self.endpoints.append(endpoint)
        protocol.connection_made(endpoint)
        park, self.park_next_open = self.park_next_open, None
        if park is not None:
            await park.wait()
        self.remote_id = 0xDEADBEEF

    async def reconnect(self, host: str, port: int, **kwargs: object) -> None:
        await self.connect(host, port, **kwargs)

    def queue_response(self, packet: bytes) -> None:
        self._packet_queue.put_nowait(packet)

    async def send_tracked(
        self, data: bytes, *, is_current: Callable[[], bool] | None = None
    ) -> None:
        await super().send_tracked(data, is_current=is_current)
        if len(data) == 0x80:
            self.logins.append(asyncio.current_task())
            self.queue_response(_build_login_response(token=self.my_id))
            self.queue_response(_build_conninfo())
        elif len(data) == 0x40 and data[0x15] == 0x05:
            reply = bytearray(data)
            reply[0x14] = 0x02
            struct.pack_into(
                "<I",
                reply,
                _control_phase.ControlPhaseRuntime._RENEWAL_RESPONSE_OFFSET,
                0,
            )
            self._route_data_packet(bytes(reply), 0, 0, self.remote_id)
        elif len(data) == 0x90:
            self.queue_response(_build_status())

    def notice(self) -> None:
        data = bytearray(0x90)
        struct.pack_into("<III", data, 0, len(data), 0, self.remote_id)
        struct.pack_into("<I", data, 12, self.my_id)
        # Deliver from the UDP dispatch boundary. This is an unsolicited notice,
        # so it does not participate in ordinary data sequence numbering.
        self._route_data_packet(bytes(data), 0, 0, self.remote_id)


@dataclass
class Link:
    radio: CoreRadio
    control: Control
    clock: VirtualClock
    ports: list[Civ] = field(default_factory=list)
    ptt_writes: list[tuple[float, bool]] = field(default_factory=list)
    wire: list[tuple[str, Civ]] = field(default_factory=list)
    ptt: bool = False

    async def complete(self, operation, *, budget: float = 2.0):
        task = asyncio.ensure_future(operation)
        await self.clock.elapse(budget)
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            pytest.fail(f"{operation!r} exceeded {budget}s")
        return task.result()

    def assert_recovery_stopped(self) -> None:
        radio = self.radio
        tasks = (
            radio._civ_runtime._reconnect_task,
            radio._session_lifecycle._recover_task,
            radio._civ_data_watchdog_task,
        )
        assert all(task is None or task.done() for task in tasks)
        assert not radio._civ_recovering


class Civ(ConnectMockTransport):
    def __init__(self, link: Link) -> None:
        super().__init__()
        self.link = link
        self.rx_packet_count = 0
        self._udp_transport: object | None = None
        self.dead = False
        self.block_off: asyncio.Event | None = None
        self.off_attempts = 0

    async def connect(
        self,
        host: str,
        port: int,
        *,
        local_host: str | None = None,
        local_port: int = 0,
        sock: object | None = None,
        **kwargs: object,
    ) -> None:
        self._udp_transport = object()
        if isinstance(sock, _FakeSocket):
            sock.close()
        await super().connect(host, port, local_host=local_host, local_port=local_port)

    async def disconnect(self) -> None:
        self.link.wire.append(("close", self))
        await super().disconnect()
        self._udp_transport = None
        # Production disconnect joins transport tasks and endpoint retirement.
        await asyncio.sleep(0)

    def payload(self) -> None:
        frame = build_civ_frame(CONTROLLER_ADDR, self.link.radio._radio_addr, 0xFB)
        self.queue_response(wrap_civ_in_udp(frame))

    async def send_tracked(
        self, data: bytes, *, is_current: Callable[[], bool] | None = None
    ) -> None:
        if data.endswith(b"\x1c\x00\x00\xfd"):
            self.off_attempts += 1
            if self.block_off is not None:
                await self.block_off.wait()
        if self._udp_transport is None:
            raise ConnectionError("CI-V transport is closed")
        await super().send_tracked(data, is_current=is_current)
        payload = data[_civ_rx.CIV_HEADER_SIZE :]
        if not payload.startswith(b"\xfe\xfe"):
            return
        frame = parse_civ_frame(payload)
        if (frame.command, frame.sub) != (0x1C, 0x00):
            return
        if frame.data:
            on = bool(frame.data[0])
            self.link.ptt_writes.append((self.link.clock.now, on))
            self.link.wire.append(("on" if on else "off", self))
            if self.dead:
                return
            self.link.ptt = on
            reply = build_civ_frame(CONTROLLER_ADDR, frame.to_addr, 0xFB)
        else:
            if self.dead:
                return
            reply = build_civ_frame(
                CONTROLLER_ADDR, frame.to_addr, 0x1C, 0x00, bytes([self.link.ptt])
            )
        self.queue_response(wrap_civ_in_udp(reply))


@pytest.fixture(params=["IC-705", "IC-7610"])
async def link(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
    request: pytest.FixtureRequest,
) -> AsyncIterator[Link]:
    clock = virtual_clock
    for module in (
        _civ_rx,
        _control_phase,
        radio_module,
        managed_radio_runtime,
        radio_reconnect,
        session_lifecycle,
        transport,
    ):
        clock.scope_to(monkeypatch, module)
        monkeypatch.setattr(module, "asyncio", asyncio)
    monkeypatch.setattr(
        _control_phase,
        "_socket",
        SimpleNamespace(
            AF_INET=2, SOCK_DGRAM=2, socket=lambda *_: _FakeSocket(("192.0.2.2", 50004))
        ),
    )
    monkeypatch.setenv("RIGPLANE_MANAGED_TX", "1")
    radio = CoreRadio("192.0.2.1", model=request.param, auto_reconnect=False)
    result = Link(radio, Control(), clock)

    def new_port() -> Civ:
        port = Civ(result)
        result.ports.append(port)
        return port

    monkeypatch.setattr("rigplane.transport.IcomCivTransport", new_port)
    monkeypatch.setattr(
        radio, "probe_connection_identity", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(radio, "_start_identity_read", lambda: None)
    monkeypatch.setattr(radio, "_scope_session_ready", AsyncMock())
    monkeypatch.setattr(radio, "_fetch_initial_state", AsyncMock())
    monkeypatch.setattr(radio, "_ensure_audio_transport", AsyncMock())
    radio._ctrl_transport = result.control  # type: ignore[assignment]
    try:
        await result.complete(radio._session_lifecycle.connect())
        result.control.logins.clear()
        result.ports[0].payload()
        await clock.elapse(0)
        assert radio.radio_ready
        yield result
    finally:
        await result.complete(radio.disconnect(), budget=4)
        result.assert_recovery_stopped()


async def hold_tx(link: Link, owner: str) -> None:
    await link.complete(link.radio.rearm_managed_tx())
    tx = link.radio._managed_tx_runtime
    assert tx is not None
    outcome = await link.complete(tx.request_on(TxOwner(TxSource.WEBSOCKET, owner)))
    assert outcome.outcome is TxOutcome.ACCEPTED and link.ptt
    assert tx.tx_snapshot.lease_id is not None


@pytest.mark.parametrize("recovery", ["soft", "session-notice"])
async def test_recovery_rearms_without_waiting_for_the_close_budget(
    link: Link, caplog: pytest.LogCaptureFixture, recovery: str
) -> None:
    radio = link.radio
    await link.complete(radio.rearm_managed_tx())
    runtime = radio._managed_tx_runtime
    old_port = radio._civ_transport
    assert runtime is not None and runtime.tx_snapshot.provider_ready

    if recovery == "soft":
        await link.complete(radio.soft_disconnect())
        reconnecting = asyncio.create_task(radio.soft_reconnect())
    else:
        link.control.notice()
        reconnecting = radio._civ_runtime._reconnect_task
        assert reconnecting is not None
    try:
        await link.clock.elapse(2)
        assert reconnecting.done(), "managed rearm waited on its own arm lock"
        reconnecting.result()
    finally:
        if not reconnecting.done():
            reconnecting.cancel()
            await link.clock.elapse(6)
            await asyncio.gather(reconnecting, return_exceptions=True)

    assert radio._civ_transport is not None and radio._civ_transport is not old_port
    assert radio._managed_tx_runtime is runtime
    assert runtime.tx_snapshot.provider_ready
    assert radio._managed_tx_binding_is_live()
    assert not any("release timed out" in record.message for record in caplog.records)


async def test_resident_reconnect_releases_before_retiring_generation(
    link: Link, monkeypatch: pytest.MonkeyPatch
) -> None:
    radio = link.radio
    await hold_tx(link, "resident-reconnect")
    port = radio._civ_transport
    disconnect = radio._session_lifecycle.disconnect

    async def release_and_stop() -> None:
        await disconnect()
        radio._owner_stop_epoch += 1

    monkeypatch.setattr(radio._session_lifecycle, "disconnect", release_and_stop)
    radio._conn_state = radio_reconnect.RadioConnectionState.RECONNECTING
    await link.complete(radio_reconnect.reconnect_loop(radio), budget=6)
    events = [kind for kind, transport in link.wire if transport is port]
    assert events[:3] == ["on", "off", "close"]


async def test_control_watchdog_releases_before_retiring_generation(
    link: Link, monkeypatch: pytest.MonkeyPatch
) -> None:
    radio = link.radio
    await hold_tx(link, "control-watchdog")
    radio._control_phase._stop_watchdog()
    monkeypatch.setattr(radio, "_reconnect_loop", AsyncMock())
    monkeypatch.setattr(radio, "WATCHDOG_CHECK_INTERVAL", 0.02)
    radio._watchdog_timeout = 0.01
    await link.complete(radio_reconnect.watchdog_loop(radio), budget=6)
    assert [kind for kind, _ in link.wire][:2] == ["on", "off"]


@pytest.mark.parametrize(
    ("stalled", "owed"),
    [(False, False), (True, False), (True, True)],
    ids=["existing-row", "live-stalled-held", "live-stalled-owed"],
)
async def test_disconnect_at_recovery_pump_join_writes_off(
    link: Link, monkeypatch: pytest.MonkeyPatch, stalled: bool, owed: bool
) -> None:
    radio = link.radio
    await hold_tx(link, "disconnect-at-join")
    keyed_port = radio._civ_transport
    assert link.wire == [("on", keyed_port)]
    if owed:
        await link.complete(radio._managed_tx_runtime.set_provider_ready(ready=False))
        assert radio.tx_snapshot.release_reason is not None
    if stalled:
        radio._civ_ready_idle_timeout = -1.0
    else:
        await link.clock.elapse(5.1)
    stop = radio._civ_runtime.stop_pump
    disconnect: asyncio.Task[None] | None = None

    async def disconnect_at_join() -> None:
        nonlocal disconnect
        if disconnect is None:
            disconnect = asyncio.create_task(radio.disconnect())
        await stop()

    monkeypatch.setattr(radio._civ_runtime, "stop_pump", disconnect_at_join)
    repair = asyncio.create_task(radio.soft_reconnect())
    try:
        await link.clock.elapse(4)
        assert disconnect is not None and disconnect.done()
        disconnect.result()
        keyed_wire = [kind for kind, port in link.wire if port is keyed_port]
        assert keyed_wire[:3] == ["on", "off", "close"]
        assert link.ptt_writes[-1][1] is False
        assert all(port._udp_transport is None for port in link.ports)
        assert all(endpoint.closed for endpoint in link.control.endpoints)
        link.assert_recovery_stopped()
    finally:
        repair.cancel()
        await asyncio.gather(repair, return_exceptions=True)


@pytest.mark.parametrize(
    "blocked", [False, True], ids=["silent-radio", "blocked-write"]
)
async def test_dead_link_does_not_hold_cleanup_or_disconnect(
    link: Link, caplog: pytest.LogCaptureFixture, blocked: bool
) -> None:
    await hold_tx(link, "dead-link")
    port = link.ports[0]
    port.dead = True
    if blocked:
        port.block_off = asyncio.Event()
    await link.complete(link.radio._force_cleanup_civ(), budget=6)
    assert port._udp_transport is None
    assert port.off_attempts > 0
    assert link.ptt is True
    assert link.radio.tx_snapshot.release_reason is not None
    assert "the rig may still be keyed" in caplog.text
    await link.complete(link.radio.disconnect(), budget=6)
    link.assert_recovery_stopped()


@pytest.mark.parametrize("blocked", [False, True], ids=["answering", "dead-link"])
async def test_production_composition_releases_before_force_cleanup(
    link: Link, tmp_path: Path, blocked: bool
) -> None:
    radio = link.radio
    await link.complete(radio._shutdown_managed_tx())
    # Install before the next connect, as the mounted production session does.
    await link.complete(radio.disconnect())
    composition = ManagedTxComposition(radio, config_path=tmp_path / "managed-tx.json")
    radio.install_managed_tx_composition(composition)
    await composition.bind_state_store(radio._state_store)
    try:
        await link.complete(radio.connect())
        await link.complete(composition.transport_ready(radio._civ_transport))
        assert (
            await link.complete(composition.authority.transmit_on())
            is ManagedTxOutcome.ACCEPTED
        )
        port = radio._civ_transport
        link.wire.clear()
        assert isinstance(port, Civ)
        if blocked:
            port.block_off = asyncio.Event()
        await link.complete(radio._force_cleanup_civ(), budget=6)
        events = [kind for kind, transport in link.wire if transport is port]
        assert port.off_attempts > 0
        assert port._udp_transport is None
        if not blocked:
            assert events[0] == "off"
            assert events.index("off") < events.index("close")
        else:
            assert link.ptt is True
    finally:
        await link.complete(radio.disconnect(), budget=6)
        termination = asyncio.Event()
        if blocked:
            termination.set()
        await link.complete(composition.shutdown(termination), budget=6)
