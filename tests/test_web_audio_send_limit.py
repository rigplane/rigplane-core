"""The audio sender skips frames on a congested data channel (MOR-6858)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from rigplane.web.api_channel import SEND_HIGH_WATER_BYTES
from rigplane.web.handlers.audio import AudioBroadcaster, AudioHandler
from rigplane.web.transport import BackpressureSource


class _DataChannel:
    """Takes every frame at once, like aiortc; drains only when told to."""

    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.buffered = 0

    async def send_binary(self, data: bytes) -> None:
        self.sent.append(data)
        self.buffered += len(data)

    def buffered_bytes(self) -> int:
        return self.buffered

    def set_buffer_low_watermark(self, value: int) -> None:
        pass


async def _send_all(handler: AudioHandler, frames: list[bytes]) -> None:
    for frame in frames:
        handler._frame_queue.put_nowait(frame)
    sender = asyncio.create_task(handler._sender_loop())
    while not handler._frame_queue.empty():
        await asyncio.sleep(0)
    await asyncio.sleep(0)
    sender.cancel()
    await sender


def _frames(first: int, count: int, size: int = 1928) -> list[bytes]:
    return [bytes([index]) * size for index in range(first, first + count)]


@pytest.mark.parametrize("size", [1928, 3848, 168], ids=["pcm", "stereo", "opus"])
async def test_a_stalled_data_channel_holds_a_bounded_backlog(size: int) -> None:
    channel = _DataChannel()
    assert isinstance(channel, BackpressureSource)
    broadcaster = AudioBroadcaster(None)
    queue: asyncio.Queue[bytes] = asyncio.Queue()
    broadcaster._clients[id(queue)] = queue
    handler = AudioHandler(channel, None, broadcaster)
    handler._frame_queue = queue

    await _send_all(handler, _frames(0, 100, size))

    assert channel.buffered <= SEND_HIGH_WATER_BYTES
    sent = len(channel.sent)
    assert sent == min(
        16, SEND_HIGH_WATER_BYTES // size
    )  # at most 320 ms, whatever the codec
    assert broadcaster._client_queue_drops[id(queue)] == 100 - sent

    # The link drains: the next frames go out, the skipped ones never do.
    channel.buffered = 0
    await _send_all(handler, _frames(100, 3, size))
    assert channel.sent[sent:] == _frames(100, 3, size)


async def test_a_transport_without_a_buffer_reading_sends_every_frame() -> None:
    sent: list[bytes] = []

    async def send_binary(data: bytes) -> None:
        sent.append(data)

    handler = AudioHandler(
        SimpleNamespace(send_binary=send_binary), None, AudioBroadcaster(None)
    )
    await _send_all(handler, _frames(0, 100))
    assert sent == _frames(0, 100)
