"""MOR-6862: a key that was received before a release never keys after it.

The rows run the real rigctld server, web control handler, command queue and
managed TX authority; only the radio lane is faked. A web press is *received*
when the channel's reader hands it to the channel's FIFO and *dispatched* when
the FIFO's worker reaches it; rows control the two moments separately.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import itertools
import json
from collections.abc import AsyncIterator, Callable
from functools import partial
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from rigplane.core.exceptions import CommandError
from rigplane.runtime import managed_tx_authority
from rigplane.runtime.controller_authority import ControllerError
from rigplane.runtime.local_tx_work import received_work_is_current
from rigplane.runtime.managed_tx_authority import (
    ATTEMPT_TIMEOUT_S,
    ManagedTxAuthority,
    TxChannel,
)
from rigplane.runtime.managed_tx_effect_lane import ManagedTxEffectLane, note_written
from rigplane.runtime.managed_tx_fence import TxAbortFence
from rigplane.runtime.managed_tx_state import (
    AbortOperation,
    ActuationOperation,
    ActuationResult,
    EffectToken,
    ManagedTxActuationRefused,
    ManagedTxIntentKind,
    ManagedTxOutcome,
    ManagedTxRefusalReason,
)
from rigplane.runtime._poller_types import validate_command_queue_entry_currency
from rigplane.tci.server import TciServer, TciSession
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web.handlers.control import ControlHandler
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.transport import Connection
from rigplane.web.web_routing import dispatch_http_with_controller_gate
from rigplane.ws import WS_OP_TEXT
from test_managed_tx_authority import FakeConfigStore
from test_managed_tx_http_route import _reader, _Writer
from test_rigctl_ws_channel import (
    _OWNER,
    _channel,
    _FakeWs,
    _send,
    blocked_tuner,  # noqa: F401
    managed_ingress,  # noqa: F401
)
from test_tci_adapter_tx import _program_digu, _seam

pytestmark = pytest.mark.timeout(30)

_OTHER_OWNER = "controller-session-other"
_ON = ActuationOperation.PTT_ON
_OFF = ActuationOperation.FORCE_RECEIVE


class _Web:
    """One web control channel of ``owner`` on the rig's queue and authority."""

    def __init__(
        self, rig: Any, clock: VirtualClock, name: str, owner: str = _OWNER
    ) -> None:
        self.ws = _FakeWs()
        self._clock = clock
        self._commands: asyncio.Queue[Any] = asyncio.Queue()
        server = SimpleNamespace(
            command_queue=rig.queue,
            _command_queue=rig.queue,
            command_state_store=rig.store,
        )
        server.enqueue_managed_positive_tx = partial(
            WebServer.enqueue_managed_positive_tx, cast(WebServer, server)
        )
        self.handler = ControlHandler(
            cast(Connection, self.ws),
            rig.radio,
            "test",
            rig.radio.model,
            server=server,
            session_id=name,
            tx_owner=owner,
            managed_tx_authority=rig.authority,
            clock=clock,
        )
        self.handler._publish_session_liveness(live=True)  # noqa: SLF001

    async def receive(self, name: str, **params: Any) -> None:
        await self._read(name, params)
        await self._clock.elapse(0)

    async def receive_burst(self, *names: str) -> None:
        """Frames that already wait in the socket: the reader takes them in a row."""
        for name in names:
            await self._read(name, {})
        await self._clock.elapse(0)

    async def _read(self, name: str, params: dict[str, Any]) -> None:
        frame = {"type": "cmd", "id": name, "name": name, "params": params}
        await self.handler._handle_text(  # noqa: SLF001
            json.dumps(frame),
            commands=self._commands,
            ingress_reply_failed=lambda: None,
        )

    def stop_worker(self) -> None:
        self._commands.put_nowait(None)

    def start_worker(self, *, stop: bool = True) -> asyncio.Task[None]:
        """Run the worker; ``stop`` ends it after what was received so far."""
        if stop:
            self.stop_worker()
        return asyncio.create_task(
            self.handler._run_commands(self._commands)  # noqa: SLF001
        )

    async def dispatch(self) -> None:
        """Let the channel's worker reach everything received so far."""
        worker = self.start_worker()
        await self._clock.elapse(0)
        await worker

    async def key(self) -> None:
        await self.receive("ptt_on")
        await self.dispatch()

    async def close(self) -> None:
        release = self.handler._start_managed_ptt_disconnect()  # noqa: SLF001
        if release is not None:
            await release
        self.handler._publish_session_liveness(live=False)  # noqa: SLF001

    @property
    def replies(self) -> list[dict[str, Any]]:
        return [json.loads(text) for text in self.ws.sent]


