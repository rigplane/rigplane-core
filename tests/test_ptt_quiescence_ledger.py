from __future__ import annotations

import ast
import asyncio
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from _helpers import wrap_civ_in_udp
from test_managed_tx_tuner_preservation import _yaesu_profile_radio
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
from rigplane.core.state_pipeline_contracts import CommandIntent
from rigplane.core.state_store import StateStore
from rigplane.core.transport import IcomTransport
from rigplane.core.tx_observation import ObservedPtt
from rigplane.diagnostics.contributors.radio import RadioContributor
from rigplane.diagnostics.contributors import radio as radio_reports
from rigplane.runtime import _civ_rx
from rigplane.runtime.controller_authority import (
    ControllerAuthority,
    ControllerError,
)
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
    ManagedTxOutcome,
    ManagedTxRefusalReason,
)
from rigplane.runtime.radio import CoreRadio, IcomRadio
from rigplane.testing.timing import VirtualClock
from rigplane.web.handlers.control import ControlHandler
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
        note_reply = ledger.note_reply

        def account_reply(frame):
            entry = note_reply(frame)
            received.set()
            return entry

        monkeypatch.setattr(ledger, "note_reply", account_reply)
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


def _intent(name, **params):
    return CommandIntent(f"note-{name}", name, params, "test")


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


async def _owed_rig(radio, monkeypatch, tmp_path, clock):
    """:func:`_icom_rig` over a release the radio never verified.

    The radio answers the TX-state read with TX, so a first release stays
    owed with its retry armed. Returns the wire, the authority and the
    virtual time that release's attempt settled at.
    """
    wire, authority = await _icom_rig(radio, monkeypatch, tmp_path, clock)
    wire.answers[wire.query] = [wire.tx]
    settled = await _owed_release(clock, authority)
    return wire, authority, settled


def _cancelled(caplog):
    """The release cancellations the authority logged, one line each."""
    return [
        record.getMessage()
        for record in caplog.records
        if "managed_tx.release_cancelled" in record.getMessage()
    ]


def _cancelled_line(start: str, error: object, in_flight: str) -> str:
    return (
        "managed_tx.release_cancelled: "
        f"start={start} error={error} in_flight={in_flight}; "
        "a TX start dispatched over the owed release cancels its retry"
    )


def _takes(wire, frames):
    """The radio answers each of these set frames with FB, as a radio does.

    Left unanswered, an FB names no command (MOR-2860): the next release's
    FB pays the older waiter and its readback waits out the get timeout.
    """
    for frame in frames:
        wire.answers[frame] = [wire.fb]


async def _assert_retry_where_armed(clock, wire, mark, retry):
    """The retry's PTT-off lands where the retry was armed, and no earlier.

    Its readback follows the unkey's own FB, so it gets a little longer.
    """
    await clock.elapse(retry - clock.now - _STEP_S)
    assert wire.release_frames(mark) == []
    await clock.elapse(2 * _STEP_S)
    assert wire.release_frames(mark)[:1] == [wire.unkey]
    await clock.elapse(0.06)
    assert wire.release_frames(mark) == [wire.unkey, wire.query]


#: The radio method that dispatches each TX start no managed owner holds,
#: and the CI-V builder whose frames it writes. CW text and a tune cycle
#: key; VOX and break-in arm keying.
_TX_STARTS = (
    ("cw-text", "send_cw_text", "send_cw", ("TEST",)),
    ("vox-on", "set_vox", "set_vox", (True,)),
    ("break-in", "set_break_in", "set_break_in", (1,)),
    ("tune", "set_tuner_status", "set_tuner_status", (2,)),
)


def _start_frames(radio, builder, args):
    """The CI-V frames one TX start puts on the wire."""
    built = getattr(radio._commands, builder)(*args, to_addr=radio._radio_addr)
    return (
        [bytes(frame) for frame in built] if isinstance(built, list) else [bytes(built)]
    )


