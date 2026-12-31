from __future__ import annotations

import asyncio
import inspect
import json
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from rigplane.capabilities import CAP_CW, CAP_SYSTEM_SETTINGS
from rigplane.core.command_dispatch import (
    CommandUnsupportedError,
    execute_command_intent,
)
from rigplane.core.exceptions import CommandRejectedError
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import FreshnessClock, StateStore
from rigplane.profiles import resolve_radio_profile
from rigplane.runtime._poller_types import validate_command_queue_entry_currency
from rigplane.runtime.controller_authority import ControllerAuthority
from rigplane.runtime.managed_tx_authority import TxChannel, TxKey
from rigplane.runtime.managed_tx_fence import TxAbortFence
from rigplane.runtime.managed_tx_state import ManagedTxOutcome
from rigplane.runtime.tx_interlock import TxInterlockRefusal
from rigplane.testing.timing import VirtualClock
from rigplane.web import handlers as web_handlers
from rigplane.web.channel_attach import ClientChannelParams
from rigplane.web.handlers.control import ControlHandler
from rigplane.web.protocol import decode_json
from rigplane.web.radio_poller import CommandQueue, RadioPoller
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.transport.webrtc import WebRtcDataChannelConnection
from rigplane.web.transport.webrtc_session import WebRtcSessionManager, _Session
from rigplane.ws import WS_OP_CLOSE, WS_OP_TEXT, WebSocketConnection, make_frame
from test_managed_tx_http_route import _Writer, _reader
from test_web_managed_ptt_rejection import _QueueStack, _drain_one, _release
from test_webrtc_split_channel import _FakeChannel, _FakePc
from tests.web.test_control_write_deadline import _StalledWriter


@dataclass
class _Submission:
    outcome: ManagedTxOutcome

    async def wait_settlement(self) -> None:
        raise AssertionError("Web PTT admission waited for provider settlement")


class KeyRegistry:
    """Key registration as the real authority does it, for fakes."""

    def __init__(self) -> None:
        self.fence = TxAbortFence()

    def receive_key(
        self,
        channel: TxChannel,
        *,
        expires_at_monotonic: float | None = None,
        connection_generation: object | None = None,
    ) -> TxKey:
        key = TxKey(channel, 1, expires_at_monotonic, connection_generation, None)
        key.token = self.fence.issue(key)
        self.fence.register(key.token, lambda: None, scope=channel.owner)
        return key

    def key_is_registered(self, key: TxKey) -> bool:
        return self.fence.is_registered(key.token)

    def drop_key(self, key: TxKey) -> None:
        self.fence.remove(key.token)


class _Authority(KeyRegistry):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[bool, str]] = []
        self.next_outcome = ManagedTxOutcome.ACCEPTED
        self.force_off_calls = 0
        self.disconnect_calls: list[str] = []
        self.intent: str = "rx"
        self.tot_deadline = 120.0
        self.disconnect_started = asyncio.Event()
        self.disconnect_gate: asyncio.Event | None = None
        self.started_by: TxChannel | None = None

    def start_ptt_submission(
        self,
        on: bool,
        owner: str,
        *,
        ready: asyncio.Future[None],
        expires_at_monotonic: float,
        key: TxKey,
    ) -> asyncio.Task[_Submission]:
        self.calls.append((on, owner))
        self.started_by = key.channel
        submission = _Submission(self.next_outcome)

        async def complete() -> _Submission:
            await ready
            if submission.outcome is ManagedTxOutcome.ACCEPTED:
                self.intent = f"ptt:{owner}" if on else "rx"
            return submission

        del expires_at_monotonic
        return asyncio.create_task(complete())

    async def submit_ptt(self, on: bool, owner: str) -> _Submission:
        self.calls.append((on, owner))
        submission = _Submission(self.next_outcome)
        if submission.outcome is ManagedTxOutcome.ACCEPTED:
            self.intent = f"ptt:{owner}" if on else "rx"
        return submission

    async def submit_force_off(self) -> _Submission:
        self.force_off_calls += 1
        return _Submission(self.next_outcome)

    def start_owner_disconnect(self, owner: str) -> asyncio.Task[ManagedTxOutcome]:
        return asyncio.create_task(self.owner_disconnect(owner))

    def close_channel(self, channel: TxChannel) -> asyncio.Task[ManagedTxOutcome]:
        if self.started_by is channel:
            return self.start_owner_disconnect(channel.owner)

        async def nothing_of_ours() -> ManagedTxOutcome:
            return ManagedTxOutcome.REJECTED

        return asyncio.create_task(nothing_of_ours())

    async def owner_disconnect(self, owner: str) -> ManagedTxOutcome:
        self.disconnect_calls.append(owner)
        self.disconnect_started.set()
        if self.disconnect_gate is not None:
            await self.disconnect_gate.wait()
        outcome = (
            ManagedTxOutcome.ACCEPTED
            if self.intent == f"ptt:{owner}"
            else ManagedTxOutcome.REJECTED
        )
        if outcome is ManagedTxOutcome.ACCEPTED:
            self.intent = "rx"
        return outcome


def _radio() -> MagicMock:
    profile = resolve_radio_profile(model="IC-9700")
    radio = MagicMock()
    radio.profile = profile
    radio.model = profile.model
    radio.capabilities = set(profile.capabilities)
    radio.connected = True
    radio.radio_ready = True
    radio.set_ptt = AsyncMock()
    return radio


def _state_store(observed: object = None, *, stale: bool = False) -> StateStore:
    clock = FreshnessClock(start=10.0)
    store = StateStore(freshness_clock=clock)
    if observed is not None:
        store.apply(
            Observation(
                path=FieldPath.global_("tx_state", "ptt"),
                value=observed,
                source=SourceMetadata(source="poll_response", provider="test"),
                timestamp_monotonic=clock.now(),
                max_age=1.0,
            )
        )
        if stale:
            store.mark_stale_due(now=12.0)
    return store


