from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from _helpers import wrap_civ_in_udp
from tx_observation_fakes import (
    ScriptedCivLink,
    ScriptedLanTransport,
    civ_transmit_state_reply,
)

from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.icom7610 import Icom7610SerialRadio
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.backends.icom7610.drivers.serial_session import SerialCivTransport
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.commands.commander import IcomCommander
from rigplane.core.civ import (
    PTT_REPLY_QUIESCENCE_S,
    PttReplyLedger,
    is_directed_ptt_reply,
    request_key_from_frame,
)
from rigplane.core.exceptions import CommandError, TimeoutError
from rigplane.core.state_store import StateStore
from rigplane.core.transport import IcomTransport
from rigplane.core.tx_observation import ObservedPtt
from rigplane.diagnostics.contributors.radio import RadioContributor
from rigplane.diagnostics.contributors import radio as radio_reports
from rigplane.runtime import _civ_rx
from rigplane.runtime.managed_tx_authority import (
    ATTEMPT_TIMEOUT_S,
    RETRY_DELAY_S,
    SHUTDOWN_RELEASE_ATTEMPTS,
    ShutdownResult,
)
from rigplane.runtime.managed_tx_composition import ManagedTxComposition
from rigplane.runtime.managed_tx_state import (
    ActuationOperation,
    ActuationResult,
    EffectToken,
)
from rigplane.runtime.radio import CoreRadio, IcomRadio
from rigplane.testing.timing import VirtualClock
from rigplane.web.managed_tx_view import build_managed_tx_view

from rigplane_testkit.serial import CivSerialFake


class _LanTransport(ScriptedLanTransport, IcomTransport):
    pass


def _request():
    return parse_civ_frame(build_civ_frame(0x98, CONTROLLER_ADDR, 0x1C, sub=0))


def _reply(shape="rx"):
    return parse_civ_frame(civ_transmit_state_reply(shape, 0x98))


@pytest.mark.parametrize(
    "shape,valid",
    [
        ("rx", True),
        ("tx_cat", True),
        ("broadcast", False),
        ("unmapped", False),
        ("misaddressed", False),
        ("setter_echo", False),
        ("ack", False),
    ],
)
def test_directed_shape_and_controller_address(shape, valid):
    assert CONTROLLER_ADDR == 0xE0
    assert is_directed_ptt_reply(_reply(shape), 0x98) is valid
    for data in (b"", b"\x02"):
        frame = parse_civ_frame(build_civ_frame(0xE0, 0x98, 0x1C, sub=0, data=data))
        assert not is_directed_ptt_reply(frame, 0x98)


def test_fifo_identity_orphan_and_writes():
    now = [0.0]
    ledger = PttReplyLedger(clock=lambda: now[0], answer_window=2)
    assert PTT_REPLY_QUIESCENCE_S == 2.0
    assert ledger.lifetime == 4.0
    a, b = ledger.note_dispatch(_request()), ledger.note_dispatch(_request())
    ledger.note_written(b)
    reply = _reply()
    assert ledger.note_reply(reply) is a and a.answered_by is reply
    assert a.dispatched_at is None
    assert not ledger.eligible()
    ledger.note_written(a)
    ledger.discard(a)
    assert ledger.owed_count == 1 and ledger.orphan_count == 0
    assert ledger.note_reply(reply) is b and b.answered_by is reply
    assert ledger.eligible() and ledger.quarantine_until == 0
    assert ledger.note_reply(reply) is None
    assert ledger.orphan_count == 1 and ledger.quarantine_until == 2
    assert not ledger.eligible()
    now[0] = 2
    assert ledger.eligible()
    for shape in ("rx", "tx_cat", "ack"):
        assert ledger.note_dispatch(_reply(shape)) is None
    assert ledger.owed_count == 0


@pytest.mark.parametrize(
    "radio_cls,model",
    [(Icom7610SerialRadio, "IC-7610"), (Ic7300SerialRadio, "IC-7300")],
)
async def test_serial_reply_during_drain(radio_cls, model, monkeypatch):
    fake = CivSerialFake(model=model)
    entered, release, received = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release.set()

    async def opener():
        reader, writer = await fake.open_serial_connection()
        drain = writer.drain

        async def gated_drain():
            await drain()
            if not release.is_set():
                entered.set()
                await release.wait()

        monkeypatch.setattr(writer, "drain", gated_drain)
        return reader, writer

    link = SerialCivLink(device="civ-serial-fake", open_serial_connection=opener)
    radio = radio_cls(
        device="civ-serial-fake", civ_link=link, _enumerate_serial_ports_fn=lambda: []
    )
    task = None
    try:
        await radio.connect()
        assert radio.connected
        ledger = radio._civ_runtime._ptt_reply_ledger
        pay_owed = ledger.pay_owed

        def account_reply(frame):
            entry = pay_owed(frame)
            received.set()
            return entry

        monkeypatch.setattr(ledger, "pay_owed", account_reply)
        release.clear()
        task = asyncio.create_task(radio.read_transmit_state())
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(received.wait(), 1)
        assert not task.done()
        release.set()
        reading = await asyncio.wait_for(task, 1)
        assert reading.verified_readback and reading.value is False
        assert reading.failure is None
        assert ledger.owed_count == ledger.orphan_count == 0
        assert ledger.quarantine_until == 0 and ledger.eligible()
    finally:
        release.set()
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await radio.disconnect()


@pytest.mark.parametrize("age,owed", [(3.999, 1), (4.0, 1), (4.001, 0)])
@pytest.mark.parametrize("operation", ["eligible", "dispatch", "reply"])
def test_expiry_is_strict_and_has_no_answer(age, owed, operation):
    now = [0.0]
    ledger = PttReplyLedger(clock=lambda: now[0], answer_window=2)
    entry = ledger.note_dispatch(_request())
    ledger.note_written(entry)
    now[0] = age
    if operation == "dispatch":
        ledger.note_dispatch(_request())
        assert ledger.owed_count == owed + 1
    elif operation == "reply":
        assert (ledger.note_reply(_reply()) is entry) is bool(owed)
        assert ledger.orphan_count == 1 - owed
    else:
        assert ledger.eligible() is (not owed)
        assert ledger.owed_count == owed
    if not owed or operation != "reply":
        assert entry.answered_by is None


@pytest.fixture
async def radio(monkeypatch):
    radio = IcomRadio("", model="IC-7610", timeout=0.03)
    radio._civ_transport = _LanTransport()
    radio._civ_transport.answer = "silence"
    radio._connected = True
    radio._civ_min_interval = 0
    monkeypatch.setattr(CoreRadio, "_PTT_READBACK_SETTLE_S", 0.001)
    try:
        yield radio
    finally:
        await radio._civ_runtime.stop_worker()
        if radio._civ_rx_task is not None:
            radio._civ_rx_task.cancel()
            await radio._civ_rx_task
        radio._connected = False


