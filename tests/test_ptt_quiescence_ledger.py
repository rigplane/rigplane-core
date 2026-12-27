from __future__ import annotations

import asyncio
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
from rigplane.core.civ import (
    PTT_REPLY_QUIESCENCE_S,
    PttReplyLedger,
    is_directed_ptt_reply,
    read_identity_from_frame,
    request_key_from_frame,
)
from rigplane.core.exceptions import CommandError, TimeoutError
from rigplane.core.transport import IcomTransport
from rigplane.core.tx_observation import TX_READ_DEADLINE_SECONDS
from rigplane.runtime import _civ_rx
from rigplane.runtime.radio import CoreRadio, IcomRadio
from rigplane.testing.timing import VirtualClock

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


def test_polling_keeps_a_lost_read_owed_until_its_session_ends():
    """MOR-6189: an answer pays the oldest read, so one lost read shifts all.

    While polls come closer together than the lifetime, the FIFO of an
    unchanged session never empties: today's rule, kept -- a confirmation
    does not get easier there. What ends the debt is the session that
    dispatched the lost read; on its successor every answer pays its own
    read again.
    """
    now = [0.0]
    ledger = PttReplyLedger(clock=lambda: now[0], answer_window=2)
    period = 0.5  # shorter than the 4 s lifetime

    def poll():
        now[0] += period
        entry = ledger.note_dispatch(_request())
        ledger.note_written(entry)
        return entry, ledger.note_reply(_reply())

    lost = ledger.note_dispatch(_request())
    ledger.note_written(lost)
    for _ in range(12):  # six seconds: past the lost read's whole lifetime
        entry, paid = poll()
        assert paid is not entry
        assert not ledger.eligible()
    assert ledger._owed[0] is not lost

    newest_sent = ledger._owed[-1].dispatched_at
    assert ledger.drop_owed() == 1
    # Its answer could still arrive until its lifetime has passed.
    assert not ledger.eligible()
    assert ledger.quarantine_until == newest_sent + ledger.lifetime
    for _ in range(12):
        entry, paid = poll()
        assert paid is entry and entry.answered_by is not None
        assert ledger.eligible() is (now[0] >= newest_sent + ledger.lifetime)
    assert ledger.eligible()


def test_a_stray_answer_of_the_ended_session_costs_only_the_quarantine():
    """MOR-6189: the end of the quarantine is fixed; polling does not move it.

    A late answer either finds nothing owed or pays a newer poll, whose own
    answer is then the orphan. Both leave the FIFO clean under polling.
    """
    now = [0.0]
    ledger = PttReplyLedger(clock=lambda: now[0], answer_window=2)

    def dispatch():
        entry = ledger.note_dispatch(_request())
        ledger.note_written(entry)
        return entry

    dispatch()
    assert ledger.drop_owed() == 1
    end = ledger.quarantine_until
    assert end == ledger.lifetime

    now[0] = 0.1
    assert ledger.note_reply(_reply()) is None  # nothing owed: an orphan
    assert ledger.quarantine_until == end

    now[0] = 0.5
    polled = dispatch()
    assert ledger.note_reply(_reply()) is polled  # the stray pays it
    assert ledger.note_reply(_reply()) is None  # its own answer: the orphan
    for _ in range(12):
        now[0] += 0.5
        entry = dispatch()
        assert ledger.note_reply(_reply()) is entry
        assert ledger.quarantine_until == end
        assert ledger.eligible() is (now[0] >= end)
    assert ledger.eligible()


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


@pytest.mark.parametrize("pending_read", [False, True], ids=["debt-only", "sent-read"])
async def test_ptt_echo_does_not_pay_debt_but_a_sent_read_wins(
    radio, pending_read, virtual_clock: VirtualClock
):
    request = _request()
    tracker = radio._civ_request_tracker
    ledger = radio._civ_runtime._ptt_reply_ledger
    debt = ledger.note_dispatch(request)
    ledger.note_written(debt)
    if pending_read:
        reply = tracker.register_response(request_key_from_frame(request))
        tracker.mark_sent(virtual_clock(), futures=(reply,))
    write = parse_civ_frame(
        build_civ_frame(0x98, CONTROLLER_ADDR, 0x1C, sub=0, data=b"\x00")
    )
    ack = tracker.register_ack(
        consume_backlog=False, write_identity=read_identity_from_frame(write)
    )
    tracker.mark_sent(virtual_clock(), futures=(ack,))

    frame = await _inject(radio)
    if pending_read:
        assert reply.result() is frame
        assert debt.answered_by is frame
        assert not ack.done()
        ack.cancel()
    else:
        assert ack.result().command == 0xFB
        assert debt.answered_by is None
        assert ledger.owed_count == 1
        assert not ledger.eligible()
        assert await _inject(radio) is debt.answered_by
    assert ledger.owed_count == 0
    assert ledger.orphan_count == 0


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