def _handler(
    authority: _Authority | None,
    *,
    read_only: bool = False,
    observed: object = None,
    stale: bool = False,
    ws: Any | None = None,
    queue: Any | None = None,
    tx_owner: str | None = None,
) -> tuple[ControlHandler, SimpleNamespace, MagicMock]:
    queue = MagicMock() if queue is None else queue
    retained: set[asyncio.Task[Any]] = set()

    def spawn(coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        retained.add(task)
        task.add_done_callback(retained.discard)
        return task

    async def enqueue_managed_positive_tx(
        *,
        ready: asyncio.Future[None],
        submission: asyncio.Task[_Submission],
        **_kwargs: Any,
    ) -> _Submission:
        queue.put_ordered(
            None, positive_tx_ready=ready, positive_tx_submission=submission
        )
        ready.set_result(None)
        return await submission

    server = SimpleNamespace(
        command_queue=queue,
        command_state_store=_state_store(observed, stale=stale),
        register_control_event_queue=MagicMock(return_value={}),
        unregister_control_event_queue=MagicMock(),
        build_state_update_envelope=MagicMock(return_value={}),
        _managed_tx_authority=lambda: authority,
        enqueue_managed_positive_tx=enqueue_managed_positive_tx,
        _spawn=spawn,
        retained=retained,
    )
    radio = _radio()
    handler = ControlHandler(
        ws=ws or MagicMock(outbound_progress=0),
        radio=radio,
        server_version="test",
        radio_model="IC-9700",
        server=server,
        read_only=read_only,
        session_id="websocket-test",
        tx_owner=tx_owner,
        managed_tx_authority=authority,
    )
    return handler, server, radio


@pytest.fixture
async def heartbeat_channel(
    virtual_clock: VirtualClock, request: pytest.FixtureRequest
):
    """One control channel of a live session, run by ``ControlHandler.run()``.

    The indirect ``request.param`` picks the channel: the default is the
    session's primary over a queue double, whose close is the EOF queued
    behind the frames already sent; ``"webrtc"`` reads through the real
    adapter's ``recv()``, so a frame queued before the channel closed is
    still read after it; ``"websocket"`` reads through the real
    ``WebSocketConnection`` over a writer the test can stall, so the reply
    to a CLOSE frame holds the reader; ``"auxiliary"`` attaches as the
    session's auxiliary beside a primary that holds the lease.
    """
    start = virtual_clock.now
    kind = getattr(request, "param", None)

    def elapsed() -> float:
        return round(virtual_clock.now - start, 6)

    incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    sent: list[tuple[float, dict[str, Any]]] = []
    ingress: list[float] = []
    lease_ended: list[float] = []
    ack_started, ack_ready, ack_cancelled = (asyncio.Event() for _ in range(3))
    writes: list[str] = []
    ack_ready.set()

    async def recv() -> tuple[int, bytes]:
        msg = await incoming.get()
        if msg is None:
            raise EOFError
        if msg["type"] == "controller_heartbeat":
            ingress.append(elapsed())
        return WS_OP_TEXT, json.dumps(msg).encode()

    async def send_text(text: str) -> None:
        msg = decode_json(text)
        if msg["type"] == "controller_heartbeat":
            writes.append(msg["type"])
            ack_started.set()
            try:
                await ack_ready.wait()
            except asyncio.CancelledError:
                ack_cancelled.set()
                raise
        sent.append((elapsed(), msg))

    # "webrtc" and "websocket" read through the real receive side; sends
    # still go to the recorder either way.
    data_channel = _FakeChannel("control") if kind == "webrtc" else None
    stream: SimpleNamespace | None = None
    if kind == "websocket":
        reader = asyncio.StreamReader()
        stream = SimpleNamespace(reader=reader, writer=_StalledWriter(reader))
    conn: Any = None
    if data_channel is not None:
        conn = WebRtcDataChannelConnection(
            data_channel,  # type: ignore[arg-type]
            _FakePc(),  # type: ignore[arg-type]
        )
    elif stream is not None:
        conn = WebSocketConnection(stream.reader, stream.writer, clock=virtual_clock)
    ws: Any = SimpleNamespace(recv=recv, send_text=send_text, is_alive=lambda: True)
    if conn is not None:
        # The transport as serve_client_channel hands it to the handler.
        ws = SimpleNamespace(
            recv=conn.recv,
            send_text=send_text,
            is_alive=conn.is_alive,
            on_close=getattr(conn, "on_close", None),
        )

    def close_transport() -> None:
        if data_channel is not None:
            data_channel.close()
        elif stream is not None:
            stream.reader.feed_data(make_frame(WS_OP_CLOSE, b"\x03\xe8", mask=True))
        else:
            incoming.put_nowait(None)

    def send(msg: dict[str, Any] | None) -> None:
        if msg is None:
            close_transport()
        elif data_channel is not None:
            data_channel.deliver(json.dumps(msg))
        elif stream is not None:
            stream.reader.feed_data(
                make_frame(WS_OP_TEXT, json.dumps(msg).encode(), mask=True)
            )
        else:
            incoming.put_nowait(msg)

    tx = _Authority()
    released: list[float] = []

    async def release_session(owner: str) -> ManagedTxOutcome:
        # A session's end releases the TX it holds, as the server wires it.
        released.append(elapsed())
        return await tx.owner_disconnect(owner)

    controller = ControllerAuthority(
        ready=lambda: True,
        cleanup=AsyncMock(),
        clock=virtual_clock,
        release_session=release_session,
    )
    key = controller.acquire("pro")["controller_key"]
    role = "auxiliary" if kind == "auxiliary" else "primary"
    if role == "auxiliary":
        controller.attach(key, "primary", "websocket-primary")
    ticket = controller.attach(key, role, "websocket-test")
    # Production registers local channels with add_channel. Detaching the
    # primary removes its own callback, so observe session end on a sibling.
    controller.add_channel(ticket, lambda: None)
    sibling = controller.attach(key, "auxiliary", "observer")
    controller.add_channel(sibling, lambda: lease_ended.append(elapsed()))
    handler, server, radio = _handler(
        tx, ws=ws, queue=CommandQueue(), tx_owner=ticket.tx_owner
    )
    server.command_queue.bind_controller(controller)
    server.command_queue.bind_connection_generation(lambda: 1)
    server.enqueue_control_state_baseline = lambda queue: queue.put_nowait(
        {"type": "state_update", "data": {"type": "full", "data": {}}}
    )
    radio.capabilities.add(CAP_SYSTEM_SETTINGS)
    radio._controller_authority = controller
    with controller.bind(ticket):
        task = asyncio.create_task(handler.run())
    try:
        yield SimpleNamespace(
            kind=kind,
            send=send,
            close_transport=close_transport,
            writer=None if stream is None else stream.writer,
            sent=sent,
            ingress=ingress,
            lease_ended=lease_ended,
            released=released,
            ack_started=ack_started,
            ack_ready=ack_ready,
            ack_cancelled=ack_cancelled,
            writes=writes,
            ws=ws,
            task=task,
            controller=controller,
            ticket=ticket,
            server=server,
            radio=radio,
            tx=tx,
        )
    finally:
        if stream is not None:
            stream.writer.resume.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        controller.revoke()
        await controller.settle()
        if stream is not None:
            conn.abort()
            await stream.writer.wait_closed()


@pytest.mark.timeout(5)
@pytest.mark.parametrize(
    "delays",
    [(1,) * 6, (0.5,) * 12, (7,), (1,) * 5, (5.4,), ()],
    ids=["six-1s", "twelve-0.5s", "one-7s", "five-1s", "one-5.4s", "idle"],
)
async def test_heartbeat_cadence_with_queued_reads(
    heartbeat_channel, virtual_clock, delays
) -> None:
    channel = heartbeat_channel
    reads = iter(enumerate(delays))

    async def get_system_time() -> tuple[int, int]:
        index, delay = next(reads)
        await asyncio.sleep(delay)
        return 12, index

    channel.radio.get_system_time = AsyncMock(side_effect=get_system_time)
    for tick in range(21):
        if not channel.lease_ended:
            if tick == 1:
                for index in range(len(delays)):
                    channel.send(
                        {"type": "cmd", "name": "get_system_time", "id": index}
                    )
            if tick % 4 == 0:
                channel.send({"type": "controller_heartbeat"})
            channel.send({"type": "subscribe", "streams": ["state"]})
        await virtual_clock.elapse(0 if tick == 20 else 0.5)

    acks = [
        (t, msg["generation"])
        for t, msg in channel.sent
        if msg["type"] == "controller_heartbeat"
    ]
    ack_times = [t for t, _ in acks]
    lost_at = next(iter(channel.lease_ended), None)
    trace = (
        f"heartbeat ingress (s)={channel.ingress}, ACKs (s)={ack_times}, "
        f"lease loss (s)={lost_at}"
    )
    print(trace)
    expected = [0, 2, 4, 6, 8, 10]
    assert channel.ingress == ack_times == expected, trace
    assert not channel.lease_ended and not channel.task.done(), trace
    assert all(generation == channel.ticket.generation for _, generation in acks), trace
    with channel.controller.bind(channel.ticket):
        assert channel.controller.capture() is channel.ticket
    snapshots = [t for t, msg in channel.sent if msg["type"] == "state_update"]
    assert snapshots == [0, *(tick / 2 for tick in range(21))], trace
    responses = [msg for _, msg in channel.sent if msg["type"] == "response"]
    assert [(msg["id"], msg["ok"], msg.get("result")) for msg in responses] == [
        (index, True, {"hour": 12, "minute": index}) for index in range(len(delays))
    ], trace


@pytest.mark.timeout(5)
@pytest.mark.parametrize("end", ["expired", "closed", "revoked", "superseded"])
async def test_heartbeat_cannot_renew_ended_session(
    heartbeat_channel, virtual_clock, end
) -> None:
    channel = heartbeat_channel
    controller, ticket = channel.controller, channel.ticket
    channel.send({"type": "controller_heartbeat"})
    await virtual_clock.elapse(0)
    assert channel.sent[-1][1]["type"] == "controller_heartbeat"
    if end == "expired":
        await virtual_clock.elapse(5.75)
        assert controller.is_session_owner(ticket.tx_owner)
        assert not channel.lease_ended
        await virtual_clock.elapse(0.25)
        assert channel.lease_ended == [6]
    elif end == "closed":
        controller.detach(ticket)
    else:
        controller.revoke()
        if end == "superseded":
            key = controller.acquire("pro")["controller_key"]
            replacement = controller.attach(key, "primary", "replacement")
            assert replacement.generation > ticket.generation

    assert not controller.is_session_owner(ticket.tx_owner)
    channel.send({"type": "controller_heartbeat"})
    await virtual_clock.elapse(0)
    assert channel.ingress == [0, 6 if end == "expired" else 0]
    acks = [t for t, msg in channel.sent if msg["type"] == "controller_heartbeat"]
    assert acks == [0]
    # MOR-6850: the refusal is logged, never fatal. The reader lives on
    # until the transport closes.
    assert not channel.task.done()
    channel.send({"type": "ping"})
    await virtual_clock.elapse(0)
    assert channel.sent[-1][1] == {"type": "pong"}
    channel.send(None)
    await virtual_clock.elapse(0)
    assert channel.task.done()
    await channel.task
    if end == "superseded":
        active = controller.status(key=key)["heartbeat_trace"]["active"]
        assert active is not None and active["last_heartbeat_age_ms"] is None


@pytest.mark.timeout(5)
@pytest.mark.parametrize(
    "heartbeat_channel",
    [None, "webrtc"],
    indirect=True,
    ids=["frames-then-eof", "webrtc-close"],
)
async def test_primary_channel_close_ends_the_lease_before_the_queued_reads(
    heartbeat_channel, virtual_clock
) -> None:
    """MOR-6850: a heartbeat queued before the primary's transport closed
    must not keep its session transmitting until the worker drains."""
    channel = heartbeat_channel
    owner = channel.ticket.tx_owner
    # PTT was keyed from an auxiliary channel of this session: this
    # channel's own disconnect releases nothing, only its session's end.
    channel.tx.intent = f"ptt:{owner}"
    channel.send({"type": "controller_heartbeat"})
    await virtual_clock.elapse(0)

    def acks() -> list[float]:
        return [t for t, msg in channel.sent if msg["type"] == "controller_heartbeat"]

    assert acks() == [0]

    # The worker holds a slow read when the transport closes behind a heartbeat.
    read_started, finish_read = asyncio.Event(), asyncio.Event()

    async def slow_read() -> tuple[int, int]:
        read_started.set()
        await finish_read.wait()
        return 12, 0

    channel.radio.get_system_time = AsyncMock(side_effect=slow_read)
    channel.send({"type": "cmd", "name": "get_system_time", "id": "slow"})
    await virtual_clock.elapse(3)
    assert read_started.is_set()
    channel.send({"type": "controller_heartbeat"})
    channel.close_transport()
    await virtual_clock.elapse(0)
    await channel.controller.settle()

    # The lease ended with the transport and released the session's TX,
    # while the read it would have waited behind still runs.
    assert channel.released == [3], "the session's TX release waited for the read"
    assert channel.tx.disconnect_calls == [owner]
    assert channel.tx.intent == "rx"
    assert not channel.controller.is_session_owner(owner)
    assert not channel.task.done()
    assert acks() == [0]
    # The WebRTC adapter reports its own close, so the frame read after it
    # renewed nothing. A transport that reports its close only as the EOF
    # behind that frame renews in the step that ends the lease.
    lapse = channel.controller.status()["heartbeat_trace"]["recent_lapses"][-1]
    assert lapse["reason"] == "primary_detached"
    assert lapse["last_heartbeat_age_ms"] == (3000 if channel.kind == "webrtc" else 0)
    finish_read.set()
    await virtual_clock.elapse(0)
    assert channel.task.done()
    await channel.task


@pytest.mark.timeout(5)
@pytest.mark.parametrize("heartbeat_channel", ["websocket"], indirect=True)
async def test_close_frame_ends_the_lease_before_its_reply_drains(
    heartbeat_channel, virtual_clock
) -> None:
    """MOR-6850: a WebSocket answers a CLOSE frame before its reader is told.

    A stalled writer holds that reply for its whole write deadline; the
    lease and the TX it holds must not wait for it.
    """
    channel = heartbeat_channel
    owner = channel.ticket.tx_owner
    # PTT was keyed from an auxiliary channel of this session: this
    # channel's own disconnect releases nothing, only its session's end.
    channel.tx.intent = f"ptt:{owner}"

    # A heartbeat renews the lease while the transport is open; then the
    # outbound link stalls and the peer closes.
    channel.send({"type": "controller_heartbeat"})
    await virtual_clock.elapse(0)
    acks = [t for t, msg in channel.sent if msg["type"] == "controller_heartbeat"]
    assert acks == [0]
    channel.writer.stall = True
    await virtual_clock.elapse(2)
    channel.send({"type": "controller_heartbeat"})
    channel.close_transport()
    await virtual_clock.elapse(0)
    assert channel.writer.drain_parked.is_set()
    assert channel.writer.outbound.buffer.endswith(make_frame(WS_OP_CLOSE, b"\x03\xe8"))

    # The lease ended with the CLOSE frame itself, not with its reply.
    assert channel.released == [2], "the session's TX waited for the CLOSE reply"
    assert channel.lease_ended == [2]
    assert channel.tx.disconnect_calls == [owner]
    assert channel.tx.intent == "rx"
    assert not channel.controller.is_session_owner(owner)
    assert not channel.task.done()

    # The reader is still parked on the reply. The 6 s the heartbeat bought
    # would have kept the TX keyed up to this deadline; it is released.
    await virtual_clock.elapse(2.99)
    assert not channel.writer.outbound.aborted
    assert not channel.task.done()
    assert channel.tx.intent == "rx"
    await virtual_clock.elapse(0.12)
    assert channel.writer.outbound.aborted
    assert channel.task.done()
    await channel.task
    assert channel.released == [2]
    assert channel.tx.disconnect_calls == [owner]


@pytest.mark.timeout(5)
@pytest.mark.parametrize("heartbeat_channel", ["webrtc"], indirect=True)
async def test_closed_channel_admits_no_command_from_its_buffered_frames(
    heartbeat_channel, virtual_clock
) -> None:
    """MOR-6850: a data channel's close sentinel waits behind the frames it
    buffered; the lease must be fenced before the worker reaches them."""
    channel = heartbeat_channel
    owner = channel.ticket.tx_owner
    channel.tx.start_ptt_submission = MagicMock(
        side_effect=lambda on, owner, **_: asyncio.create_task(
            channel.tx.submit_ptt(on, owner)
        )
    )
    channel.radio.capabilities.add(CAP_CW)
    channel.radio.stop_cw_text = AsyncMock()
    channel.radio.set_tuner_status = AsyncMock()
    other_key = channel.controller.acquire("pro")["controller_key"]
    other = channel.controller.attach(other_key, "primary", "other")

    # A press, then a burst the reader yields between; the peer has closed
    # the channel, and queued a release and a stop behind the burst.
    channel.send({"type": "cmd", "id": "key", "name": "ptt_on"})
    for _ in range(8):
        channel.send({"type": "subscribe", "streams": ["state"]})
    channel.send({"type": "cmd", "id": "release", "name": "ptt_off"})
    channel.send({"type": "cmd", "id": "stop", "name": "stop_cw_text"})
    channel.send(
        {"type": "cmd", "id": "off", "name": "set_tuner_status", "params": {"value": 0}}
    )
    channel.close_transport()
    await virtual_clock.elapse(0)

    # No buffered press can reach admission, even before the first yield.
    channel.tx.start_ptt_submission.assert_called_once_with(False, owner)
    assert channel.tx.intent == "rx"
    assert channel.released == [0]
    assert channel.lease_ended == [0]
    assert not channel.controller.is_session_owner(owner)
    assert channel.controller.is_session_owner(other.tx_owner)
    # The release and both stops queued behind the press still run.
    channel.radio.stop_cw_text.assert_awaited_once()
    await _finish_tuner_off(channel, virtual_clock)
    assert channel.task.done()
    await channel.task
    await virtual_clock.elapse(0)
    assert channel.tx.calls == [(False, owner)]


@pytest.mark.timeout(5)
@pytest.mark.parametrize("heartbeat_channel", ["auxiliary"], indirect=True)
async def test_refused_heartbeat_keeps_the_release_and_the_stop_command(
    heartbeat_channel, virtual_clock
) -> None:
    """MOR-6850: an auxiliary's refused heartbeat must not cost the PTT OFF
    sent right after it, nor the reader that accepts stops."""
    channel = heartbeat_channel
    owner = channel.ticket.tx_owner
    # The session's primary holds PTT; this auxiliary never keyed.
    channel.tx.intent = f"ptt:{owner}"
    channel.tx.start_ptt_submission = MagicMock(
        side_effect=lambda on, owner: asyncio.create_task(
            channel.tx.submit_ptt(on, owner)
        )
    )
    channel.radio.capabilities.add(CAP_CW)
    channel.radio.stop_cw_text = AsyncMock()
    read_started, finish_read = asyncio.Event(), asyncio.Event()

    async def slow_read() -> tuple[int, int]:
        read_started.set()
        await finish_read.wait()
        return 12, 0

    channel.radio.get_system_time = AsyncMock(side_effect=slow_read)
    channel.send({"type": "cmd", "name": "get_system_time", "id": "slow"})
    await virtual_clock.elapse(0)
    assert read_started.is_set()

    # A client that believes itself the primary: a heartbeat, then the
    # release and a stop.
    channel.send({"type": "controller_heartbeat"})
    channel.send({"type": "cmd", "name": "ptt_off", "id": "release"})
    channel.send({"type": "cmd", "name": "stop_cw_text", "id": "stop"})
    await virtual_clock.elapse(0)
    # The PTT OFF behind the refused heartbeat was read at once.
    channel.tx.start_ptt_submission.assert_called_once_with(False, owner)
    assert channel.tx.intent == "rx"
    assert [msg for _, msg in channel.sent if msg.get("id") == "release"] == [
        {"type": "response", "id": "release", "ok": True, "result": {}}
    ]
    assert not [t for t, msg in channel.sent if msg["type"] == "controller_heartbeat"]
    assert channel.controller.is_session_owner(owner)
    assert not channel.task.done()

    # The stop, too, has already reached the radio while the read is held.
    channel.radio.stop_cw_text.assert_awaited_once()
    finish_read.set()
    await virtual_clock.elapse(0)
    channel.radio.stop_cw_text.assert_awaited_once()
    assert [msg for _, msg in channel.sent if msg.get("id") == "stop"] == [
        {"type": "response", "id": "stop", "ok": True, "result": {}}
    ]
    assert not channel.task.done()

    # An auxiliary's close ends nothing: the primary keeps its session.
    channel.send(None)
    await virtual_clock.elapse(0)
    assert channel.task.done()
    await channel.task
    assert channel.controller.is_session_owner(owner)
    assert channel.lease_ended == []


async def _finish_tuner_off(channel, virtual_clock) -> None:
    queue = channel.server.command_queue
    entry = queue.take_entry()
    assert entry is not None and entry.command_id == "off"
    assert entry.future is not None and not entry.future.done()
    validate_command_queue_entry_currency(
        entry,
        now=virtual_clock(),
        provider_generation=channel.server.command_state_store.provider_generation,
        connection_generation=1,
        session_is_live=queue.session_is_live,
        require_connection_generation=True,
    )
    await execute_command_intent(channel.radio, entry.command)
    entry.future.set_result(None)
    await virtual_clock.elapse(0)
    channel.radio.set_tuner_status.assert_awaited_once_with(value=0)


@pytest.mark.timeout(5)
async def test_stalled_ack_coalesces_without_missing_renewals(
    heartbeat_channel, virtual_clock
) -> None:
    channel = heartbeat_channel
    channel.ack_ready.clear()
    for _ in range(5):
        for _ in range(20):
            channel.send({"type": "controller_heartbeat"})
        await virtual_clock.elapse(2)
        assert channel.controller.is_session_owner(channel.ticket.tx_owner)
        assert len(channel.writes) == 1
    channel.ack_ready.set()
    await virtual_clock.elapse(0)
    assert 1 <= len(channel.writes) <= 2
    before = len(channel.writes)
    channel.send({"type": "controller_heartbeat"})
    await virtual_clock.elapse(0)
    assert len(channel.writes) == before + 1


@pytest.mark.timeout(5)
@pytest.mark.parametrize("fail_reply", [False, True])
async def test_stops_survive_slow_read_and_failed_reply(
    heartbeat_channel, virtual_clock, fail_reply
) -> None:
    channel = heartbeat_channel
    read, stop = asyncio.Event(), asyncio.Event()
    send = channel.ws.send_text

    async def write(text: str) -> None:
        if fail_reply and decode_json(text).get("id") == "read":
            raise BrokenPipeError("read reply lost")
        await send(text)

    async def slow_read() -> tuple[int, int]:
        await read.wait()
        return 12, 0

    channel.ws.send_text = write
    channel.radio.get_system_time = AsyncMock(side_effect=slow_read)
    channel.radio.stop_cw_text = AsyncMock(side_effect=stop.wait)
    channel.radio.send_cw_text = AsyncMock()
    channel.radio.set_tuner_status = AsyncMock()
    channel.radio.capabilities.add(CAP_CW)
    for name, params, cmd_id in (
        ("get_system_time", {}, "read"),
        ("send_cw_text", {"text": "CQ"}, "cw"),
        ("set_tuner_status", {"value": 2}, "tune"),
        ("stop_cw_text", {}, "stop"),
        ("set_tuner_status", {"value": 0}, "off"),
    ):
        channel.send({"type": "cmd", "name": name, "id": cmd_id, "params": params})
    await virtual_clock.elapse(0)
    channel.radio.get_system_time.assert_awaited_once()
    channel.radio.stop_cw_text.assert_awaited_once()
    assert channel.server.command_queue.pending_count == 1
    read.set()
    await virtual_clock.elapse(0)
    stop.set()
    await _finish_tuner_off(channel, virtual_clock)
    channel.radio.send_cw_text.assert_not_awaited()
    assert not channel.server.command_queue.has_commands
    if fail_reply:
        assert channel.task.done()
        with pytest.raises(BrokenPipeError):
            await channel.task
    else:
        replies = {m["id"]: m for _, m in channel.sent if m["type"] == "response"}
        assert replies["stop"]["ok"] and replies["off"]["ok"]
        assert (
            replies["cw"]["result"] == replies["tune"]["result"] == {"superseded": True}
        )


@pytest.mark.timeout(5)
@pytest.mark.parametrize("same_owner", [True, False])
@pytest.mark.parametrize("refused", [False, True])
async def test_release_on_another_channel_fences_only_its_owners_press(
    virtual_clock, same_owner, refused
) -> None:
    stack = _QueueStack()
    controller = stack.server._controller
    stack.authority.bind_controller(controller)
    stack.radio._controller_authority = controller
    stack.radio.capabilities.add(CAP_SYSTEM_SETTINGS)
    stack.authority._abort_fence.unrecorded_tx = refused
    key = controller.acquire("pro")["controller_key"]
    primary = controller.attach(key, "primary", "channel-a")
    if same_owner:
        second = controller.attach(key, "auxiliary", "channel-b")
    else:
        other_key = controller.acquire("pro")["controller_key"]
        second = controller.attach(other_key, "primary", "channel-b")
    gate = asyncio.Event()

    async def slow_read() -> tuple[int, int]:
        await gate.wait()
        return 12, 0

    stack.radio.get_system_time = AsyncMock(side_effect=slow_read)
    tasks = []
    replies = {}

    async def write(text: str) -> None:
        msg = decode_json(text)
        if msg["type"] == "response":
            replies[msg["id"]] = msg

    a, b = asyncio.Queue(), asyncio.Queue()
    try:
        for ticket, inbox in ((primary, a), (second, b)):
            handler = ControlHandler(
                SimpleNamespace(recv=inbox.get, send_text=write),
                stack.radio,
                "test",
                stack.radio.model,
                server=stack.server,
                session_id=ticket.session_id,
                tx_owner=ticket.tx_owner,
                managed_tx_authority=stack.authority,
            )
            with controller.bind(ticket):
                tasks.append(asyncio.create_task(handler.run()))
        a.put_nowait((WS_OP_TEXT, b'{"type":"cmd","name":"get_system_time"}'))
        a.put_nowait((WS_OP_TEXT, b'{"type":"cmd","id":"old","name":"ptt_on"}'))
        await virtual_clock.elapse(0)
        stack.radio.get_system_time.assert_awaited_once()
        assert not stack.queue.has_commands
        b.put_nowait((WS_OP_TEXT, b'{"type":"cmd","id":"up","name":"ptt_off"}'))
        await virtual_clock.elapse(0)
        assert replies["up"]["ok"] is not refused
        gate.set()
        await virtual_clock.elapse(0)
        if stack.queue.has_commands:
            await _drain_one(stack)
            await virtual_clock.elapse(0)
        if same_owner:
            assert not stack.lane.effects
            assert replies["old"]["result"] == {"superseded": True}
            a.put_nowait((WS_OP_TEXT, b'{"type":"cmd","id":"new","name":"ptt_on"}'))
            await virtual_clock.elapse(0)
            await _drain_one(stack)
            await virtual_clock.elapse(0)
            assert replies["new"]["ok"]
        assert stack.authority.tx_holder_nowait() == primary.tx_owner
    finally:
        gate.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        controller.revoke()
        await controller.settle()
        await _release(stack.authority)


@pytest.mark.timeout(5)
@pytest.mark.parametrize("end", ["cancel", "eof"])
@pytest.mark.parametrize("slow_ack", [False, True])
async def test_ptt_off_and_cleanup_with_heartbeat_reply(
    heartbeat_channel, virtual_clock, end, slow_ack
) -> None:
    channel = heartbeat_channel
    owner = channel.ticket.tx_owner
    channel.tx.intent = f"ptt:{owner}"
    channel.tx.start_ptt_submission = MagicMock(
        side_effect=lambda on, owner: asyncio.create_task(
            channel.tx.submit_ptt(on, owner)
        )
    )
    if slow_ack:
        channel.ack_ready.clear()
    channel.send({"type": "controller_heartbeat"})
    await virtual_clock.elapse(0)
    assert channel.ack_started.is_set()

    channel.send({"type": "cmd", "name": "ptt_off", "id": "release"})
    await virtual_clock.elapse(0)
    channel.tx.start_ptt_submission.assert_called_once_with(False, owner)
    assert channel.tx.intent == "rx"
    assert channel.sent[-1][1] == {
        "type": "response",
        "id": "release",
        "ok": True,
        "result": {},
    }
    ack_sent = any(msg["type"] == "controller_heartbeat" for _, msg in channel.sent)
    assert ack_sent == (not slow_ack)

    if end == "cancel":
        channel.task.cancel()
    else:
        channel.send(None)
    await virtual_clock.elapse(0)
    assert channel.task.done()
    if end == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await channel.task
    else:
        await channel.task
    assert channel.ack_cancelled.is_set() == slow_ack
    assert not channel.controller.is_session_owner(channel.ticket.tx_owner)
    assert not channel.server.command_queue.session_is_live("websocket-test")
    channel.server.unregister_control_event_queue.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "params", "on", "result"),
    (
        ("ptt", {"state": True}, True, {"state": True}),
        ("ptt", {"state": False}, False, {"state": False}),
        ("ptt_on", {}, True, {}),
        ("ptt_off", {}, False, {}),
    ),
)
async def test_ws_ptt_aliases_use_shared_queue_for_on_and_direct_authority_for_off(
    name: str, params: dict[str, Any], on: bool, result: dict[str, Any]
) -> None:
    authority = _Authority()
    handler, server, radio = _handler(authority)
    assert await handler._enqueue_command(name, params) == result
    assert authority.calls == [(on, "websocket-test")]
    assert authority.force_off_calls == 0
    server.command_queue.put.assert_not_called()
    if on:
        server.command_queue.put_ordered.assert_called_once()
    else:
        server.command_queue.put_ordered.assert_not_called()
    radio.set_ptt.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", (1, "false", {}), ids=("integer", "string", "object"))
