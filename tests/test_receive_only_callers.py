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
import contextlib
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tci_adapter_stub import StubCommandQueue, StubCommandService, make_handler
from test_audio_bridge import _bridge_backend
from test_managed_tx_http_route import _Writer, _reader
from test_managed_tx_production_fake_wire import _drain_managed_positive_queue
from test_receive_only_audio import _RX_PACKET, _network_radio
from test_receive_only_profile import (
    FRAMES,
    RIGS_DIR,
    _connected_radio,
    _declared_read_bodies,
    _load_receive_only_profile,
)
from test_radio import MockTransport
from test_web_cw_http_control import _FakeWriter as _PeerWriter

from rigplane._bounded_queue import BoundedQueue
from rigplane.audio.bridge import AudioBridge
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.hamlib_bridge import HamlibBridge
from rigplane.profiles.rig_loader import discover_rigs
from rigplane.rigctld.contract import HamlibError, RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.rigctld.protocol import parse_line
from rigplane.runtime.controller_authority import ControllerError
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.runtime.managed_tx_state import ManagedTxIntentKind
from rigplane.runtime.managed_tx_submission import ManagedPttTracker
from rigplane.runtime.radio import CoreRadio
from rigplane.tci_adapter.notifier import TciNotifier
from rigplane.web.handlers.control import ControlHandler
from rigplane.web.protocol import decode_json
from rigplane.web.radio_poller import RadioPoller
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import attach_managed_tx_composition

_MODEL = "IC-7300"


def _receive_only_profile(tmp_path: Path) -> Any:
    return _load_receive_only_profile(
        tmp_path, _MODEL, allowed=_declared_read_bodies(_MODEL)
    )


def _normal_profile() -> Any:
    """The shipped IC-7300 profile: the same rig without ``[receive_only]``."""
    return discover_rigs(RIGS_DIR)[_MODEL].to_profile()


def _managed_radio(
    tmp_path: Path, profile: Any, tag: str
) -> tuple[CoreRadio, MockTransport, ManagedTxComposition]:
    """A connected ``CoreRadio`` with the managed composition installed."""
    radio = CoreRadio("127.0.0.1", profile=profile)
    radio._civ_min_interval = 0  # noqa: SLF001 — no pacing sleeps in tests
    transport = MockTransport()
    radio._civ_transport = transport  # type: ignore[assignment]
    from rigplane_testkit.leaked_radio_guard import fake_connected

    composition = ManagedTxComposition(
        radio, config_path=tmp_path / f"managed-tx-{tag}.json"
    )
    install_managed_tx_composition(radio, composition)
    fake_connected(radio)
    return radio, transport, composition


def _beyond_ptt_read(transport: MockTransport) -> list[bytes]:
    """Everything sent except the PTT state read the authority starts with."""
    ptt_read = FRAMES[_MODEL]["ptt_on"][:6] + b"\xfd"
    return [packet for packet in transport.sent_packets if packet != ptt_read]


async def _shutdown(composition: ManagedTxComposition) -> None:
    await composition.shutdown(asyncio.Event())


# ---------------------------------------------------------------------------
# Admission: the authority refuses before anything is armed
# ---------------------------------------------------------------------------


async def test_managed_admission_refuses_receive_only_before_effects(
    tmp_path: Path,
) -> None:
    """The managed key is refused at admission: no lease, no effect, no release."""
    radio, transport, composition = _managed_radio(
        tmp_path, _receive_only_profile(tmp_path), "admission"
    )
    try:
        authority = composition.authority
        assert authority.radio_tx_refusal_nowait() == "receive_only"
        with pytest.raises(ControllerError, match="receive_only"):
            await authority.submit_ptt(True, "ws-1")
        assert _beyond_ptt_read(transport) == []
        snapshot = await authority.snapshot()
        assert snapshot.state.intent.kind is ManagedTxIntentKind.RX
        assert not snapshot.state.release_required
        assert snapshot.state.pending_effect is None
    finally:
        await _shutdown(composition)


async def test_managed_admission_passes_normal_radio(tmp_path: Path) -> None:
    """The same composition on a normal rig reports no refusal."""
    _radio, _transport, composition = _managed_radio(
        tmp_path, _normal_profile(), "admission-normal"
    )
    try:
        assert composition.authority.radio_tx_refusal_nowait() is None
    finally:
        await _shutdown(composition)


# ---------------------------------------------------------------------------
# WebSocket managed PTT
# ---------------------------------------------------------------------------