async def _inject(radio, shape="rx", generation=None):
    frame = _reply(shape)
    await radio._civ_runtime._route_civ_frame(
        frame, generation=radio._civ_epoch if generation is None else generation
    )
    return frame


@pytest.mark.parametrize(
    "ending",
    [
        "valid",
        "malformed",
        "sink-removed",
        "timeout",
        "cancel",
        "none",
        "raise",
        "raise-wait",
        "raise-none",
        "foreign-radio",
        "foreign-controller",
    ],
)
async def test_poll_debt_outlives_waiters_and_sinks(radio, ending, monkeypatch):
    runtime = radio._civ_runtime
    raw = build_civ_frame(0x98, CONTROLLER_ADDR, 0x1C, sub=0)
    if ending.startswith("foreign"):
        raw = build_civ_frame(
            0x88 if ending == "foreign-radio" else 0x98,
            0xE1 if ending == "foreign-controller" else 0xE0,
            0x1C,
            sub=0,
        )
        await runtime.execute_civ_transaction(raw, expect="none")
        assert runtime._ptt_reply_ledger.eligible()
        assert (await radio.read_transmit_state()).failure != "not-quiescent"
        return
    if ending.startswith("raise"):

        async def broken(_packet):
            raise OSError("send failed")

        monkeypatch.setattr(radio._civ_transport, "send_tracked", broken)
        with pytest.raises(OSError):
            if ending == "raise-none":
                await runtime.execute_civ_transaction(raw, expect="none")
            else:
                await runtime.execute_civ_raw(raw, wait_response=ending == "raise-wait")
    elif ending == "none":
        await runtime.execute_civ_transaction(raw, expect="none")
    elif ending in ("timeout", "cancel"):
        task = asyncio.create_task(runtime.execute_civ_raw(raw))
        while not radio._civ_transport.sent_packets:
            await asyncio.sleep(0)
        if ending == "cancel":
            task.cancel()
        with pytest.raises(
            asyncio.CancelledError if ending == "cancel" else TimeoutError
        ):
            await task
    else:
        await runtime.execute_civ_raw(raw, wait_response=False)
        if ending == "sink-removed":
            radio._civ_request_tracker.expire_ack_sinks(answer_window=0.0)
        if ending == "malformed":
            for shape in (
                "unmapped",
                "broadcast",
                "setter_echo",
                "ack",
                "misaddressed",
            ):
                await _inject(radio, shape)
            for sender, data in ((0x88, b"\x00"), (0x98, b""), (0x98, b"\x02")):
                await runtime._route_civ_frame(
                    parse_civ_frame(
                        build_civ_frame(0xE0, sender, 0x1C, sub=0, data=data)
                    ),
                    generation=radio._civ_epoch,
                )
        assert runtime._ptt_reply_ledger.owed_count == 1
    ledger = runtime._ptt_reply_ledger
    assert ledger.owed_count == 1 and not ledger.eligible()
    assert (await radio.read_transmit_state()).failure == "not-quiescent"
    await _inject(radio)
    assert ledger.eligible() and ledger.quarantine_until == 0


@pytest.mark.parametrize(
    "queued,ending",
    [
        (False, "answer"),
        (True, "answer"),
        (True, "outer-timeout"),
        (True, "orphan"),
        (False, "pacing"),
        (False, "outer-sent"),
        (False, "broadcast"),
        (False, "unmapped"),
    ],
)
async def test_invocation_context_survives_queue_and_timeout(
    radio, monkeypatch, queued, ending
):
    runtime = radio._civ_runtime
    entered, release = asyncio.Event(), asyncio.Event()
    original = runtime.execute_civ_raw

    async def executor(frame, wait_response=True, *, is_current=None):
        entered.set()
        await release.wait()
        return await original(frame, wait_response, is_current=is_current)

    if queued:
        from rigplane.commands.commander import IcomCommander

        radio._commander = IcomCommander(executor)
        radio._commander.start()
    else:
        release.set()
    if ending == "pacing":
        radio._last_civ_send_monotonic = _civ_rx.time.monotonic()
        radio._civ_min_interval = 0.03
    if ending == "outer-sent":
        radio._civ_get_timeout = 1
    task = asyncio.create_task(radio.read_transmit_state())
    try:
        if queued:
            await asyncio.wait_for(entered.wait(), 1)
        if ending in ("orphan", "pacing"):
            if ending == "pacing":
                await asyncio.sleep(0)
            await _inject(radio)
            release.set()
            assert (await task).failure == "not-quiescent"
            assert not radio._civ_transport.sent_packets
        elif ending in ("broadcast", "unmapped"):
            while not radio._civ_transport.sent_packets:
                await asyncio.sleep(0)
            await _inject(radio, ending)
            assert (await task).failure == "unverifiable-provenance"
            assert runtime._ptt_reply_ledger.owed_count == 1
        elif ending == "outer-sent":
            assert (await task).failure == "timeout"
            assert runtime._ptt_reply_ledger.owed_count == 1
        elif ending == "outer-timeout":
            assert (await task).failure == "timeout"
            release.set()
            await asyncio.sleep(0)
            assert runtime._ptt_reply_ledger.owed_count == 0
        else:
            release.set()
            while not radio._civ_transport.sent_packets:
                await asyncio.sleep(0)
            await runtime.execute_civ_raw(
                build_civ_frame(0x98, 0xE0, 0x1C, sub=0), False
            )
            frame = await _inject(radio)
            assert (await task).value is False
            assert runtime._ptt_reply_ledger.owed_count == 1
            await _inject(radio)
            assert runtime._ptt_reply_ledger.owed_count == 0
            assert frame is not None
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    "variant",
    [
        "zero",
        "scope",
        "echo",
        "boundary",
        "after-q",
        "mixed",
        "restart",
        "headers",
        "sparse",
        "beyond-lifetime",
        "serial",
    ],
)
async def test_pump_replay_cache(radio, monkeypatch, variant):
    runtime = radio._civ_runtime
    if variant == "serial":
        radio._civ_transport = SerialCivTransport(ScriptedCivLink())
        await radio._civ_transport._civ_link.connect()
    now = [0.0]
    monkeypatch.setattr(_civ_rx, "time", SimpleNamespace(monotonic=lambda: now[0]))
    runtime._ptt_ledger = PttReplyLedger(clock=lambda: now[0], answer_window=2)
    delivered, ready = [], asyncio.Event()
    sentinel = [b""]
    batches = [0]

    def raw(frame):
        delivered.append(frame)
        if frame == sentinel[0]:
            ready.set()

    monkeypatch.setattr(runtime, "deliver_raw_civ", raw)
    marker = build_civ_frame(0xE0, 0x98, 0x55)
    reply = civ_transmit_state_reply("rx", 0x98)
    payload = reply + marker if variant == "mixed" else reply
    packet = wrap_civ_in_udp(payload, seq=1 if variant == "sparse" else 0)

    async def pump(*packets):
        ready.clear()
        batches[0] += 1
        sentinel[0] = build_civ_frame(0xE0, 0x98, 0x55, data=bytes([batches[0]]))
        for pkt in (*packets, wrap_civ_in_udp(sentinel[0], seq=9)):
            if variant == "serial":
                radio._civ_transport._civ_link._replies.put_nowait(pkt[0x15:])
            else:
                radio._civ_transport.queue_response(pkt)
        runtime.start_pump()
        await asyncio.wait_for(ready.wait(), 1)
        await asyncio.sleep(0)

    if variant == "echo":
        echo = build_civ_frame(0x98, 0xE0, 0x1C, sub=0)
        await pump(wrap_civ_in_udp(echo, seq=0), wrap_civ_in_udp(echo, seq=0))
        assert delivered.count(echo) == 2
    a = runtime._ptt_reply_ledger.note_dispatch(_request())
    runtime._ptt_reply_ledger.note_written(a)
    await pump(packet)
    assert a.answered_by is not None
    if variant == "scope":
        scope = build_civ_frame(0xE0, 0x98, 0x27, sub=0, data=b"\x00\x00\x00")
        await pump(*(wrap_civ_in_udp(scope, seq=i) for i in range(300)))
    if variant in ("restart", "serial"):
        radio._civ_rx_task.cancel()
        await radio._civ_rx_task
        radio._civ_epoch += 1
        radio._civ_request_tracker.advance_generation()
        radio._civ_transport = (
            _LanTransport()
            if variant == "restart"
            else SerialCivTransport(ScriptedCivLink())
        )
        if variant == "serial":
            await radio._civ_transport._civ_link.connect()
    now[0] = {"boundary": 4.0, "after-q": 2.1, "beyond-lifetime": 4.001}.get(
        variant, 1.0
    )
    b = runtime._ptt_reply_ledger.note_dispatch(_request())
    runtime._ptt_reply_ledger.note_written(b)
    before = delivered.count(reply)
    mixed_before = delivered.count(marker)
    if variant == "headers":
        packet = wrap_civ_in_udp(reply, seq=0, sender_id=23)
    if variant == "sparse":
        await pump(*(wrap_civ_in_udp(reply, seq=i) for i in (32768, 65535)))
    sparse_before = delivered.count(reply)
    await pump(packet)
    if variant == "sparse":
        assert delivered.count(reply) == sparse_before
    accepted = variant in ("headers", "beyond-lifetime", "sparse", "serial")
    assert (b.answered_by is not None) is accepted
    if not accepted:
        assert delivered.count(reply) == before
        assert delivered.count(marker) == mixed_before
        now[0] = 4.001
        await pump(packet)
        assert b.answered_by is not None


