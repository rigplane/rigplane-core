"""MOR-6892: the LAN audio channel is kept alive on standby for every session.

The standby answers PINGs and discards DATA without opening a stream.
First RX or TX demand repeats discovery on the advertised socket.
"""

from __future__ import annotations

import asyncio
import socket
import struct
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest

from rigplane.audio import AudioState
from rigplane.core.exceptions import DiscoveryTimeout
from rigplane.core.transport import ConnectionState, IcomTransport
from rigplane.core import transport as transport_module
from rigplane.radio import IcomRadio
from rigplane.testing.timing import await_until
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


@asynccontextmanager
async def _session(sim: MockIcomRadio) -> AsyncIterator[IcomRadio]:
    await sim.start()
    try:
        radio = await _connect(sim)
        try:
            yield radio
        finally:
            await radio.disconnect()
    finally:
        await sim.stop()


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


def _replayed_radio_ping(transport: IcomTransport) -> bytes:
    """Build a radio-originated audio PING with the production builder."""
    asker = IcomTransport()
    asker.my_id = 0xDEADBEEF
    asker.remote_id = transport.my_id
    return asker._build_ping()


def _pong(transport: IcomTransport, ping: bytes) -> bytes:
    ids = struct.pack("<II", transport.my_id, transport.remote_id)
    return ping[:8] + ids + b"\x01" + ping[17:]


def _tap_raw_send(transport: IcomTransport) -> list[bytes]:
    """Record every packet the transport sends from now on."""
    tapped: list[bytes] = []
    orig_raw_send = transport._raw_send  # noqa: SLF001

    def _tap(data: bytes) -> None:
        tapped.append(bytes(data))
        orig_raw_send(data)

    transport._raw_send = _tap  # noqa: SLF001
    return tapped


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator and radio handshake")
async def test_cat_only_connect_keeps_standby_and_answers_radio_ping() -> None:
    """CAT-only connect keeps the standby; a replayed audio PING gets a PONG."""
    sim = MockIcomRadio(enable_audio=True)
    async with _session(sim) as radio:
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
        ping = _replayed_radio_ping(standby)
        standby._handle_packet(ping)
        assert tapped == [_pong(standby, ping)]
        # Incoming audio is discarded, never queued.
        assert standby._packet_queue.qsize() == 0  # noqa: SLF001


