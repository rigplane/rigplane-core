"""MOR-6892: the LAN audio channel is opened and served on every LAN session.

Once control and CI-V are up, the radio opens the single audio transport on
the advertised local socket in the background — handshake, ping/idle/
retransmit loops and the audio open request — without starting any audio
device, decoder, RX reader or TX. While nobody listens, incoming audio DATA
is discarded so no queue grows; pings and retransmit requests are still
answered. CAT works even when the audio port never answers.
"""

from __future__ import annotations

import socket
import struct

import pytest

from rigplane.audio import AudioState
from rigplane.core.exceptions import DiscoveryTimeout
from rigplane.core.transport import IcomTransport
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


async def _await_audio_serving(radio: IcomRadio) -> IcomTransport:
    """Wait for the background serve to publish transport and stream."""

    def _ready() -> IcomTransport | None:
        transport = radio._audio_transport  # noqa: SLF001
        stream = radio._audio_stream  # noqa: SLF001
        return transport if (transport is not None and stream is not None) else None

    ready = await await_until(
        _ready, timeout=10.0, description="audio transport serving"
    )
    assert ready is not None
    return ready


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator and radio handshake")
async def test_cat_only_connect_serves_audio_and_answers_radio_ping() -> None:
    """CAT-only connect serves audio; a replayed radio PING gets a PONG."""
    sim = MockIcomRadio(enable_audio=True)
    await sim.start()
    radio = await _connect(sim)
    try:
        transport = await _await_audio_serving(radio)
        stream = radio._audio_stream  # noqa: SLF001
        assert stream is not None
        assert stream.state == AudioState.IDLE
        for loop_attr in ("_ping_task", "_idle_task", "_retransmit_task"):
            loop_task = getattr(transport, loop_attr)
            assert loop_task is not None and not loop_task.done()

        tapped: list[bytes] = []
        orig_raw_send = transport._raw_send  # noqa: SLF001

        def _tap(data: bytes) -> None:
            tapped.append(bytes(data))
            orig_raw_send(data)

        transport._raw_send = _tap  # noqa: SLF001

        # A radio-originated audio PING, built with the production builder
        # and replayed through the real ingress handler, the way the
        # socket would deliver it (the connected audio socket only
        # accepts the radio's own port, so a raw socket cannot inject it).
        asker = IcomTransport()
        asker.my_id = sim.radio_id
        asker.remote_id = transport.my_id
        ping = asker._build_ping()  # noqa: SLF001
        seq = struct.unpack_from("<H", ping, 6)[0]
        when = ping[0x11:0x15]
        transport._handle_packet(ping)  # noqa: SLF001

        def _pong() -> bytes | None:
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

        reply = await await_until(
            _pong, timeout=5.0, description="audio PONG to replayed radio PING"
        )
        assert reply is not None
        assert reply[0x10] == 0x01
    finally:
        await radio.disconnect()
        await sim.stop()


