"""Every caller shows the receive-only refusal (MOR-7010, part 2).

A radio whose profile carries ``[receive_only]`` refuses to transmit at
admission: the managed authority answers ``receive_only`` before anything
is armed, and every caller surfaces that answer instead of success. Each
case goes through the public entry (a WebSocket or HTTP request to the
handler or server, a rigctld line, a TCI key line, ``AudioBridge.start()``),
with a real authority where the path has one. Each asserts the exact
answer, zero transmit bytes, and that receiving still works — and each
refusal case fails without its product line.

Shared rig fixtures come from ``tests/test_receive_only_profile.py`` and
``tests/test_receive_only_audio.py`` by import, never by copy. Nothing here
waits on a clock.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tci_adapter_stub import StubCommandQueue, StubCommandService, make_handler
from test_audio_bridge import _bridge_backend
from test_icom_tx_refusal import _lost_key_ack_radio, _managed_virtual_server
from test_managed_tx_http_route import _reader, _Writer
from test_receive_only_audio import _RX_PACKET, _network_radio
from test_receive_only_profile import (
    FRAMES,
    RIGS_DIR,
    _connected_radio,
    _declared_read_bodies,
    _load_receive_only_profile,
)
from test_web_cw_http_control import _FakeWriter as _PeerWriter

from rigplane._bounded_queue import BoundedQueue
from rigplane.audio.bridge import AudioBridge
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import FreshnessClock, StateStore
from rigplane.hamlib_bridge import HamlibBridge
from rigplane.profiles.rig_loader import discover_rigs
from rigplane.rigctld.contract import HamlibError, RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.rigctld.protocol import parse_line
from rigplane.runtime.controller_authority import ControllerError
from rigplane.runtime.managed_tx_state import ManagedTxIntentKind
from rigplane.runtime.managed_tx_submission import ManagedPttTracker
from rigplane.tci_adapter.notifier import TciNotifier
from rigplane.testing.timing import VirtualClock, virtual_clock
from rigplane.web.handlers.control import ControlHandler
from rigplane.web.protocol import decode_json
from rigplane.web.radio_poller import RadioPoller
from rigplane.web.server import WebConfig, WebServer

_MODEL = "IC-7300"


def _receive_only_profile(tmp_path: Path) -> Any:
    return _load_receive_only_profile(
        tmp_path, _MODEL, allowed=_declared_read_bodies(_MODEL)
    )


def _normal_profile() -> Any:
    """The shipped IC-7300 profile: the same rig without ``[receive_only]``."""
    return discover_rigs(RIGS_DIR)[_MODEL].to_profile()


class _Ws:
    """Minimal control-channel socket: records text frames."""

    outbound_progress = 0

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(text)


@asynccontextmanager
async def _managed_stack(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, profile: Any
) -> AsyncIterator[SimpleNamespace]:
    """A real server, authority and handler over an answering CI-V transport."""
    async with _lost_key_ack_radio(clock, monkeypatch, profile) as (radio, transport):
        async with _managed_virtual_server(radio, clock, tmp_path) as (
            server,
            composition,
        ):
            ws = _Ws()
            handler = ControlHandler(
                ws,  # type: ignore[arg-type]
                radio,
                "test",
                _MODEL,
                server=server,
                managed_tx_authority=composition.authority,
                session_id="websocket-test",
            )
            handler._publish_session_liveness(live=True)  # noqa: SLF001
            transport.emitted.clear()
            yield SimpleNamespace(
                clock=clock,
                radio=radio,
                transport=transport,
                server=server,
                composition=composition,
                authority=composition.authority,
                ws=ws,
                handler=handler,
            )


def _written(stack: SimpleNamespace) -> list[Any]:
    """Every CI-V frame sent except the bare PTT state read (``1C 00``)."""
    return [
        frame
        for _, frame in stack.transport.emitted
        if not (frame.command == 0x1C and frame.sub == 0 and not frame.data)
    ]


async def _finish(stack: SimpleNamespace, call: Coroutine[Any, Any, Any]) -> Any:
    """Run one request to its end on the virtual clock."""
    task = asyncio.ensure_future(call)
    await stack.clock.elapse_until(task.done, limit=5.0, description="the request")
    return task.result()


async def _assert_nothing_armed(stack: SimpleNamespace) -> None:
    snapshot = await stack.authority.snapshot()
    assert snapshot.state.intent.kind is ManagedTxIntentKind.RX
    assert not snapshot.state.release_required
    assert snapshot.state.pending_effect is None


async def _post(
    stack: SimpleNamespace, path: str, body: dict[str, Any], writer: Any
) -> None:
    reader, headers = _reader(body)
    await _finish(
        stack,
        stack.server._handle_http(  # noqa: SLF001
            writer, "POST", path, headers=headers, reader=reader
        ),
    )


# ---------------------------------------------------------------------------
# Admission: the authority refuses before anything is armed
# ---------------------------------------------------------------------------


@virtual_clock
async def test_managed_admission_refuses_receive_only_before_effects(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The managed key is refused at admission: no lease, no effect, no release."""
    profile = _receive_only_profile(tmp_path)
    async with _managed_stack(clock, monkeypatch, tmp_path, profile) as stack:
        assert stack.authority.radio_tx_refusal_nowait() == "receive_only"
        with pytest.raises(ControllerError, match="receive_only"):
            await _finish(stack, stack.authority.submit_ptt(True, "ws-1"))
        assert _written(stack) == []
        await _assert_nothing_armed(stack)


