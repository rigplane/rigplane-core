from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from rigplane.core.command_dispatch import CommandUnsupportedError
from rigplane.core.exceptions import CommandRejectedError
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import FreshnessClock, StateStore
from rigplane.profiles import resolve_radio_profile
from rigplane.runtime.controller_authority import ControllerAuthority
from rigplane.runtime.managed_tx_state import ManagedTxOutcome
from rigplane.runtime.tx_interlock import TxInterlockRefusal
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web import handlers as web_handlers
from rigplane.web.channel_attach import ClientChannelParams
from rigplane.web.handlers.control import ControlHandler
from rigplane.web.protocol import decode_json
from rigplane.web.radio_poller import CommandQueue, RadioPoller
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.transport.webrtc_session import WebRtcSessionManager, _Session
from rigplane.ws import WS_OP_TEXT
from test_managed_tx_http_route import _Writer, _reader
from test_webrtc_split_channel import _FakeChannel


@dataclass
class _Submission:
    outcome: ManagedTxOutcome

    async def wait_settlement(self) -> None:
        raise AssertionError("Web PTT admission waited for provider settlement")


class _Authority:
    def __init__(self) -> None:
        self.calls: list[tuple[bool, str]] = []
        self.next_outcome = ManagedTxOutcome.ACCEPTED
        self.force_off_calls = 0
        self.disconnect_calls: list[str] = []
        self.intent: str = "rx"
        self.tot_deadline = 120.0
        self.disconnect_started = asyncio.Event()
        self.disconnect_gate: asyncio.Event | None = None

    def start_ptt_submission(
        self,
        on: bool,
        owner: str,
        *,
        ready: asyncio.Future[None],
        expires_at_monotonic: float,
    ) -> asyncio.Task[_Submission]:
        self.calls.append((on, owner))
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

    def cancel_pending_ptt(self, owner: str) -> None:
        pass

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
        managed_tx_authority=authority,
    )
    return handler, server, radio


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
async def test_cancelled_handler_finishes_cleanup_and_retains_disconnect_release(
    monkeypatch: pytest.MonkeyPatch,
    during_drain: bool,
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
            await await_until(
                sender_cancelled.is_set, timeout=1.0, description="FIFO drain started"
            )
        task.cancel()
        await await_until(task.done, timeout=1.0, description="handler cancelled once")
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
        assert server.retained
        release_task = next(iter(server.retained))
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
async def test_receive_reset_propagates_after_running_command_finishes(
    monkeypatch: pytest.MonkeyPatch,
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
        await await_until(
            lambda: sender_cancelled.is_set() and authority.disconnect_started.is_set(),
            timeout=1.0,
            description="receive reset closed ingress during the command",
        )
        finish_command.set()
        await await_until(
            task.done, timeout=1.0, description="receive reset propagated"
        )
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
        await await_until(
            lambda: bool(handler._cmd_flush_tasks),  # noqa: SLF001
            timeout=1.0,
            description="second frame coalesced",
        )
        await virtual_clock.elapse(handler._CMD_MIN_INTERVAL)  # noqa: SLF001
        await await_until(flush_started.is_set, timeout=1.0, description="flush")
        radio._controller_authority = controller  # noqa: SLF001
        close_socket.set()
        await await_until(
            lambda: controller.disconnect_control.called,
            timeout=1.0,
            description="controller disconnected during the flush",
        )
        assert not task.done()
        finish_flush.set()
        await await_until(task.done, timeout=1.0, description="handler finished")
        await task
        controller.disconnect_control.assert_called_once_with("websocket-test")
    finally:
        close_socket.set()
        finish_flush.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_eof_disconnects_controller_after_commands_already_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
        await await_until(sender_cancelled.is_set, timeout=1.0, description="EOF read")
        assert order == []
        finish.set()
        await await_until(task.done, timeout=1.0, description="handler finished")
        await task
        assert order == ["set_split_freq", "set_split_mode", "lease-end"]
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