@pytest.mark.parametrize("stale", [False, True])
async def test_reconnect_retains_debt_and_stale_generation_accounting(radio, stale):
    # The ledger alone: the epoch attribute and the tracker generation are
    # moved by hand here, below the runtime's own session boundary
    # (``CivRuntime.advance_generation``), which voids the old session's
    # debts -- see ``test_generation_advance_starts_a_new_ledger_session``.
    runtime = radio._civ_runtime
    a = runtime._ptt_reply_ledger.note_dispatch(_request())
    runtime._ptt_reply_ledger.note_written(a)
    radio._civ_epoch += 1
    radio._civ_request_tracker.advance_generation()
    assert (await radio.read_transmit_state()).failure == "not-quiescent"
    waiter = radio._civ_request_tracker.register_response(
        request_key_from_frame(_request())
    )
    radio._civ_request_tracker.mark_sent(0.0, futures=(waiter,))  # MOR-4384
    if stale:
        # MOR-5293: a reply of the dropped generation is an orphan before it
        # can pay any entry, so the debt stays owed for a reply this session
        # owes one to (before: the stale answer settled it).
        await _inject(radio, generation=radio._civ_epoch - 1)
        assert a.answered_by is None and not waiter.done()
        assert runtime._ptt_reply_ledger.orphan_count == 1
    radio._civ_transport = ScriptedLanTransport()
    radio._civ_transport.queue_response(
        wrap_civ_in_udp(civ_transmit_state_reply("rx", 0x98))
    )
    radio._civ_runtime.start_pump()
    assert await asyncio.wait_for(waiter, 1) is not None
    assert a.answered_by is not None
    if not stale:
        await _inject(radio)
    assert runtime._ptt_reply_ledger.orphan_count == 1
    assert not runtime._ptt_reply_ledger.eligible()


async def test_waiter_completion_charged_to_another_entry(radio):
    tracker = radio._civ_request_tracker
    earlier = tracker.register_response(request_key_from_frame(_request()))
    tracker.mark_sent(0.0, futures=(earlier,))  # MOR-4384: on the wire first
    reading = asyncio.create_task(radio.read_transmit_state())
    while not radio._civ_transport.sent_packets:
        await asyncio.sleep(0)
    ledger = radio._civ_runtime._ptt_reply_ledger
    ledger.note_written(ledger.note_dispatch(_request()))
    first = await _inject(radio)
    assert await earlier is first
    await _inject(radio)
    assert (await reading).failure == "unverifiable-provenance"


class _ScriptedWire:
    """What the radio answers each frame of a release, queued as it is sent.

    The unkey gets its FB unless ``answers`` says otherwise; the TX-state read
    is answered only from ``answers`` (the fixture's transport is silent).
    """

    def __init__(self, radio, monkeypatch):
        transport = radio._civ_transport
        addr = radio._radio_addr
        self.transport = transport
        self.unkey = bytes(radio._commands.ptt_off(to_addr=addr))
        self.key = bytes(radio._commands.ptt_on(to_addr=addr))
        self.query = build_civ_frame(addr, CONTROLLER_ADDR, 0x1C, sub=0)
        self.fb = build_civ_frame(CONTROLLER_ADDR, addr, 0xFB)
        self.rx = civ_transmit_state_reply("rx", addr)
        self.tx = civ_transmit_state_reply("tx_cat", addr)
        self.answers = {self.unkey: [self.fb]}
        self.seq = 100
        original = transport.send_tracked

        async def send_tracked(data, *, is_current=None):
            await original(data, is_current=is_current)
            for reply in self.answers.get(bytes(data)[0x15:], ()):
                self.seq += 1
                transport.queue_response(wrap_civ_in_udp(reply, seq=self.seq))

        monkeypatch.setattr(transport, "send_tracked", send_tracked)
        radio._commander = IcomCommander(radio._civ_runtime.execute_civ_raw)
        radio._commander.start()

    def sent(self, since=0):
        """The CI-V frames on the wire, from the ``since``-th one."""
        return self.transport.civ_wire()[since:]

    def release_frames(self, since=0):
        """The PTT writes and TX-state reads on the wire.

        The aborts a full release sends beside them (the CW stop) are left
        out.
        """
        return [
            frame
            for frame in self.sent(since)
            if frame in (self.unkey, self.key, self.query)
        ]