@pytest.mark.parametrize(("start", "method", "builder", "args"), _TX_STARTS)
@pytest.mark.timeout(30)
async def test_a_tx_start_dispatched_over_an_owed_release_cancels_its_retry(
    radio, monkeypatch, tmp_path, caplog, virtual_clock, start, method, builder, args
):
    """MOR-5293: the retry of an owed release must not cut a new over.

    Transmit stays free while a release is owed. The start goes out from its
    dispatch site in the radio, and there it cancels the owed release: no
    retry stays armed, so when the retry's own time passes, four cadences
    over, nothing reaches the PTT line. The cancellation is logged. The
    over ends, the next over is a managed key, and its own release is
    verified by the readback like any other.
    """
    caplog.set_level(logging.WARNING, logger="rigplane.runtime.managed_tx_authority")
    clock = virtual_clock
    wire, authority, _ = await _owed_rig(radio, monkeypatch, tmp_path, clock)
    try:
        retry = authority._retry_due
        error = authority.snapshot_nowait().state.last_error
        frames = _start_frames(radio, builder, args)
        _takes(wire, frames)
        mark = len(wire.sent())
        await getattr(radio, method)(*args)
        assert wire.sent(mark)[: len(frames)] == frames
        assert wire.release_frames(mark) == []
        # Cancelled at the dispatch, not postponed: no debt, no retry, one line.
        state = authority.snapshot_nowait().state
        assert not state.release_required and state.last_error is None
        assert state.pending_effect is None and authority._retry_due is None
        assert _cancelled(caplog) == [_cancelled_line(method, error, "none")]
        # The retry's own time passes, four cadences over: no PTT-off, no read.
        await clock.elapse(retry - clock.now + 4 * _RETRY_S)
        assert wire.release_frames(mark) == []
        assert not authority.snapshot_nowait().state.release_required
        # The over has ended (the radio reads RX). The next over is a managed
        # key; its own release is verified by the readback.
        wire.answers[wire.query] = [wire.rx]
        wire.answers[wire.key] = [wire.fb]
        keyed = await authority.submit_ptt(True, "owner")
        settled = await _settled(clock, keyed.wait_settlement())
        assert settled.result is ActuationResult.ACCEPTED
        released = await authority.submit_ptt(False, "owner")
        settled = await _settled(clock, released.wait_settlement())
        assert settled.result is ActuationResult.ACCEPTED
        assert wire.release_frames(mark) == [wire.key, wire.unkey, wire.query]
        assert not authority.snapshot_nowait().state.release_required
    finally:
        await _close_authority(authority, clock)


async def _refused_key(radio, authority):
    """A key over an owed release: the authority's own rule refuses it."""
    del radio
    refused = await authority.submit_ptt(True, "owner")
    assert refused.outcome is ManagedTxOutcome.REJECTED
    assert refused.transition.reason is ManagedTxRefusalReason.RELEASE_IN_PROGRESS
    assert await refused.wait_settlement() is None


async def _refused_cw_text(radio, authority):
    del authority
    with pytest.raises(ValueError, match="CW text too long"):
        await radio.send_cw_text("A" * (radio.profile.cw_text.max_length + 1))


async def _refused_break_in(radio, authority):
    del authority
    with pytest.raises(ValueError, match="Break-in mode must be"):
        await radio.set_break_in(9)


@pytest.mark.parametrize(
    ("refusal", "refuse"),
    [
        ("a-key", _refused_key),
        ("cw-text-over-the-profile-limit", _refused_cw_text),
        ("a-break-in-mode-the-profile-lacks", _refused_break_in),
    ],
)
@pytest.mark.timeout(30)
async def test_a_refused_start_over_an_owed_release_moves_no_retry(
    radio, monkeypatch, tmp_path, caplog, virtual_clock, refusal, refuse
):
    """MOR-5293: only a dispatched start cancels.

    A start that is refused, by the authority's own rule for a key over an
    owed release or by the start's own admission, changes nothing: nothing
    reaches the wire, nothing is logged, and the retry fires one ordinary
    delay after the attempt settled.
    """
    caplog.set_level(logging.INFO, logger="rigplane.runtime.managed_tx_authority")
    clock = virtual_clock
    wire, authority, settled = await _owed_rig(radio, monkeypatch, tmp_path, clock)
    try:
        retry = authority._retry_due
        assert retry - settled == pytest.approx(_RETRY_S, abs=_STEP_S + 1e-6)
        mark = len(wire.sent())
        await refuse(radio, authority)
        assert wire.sent(mark) == []
        assert authority._retry_due == retry
        assert _cancelled(caplog) == []
        await _assert_retry_where_armed(clock, wire, mark, retry)
        assert authority.snapshot_nowait().state.release_required
    finally:
        await _close_authority(authority, clock)