@pytest.mark.timeout(90)
@pytest.mark.realtime(reason="real UDP simulator streams RX audio for seconds")
async def test_idle_audio_discards_then_live_on_off_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Idle audio accumulates nothing; LIVE on, off, on delivers audio."""
    sim = MockIcomRadio(enable_audio=True)
    await sim.start()
    radio = await _connect(sim)
    try:
        transport = await _await_audio_serving(radio)
        assert radio._audio_stream is not None  # noqa: SLF001

        await await_until(
            lambda: transport.rx_packet_count > 100,
            timeout=10.0,
            description="radio RX audio arriving",
        )
        assert transport._packet_queue.qsize() == 0  # noqa: SLF001
        first_count = transport.rx_packet_count
        await await_until(
            lambda: transport.rx_packet_count > first_count + 200,
            timeout=10.0,
            description="more radio RX audio arriving",
        )
        assert transport._packet_queue.qsize() == 0  # noqa: SLF001
        assert not [
            record
            for record in caplog.records
            if "Packet-queue" in record.getMessage()
        ]

        received: list = []
        await radio.start_rx(received.append)
        await await_until(
            lambda: any(packet is not None for packet in received),
            timeout=10.0,
            description="live audio delivered",
        )
        await radio.stop_rx()
        assert radio._audio_stream.state == AudioState.IDLE  # noqa: SLF001
        trailing = len(received)
        count_at_stop = transport.rx_packet_count
        await await_until(
            lambda: transport.rx_packet_count > count_at_stop + 200,
            timeout=10.0,
            description="RX audio still arriving while idle",
        )
        assert transport._packet_queue.qsize() == 0  # noqa: SLF001

        await radio.start_rx(received.append)
        await await_until(
            lambda: len(received) > trailing,
            timeout=10.0,
            description="live audio delivered again",
        )
        await radio.stop_rx()
    finally:
        await radio.disconnect()
        await sim.stop()


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator and TX round trip")
async def test_tx_only_start_without_rx_listener() -> None:
    """A TX-only start sends audio while inbound RX stays discarded."""
    sim = MockIcomRadio(enable_audio=True)
    await sim.start()
    radio = await _connect(sim)
    try:
        transport = await _await_audio_serving(radio)
        await radio.start_audio_tx_opus()
        assert radio._audio_stream.state == AudioState.TRANSMITTING  # noqa: SLF001
        assert transport._discard_data_packets is True  # noqa: SLF001
        await radio.push_audio_tx_opus(b"\x00" * 640)
        await await_until(
            lambda: len(sim.audio_tx_frames) > 0,
            timeout=10.0,
            description="TX frame reaching the radio",
        )
        await await_until(
            lambda: transport.rx_packet_count > 100,
            timeout=10.0,
            description="radio RX audio arriving during TX",
        )
        assert transport._packet_queue.qsize() == 0  # noqa: SLF001
        await radio.stop_tx()
        assert radio._audio_stream.state == AudioState.IDLE  # noqa: SLF001

        # RX still arms afterwards: the TX-only start wedged nothing.
        received: list = []
        await radio.start_rx(received.append)
        await await_until(
            lambda: any(packet is not None for packet in received),
            timeout=10.0,
            description="RX audio after TX-only",
        )
        await radio.stop_rx()
    finally:
        await radio.disconnect()
        await sim.stop()


@pytest.mark.timeout(120)
@pytest.mark.realtime(reason="real UDP simulator across soft and hard reconnects")
async def test_reconnect_and_disconnect_keep_single_audio_transport() -> None:
    """Soft/hard reconnects keep one audio transport; disconnect closes it."""
    sim = MockIcomRadio(enable_audio=True)
    await sim.start()
    radio = await _connect(sim)
    try:
        first = await _await_audio_serving(radio)
        await radio.soft_disconnect()
        assert radio._audio_transport is None  # noqa: SLF001
        assert radio._audio_stream is None  # noqa: SLF001
        assert radio._audio_serve_task is None  # noqa: SLF001
        await await_until(
            lambda: sim._audio_client is None,  # noqa: SLF001
            timeout=5.0,
            description="radio audio stream stopped",
        )
        resume = radio._audio_resume_seq  # noqa: SLF001
        assert resume is not None

        with fast_connect():
            await radio.soft_reconnect()
        second = await _await_audio_serving(radio)
        assert second is not first
        assert first._udp_transport is None  # noqa: SLF001
        await await_until(
            lambda: sim._audio_client is not None,  # noqa: SLF001
            timeout=5.0,
            description="radio audio stream retargeted",
        )
        assert second.send_seq >= resume

        await radio.disconnect()
        assert radio._audio_transport is None  # noqa: SLF001
        assert radio._audio_stream is None  # noqa: SLF001
        assert radio._audio_serve_task is None  # noqa: SLF001

        with fast_connect():
            await radio.connect()
        third = await _await_audio_serving(radio)
        assert third is not second
        assert second._udp_transport is None  # noqa: SLF001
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


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="shortened discovery waits still read the wall clock")
async def test_silent_audio_port_connect_still_cat(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An audio port that never answers: connect succeeds and CAT works."""
    monkeypatch.setattr("rigplane.core.transport.DISCOVERY_RETRIES", 2)
    monkeypatch.setattr("rigplane.core.transport.DISCOVERY_TIMEOUT", 0.05)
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
        with fast_connect():
            await radio.connect()
        try:
            assert radio._audio_port == dummy  # noqa: SLF001
            assert await radio.get_freq() == 14_074_000
            await await_until(
                lambda: radio._audio_serve_task is None,  # noqa: SLF001
                timeout=10.0,
                description="audio serve giving up",
            )
            assert radio._audio_transport is None  # noqa: SLF001
            assert any(
                "LAN audio channel unavailable" in record.getMessage()
                for record in caplog.records
            )
            with pytest.raises(DiscoveryTimeout):
                await radio.start_rx(lambda _packet: None)
        finally:
            await radio.disconnect()
    finally:
        guard.close()
        await sim.stop()