#: One clock step: how far a wait goes past the event it waits for.
_STEP_S = 0.003


async def _settled(clock: VirtualClock, awaitable, *, step=_STEP_S, rounds=600):
    """Await ``awaitable`` on a virtual clock, advancing it until it is done."""
    pending = asyncio.ensure_future(awaitable)
    for _ in range(rounds):
        await clock.elapse(step)
        if pending.done():
            return pending.result()
    pending.cancel()
    await asyncio.gather(pending, return_exceptions=True)
    raise AssertionError(f"still pending at virtual time {clock.now}")


async def _release(radio, clock: VirtualClock | None = None):
    """One release attempt, as the authority's effect lane would make it."""
    actuation = radio.actuate(
        EffectToken(7, 3, "ptt-ledger"),
        ActuationOperation.FORCE_RECEIVE,
        is_current=lambda: True,
    )
    if clock is None:
        return await asyncio.wait_for(actuation, 2)
    return await _settled(clock, actuation)


def test_session_boundary_leaves_the_old_debt_unpaid_and_closed_until_expiry():
    now = [0.0]
    ledger = PttReplyLedger(clock=lambda: now[0], answer_window=2)
    lost = ledger.note_dispatch(_request())
    ledger.note_written(lost)
    unwritten = ledger.note_dispatch(_request())
    now[0] = 1.0
    ledger.note_session_boundary()
    assert ledger.owed_count == 0 and not ledger.eligible()
    # Closed no shorter than the dropped debts' own expiry (1.0 + 4.0).
    now[0] = 4.9
    assert not ledger.eligible()
    now[0] = 5.0
    assert ledger.eligible()
    # A late answer to the old session's read is an orphan, never a payment.
    assert ledger.note_reply(_reply()) is None and lost.answered_by is None
    assert ledger.orphan_count == 1 and not ledger.eligible()
    assert unwritten.answered_by is None


async def test_generation_advance_starts_a_new_ledger_session(radio, caplog):
    """MOR-5293: one read lost with a dropped session must not leave every
    later reply one read behind (the ledger then never turns quiescent)."""
    caplog.set_level(logging.INFO, logger="rigplane.runtime._civ_rx")
    runtime = radio._civ_runtime
    ledger = runtime._ptt_reply_ledger
    lost = ledger.note_dispatch(_request())
    ledger.note_written(lost)
    runtime._ptt_reply_packets[b"old-session-packet"] = 0.0
    epoch = radio._civ_epoch
    runtime.advance_generation("test")
    assert radio._civ_epoch == epoch + 1
    # The replay cache is not a debt: a duplicate packet outlives the session
    # it was first seen in (test_the_replay_cache_outlives_the_session_boundary).
    assert list(runtime._ptt_reply_packets) == [b"old-session-packet"]
    assert ledger.owed_count == 0 and not ledger.eligible()
    await _inject(radio)
    assert lost.answered_by is None and ledger.orphan_count == 1
    # The late answer is not dropped in silence: one line, the reply's key
    # only, at INFO.
    orphans = [
        record
        for record in caplog.records
        if record.getMessage().startswith("civ.ptt_reply.orphan")
    ]
    assert [record.levelno for record in orphans] == [logging.INFO]
    assert [record.getMessage() for record in orphans] == [
        "civ.ptt_reply.orphan key=%s stale_generation=False"
        % request_key_from_frame(_reply())
    ]
    # The new session's reads pay their own entries.
    first = ledger.note_dispatch(_request())
    ledger.note_written(first)
    assert ledger.note_reply(_reply()) is first
    second = ledger.note_dispatch(_request())
    ledger.note_written(second)
    assert ledger.note_reply(_reply()) is second
    assert ledger.owed_count == 0


@pytest.mark.parametrize("echoing", [True, False], ids=["echoing", "non-echoing"])
async def test_release_confirms_on_its_own_readback_not_on_the_write_echo(
    radio, monkeypatch, echoing
):
    """MOR-5467: an echoing radio answers the unkey with the write's own
    ``1C 00`` frame, byte-identical to a TX-state read answer.

    The echo claims the write through the request tracker; it pays and
    orphans nothing in the PTT ledger, so the release readback goes out
    and confirms on the radio's own answer to it. A non-echoing radio
    (plain FB) confirms the same way.
    """
    wire = _ScriptedWire(radio, monkeypatch)
    wire.answers[wire.unkey] = [wire.rx if echoing else wire.fb]
    wire.answers[wire.query] = [wire.rx]
    radio._civ_runtime.start_pump()
    assert await _release(radio) is ActuationResult.ACCEPTED
    assert wire.sent() == [wire.unkey, wire.query]
    ledger = radio._civ_runtime._ptt_reply_ledger
    assert ledger.orphan_count == 0 and ledger.eligible()


async def test_echoing_release_without_a_read_answer_stays_unconfirmed(
    radio, monkeypatch
):
    """MOR-5467: the write echo alone never settles a release.

    The radio echoes the unkey but never answers the readback read: the
    read still goes out (the echo did not quarantine it), and the release
    stays unconfirmed.
    """
    wire = _ScriptedWire(radio, monkeypatch)
    wire.answers[wire.unkey] = [wire.rx]
    wire.answers[wire.query] = []
    radio._civ_runtime.start_pump()
    assert await _release(radio) is ActuationResult.UNCERTAIN
    assert wire.sent() == [wire.unkey, wire.query]
    assert radio._civ_runtime._ptt_reply_ledger.orphan_count == 0


async def test_echoing_release_with_a_tx_read_answer_stays_unconfirmed(
    radio, monkeypatch
):
    """MOR-5467: after the write echo, a read answer saying TX (``01``)
    does not confirm the release."""
    wire = _ScriptedWire(radio, monkeypatch)
    wire.answers[wire.unkey] = [wire.rx]
    wire.answers[wire.query] = [wire.tx]
    radio._civ_runtime.start_pump()
    assert await _release(radio) is ActuationResult.UNCERTAIN
    assert wire.sent() == [wire.unkey, wire.query]
    assert radio._civ_runtime._ptt_reply_ledger.orphan_count == 0


