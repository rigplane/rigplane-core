"""LAN TX sound packets are numbered through one stream, not per key (MOR-6522).

The LAN simulator drops an audio number it has already heard, as the Xiegu
G7250 does, so a restart at 0 loses the second transmission here too.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from rigplane.profiles import get_radio_profile
from rigplane.radio import IcomRadio
from rigplane.testing.timing import await_until
from rigplane_testkit.icom.simulator import MockIcomRadio
from rigplane_testkit.sim.serve import build_lan_personality

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.realtime(reason="Uses the LAN simulator's loopback sockets"),
]

_PACKETS_PER_KEY = 3


@pytest.fixture
async def link() -> AsyncIterator[tuple[MockIcomRadio, IcomRadio]]:
    profile = get_radio_profile("G7250")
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
        yield sim, radio
    finally:
        await radio.disconnect()
        await sim.stop()


async def _transmit(sim: MockIcomRadio, radio: IcomRadio, start: str) -> list[int]:
    """One transmission; the audio numbers the radio heard during it."""
    before = len(sim.audio_tx_frames)
    await getattr(radio, start)()
    for _ in range(_PACKETS_PER_KEY):
        await radio.push_tx(bytes(640))
    await radio.stop_tx()
    await await_until(
        lambda: len(sim.audio_tx_frames) >= before + _PACKETS_PER_KEY,
        timeout=5.0,
        description="the sound packets of this transmission",
    )
    return [frame.inner_seq for frame in sim.audio_tx_frames[before:]]


@pytest.mark.parametrize("start", ["start_tx", "start_audio_tx_opus"])
async def test_the_second_transmission_continues_the_numbers(
    link: tuple[MockIcomRadio, IcomRadio], start: str
) -> None:
    sim, radio = link
    assert await _transmit(sim, radio, start) == [0, 1, 2]
    assert await _transmit(sim, radio, start) == [3, 4, 5]


async def test_the_numbers_wrap_between_two_transmissions(
    link: tuple[MockIcomRadio, IcomRadio],
) -> None:
    sim, radio = link
    await radio.start_tx()
    assert radio._audio_stream is not None  # noqa: SLF001
    radio._audio_stream._tx_seq = 0xFFFD  # noqa: SLF001
    await radio.stop_tx()
    assert await _transmit(sim, radio, "start_tx") == [0xFFFD, 0xFFFE, 0xFFFF]
    assert await _transmit(sim, radio, "start_tx") == [0, 1, 2]


async def test_a_new_connection_starts_the_numbers_anew(
    link: tuple[MockIcomRadio, IcomRadio],
) -> None:
    sim, radio = link
    assert await _transmit(sim, radio, "start_tx") == [0, 1, 2]
    await radio.disconnect()
    await radio.connect()
    assert await _transmit(sim, radio, "start_tx") == [0, 1, 2]
