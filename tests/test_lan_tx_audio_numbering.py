"""LAN TX sound packets are numbered through one session, not per key (MOR-6522)."""

from __future__ import annotations

import pytest

from rigplane.profiles import get_radio_profile
from rigplane.radio import IcomRadio
from rigplane.testing.timing import await_until
from rigplane_testkit.sim.serve import build_lan_personality

_PACKETS_PER_KEY = 3


@pytest.mark.asyncio
@pytest.mark.realtime(reason="Uses the LAN simulator's loopback sockets")
@pytest.mark.parametrize("model", ["G7250", "IC-705", "IC-7610"])
async def test_the_second_transmission_continues_the_numbers(model: str) -> None:
    profile = get_radio_profile(model)
    sim = build_lan_personality(profile, enable_audio=True)
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        profile=profile,
    )
    try:
        await radio.connect()
        for key in (1, 2):
            await radio.start_tx()
            for _ in range(_PACKETS_PER_KEY):
                await radio.push_tx(bytes(640))
            await radio.stop_tx()
            await await_until(
                lambda: len(sim.audio_tx_frames) >= key * _PACKETS_PER_KEY,
                timeout=5.0,
                description=f"the sound packets of transmission {key}",
            )
        numbers = [frame.inner_seq for frame in sim.audio_tx_frames]
        assert numbers == list(range(2 * _PACKETS_PER_KEY))
    finally:
        await radio.disconnect()
        await sim.stop()
