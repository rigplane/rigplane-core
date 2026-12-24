"""Temporary proof (not for commit): the drain under a swapped loop clock."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from rigplane.testing.timing import VirtualClock

sys.path.insert(0, str(Path(__file__).parent))
from test_tx_under_fault_matrix import _WsKeyClient  # noqa: E402


@pytest.mark.realtime(reason="temporary probe of a real-loop timer")
async def test_drain_survives_a_swapped_clock() -> None:
    client = _WsKeyClient.__new__(_WsKeyClient)
    client._reader = asyncio.StreamReader()
    frames: asyncio.Queue = asyncio.Queue()
    task = asyncio.ensure_future(client._keep_reading(frames))
    await asyncio.sleep(0.01)
    loop = asyncio.get_running_loop()
    clock = VirtualClock(start=0.0)
    clock.install(loop)
    try:
        client._reader.feed_data(b"\x81\x01a")
        assert (await frames.get()) == (1, b"a")
        for _ in range(5):
            await asyncio.sleep(0)  # the drain arms its next read in the window
    finally:
        clock.uninstall(loop)
    await asyncio.sleep(0.05)
    assert frames.empty(), frames.get_nowait()
    client._reader.feed_data(b"\x81\x01b")
    assert (await asyncio.wait_for(frames.get(), 2.0)) == (1, b"b")
    task.cancel()