class _Cat:
    """One rigctl channel of ``owner``."""

    def __init__(self, rig: Any, clock: VirtualClock, owner: str = _OWNER) -> None:
        self.ws = _FakeWs()
        self._clock = clock
        self.run = _channel(rig.server, self.ws, owner)

    async def send(self, lines: str) -> None:
        _send(self.ws, lines)
        await self._clock.elapse(0)

    async def close(self) -> None:
        self.ws.inbox.put_nowait(None)
        await self._clock.elapse(0)


@pytest.fixture
async def desk(
    managed_ingress: Any,  # noqa: F811
    virtual_clock: VirtualClock,
) -> AsyncIterator[SimpleNamespace]:
    rig = managed_ingress
    opened: list[_Cat] = []

    def cat(owner: str = _OWNER) -> _Cat:
        opened.append(_Cat(rig, virtual_clock, owner))
        return opened[-1]

    yield SimpleNamespace(
        rig=rig,
        clock=virtual_clock,
        authority=rig.authority,
        cat=cat,
        web=partial(_Web, rig, virtual_clock),
        operations=lambda: [effect.operation for effect in rig.lane.effects],
        holder=rig.authority.tx_holder_nowait,
    )
    for channel in opened:
        channel.ws.inbox.put_nowait(None)
    await asyncio.gather(*(channel.run for channel in opened))
    if rig.authority.tx_holder_nowait() is not None:
        await (await rig.authority.submit_force_off()).wait_settlement()


async def test_sibling_cat_release_revokes_a_key_waiting_in_the_queue(
    desk: SimpleNamespace,
    blocked_tuner: tuple[asyncio.Event, asyncio.Event],  # noqa: F811
) -> None:
    entered, free = blocked_tuner
    keyer, sibling = desk.cat(), desk.cat()
    try:
        await sibling.send("U TUNER 0")
        assert entered.is_set()
        await keyer.send("T 1")
        assert desk.rig.queue.pending_count == 1
        await sibling.send("T 0")
    finally:
        free.set()
    await desk.clock.elapse(0)
    assert _ON not in desk.operations()
    assert desk.holder() is None
    assert keyer.ws.sent == ["RPRT -9\n"]
    # MOR-6926: nothing was on the air, so the sibling's success is true.
    assert sibling.ws.sent == ["RPRT 0\n", "RPRT 0\n"]  # the tuner, the off


async def test_cat_release_revokes_a_received_web_press(desk: SimpleNamespace) -> None:
    web, cat = desk.web("web-a"), desk.cat()
    await web.receive("ptt_on")
    await cat.send("T 0")
    assert cat.ws.sent == ["RPRT 0\n"]
    await web.dispatch()
    assert _ON not in desk.operations()


@pytest.mark.parametrize("release", ["submit_force_off", "submit_release_ours"])
async def test_forced_release_revokes_a_received_web_press(
    desk: SimpleNamespace, release: str
) -> None:
    web = desk.web("web-a")
    await web.receive("ptt_on")
    receipt = await getattr(desk.authority, release)()
    assert receipt.outcome is ManagedTxOutcome.ACCEPTED
    await web.dispatch()
    assert _ON not in desk.operations()


async def test_a_press_received_before_a_link_loss_never_keys_the_new_link(
    desk: SimpleNamespace,
) -> None:
    web = desk.web("web-a")
    await web.receive("ptt_on")
    await desk.authority.provider_unavailable()
    await desk.authority.provider_available(8)
    await web.dispatch()
    assert _ON not in desk.operations()


async def test_a_press_expires_from_its_receipt(desk: SimpleNamespace) -> None:
    web = desk.web("web-a")
    await web.receive("ptt_on")
    await desk.clock.elapse(30)
    await web.dispatch()
    assert _ON not in desk.operations()


@pytest.mark.parametrize("route", ["web", "cat"])
async def test_a_press_and_its_release_that_arrive_together_leave_nothing_keyed(
    desk: SimpleNamespace, route: str
) -> None:
    # Both were sent during a network cut and come out of the buffer at once.
    if route == "cat":
        await desk.cat().send("T 1\nT 0\n")
    else:
        web = desk.web("web-a")
        worker = web.start_worker(stop=False)
        await desk.clock.elapse(0)
        await web.receive_burst("ptt_on", "ptt_off")
        web.stop_worker()
        await worker
    await desk.clock.elapse(10)
    assert desk.holder() is None
    assert desk.operations() in ([], [_ON, _OFF])