@pytest.mark.timeout(30)
async def test_a_start_refused_to_another_owner_moves_no_retry(
    radio, monkeypatch, tmp_path, caplog, virtual_clock
):
    """MOR-5293: a refused start never reaches the dispatch site.

    While A holds PTT (its release is already owed then), B's CW text is
    refused at the control seat, as on ``main``, before anything is
    dispatched. A then releases and the radio keeps the key: the release is
    owed and its retry is armed one ordinary delay after the attempt,
    exactly as if B had never asked.
    """
    caplog.set_level(logging.INFO, logger="rigplane.runtime.managed_tx_authority")
    clock = virtual_clock
    wire, authority = await _icom_rig(radio, monkeypatch, tmp_path, clock)
    controller = ControllerAuthority(
        ready=lambda: True,
        cleanup=_release_everything(authority),
        clock=clock,
        release_session=authority.owner_disconnect,
    )
    authority.bind_controller(controller)
    monkeypatch.setattr(radio, "_controller_authority", controller, raising=False)
    sessions = []
    try:
        for name in ("a", "b"):
            key = controller.acquire("pro")["controller_key"]
            sessions.append(controller.attach(key, "primary", name))
        a, b = sessions
        wire.answers[wire.key] = [wire.fb]
        with controller.bind(a):
            keyed = await authority.submit_ptt(True, a.tx_owner)
        settled = await _settled(clock, keyed.wait_settlement())
        assert settled.result is ActuationResult.ACCEPTED
        assert authority.snapshot_nowait().state.release_required  # of A's held TX
        # B's CW text while A holds: refused at the control seat (MOR-3534).
        seat = ControlHandler(
            SimpleNamespace(outbound_progress=0),
            radio,
            "test",
            "IC-7610",
            managed_tx_authority=authority,
            tx_owner=b.tx_owner,
        )
        keyed_mark = len(wire.sent())
        with (
            controller.bind(b),
            pytest.raises(ControllerError, match="controller_tx_unsupported"),
        ):
            await seat._enqueue_command("send_cw_text", {"text": "TEST"})
        assert wire.sent(keyed_mark) == []
        assert authority._retry_due is None
        # A releases; the radio keeps the key: the release is owed.
        wire.answers[wire.query] = [wire.tx]
        with controller.bind(a):
            released = await authority.submit_ptt(False, a.tx_owner)
        settled = await _settled(clock, released.wait_settlement())
        assert settled.result is ActuationResult.UNCERTAIN
        settled_at = clock.now
        mark = len(wire.sent())  # after A's own unkey and its read
        retry = authority._retry_due
        assert retry - settled_at == pytest.approx(_RETRY_S, abs=_STEP_S + 1e-6)
        assert _cancelled(caplog) == []
        await _assert_retry_where_armed(clock, wire, mark, retry)
        assert authority.snapshot_nowait().state.release_required
    finally:
        controller.revoke()
        await controller.settle()
        await _close_authority(authority, clock)


def _release_everything(authority):
    async def release():
        await authority.force_off()

    return release


@pytest.mark.timeout(30)
async def test_tuner_on_and_tuner_off_cancel_nothing(
    radio, monkeypatch, tmp_path, caplog, virtual_clock
):
    """MOR-5293: only a tune cycle (2) is a TX start.

    Enabling the tuner (1), which is also what rigctld's ``U TUNER 1``
    writes, and switching it off (0) go out over an owed release and leave
    the release and its retry exactly as they were.
    """
    caplog.set_level(logging.INFO, logger="rigplane.runtime.managed_tx_authority")
    clock = virtual_clock
    wire, authority, _ = await _owed_rig(radio, monkeypatch, tmp_path, clock)
    try:
        retry = authority._retry_due
        on, off = _start_frames(radio, "set_tuner_status", (1,)), _start_frames(
            radio, "set_tuner_status", (0,)
        )
        _takes(wire, [*on, *off])
        mark = len(wire.sent())
        assert await authority.admit_managed_write(_intent("set_tuner_status", value=1))
        await radio.set_tuner_status(1)
        await radio.set_tuner_status(0)
        assert wire.sent(mark) == [*on, *off]
        assert authority._retry_due == retry
        assert _cancelled(caplog) == []
        await _assert_retry_where_armed(clock, wire, mark, retry)
        assert authority.snapshot_nowait().state.release_required
    finally:
        await _close_authority(authority, clock)