async def test_ws_ptt_rejects_non_boolean_state_before_authority(state: object) -> None:
    authority = _Authority()
    handler, server, radio = _handler(authority)
    with pytest.raises(ValueError, match="state must be a boolean"):
        await handler._enqueue_command("ptt", {"state": state})
    assert authority.calls == []
    server.command_queue.put.assert_not_called()
    radio.set_ptt.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejected_admission_is_a_terminal_ws_error() -> None:
    authority = _Authority()
    authority.next_outcome = ManagedTxOutcome.REJECTED
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    handler, _, _ = _handler(authority, ws=ws)
    await handler._dispatch_command("command-1", "ptt_on", {})
    response = decode_json(ws.send_text.await_args.args[0])
    assert response["ok"] is False
    assert response["id"] == "command-1"
    assert authority.calls == [(True, "websocket-test")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("observed", "stale"),
    ((False, False), (True, False), (None, False), (True, True)),
    ids=("rx", "tx", "unknown", "stale"),
)
async def test_observed_rf_never_changes_ptt_admission(
    observed: object, stale: bool
) -> None:
    authority = _Authority()
    handler, server, _ = _handler(authority, observed=observed, stale=stale)
    await handler._enqueue_command("ptt_on", {})
    assert authority.calls == [(True, "websocket-test")]
    server.command_queue.put.assert_not_called()


