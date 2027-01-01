"""Received audio is skipped, not queued, on a congested data channel (MOR-6858)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest

from rigplane.web.handlers.audio import AudioBroadcaster, AudioHandler
from rigplane.web.transport import MediaBudget
from rigplane.web.transport.webrtc import (
    MEDIA_BACKLOG_BYTES,
    WebRtcDataChannelConnection,
)


class _Channel:
    """Takes every message at once, like aiortc; drains only when told to."""

    def __init__(self, label: str) -> None:
        self.label = label
        self.readyState = "open"
        self.bufferedAmount = 0
        self.sent: list[bytes | str] = []

    def on(self, event: str, listener: object) -> None:
        pass

    def send(self, data: bytes | str) -> None:
        self.sent.append(data)
        self.bufferedAmount += len(data)


def _connection(
    kind: str, media: list[_Channel]
) -> tuple[WebRtcDataChannelConnection, _Channel, _Channel]:
    binary, text = _Channel(kind), _Channel(f"{kind}-text")
    media.append(binary)
    conn = WebRtcDataChannelConnection(
        cast(Any, binary),
        cast(Any, SimpleNamespace(connectionState="connected")),
        text_channel=cast(Any, text),
        media_channels=cast(Any, media),
    )
    return conn, binary, text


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
    conn, channel, _ = _connection("audio", [])
    assert isinstance(conn, MediaBudget)
    broadcaster = AudioBroadcaster(None)
    queue: asyncio.Queue[bytes] = asyncio.Queue()
    broadcaster._clients[id(queue)] = queue
    handler = AudioHandler(conn, None, broadcaster)
    handler._frame_queue = queue

    await _send_all(handler, _frames(0, 100, size))

    sent = len(channel.sent)
    # At most 320 ms, whatever the codec.
    assert sent == min(16, MEDIA_BACKLOG_BYTES // size)
    assert broadcaster._client_queue_drops[id(queue)] == 100 - sent

    # The link drains: the next frames go out, the skipped ones never do.
    channel.bufferedAmount = 0
    await _send_all(handler, _frames(100, 3, size))
    assert channel.sent[sent:] == _frames(100, 3, size)


def test_audio_and_scope_of_one_peer_share_one_budget() -> None:
    media: list[_Channel] = []
    audio, _, _ = _connection("audio", media)
    scope, scope_channel, _ = _connection("scope", media)

    scope_channel.bufferedAmount = MEDIA_BACKLOG_BYTES - 1000
    assert audio.admits_media(1000)
    assert not audio.admits_media(1001)

    # aiortc keeps a closed channel's bytes queued ahead of later ones.
    scope_channel.readyState = "closed"
    assert not audio.admits_media(1928)
    scope_channel.bufferedAmount = 0
    assert audio.admits_media(1928)


def test_spectrum_waits_until_the_audio_backlog_is_gone() -> None:
    media: list[_Channel] = []
    audio, audio_channel, _ = _connection("audio", media)
    scope, scope_channel, _ = _connection("scope", media)

    audio_channel.bufferedAmount = 1928  # one PCM16 frame
    assert scope.admits_media(3000, after_audio=True)
    audio_channel.bufferedAmount = 2 * 1928
    assert not scope.admits_media(3000, after_audio=True)
    # Only spectrum steps back: audio asks for the shared budget as before.
    assert audio.admits_media(1928)

    # Spectrum's own backlog is not the audio's.
    audio_channel.bufferedAmount = 0
    scope_channel.bufferedAmount = 2 * 3000
    assert scope.admits_media(3000, after_audio=True)


@pytest.mark.parametrize("frame", [1928, 3848], ids=["mono", "stereo"])
def test_spectrum_leaves_room_for_the_next_audio_frame(frame: int) -> None:
    media: list[_Channel] = []
    audio, audio_channel, _ = _connection("audio", media)
    scope, scope_channel, _ = _connection("scope", media)
    audio_channel.bufferedAmount = 1928

    while scope.admits_media(3000, after_audio=True):
        scope_channel.bufferedAmount += 3000

    assert scope_channel.bufferedAmount >= 8 * 3000
    assert audio.admits_media(frame)


def test_reliable_messages_do_not_use_the_budget_and_are_never_refused() -> None:
    conn, _, text = _connection("audio", [])
    text.bufferedAmount = 10 * MEDIA_BACKLOG_BYTES
    assert conn.admits_media(1928)


async def test_text_goes_out_while_media_is_refused() -> None:
    conn, binary, text = _connection("audio", [])
    binary.bufferedAmount = MEDIA_BACKLOG_BYTES
    assert not conn.admits_media(1928)
    await conn.send_text("audio_stop")
    assert text.sent == ["audio_stop"]


def test_a_frame_larger_than_the_budget_passes_an_empty_queue() -> None:
    conn, binary, _ = _connection("scope", [])
    assert conn.admits_media(MEDIA_BACKLOG_BYTES + 1)
    binary.bufferedAmount = 1
    assert not conn.admits_media(MEDIA_BACKLOG_BYTES + 1)


async def test_a_transport_without_a_budget_sends_every_frame() -> None:
    sent: list[bytes] = []

    async def send_binary(data: bytes) -> None:
        sent.append(data)

    handler = AudioHandler(
        SimpleNamespace(send_binary=send_binary), None, AudioBroadcaster(None)
    )
    await _send_all(handler, _frames(0, 100))
    assert sent == _frames(0, 100)


async def test_rearm_takes_audio_from_the_new_queue_at_once() -> None:
    """A re-arm while the sender waits in get() switches queues at once.

    The sender must not wait out the 0.5 s get() timeout on the replaced
    queue, and must never send a frame left in the old queue.
    """
    sent: list[bytes] = []

    async def send_binary(data: bytes) -> None:
        sent.append(data)

    async def send_text(data: str) -> None:
        _ = data

    handler = AudioHandler(
        SimpleNamespace(send_binary=send_binary, send_text=send_text),
        None,
        AudioBroadcaster(None),
    )
    await handler._start_rx()
    old_queue = handler._frame_queue
    sender = asyncio.create_task(handler._sender_loop())
    try:
        for _ in range(10):
            await asyncio.sleep(0)
        old_queue.put_nowait(b"\x06" * 64)
        await handler._start_rx()
        new_frame = b"\x07" * 64
        handler._frame_queue.put_nowait(new_frame)

        async def _wait_for_new() -> None:
            while new_frame not in sent:
                await asyncio.sleep(0)

        await asyncio.wait_for(_wait_for_new(), 0.2)
        assert sent == [new_frame]
    finally:
        sender.cancel()
        await asyncio.gather(sender, return_exceptions=True)