@pytest.mark.timeout(90)
@pytest.mark.realtime(reason="real UDP simulator streams RX audio for seconds")
async def test_idle_standby_discards_then_live_on_start_rx(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Idle standby accumulates nothing; start_rx delivers live audio."""
    # The radio that streams as soon as the channel is discovered, before
    # any audio open request (recorded G7250 behaviour, MOR-4436).
    sim = MockIcomRadio(enable_audio=True, substream_discovery="ping")
    async with _session(sim) as radio:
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


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator and audio adoption")
async def test_standby_gaps_are_not_retransmitted_on_adoption() -> None:
    sim = MockIcomRadio(enable_audio=True)
    async with _session(sim) as radio:
        standby = await _await_audio_standby(radio)
        control = IcomTransport()
        control._discard_data_packets = True
        for seq in (1, 3):
            packet = standby._build_control(ptype=0, seq=seq)
            standby._handle_packet(packet)
            control._handle_packet(packet)
        assert control.rx_missing == {2: 0}
        assert standby.rx_last_seq is None
        assert not standby.rx_missing
        await radio._ensure_audio_transport()
        assert radio._audio_transport is standby
        standby._handle_packet(standby._build_control(ptype=0, seq=5))
        assert standby.rx_last_seq == 5
        assert standby._build_retransmit_requests() == []


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator and TX round trip")
async def test_start_tx_adopts_standby_same_socket() -> None:
    """A TX-only start adopts the standby instead of opening a second leg."""
    sim = MockIcomRadio(enable_audio=True)
    async with _session(sim) as radio:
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
@pytest.mark.parametrize("outcome", ["ready", "cancel", "timeout"])
async def test_start_rx_during_standby_handshake(
    monkeypatch: pytest.MonkeyPatch, outcome: str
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
        if outcome == "timeout":
            monkeypatch.setattr(transport_module, "DISCOVERY_RETRIES", 0)
            with patch.object(IcomTransport, "connect") as connect:
                gate.set()
                with pytest.raises(DiscoveryTimeout):
                    await rx
                connect.assert_not_awaited()
            return
        if outcome == "cancel":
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
    async with _session(sim) as radio:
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


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator with audio discovery paused")
async def test_first_standby_ping_learns_sender_before_reply(monkeypatch) -> None:
    sim = MockIcomRadio(enable_audio=True, substream_discovery="ping")
    gate = _hold_audio_discovery(monkeypatch, sim)
    async with _session(sim) as radio:
        standby = radio._audio_standby
        assert standby is not None
        await await_until(lambda: standby.my_id, description="audio endpoint attached")
        ping = _replayed_radio_ping(standby)
        for transport, expected in ((standby, 0xDEADBEEF), (IcomTransport(), 0)):
            assert transport.remote_id == 0
            tapped = _tap_raw_send(transport)
            transport._handle_packet(ping)
            assert transport.remote_id == expected
            assert tapped == [_pong(transport, ping)]
        gate.set()
        assert await _await_audio_standby(radio, timeout=20.0) is standby
        assert radio._audio_transport is radio._audio_stream is None
        assert standby._packet_queue.empty()
        assert standby.remote_id != 0


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator goes silent after discovery")
async def test_start_rx_rediscovers_silent_port_on_standby_socket(monkeypatch) -> None:
    sim = MockIcomRadio(enable_audio=True)
    async with _session(sim) as radio:
        standby = await _await_audio_standby(radio)
        udp = standby._udp_transport
        sim._begin_audio_silence(60)
        standby._packet_queue.put_nowait(
            standby._build_control(ptype=PacketType.I_AM_HERE, seq=0)
        )
        monkeypatch.setattr(transport_module, "DISCOVERY_RETRIES", 1)
        tapped = _tap_raw_send(standby)
        with pytest.raises(DiscoveryTimeout):
            await radio.start_rx(lambda _packet: None)
        types = [struct.unpack_from("<H", pkt, 4)[0] for pkt in tapped]
        assert types.count(PacketType.ARE_YOU_THERE) == 1
        assert radio._audio_standby is standby
        assert radio._audio_transport is radio._audio_stream is None
        sim._begin_audio_silence(0)
        await radio.start_rx(lambda _packet: None)
        assert radio._audio_transport is standby
        assert udp is not None and standby._udp_transport is udp
        await radio.stop_rx()


@pytest.mark.timeout(120)
@pytest.mark.realtime(reason="real UDP simulator across soft and hard reconnects")
async def test_reconnect_and_disconnect_close_and_recreate_standby() -> None:
    """Soft/hard reconnects close and re-create the standby; numbering holds."""
    sim = MockIcomRadio(enable_audio=True)
    async with _session(sim) as radio:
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


@pytest.mark.timeout(120)
@pytest.mark.realtime(reason="full discovery waits read the wall clock")
async def test_silent_audio_port_connect_returns_fast_and_cat_works(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sim = MockIcomRadio(enable_audio=True)
    await sim.start()
    sim.audio_port_silence(at=0, for_seconds=120)
    started = time.monotonic()
    radio = await _connect(sim)
    try:
        budget = transport_module.DISCOVERY_RETRIES * transport_module.DISCOVERY_TIMEOUT
        assert time.monotonic() - started < budget
        standby = radio._audio_standby
        assert standby is not None and standby._standby_task is not None
        assert not standby._standby_task.done()
        assert await radio.get_freq() == 14_074_000

        await await_until(
            standby._standby_task.done,
            timeout=30.0,
            description="standby handshake giving up",
        )
        assert standby.state == ConnectionState.DISCONNECTED
        assert standby._udp_transport is not None
        assert radio._audio_transport is radio._audio_stream is None
        assert caplog.text.count("LAN audio channel unavailable") == 1

        with pytest.raises(DiscoveryTimeout):
            await radio.start_rx(lambda _packet: None)
        tapped = _tap_raw_send(standby)
        ping = _replayed_radio_ping(standby)
        assert sim._audio_proto is not None
        addr = (_HOST, radio._audio_local_port)
        sim._audio_proto.send(standby._build_control(ptype=0, seq=1), addr)
        sim._audio_proto.send(ping, addr)
        await await_until(
            lambda: _pong(standby, ping) in tapped,
            description="late PING answered on the advertised audio port",
        )
        assert standby._packet_queue.empty()
    finally:
        await radio.disconnect()
        await sim.stop()
    assert standby._udp_transport is None


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator and audio adoption")
async def test_stop_rx_drops_packet_queued_during_stop() -> None:
    """A DATA packet arriving while RX stops must not stay queued (MOR-7001)."""
    sim = MockIcomRadio(enable_audio=True)
    async with _session(sim) as radio:
        standby = await _await_audio_standby(radio)
        received: list = []
        await radio.start_rx(received.append)
        assert radio._audio_transport is standby  # noqa: SLF001
        stream = radio._audio_stream  # noqa: SLF001
        assert stream is not None
        orig_stop_rx = stream.stop_rx

        async def stop_rx_with_late_packet() -> None:
            await orig_stop_rx()
            # The discard flag is already set before the await, so this
            # DATA datagram arriving while the stream stops is dropped.
            standby._handle_packet(standby._build_control(ptype=0, seq=0))  # noqa: SLF001

        stream.stop_rx = stop_rx_with_late_packet  # type: ignore[method-assign]
        await radio.stop_rx()
        assert standby._packet_queue.qsize() == 0  # noqa: SLF001


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator streams RX audio for seconds")
async def test_stop_rx_during_restart_keeps_new_rx_live() -> None:
    """A start_rx racing an in-flight stop_rx must stay live (MOR-7001)."""
    sim = MockIcomRadio(enable_audio=True, substream_discovery="ping")
    async with _session(sim) as radio:
        standby = await _await_audio_standby(radio)
        first: list = []
        await radio.start_rx(first.append)
        assert radio._audio_transport is standby  # noqa: SLF001
        stream = radio._audio_stream  # noqa: SLF001
        assert stream is not None
        second: list = []
        orig_stop_rx = stream.stop_rx

        async def stop_rx_with_restart() -> None:
            await orig_stop_rx()
            # The stream is IDLE and the old stop has not resumed yet:
            # a concurrent start_rx re-arms live RX in this window.
            await radio.start_rx(second.append)

        stream.stop_rx = stop_rx_with_restart  # type: ignore[method-assign]
        try:
            await radio.stop_rx()
            assert standby._discard_data_packets is False  # noqa: SLF001
            await await_until(
                lambda: any(packet is not None for packet in second),
                timeout=10.0,
                description="restarted RX delivers live audio",
            )
        finally:
            stream.stop_rx = orig_stop_rx  # type: ignore[method-assign]
            await radio.stop_rx()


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