@pytest.mark.asyncio
async def test_missing_authority_and_ownerless_http_ptt_fail_closed() -> None:
    handler, server, radio = _handler(None)
    with pytest.raises(CommandRejectedError, match="authority unavailable"):
        await handler._enqueue_command("ptt_on", {})
    with pytest.raises(CommandUnsupportedError, match="WebSocket owner"):
        await handler._enqueue_command("ptt_off", {}, source="http")
    server.command_queue.put.assert_not_called()
    radio.set_ptt.assert_not_awaited()


@pytest.mark.asyncio
async def test_provider_rejection_fails_before_wire() -> None:
    authority = _Authority()
    authority.next_outcome = ManagedTxOutcome.REJECTED
    handler, server, radio = _handler(authority)
    with pytest.raises(CommandRejectedError):
        await handler._enqueue_command("ptt_on", {})
    server.command_queue.put.assert_not_called()
    radio.set_ptt.assert_not_awaited()


@pytest.mark.asyncio
async def test_repeat_ptt_on_does_not_mutate_tot_or_wait_for_settlement() -> None:
    authority = _Authority()
    handler, _, _ = _handler(authority)
    await handler._enqueue_command("ptt_on", {})
    await handler._enqueue_command("ptt_on", {})
    assert authority.calls == [
        (True, "websocket-test"),
        (True, "websocket-test"),
    ]
    assert authority.tot_deadline == 120.0


