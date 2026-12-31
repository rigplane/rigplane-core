"""Spectrum and state give way on a congested data channel (MOR-6805)."""

from __future__ import annotations

import asyncio
import json
import zlib
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.scope.hub import HubSubscription
from rigplane.scope.models import GrantedSubscription, View
from rigplane.testing.timing import VirtualClock, virtual_clock
from rigplane.web._delta_encoder import apply_delta
from rigplane.web.handlers.control import _STATE_BACKLOG_BYTES, ControlHandler
from rigplane.web.handlers.scope import ScopeHandler
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.transport.webrtc import (
    MEDIA_BACKLOG_BYTES,
    WebRtcDataChannelConnection,
)


class _Channel:
    """Takes every message at once, like aiortc; drains only when told to."""

    def __init__(self) -> None:
        self.label = "test"
        self.readyState = "open"
        self.bufferedAmount = 0
        self.sent: list[bytes | str] = []

    def on(self, event: str, listener: object) -> None:
        pass

    def send(self, data: bytes | str) -> None:
        self.sent.append(data)
        self.bufferedAmount += len(data)


def _connection(
    binary: _Channel, text: _Channel | None = None
) -> WebRtcDataChannelConnection:
    return WebRtcDataChannelConnection(
        cast(Any, binary),
        cast(Any, SimpleNamespace(connectionState="connected")),
        text_channel=cast(Any, text),
        media_channels=cast(Any, [binary] if text is not None else ()),
    )


def _grant(width: int) -> GrantedSubscription:
    return GrantedSubscription(
        "radio", None, View(14_000_000, 14_100_000), None, width, 30
    )


async def test_scope_skips_frames_on_a_stalled_link_but_never_a_grant() -> None:
    binary, text = _Channel(), _Channel()
    handler = ScopeHandler(_connection(binary, text))
    subscription = AsyncMock(spec=HubSubscription)
    subscription.granted = _grant(3000)
    frame = bytes(3000)
    subscription.receive_delivery.side_effect = [
        *[(_grant(3000), frame)] * 50,
        (_grant(1500), frame),
        StopAsyncIteration,
    ]

    await handler._sender(subscription, _grant(3000))

    assert len(binary.sent) == MEDIA_BACKLOG_BYTES // len(frame)
    # The new width is announced although its frame was skipped.
    assert len(text.sent) == 1
    assert json.loads(cast(str, text.sent[0]))["width"] == 1500


async def test_a_client_that_asked_gets_long_texts_compressed() -> None:
    channel = _Channel()
    conn = _connection(channel)
    long, short = json.dumps({"state": "x" * 5000}), '{"type":"heartbeat"}'

    await conn.send_text(long)
    conn.text_deflate = True
    await conn.send_text(long)
    await conn.send_text(short)

    plain, packed, small = channel.sent
    assert plain == long and small == short
    assert isinstance(packed, bytes) and len(packed) < 100
    assert zlib.decompress(packed).decode() == long


def _observe(server: WebServer, hz: int) -> None:
    server.command_state_store.apply(
        Observation(
            path=FieldPath.active("0", "freq_mode", "freq_hz"),
            value=hz,
            source=SourceMetadata(source="test", provider="test", transport="fake"),
            timestamp_monotonic=float(hz),
            provider_generation=server.command_state_store.provider_generation,
        )
    )
    server._last_state_broadcast = 0.0  # noqa: SLF001
    server._broadcast_state_update(force=True)  # noqa: SLF001


def _control(server: WebServer, conn: object) -> ControlHandler:
    return ControlHandler(
        cast(Any, conn), None, "test", "IC-7610", server=server, leaf_state_deltas=True
    )


async def _settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