def test_a_write_echo_is_an_orphan_while_a_lapsed_answer_can_arrive():
    """MOR-5467: an expired or dropped debt's answer can still arrive and
    carries the write echo's bytes, so one echo after it stays an orphan."""
    now = [0.0]
    ledger = PttReplyLedger(clock=lambda: now[0], answer_window=2)
    assert ledger.note_unowed_reply(write_echo=True) is False
    assert ledger.orphan_count == 0 and ledger.eligible()
    ledger.note_written(ledger.note_dispatch(_request()))
    now[0] = 4.001
    assert ledger.pay_owed(_reply()) is None
    assert ledger.note_unowed_reply(write_echo=True) is True
    assert ledger.orphan_count == 1 and not ledger.eligible()
    assert ledger.note_unowed_reply(write_echo=True) is False
    ledger.note_written(ledger.note_dispatch(_request()))
    ledger.note_session_boundary()
    assert ledger.note_unowed_reply(write_echo=True) is True
    assert ledger.note_unowed_reply(write_echo=True) is False
    assert ledger.orphan_count == 2


async def test_an_expired_reads_late_answer_is_not_taken_for_the_unkey_echo(
    radio, monkeypatch
):
    """MOR-5467 review: a TX-state read's debt expired, then its RX answer
    arrives while the unkey waits. It may be the unkey's echo or that late
    answer; if it were the answer, the real echo would arrive during the
    readback and pay it although the radio never answered the read. The
    frame stays an orphan, so the readback is refused and the release is
    unconfirmed. Once that quarantine passes, the echoing radio confirms."""
    runtime = radio._civ_runtime
    now = [0.0]
    runtime._ptt_ledger = ledger = PttReplyLedger(
        clock=lambda: now[0], answer_window=radio._civ_get_timeout
    )
    ledger.note_written(ledger.note_dispatch(_request()))
    now[0] = ledger.lifetime + 0.001
    wire = _ScriptedWire(radio, monkeypatch)
    # The late answer reaches us while the unkey waits; the unkey's own
    # echo, byte-identical, only while the readback would be pending.
    wire.answers[wire.unkey] = [wire.rx]
    wire.answers[wire.query] = [wire.rx]
    runtime.start_pump()
    assert await _release(radio) is ActuationResult.UNCERTAIN
    assert wire.sent() == [wire.unkey]
    assert ledger.orphan_count == 1 and not ledger.eligible()
    # Past the quarantine, with nothing late left to arrive.
    now[0] += ledger.lifetime
    wire.answers[wire.query] = [wire.rx]
    assert await _release(radio) is ActuationResult.ACCEPTED
    assert wire.sent() == [wire.unkey, wire.unkey, wire.query]
    assert ledger.orphan_count == 1 and ledger.eligible()


@pytest.mark.parametrize("echoing", [True, False], ids=["echoing", "non-echoing"])
async def test_an_owed_reads_late_answer_pays_its_debt_not_the_unkey(
    radio, monkeypatch, echoing
):
    """MOR-5467 review: a TX-state read is still owed (its waiter is gone)
    when its RX answer arrives during the unkey. The answer pays that debt
    and never claims the unkey as its echo, so the readback goes out and
    confirms on the radio's own answer, echoing radio or not."""
    runtime = radio._civ_runtime
    ledger = runtime._ptt_reply_ledger
    owed = ledger.note_dispatch(_request())
    ledger.note_written(owed)
    wire = _ScriptedWire(radio, monkeypatch)
    wire.answers[wire.unkey] = [wire.rx, wire.rx if echoing else wire.fb]
    wire.answers[wire.query] = [wire.rx]
    runtime.start_pump()
    assert await _release(radio) is ActuationResult.ACCEPTED
    assert wire.sent() == [wire.unkey, wire.query]
    assert owed.answered_by == _reply()
    assert ledger.orphan_count == 0 and ledger.eligible()


@pytest.mark.parametrize(
    ("moment", "tx_state_read", "expected"),
    [
        ("before-unkey", True, ActuationResult.UNCERTAIN),
        ("in-ack-window", True, ActuationResult.UNCERTAIN),
        ("in-read-window", True, ActuationResult.UNCERTAIN),
        ("before-unkey", False, ActuationResult.ACCEPTED),
        ("in-ack-window", False, ActuationResult.ACCEPTED),
    ],
)
async def test_a_late_answer_of_a_dropped_session_never_cancels_or_replaces_the_unkey(
    radio, monkeypatch, caplog, moment, tx_state_read, expected
):
    """MOR-5293: a read lost with a dropped session is answered late.

    The answer is owed nothing on the new session: it is an orphan, logged
    and quarantined. Whatever that does to the readback, it neither cancels
    the current session's unkey nor replaces it or its own answer: the unkey
    goes out once, unchanged, and its FB is the unkey's.
    """
    caplog.set_level(logging.INFO, logger="rigplane.runtime._civ_rx")
    runtime = radio._civ_runtime
    now = [0.0]
    runtime._ptt_ledger = ledger = PttReplyLedger(
        clock=lambda: now[0], answer_window=radio._civ_get_timeout
    )
    if not tx_state_read:
        radio._profile = replace(
            radio._profile,
            command_names=radio._profile.command_names - {"get_transceiver_status"},
        )
    wire = _ScriptedWire(radio, monkeypatch)
    transport, unkey, query = wire.transport, wire.unkey, wire.query
    late, rx, fb, answers = wire.tx, wire.rx, wire.fb, wire.answers

    async def release() -> ActuationResult:
        return await _release(radio)

    # The old session: one TX-state read on the wire, never answered.
    lost = ledger.note_dispatch(_request())
    ledger.note_written(lost)
    old_epoch = radio._civ_epoch
    runtime.advance_generation("test")
    assert ledger.owed_count == 0 and not ledger.eligible()
    if moment == "before-unkey":
        # The old receive pump routes one last frame after the boundary,
        # before the new session's own pump is up.
        await _inject(radio, "tx_cat", generation=old_epoch)
    # The new session's receive pump, on the new generation.
    runtime.start_pump()
    sent = len(transport.sent_packets)

    if moment == "in-ack-window":
        # The answer reaches the wire while the unkey waits for its FB.
        answers[unkey] = [late, fb]
    elif moment == "in-read-window":
        # Later than the dropped read's whole lifetime: the new session's
        # own readback is on the wire by then.
        now[0] = ledger.lifetime
        assert ledger.eligible()
        answers[query] = [late]

    assert await release() is expected
    # The unkey went out exactly once and unchanged; a refused readback sends
    # nothing. The late answer settled no ACK waiter: the unkey's FB is its own.
    assert transport.civ_wire()[sent:] == [unkey] + (
        [query] if moment == "in-read-window" else []
    )
    assert radio._civ_request_tracker.snapshot_stats()["ack_orphans"] == 0
    assert lost.answered_by is None
    orphans = [
        record
        for record in caplog.records
        if record.getMessage().startswith("civ.ptt_reply.orphan")
    ]
    if moment == "in-read-window":
        # Beyond the quarantine the late answer pays the readback's own entry
        # and reads TX: unconfirmed, never accepted on it.
        assert orphans == [] and ledger.orphan_count == 0
    else:
        # Not dropped in silence: one INFO line, the reply's key only.
        assert len(orphans) == 1
        assert [record.levelno for record in orphans] == [logging.INFO]
        assert orphans[0].getMessage() == (
            "civ.ptt_reply.orphan key=%s stale_generation=%s"
            % (request_key_from_frame(parse_civ_frame(late)), moment == "before-unkey")
        )
        assert ledger.orphan_count == 1 and not ledger.eligible()

    # Past every quarantine the next attempt confirms RX as usual: the radio
    # now answers the readback itself, and nothing else arrives.
    now[0] += ledger.lifetime
    assert ledger.eligible()
    answers.clear()
    answers[unkey] = [fb]
    if tx_state_read:
        answers[query] = [rx]
    sent = len(transport.sent_packets)
    assert await release() is ActuationResult.ACCEPTED
    assert transport.civ_wire()[sent:] == ([unkey, query] if tx_state_read else [unkey])


