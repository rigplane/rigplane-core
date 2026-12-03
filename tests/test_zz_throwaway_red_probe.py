"""THROWAWAY red probe: old immediate-read style, no helper. Delete before commit."""

from __future__ import annotations

import pytest
from test_audio import _make_audio_bytes
from test_audio_rebuild_demand import demanded_radio  # noqa: F401

from rigplane.audio.lan_stream import AudioPacket


@pytest.mark.asyncio
async def test_old_style_immediate_read_after_concealment_first(demanded_radio) -> None:
    radio = demanded_radio
    session = radio.audio_session
    sub = await session.subscribe_rx("held")
    session.bus._on_opus_packet(AudioPacket(0x9781, 0, b"plc", concealed=True))
    pkt = await sub.get(timeout=2.0)
    assert pkt is not None
    # Old style (origin/main): accept the first frame and read at once.
    assert session.bus.last_rx_frame_monotonic is not None
    transport = radio._audio_transport
    assert transport is not None
    transport._handle_packet(_make_audio_bytes(b"real", send_seq=1))
