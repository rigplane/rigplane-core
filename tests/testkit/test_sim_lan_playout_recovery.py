"""MOR-6520: LAN RX playout after an audio gap, through real UDP and the simulator."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from rigplane.radio import IcomRadio
from rigplane.testing.timing import await_until

from _perf_helpers import fast_connect
from testkit.ic705_fakes import ic705_lan_fake

_GAP_S = 2.0


@pytest.mark.parametrize("kind", ["paused", "lost"])
@pytest.mark.timeout(60)
@pytest.mark.realtime(reason="real UDP simulator, a real 2 s audio gap")
async def test_a_gap_does_not_leave_the_delay_at_its_cap(kind: str) -> None:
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
            await asyncio.sleep(1.5)
            if kind == "paused":
                # The radio stops and resumes with the next number.
                client = sim._audio_client  # noqa: SLF001
                assert client is not None
                sim.audio_stream_drop()
                await asyncio.sleep(_GAP_S)
                sim._audio_start_rx(*client)  # noqa: SLF001
            else:
                sim.audio_port_silence(0.0, _GAP_S)
                await asyncio.sleep(_GAP_S)
            resumed_at = asyncio.get_running_loop().time()
            await await_until(
                lambda: (bus.last_rx_frame_monotonic or 0.0) > resumed_at,
                timeout=3.0,
                description="real RX audio after the gap",
            )
            await asyncio.sleep(3.0)
            stats = bus.stats
            print("playout after the gap", kind, stats)
            # A loaded host may add real excursions; the cap is what must go.
            assert stats["playout_delay_ms"] < 400
        finally:
            await sub.release()
    finally:
        with contextlib.suppress(Exception):
            await radio.disconnect()
        await sim.stop()