async def test_forced_release_revokes_received_cw_text(desk: SimpleNamespace) -> None:
    web = desk.web("web-a")
    ran: list[Any] = []

    async def record(msg: dict[str, Any], **_: Any) -> None:
        ran.append(msg["name"])

    web.handler._handle_message = record
    await web.receive("send_cw_text", text="CQ")
    await desk.authority.submit_force_off()
    await web.dispatch()
    assert ran == []


async def test_a_transmitting_channel_that_closes_revokes_received_cw_text(
    desk: SimpleNamespace,
) -> None:
    """Its forced release stops CW already running; text still waiting is no different."""
    keyer, other = desk.web("web-a"), desk.web("web-b")
    ran: list[Any] = []

    async def record(msg: dict[str, Any], **_: Any) -> None:
        ran.append(msg["name"])

    await keyer.key()
    other.handler._handle_message = record
    await other.receive("send_cw_text", text="CQ")
    await keyer.close()
    await other.dispatch()
    assert ran == []


@pytest.mark.parametrize("path", ["/api/v1/commands", "/api/v1/radio/cw/send"])
async def test_forced_release_revokes_transmit_work_received_over_http(
    desk: SimpleNamespace, path: str
) -> None:
    received: list[Any] = []

    async def run(*_: Any) -> None:
        received.append(received_work_is_current.get())

    server = SimpleNamespace(
        _managed_tx_authority=lambda: desk.authority,
        _handle_http_commands=run,
        _handle_radio_control=run,
        _controller=None,
    )
    server.note_received_work = partial(
        WebServer.note_received_work, cast(WebServer, server)
    )
    await dispatch_http_with_controller_gate(
        cast(WebServer, server),
        cast(Any, SimpleNamespace(get_extra_info=lambda _: None)),
        "POST",
        path,
    )
    (is_current,) = received
    assert is_current()
    await desk.authority.submit_force_off()
    assert not is_current()


@pytest.mark.parametrize("route", ["page", "http"])
@pytest.mark.parametrize(
    ("name", "params", "cancelled"),
    [
        ("set_tuner_status", {"value": 2}, True),
        ("set_tuner_status", {"value": 0}, False),
        ("set_freq", {"freq": 14_074_000, "receiver": 0}, False),
    ],
    ids=["tune", "tuner-off", "frequency"],
)
async def test_forced_release_cancels_a_queued_tune_and_no_ordinary_command(
    desk: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    name: str,
    params: dict[str, Any],
    cancelled: bool,
) -> None:
    server = WebServer(desk.rig.radio, WebConfig(host="127.0.0.1", port=0))
    monkeypatch.setattr(server, "_managed_tx_authority", lambda: desk.authority)
    queue = server.command_queue
    queue.bind_connection_generation(lambda: "connection-1")
    if route == "page":
        web = desk.web("web-a")
        web.handler._server = server  # noqa: SLF001
        await web.receive(name, **params)
        request = web.start_worker()
    else:
        reader, headers = _reader({"name": name, "params": params})
        request = asyncio.create_task(
            server._handle_http(  # noqa: SLF001
                cast(Any, _Writer()),
                "POST",
                "/api/v1/commands",
                headers=headers,
                reader=reader,
            )
        )
    try:
        await desk.clock.elapse(0)
        entry = queue.take_entry()
        assert entry is not None
        await desk.authority.submit_force_off()
        check = partial(
            validate_command_queue_entry_currency,
            entry,
            now=asyncio.get_running_loop().time(),
            provider_generation=entry.provider_generation,
            connection_generation=entry.connection_generation,
            session_is_live=lambda _session: True,
        )
        if cancelled:
            with pytest.raises(CommandError, match="forced release"):
                check()
        else:
            check()
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)


async def test_sibling_cat_release_with_a_key_pending_keeps_the_web_transmission(
    desk: SimpleNamespace,
    blocked_tuner: tuple[asyncio.Event, asyncio.Event],  # noqa: F811
) -> None:
    # core#5672/#5674 counterexample. The release cancels the waiting key and
    # leaves the transmission; with no key waiting, the next one ends it.
    entered, free = blocked_tuner
    web, keyer, sibling = desk.web("web-a"), desk.cat(), desk.cat()
    await web.key()
    try:
        await sibling.send("U TUNER 0")
        assert entered.is_set()
        await keyer.send("T 1")
        await sibling.send("T 0")
        assert desk.holder() == _OWNER
        await sibling.send("T 0")
        assert desk.holder() is None
    finally:
        free.set()
    await desk.clock.elapse(0)
    assert keyer.ws.sent == ["RPRT -9\n"]
    # MOR-6926: the tuner, the cancelled key, the ended transmission.
    assert sibling.ws.sent == ["RPRT 0\n"] * 3
    assert desk.operations() == [_ON, _OFF]