@pytest.mark.timeout(30)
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
    radio, monkeypatch, virtual_clock: VirtualClock, queued, ending
):
    runtime = radio._civ_runtime
    monkeypatch.setattr(_civ_rx, "time", SimpleNamespace(monotonic=virtual_clock))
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
        radio._last_civ_send_monotonic = virtual_clock()
        radio._civ_min_interval = 0.03
    if ending == "outer-sent":
        radio._civ_get_timeout = 1
    runtime._ptt_ledger = PttReplyLedger(
        clock=virtual_clock, answer_window=radio._civ_get_timeout
    )
    task = asyncio.create_task(radio.read_transmit_state())
    try:
        if queued:
            await virtual_clock.elapse(0)
            assert entered.is_set()
        if ending in ("orphan", "pacing"):
            if ending == "pacing":
                await virtual_clock.elapse(0)
                assert not radio._civ_transport.sent_packets
            await _inject(radio)
            release.set()
            await virtual_clock.elapse(
                radio._civ_min_interval if ending == "pacing" else 0
            )
            assert task.done()
            assert (await task).failure == "not-quiescent"
            assert not radio._civ_transport.sent_packets
        elif ending in ("broadcast", "unmapped"):
            await virtual_clock.elapse(0)
            assert radio._civ_transport.sent_packets
            await _inject(radio, ending)
            await virtual_clock.elapse(0)
            assert task.done()
            assert (await task).failure == "unverifiable-provenance"
            assert runtime._ptt_reply_ledger.owed_count == 1
        elif ending == "outer-sent":
            await virtual_clock.elapse(0)
            assert radio._civ_transport.sent_packets
            await virtual_clock.elapse(TX_READ_DEADLINE_SECONDS)
            assert task.done()
            assert (await task).failure == "timeout"
            assert runtime._ptt_reply_ledger.owed_count == 1
        elif ending == "outer-timeout":
            await virtual_clock.elapse(TX_READ_DEADLINE_SECONDS)
            assert task.done()
            assert (await task).failure == "timeout"
            release.set()
            await virtual_clock.elapse(0)
            assert runtime._ptt_reply_ledger.owed_count == 0
        else:
            release.set()
            await virtual_clock.elapse(0)
            assert radio._civ_transport.sent_packets
            await runtime.execute_civ_raw(
                build_civ_frame(0x98, 0xE0, 0x1C, sub=0), False
            )
            frame = await _inject(radio)
            await virtual_clock.elapse(radio._PTT_READBACK_SETTLE_S)
            assert task.done()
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


async def _refused_at_once(radio) -> bool:
    """Whether a confirming read is turned away without going to the wire."""
    task = asyncio.create_task(radio.read_transmit_state())
    for _ in range(100):
        if task.done():
            return task.result().failure == "not-quiescent"
        await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return False


async def test_a_replacement_session_takes_the_debt_of_the_one_it_ends(
    radio, monkeypatch, virtual_clock: VirtualClock
):
    """MOR-6189: the session change is what lets polling pay each read again."""
    monkeypatch.setattr(_civ_rx, "time", SimpleNamespace(monotonic=virtual_clock))
    runtime = radio._civ_runtime
    monkeypatch.setattr(runtime, "start_pump", lambda: None)
    runtime._ptt_ledger = ledger = PttReplyLedger(
        clock=virtual_clock, answer_window=radio._civ_get_timeout
    )
    raw = build_civ_frame(0x98, CONTROLLER_ADDR, 0x1C, sub=0)

    async def poll():
        await runtime.execute_civ_raw(raw, wait_response=False)
        entry = ledger._owed[-1]
        await _inject(radio)
        return entry

    # The read's reply is lost with the session (the fake answers nothing).
    await runtime.execute_civ_raw(raw, wait_response=False)
    for _ in range(3):  # unchanged session: every answer still pays the oldest
        entry = await poll()
        assert entry.answered_by is None and not ledger.eligible()
    assert ledger.owed_count == 1  # the newest poll, behind the shifted debt
    assert (await radio.read_transmit_state()).failure == "not-quiescent"

    runtime.advance_generation("test replacement")
    assert ledger.owed_count == 0
    for _ in range(3):
        entry = await poll()
        assert entry.answered_by is not None
    assert await _refused_at_once(radio)
    await virtual_clock.elapse(ledger.lifetime)
    assert ledger.eligible()
    task = asyncio.create_task(radio.read_transmit_state())
    try:
        while not ledger.owed_count:  # the release's read is on the wire
            await asyncio.sleep(0)
        entry = ledger._owed[0]
        assert await _inject(radio) is entry.answered_by
        await virtual_clock.elapse(radio._PTT_READBACK_SETTLE_S)
        result = await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert result.verified_readback and result.value is False


