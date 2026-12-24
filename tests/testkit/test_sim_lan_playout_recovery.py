"""MOR-6520: LAN RX playout after audio gaps, through real UDP and the simulator."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from rigplane.radio import IcomRadio
from rigplane.testing.timing import await_until

from _perf_helpers import fast_connect
from testkit.ic705_fakes import ic705_lan_fake

_GAP_S = 1.5


@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator, real 1.5 s audio gaps")
async def test_two_radio_pauses_do_not_leave_the_delay_at_its_cap() -> None:
    sim = ic705_lan_fake(enable_audio=True, single_owner=True)
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model="IC-705",
        timeout=2.0,
    )
    try:
        with fast_connect():
            await radio.connect()
        bus = radio.audio_bus
        sub = await radio.audio_session.subscribe_rx("mor-6520")
        try:
            for _ in range(2):
                await asyncio.sleep(1.5)
                client = sim._audio_client  # noqa: SLF001
                assert client is not None
                # The radio stops sending and resumes with the next number.
                sim.audio_stream_drop()
                await asyncio.sleep(_GAP_S)
                resumed_at = asyncio.get_running_loop().time()
                sim._audio_start_rx(*client)  # noqa: SLF001
                await await_until(
                    lambda: (bus.last_rx_frame_monotonic or 0.0) > resumed_at,
                    timeout=3.0,
                    description="real RX audio after the gap",
                )
            await asyncio.sleep(2.0)
            stats = bus.stats
            print("playout after two pauses", stats)
            # A loaded host may add real excursions; the cap is what must go.
            assert stats["playout_delay_ms"] < 400
        finally:
            await sub.release()
    finally:
        with contextlib.suppress(Exception):
            await radio.disconnect()
        await sim.stop()