@virtual_clock
async def test_state_is_held_back_and_replaced_by_one_current_full_state(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = WebServer(None, WebConfig(radio_model="IC-7610"))
    channel = _Channel()
    handler = _control(server, _connection(channel))
    initial = server.register_control_event_queue(
        handler._event_queue, leaf_deltas=True
    )
    sender = asyncio.create_task(handler._event_sender_loop())
    try:
        _observe(server, 14_070_000)
        await _settle()
        first = json.loads(cast(str, channel.sent.pop()))["data"]
        state = apply_delta(initial["data"], first)

        channel.bufferedAmount = _STATE_BACKLOG_BYTES
        _observe(server, 14_071_000)
        _observe(server, 14_072_000)
        handler._event_queue.put_nowait(
            {"type": "event", "name": "managed_transmit_changed", "data": {}}
        )
        await clock.elapse(1.0)
        # The transmit notice passes; no state update does.
        assert [json.loads(cast(str, m))["type"] for m in channel.sent] == ["event"]
        channel.sent.clear()

        # Drained but for a small reply, and the radio connection is being
        # replaced at the first try: the state still comes.
        channel.bufferedAmount = 100
        baseline = server.enqueue_control_state_baseline
        tries: list[object] = []

        def replaced_once(queue: Any) -> None:
            tries.append(queue)
            if len(tries) == 1:
                raise RuntimeError("provider generation changed")
            baseline(queue)

        monkeypatch.setattr(server, "enqueue_control_state_baseline", replaced_once)
        await clock.elapse(1.0)
        assert len(tries) == 2
        assert len(channel.sent) == 1
        full = json.loads(cast(str, channel.sent.pop()))["data"]
        assert full["type"] == "full"
        assert full["data"] != state

        # Deltas apply on top of that full state again.
        channel.bufferedAmount = 0
        _observe(server, 14_073_000)
        await _settle()
        delta = json.loads(cast(str, channel.sent.pop()))["data"]
        assert delta["type"] == "delta"
        assert apply_delta(full["data"], delta) == json.loads(
            json.dumps(server.build_public_state())
        )
    finally:
        sender.cancel()
        await sender


async def test_a_full_state_does_not_hold_back_the_deltas_behind_it() -> None:
    server = WebServer(None, WebConfig(radio_model="IC-7610"))
    channel = _Channel()
    handler = _control(server, _connection(channel))
    server.register_control_event_queue(handler._event_queue, leaf_deltas=True)
    channel.bufferedAmount = 51_000
    sender = asyncio.create_task(handler._event_sender_loop())
    try:
        _observe(server, 14_070_000)
        _observe(server, 14_071_000)
        await _settle()
        kinds = [json.loads(cast(str, m))["data"]["type"] for m in channel.sent]
        assert kinds == ["delta", "delta"]
    finally:
        sender.cancel()
        await sender


async def test_a_plain_socket_gets_every_state_update() -> None:
    server = WebServer(None, WebConfig(radio_model="IC-7610"))
    sent: list[str] = []

    async def send_text(text: str) -> None:
        sent.append(text)

    handler = _control(server, SimpleNamespace(send_text=send_text))
    server.register_control_event_queue(handler._event_queue, leaf_deltas=True)
    sender = asyncio.create_task(handler._event_sender_loop())
    try:
        for hz in range(14_070_000, 14_070_050):
            _observe(server, hz)
        await _settle()
        assert len(sent) == 50
    finally:
        sender.cancel()
        await sender


async def test_a_state_larger_than_the_limit_is_sent_once_the_channel_drained() -> None:
    server = WebServer(None, WebConfig(radio_model="IC-7610"))
    channel = _Channel()
    handler = _control(server, _connection(channel))
    channel.bufferedAmount = 100
    handler._event_queue.put_nowait(
        {"type": "state_update", "data": {"pad": "x" * (2 * _STATE_BACKLOG_BYTES)}}
    )
    sender = asyncio.create_task(handler._event_sender_loop())
    try:
        await _settle()
        assert len(channel.sent) == 1
    finally:
        sender.cancel()
        await sender


@virtual_clock
async def test_small_events_that_keep_waiting_do_not_keep_the_state_away(
    clock: VirtualClock,
) -> None:
    """A radio that reports in many small events never lets the channel run empty:
    it waits its turn behind the sound and the spectrum of the same peer."""
    server = WebServer(None, WebConfig(radio_model="IC-7610"))
    channel = _Channel()
    handler = _control(server, _connection(channel))
    server.register_control_event_queue(handler._event_queue, leaf_deltas=True)
    sender = asyncio.create_task(handler._event_sender_loop())
    left = 0  # messages that have left, in sending order
    full_at: list[int] = []

    def leave() -> None:
        """Let the oldest messages go, but keep 10 kB waiting."""
        nonlocal left
        while channel.bufferedAmount - len(channel.sent[left]) >= 10_000:
            channel.bufferedAmount -= len(channel.sent[left])
            left += 1

    try:
        handler._event_queue.put_nowait(
            {"type": "state_update", "data": {"pad": "x" * _STATE_BACKLOG_BYTES}}
        )
        await clock.elapse(0.01)
        handler._subscribed_streams.add("events")
        for tick in range(60):
            for _ in range(2):
                handler._event_queue.put_nowait(
                    {"type": "event", "name": "meter", "data": {"pad": "y" * 500}}
                )
            _observe(server, 14_070_000 + tick)
            await clock.elapse(0.1)
            if tick >= 20:  # until then nothing leaves
                leave()
            if tick < 20:
                assert len([m for m in channel.sent if '"state_update"' in m]) == 1
            full_at += [
                tick
                for m in channel.sent[1:]
                if not full_at and '"full"' in cast(str, m)[:200]
            ]
        assert channel.bufferedAmount >= 10_000
        assert full_at and full_at[0] <= 22
    finally:
        sender.cancel()
        await sender


@virtual_clock
async def test_a_second_state_waits_until_the_initial_one_has_left(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = WebServer(None, WebConfig(radio_model="IC-7610"))
    channel = _Channel()
    handler = _control(server, _connection(channel))
    register = server.register_control_event_queue
    initial = {"type": "full", "data": {"pad": "x" * 51_000}}

    def registered(*args: Any, **kwargs: Any) -> dict[str, Any]:
        register(*args, **kwargs)
        return initial

    def states() -> int:
        return len([m for m in channel.sent if '"state_update"' in cast(str, m)])

    monkeypatch.setattr(server, "register_control_event_queue", registered)
    run = asyncio.create_task(handler._run_channel())
    try:
        await clock.elapse(3.0)
        assert states() == 1
        # What a client that subscribes to ``state`` gets at once.
        handler._event_queue.put_nowait({"type": "state_update", "data": initial})
        await clock.elapse(1.0)
        assert states() == 1
        handler._event_queue.put_nowait({"type": "notification", "message": "n" * 6000})
        await clock.elapse(0.1)
        assert states() == 1
        channel.bufferedAmount = 6_000  # only what came after it still waits
        await clock.elapse(1.0)
        assert states() == 2
    finally:
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)


@virtual_clock
async def test_a_full_event_queue_keeps_its_transmit_notice_ahead_of_the_state(
    clock: VirtualClock,
) -> None:
    server = WebServer(None, WebConfig(radio_model="IC-7610"))
    channel = _Channel()
    handler = _control(server, _connection(channel))
    server.register_control_event_queue(handler._event_queue, leaf_deltas=True)
    channel.bufferedAmount = _STATE_BACKLOG_BYTES
    sender = asyncio.create_task(handler._event_sender_loop())
    try:
        _observe(server, 14_070_000)
        await clock.elapse(0.01)
        assert channel.sent == []

        # The channel drains while the sender sleeps and the queue is full.
        handler._event_queue.put_nowait(
            {"type": "event", "name": "managed_transmit_changed", "data": {}}
        )
        while not handler._event_queue.full():
            handler._event_queue.put_nowait({"type": "notification", "message": "n"})
        channel.bufferedAmount = 0
        await clock.elapse(1.0)
        channel.bufferedAmount = 0
        await clock.elapse(1.0)

        sent = [json.loads(cast(str, m)) for m in channel.sent]
        assert sent[0]["name"] == "managed_transmit_changed"
        assert [m["type"] for m in sent[1:-1]] == ["notification"] * 99
        assert sent[-1]["data"]["type"] == "full"
    finally:
        sender.cancel()
        await sender


@pytest.mark.parametrize(
    "notices", [0, 1, 99], ids=["changes", "one-notice", "one-among-notices"]
)
async def test_a_transmit_notice_does_not_push_a_state_change_out_of_a_full_queue(
    notices: int,
) -> None:
    server = WebServer(None, WebConfig(radio_model="IC-7610"))
    handler = _control(server, _connection(_Channel()))
    queue = handler._event_queue
    server.register_control_event_queue(queue, leaf_deltas=True)
    hz = 14_070_000
    while queue.qsize() < 100 - notices:
        hz += 1
        _observe(server, hz)
    for _ in range(notices):
        queue.put_nowait({"type": "notification", "message": "n"})
    assert queue.full()
    room = 100 - 2  # the transmit notice and the full state

    server._managed_tx_document_seq += 1
    await server._publish_managed_tx_document(server._managed_tx_document_seq)

    events = [queue.get_nowait() for _ in range(queue.qsize())]
    assert events[0]["name"] == "managed_transmit_changed"
    first = events[1]["data"]
    assert first["type"] == "full"
    state = first["data"]
    for event in events[2:]:
        if event["type"] != "state_update":
            continue
        state = apply_delta(state, event["data"])
    assert state["main"]["freqHz"] == hz
    kept = [event for event in events if event["type"] == "notification"]
    assert len(kept) == min(notices, room)


async def test_a_transmit_notice_takes_one_place_among_other_notices() -> None:
    server = WebServer(None, WebConfig(radio_model="IC-7610"))
    queue = _control(server, _connection(_Channel()))._event_queue
    server.register_control_event_queue(queue, leaf_deltas=True)
    while not queue.full():
        queue.put_nowait({"type": "notification", "message": "n"})
    for _ in range(2):  # the second one replaces the first
        server._managed_tx_document_seq += 1
        await server._publish_managed_tx_document(server._managed_tx_document_seq)
    _observe(server, 14_070_000)  # a state change takes a place of theirs too
    events = [queue.get_nowait() for _ in range(queue.qsize())]
    assert events[0]["data"]["type"] == "full"
    assert events[1]["name"] == "managed_transmit_changed"
    assert [event["type"] for event in events[2:]] == ["notification"] * 98


@virtual_clock
async def test_a_transmit_notice_goes_out_at_once_while_state_is_held_back(
    clock: VirtualClock,
) -> None:
    server = WebServer(None, WebConfig(radio_model="IC-7610"))
    channel = _Channel()
    handler = _control(server, _connection(channel))
    server.register_control_event_queue(handler._event_queue, leaf_deltas=True)
    channel.bufferedAmount = _STATE_BACKLOG_BYTES
    sender = asyncio.create_task(handler._event_sender_loop())
    try:
        _observe(server, 14_070_000)
        await clock.elapse(0.01)
        handler._event_queue.put_nowait(
            {"type": "event", "name": "managed_transmit_changed", "data": {}}
        )
        await clock.elapse(0.0)
        assert [json.loads(cast(str, m))["type"] for m in channel.sent] == ["event"]
    finally:
        sender.cancel()
        await sender