async def test_a_retired_sessions_late_answer_pays_no_read_of_the_new_one(
    radio, monkeypatch, virtual_clock: VirtualClock
):
    """MOR-6189: a stale "PTT off" answer must not confirm a release.

    Until its retirement the old session's pump can still route one late
    answer. It used to be accounted before the generation check; with the
    debt of its session dropped at that check's event, taking it would pay
    the oldest read of the NEW session.
    """
    monkeypatch.setattr(_civ_rx, "time", SimpleNamespace(monotonic=virtual_clock))
    runtime = radio._civ_runtime
    monkeypatch.setattr(runtime, "start_pump", lambda: None)
    retired = radio._civ_epoch
    runtime.advance_generation("test replacement")
    ledger = runtime._ptt_reply_ledger

    task = asyncio.create_task(radio.read_transmit_state())
    try:
        while not ledger.owed_count:  # the release's read is on the wire
            await asyncio.sleep(0)
        fresh = ledger._owed[0]
        await _inject(radio, "rx", generation=retired)
        assert ledger.owed_count == 1 and fresh.answered_by is None
        assert ledger.orphan_count == 0 and ledger.quarantine_until == 0
        assert not task.done()
        assert (await radio.read_transmit_state()).failure == "not-quiescent"
        # The new session answers for itself: the radio is keyed.
        await _inject(radio, "tx_cat")
        result = await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert result.verified_readback and result.value is True


async def test_a_late_answer_on_a_kept_endpoint_cannot_confirm_a_release(
    radio, monkeypatch, virtual_clock: VirtualClock
):
    """MOR-6189: a soft reconnect keeps the port, so the new pump can read it.

    The ended session's read is still unanswered; its "PTT off" answer
    arrives on the replacement session and carries the current generation.
    No read is on the wire to be paid by it until the old one's lifetime
    has passed.
    """
    monkeypatch.setattr(_civ_rx, "time", SimpleNamespace(monotonic=virtual_clock))
    runtime = radio._civ_runtime
    monkeypatch.setattr(runtime, "start_pump", lambda: None)
    runtime._ptt_ledger = ledger = PttReplyLedger(clock=virtual_clock, answer_window=2)
    raw = build_civ_frame(0x98, CONTROLLER_ADDR, 0x1C, sub=0)
    await runtime.execute_civ_raw(raw, wait_response=False)

    runtime.advance_generation("soft_reconnect")
    assert await _refused_at_once(radio)
    await _inject(radio, "rx")
    assert ledger.owed_count == 0 and ledger.orphan_count == 1
    # Past the orphan's own quarantine: the longer one still stands.
    await virtual_clock.elapse(PTT_REPLY_QUIESCENCE_S + 0.1)
    assert await _refused_at_once(radio)

    await virtual_clock.elapse(ledger.lifetime)
    task = asyncio.create_task(radio.read_transmit_state())
    try:
        while not ledger.owed_count:  # the release's read is on the wire
            await asyncio.sleep(0)
        await _inject(radio, "tx_cat")
        result = await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert result.verified_readback and result.value is True


@pytest.mark.timeout(30)
async def test_waiter_completion_charged_to_another_entry(
    radio, monkeypatch, virtual_clock: VirtualClock
):
    monkeypatch.setattr(_civ_rx, "time", SimpleNamespace(monotonic=virtual_clock))
    radio._civ_runtime._ptt_ledger = PttReplyLedger(
        clock=virtual_clock, answer_window=radio._civ_get_timeout
    )
    tracker = radio._civ_request_tracker
    earlier = tracker.register_response(request_key_from_frame(_request()))
    tracker.mark_sent(0.0, futures=(earlier,))  # MOR-4384: on the wire first
    reading = asyncio.create_task(radio.read_transmit_state())
    try:
        await virtual_clock.elapse(0)
        assert radio._civ_transport.sent_packets
        ledger = radio._civ_runtime._ptt_reply_ledger
        ledger.note_written(ledger.note_dispatch(_request()))
        first = await _inject(radio)
        assert await earlier is first
        await _inject(radio)
        await virtual_clock.elapse(0)
        assert reading.done()
        assert (await reading).failure == "unverifiable-provenance"
    finally:
        reading.cancel()
        await asyncio.gather(reading, return_exceptions=True)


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