@pytest.mark.timeout(30)
async def test_a_tuner_off_does_not_release_a_vox_over(
    radio, monkeypatch, tmp_path, caplog, virtual_clock
):
    """MOR-5293: only a start is noted, nothing ends an over.

    A VOX over began over an owed release. Tuner off and on again, and VOX
    off, mid-over re-arm nothing: no PTT-off reaches the wire.
    """
    caplog.set_level(logging.WARNING, logger="rigplane.runtime.managed_tx_authority")
    clock = virtual_clock
    wire, authority, _ = await _owed_rig(radio, monkeypatch, tmp_path, clock)
    try:
        retry = authority._retry_due
        _takes(
            wire,
            [
                *_start_frames(radio, "set_vox", (True,)),
                *_start_frames(radio, "set_tuner_status", (0,)),
                *_start_frames(radio, "set_tuner_status", (1,)),
                *_start_frames(radio, "set_vox", (False,)),
            ],
        )
        mark = len(wire.sent())
        await radio.set_vox(True)
        await clock.elapse(_RETRY_S)  # mid-over
        await radio.set_tuner_status(0)
        await radio.set_tuner_status(1)
        await radio.set_vox(False)
        await clock.elapse(retry - clock.now + 4 * _RETRY_S)
        assert wire.release_frames(mark) == []
        assert not authority.snapshot_nowait().state.release_required
        assert authority._retry_due is None
        assert [
            line.split(" start=")[1].split(" ")[0] for line in _cancelled(caplog)
        ] == ["set_vox"]
    finally:
        await _close_authority(authority, clock)


#: The attempt in flight when the start goes out, the ``last_error`` the
#: owed release carried, and what the authority logs as in flight.
_IN_FLIGHT = (
    ("retry", "uncertain", "retry"),
    ("first-unkey", "None", "unkey"),
    ("force-off", "None", "unkey"),
)


@pytest.mark.parametrize(("in_flight", "error", "logged"), _IN_FLIGHT)
@pytest.mark.timeout(30)
async def test_a_start_dispatched_while_an_old_release_is_still_in_flight(
    radio, monkeypatch, tmp_path, caplog, virtual_clock, in_flight, error, logged
):
    """MOR-5293: an attempt of the old release still in flight at the start.

    A retry may not have written its PTT off yet: one landing after the
    start would cut the new over, so it is superseded and never written. A
    first unkey, or an explicit ``force_off``, must still reach the wire.
    Neither re-arms the retry.
    """
    caplog.set_level(logging.WARNING, logger="rigplane.runtime.managed_tx_authority")
    clock = virtual_clock
    wire, authority = await _icom_rig(radio, monkeypatch, tmp_path, clock)
    gate, entered = asyncio.Event(), asyncio.Event()
    unkeys = []
    send = radio._send_civ_raw

    async def held(frame, **kwargs):
        # Hold the attempt's unkey before the wire until the start went out.
        if bytes(frame) == wire.unkey:
            unkeys.append(frame)
            if len(unkeys) == (2 if in_flight == "retry" else 1):
                entered.set()
                await gate.wait()
        return await send(frame, **kwargs)

    monkeypatch.setattr(radio, "_send_civ_raw", held)
    try:
        wire.answers[wire.query] = [wire.tx]  # nothing verifies
        attempt = None
        if in_flight == "retry":
            await _owed_release(clock, authority)
            await clock.elapse(authority._retry_due - clock.now)
        elif in_flight == "first-unkey":
            wire.answers[wire.key] = [wire.fb]
            keyed = await authority.submit_ptt(True, "owner")
            settled = await _settled(clock, keyed.wait_settlement())
            assert settled.result is ActuationResult.ACCEPTED
            attempt = await authority.submit_ptt(False, "owner")
        else:
            attempt = await authority.submit_force_off()
        await entered.wait()
        assert wire.sent().count(wire.unkey) == len(unkeys) - 1  # held before the wire
        frames = _start_frames(radio, "send_cw", ("TEST",))
        _takes(wire, frames)
        mark = len(wire.sent())
        await radio.send_cw_text("TEST")
        assert wire.sent(mark)[: len(frames)] == frames
        assert _cancelled(caplog) == [_cancelled_line("send_cw_text", error, logged)]
        gate.set()
        if attempt is not None:
            settled = await _settled(clock, attempt.wait_settlement())
            assert settled.result is ActuationResult.UNCERTAIN
        else:
            await clock.elapse(4 * _STEP_S)
        written = wire.sent(mark).count(wire.unkey)
        # A retry is superseded; a first unkey or a force_off still went out.
        assert written == (0 if in_flight == "retry" else 1)
        assert wire.sent(mark).count(wire.query) == written
        await clock.elapse(4 * _RETRY_S)
        assert wire.sent(mark).count(wire.unkey) == written
        assert not authority.snapshot_nowait().state.release_required
        assert authority._retry_due is None
    finally:
        gate.set()
        await _close_authority(authority, clock)