def _eof_ws() -> SimpleNamespace:
    async def recv() -> tuple[int, bytes]:
        raise EOFError

    return SimpleNamespace(send_text=AsyncMock(), recv=recv)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("intent", "expected"),
    (
        ("ptt:websocket-test", "rx"),
        ("ptt:websocket-other", "ptt:websocket-other"),
        ("transmit", "transmit"),
    ),
    ids=("matching-owner", "unrelated-owner", "transmit-latch"),
)
async def test_disconnect_is_owner_scoped_and_preserves_transmit(
    intent: str, expected: str
) -> None:
    authority = _Authority()
    authority.intent = intent
    handler, server, _ = _handler(authority, ws=_eof_ws())
    await handler.run()
    assert authority.disconnect_calls == ["websocket-test"]
    assert authority.intent == expected
    assert authority.force_off_calls == 0
    server.command_queue.put.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("during_drain", [False, True], ids=["receiving", "draining"])
@pytest.mark.timeout(5)
async def test_cancelled_handler_finishes_cleanup_and_retains_disconnect_release(
    monkeypatch: pytest.MonkeyPatch,
    during_drain: bool,
    virtual_clock: VirtualClock,
) -> None:
    authority = _Authority()
    authority.intent = "ptt:websocket-test"
    authority.disconnect_gate = asyncio.Event()
    recv_gate = asyncio.Event()
    recv_started = asyncio.Event()
    sender_cancelled = asyncio.Event()
    command_started = asyncio.Event()
    command_cancelled = asyncio.Event()
    frames = iter(
        (
            b'{"type":"cmd","id":"setting","name":"set_split_freq"}',
            b'{"type":"cmd","id":"press","name":"ptt_on"}',
        )
    )

    async def recv() -> tuple[int, bytes]:
        frame = next(frames, None)
        if frame is not None:
            return WS_OP_TEXT, frame
        recv_started.set()
        await recv_gate.wait()
        raise EOFError

    async def enqueue(name: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        assert name == "set_split_freq"
        command_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            command_cancelled.set()
        raise AssertionError("the held command must be cancelled")

    async def event_sender() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            sender_cancelled.set()
            raise

    handler, server, _ = _handler(
        authority,
        ws=SimpleNamespace(outbound_progress=0, send_text=AsyncMock(), recv=recv),
    )
    queue = CommandQueue()
    server.command_queue = queue
    server.unregister_control_event_queue.side_effect = RuntimeError(
        "unregister failed"
    )
    monkeypatch.setattr(handler, "_event_sender_loop", event_sender)
    enqueue_command = AsyncMock(side_effect=enqueue)
    monkeypatch.setattr(handler, "_enqueue_command", enqueue_command)
    pending_flush = asyncio.create_task(asyncio.Event().wait())
    handler._cmd_flush_tasks["pending"] = pending_flush  # noqa: SLF001
    handler._cmd_pending["pending"] = ("id", "set_freq", {})  # noqa: SLF001
    task = asyncio.create_task(handler.run())
    try:
        await recv_started.wait()
        await command_started.wait()
        assert queue.session_is_live("websocket-test")
        if during_drain:
            recv_gate.set()
            await virtual_clock.elapse(0)
            assert sender_cancelled.is_set()
        task.cancel()
        await virtual_clock.elapse(0)
        assert task.done()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not queue.session_is_live("websocket-test")
        server.unregister_control_event_queue.assert_called_once_with(
            handler._event_queue,  # noqa: SLF001
            session_id="websocket-test",
        )
        assert sender_cancelled.is_set()
        assert command_cancelled.is_set()
        enqueue_command.assert_awaited_once()
        assert not handler._cmd_flush_tasks  # noqa: SLF001
        assert not handler._cmd_pending  # noqa: SLF001
        assert pending_flush.cancelling()
        release_task = handler._disconnect_task  # noqa: SLF001
        assert release_task is not None
        assert authority.disconnect_started.is_set()
        assert not release_task.cancelled()
        authority.disconnect_gate.set()
        await release_task
        assert authority.disconnect_calls == ["websocket-test"]
        assert authority.intent == "rx"
    finally:
        authority.disconnect_gate.set()
        if not task.done() and not task.cancelling():
            task.cancel()
        if not pending_flush.done():
            pending_flush.cancel()
        await asyncio.gather(task, pending_flush, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_receive_reset_propagates_after_running_command_finishes(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    authority = _Authority()
    reset = ConnectionResetError("connection reset")
    command_started, finish_command = asyncio.Event(), asyncio.Event()
    command_finished, sender_cancelled = asyncio.Event(), asyncio.Event()
    frames = iter((b'{"type":"cmd","id":"setting","name":"set_split_freq"}',))

    async def recv() -> tuple[int, bytes]:
        frame = next(frames, None)
        if frame is not None:
            return WS_OP_TEXT, frame
        await command_started.wait()
        raise reset

    async def enqueue(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        command_started.set()
        await finish_command.wait()
        command_finished.set()
        return {}

    async def event_sender() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            sender_cancelled.set()

    handler, server, _ = _handler(
        authority,
        ws=SimpleNamespace(outbound_progress=0, send_text=AsyncMock(), recv=recv),
    )
    server.command_queue = CommandQueue()
    monkeypatch.setattr(handler, "_enqueue_command", enqueue)
    monkeypatch.setattr(handler, "_event_sender_loop", event_sender)
    task = asyncio.create_task(handler.run())
    try:
        # Every step is a loop callback, so settle the loop instead of a real-time bound.
        await virtual_clock.elapse(0)
        assert sender_cancelled.is_set() and authority.disconnect_started.is_set()
        finish_command.set()
        await virtual_clock.elapse(0)
        assert task.done()
        with pytest.raises(ConnectionResetError) as raised:
            await task
        assert raised.value is reset
        server.unregister_control_event_queue.assert_called_once()
        assert command_finished.is_set()
    finally:
        finish_command.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_eof_disconnects_controller_while_coalesced_flush_is_running(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    flush_started, finish_flush = asyncio.Event(), asyncio.Event()
    close_socket = asyncio.Event()
    controller = MagicMock(spec=ControllerAuthority)
    frames = iter(
        (
            b'{"type":"cmd","id":"a","name":"set_freq","params":{"freq":14000000}}',
            b'{"type":"cmd","id":"b","name":"set_freq","params":{"freq":14000001}}',
        )
    )

    async def recv() -> tuple[int, bytes]:
        frame = next(frames, None)
        if frame is not None:
            return WS_OP_TEXT, frame
        await close_socket.wait()
        raise EOFError

    async def enqueue(
        _name: str, params: dict[str, Any], *_args: Any, **_kwargs: Any
    ) -> dict[str, Any]:
        if params["freq"] == 14000001:
            flush_started.set()
            await finish_flush.wait()
        return {}

    handler, server, radio = _handler(
        _Authority(),
        ws=SimpleNamespace(outbound_progress=0, send_text=AsyncMock(), recv=recv),
    )
    server.command_queue = CommandQueue()
    monkeypatch.setattr(handler, "_clock", virtual_clock)
    monkeypatch.setattr(handler, "_enqueue_command", enqueue)
    task = asyncio.create_task(handler.run())
    try:
        # Every step is a loop callback, so settle the loop instead of a real-time bound.
        await virtual_clock.elapse(0)
        assert handler._cmd_flush_tasks, "second frame not coalesced"  # noqa: SLF001
        await virtual_clock.elapse(handler._CMD_MIN_INTERVAL)  # noqa: SLF001
        assert flush_started.is_set()
        radio._controller_authority = controller  # noqa: SLF001
        close_socket.set()
        await virtual_clock.elapse(0)
        controller.disconnect_control.assert_called_once_with("websocket-test")
        assert not task.done()
        finish_flush.set()
        await virtual_clock.elapse(0)
        assert task.done()
        await task
        controller.disconnect_control.assert_called_once_with("websocket-test")
    finally:
        close_socket.set()
        finish_flush.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_eof_ends_the_lease_before_the_commands_already_read_run(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    """MOR-6850: the lease ends when the transport closes, not once the
    worker has run every command read before the close; the commands
    themselves still settle in order."""
    started, finish, sender_cancelled = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    order: list[str] = []
    controller = MagicMock(spec=ControllerAuthority)
    controller.disconnect_control.side_effect = lambda _id: order.append("lease-end")
    frames = iter(
        (
            b'{"type":"cmd","id":"a","name":"set_split_freq"}',
            b'{"type":"cmd","id":"b","name":"set_split_mode"}',
        )
    )

    async def recv() -> tuple[int, bytes]:
        frame = next(frames, None)
        if frame is not None:
            return WS_OP_TEXT, frame
        await started.wait()
        raise EOFError

    async def enqueue(name: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        started.set()
        await finish.wait()
        order.append(name)
        return {}

    async def event_sender() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            sender_cancelled.set()

    handler, server, radio = _handler(
        _Authority(),
        ws=SimpleNamespace(outbound_progress=0, send_text=AsyncMock(), recv=recv),
    )
    server.command_queue = CommandQueue()
    monkeypatch.setattr(handler, "_enqueue_command", enqueue)
    monkeypatch.setattr(handler, "_event_sender_loop", event_sender)
    monkeypatch.setattr(handler, "_validate_controller_command", lambda *_a, **_k: None)
    radio._controller_authority = controller  # noqa: SLF001
    task = asyncio.create_task(handler.run())
    try:
        await virtual_clock.elapse(0)
        assert sender_cancelled.is_set()
        # The first command is still running: the lease has ended already.
        assert order == ["lease-end"]
        finish.set()
        await virtual_clock.elapse(0)
        assert task.done()
        await task
        assert order == ["lease-end", "set_split_freq", "set_split_mode"]
    finally:
        finish.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "payload", "status"),
    (
        ("/api/v1/commands", {"name": "ptt_on", "params": {}}, 409),
        (
            "/api/v1/commands/batch",
            {"steps": [{"name": "ptt_off", "params": {}}]},
            200,
        ),
    ),
    ids=("single", "batch"),
)
async def test_generic_http_ptt_is_rejected_before_queue(
    path: str, payload: dict[str, Any], status: int
) -> None:
    server = WebServer(_radio(), WebConfig(host="127.0.0.1", port=0))
    reader, headers = _reader(payload)
    writer = _Writer()

    await server._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        path,
        headers=headers,
        reader=reader,
    )

    assert writer.status == status
    assert writer.payload["ok"] is False
    assert not server.command_queue.drain()


@pytest.mark.asyncio
async def test_managed_force_off_remains_available_while_generic_ptt_is_closed() -> (
    None
):
    authority = _Authority()
    server = WebServer(_radio(), WebConfig(host="127.0.0.1", port=0, read_only=True))
    server._production_managed_tx_port = SimpleNamespace(authority=authority)  # noqa: SLF001
    reader, headers = _reader({"operation": "force_off"})
    writer = _Writer()

    await server._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/managed-transmit/command",
        headers=headers,
        reader=reader,
    )

    assert writer.status == 202
    assert authority.force_off_calls == 1
    assert not server.command_queue.drain()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_server", (True, False), ids=("server", "serverless"))
async def test_webrtc_control_handler_receives_explicit_exact_authority(
    monkeypatch: pytest.MonkeyPatch, with_server: bool
) -> None:
    import json as _json

    from rigplane.web import server as _server_module
    from rigplane.web.transport import webrtc_session as _webrtc_session_module
    from rigplane.ws import WS_OP_TEXT

    authority = _Authority()
    server = None
    if with_server:
        server = WebServer(_radio(), WebConfig(host="127.0.0.1", port=0))
        server._production_managed_tx_port = SimpleNamespace(  # noqa: SLF001
            authority=authority
        )
    captured: dict[str, Any] = {}

    class _Handler:
        def __init__(self, *_args: Any, **kwargs: Any) -> None:
            captured.update(kwargs)

        async def run(self) -> None:
            return None

    monkeypatch.setattr(_server_module, "ControlHandler", _Handler)
    monkeypatch.setattr(web_handlers, "ControlHandler", _Handler)

    # Data channels admit only keyed peers: attach with a real session key
    # when a server exists (the serverless path never reaches the parser).
    if with_server:
        assert server is not None
        grant = server._controller.acquire("pro")  # noqa: SLF001
        attach_key = grant["controller_key"]
    else:
        attach_key = None
    _attach = _json.dumps(
        {
            "type": "attach",
            "controller_key": attach_key,
            "state_delta": 2,
            "role": "primary",
        }
    ).encode()
    _closed: dict[str, Any] = {}

    class _FakeDataChannelConn:
        outbound_progress: int = 0

        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def recv(self) -> tuple[int, bytes]:
            return (WS_OP_TEXT, _attach)

        async def send_text(self, _text: str) -> None:
            return None

        async def send_binary(self, _data: bytes) -> None:
            return None

        async def close(self, code: int = 1000, reason: str = "") -> None:
            _closed["code"] = code
            _closed["reason"] = reason

        def abort(self) -> None:
            return None

        def is_alive(self) -> bool:
            return True

    monkeypatch.setattr(
        _webrtc_session_module,
        "WebRtcDataChannelConnection",
        _FakeDataChannelConn,
    )
    manager = WebRtcSessionManager(_radio(), server, "IC-9700")
    session = _Session(MagicMock())
    # Registered like negotiate() does: dispatch serves only a live session.
    manager._sessions["test-session"] = session  # noqa: SLF001
    channel = SimpleNamespace(label="control", on=MagicMock())

    manager._dispatch_channel("test-session", session, channel)  # type: ignore[arg-type]  # noqa: SLF001
    (task,) = session.tasks
    await task

    if with_server:
        assert captured.get("managed_tx_authority") is authority
    else:
        # No server: the data-channel adapter closes the channel with
        # "no server" before any handler exists (see _attach_and_serve).
        assert _closed == {"code": 1008, "reason": "no server"}
        assert captured == {}


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_webrtc_peer_loss_releases_holder_after_sibling_channel_closes(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    radio = _radio()
    authority = _Authority()
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    server._production_managed_tx_port = SimpleNamespace(authority=authority)  # noqa: SLF001
    controller = server._controller  # noqa: SLF001
    monkeypatch.setattr(controller, "_clock", virtual_clock)

    manager = WebRtcSessionManager(radio, server, radio.model)
    session_id = "test-peer"
    session = _Session(MagicMock(connectionState="connected", close=AsyncMock()))
    manager._sessions[session_id] = session  # noqa: SLF001
    holder_channel = _FakeChannel("api")
    sibling_channel = _FakeChannel("api")
    try:
        key = controller.acquire("pro")["controller_key"]
        assert isinstance(key, str)
        owner = controller.credential(key).tx_owner
        assert owner is not None
        attach = ClientChannelParams(controller_key=key).to_attach_frame()
        manager._dispatch_channel(session_id, session, holder_channel)  # type: ignore[arg-type]  # noqa: SLF001
        (holder_task,) = session.tasks
        holder_channel.deliver(attach)
        manager._dispatch_channel(session_id, session, sibling_channel)  # type: ignore[arg-type]  # noqa: SLF001
        (sibling_task,) = session.tasks - {holder_task}
        sibling_channel.deliver(attach)
        await virtual_clock.elapse(0)
        assert len(controller._sessions[owner].channels) == 2  # noqa: SLF001
        await authority.submit_ptt(True, owner)

        sibling_channel.close()
        await sibling_task
        assert holder_channel.readyState == "open"
        assert authority.intent == f"ptt:{owner}"
        assert authority.disconnect_calls == []

        manager._fence_peer(session_id)  # noqa: SLF001
        await controller.settle()
        assert authority.intent == "rx"
        assert authority.disconnect_calls == [owner]
        assert holder_channel.readyState == "closed"
        radio.set_ptt.assert_not_awaited()
    finally:
        controller.revoke()
        await manager.close_all()
        await controller.settle()


def test_managed_web_ptt_cannot_reach_legacy_control_producers() -> None:
    enqueue_source = inspect.getsource(ControlHandler._enqueue_command)

    assert enqueue_source.index("_MANAGED_PTT_COMMANDS") < enqueue_source.index(
        "_command_service.execute"
    )


def test_state_projection_keeps_authority_separate_from_observed_rf() -> None:
    source = inspect.getsource(WebServer._managed_tx_document)

    assert "authority.snapshot" in source
    assert "project_observed_ptt" in source
    assert "observed_ptt" not in inspect.getsource(ControlHandler._enqueue_command)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "expected_wire"),
    (
        ({"command": 0x1C, "sub": 0x00, "data": "01"}, None),
        ({"command": 0x1C, "sub": 0x00, "data": "00"}, None),
        ({"command": 0x1C, "sub": 0x01, "data": "01"}, None),
        ({"command": 0x29, "sub": 0x00, "data": "1C0001"}, None),
        ({"command": 0x28, "sub": 0x00, "data": "01"}, None),
        ({"command": 0x28, "sub": 0x00, "data": "00"}, None),
        ({"command": 0x29, "sub": 0x00, "data": "280001"}, None),
        ({"command": 0x03, "data": "FDFEFE94E01C0001"}, None),
        (
            {"command": 0x05, "data": "0000101400"},
            (0x05, None, bytes.fromhex("0000101400")),
        ),
        ({"command": 0x03}, (0x03, None, b"")),
    ),
    ids=(
        "ptt-on",
        "ptt-off",
        "tuner-engage",
        "cmd29-wrapped-ptt-on",
        "voice-memory-tx",
        "voice-memory-stop",
        "cmd29-wrapped-voice-memory-tx",
        "smuggled-frame-in-data",
        "set-frequency-passes",
        "read-passes",
    ),
)
async def test_managed_ws_send_civ_tx_family_refused_by_payload(
    params: dict[str, Any], expected_wire: tuple[int, int | None, bytes] | None
) -> None:
    """Managed WebSocket send_civ refuses TX-family raw frames before enqueue.

    The verdict is computed on the exact frame the seat would queue, so a
    cmd29 wrapper and a frame smuggled inside the data field past an FD
    delimiter are refused exactly as their wire form is. The WebSocket
    error envelope carries no reason code (see
    ``ControlHandler._send_command_failure``), so the refusal pins ok
    False here while the HTTP surface answers 403 managed_tx_refused for
    the same family. Passing rows prove non-TX frames still flow
    unchanged: the queued SendCiv reaches the radio's send_civ through a
    managed poller with the same command, sub and data.
    """
    authority = _Authority()
    queue = CommandQueue()
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    handler, _, radio = _handler(authority, ws=ws, queue=queue)
    radio.send_civ = AsyncMock()
    await handler._dispatch_command("cmd-1", "send_civ", params)
    response = decode_json(ws.send_text.await_args.args[0])
    assert response["id"] == "cmd-1"
    entries = queue.drain_entries()
    if expected_wire is None:
        assert response["ok"] is False
        assert response["error"] == "command_failed"
        assert "under managed TX authority" in response["message"]
        assert entries == []
        assert authority.calls == []
        radio.send_civ.assert_not_awaited()
        return
    assert response["ok"] is True
    assert authority.calls == []
    (command, sub, data) = expected_wire
    [entry] = entries
    store = StateStore()
    store.begin_provider_generation()
    poller = RadioPoller(
        radio, CommandQueue(), state_store=store, managed_tx_authority=authority
    )
    await poller._execute(entry.command)  # noqa: SLF001
    radio.send_civ.assert_awaited_once_with(
        command, sub=sub, data=data, wait_response=False
    )


@pytest.mark.asyncio
async def test_managed_send_civ_refusal_survives_production_shared_executor_route() -> (
    None
):
    """The managed send_civ refusal propagates with its reason code through
    the production route: the WebServer's shared CommandService executor
    back into a handler built by WebServer._control_handler_for — not the
    handler-local executor the WebSocket rows above drive. Nothing reaches
    the radio or the command queue on either leg."""
    authority = _Authority()
    radio = _radio()
    radio.send_civ = AsyncMock()
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    server._production_managed_tx_port = SimpleNamespace(authority=authority)  # noqa: SLF001
    handler = server._control_handler_for()  # noqa: SLF001

    assert handler._command_service is server.command_service  # noqa: SLF001

    with pytest.raises(TxInterlockRefusal) as excinfo:
        await handler._enqueue_command(
            "send_civ",
            {"command": 0x1C, "sub": 0x00, "data": "01"},
        )
    assert excinfo.value.reason_code == "managed_tx_refused"
    assert not server.command_queue.drain()
    radio.send_civ.assert_not_awaited()