@pytest.mark.timeout(10)
async def test_an_early_orphan_does_not_shorten_the_quarantine(virtual_clock):
    """MOR-5293 P0-A: an orphan used to overwrite the quarantine deadline.

    A session boundary closes the ledger until each debt it dropped would
    have expired. An orphan arriving before that has a shorter quarantine of
    its own and used to move the deadline back, so a release readback could
    start early.
    """
    ledger = PttReplyLedger(clock=virtual_clock, answer_window=2)
    lost = ledger.note_dispatch(_request())
    ledger.note_written(lost)
    start = virtual_clock.now
    await virtual_clock.elapse(1.0)
    ledger.note_session_boundary()
    assert ledger.quarantine_until == start + 4.0
    await virtual_clock.elapse(0.5)
    assert ledger.note_reply(_reply()) is None and lost.answered_by is None
    assert ledger.quarantine_until == start + 4.0
    await virtual_clock.elapse(2.4)
    assert not ledger.eligible()
    await virtual_clock.elapse(0.2)
    assert ledger.eligible()
    # A plain orphan still quarantines for its own quiescence, no longer.
    assert ledger.note_reply(_reply()) is None
    assert ledger.quarantine_until == virtual_clock.now + PTT_REPLY_QUIESCENCE_S


@pytest.mark.timeout(20)
async def test_an_early_orphan_does_not_let_the_release_read_start_early(
    radio, monkeypatch, virtual_clock
):
    """MOR-5293 P0-A, on the release path.

    A session is replaced while its read is unanswered. The old session then
    answers late (an orphan) and still owes a stale RX answer. The orphan
    used to shorten the quarantine, so the release readback went out before
    the dropped read had expired, and the stale RX answer accepted the
    release while the radio was keyed.
    """
    clock = virtual_clock
    runtime = radio._civ_runtime
    runtime._ptt_ledger = ledger = PttReplyLedger(clock=clock, answer_window=2)
    wire = _ScriptedWire(radio, monkeypatch)
    # The old session: one TX-state read on the wire, never answered.
    lost = ledger.note_dispatch(_request())
    ledger.note_written(lost)
    start = clock.now
    await clock.elapse(1.0)
    runtime.advance_generation("test")
    runtime.start_pump()
    assert ledger.quarantine_until == start + 4.0
    # The release is refused as not-quiescent: the unkey goes out, no read.
    assert await _release(radio, clock) is ActuationResult.UNCERTAIN
    assert wire.sent() == [wire.unkey]
    # An early orphan: a late answer to the dropped read.
    await clock.elapse(0.5)
    await _inject(radio, "tx_cat")
    assert ledger.quarantine_until == start + 4.0 and ledger.orphan_count == 1
    # What the old session still owes is a stale RX answer; the radio is keyed.
    wire.answers[wire.query] = [wire.rx]
    await clock.elapse(2.4)
    assert await _release(radio, clock) is ActuationResult.UNCERTAIN
    assert wire.sent() == [wire.unkey] * 2
    # Past the quarantine the read goes out and verifies against what the
    # radio answers now: TX, unconfirmed; RX, accepted.
    wire.answers[wire.query] = [wire.tx]
    await clock.elapse(0.2)
    assert await _release(radio, clock) is ActuationResult.UNCERTAIN
    assert wire.sent() == [wire.unkey] * 3 + [wire.query]
    wire.answers[wire.query] = [wire.rx]
    assert await _release(radio, clock) is ActuationResult.ACCEPTED
    assert wire.sent() == [wire.unkey] * 3 + [wire.query, wire.unkey, wire.query]


@pytest.mark.timeout(10)
async def test_the_replay_cache_outlives_the_session_boundary(
    radio, monkeypatch, virtual_clock
):
    """MOR-5293 P0-B: ``advance_generation`` used to clear the packet cache.

    A UDP packet the radio sends twice is routed once, then remembered until
    its own lifetime ends. Clearing that at a session change let the delayed
    duplicate through on the new session, where it could pay a read owed
    there.
    """
    clock = virtual_clock
    runtime = radio._civ_runtime
    monkeypatch.setattr(_civ_rx, "time", SimpleNamespace(monotonic=clock))
    runtime._ptt_ledger = ledger = PttReplyLedger(clock=clock, answer_window=2)
    delivered = []
    monkeypatch.setattr(runtime, "deliver_raw_civ", delivered.append)
    reply = civ_transmit_state_reply("rx", 0x98)
    packet = wrap_civ_in_udp(reply, seq=0)

    async def receive():
        radio._civ_transport.queue_response(packet)
        await clock.elapse(0)

    runtime.start_pump()
    await receive()
    assert delivered == [reply] and len(runtime._ptt_reply_packets) == 1
    assert ledger.orphan_count == 1  # routed once: nobody owed it
    # The session is replaced while the packet is still within its lifetime.
    await clock.elapse(1.0)
    radio._civ_rx_task.cancel()
    await asyncio.gather(radio._civ_rx_task, return_exceptions=True)
    runtime.advance_generation("test")
    fresh = ledger.note_dispatch(_request())
    ledger.note_written(fresh)
    runtime.start_pump()
    # The delayed duplicate: dropped again, it pays nothing.
    await receive()
    assert fresh.answered_by is None and ledger.orphan_count == 1
    assert delivered == [reply]
    # Once the duplicate's own lifetime has passed, the same bytes are a new
    # reply and pay the read owed now.
    await clock.elapse(3.001)
    await receive()
    assert fresh.answered_by == parse_civ_frame(reply)
    assert delivered == [reply, reply]