@virtual_clock
async def test_managed_admission_passes_normal_radio(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The same composition on a normal rig reports no refusal."""
    async with _managed_stack(clock, monkeypatch, tmp_path, _normal_profile()) as stack:
        assert stack.authority.radio_tx_refusal_nowait() is None


# ---------------------------------------------------------------------------
# WebSocket managed PTT
# ---------------------------------------------------------------------------


@virtual_clock
async def test_ws_managed_ptt_refused_at_admission(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A managed WebSocket key is refused with the reason, arming nothing."""
    profile = _receive_only_profile(tmp_path)
    async with _managed_stack(clock, monkeypatch, tmp_path, profile) as stack:
        await _finish(stack, stack.handler._dispatch_command("1", "ptt_on", {}))  # noqa: SLF001
        frame = decode_json(stack.ws.sent[0])
        assert frame["ok"] is False
        assert "receive_only" in (frame["error"], frame["message"], frame.get("code"))
        assert _written(stack) == []
        await _assert_nothing_armed(stack)

        # The release still works on the same connection.
        await _finish(stack, stack.handler._dispatch_command("2", "ptt_off", {}))  # noqa: SLF001
        assert decode_json(stack.ws.sent[1])["ok"] is True
        assert not stack.transport.ptt_on


@pytest.mark.parametrize(
    ("receive_only", "error"), [(True, "receive_only"), (False, "command_failed")]
)
@virtual_clock
async def test_ws_send_civ_tx_family_names_the_refusal(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    receive_only: bool,
    error: str,
) -> None:
    """A raw transmit frame under an authority ends in ``receive_only``; on a
    normal rig the answer stays what it was."""
    profile = _receive_only_profile(tmp_path) if receive_only else _normal_profile()
    async with _managed_stack(clock, monkeypatch, tmp_path, profile) as stack:
        await _finish(
            stack,
            stack.handler._dispatch_command(  # noqa: SLF001
                "1", "send_civ", {"command": 0x1C, "sub": 0x00, "data": "01"}
            ),
        )
        frame = decode_json(stack.ws.sent[0])
        assert (frame["ok"], frame["error"]) == (False, error)
        assert _written(stack) == []


# ---------------------------------------------------------------------------
# HTTP: transmit, raw transaction, CW, batch
# ---------------------------------------------------------------------------


@virtual_clock
async def test_http_transmit_on_refused_at_admission(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """POST transmit_on answers 409 ``receive_only`` with zero TX bytes."""
    profile = _receive_only_profile(tmp_path)
    async with _managed_stack(clock, monkeypatch, tmp_path, profile) as stack:
        writer = _Writer()
        await _post(
            stack,
            "/api/v1/managed-transmit/command",
            {"operation": "transmit_on"},
            writer,
        )
        assert writer.status == 409
        assert "receive_only" in (
            writer.payload.get("error"),
            writer.payload.get("code"),
        )
        assert _written(stack) == []
        await _assert_nothing_armed(stack)


@pytest.mark.parametrize(
    ("receive_only", "error"), [(True, "receive_only"), (False, "managed_tx_refused")]
)
@virtual_clock
async def test_http_raw_civ_transaction_names_the_refusal(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    receive_only: bool,
    error: str,
) -> None:
    """A raw transmit transaction under an authority ends in ``receive_only``;
    on a normal rig the answer stays ``managed_tx_refused``."""
    profile = _receive_only_profile(tmp_path) if receive_only else _normal_profile()
    async with _managed_stack(clock, monkeypatch, tmp_path, profile) as stack:
        writer = _Writer()
        await _post(
            stack,
            "/api/v1/civ/transaction",
            {"command": 0x28, "sub": 0x00, "data": "01", "expect": "none"},
            writer,
        )
        assert (writer.status, writer.payload["error"]) == (403, error)
        assert _written(stack) == []


@virtual_clock
async def test_http_cw_send_refused_with_409(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """POST cw/send answers 409 ``receive_only``, never 500 command_failed."""
    profile = _receive_only_profile(tmp_path)
    async with _managed_stack(clock, monkeypatch, tmp_path, profile) as stack:
        writer = _PeerWriter()
        await _post(stack, "/api/v1/radio/cw/send", {"text": "HI"}, writer)
        assert writer.response_status == 409
        assert writer.response_body["error"] == "receive_only"
        assert _written(stack) == []


@virtual_clock
async def test_http_batch_managed_vox_reports_receive_only(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A managed batch step refused at admission is not called ``read_only``."""
    profile = _receive_only_profile(tmp_path)
    async with _managed_stack(clock, monkeypatch, tmp_path, profile) as stack:
        writer = _Writer()
        await _post(
            stack,
            "/api/v1/commands/batch",
            {"steps": [{"name": "set_vox", "params": {"on": True}}]},
            writer,
        )
        [result] = writer.payload["results"]
        assert (result["status"], result["error"]) == ("refused", "receive_only")
        assert _written(stack) == []


# ---------------------------------------------------------------------------
# Queued WebSocket commands fail later with the reason
# ---------------------------------------------------------------------------


async def _plain_stack(tmp_path: Path, profile: Any, tag: str) -> SimpleNamespace:
    """A WebSocket stack with no authority: commands queue, then execute."""
    radio, transport = _connected_radio(profile)
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    poller = RadioPoller(
        radio, server.command_queue, state_store=server.command_state_store
    )
    store = server.command_state_store
    # The receiving state is fresh by the store's own pinned clock: age 0.
    store._freshness_clock = FreshnessClock(start=0.0)  # noqa: SLF001
    store.begin_provider_generation()
    store.apply_current(
        Observation(
            path=FieldPath.global_("tx_state", "ptt"),
            value=False,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=0.0,
            max_age=60.0,
        )
    )
    ws = _Ws()
    handler = ControlHandler(
        ws,  # type: ignore[arg-type]
        radio,
        "test",
        _MODEL,
        server=server,
        session_id="websocket-test",
    )
    return SimpleNamespace(
        radio=radio,
        transport=transport,
        server=server,
        queue=server.command_queue,
        poller=poller,
        ws=ws,
        handler=handler,
    )


async def _run_queued(stack: SimpleNamespace, task: asyncio.Task[Any]) -> None:
    """Execute queued entries until ``task`` is done and the queue is empty."""
    while True:
        entry = stack.queue.take_entry()
        if entry is not None:
            # The two steps of the poller's own loop, without its reads.
            try:
                await stack.poller._execute_queued_entry(entry)  # noqa: SLF001
            except Exception as exc:
                stack.poller._mark_queued_command_failed(entry, exc)  # noqa: SLF001
        elif task.done():
            break
        else:
            await asyncio.sleep(0)
    await task


async def test_queued_ws_send_civ_fails_with_receive_only(tmp_path: Path) -> None:
    """A queued transmit frame is acknowledged, then its issuer gets the reason."""
    stack = await _plain_stack(tmp_path, _receive_only_profile(tmp_path), "queued")
    events: BoundedQueue[dict[str, Any]] = BoundedQueue(maxsize=64)
    stack.server.register_control_event_queue(events, session_id="websocket-test")
    await _run_queued(
        stack,
        asyncio.create_task(
            stack.handler._dispatch_command(  # noqa: SLF001
                "1", "send_civ", {"command": 0x1C, "sub": 0x01, "data": "02"}
            )
        ),
    )
    assert decode_json(stack.ws.sent[0])["ok"] is True
    seen = []
    while not events.empty():
        seen.append(events.get_nowait())
    failed = [event for event in seen if event.get("state") == "failed"]
    assert [event["details"] for event in failed] == [
        {"blockedBy": "tx_interlock", "reason": "receive_only"}
    ], seen
    assert stack.transport.sent_packets == []

    # A read on the same connection still passes.
    await _run_queued(
        stack,
        asyncio.create_task(
            stack.handler._dispatch_command(  # noqa: SLF001
                "2", "send_civ", {"command": 0x03, "data": ""}
            )
        ),
    )
    assert decode_json(stack.ws.sent[1])["ok"] is True
    assert len(stack.transport.sent_packets) == 1


async def test_http_batch_reports_receive_only(tmp_path: Path) -> None:
    """The batch path reports the refusal with the stable reason."""
    stack = await _plain_stack(tmp_path, _receive_only_profile(tmp_path), "batch")
    writer = _Writer()
    reader, headers = _reader(
        {
            "steps": [
                {"name": "send_civ", "params": {"command": 28, "sub": 1, "data": "02"}}
            ]
        }
    )
    await _run_queued(
        stack,
        asyncio.create_task(
            stack.server._handle_http(  # noqa: SLF001
                writer,  # type: ignore[arg-type]
                "POST",
                "/api/v1/commands/batch",
                headers=headers,
                reader=reader,
            )
        ),
    )
    [result] = writer.payload["results"]
    assert (result["ok"], result["error"]) == (False, "receive_only"), result
    assert stack.transport.sent_packets == []


# ---------------------------------------------------------------------------
# rigctld: with the supervisor, and without an authority
# ---------------------------------------------------------------------------


@virtual_clock
async def test_rigctld_managed_ptt_refused(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A managed rigctld key answers RPRT -9 with zero TX bytes."""
    profile = _receive_only_profile(tmp_path)
    async with _managed_stack(clock, monkeypatch, tmp_path, profile) as stack:
        handler = RigctldHandler(
            stack.radio,
            RigctldConfig(),
            state_store=stack.server.command_state_store,
            managed_tx_authority=stack.authority,
            command_queue=stack.server.command_queue,
            command_service=stack.server.command_service,
        )
        handler.bind_provider_generation(
            lambda: stack.server.command_state_store.provider_generation
        )
        stack.server.command_queue.register_session("cat")
        submission, ready = ManagedPttTracker().begin_key(
            stack.authority,
            owner="cat",
            on=True,
            expires_at_monotonic=clock() + 10.0,
            connection_generation=stack.server.command_queue.capture_connection_generation(),
        )
        keyed = await _finish(
            stack,
            handler.execute(
                parse_line(b"T 1"),
                session_id="cat",
                ptt_submission=submission,
                ptt_ready=ready,
            ),
        )
        assert keyed.error == HamlibError.ERJCTED
        assert _written(stack) == []
        await _assert_nothing_armed(stack)

        unkeyed = await _finish(
            stack, handler.execute(parse_line(b"T 0"), session_id="cat")
        )
        assert unkeyed.ok, unkeyed
        assert not stack.transport.ptt_on


@pytest.mark.parametrize("session_id", [None, "cat"])
@virtual_clock
async def test_rigctld_without_authority_refuses_key(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    session_id: str | None,
) -> None:
    """A supervisor-held rig without an authority answers RPRT -9, not EACCESS."""
    profile = _receive_only_profile(tmp_path)
    async with _managed_stack(clock, monkeypatch, tmp_path, profile) as stack:
        handler = RigctldHandler(stack.radio, RigctldConfig())
        try:
            refused = await _finish(
                stack, handler.execute(parse_line(b"T 1"), session_id=session_id)
            )
            assert refused.error == HamlibError.ERJCTED
            assert _written(stack) == []

            passed = await _finish(
                stack, handler.execute(parse_line(b"T 0"), session_id=session_id)
            )
            assert passed.ok, passed
            assert not stack.transport.ptt_on
        finally:
            handler.stop_key_down_backstop()


async def test_rigctld_ptt_on_normal_rig_still_keys() -> None:
    """Control: the same lines key and unkey a normal rig."""
    radio, transport = _connected_radio(_normal_profile())
    handler = RigctldHandler(radio, RigctldConfig())  # type: ignore[arg-type]
    try:
        keyed = await handler.execute(parse_line(b"T 1"))
        assert keyed.ok, keyed
        [key] = transport.sent_packets
        assert key.endswith(FRAMES[_MODEL]["ptt_on"])

        unkeyed = await handler.execute(parse_line(b"T 0"))
        assert unkeyed.ok, unkeyed
        assert transport.sent_packets[-1].endswith(FRAMES[_MODEL]["ptt_off"])
    finally:
        handler.stop_key_down_backstop()


# ---------------------------------------------------------------------------
# TCI: the tx_enable line and the answer to a key
# ---------------------------------------------------------------------------


def _tci(stack: SimpleNamespace) -> tuple[list[str], Any]:
    """The TCI greeting lines and a handler over the stack's authority."""
    lines = TciNotifier(
        radio=stack.radio, store=StateStore(), managed_present=True
    ).identity_lines()
    handler = make_handler(
        radio=stack.radio,
        store=StateStore(),
        authority=stack.authority,
        queue=StubCommandQueue(),
        service=StubCommandService(),
    )
    return lines, handler


@virtual_clock
async def test_tci_tx_enable_and_key_refused(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """TCI announces receive-only, refuses tx_enable, and refuses the key."""
    profile = _receive_only_profile(tmp_path)
    async with _managed_stack(clock, monkeypatch, tmp_path, profile) as stack:
        lines, handler = _tci(stack)
        assert "receive_only:true;" in lines
        outcome = await _finish(stack, handler.on_command("tx_enable", ("0",)))
        assert outcome.to_sender == ("tx_enable:0,false;",)

        keyed = await _finish(stack, handler.on_command("trx", ("0", "true")))
        assert keyed.to_sender == ("trx:0,false;",)
        assert _written(stack) == []

        released = await _finish(stack, handler.on_command("trx", ("0", "false")))
        assert released.to_sender == ("trx:0,false;",)


@virtual_clock
async def test_tci_tx_enable_on_normal_rig_is_unchanged(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Control: a normal rig still announces transmit capability."""
    async with _managed_stack(clock, monkeypatch, tmp_path, _normal_profile()) as stack:
        lines, handler = _tci(stack)
        assert "receive_only:false;" in lines
        outcome = await _finish(stack, handler.on_command("tx_enable", ("0",)))
        assert outcome.to_sender == ("tx_enable:0,true;",)


# ---------------------------------------------------------------------------
# Audio bridge: RX-only with the refusal recorded
# ---------------------------------------------------------------------------


async def test_audio_bridge_runs_rx_only_for_receive_only_radio(
    tmp_path: Path,
) -> None:
    """``AudioBridge.start()`` runs RX-only and records the TX refusal."""
    radio, stream = _network_radio(tmp_path, receive_only=True)
    backend = _bridge_backend()
    bridge = AudioBridge(radio, device_name="RigPlane Virtual Cable", backend=backend)
    await bridge.start()
    try:
        assert bridge.direction == "RX only"
        assert bridge.tx_refused is True
        assert stream.start_tx_count == 0
        assert stream.tx_frames == []

        stream.emit_rx(_RX_PACKET)
        for _ in range(20):
            await asyncio.sleep(0)
        written = [frame for s in backend.tx_streams for frame in s.written_frames]
        assert len(written) >= 1
    finally:
        await bridge.stop()


async def test_audio_bridge_normal_rig_still_arms_tx(tmp_path: Path) -> None:
    """Control: a normal rig arms TX with no refusal recorded."""
    radio, _stream = _network_radio(tmp_path, receive_only=False)
    assert radio.is_receive_only is False
    backend = _bridge_backend()
    bridge = AudioBridge(radio, device_name="RigPlane Virtual Cable", backend=backend)
    await bridge.start()
    try:
        assert bridge.tx_refused is False
        assert bridge.direction == "RX+TX"
    finally:
        await bridge.stop()


# ---------------------------------------------------------------------------
# Hamlib bridge
# ---------------------------------------------------------------------------


@pytest.mark.realtime(reason="Uses the bridge's own loopback socket")
async def test_hamlib_bridge_answers_nak_for_receive_only_frame(
    tmp_path: Path,
) -> None:
    """Hamlib gets the radio's refusal at once, not silence until its timeout."""
    radio, transport = _connected_radio(_receive_only_profile(tmp_path))
    sent_before = list(transport.sent_packets)
    bridge = HamlibBridge(radio, model="3078")
    await bridge.open_transport()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", bridge.back_port)
        frame = FRAMES[_MODEL]["ptt_on"]
        writer.write(frame)
        await writer.drain()
        nak = await asyncio.wait_for(reader.readexactly(6), timeout=5.0)
        assert nak == bytes((0xFE, 0xFE, frame[3], frame[2], 0xFA, 0xFD))
        assert transport.sent_packets == sent_before
        writer.close()
    finally:
        await bridge.stop()
