"""THROWAWAY concealment-first probes (MOR-5247/MOR-5258). Delete before commit."""

from __future__ import annotations

import pytest
from _audio_rx_heartbeat import await_rx_heartbeat
from test_audio import _make_audio_bytes
from test_audio_rebuild_demand import demanded_radio  # noqa: F401

from rigplane.audio.lan_stream import AudioPacket
from rigplane.audio.session import RX_LIVENESS_TIMEOUT_S
from rigplane.testing.timing import ManualClock


@pytest.mark.asyncio
async def test_probe_concealment_first_then_real_frame_stamps(
    demanded_radio,
) -> None:
    radio = demanded_radio
    session = radio.audio_session
    sub = await session.subscribe_rx("held")
    # Concealment first: subscribers see it, the heartbeat does not move.
    session.bus._on_opus_packet(AudioPacket(0x9781, 0, b"plc", concealed=True))
    pkt = await sub.get(timeout=2.0)
    assert pkt is not None and pkt.concealed
    assert session.bus.last_rx_frame_monotonic is None
    # Real frame delayed behind it: the shared wait must find its stamp.
    transport = radio._audio_transport
    assert transport is not None
    transport._handle_packet(_make_audio_bytes(b"real-frame", send_seq=1))
    heartbeat = await await_rx_heartbeat(session.bus, timeout=2.0)
    assert heartbeat == session.bus.last_rx_frame_monotonic
    # And silence after that stamp is detected deterministically.
    decision = ManualClock(start=max(heartbeat, session._rx_armed_at))
    decision.advance(RX_LIVENESS_TIMEOUT_S)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(session, "_monotonic", decision)
        async with session._lock:
            session._check_liveness_locked()
    assert radio._audio_silence_repair_task is not None
    radio._audio_silence_repair_task.cancel()


@pytest.mark.asyncio
async def test_probe_baseline_wait_rejects_stale_stamp(demanded_radio) -> None:
    """The death-repair file's second-death shape (MOR-5258 P2)."""
    radio = demanded_radio
    session = radio.audio_session
    bus = session.bus
    sub = await session.subscribe_rx("held")
    transport = radio._audio_transport
    assert transport is not None
    transport._handle_packet(_make_audio_bytes(b"real-frame", send_seq=1))
    assert await sub.get(timeout=2.0) is not None
    heartbeat = await await_rx_heartbeat(bus, timeout=2.0)
    # Only concealment follows: a wait past the baseline must time out,
    # never accept the stale stamp.
    bus._on_opus_packet(AudioPacket(0x9781, 2, b"plc2", concealed=True))
    with pytest.raises(AssertionError):
        await await_rx_heartbeat(bus, baseline=heartbeat, timeout=0.2)