async def _by(clock, condition, *, step=0.002, rounds=600):
    """Advance a virtual clock until ``condition()`` holds."""
    for _ in range(rounds):
        if condition():
            return
        await clock.elapse(step)
    raise AssertionError(f"not reached by virtual time {clock.now}")


@pytest.mark.parametrize("stale_answer", ["rx", "tx_cat"])
@pytest.mark.timeout(20)
async def test_a_stale_generation_reply_pays_no_entry_of_the_new_session(
    radio, monkeypatch, caplog, virtual_clock, stale_answer
):
    """MOR-5293 Q4: a reply of the dropped session is an orphan first.

    Owed-reply accounting used to run before the generation check, so a
    stale-generation reply arriving while the new session owed a read took
    that read's answer's place: the ledger then turned quiescent with the
    read still unanswered, and every later reply was one read behind.
    """
    caplog.set_level(logging.INFO, logger="rigplane.runtime._civ_rx")
    clock = virtual_clock
    runtime = radio._civ_runtime
    runtime._ptt_ledger = ledger = PttReplyLedger(
        clock=clock, answer_window=radio._civ_get_timeout
    )
    wire = _ScriptedWire(radio, monkeypatch)
    lost = ledger.note_dispatch(_request())
    ledger.note_written(lost)
    old_epoch = radio._civ_epoch
    runtime.advance_generation("test")
    assert ledger.owed_count == 0 and not ledger.eligible()
    # Past the dropped read's whole lifetime the new session may read again.
    await clock.elapse(ledger.lifetime + 0.01)
    assert ledger.eligible()
    runtime.start_pump()
    # The new session's release: the unkey on the wire, its readback owed and
    # never answered by the radio.
    wire.answers[wire.query] = []
    actuation = asyncio.ensure_future(
        radio.actuate(
            EffectToken(7, 3, "ptt-ledger"),
            ActuationOperation.FORCE_RECEIVE,
            is_current=lambda: True,
        )
    )
    await _by(clock, lambda: wire.sent()[-1:] == [wire.query])
    (owed,) = ledger._owed
    assert owed is not lost
    # The old receive pump routes one last frame: the dropped read's answer.
    stale = parse_civ_frame(civ_transmit_state_reply(stale_answer, radio._radio_addr))
    await runtime._route_civ_frame(stale, generation=old_epoch)
    assert ledger.owed_count == 1 and owed.answered_by is None
    assert not ledger.eligible()
    assert [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("civ.ptt_reply.orphan")
    ] == [
        "civ.ptt_reply.orphan key=%s stale_generation=True"
        % request_key_from_frame(stale)
    ]
    # Nothing answers the readback: the release is unconfirmed, never
    # accepted on the stale reply, and the unkey was neither cancelled nor
    # replaced.
    assert await _settled(clock, actuation) is ActuationResult.UNCERTAIN
    assert wire.sent() == [wire.unkey, wire.query]
    assert radio._civ_request_tracker.snapshot_stats()["ack_orphans"] == 0
    assert ledger.owed_count == 1 and owed.answered_by is None


#: The retry delay of the authorities built here. Not a multiple of the
#: receive pump's 0.2 s ``receive_packet`` timeout nor of the clock steps
#: below: a retry deadline that another timer lands within 1 ns of is fired
#: by the loop a hair before the authority's clock reaches it, and the
#: scheduler, finding nothing due, re-arms zero-length timers until the clock
#: moves, which a frozen virtual clock never does. Real clocks move on.
_RETRY_S = RETRY_DELAY_S / 2


async def _owed_release(clock, authority):
    """A release the radio never verifies: owed, with its retry armed.

    Returns the virtual time its attempt settled at, to one clock step.
    """
    submission = await authority.submit_force_off()
    assert await _settled(clock, submission.wait_settlement()) is not None
    state = authority.snapshot_nowait().state
    assert state.release_required and state.pending_effect is None
    assert authority._retry_due is not None
    return clock.now


async def _noop(generation):
    return None


async def _close_authority(authority, clock):
    state = authority.snapshot_nowait().state
    if state.release_required or state.pending_effect is not None:
        termination = asyncio.Event()
        termination.set()
        # The shutdown's own bound: ``SHUTDOWN_RELEASE_ATTEMPTS`` release
        # attempts, each up to ``ATTEMPT_TIMEOUT_S`` and a retry delay.
        await _settled(
            clock,
            authority.shutdown(retire_provider=_noop, termination=termination),
            step=0.03,
            rounds=int(
                SHUTDOWN_RELEASE_ATTEMPTS * (ATTEMPT_TIMEOUT_S + _RETRY_S) / 0.03
            )
            + 3,
        )
    else:
        await authority.close()


def _managed_radio(radio, tmp_path, clock, monkeypatch):
    """A radio under its production managed-TX composition, on the virtual clock.

    Installed the way :func:`install_managed_tx_composition` installs it on
    a backend without its own installer. Icom's own installer runs only
    before a connect, and these radios already read as connected.
    """
    composition = ManagedTxComposition(radio, config_path=tmp_path / "managed-tx.json")
    monkeypatch.setattr(radio, "_managed_tx_composition", composition, raising=False)
    monkeypatch.setattr(
        radio, "_local_tx_work", composition.local_tx_work_runner, raising=False
    )
    authority = composition.authority
    for owner, name, value in (
        (authority, "_clock", clock),
        (authority, "_retry_delay", _RETRY_S),
        (authority._wakeup, "_clock", clock),
        (authority._lane, "_clock", clock),
    ):
        monkeypatch.setattr(owner, name, value)
    return authority


async def _icom_rig(radio, monkeypatch, tmp_path, clock):
    """An Icom radio on a scripted wire, under a managed composition."""
    authority = _managed_radio(radio, tmp_path, clock, monkeypatch)
    runtime = radio._civ_runtime
    runtime._ptt_ledger = PttReplyLedger(
        clock=clock, answer_window=radio._civ_get_timeout
    )
    wire = _ScriptedWire(radio, monkeypatch)
    runtime.start_pump()
    await authority.provider_available(1)
    return wire, authority