async def test_a_stalled_reply_neither_shields_nor_blocks_the_session(
    desk: SimpleNamespace,
    blocked_tuner: tuple[asyncio.Event, asyncio.Event],  # noqa: F811
) -> None:
    # core#5674 counterexample: a key admitted without a hold of its own.
    entered, free = blocked_tuner
    web, stalled, sibling = desk.web("web-a"), desk.cat(), desk.cat()
    await web.key()
    gate = asyncio.Event()

    async def stalled_send(text: str) -> None:
        await gate.wait()
        stalled.ws.sent.append(text)

    stalled.ws.send_text = stalled_send
    try:
        await stalled.send("T 1")
        assert not stalled.ws.sent
        await sibling.send("T 0")
        assert desk.holder() is None
        await sibling.send("T 1")
        assert sibling.ws.sent == ["RPRT 0\n", "RPRT 0\n"]
        assert desk.holder() == _OWNER
    finally:
        gate.set()
        free.set()
    await desk.clock.elapse(0)


async def test_closing_an_auxiliary_channel_keeps_the_siblings_newer_key(
    desk: SimpleNamespace,
) -> None:
    # MOR-6926: A ON, B OFF, B ON, A closes.
    first, second = desk.web("web-a"), desk.web("web-b")
    await first.key()
    await second.receive("ptt_off")
    assert desk.holder() is None
    await second.key()
    assert desk.holder() == _OWNER
    await first.close()
    assert desk.holder() == _OWNER


async def test_closing_the_keyer_keeps_a_siblings_waiting_press(
    desk: SimpleNamespace,
) -> None:
    first, second = desk.web("web-a"), desk.web("web-b")
    await first.key()
    await second.receive("ptt_on")
    await first.close()
    assert desk.holder() is None
    await second.dispatch()
    assert desk.holder() == _OWNER
    assert desk.operations() == [_ON, _OFF, _ON]


@pytest.mark.parametrize("sent", [False, True])
async def test_sibling_cat_release_ends_an_admitted_key_only_until_it_is_sent(
    desk: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, sent: bool
) -> None:
    now, wire = asyncio.get_running_loop().time, _Wire()
    monkeypatch.setattr(desk.authority, "_clock", now)
    monkeypatch.setattr(desk.authority, "_lane", ManagedTxEffectLane(wire, clock=now))
    keyer, sibling = desk.cat(), desk.cat()
    gate = wire.answered if sent else wire.free
    gate.clear()
    await keyer.send("T 1")
    assert wire.written == ([_ON] if sent else [])
    await sibling.send("T 0")
    gate.set()
    await desk.clock.elapse(0)
    assert desk.holder() == (_OWNER if sent else None)
    assert wire.written == ([_ON] if sent else [_OFF])
    # MOR-6926: success is answered only where the off ended something.
    assert sibling.ws.sent == ["RPRT -9\n" if sent else "RPRT 0\n"]
    if sent:
        assert keyer.ws.sent == ["RPRT 0\n"]
        await (await desk.authority.submit_force_off()).wait_settlement()