def test_the_owed_release_is_cancelled_only_where_a_tx_start_is_dispatched() -> None:
    """MOR-5293: no entry surface cancels an owed release.

    The cancel is called from the two backends' TX-start methods only, after
    each method's own admission. A call from an entry surface (the web
    control seat, HTTP, rigctld, TCI, the CLI) would run before its owner
    check again (gate round 2, P0).
    """
    root = Path(__file__).parents[1] / "src/rigplane"
    names = {"note_tx_start_dispatched", "cancel_owed_release"}
    callers: dict[str, list[str]] = {}
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text())
        functions = [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            called = (
                node.func.attr
                if isinstance(node.func, ast.Attribute)
                else getattr(node.func, "id", None)
            )
            if called not in names:
                continue
            enclosing = [
                item
                for item in functions
                if item.lineno <= node.lineno <= item.end_lineno
            ]
            name = min(enclosing, key=lambda item: item.end_lineno - item.lineno).name
            callers.setdefault(str(path.relative_to(root)), []).append(name)
    assert {path: sorted(names) for path, names in callers.items()} == {
        "runtime/managed_tx_composition.py": ["note_tx_start_dispatched"],
        "runtime/radio.py": [
            "send_cw_text",
            "set_break_in",
            "set_tuner_status",
            "set_vox",
        ],
        "backends/yaesu_cat/radio.py": [
            "send_cw_text",
            "set_break_in",
            "set_tuner_status",
            "set_vox",
        ],
    }


@pytest.mark.parametrize(
    ("method", "args"),
    [(method, args) for _start, method, _builder, args in _TX_STARTS],
    ids=[start for start, _method, _builder, _args in _TX_STARTS],
)
@pytest.mark.timeout(30)
async def test_a_yaesu_tx_start_dispatched_over_an_owed_release_cancels_its_retry(
    tmp_path, caplog, virtual_clock, monkeypatch, method, args
):
    """MOR-5293 on the CAT backend: the same cancel at the same place.

    The FTX-1 profile ships CW text disabled; this enables it, as a profile
    that supports CW text would.
    """
    caplog.set_level(logging.WARNING, logger="rigplane.runtime.managed_tx_authority")
    clock = virtual_clock
    radio = _yaesu_profile_radio()
    monkeypatch.setattr(
        radio,
        "_profile_cache",
        replace(radio.profile, cw_text=replace(radio.profile.cw_text, supported=True)),
    )
    writes: list[str] = []

    async def write(command, **_kwargs):
        writes.append(command)

    async def query(command, **_kwargs):
        # The unkey's confirming read says TX: nothing verifies.
        return "TX1" if command == "TX;" else "AC000"

    monkeypatch.setattr(radio._transport, "write", write)
    monkeypatch.setattr(radio._transport, "query", query)
    authority = _managed_radio(radio, tmp_path, clock, monkeypatch)
    try:
        await authority.provider_available(1)
        await _owed_release(clock, authority)
        retry = authority._retry_due
        mark = len(writes)
        await getattr(radio, method)(*args)
        assert writes[mark:]  # the start itself went out
        assert not authority.snapshot_nowait().state.release_required
        assert authority._retry_due is None
        assert _cancelled(caplog) == [_cancelled_line(method, "uncertain", "none")]
        # The retry's own time passes, four cadences over: no unkey.
        await clock.elapse(retry - clock.now + 4 * _RETRY_S)
        assert "TX0;" not in writes[mark:]
    finally:
        await _close_authority(authority, clock)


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
