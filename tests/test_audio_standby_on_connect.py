"""MOR-6892: the LAN audio channel is kept alive on standby for every session.

Once control and CI-V are up, the radio attaches the advertised local audio
socket inline and runs the existing discovery/ready handshake as a
transport-owned background task — answering the radio's PINGs and discarding
incoming audio DATA. No audio open request, no idle loop and no AudioStream
are started for the standby. The first ``start_rx`` / ``start_tx`` adopts the
standby transport (same socket, one transport, never two loops of the same
kind), and every session end closes it.
"""

from __future__ import annotations

import asyncio
import socket
import struct
import time

import pytest

from rigplane.audio import AudioState
from rigplane.core.exceptions import DiscoveryTimeout
from rigplane.core.transport import ConnectionState, IcomTransport
from rigplane.core import transport as transport_module
from rigplane.radio import IcomRadio
from rigplane.testing.timing import await_until
from rigplane.transport import PING_SIZE
from rigplane.types import PacketType
from rigplane_testkit.icom import MockIcomRadio

from _perf_helpers import fast_connect

_HOST = "127.0.0.1"


async def _connect(sim: MockIcomRadio) -> IcomRadio:
    """Connect a radio to the simulator, skipping the slow state prefetch."""
    radio = IcomRadio(
        _HOST,
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model="IC-7610",
        timeout=5.0,
    )
    with fast_connect():
        await radio.connect()
    return radio


async def _await_audio_standby(
    radio: IcomRadio, *, timeout: float = 10.0
) -> IcomTransport:
    """Wait for the background standby to finish its handshake."""

    standby = radio._audio_standby
    assert standby is not None
    task = standby._standby_task
    assert task is not None
    await await_until(task.done, timeout=timeout, description="audio standby handshake")
    assert standby.state == ConnectionState.CONNECTED
    return standby


def _replayed_radio_ping(transport: IcomTransport) -> tuple[bytes, int, bytes]:
    """Build a radio-originated audio PING with the production builder."""
    asker = IcomTransport()
    asker.my_id = 0xDEADBEEF
    asker.remote_id = transport.my_id
    ping = asker._build_ping()  # noqa: SLF001
    seq = struct.unpack_from("<H", ping, 6)[0]
    when = ping[0x11:0x15]
    return ping, seq, bytes(when)


def _tap_raw_send(transport: IcomTransport) -> list[bytes]:
    """Record every packet the transport sends from now on."""
    tapped: list[bytes] = []
    orig_raw_send = transport._raw_send  # noqa: SLF001

    def _tap(data: bytes) -> None:
        tapped.append(bytes(data))
        orig_raw_send(data)

    transport._raw_send = _tap  # noqa: SLF001
    return tapped


def _find_pong(tapped: list[bytes], *, seq: int, when: bytes) -> bytes | None:
    for pkt in tapped:
        if (
            len(pkt) == PING_SIZE
            and struct.unpack_from("<H", pkt, 4)[0] == PacketType.PING
            and pkt[0x10] == 0x01
            and struct.unpack_from("<H", pkt, 6)[0] == seq
            and pkt[0x11:0x15] == when
        ):
            return pkt
    return None


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator and radio handshake")
async def test_cat_only_connect_keeps_standby_and_answers_radio_ping() -> None:
    """CAT-only connect keeps the standby; a replayed audio PING gets a PONG."""
    sim = MockIcomRadio(enable_audio=True)
    await sim.start()
    radio = await _connect(sim)
    try:
        standby = await _await_audio_standby(radio)
        # No audio was opened: no transport, no stream, only the standby.
        assert radio._audio_transport is None  # noqa: SLF001
        assert radio._audio_stream is None  # noqa: SLF001
        # The standby serves pings only: its ping loop runs, the radio's
        # sender id was learned, and no idle/retransmit loop was started.
        assert standby._ping_task is not None  # noqa: SLF001
        assert not standby._ping_task.done()  # noqa: SLF001
        assert standby._idle_task is None  # noqa: SLF001
        assert standby._retransmit_task is None  # noqa: SLF001
        assert standby.remote_id != 0

        tapped = _tap_raw_send(standby)
        ping, seq, when = _replayed_radio_ping(standby)
        # A radio-originated audio PING, replayed through the real ingress
        # handler the way the socket would deliver it (the connected audio
        # socket only accepts the radio's own port, so a raw socket cannot
        # inject it).
        standby._handle_packet(ping)  # noqa: SLF001

        reply = await await_until(
            lambda: _find_pong(tapped, seq=seq, when=when),
            timeout=5.0,
            description="audio PONG to replayed radio PING",
        )
        assert reply is not None
        assert reply[0x10] == 0x01
        # Incoming audio is discarded, never queued.
        assert standby._packet_queue.qsize() == 0  # noqa: SLF001
    finally:
        await radio.disconnect()
        await sim.stop()