async def test_sibling_cat_release_ends_a_web_key_that_was_not_sent_yet(
    desk: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    now, wire = asyncio.get_running_loop().time, _Wire()
    monkeypatch.setattr(desk.authority, "_clock", now)
    monkeypatch.setattr(desk.authority, "_lane", ManagedTxEffectLane(wire, clock=now))
    web, keyer, sibling = desk.web("web-a"), desk.cat(), desk.cat()
    wire.free.clear()
    await web.receive("ptt_on")
    worker = web.start_worker()
    await desk.clock.elapse(0)
    await keyer.send("T 1")
    await sibling.send("T 0")
    wire.free.set()
    await desk.clock.elapse(0)
    await worker
    assert _ON not in wire.written
    assert desk.holder() is None


async def test_a_cat_program_hears_of_a_key_answered_just_after_its_time_limit(
    desk: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    now, wire = asyncio.get_running_loop().time, _Wire()
    monkeypatch.setattr(desk.authority, "_clock", now)
    monkeypatch.setattr(desk.authority, "_lane", ManagedTxEffectLane(wire, clock=now))
    # As in the product, an attempt outlives the program's wait for its answer.
    monkeypatch.setattr(desk.authority, "_attempt_timeout", ATTEMPT_TIMEOUT_S)
    limit = desk.rig.server._config.command_timeout  # noqa: SLF001
    assert limit < ATTEMPT_TIMEOUT_S
    keyer = desk.cat()
    wire.free.clear()
    wire.answered.clear()
    await keyer.send("T 1")
    await desk.clock.elapse(limit - 0.05)
    wire.free.set()
    await desk.clock.elapse(0.1)
    assert wire.written == [_ON]
    assert keyer.ws.sent == []
    wire.answered.set()
    await desk.clock.elapse(0)
    assert keyer.ws.sent == ["RPRT 0\n"]
    assert desk.holder() == _OWNER
    await keyer.send("T 0")
    assert desk.holder() is None


async def test_a_cat_close_releases_before_its_answer_gets_through(
    desk: SimpleNamespace,
) -> None:
    keyer = desk.cat()
    await keyer.send("T 1")
    assert desk.holder() == _OWNER
    keyer.ws.close_answered.clear()
    try:
        await keyer.close()
        assert desk.holder() is None
        assert desk.operations() == [_ON, _OFF]
    finally:
        keyer.ws.close_answered.set()


async def test_a_tcp_client_that_quits_never_keys_afterwards(
    desk: SimpleNamespace,
    blocked_tuner: tuple[asyncio.Event, asyncio.Event],  # noqa: F811
) -> None:
    entered, free = blocked_tuner
    rig = desk.rig
    try:
        rig.writer.write(b"U TUNER 0\nT 1\n")
        await await_until(
            lambda: entered.is_set() and bool(rig.fence._cancellations),  # noqa: SLF001
            timeout=5.0,
            description="the key waits behind the tuner write",
        )
        rig.writer.write(b"q\n")
        await await_until(
            lambda: not rig.fence._cancellations,  # noqa: SLF001
            timeout=5.0,
            description="the quit cancels the waiting key",
        )
    finally:
        free.set()
    replies = asyncio.ensure_future(rig.reader.read())
    await await_until(replies.done, timeout=5.0, description="the connection closes")
    assert replies.result() == b"RPRT 0\nRPRT -9\n"
    assert _ON not in desk.operations()


async def test_a_key_admitted_before_its_deadline_reports_what_the_radio_did(
    desk: SimpleNamespace,
) -> None:
    web = desk.web("web-a")
    write = desk.rig.lane.block_next()
    await web.receive("ptt_on")
    await desk.clock.elapse(9.5)
    worker = web.start_worker()
    await desk.clock.elapse(1.0)
    assert desk.operations() == [_ON]
    assert web.replies == []
    write.set()
    await desk.clock.elapse(0)
    await worker
    assert [reply["ok"] for reply in web.replies] == [True]
    assert desk.holder() == _OWNER


async def test_release_leaves_another_owners_press_and_hold(
    desk: SimpleNamespace,
) -> None:
    web, stranger = desk.web("web-a"), desk.cat(_OTHER_OWNER)
    await web.receive("ptt_on")
    await stranger.send("T 0")
    await web.dispatch()
    assert desk.holder() == _OWNER
    await stranger.send("T 0")
    assert desk.holder() == _OWNER
    assert desk.operations() == [_ON]
    # MOR-6926: only the off under the running transmission is refused.
    assert stranger.ws.sent == ["RPRT 0\n", "RPRT -9\n"]


async def test_a_press_received_after_the_release_keys(desk: SimpleNamespace) -> None:
    web, cat = desk.web("web-a"), desk.cat()
    await web.receive("ptt_on")
    await cat.send("T 0")
    await web.receive("ptt_off")
    await web.receive("ptt_on")
    await web.dispatch()
    assert desk.holder() == _OWNER
    assert desk.operations() == [_ON]


@pytest.mark.parametrize("release_from", ["web", "cat"])
async def test_a_press_after_a_release_is_not_lost_to_it(
    desk: SimpleNamespace, release_from: str
) -> None:
    # The release is received but not admitted yet when the next press arrives.
    web, other = desk.web("web-a"), desk.web("web-b")
    cat = desk.cat()
    await web.key()
    async with desk.authority._lock:  # noqa: SLF001
        if release_from == "web":
            await other.receive("ptt_off")
        else:
            await cat.send("T 0")
        await web.receive("ptt_on")
        worker = web.start_worker()
        await desk.clock.elapse(0)
    await desk.clock.elapse(0)
    await worker
    assert desk.operations() == [_ON, _OFF, _ON]
    assert desk.holder() == _OWNER


async def test_closing_the_holder_keeps_another_owners_pending_key(
    desk: SimpleNamespace,
    blocked_tuner: tuple[asyncio.Event, asyncio.Event],  # noqa: F811
) -> None:
    entered, free = blocked_tuner
    holder, waiting = desk.cat(_OTHER_OWNER), desk.cat()
    try:
        await holder.send("T 1")
        assert desk.holder() == _OTHER_OWNER
        await waiting.send("U TUNER 0")
        assert entered.is_set()
        await waiting.send("T 1")
        await holder.close()
        assert desk.holder() is None
    finally:
        free.set()
    await desk.clock.elapse(0)
    assert waiting.ws.sent == ["RPRT 0\n", "RPRT 0\n"]
    assert desk.holder() == _OWNER


def test_no_authority_lock_block_suspends() -> None:
    """A release runs without the lock; a block that awaits would break that."""

    def suspends(node: ast.AST) -> bool:
        if isinstance(node, (ast.Await, ast.AsyncFor, ast.AsyncWith, ast.Yield)):
            return True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return False
        return any(suspends(child) for child in ast.iter_child_nodes(node))

    blocks = [
        node
        for node in ast.walk(ast.parse(inspect.getsource(managed_tx_authority)))
        if isinstance(node, ast.AsyncWith)
        and ast.unparse(node.items[0].context_expr) == "self._lock"
    ]
    assert blocks
    assert [
        block.lineno
        for block in blocks
        if any(suspends(statement) for statement in block.body)
    ] == []


async def test_a_release_between_admission_and_write_refuses_the_key(
    desk: SimpleNamespace,
) -> None:
    authority = desk.authority

    async def release_once_admitted() -> None:
        async with authority._lock:  # noqa: SLF001
            assert desk.holder() == _OWNER
            authority.start_ptt_submission(False, _OWNER)

    async with authority._lock:  # noqa: SLF001
        key = authority.start_ptt_submission(True, _OWNER)
        await desk.clock.elapse(0)
        release = asyncio.create_task(release_once_admitted())
        await desk.clock.elapse(0)
    await desk.clock.elapse(0)
    await release
    assert (await key).outcome is ManagedTxOutcome.REJECTED
    assert _ON not in desk.operations()
    assert desk.holder() is None


async def test_a_closed_channel_does_not_write_its_admitted_key(
    desk: SimpleNamespace,
) -> None:
    lane, closed = desk.rig.lane, asyncio.Event()
    channel = TxChannel(_OWNER, cat=True, closed=closed)
    write = lane.block_next()
    await desk.authority.start_ptt_submission(True, _OWNER, channel=channel)
    await desk.clock.elapse(0)
    assert lane.guards[-1]()
    closed.set()
    assert not lane.guards[-1]()
    write.set()
    await desk.authority.close_channel(channel)
    assert desk.holder() is None


class _Wire:
    """A radio link that can be busy; it asks once more right before it writes.

    The radio can also be slow to answer a key it was sent.
    """

    def __init__(self) -> None:
        self.free = asyncio.Event()
        self.free.set()
        self.answered = asyncio.Event()
        self.answered.set()
        self.written: list[ActuationOperation] = []

    def abort_applicable(self, operation: AbortOperation) -> bool:
        return False

    async def actuate(
        self,
        token: EffectToken,
        operation: ActuationOperation | AbortOperation,
        *,
        is_current: Callable[[], bool],
    ) -> ActuationResult:
        await self.free.wait()
        if not is_current():
            raise ManagedTxActuationRefused(ManagedTxRefusalReason.OTHER)
        assert isinstance(operation, ActuationOperation)
        self.written.append(operation)
        note_written(is_current)
        if operation is not _OFF:
            await self.answered.wait()
        return ActuationResult.ACCEPTED


@pytest.fixture
async def link(virtual_clock: VirtualClock) -> AsyncIterator[SimpleNamespace]:
    """The real authority and lane over a link that can be busy."""
    now, wire = asyncio.get_running_loop().time, _Wire()
    authority = ManagedTxAuthority(
        ManagedTxEffectLane(wire, clock=now),
        FakeConfigStore(None),
        TxAbortFence(),
        provider_generation=7,
        clock=now,
    )

    def key(operation: ActuationOperation, limit: float, **hook: Any) -> Any:
        if operation is _ON:
            return authority.start_ptt_submission(
                True, _OWNER, expires_at_monotonic=now() + limit, **hook
            )
        return authority.start_transmit_on_submission(
            expires_at_monotonic=now() + limit
        )

    yield SimpleNamespace(
        authority=authority,
        wire=wire,
        clock=virtual_clock,
        now=now,
        key=key,
        intent=lambda: authority._state.intent.kind,  # noqa: SLF001
    )
    wire.free.set()
    await (await authority.submit_force_off()).wait_settlement()
    await authority.close()


@pytest.mark.parametrize("operation", [_ON, ActuationOperation.TRANSMIT_ON])
async def test_an_admitted_key_is_not_written_after_its_limit(
    link: SimpleNamespace, operation: ActuationOperation
) -> None:
    link.wire.free.clear()
    receipt = await link.key(operation, 0.5)
    assert receipt.outcome is ManagedTxOutcome.ACCEPTED
    await link.clock.elapse(0.6)
    link.wire.free.set()
    await link.clock.elapse(0)
    settled = await receipt.wait_settlement()
    assert settled.result is ActuationResult.REJECTED
    assert link.intent() is ManagedTxIntentKind.RX
    await link.clock.elapse(10)
    assert link.wire.written == [_OFF]


async def test_a_limit_that_passes_before_the_lane_takes_the_key_refuses_it(
    link: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stall() -> bool:
        monkeypatch.setattr(link.authority, "_clock", lambda: link.now() + 1.0)
        return True

    receipt = await link.key(_ON, 0.5, before_on=stall)
    settled = await receipt.wait_settlement()
    assert settled.result is ActuationResult.REJECTED
    assert link.intent() is ManagedTxIntentKind.RX
    await link.clock.elapse(10)
    assert link.wire.written == [_OFF]


@pytest.mark.parametrize("operation", [_ON, ActuationOperation.TRANSMIT_ON])
async def test_a_key_written_in_time_outlives_its_limit(
    link: SimpleNamespace, operation: ActuationOperation
) -> None:
    receipt = await link.key(operation, 0.5)
    settled = await receipt.wait_settlement()
    assert settled.result is ActuationResult.ACCEPTED
    await link.clock.elapse(10)
    assert link.intent() is not ManagedTxIntentKind.RX
    assert link.wire.written == [operation]


async def test_an_answer_after_the_limit_still_accepts_a_key_sent_in_time(
    link: SimpleNamespace,
) -> None:
    link.wire.answered.clear()
    receipt = await link.key(_ON, 0.5)
    await link.clock.elapse(0.6)
    link.wire.answered.set()
    settled = await receipt.wait_settlement()
    assert settled.result is ActuationResult.ACCEPTED
    assert link.intent() is ManagedTxIntentKind.PTT
    assert link.wire.written == [_ON]


async def test_a_press_that_expires_at_the_write_is_answered_as_refused(
    desk: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    now, wire = asyncio.get_running_loop().time, _Wire()
    monkeypatch.setattr(desk.authority, "_clock", now)
    monkeypatch.setattr(desk.authority, "_lane", ManagedTxEffectLane(wire, clock=now))
    web = desk.web("web-a")
    await web.receive("ptt_on")
    await desk.clock.elapse(9.5)
    wire.free.clear()
    worker = web.start_worker()
    await desk.clock.elapse(0.6)
    assert web.replies == []
    wire.free.set()
    await desk.clock.elapse(0)
    await worker
    assert _ON not in wire.written
    assert [reply["ok"] for reply in web.replies] == [False]
    assert desk.holder() is None
    await (await desk.authority.submit_force_off()).wait_settlement()
    assert wire.written == [_OFF]


async def test_a_key_refused_at_receipt_stays_refused(
    desk: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse = Mock(side_effect=ControllerError("controller_required"))
    controller = SimpleNamespace(mode="local", capture=refuse)
    monkeypatch.setattr(desk.authority, "_controller", controller)
    key = desk.authority.receive_key(TxChannel(_OWNER))
    controller.capture = Mock()
    with pytest.raises(ControllerError, match="controller_required"):
        desk.authority.start_ptt_submission(True, _OWNER, key=key)
    controller.capture.assert_not_called()
    desk.authority.drop_key(key)


@pytest.mark.parametrize("release_from", ["web", "cat"])
async def test_every_short_order_of_two_channels_and_a_release(
    desk: SimpleNamespace, release_from: str
) -> None:
    """A press keys when dispatched, unless a release came after its receipt."""
    channels = [desk.web("web-a"), desk.web("web-b")]
    releaser, cat = desk.web("web-c"), desk.cat()
    steps = ["press-0", "press-1", "dispatch-0", "dispatch-1", "release"]
    for order in itertools.product(steps, repeat=4):
        waiting: set[int] = set()
        held = False
        for step in order:
            kind, _, index = step.partition("-")
            if kind == "press":
                await channels[int(index)].receive("ptt_on")
                waiting.add(int(index))
            elif kind == "dispatch":
                await channels[int(index)].dispatch()
                held = held or int(index) in waiting
                waiting.discard(int(index))
            else:
                if release_from == "cat":
                    await cat.send("T 0")
                else:
                    await releaser.receive("ptt_off")
                held = False
                waiting.clear()
            assert (desk.holder() == _OWNER) is held, (order, step)
        await (await desk.authority.submit_force_off()).wait_settlement()
        for channel in channels:
            await channel.dispatch()
        assert desk.holder() is None, order


@pytest.fixture
async def tci(virtual_clock: VirtualClock) -> AsyncIterator[SimpleNamespace]:
    """A real TCI session loop and adapter behind a command that can park."""
    handler, authority, lane, _queue = _seam()
    await _program_digu(handler)
    gate = asyncio.Event()
    on_command = handler.on_command

    async def parked(name: str, args: tuple[str, ...]) -> Any:
        if name == "vfo":
            await gate.wait()
        return await on_command(name, args)

    handler.on_command = parked
    server = cast(TciServer, SimpleNamespace(_fanout=lambda *_, **__: None))
    session = TciSession(
        handler.owner,
        asyncio.StreamReader(),
        cast(asyncio.StreamWriter, SimpleNamespace()),
        handler,
        server,
        virtual_clock,
    )
    session.finish = AsyncMock()  # type: ignore[method-assign]
    wire: asyncio.Queue[tuple[int, bytes]] = asyncio.Queue()
    transport_closed = session._conn._mark_closed  # noqa: SLF001
    session._conn = SimpleNamespace(recv=wire.get)  # type: ignore[assignment]  # noqa: SLF001
    loops = [
        asyncio.create_task(session._reader_loop()),  # noqa: SLF001
        asyncio.create_task(session._dispatch_loop()),  # noqa: SLF001
    ]

    async def receive(line: str) -> None:
        wire.put_nowait((WS_OP_TEXT, line.encode()))
        await virtual_clock.elapse(0)

    yield SimpleNamespace(
        authority=authority,
        lane=lane,
        gate=gate,
        clock=virtual_clock,
        receive=receive,
        transport_closed=transport_closed,
        operations=lambda: [effect.operation for effect in lane.effects],
    )
    gate.set()
    await virtual_clock.elapse(0)
    for loop in loops:
        loop.cancel()
    await asyncio.gather(*loops, return_exceptions=True)
    await (await authority.submit_force_off()).wait_settlement()
    await authority.close()


async def test_tci_release_does_not_wait_for_a_parked_command(
    tci: SimpleNamespace,
) -> None:
    await tci.receive("trx:0,true;")
    assert tci.operations() == [_ON]
    await tci.receive("vfo:0,0,14074000;")
    await tci.receive("trx:0,false;")
    assert not tci.gate.is_set()
    assert tci.operations() == [_ON, _OFF]


async def test_forced_release_revokes_a_received_tci_key(tci: SimpleNamespace) -> None:
    await tci.receive("vfo:0,0,14074000;")
    await tci.receive("trx:0,true;")
    await (await tci.authority.submit_force_off()).wait_settlement()
    tci.gate.set()
    await tci.clock.elapse(0)
    assert _ON not in tci.operations()


async def test_a_tci_close_ends_the_transmission_before_its_tasks_are_joined(
    tci: SimpleNamespace,
) -> None:
    await tci.receive("trx:0,true;")
    await tci.receive("vfo:0,0,14074000;")
    tci.transport_closed()
    assert tci.authority.tx_holder_nowait() is None
    await tci.clock.elapse(0)
    assert not tci.gate.is_set()
    assert tci.operations() == [_ON, _OFF]
    await tci.receive("trx:0,true;")
    tci.gate.set()
    await tci.clock.elapse(0)
    assert tci.operations() == [_ON, _OFF]


async def test_tci_release_revokes_the_key_received_before_it(
    tci: SimpleNamespace,
) -> None:
    await tci.receive("vfo:0,0,14074000;")
    await tci.receive("trx:0,true;")
    await tci.receive("trx:0,false;")
    tci.gate.set()
    await tci.clock.elapse(0)
    assert _ON not in tci.operations()