@pytest.mark.timeout(30)
async def test_shutdown_stops_retrying_an_unverified_release_and_reports_it(
    radio, monkeypatch, tmp_path, caplog, virtual_clock
):
    """MOR-5293 Q3: a shutdown never waits forever on an unverified release.

    The retries used to re-arm for as long as the debt stayed, and the
    shutdown waited for a clean release or for its caller's termination
    event. A readback that never verifies and a caller that never terminates
    hung the shutdown. The shutdown now makes ``SHUTDOWN_RELEASE_ATTEMPTS``
    attempts, reports once that the release was not verified and proceeds;
    the state keeps the debt, so nothing reads the radio as receiving.
    """
    caplog.set_level(logging.INFO, logger="rigplane.runtime.managed_tx_authority")
    clock = virtual_clock
    runtime = radio._civ_runtime
    runtime._ptt_ledger = PttReplyLedger(
        clock=clock, answer_window=radio._civ_get_timeout
    )
    wire = _ScriptedWire(radio, monkeypatch)
    wire.answers[wire.query] = [wire.rx]  # the connect-time read: receiving
    runtime.start_pump()
    composition = ManagedTxComposition(radio, config_path=tmp_path / "managed-tx.json")
    radio._managed_tx_composition = composition
    authority = composition.authority
    monkeypatch.setattr(authority, "_clock", clock)
    monkeypatch.setattr(authority._wakeup, "_clock", clock)
    monkeypatch.setattr(authority, "_retry_delay", _RETRY_S)
    store = StateStore()
    store.begin_provider_generation()
    await composition.transport_ready(radio._civ_transport)
    await _settled(clock, composition.bind_state_store(store))
    assert authority.snapshot_nowait().provider_generation == 1
    # From here the radio reads TX: nothing verifies the release.
    wire.answers[wire.query] = [wire.tx]
    submission = await authority.submit_force_off()
    assert await _settled(clock, submission.wait_settlement()) is not None
    assert authority.snapshot_nowait().state.release_required
    # A caller that never sets its termination event.
    start, before = clock.now, len(wire.sent())
    shutdown = asyncio.ensure_future(composition.shutdown(asyncio.Event()))
    bound = SHUTDOWN_RELEASE_ATTEMPTS * (ATTEMPT_TIMEOUT_S + RETRY_DELAY_S)
    result = await _settled(clock, shutdown, step=0.03, rounds=int(bound / 0.03) + 2)
    assert result is ShutdownResult.TERMINATED
    assert clock.now - start < bound
    # One unkey per attempt, and never a key.
    assert wire.sent(before).count(wire.unkey) == SHUTDOWN_RELEASE_ATTEMPTS
    assert wire.key not in wire.sent(before)
    # Reported once; the radio is not assumed to be receiving.
    state = authority.snapshot_nowait().state
    assert state.release_required and state.pending_effect is None
    assert state.last_error == "unkey unconfirmed; the radio may still be transmitting"
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == "rigplane.runtime.managed_tx_authority"
        and record.levelno == logging.WARNING
        and "shutdown" in record.getMessage()
    ] == [
        "managed_tx.shutdown_unkey: release not verified after 3 attempts; "
        "the radio may still be transmitting"
    ]
    view = build_managed_tx_view(
        authority.snapshot_nowait(),
        ObservedPtt.UNKNOWN,
        sampled_at=datetime.now(UTC),
    )
    assert view["managedTransmit"]["releaseRequired"] is True
    assert view["managedTransmit"]["lastError"] == state.last_error
    # The support report says the same.
    RadioContributor().contribute(SimpleNamespace(radio=radio), tmp_path)
    report = json.loads((tmp_path / "radio.json").read_text())
    managed = radio_reports.parse_managed_transmit_report(report["managed_transmit"])
    assert managed["release_required"] is True
    assert managed["last_error"] == state.last_error


@pytest.mark.parametrize("ending", ["written", "cancel", "refuse"])
async def test_unwritten_debt_survives_queue_delay(radio, monkeypatch, ending):
    runtime, now = radio._civ_runtime, [0.0]
    ledger = runtime._ptt_ledger = PttReplyLedger(
        clock=lambda: now[0], answer_window=0.1
    )
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(_packet):
        entered.set()
        await release.wait()
        if ending == "refuse":
            raise CommandError("refused before writing")

    monkeypatch.setattr(radio._civ_transport, "send_tracked", blocked)
    task = asyncio.create_task(
        runtime.execute_civ_transaction(
            build_civ_frame(0x98, 0xE0, 0x1C, sub=0), expect="none"
        )
    )
    await asyncio.wait_for(entered.wait(), 1)
    now[0] = 10
    assert (await radio.read_transmit_state()).failure == "not-quiescent"
    release.set()
    if ending == "cancel":
        task.cancel()
    result = (await asyncio.gather(task, return_exceptions=True))[0]
    expected = {"refuse": CommandError, "cancel": asyncio.CancelledError}.get(
        ending, _civ_rx.RawCivTransactionResult
    )
    assert isinstance(result, expected)
    if ending == "written":
        assert result == _civ_rx.RawCivTransactionResult(status="sent")
    assert ledger.eligible() is (ending == "refuse")
    if ending != "refuse":
        assert (await radio.read_transmit_state()).failure == "not-quiescent"
        await _inject(radio)
        assert ledger.eligible()


@pytest.mark.parametrize("change", ["clean", "orphan", "epoch", "transport"])
async def test_reader_settle_checks_receive_pump_and_session(
    radio, monkeypatch, change
):
    entered, release = asyncio.Event(), asyncio.Event()
    sleep = asyncio.sleep
    monkeypatch.setattr(CoreRadio, "_PTT_READBACK_SETTLE_S", 0.007123)

    async def settle(delay):
        if delay == 0.007123:
            entered.set()
            await release.wait()
        else:
            await sleep(delay)

    monkeypatch.setattr(asyncio, "sleep", settle)
    task = asyncio.create_task(radio.read_transmit_state())
    try:
        while not radio._civ_transport.sent_packets:
            await sleep(0)
        radio._civ_transport.queue_response(
            wrap_civ_in_udp(civ_transmit_state_reply("rx", 0x98), seq=71)
        )
        await asyncio.wait_for(entered.wait(), 1)
        if change == "orphan":
            radio._civ_transport.queue_response(
                wrap_civ_in_udp(civ_transmit_state_reply("tx_cat", 0x98), seq=72)
            )
            while radio._civ_runtime._ptt_reply_ledger.orphan_count == 0:
                await sleep(0)
        elif change == "epoch":
            radio._civ_epoch += 1
        elif change == "transport":
            radio._civ_transport = _LanTransport()
        release.set()
        reading = await task
        assert reading.verified_readback is (change == "clean")
        assert reading.failure == {
            "clean": None,
            "orphan": "unverifiable-provenance",
        }.get(change, "read-error")
        if change == "orphan":
            assert (
                reading.value is None
                and not radio._civ_runtime._ptt_reply_ledger.eligible()
            )
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
