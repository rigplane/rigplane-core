# mypy: disable-error-code=untyped-decorator
"""MOR-3536: the rigctl WebSocket channel — framing and the rigctld seam.

The channel's transport (``web/handlers/rigctl.py``) runs against the real
``RigctldServer`` connection loop with an injected protocol and handler, the
way ``tests/test_rigctld_server.py`` does: only the radio side is faked.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from rigplane.radio import IcomRadio
from rigplane.rigctld.contract import (
    HamlibError,
    RigctldCommand,
    RigctldConfig,
    RigctldResponse,
)
from rigplane.rigctld.protocol import format_response, parse_line
from rigplane.rigctld.server import RigctldServer
from rigplane.runtime._poller_types import CommandQueue
from rigplane.runtime.managed_tx_authority import (
    ManagedTxAuthority,
    ManagedTxSubmission,
)
from rigplane.runtime.managed_tx_effect_lane import ManagedTxEffectLane
from rigplane.runtime.managed_tx_state import (
    ActuationOperation,
    ActuationResult,
    ManagedTxOutcome,
    ManagedTxState,
    ManagedTxTransition,
)
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web.handlers.control import ControlHandler
from rigplane.web.handlers.rigctl import RigctlChannelHandler, _LineReader
from rigplane.web.transport import Connection
from rigplane.ws import WS_OP_BINARY, WS_OP_TEXT
from test_managed_tx_effect_lane import FakeActuator, blocking_action
from test_rigctld_managed_ingress_scheduling import managed as managed_ingress  # noqa: F401

pytestmark = pytest.mark.timeout(30)

_OWNER = "controller-session-0123456789abcdef"
_PEER = ("203.0.113.5", 40000)


class _FakeWs:
    """A WebSocket: ``inbox`` feeds ``recv``; ``None`` there is the close."""

    def __init__(self) -> None:
        self.inbox: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue()
        self.sent: list[str] = []
        self.close_code: int | None = None

    async def recv(self) -> tuple[int, bytes]:
        item = await self.inbox.get()
        if item is None:
            raise EOFError("WebSocket closed")
        return item

    async def send_text(self, text: str) -> None:
        self.sent.append(text)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self.close_code is None:
            self.close_code = code
        self.inbox.put_nowait(None)


@pytest.fixture
async def rigctld(
    request: pytest.FixtureRequest,
) -> AsyncIterator[tuple[RigctldServer, MagicMock]]:
    radio = MagicMock(spec=IcomRadio, name="radio")
    radio.connected = True
    radio.radio_ready = True
    radio.control_connected = True
    proto = MagicMock(name="protocol")
    proto.parse_line.return_value = RigctldCommand("f", "get_freq", is_set=False)
    proto.format_response.return_value = b"14074000\n"
    proto.format_error.return_value = b"RPRT -8\n"
    handler = MagicMock(name="handler")
    handler.execute = AsyncMock(return_value=RigctldResponse(["14074000"], 0))
    handler.release_session_tx = AsyncMock(return_value=None)
    server = RigctldServer(
        radio,
        RigctldConfig(
            host="127.0.0.1", port=0, max_clients=getattr(request, "param", 2)
        ),
        _protocol=proto,
        _handler=handler,
    )
    await server.start()
    try:
        yield server, handler
    finally:
        await server.stop()


def _channel(server: RigctldServer, ws: _FakeWs, owner: str = _OWNER) -> Any:
    handler = RigctlChannelHandler(
        cast(Connection, ws), server.open_channel, owner, _PEER
    )
    return asyncio.create_task(handler.run())


async def test_lines_run_as_the_session_and_each_reply_is_one_message(
    rigctld: tuple[RigctldServer, MagicMock],
    virtual_clock: VirtualClock,
) -> None:
    server, handler = rigctld
    ws = _FakeWs()
    run = _channel(server, ws)
    # One message, several lines: CRLF, a blank line, no final newline.
    ws.inbox.put_nowait((WS_OP_TEXT, b"f\r\n\nf"))
    await await_until(
        lambda: len(ws.sent) == 2, timeout=2.0, description="both replies sent"
    )
    assert ws.sent == ["14074000\n", "14074000\n"]
    owners = [call.kwargs["session_id"] for call in handler.execute.call_args_list]
    assert owners == [_OWNER, _OWNER]

    ws.inbox.put_nowait(None)  # the client closes the WebSocket
    await virtual_clock.elapse(0)
    assert run.done()
    await run
    # MOR-3562: it never keyed, so its close leaves the session's TX alone.
    handler.release_session_tx.assert_not_awaited()
    assert ws.close_code == 1000


def _parse_ptt(line: bytes, _session: Any) -> RigctldCommand:
    if line.startswith(b"T "):
        return RigctldCommand("T", "set_ptt", (line[2:].decode(),), is_set=True)
    return RigctldCommand("f", "get_freq", is_set=False)


@pytest.mark.parametrize(
    ("lines", "released"),
    [("T 1", True), ("T 1\nT 0", False), ("T 0\nT 1\nf", True)],
)
async def test_close_releases_the_session_tx_only_after_the_channels_own_key(
    rigctld: tuple[RigctldServer, MagicMock],
    virtual_clock: VirtualClock,
    lines: str,
    released: bool,
) -> None:
    # MOR-3562: the channel's last T decides; the session ending releases the rest.
    server, handler = rigctld
    cast(MagicMock, server._protocol).parse_line.side_effect = _parse_ptt  # noqa: SLF001
    ws = _FakeWs()
    run = _channel(server, ws)
    ws.inbox.put_nowait((WS_OP_TEXT, lines.encode()))
    await await_until(
        lambda: len(ws.sent) == len(lines.split("\n")),
        timeout=2.0,
        description="every line answered",
    )
    ws.inbox.put_nowait(None)
    await virtual_clock.elapse(0)
    assert run.done()
    await run
    if released:
        handler.release_session_tx.assert_awaited_once_with(_OWNER)
    else:
        handler.release_session_tx.assert_not_awaited()


@pytest.mark.parametrize("cancel_unkey", [False, True], ids=["accepted", "cancelled"])
async def test_managed_unkey_controls_websocket_close_release(
    rigctld: tuple[RigctldServer, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
    cancel_unkey: bool,
) -> None:
    server, handler = rigctld
    proto = cast(MagicMock, server._protocol)  # noqa: SLF001
    proto.parse_line.side_effect = _parse_ptt
    proto.format_response.side_effect = format_response
    authority = MagicMock(spec=ManagedTxAuthority)
    queue = CommandQueue()
    generation = object()
    queue.bind_connection_generation(lambda: generation)
    monkeypatch.setattr(server, "_managed_tx_authority", authority)
    monkeypatch.setattr(server, "_command_queue", queue)
    monkeypatch.setattr(server, "_clock", virtual_clock)
    submissions: dict[bool, asyncio.Task[ManagedTxSubmission]] = {}
    accepted = ManagedTxTransition(ManagedTxState(), ManagedTxOutcome.ACCEPTED)
    keyed = False

    async def settle() -> tuple[ManagedTxTransition, None]:
        return accepted, None

    def start_submission(
        on: bool, owner: str, **kwargs: Any
    ) -> asyncio.Task[ManagedTxSubmission]:
        assert owner == _OWNER

        async def submit() -> ManagedTxSubmission:
            nonlocal keyed
            if not on and cancel_unkey:
                raise asyncio.CancelledError
            keyed = on
            return ManagedTxSubmission(accepted, asyncio.create_task(settle()))

        if on:
            kwargs["_track_hold"](lambda include_pending: keyed)
        task = asyncio.create_task(submit())
        submissions[on] = task
        return task

    async def execute(
        _cmd: RigctldCommand,
        *,
        ptt_submission: asyncio.Task[ManagedTxSubmission],
        **_kwargs: Any,
    ) -> RigctldResponse:
        try:
            receipt = await ptt_submission
        except asyncio.CancelledError:
            return RigctldResponse(error=HamlibError.ERJCTED)
        assert receipt.outcome is ManagedTxOutcome.ACCEPTED
        return RigctldResponse()

    authority.start_ptt_submission.side_effect = start_submission
    handler.execute.side_effect = execute

    async def disconnect(owner: str, *, if_held: Any) -> None:
        assert if_held()
        await handler.release_session_tx(owner)

    authority._disconnect_owner.side_effect = disconnect  # noqa: SLF001

    ws = _FakeWs()
    run = _channel(server, ws)
    try:
        ws.inbox.put_nowait((WS_OP_TEXT, b"T 1"))
        await virtual_clock.elapse(0)
        assert ws.sent == ["RPRT 0\n"]

        ws.inbox.put_nowait((WS_OP_TEXT, b"T 0"))
        await virtual_clock.elapse(0)
        unkey = submissions[False]
        if cancel_unkey:
            assert unkey.cancelled()
            assert ws.sent == ["RPRT 0\n", "RPRT -9\n"]
        else:
            assert unkey.result().outcome is ManagedTxOutcome.ACCEPTED
            assert ws.sent == ["RPRT 0\n", "RPRT 0\n"]
        handler.release_session_tx.assert_not_awaited()

        ws.inbox.put_nowait(None)
        await virtual_clock.elapse(0)
        assert run.done()
        await run
        if cancel_unkey:
            handler.release_session_tx.assert_awaited_once_with(_OWNER)
        else:
            handler.release_session_tx.assert_not_awaited()
    finally:
        if not run.done():
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)


async def test_binary_message_closes_the_channel(
    rigctld: tuple[RigctldServer, MagicMock],
    virtual_clock: VirtualClock,
) -> None:
    server, handler = rigctld
    ws = _FakeWs()
    run = _channel(server, ws)
    ws.inbox.put_nowait((WS_OP_BINARY, b"T 1\n"))
    await virtual_clock.elapse(0)
    assert run.done()
    await run
    assert ws.close_code == 1003
    handler.execute.assert_not_called()
    handler.release_session_tx.assert_not_awaited()


@pytest.mark.parametrize("rigctld", [2, 5], indirect=True)
async def test_session_limit_and_max_clients_refuse(
    rigctld: tuple[RigctldServer, MagicMock],
    virtual_clock: VirtualClock,
) -> None:
    server, _handler = rigctld
    cap = server._config.max_clients  # noqa: SLF001
    admitted = [_FakeWs() for _ in range(min(4, cap))]
    runs = [_channel(server, ws) for ws in admitted]
    try:
        await virtual_clock.elapse(0)
        assert all(not run.done() for run in runs)
        over_session_cap = _FakeWs()
        admitted.append(over_session_cap)
        runs.append(_channel(server, over_session_cap))
        await virtual_clock.elapse(0)
        assert runs[-1].done()
        assert over_session_cap.close_code == 1013

        if cap == 5:
            other = _FakeWs()
            admitted.append(other)
            runs.append(_channel(server, other, "controller-session-other"))
            await virtual_clock.elapse(0)
            assert not runs[-1].done()
        over_cap = _FakeWs()
        admitted.append(over_cap)
        runs.append(_channel(server, over_cap, "controller-session-x"))
        await virtual_clock.elapse(0)
        assert runs[-1].done()
        assert over_cap.close_code == 1013
    finally:
        for ws in admitted:
            ws.inbox.put_nowait(None)
        await asyncio.gather(*runs)
    assert not server._channel_owners  # noqa: SLF001


def _send(ws: _FakeWs, lines: str) -> None:
    ws.inbox.put_nowait((WS_OP_TEXT, lines.encode()))


@pytest.fixture
def blocked_tuner(
    managed_ingress: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    entered, release = asyncio.Event(), asyncio.Event()
    original = managed_ingress.radio.set_tuner_status

    async def set_tuner_status(value: int) -> None:
        if not entered.is_set():
            entered.set()
            await release.wait()
        await original(value)

    monkeypatch.setattr(managed_ingress.radio, "set_tuner_status", set_tuner_status)
    return entered, release


@pytest.mark.parametrize("ending", ["unkey", "close", "unkey-and-close"])
async def test_keyer_releases_while_the_siblings_write_blocks_the_queue(
    managed_ingress: Any,  # noqa: F811
    blocked_tuner: tuple[asyncio.Event, asyncio.Event],
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    ending: str,
) -> None:
    rig = managed_ingress
    entered, release = blocked_tuner
    keyer, sibling = _FakeWs(), _FakeWs()
    keyer_run, sibling_run = _channel(rig.server, keyer), _channel(rig.server, sibling)
    submit = MagicMock(wraps=rig.authority.start_ptt_submission)
    monkeypatch.setattr(rig.authority, "start_ptt_submission", submit)
    disconnect = AsyncMock(wraps=rig.authority._disconnect_owner)  # noqa: SLF001
    monkeypatch.setattr(rig.authority, "_disconnect_owner", disconnect)
    try:
        _send(keyer, "T 1")
        await virtual_clock.elapse(0)
        assert keyer.sent == ["RPRT 0\n"]
        _send(sibling, "U TUNER 0")
        await virtual_clock.elapse(0)
        assert entered.is_set() and not sibling.sent

        if ending != "close":
            _send(keyer, r"\set_ptt 0")
        if ending != "unkey":
            keyer.inbox.put_nowait(None)
        await virtual_clock.elapse(0)
        assert [call.args[0] for call in submit.call_args_list] == (
            [True] if ending == "close" else [True, False]
        )
        assert disconnect.await_count == (1 if ending == "close" else 0)
        assert rig.authority.tx_holder_nowait() is None
        assert [effect.operation for effect in rig.lane.effects] == [
            ActuationOperation.PTT_ON,
            ActuationOperation.FORCE_RECEIVE,
        ]
        assert not sibling.sent and not release.is_set()
        if ending == "unkey":
            assert keyer.sent == ["RPRT 0\n", "RPRT 0\n"]
        else:
            assert keyer_run.done()

        release.set()
        await virtual_clock.elapse(0)
        assert sibling.sent == ["RPRT 0\n"]
    finally:
        release.set()
        for ws in (keyer, sibling):
            ws.inbox.put_nowait(None)
        await asyncio.gather(keyer_run, sibling_run)


async def test_close_runs_every_unread_unkey_and_drops_other_lines(
    managed_ingress: Any,  # noqa: F811
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = managed_ingress
    handler = rig.server._rig_handler  # noqa: SLF001
    execute = AsyncMock(wraps=handler.execute)
    monkeypatch.setattr(handler, "execute", execute)
    ws = _FakeWs()
    run = _channel(rig.server, ws)
    try:
        _send(ws, "T 1\nT 0\n" + r"\set_ptt VFOA +00" + "\nT 1\nU TUNER 1")
        ws.inbox.put_nowait(None)
        await virtual_clock.elapse(0)
        assert run.done()
        await run
        assert [call.args[0] for call in execute.await_args_list] == [
            parse_line(b"T 0"),
            parse_line(rb"\set_ptt VFOA +00"),
        ]
        assert rig.authority.tx_holder_nowait() is None
        assert not rig.lane.effects and not rig.radio.calls
    finally:
        ws.inbox.put_nowait(None)
        await asyncio.gather(run)


@pytest.mark.parametrize("already_read", [False, True], ids=["unread", "already-read"])
async def test_close_unkeys_a_transmission_started_outside_the_channel(
    managed_ingress: Any,  # noqa: F811
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    already_read: bool,
) -> None:
    rig = managed_ingress
    receipt = await rig.authority.submit_ptt(True, _OWNER)
    assert receipt.outcome is ManagedTxOutcome.ACCEPTED
    await receipt.wait_settlement()
    assert rig.authority.tx_holder_nowait() == _OWNER

    line_read = asyncio.Event()
    if already_read:
        readline = rig.server._readline  # noqa: SLF001

        async def wait_for_eof_after_read(reader: _LineReader) -> bytes | None:
            raw = await readline(reader)
            if raw == b"T 0":
                line_read.set()
                await reader._eof.wait()  # noqa: SLF001
            return raw

        monkeypatch.setattr(rig.server, "_readline", wait_for_eof_after_read)

    ws = _FakeWs()
    run = _channel(rig.server, ws)
    try:
        _send(ws, "T 0")
        if already_read:
            await virtual_clock.elapse(0)
            assert line_read.is_set() and rig.authority.tx_holder_nowait() == _OWNER
        ws.inbox.put_nowait(None)
        await virtual_clock.elapse(0)
        assert run.done()
        await run
        assert rig.authority.tx_holder_nowait() is None
        assert [effect.operation for effect in rig.lane.effects] == [
            ActuationOperation.PTT_ON,
            ActuationOperation.FORCE_RECEIVE,
        ]
    finally:
        ws.inbox.put_nowait(None)
        await asyncio.gather(run)


async def test_unkey_at_close_preserves_the_siblings_key(
    managed_ingress: Any,  # noqa: F811
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = managed_ingress
    closing, sibling = _FakeWs(), _FakeWs()
    closing_run, sibling_run = (
        _channel(rig.server, closing),
        _channel(rig.server, sibling),
    )
    try:
        _send(sibling, "T 1")
        await virtual_clock.elapse(0)
        assert sibling.sent == ["RPRT 0\n"]
        rig.authority.close_ingress_for_shutdown()
        retire = AsyncMock(wraps=rig.server._execute_and_retire_client_command)  # noqa: SLF001
        monkeypatch.setattr(rig.server, "_execute_and_retire_client_command", retire)
        _send(closing, "T 0\nT 1\nU TUNER 1")
        closing.inbox.put_nowait(None)
        await virtual_clock.elapse(0)
        assert closing_run.done() and not sibling_run.done()
        await closing_run
        [unkey] = retire.await_args_list
        assert unkey.kwargs["cmd"] == parse_line(b"T 0")
        assert unkey.kwargs["immediate_response"].error == HamlibError.OK
        assert rig.authority.tx_holder_nowait() == _OWNER
        assert [effect.operation for effect in rig.lane.effects] == [
            ActuationOperation.PTT_ON,
        ]
        assert not rig.radio.calls

        _send(sibling, "T 0")
        await virtual_clock.elapse(0)
        assert sibling.sent == ["RPRT 0\n", "RPRT 0\n"]
        assert rig.authority.tx_holder_nowait() is None
        assert [effect.operation for effect in rig.lane.effects] == [
            ActuationOperation.PTT_ON,
            ActuationOperation.FORCE_RECEIVE,
        ]
    finally:
        for ws in (closing, sibling):
            ws.inbox.put_nowait(None)
        await asyncio.gather(closing_run, sibling_run)


async def test_unmanaged_channel_also_dispatches_an_unread_unkey_at_close(
    rigctld: tuple[RigctldServer, MagicMock],
    virtual_clock: VirtualClock,
) -> None:
    server, handler = rigctld
    cast(MagicMock, server._protocol).parse_line.side_effect = parse_line  # noqa: SLF001
    ws = _FakeWs()
    run = _channel(server, ws)
    _send(ws, "T 1\nT 0\nU TUNER 1")
    ws.inbox.put_nowait(None)
    await virtual_clock.elapse(0)
    assert run.done()
    await run
    assert [call.args[0] for call in handler.execute.await_args_list] == [
        parse_line(b"T 0"),
    ]


async def test_sibling_release_unkeys_the_holder_and_moves_the_web_marker(
    managed_ingress: Any,  # noqa: F811
    virtual_clock: VirtualClock,
) -> None:
    rig = managed_ingress
    holder, sibling = _FakeWs(), _FakeWs()
    holder_run = _channel(rig.server, holder)
    sibling_run = _channel(rig.server, sibling)
    releases = rig.queue.register_session("web-session", tx_owner=_OWNER)
    assert releases is not None and releases.ptt is None
    releases.ptt_on = True  # a live web channel of this owner holds the key
    try:
        _send(holder, "T 1")
        await virtual_clock.elapse(0)
        assert holder.sent == ["RPRT 0\n"]
        assert rig.authority.tx_holder_nowait() == _OWNER

        _send(sibling, "T 1")
        await virtual_clock.elapse(0)
        assert sibling.sent == ["RPRT -9\n"]
        assert rig.authority.tx_holder_nowait() == _OWNER

        _send(sibling, "T 0")
        await virtual_clock.elapse(0)
        assert sibling.sent == ["RPRT -9\n", "RPRT 0\n"]
        # The holder's owner now reads as receive, the shared web marker
        # moved to this release, and nothing re-keys on its own.
        assert rig.authority.tx_holder_nowait() is None
        assert not releases.ptt_on
        assert releases.ptt is not None and releases.ptt.done()
        assert releases.ptt.result().outcome is ManagedTxOutcome.ACCEPTED
        assert [effect.operation for effect in rig.lane.effects] == [
            ActuationOperation.PTT_ON,
            ActuationOperation.FORCE_RECEIVE,
        ]
        await virtual_clock.elapse(0)
        assert [effect.operation for effect in rig.lane.effects] == [
            ActuationOperation.PTT_ON,
            ActuationOperation.FORCE_RECEIVE,
        ]
    finally:
        for ws in (holder, sibling):
            ws.inbox.put_nowait(None)
        await asyncio.gather(holder_run, sibling_run)


async def test_routine_unkey_with_nothing_held_sends_nothing(
    managed_ingress: Any,  # noqa: F811
    virtual_clock: VirtualClock,
) -> None:
    rig = managed_ingress
    ws = _FakeWs()
    run = _channel(rig.server, ws)
    try:
        _send(ws, "T 0")
        await virtual_clock.elapse(0)
        assert ws.sent == ["RPRT 0\n"]
        assert rig.authority.tx_holder_nowait() is None
        assert not rig.lane.effects and not rig.radio.calls
    finally:
        ws.inbox.put_nowait(None)
        await asyncio.gather(run)


async def test_another_owners_unkey_never_ends_the_transmission(
    managed_ingress: Any,  # noqa: F811
    virtual_clock: VirtualClock,
) -> None:
    rig = managed_ingress
    holder, other = _FakeWs(), _FakeWs()
    holder_run = _channel(rig.server, holder)
    other_run = _channel(rig.server, other, "controller-session-other")
    try:
        _send(holder, "T 1")
        await virtual_clock.elapse(0)
        assert holder.sent == ["RPRT 0\n"]

        _send(other, "T 0")
        await virtual_clock.elapse(0)
        assert other.sent == ["RPRT 0\n"]
        assert rig.authority.tx_holder_nowait() == _OWNER
        assert [effect.operation for effect in rig.lane.effects] == [
            ActuationOperation.PTT_ON,
        ]
    finally:
        for ws in (holder, other):
            ws.inbox.put_nowait(None)
        await asyncio.gather(holder_run, other_run)


@pytest.mark.parametrize("close_pending", [False, True])
async def test_sibling_release_revokes_the_pending_key(
    managed_ingress: Any,  # noqa: F811
    blocked_tuner: tuple[asyncio.Event, asyncio.Event],
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    close_pending: bool,
) -> None:
    rig = managed_ingress
    entered, release = blocked_tuner
    keyer, sibling = _FakeWs(), _FakeWs()
    keyer_run, sibling_run = _channel(rig.server, keyer), _channel(rig.server, sibling)
    start = rig.authority.start_ptt_submission
    submissions: list[bool] = []

    def observed(on: bool, owner: str, **kwargs: Any) -> Any:
        submissions.append(on)
        return start(on, owner, **kwargs)

    monkeypatch.setattr(rig.authority, "start_ptt_submission", observed)
    try:
        _send(sibling, "U TUNER 0")
        await virtual_clock.elapse(0)
        assert entered.is_set()
        _send(keyer, "T 1")
        await virtual_clock.elapse(0)
        assert rig.queue.pending_count == 1
        assert rig.authority.tx_holder_nowait() is None

        _send(sibling, "T 0\n" + r"\set_ptt 1")
        await virtual_clock.elapse(0)
        # The release reaches the shared admission at once: it revokes the
        # older pending key, and the press after it is a new key.
        assert submissions == [True, False, True]
        assert not sibling.sent
        if close_pending:
            keyer.inbox.put_nowait(None)
            await virtual_clock.elapse(0)
            assert keyer_run.done()

        release.set()
        await virtual_clock.elapse(0)
        assert sibling.sent == ["RPRT 0\n", "RPRT 0\n", "RPRT 0\n"]
        # The revoked pending key answers failure and never keys.
        assert keyer.sent == ["RPRT -9\n"]
        assert [effect.operation for effect in rig.lane.effects] == [
            ActuationOperation.PTT_ON,
        ]
        assert rig.authority.tx_holder_nowait() == _OWNER
    finally:
        release.set()
        for ws in (keyer, sibling):
            ws.inbox.put_nowait(None)
        await asyncio.gather(keyer_run, sibling_run)


async def test_explicit_unkey_ends_the_owners_web_hold_above_its_own_pending_key(
    managed_ingress: Any,  # noqa: F811
    blocked_tuner: tuple[asyncio.Event, asyncio.Event],
    virtual_clock: VirtualClock,
) -> None:
    rig = managed_ingress
    entered, release = blocked_tuner
    # The owner's web channel holds the key: one started outside every rigctl
    # channel, which is what a web press leaves in the authority.
    receipt = await rig.authority.submit_ptt(True, _OWNER)
    assert receipt.outcome is ManagedTxOutcome.ACCEPTED
    await receipt.wait_settlement()
    assert rig.authority.tx_holder_nowait() == _OWNER
    keyer, sibling = _FakeWs(), _FakeWs()
    keyer_run = _channel(rig.server, keyer)
    sibling_run = _channel(rig.server, sibling)
    try:
        _send(sibling, "U TUNER 0")
        await virtual_clock.elapse(0)
        assert entered.is_set()
        _send(keyer, "T 1")
        await virtual_clock.elapse(0)
        assert rig.queue.pending_count == 1  # the key waits behind the blocked head

        _send(keyer, "T 0")
        await virtual_clock.elapse(0)
        # An explicit T 0 ends the owner's transmission although this
        # channel's own key never validated: it is not narrowed to that key.
        assert rig.authority.tx_holder_nowait() is None
        assert [effect.operation for effect in rig.lane.effects] == [
            ActuationOperation.PTT_ON,
            ActuationOperation.FORCE_RECEIVE,
        ]

        release.set()
        await virtual_clock.elapse(0)
        assert keyer.sent == ["RPRT -9\n", "RPRT 0\n"]
        assert sibling.sent == ["RPRT 0\n"]
    finally:
        release.set()
        for ws in (keyer, sibling):
            ws.inbox.put_nowait(None)
        await asyncio.gather(keyer_run, sibling_run)


@pytest.mark.parametrize("released_by", ["rigctl-sibling", "own-channel"])
async def test_web_press_is_superseded_only_by_its_own_channels_release(
    managed_ingress: Any,  # noqa: F811
    virtual_clock: VirtualClock,
    released_by: str,
) -> None:
    rig = managed_ingress
    ws = _FakeWs()
    # The owner's web control channel, on this rig's queue and authority.
    handler = ControlHandler(
        cast(Connection, ws),
        rig.radio,
        "test",
        rig.radio.model,
        server=SimpleNamespace(command_queue=rig.queue, command_state_store=rig.store),
        session_id="web-session",
        tx_owner=_OWNER,
        managed_tx_authority=rig.authority,
        clock=virtual_clock,
    )
    commands: asyncio.Queue[Any] = asyncio.Queue()

    async def frame(message: dict[str, Any]) -> None:
        await handler._handle_text(  # noqa: SLF001
            json.dumps(message), commands=commands, ingress_reply_failed=lambda: None
        )

    handler._publish_session_liveness(live=True)  # noqa: SLF001
    sibling = _FakeWs()
    sibling_run = _channel(rig.server, sibling)
    try:
        # The press waits in the web channel's FIFO, keeping the release
        # marker it was queued with.
        await frame({"type": "cmd", "id": "press", "name": "ptt_on", "params": {}})
        if released_by == "rigctl-sibling":
            _send(sibling, "T 0")
            await virtual_clock.elapse(0)
            assert sibling.sent == ["RPRT 0\n"]
        else:
            await frame({"type": "cmd", "id": "up", "name": "ptt_off", "params": {}})
            await virtual_clock.elapse(0)
            [[release]] = [json.loads(text) for text in ws.sent]
            assert release["id"] == "up" and release["ok"] is True
        # The channel's worker reads the queued press only now.
        commands.put_nowait(None)
        await handler._run_commands(commands)  # noqa: SLF001
        [press] = [
            json.loads(text) for text in ws.sent if json.loads(text)["id"] == "press"
        ]
        if released_by == "own-channel":
            # The channel's own release keeps today's reply.
            assert press["ok"] is True and press["result"] == {"superseded": True}
        else:
            assert press["ok"] is False and press["error"] == "radio_nak"
            assert press["code"] == "other"
        assert rig.authority.tx_holder_nowait() is None
        assert not rig.lane.effects
    finally:
        handler._publish_session_liveness(live=False)  # noqa: SLF001
        sibling.inbox.put_nowait(None)
        await asyncio.gather(sibling_run)


async def test_key_whose_on_write_a_release_displaced_answers_failure(
    managed_ingress: Any,  # noqa: F811
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = managed_ingress
    # The real effect lane over a transport that holds the ON write: a
    # release displaces that write, and it settles UNCERTAIN + superseded.
    actuator = FakeActuator()
    waiting, transport = asyncio.Event(), asyncio.Event()
    actuator.actions[ActuationOperation.PTT_ON] = blocking_action(waiting, transport)
    monkeypatch.setattr(
        rig.authority,
        "_lane",
        ManagedTxEffectLane(actuator, clock=rig.authority._clock),  # noqa: SLF001
    )
    keyer, sibling = _FakeWs(), _FakeWs()
    keyer_run = _channel(rig.server, keyer)
    sibling_run = _channel(rig.server, sibling)
    try:
        _send(keyer, "T 1")
        await virtual_clock.elapse(0)
        assert waiting.is_set() and not keyer.sent

        _send(sibling, "T 0")
        await virtual_clock.elapse(0)
        assert sibling.sent == ["RPRT 0\n"]
        # The key never verifiably keyed, and a release already came after it.
        assert keyer.sent == ["RPRT -9\n"]
        assert rig.authority.tx_holder_nowait() is None
        operations = [operation for _, operation in actuator.calls]
        assert operations[0] is ActuationOperation.PTT_ON
        assert operations[-1] is ActuationOperation.FORCE_RECEIVE
    finally:
        transport.set()
        for ws in (keyer, sibling):
            ws.inbox.put_nowait(None)
        await asyncio.gather(keyer_run, sibling_run)


async def test_close_discards_only_that_channels_queued_writes(
    managed_ingress: Any,  # noqa: F811
    blocked_tuner: tuple[asyncio.Event, asyncio.Event],
    virtual_clock: VirtualClock,
) -> None:
    rig = managed_ingress
    entered, release = blocked_tuner
    closing, staying = _FakeWs(), _FakeWs()
    closing_run = _channel(rig.server, closing)
    staying_run = _channel(rig.server, staying)
    try:
        rig.writer.write(b"U TUNER 0\n")
        await rig.writer.drain()
        await await_until(entered.is_set, timeout=2.0, description="queue head blocked")
        _send(closing, "U TUNER 1")
        _send(staying, "U TUNER 0")
        await virtual_clock.elapse(0)
        assert rig.queue.pending_count == 2
        closing.inbox.put_nowait(None)
        await virtual_clock.elapse(0)
        assert closing_run.done() and rig.queue.session_is_live(_OWNER)

        release.set()
        await virtual_clock.elapse(0)
        assert rig.radio.calls == [("tuner", 0), ("tuner", 0)]
        assert not closing.sent and staying.sent == ["RPRT 0\n"]
    finally:
        release.set()
        for ws in (closing, staying):
            ws.inbox.put_nowait(None)
        await asyncio.gather(closing_run, staying_run)
    assert not rig.queue.session_is_live(_OWNER)


async def test_failed_key_does_not_reserve_the_session_or_release_its_next_key(
    managed_ingress: Any,  # noqa: F811
    virtual_clock: VirtualClock,
) -> None:
    rig = managed_ingress
    failed, sibling = _FakeWs(), _FakeWs()
    failed_run = _channel(rig.server, failed)
    sibling_run = _channel(rig.server, sibling)
    try:
        rig.lane.results.append(ActuationResult.REJECTED)
        _send(failed, "T 1")
        await virtual_clock.elapse(0)
        assert failed.sent == ["RPRT -9\n"]
        assert rig.authority.tx_holder_nowait() is None

        _send(sibling, "T 1")
        await virtual_clock.elapse(0)
        assert sibling.sent == ["RPRT 0\n"]
        before = list(rig.lane.effects)
        failed.inbox.put_nowait(None)
        await virtual_clock.elapse(0)
        assert failed_run.done()
        assert rig.authority.tx_holder_nowait() == _OWNER
        assert rig.lane.effects == before
    finally:
        for ws in (failed, sibling):
            ws.inbox.put_nowait(None)
        await asyncio.gather(failed_run, sibling_run)


async def test_cancelled_channel_releases_and_stays_cancelled(
    rigctld: tuple[RigctldServer, MagicMock],
    virtual_clock: VirtualClock,
) -> None:
    # Server shutdown cancels the channel: the TX release still runs, and the
    # cancel is not swallowed by rigctld's own teardown.
    server, handler = rigctld
    cast(MagicMock, server._protocol).parse_line.side_effect = _parse_ptt  # noqa: SLF001
    ws = _FakeWs()
    run = _channel(server, ws)
    ws.inbox.put_nowait((WS_OP_TEXT, b"T 1"))
    await await_until(
        lambda: len(ws.sent) == 1, timeout=2.0, description="the key is answered"
    )
    await virtual_clock.elapse(0)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    handler.release_session_tx.assert_awaited_once_with(_OWNER)


async def test_line_reader_holds_a_fast_sender_until_lines_are_read(
    virtual_clock: VirtualClock,
) -> None:
    reader = _LineReader(limit=1)
    feed = asyncio.create_task(reader.feed("a\nb"))
    await virtual_clock.elapse(0)
    assert not feed.done()
    assert await reader.readline() == b"a\n"
    await feed
    assert await reader.readline() == b"b\n"
    reader.feed_eof()
    assert await reader.readline() == b""