@pytest.mark.timeout(90)
@pytest.mark.realtime(reason="real UDP simulator streams RX audio for seconds")
async def test_idle_standby_discards_then_live_on_start_rx(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Idle standby accumulates nothing; start_rx delivers live audio."""
    # The radio that streams as soon as the channel is discovered, before
    # any audio open request (recorded G7250 behaviour, MOR-4436).
    sim = MockIcomRadio(enable_audio=True, substream_discovery="ping")
    await sim.start()
    radio = await _connect(sim)
    try:
        standby = await _await_audio_standby(radio)

        await await_until(
            lambda: standby.rx_packet_count > 100,
            timeout=10.0,
            description="radio RX audio arriving",
        )
        assert standby._packet_queue.qsize() == 0  # noqa: SLF001
        first_count = standby.rx_packet_count
        await await_until(
            lambda: standby.rx_packet_count > first_count + 200,
            timeout=10.0,
            description="more radio RX audio arriving",
        )
        assert standby._packet_queue.qsize() == 0  # noqa: SLF001
        assert not [
            record for record in caplog.records if "Packet-queue" in record.getMessage()
        ]

        received: list = []
        await radio.start_rx(received.append)
        # The adoption published the standby as the audio transport with
        # the same socket: one transport, still no queue growth.
        assert radio._audio_transport is standby  # noqa: SLF001
        await await_until(
            lambda: any(packet is not None for packet in received),
            timeout=10.0,
            description="live audio delivered",
        )
        await radio.stop_rx()
        assert radio._audio_stream.state == AudioState.IDLE  # noqa: SLF001
        count_at_stop = standby.rx_packet_count
        await await_until(
            lambda: standby.rx_packet_count > count_at_stop + 200,
            timeout=10.0,
            description="RX audio still arriving while idle",
        )
        assert standby._packet_queue.qsize() == 0  # noqa: SLF001
    finally:
        await radio.disconnect()
        await sim.stop()


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator and TX round trip")
async def test_start_tx_adopts_standby_same_socket() -> None:
    """A TX-only start adopts the standby instead of opening a second leg."""
    sim = MockIcomRadio(enable_audio=True)
    await sim.start()
    radio = await _connect(sim)
    try:
        standby = await _await_audio_standby(radio)
        udp = standby._udp_transport
        ping_task = standby._ping_task
        assert udp is not None
        assert ping_task is not None and not ping_task.done()

        await radio.start_audio_tx_opus()
        # Same socket and transport, one ping loop: nothing was re-opened.
        assert radio._audio_transport is standby  # noqa: SLF001
        assert standby._udp_transport is udp  # noqa: SLF001
        assert standby._ping_task is ping_task  # noqa: SLF001
        assert radio._audio_stream.state == AudioState.TRANSMITTING  # noqa: SLF001
        assert standby._discard_data_packets is True  # noqa: SLF001
        await radio.push_audio_tx_opus(b"\x00" * 640)
        await await_until(
            lambda: len(sim.audio_tx_frames) > 0,
            timeout=10.0,
            description="TX frame reaching the radio",
        )
        await await_until(
            lambda: standby.rx_packet_count > 100,
            timeout=10.0,
            description="radio RX audio arriving during TX",
        )
        assert standby._packet_queue.qsize() == 0  # noqa: SLF001
        await radio.stop_tx()
        assert radio._audio_stream.state == AudioState.IDLE  # noqa: SLF001

        # RX still arms afterwards on the same transport.
        received: list = []
        await radio.start_rx(received.append)
        assert radio._audio_transport is standby  # noqa: SLF001
        await await_until(
            lambda: any(packet is not None for packet in received),
            timeout=10.0,
            description="RX audio after TX-only",
        )
        await radio.stop_rx()
    finally:
        await radio.disconnect()
        await sim.stop()


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator and early RX start")
async def test_first_connected_hook_can_adopt_on_login_and_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim = MockIcomRadio(enable_audio=True)
    await sim.start()
    radio = IcomRadio(
        _HOST,
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model="IC-7610",
    )
    adopted: list[IcomTransport] = []

    async def start_at_connected() -> None:
        assert radio.connected
        standby = radio._audio_standby
        assert standby is not None and radio._audio_sock_pending is None
        await radio.start_rx(lambda _packet: None)
        assert radio._audio_transport is standby
        adopted.append(standby)
        await radio.stop_rx()

    monkeypatch.setattr(
        radio._control_phase, "_offer_open_command_path", start_at_connected
    )
    try:
        with fast_connect():
            await radio.connect()
            await radio.soft_disconnect()
            await radio.soft_reconnect()
        assert len(adopted) == 2
        assert adopted[0] is not adopted[1]
        assert radio._audio_transport is adopted[1]
        assert radio._audio_standby is None
    finally:
        await radio.disconnect()
        await sim.stop()


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP socket handoff to the event loop")
async def test_soft_disconnect_during_audio_endpoint_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim = MockIcomRadio(enable_audio=True)
    await sim.start()
    loop = asyncio.get_running_loop()
    create_endpoint = loop.create_datagram_endpoint
    pending: list[socket.socket] = []
    gate = asyncio.Event()

    async def register(*args, **kwargs):
        sock = kwargs.get("sock")
        if sock is not None and sock.getpeername() == (_HOST, sim.audio_port):
            pending.append(sock)
            await gate.wait()
        return await create_endpoint(*args, **kwargs)

    monkeypatch.setattr(loop, "create_datagram_endpoint", register)
    connect = asyncio.create_task(_connect(sim))
    try:
        await await_until(lambda: pending, description="audio socket handoff")
        await await_until(connect.done, description="connect independent of audio")
        radio = connect.result()
        standby = radio._audio_standby
        assert standby is not None
        await radio.soft_disconnect()
        gate.set()
        assert radio._audio_standby is radio._audio_transport is None
        assert standby._standby_task is not None and standby._standby_task.done()
        assert standby._udp_transport is None
        assert pending[0].fileno() == -1
    finally:
        gate.set()
        try:
            radio = await connect
            await radio.disconnect()
        finally:
            await sim.stop()


def _hold_audio_discovery(
    monkeypatch: pytest.MonkeyPatch, sim: MockIcomRadio
) -> asyncio.Event:
    gate = asyncio.Event()
    discover = IcomTransport._discover

    async def gated(transport: IcomTransport) -> None:
        if transport._udp_peer_addr == (_HOST, sim.audio_port):
            await gate.wait()
        await discover(transport)

    monkeypatch.setattr(IcomTransport, "_discover", gated)
    return gate


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator and radio handshake")
@pytest.mark.parametrize("cancel", [False, True])
async def test_start_rx_during_standby_handshake(
    monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    sim = MockIcomRadio(enable_audio=True)
    await sim.start()
    gate = _hold_audio_discovery(monkeypatch, sim)
    radio = await _connect(sim)
    try:
        standby = radio._audio_standby
        assert standby is not None
        received: list = []
        rx = asyncio.create_task(radio.start_rx(received.append))
        await await_until(radio._audio_ensure_lock.locked, description="RX adopting")
        assert radio._audio_transport is None
        if cancel:
            rx.cancel()
            with pytest.raises(asyncio.CancelledError):
                await rx
            assert radio._audio_standby is standby
            gate.set()
            assert await _await_audio_standby(radio) is standby
            await radio.start_rx(received.append)
        else:
            gate.set()
            await rx
        assert radio._audio_transport is standby
        await await_until(
            lambda: any(packet is not None for packet in received),
            timeout=10.0,
            description="live audio delivered",
        )
        await radio.stop_rx()
    finally:
        gate.set()
        await radio.disconnect()
        await sim.stop()


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator with stalled audio discovery")
async def test_cat_only_soft_reconnect_returns_during_audio_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim = MockIcomRadio(enable_audio=True)
    await sim.start()
    radio = await _connect(sim)
    try:
        first = await _await_audio_standby(radio)
        await radio.soft_disconnect()
        gate = _hold_audio_discovery(monkeypatch, sim)
        with fast_connect():
            reconnect = asyncio.create_task(radio.soft_reconnect())
            try:
                await await_until(reconnect.done, description="CAT recovered")
                reconnect.result()
                standby = radio._audio_standby
                assert standby is not None and standby is not first
                assert standby._standby_task is not None
                assert not standby._standby_task.done()
                assert radio._audio_transport is None
                assert await radio.get_freq() == 14_074_000
            finally:
                gate.set()
                if not reconnect.done():
                    await reconnect
        assert await _await_audio_standby(radio) is standby
    finally:
        await radio.disconnect()
        await sim.stop()


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator and radio handshake")
async def test_standby_serves_g7250_ping_discovery_mode() -> None:
    """A ping-discovered (G7250-style) audio port is served the same way."""
    sim = MockIcomRadio(enable_audio=True, substream_discovery="ping")
    await sim.start()
    radio = await _connect(sim)
    try:
        standby = await _await_audio_standby(radio, timeout=20.0)
        assert radio._audio_transport is None  # noqa: SLF001
        assert radio._audio_stream is None  # noqa: SLF001
        assert standby.remote_id != 0

        tapped = _tap_raw_send(standby)
        ping, seq, when = _replayed_radio_ping(standby)
        standby._handle_packet(ping)  # noqa: SLF001

        reply = await await_until(
            lambda: _find_pong(tapped, seq=seq, when=when),
            timeout=5.0,
            description="audio PONG to replayed radio PING",
        )
        assert reply is not None
        assert standby._packet_queue.qsize() == 0  # noqa: SLF001
    finally:
        await radio.disconnect()
        await sim.stop()


@pytest.mark.timeout(120)
@pytest.mark.realtime(reason="real UDP simulator across soft and hard reconnects")
async def test_reconnect_and_disconnect_close_and_recreate_standby() -> None:
    """Soft/hard reconnects close and re-create the standby; numbering holds."""
    sim = MockIcomRadio(enable_audio=True)
    await sim.start()
    radio = await _connect(sim)
    try:
        first = await _await_audio_standby(radio)

        # Adopt the standby so the session carries numbering.
        received: list = []
        await radio.start_rx(received.append)
        await await_until(
            lambda: any(packet is not None for packet in received),
            timeout=10.0,
            description="live audio delivered",
        )
        await radio.stop_rx()

        await radio.soft_disconnect()
        assert radio._audio_standby is None  # noqa: SLF001
        assert radio._audio_transport is None  # noqa: SLF001
        assert radio._audio_stream is None  # noqa: SLF001
        assert first._standby_task is not None  # noqa: SLF001
        assert first._standby_task.done()  # noqa: SLF001
        assert first._udp_transport is None  # noqa: SLF001
        await await_until(
            lambda: sim._audio_client is None,  # noqa: SLF001
            timeout=5.0,
            description="radio audio stream stopped",
        )
        resume = radio._audio_resume_seq  # noqa: SLF001
        assert resume is not None

        with fast_connect():
            await radio.soft_reconnect()
        second = await _await_audio_standby(radio)
        assert second is not first
        assert radio._audio_transport is None
        await radio.start_rx(received.append)
        assert radio._audio_transport is second
        await await_until(
            lambda: sim._audio_client is not None,  # noqa: SLF001
            timeout=5.0,
            description="radio audio stream retargeted",
        )
        assert second.send_seq >= resume

        await radio.disconnect()
        assert radio._audio_standby is None  # noqa: SLF001
        assert radio._audio_transport is None  # noqa: SLF001
        assert radio._audio_stream is None  # noqa: SLF001
        assert second._udp_transport is None  # noqa: SLF001

        with fast_connect():
            await radio.connect()
        third = await _await_audio_standby(radio)
        assert third is not second
        assert radio._audio_transport is None  # noqa: SLF001
        assert radio._audio_stream is None  # noqa: SLF001
    finally:
        await radio.disconnect()
        await sim.stop()


def _advertised_dummy_audio_port(sim: MockIcomRadio) -> int:
    """Mirror the simulator's dummy-port choice for a listener-less audio port."""
    port = sim.civ_port
    audio_port = port + 1 if port < 65535 else 65534
    while audio_port in (port, sim.control_port, sim.civ_port):
        audio_port = audio_port + 1 if audio_port < 65535 else 1
    return audio_port


@pytest.mark.timeout(120)
@pytest.mark.realtime(reason="full discovery waits read the wall clock")
async def test_silent_audio_port_connect_returns_fast_and_cat_works(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An audio port that never answers: connect returns promptly, CAT works."""
    sim: MockIcomRadio | None = None
    guard: socket.socket | None = None
    for _ in range(10):
        candidate = MockIcomRadio()
        await candidate.start()
        dummy = _advertised_dummy_audio_port(candidate)
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.bind((_HOST, dummy))
        except OSError:
            probe.close()
            await candidate.stop()
            continue
        probe.setblocking(False)
        sim = candidate
        guard = probe
        break
    assert sim is not None and guard is not None
    try:
        radio = IcomRadio(
            _HOST,
            port=sim.control_port,
            username="testuser",
            password="testpass",
            model="IC-7610",
            timeout=5.0,
        )
        started = time.monotonic()
        with fast_connect():
            await radio.connect()
        elapsed = time.monotonic() - started
        try:
            assert radio._audio_port == dummy  # noqa: SLF001
            # The connect did not wait for the silent audio port: a
            # foreground handshake would have burned the full discovery
            # budget before returning.
            budget = (
                transport_module.DISCOVERY_RETRIES * transport_module.DISCOVERY_TIMEOUT
            )
            assert elapsed < budget
            # ...and the handshake is still in flight, not skipped.
            standby = radio._audio_standby  # noqa: SLF001
            assert standby is not None
            assert standby._standby_task is not None
            assert not standby._standby_task.done()
            assert await radio.get_freq() == 14_074_000

            await await_until(
                standby._standby_task.done,
                timeout=30.0,
                description="standby handshake giving up",
            )
            # One warning, the socket released, nothing published.
            assert standby.state == ConnectionState.DISCONNECTED
            assert standby._udp_transport is None  # noqa: SLF001
            assert radio._audio_transport is None  # noqa: SLF001
            assert radio._audio_stream is None  # noqa: SLF001
            assert any(
                "LAN audio channel unavailable" in record.getMessage()
                for record in caplog.records
            )
            # A later start_rx behaves exactly as without a standby: the
            # foreground handshake fails the same way CAT never needed.
            with pytest.raises(DiscoveryTimeout):
                await radio.start_rx(lambda _packet: None)
        finally:
            await radio.disconnect()
    finally:
        guard.close()
        await sim.stop()


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP endpoint attach without a radio")
async def test_establish_then_close_leaves_no_socket_or_task() -> None:
    """Closing a fresh standby releases its socket and retires its task."""
    radio = IcomRadio(_HOST, username="testuser", password="testpass", model="IC-7610")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((_HOST, 0))
    radio._audio_port = 50003  # noqa: SLF001
    radio._audio_sock_pending = sock  # noqa: SLF001
    radio._control_phase._establish_audio_standby()
    try:
        established = radio._audio_standby  # noqa: SLF001
        assert established is not None
        assert radio._audio_sock_pending is None  # noqa: SLF001
    finally:
        await radio._control_phase._close_audio_standby()  # noqa: SLF001
    assert radio._audio_standby is None  # noqa: SLF001
    assert established._udp_transport is None  # noqa: SLF001
    assert established._standby_task is not None  # noqa: SLF001
    assert established._standby_task.done()  # noqa: SLF001
    assert sock.fileno() == -1