class _Ws:
    """Minimal control-channel socket: records text frames."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(text)


async def _ws_stack(tmp_path: Path, profile: Any, tag: str) -> SimpleNamespace:
    """A live WebSocket stack: real server, poller, handler and authority."""
    radio, transport, composition = _managed_radio(tmp_path, profile, tag)
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    poller = RadioPoller(
        radio,
        server.command_queue,
        state_store=server.command_state_store,
        managed_tx_authority=composition.authority,
    )
    await composition.transport_ready(radio)
    await composition.bind_state_store(server.command_state_store)
    attach_managed_tx_composition(server, composition)
    enqueued = asyncio.Event()
    put_ordered = server.command_queue.put_ordered

    def notify_put(*args: Any, **kwargs: Any) -> Any:
        entry = put_ordered(*args, **kwargs)
        enqueued.set()
        return entry

    server.command_queue.put_ordered = notify_put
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
    return SimpleNamespace(
        radio=radio,
        transport=transport,
        composition=composition,
        server=server,
        queue=server.command_queue,
        poller=poller,
        ws=ws,
        handler=handler,
        enqueued=enqueued,
    )


async def _drain_one(stack: SimpleNamespace) -> None:
    entry = stack.queue.take_entry()
    assert entry is not None
    with contextlib.suppress(Exception):
        await stack.poller._execute_queued_entry(entry)  # noqa: SLF001


async def test_ws_managed_ptt_refused_at_admission(tmp_path: Path) -> None:
    """A managed WebSocket key is refused with the reason, arming nothing."""
    stack = await _ws_stack(tmp_path, _receive_only_profile(tmp_path), "ws")
    try:
        task = asyncio.create_task(
            stack.handler._dispatch_command("1", "ptt_on", {})  # noqa: SLF001
        )
        await asyncio.wait_for(stack.enqueued.wait(), 5.0)
        await _drain_one(stack)
        await asyncio.wait_for(task, 5.0)
        frame = decode_json(stack.ws.sent[0])
        assert frame["ok"] is False
        assert frame["error"] == "command_failed"
        assert frame["message"] == "receive_only"
        assert frame["code"] == "other"
        assert _beyond_ptt_read(stack.transport) == []

        # The release still works on the same connection.
        await stack.handler._dispatch_command("2", "ptt_off", {})  # noqa: SLF001
        assert decode_json(stack.ws.sent[1])["ok"] is True
        assert FRAMES[_MODEL]["ptt_on"] not in stack.transport.sent_packets
    finally:
        await _shutdown(stack.composition)


async def test_ws_send_civ_tx_family_reports_receive_only(tmp_path: Path) -> None:
    """A raw transmit frame under an authority ends in ``receive_only``."""
    stack = await _ws_stack(tmp_path, _receive_only_profile(tmp_path), "ws-civ")
    try:
        await stack.handler._dispatch_command(  # noqa: SLF001
            "1", "send_civ", {"command": 0x1C, "sub": 0x00, "data": "01"}
        )
        frame = decode_json(stack.ws.sent[0])
        assert frame["ok"] is False
        assert frame["error"] == "receive_only"
        assert _beyond_ptt_read(stack.transport) == []
    finally:
        await _shutdown(stack.composition)


async def test_ws_send_civ_tx_family_keeps_old_answer_on_normal_rig(
    tmp_path: Path,
) -> None:
    """Every other interlock refusal keeps its answer (``command_failed``)."""
    stack = await _ws_stack(tmp_path, _normal_profile(), "ws-civ-normal")
    try:
        await stack.handler._dispatch_command(  # noqa: SLF001
            "1", "send_civ", {"command": 0x1C, "sub": 0x00, "data": "01"}
        )
        frame = decode_json(stack.ws.sent[0])
        assert frame["ok"] is False
        assert frame["error"] == "command_failed"
    finally:
        await _shutdown(stack.composition)


# ---------------------------------------------------------------------------
# HTTP: transmit, raw transaction, CW
# ---------------------------------------------------------------------------


async def test_http_transmit_on_refused_at_admission(tmp_path: Path) -> None:
    """POST transmit_on answers 409 ``receive_only`` with zero TX bytes."""
    stack = await _ws_stack(tmp_path, _receive_only_profile(tmp_path), "http")
    drain = asyncio.create_task(_drain_managed_positive_queue(stack.server))
    try:
        writer = _Writer()
        reader, headers = _reader({"operation": "transmit_on"})
        await stack.server._handle_http(  # noqa: SLF001
            writer,  # type: ignore[arg-type]
            "POST",
            "/api/v1/managed-transmit/command",
            headers=headers,
            reader=reader,
        )
        assert writer.status == 409
        assert writer.payload["error"] == "receive_only"
        assert _beyond_ptt_read(stack.transport) == []
        snapshot = await stack.composition.authority.snapshot()
        assert snapshot.state.intent.kind is ManagedTxIntentKind.RX
        assert not snapshot.state.release_required
    finally:
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)
        await _shutdown(stack.composition)


async def test_http_raw_civ_transaction_reports_receive_only(
    tmp_path: Path,
) -> None:
    """A raw transmit transaction under an authority ends in ``receive_only``."""
    stack = await _ws_stack(tmp_path, _receive_only_profile(tmp_path), "http-civ")
    try:
        writer = _Writer()
        reader, headers = _reader(
            {"command": 0x28, "sub": 0x00, "data": "01", "expect": "none"}
        )
        await stack.server._handle_http(  # noqa: SLF001
            writer,  # type: ignore[arg-type]
            "POST",
            "/api/v1/civ/transaction",
            headers=headers,
            reader=reader,
        )
        assert writer.status == 403
        assert writer.payload["error"] == "receive_only"
        assert _beyond_ptt_read(stack.transport) == []
    finally:
        await _shutdown(stack.composition)


async def test_http_raw_civ_transaction_keeps_old_answer_on_normal_rig(
    tmp_path: Path,
) -> None:
    """The same transaction on a normal rig keeps ``managed_tx_refused``."""
    stack = await _ws_stack(tmp_path, _normal_profile(), "http-civ-normal")
    try:
        writer = _Writer()
        reader, headers = _reader(
            {"command": 0x28, "sub": 0x00, "data": "01", "expect": "none"}
        )
        await stack.server._handle_http(  # noqa: SLF001
            writer,  # type: ignore[arg-type]
            "POST",
            "/api/v1/civ/transaction",
            headers=headers,
            reader=reader,
        )
        assert writer.status == 403
        assert writer.payload["error"] == "managed_tx_refused"
    finally:
        await _shutdown(stack.composition)


async def test_http_cw_send_refused_with_409(tmp_path: Path) -> None:
    """POST cw/send answers 409 ``receive_only``, never 500 command_failed."""
    stack = await _ws_stack(tmp_path, _receive_only_profile(tmp_path), "http-cw")
    writer = _PeerWriter()
    reader, headers = _reader({"text": "HI"})
    drain = asyncio.create_task(_drain_managed_positive_queue(stack.server))
    try:
        await stack.server._handle_http(  # noqa: SLF001
            writer,  # type: ignore[arg-type]
            "POST",
            "/api/v1/radio/cw/send",
            headers=headers,
            reader=reader,
        )
        assert writer.response_status == 409
        assert writer.response_body["error"] == "receive_only"
        assert _beyond_ptt_read(stack.transport) == []
    finally:
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)
        await _shutdown(stack.composition)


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
    store.begin_provider_generation()
    store.apply(
        Observation(
            path=FieldPath.global_("tx_state", "ptt"),
            value=False,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=time.monotonic(),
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
            with contextlib.suppress(Exception):
                await stack.poller._execute_queued_entry(entry)  # noqa: SLF001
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
    assert result["ok"] is False
    assert result["error"] == "receive_only"
    assert _beyond_ptt_read(stack.transport) == []


async def test_http_batch_managed_vox_reports_receive_only(tmp_path: Path) -> None:
    """A managed batch step refused at admission is not called ``read_only``."""
    stack = await _ws_stack(tmp_path, _receive_only_profile(tmp_path), "batch-vox")
    writer = _Writer()
    reader, headers = _reader({"steps": [{"name": "set_vox", "params": {"on": True}}]})
    drain = asyncio.create_task(_drain_managed_positive_queue(stack.server))
    try:
        await stack.server._handle_http(  # noqa: SLF001
            writer,  # type: ignore[arg-type]
            "POST",
            "/api/v1/commands/batch",
            headers=headers,
            reader=reader,
        )
        [result] = writer.payload["results"]
        assert (result["status"], result["error"]) == ("refused", "receive_only")
        assert _beyond_ptt_read(stack.transport) == []
    finally:
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)
        await _shutdown(stack.composition)


# ---------------------------------------------------------------------------
# rigctld: with the supervisor, and without an authority
# ---------------------------------------------------------------------------


async def test_rigctld_managed_ptt_refused(tmp_path: Path) -> None:
    """A managed rigctld key answers RPRT -9 with zero TX bytes."""
    radio, transport, composition = _managed_radio(
        tmp_path, _receive_only_profile(tmp_path), "rigctld"
    )
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    server.command_queue.bind_connection_generation(lambda: radio)
    await composition.transport_ready(radio)
    await composition.bind_state_store(server.command_state_store)
    attach_managed_tx_composition(server, composition)
    handler = RigctldHandler(
        radio,
        RigctldConfig(),
        state_store=server.command_state_store,
        managed_tx_authority=composition.authority,
        command_queue=server.command_queue,
        command_service=server._http_command_service,  # noqa: SLF001
    )
    drain = asyncio.create_task(_drain_managed_positive_queue(server))
    try:
        tracker = ManagedPttTracker()
        loop = asyncio.get_running_loop()
        submission, ready = tracker.begin_key(
            composition.authority,
            owner="cat",
            on=True,
            expires_at_monotonic=loop.time() + 10.0,
            connection_generation=radio,
        )
        keyed = await handler.execute(
            parse_line(b"T 1"),
            session_id="cat",
            ptt_submission=submission,
            ptt_ready=ready,
        )
        assert keyed.error == HamlibError.ERJCTED
        assert _beyond_ptt_read(transport) == []
        snapshot = await composition.authority.snapshot()
        assert snapshot.state.intent.kind is ManagedTxIntentKind.RX
        assert not snapshot.state.release_required

        unkeyed = await handler.execute(parse_line(b"T 0"), session_id="cat")
        assert unkeyed.ok, unkeyed
        assert FRAMES[_MODEL]["ptt_on"] not in transport.sent_packets
    finally:
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)
        await _shutdown(composition)


async def test_rigctld_without_authority_refuses_key(tmp_path: Path) -> None:
    """A supervisor-held rig without an authority answers RPRT -9, not EACCESS."""
    radio, transport, composition = _managed_radio(
        tmp_path, _receive_only_profile(tmp_path), "rigctld-plain"
    )
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    await composition.transport_ready(radio)
    await composition.bind_state_store(server.command_state_store)
    handler = RigctldHandler(radio, RigctldConfig())  # type: ignore[arg-type]
    try:
        for session_id in (None, "cat"):
            refused = await handler.execute(parse_line(b"T 1"), session_id=session_id)
            assert refused.error == HamlibError.ERJCTED
        assert _beyond_ptt_read(transport) == []

        passed = await handler.execute(parse_line(b"T 0"), session_id="cat")
        assert passed.ok, passed
        assert FRAMES[_MODEL]["ptt_on"] not in transport.sent_packets
    finally:
        handler.stop_key_down_backstop()
        await _shutdown(composition)


async def test_rigctld_ptt_on_normal_rig_still_keys() -> None:
    """Control: the same lines key and unkey a normal rig."""
    radio, transport = _connected_radio(_normal_profile())
    handler = RigctldHandler(radio, RigctldConfig())  # type: ignore[arg-type]
    try:
        keyed = await handler.execute(parse_line(b"T 1"))
        assert keyed.ok, keyed
        assert transport.sent_packets == [FRAMES[_MODEL]["ptt_on"]]

        unkeyed = await handler.execute(parse_line(b"T 0"))
        assert unkeyed.ok, unkeyed
        assert transport.sent_packets[-1] == FRAMES[_MODEL]["ptt_off"]
    finally:
        handler.stop_key_down_backstop()


# ---------------------------------------------------------------------------
# TCI: the tx_enable line and the answer to a key
# ---------------------------------------------------------------------------


async def test_tci_tx_enable_and_key_refused(tmp_path: Path) -> None:
    """TCI announces receive-only, refuses tx_enable, and refuses the key."""
    from rigplane.core.state_store import StateStore

    radio, transport, composition = _managed_radio(
        tmp_path, _receive_only_profile(tmp_path), "tci"
    )
    try:
        lines = TciNotifier(
            radio=radio, store=StateStore(), managed_present=True
        ).identity_lines()
        assert "receive_only:true;" in lines

        handler = make_handler(
            radio=radio,
            store=StateStore(),
            authority=composition.authority,
            queue=StubCommandQueue(),
            service=StubCommandService(),
        )
        outcome = await handler.on_command("tx_enable", ("0",))
        assert outcome.to_sender == ("tx_enable:0,false;",)

        keyed = await handler.on_command("trx", ("0", "true"))
        assert keyed.to_sender == ("trx:0,false;",)
        assert _beyond_ptt_read(transport) == []

        assert (await handler.on_command("trx", ("0", "false"))).to_sender == (
            "trx:0,false;",
        )
    finally:
        await _shutdown(composition)


async def test_tci_tx_enable_on_normal_rig_is_unchanged(tmp_path: Path) -> None:
    """Control: a normal rig still announces transmit capability."""
    from rigplane.core.state_store import StateStore

    radio, _transport, composition = _managed_radio(
        tmp_path, _normal_profile(), "tci-normal"
    )
    try:
        lines = TciNotifier(
            radio=radio, store=StateStore(), managed_present=True
        ).identity_lines()
        assert "receive_only:false;" in lines
        handler = make_handler(
            radio=radio,
            store=StateStore(),
            authority=composition.authority,
            queue=StubCommandQueue(),
            service=StubCommandService(),
        )
        outcome = await handler.on_command("tx_enable", ("0",))
        assert outcome.to_sender == ("tx_enable:0,true;",)
    finally:
        await _shutdown(composition)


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
