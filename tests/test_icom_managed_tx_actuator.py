"""Canonical Icom actuator contract for runtime-managed transmit effects."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from importlib import import_module
from unittest.mock import AsyncMock

import pytest

from rigplane.backends.icom7610 import Icom7610SerialRadio
from rigplane.backends.icom7610.drivers.serial_session import SerialCivTransport
from rigplane.command_map import CommandMap
from rigplane.core.civ import CivRequestKey
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.commands.bound import BoundCommands
from rigplane.commands.commander import IcomCommander, Priority
from rigplane.core.exceptions import (
    CommandError,
    ConnectionError,
    StaleBeforeWireError,
    TimeoutError,
)
from rigplane.core.tx_observation import TX_READ_DEADLINE_SECONDS, TxStateReading
from rigplane.core.types import CivFrame
from rigplane.runtime.managed_tx_effect_lane import (
    ManagedTxActuator,
    ManagedTxEffectLane,
    WriteCheck,
)
from rigplane.runtime.managed_tx_state import (
    AbortOperation,
    ActuationOperation,
    ActuationResult,
    ManagedTxEffect,
    ManagedTxActuationRefused,
    ManagedTxRefusalReason,
    EffectToken,
)
from rigplane.runtime.radio import CoreRadio, IcomRadio
from rigplane.testing.timing import VirtualClock, await_until
from test_icom7610_serial_radio import _FakeSerialCivLink
from test_serial_civ_link import _FakeWriter, _cleanup_writes, _make_link
from rigplane_testkit.leaked_radio_guard import fake_connected


class _TrackedTransport:
    def __init__(self, *, entered: asyncio.Event | None = None) -> None:
        self.my_id = 0x01020304
        self.remote_id = 0x05060708
        self.sent: list[bytes] = []
        self._entered = entered
        self.release = asyncio.Event()
        if entered is None:
            self.release.set()

    async def send_tracked(self, packet: bytes, **_kwargs: object) -> None:
        self.sent.append(packet)
        if self._entered is not None:
            self._entered.set()
        await self.release.wait()


def _profile_bound_radio() -> IcomRadio:
    radio = IcomRadio("", model="IC-7610")
    radio._commands = BoundCommands(
        CommandMap(
            {
                "ptt_on": (0x31, 0x01, 0xA1),
                "ptt_off": (0x31, 0x01, 0xA0),
                "stop_cw": (0x32, 0x02),
                "set_tuner_status": (0x33, 0x03),
            }
        )
    )
    return radio


def _token() -> EffectToken:
    return EffectToken(7, 3, "icom-actuator")


def test_icom_radio_satisfies_managed_tx_actuator_protocol() -> None:
    assert isinstance(_profile_bound_radio(), ManagedTxActuator)


@pytest.mark.asyncio
async def test_manual_cw_stop_ng_is_an_idempotent_success(
    caplog: pytest.LogCaptureFixture,
) -> None:
    radio = IcomRadio("", model="IC-7300")
    radio._check_connected = lambda: None
    radio._send_civ_raw = AsyncMock(
        return_value=parse_civ_frame(
            build_civ_frame(CONTROLLER_ADDR, radio._radio_addr, 0xFA)
        )
    )

    with caplog.at_level(logging.DEBUG, logger="rigplane.runtime.radio"):
        await radio.stop_cw_text()

    radio._send_civ_raw.assert_awaited_once_with(
        bytes.fromhex("fe fe 94 e0 17 ff fd"), priority=Priority.IMMEDIATE
    )
    assert any(
        record.levelno == logging.DEBUG and "nothing to stop" in record.getMessage()
        for record in caplog.records
    )
    assert not any(record.levelno >= logging.WARNING for record in caplog.records)


@pytest.mark.asyncio
async def test_cw_send_ng_remains_an_error() -> None:
    radio = IcomRadio("", model="IC-7300")
    radio._check_connected = lambda: None
    radio._send_civ_expect = AsyncMock(
        return_value=parse_civ_frame(
            build_civ_frame(CONTROLLER_ADDR, radio._radio_addr, 0xFA)
        )
    )

    with pytest.raises(CommandError, match="Radio rejected CW text"):
        await radio.send_cw_text("CQ")


@pytest.mark.asyncio
async def test_ptt_and_transmit_on_share_one_profile_command_and_immediate_lane() -> (
    None
):
    radio = _profile_bound_radio()
    radio._send_civ_raw = AsyncMock(
        return_value=CivFrame(
            to_addr=CONTROLLER_ADDR, from_addr=radio._radio_addr, command=0xFB
        )
    )

    def current() -> bool:
        return True

    results = [
        await radio.actuate(_token(), operation, is_current=current)
        for operation in (
            ActuationOperation.PTT_ON,
            ActuationOperation.TRANSMIT_ON,
        )
    ]

    assert results == [ActuationResult.ACCEPTED, ActuationResult.ACCEPTED]
    assert [call.args[0] for call in radio._send_civ_raw.await_args_list] == [
        radio._commands.ptt_on(to_addr=radio._radio_addr),
        radio._commands.ptt_on(to_addr=radio._radio_addr),
    ]
    for call in radio._send_civ_raw.await_args_list:
        assert call.kwargs == {
            "priority": Priority.IMMEDIATE,
            "wait_response": True,
            "reply_timeout": 0.15,
            "is_current": current,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-705", "IC-7610"])
@pytest.mark.parametrize(
    "operation", [ActuationOperation.PTT_ON, ActuationOperation.TRANSMIT_ON]
)
@pytest.mark.parametrize(
    "answer,expected",
    [
        (0xFB, ActuationResult.ACCEPTED),
        (0xFA, ActuationResult.REJECTED),
        (0x03, ActuationResult.ACCEPTED),
        (None, ActuationResult.ACCEPTED),
    ],
)
async def test_positive_tx_settles_on_the_radio_answer(
    model, operation, answer, expected
):
    radio = IcomRadio("", model=model)
    radio._send_civ_raw = AsyncMock(
        return_value=None
        if answer is None
        else CivFrame(
            to_addr=CONTROLLER_ADDR, from_addr=radio._radio_addr, command=answer
        ),
    )

    settled = await ManagedTxEffectLane(radio).settle(
        ManagedTxEffect(operation, _token()),
        deadline_monotonic=asyncio.get_running_loop().time() + 1,
    )

    assert settled is not None
    assert settled.result is expected
    if answer == 0xFA:
        assert settled.rejection_reason is ManagedTxRefusalReason.RADIO_REFUSED
    else:
        assert settled.error is None
        assert settled.refusal_reason is None
    assert radio._send_civ_raw.await_args.kwargs["wait_response"] is True


@pytest.mark.asyncio
async def test_timeout_outside_the_sent_key_reply_wait_is_not_accepted():
    from rigplane.core.exceptions import TimeoutError

    radio = _profile_bound_radio()
    radio._send_civ_raw = AsyncMock(side_effect=TimeoutError("not a reply wait"))
    with pytest.raises(TimeoutError, match="not a reply wait"):
        await radio.actuate(
            _token(), ActuationOperation.PTT_ON, is_current=lambda: True
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "expected", "priority"),
    [
        (
            ActuationOperation.FORCE_RECEIVE,
            (0x31, None, b"\x01\xa0"),
            Priority.FORCE_RELEASE,
        ),
        (AbortOperation.STOP_CW, (0x32, None, b"\x02\xff"), Priority.ABORT),
        (AbortOperation.STOP_TUNE, (0x33, None, b"\x03\x00"), Priority.ABORT),
    ],
)
async def test_release_and_abort_operations_use_profile_bytes_at_strict_priority(
    operation: ActuationOperation | AbortOperation,
    expected: tuple[int, int | None, bytes],
    priority: Priority,
) -> None:
    radio = _profile_bound_radio()
    radio._send_civ_raw = AsyncMock(
        return_value=CivFrame(
            to_addr=CONTROLLER_ADDR, from_addr=radio._radio_addr, command=0xFB
        )
    )

    def current() -> bool:
        return True

    result = await radio.actuate(_token(), operation, is_current=current)

    assert result is ActuationResult.ACCEPTED
    call = radio._send_civ_raw.await_args
    frame = parse_civ_frame(call.args[0])
    assert (frame.command, frame.sub, frame.data) == expected
    # MOR-2860: only the unkey waits for the radio's answer.
    assert call.kwargs == {
        "priority": priority,
        "wait_response": operation is ActuationOperation.FORCE_RECEIVE,
        "is_current": current,
    }


@pytest.mark.asyncio
@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (0xFB, ActuationResult.ACCEPTED),
        (0xFA, ActuationResult.REJECTED),
        (None, ActuationResult.UNCERTAIN),
    ],
    ids=["fb", "fa", "no-answer"],
)
async def test_force_receive_settles_on_the_radio_answer(
    answer: int | None,
    expected: ActuationResult,
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> None:
    _scope_civ_clock(monkeypatch, virtual_clock)
    link = _FakeSerialCivLink(ptt_off_answer=answer)
    radio = Icom7610SerialRadio(device="/dev/ttyUSB0", civ_link=link)
    radio._civ_get_timeout = 0.2
    try:
        await _connect_serial_on_clock(radio, virtual_clock)
        release = asyncio.create_task(_force_receive(radio))
        await virtual_clock.elapse(radio._civ_min_interval)
        if answer is None:
            # Both the unkey and its fallback read go unanswered.
            await virtual_clock.elapse(
                radio._civ_get_timeout + TX_READ_DEADLINE_SECONDS
            )
        result = await release
        sent = list(link.sent_frames)
    finally:
        await radio.disconnect()

    assert result is expected
    assert sent == [
        bytes(radio._commands.get_transceiver_id(to_addr=radio._radio_addr)),
        bytes(radio._commands.ptt_off(to_addr=radio._radio_addr)),
    ] + (
        [build_civ_frame(radio._radio_addr, CONTROLLER_ADDR, 0x1C, sub=0)]
        if answer is None
        else []
    )


async def _force_receive(radio: IcomRadio) -> ActuationResult:
    return await radio.actuate(
        _token(), ActuationOperation.FORCE_RECEIVE, is_current=lambda: True
    )


def _scope_civ_clock(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    # The legacy shim can replace a parent package's module attribute.
    for name in (
        "rigplane.runtime.radio",
        "rigplane.core.civ",
        "rigplane.runtime._civ_rx",
        "rigplane.backends._icom_serial_base",
    ):
        module = import_module(name)
        virtual_clock.scope_to(monkeypatch, module)
        # Keep sleeps on the loop clock, so only the test advances them.
        monkeypatch.setattr(module, "asyncio", asyncio)


async def _connect_serial_on_clock(
    radio: Icom7610SerialRadio, virtual_clock: VirtualClock
) -> None:
    connecting = asyncio.create_task(radio.connect())
    await virtual_clock.elapse(radio._civ_min_interval)
    await connecting


@pytest.mark.parametrize("error", [TimeoutError, StaleBeforeWireError])
@pytest.mark.parametrize("verified_rx", [False, True])
async def test_pre_wire_release_failure_still_requires_verified_rx_readback(
    error, verified_rx
):
    radio = _profile_bound_radio()
    radio._send_civ_raw = AsyncMock(side_effect=error("unavailable before dispatch"))
    radio.read_transmit_state = AsyncMock(
        return_value=TxStateReading(
            value=False if verified_rx else None,
            verified_readback=verified_rx,
            failure=None if verified_rx else "read-error",
        )
    )

    def current():
        return True

    release = radio.actuate(
        _token(), ActuationOperation.FORCE_RECEIVE, is_current=current
    )
    if verified_rx:
        assert await release is ActuationResult.ACCEPTED
    elif error is TimeoutError:
        assert await release is ActuationResult.UNCERTAIN
    else:
        # The lane tells a release that was never sent by this error.
        with pytest.raises(StaleBeforeWireError):
            await release
    radio.read_transmit_state.assert_awaited_once_with(
        priority=Priority.FORCE_RELEASE, is_current=current
    )


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_a_late_answer_to_a_timed_out_unkey_does_not_settle_the_next(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> None:
    """MOR-2860: FB names no command, so an FB in the second unkey's window may be
    the first one's late answer; one answer window later an FB counts again.

    MOR-5293: every stamp AND every timer that decides this (the unclaimed-answer
    stamp, the next actuation's start, the ACK waits and the readback deadline)
    runs on one virtual clock, so a slow loop cannot move the second unkey past
    the answer window. The past-window product path is MOR-5293's follow-up.
    """
    from rigplane.core.civ import PttReplyLedger

    # The legacy shim can replace a parent package's module attribute.
    for name in (
        "rigplane.runtime.radio",
        "rigplane.core.civ",
        "rigplane.runtime._civ_rx",
        "rigplane.backends._icom_serial_base",
    ):
        module = import_module(name)
        virtual_clock.scope_to(monkeypatch, module)
        # Keep sleeps on the same loop clock as wait()/wait_for().
        monkeypatch.setattr(module, "asyncio", asyncio)
    link = _FakeSerialCivLink(ptt_off_answer=None)
    radio = Icom7610SerialRadio(device="/dev/ttyUSB0", civ_link=link)
    radio._civ_get_timeout = 0.5
    radio._civ_runtime._ptt_ledger = PttReplyLedger(
        clock=virtual_clock, answer_window=radio._civ_get_timeout
    )
    unkey = radio._commands.ptt_off(to_addr=radio._radio_addr)

    async def release() -> ActuationResult:
        task = asyncio.create_task(_force_receive(radio))
        await virtual_clock.elapse(
            2 * radio._civ_min_interval
            + radio._civ_get_timeout
            + TX_READ_DEADLINE_SECONDS
        )
        assert task.done()
        return task.result()

    try:
        connecting = asyncio.create_task(radio.connect())
        await virtual_clock.elapse(radio._civ_min_interval)
        assert connecting.done()
        connecting.result()
        assert radio.connected

        results = [await release()]
        assert link.sent_frames.count(unkey) == 1
        unclaimed = radio._civ_request_tracker.ack_unclaimed_at
        assert unclaimed is not None
        assert virtual_clock() - unclaimed <= radio._civ_get_timeout
        link.queue_response_on_send(
            len(link.sent_frames) + 1,
            build_civ_frame(CONTROLLER_ADDR, radio._radio_addr, 0xFB),
        )
        results.append(await release())
        await virtual_clock.elapse(radio._civ_get_timeout + 0.1)
        link.ptt_off_answer = 0xFB
        results.append(await release())
        assert link.sent_frames.count(unkey) == 3
    finally:
        await radio.disconnect()

    assert results == [
        ActuationResult.UNCERTAIN,
        ActuationResult.UNCERTAIN,
        ActuationResult.ACCEPTED,
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_an_unkey_after_a_dropped_write_sink_stays_uncertain(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    """MOR-2860: a fire-and-forget write still unanswered when the unkey starts
    loses its sink, so an FB in the unkey's window may be that write's."""
    _scope_civ_clock(monkeypatch, virtual_clock)
    link = _FakeSerialCivLink()
    radio = Icom7610SerialRadio(device="/dev/ttyUSB0", civ_link=link)
    radio._civ_get_timeout = 0.2
    try:
        await _connect_serial_on_clock(radio, virtual_clock)
        write = asyncio.create_task(
            radio._send_civ_raw(
                build_civ_frame(radio._radio_addr, CONTROLLER_ADDR, 0x0F, data=b"\x01"),
                wait_response=False,
            )
        )
        await virtual_clock.elapse(radio._civ_min_interval)
        await write
        release = asyncio.create_task(_force_receive(radio))
        # The fake returns FB for the unkey and nothing for the fallback read.
        await virtual_clock.elapse(
            2 * radio._civ_min_interval
            + radio._civ_get_timeout
            + TX_READ_DEADLINE_SECONDS
        )
        result = await release
        assert parse_civ_frame(link.sent_frames[-1]).data == b""
    finally:
        await radio.disconnect()

    assert result is ActuationResult.UNCERTAIN


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_an_unkey_after_an_expired_read_sink_is_confirmed_by_its_fb(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    """MOR-4384: an expired READ sink leaves the unkey's FB unambiguous.

    A read is never answered with FB, so a background read whose answer
    window closed unanswered (a poll lost while the link dropped) cannot
    own the FB in the unkey's window: the release is confirmed, not left
    uncertain. Only an unanswered WRITE makes that FB ambiguous (the case
    above). Under the TX fault matrix's silent drop, dozens of poll reads
    expire at once; flagging each one kept every release uncertain.
    """
    _scope_civ_clock(monkeypatch, virtual_clock)
    link = _FakeSerialCivLink()
    radio = Icom7610SerialRadio(device="/dev/ttyUSB0", civ_link=link)
    radio._civ_get_timeout = 0.2
    try:
        await _connect_serial_on_clock(radio, virtual_clock)
        tracker = radio._civ_request_tracker
        key = CivRequestKey(command=0x15, sub=0x02)
        sink = tracker.register_ack(wait=False, response_key=key, refused_read=key)
        assert isinstance(sink, int)
        tracker.mark_sent(virtual_clock(), token=sink)
        await virtual_clock.elapse(radio._civ_get_timeout + 0.001)
        radio._civ_runtime._cleanup_stale_civ_waiters()
        assert tracker.ack_sink_count == 0
        result = await _force_receive(radio)
    finally:
        await radio.disconnect()

    assert result is ActuationResult.ACCEPTED


@pytest.mark.asyncio
@pytest.mark.timeout(10)
async def test_a_refused_unkey_after_a_lost_write_fb_is_never_accepted_blind(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    """MOR-4384 P0: a bare reply settling a sink while the unkey waits is ambiguous.

    1. Write A (fire-and-forget) loses its FB -- in the field the key-on.
    2. The unkey B is refused with FA (the radio stays keyed); A's sink is
       the oldest open entry and takes that FA.
    3. A concurrent raw transaction C (expect="ack") is accepted with FB;
       B, older than C, takes C's FB.
    B "succeeded" on somebody else's answer. The release must not be
    ACCEPTED without the PTT readback.
    """
    _scope_civ_clock(monkeypatch, virtual_clock)
    link = _FakeSerialCivLink(ptt_off_answer=0xFA)
    radio = Icom7610SerialRadio(device="/dev/ttyUSB0", civ_link=link)
    radio._civ_get_timeout = 0.5
    try:
        await _connect_serial_on_clock(radio, virtual_clock)
        runtime, tracker = radio._civ_runtime, radio._civ_request_tracker
        write = asyncio.create_task(
            radio._send_civ_raw(
                build_civ_frame(radio._radio_addr, CONTROLLER_ADDR, 0x0F, data=b"\x01"),
                wait_response=False,
            )
        )
        await virtual_clock.elapse(radio._civ_min_interval)
        await write  # A: the fake never answers it
        sent_before = len(link.sent_frames)
        release = asyncio.ensure_future(_force_receive(radio))
        await virtual_clock.elapse(radio._civ_min_interval)
        await await_until(
            lambda: not tracker.ack_sink_count, description="B's FA to take A's sink"
        )
        transaction_timeout = 0.5
        transaction = asyncio.ensure_future(
            runtime.execute_civ_transaction(
                build_civ_frame(radio._radio_addr, CONTROLLER_ADDR, 0x17, data=b"\xff"),
                expect="ack",
                timeout=transaction_timeout,
            )
        )
        await virtual_clock.elapse(radio._civ_min_interval)
        # C's FB goes to B. C and any readback from B have no answers left.
        await virtual_clock.elapse(
            radio._civ_min_interval
            + max(transaction_timeout, radio._civ_get_timeout)
            + TX_READ_DEADLINE_SECONDS
        )
        result = await release
        await asyncio.gather(transaction, return_exceptions=True)
        readbacks = [
            frame
            for frame in link.sent_frames[sent_before:]
            if parse_civ_frame(frame).command == 0x1C
            and parse_civ_frame(frame).sub == 0x00
            and not parse_civ_frame(frame).data
        ]
    finally:
        await radio.disconnect()

    assert result is not ActuationResult.ACCEPTED or readbacks, (
        "the refused unkey was accepted on another command's FB, unverified"
    )
    assert result is not ActuationResult.ACCEPTED


@pytest.mark.asyncio
async def test_force_release_overtakes_queued_abort_without_preempting_active() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    executed: list[bytes] = []

    async def execute(payload: bytes, _wait_response: bool) -> None:
        executed.append(payload)
        if payload == b"active":
            entered.set()
            await release.wait()

    commander = IcomCommander(execute)
    commander.start()
    active = asyncio.create_task(commander.send(b"active", priority=Priority.NORMAL))
    abort = None
    late_on = None
    force = None
    try:
        await asyncio.wait_for(entered.wait(), 1)
        abort = asyncio.create_task(commander.send(b"stop-cw", priority=Priority.ABORT))
        late_on = asyncio.create_task(
            commander.send(b"late-on", priority=Priority.IMMEDIATE)
        )
        await asyncio.sleep(0)
        force = asyncio.create_task(
            commander.send(b"force-off", priority=Priority.FORCE_RELEASE)
        )
        await asyncio.sleep(0)

        assert executed == [b"active"]
        release.set()
        await asyncio.wait_for(asyncio.gather(active, force, abort, late_on), 1)
        assert executed == [b"active", b"force-off", b"stop-cw", b"late-on"]
    finally:
        release.set()
        for task in (active, force, abort, late_on):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (active, force, abort, late_on) if task is not None),
            return_exceptions=True,
        )
        await commander.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["IC-705", "IC-7610"])
@pytest.mark.parametrize(
    "operation", [ActuationOperation.PTT_ON, ActuationOperation.TRANSMIT_ON]
)
async def test_unsupported_profile_refuses_before_any_io(model, operation) -> None:
    radio = IcomRadio("", model=model)
    radio._commands = BoundCommands(
        CommandMap({}),
        {"ptt_on": "test manufacturer command table"},
    )
    radio._send_civ_raw = AsyncMock(side_effect=AssertionError("I/O attempted"))

    with pytest.raises(ManagedTxActuationRefused) as refused:
        await radio.actuate(_token(), operation, is_current=lambda: True)

    assert refused.value.reason is ManagedTxRefusalReason.OTHER
    radio._send_civ_raw.assert_not_awaited()


@pytest.mark.asyncio
async def test_commander_propagates_currency_to_final_executor() -> None:
    observed: list[Callable[[], bool] | None] = []

    async def execute(
        _payload: bytes,
        _wait_response: bool,
        *,
        is_current: Callable[[], bool] | None = None,
    ) -> None:
        observed.append(is_current)

    commander = IcomCommander(execute)

    def current() -> bool:
        return True

    commander.start()
    try:
        await commander.send(b"managed", is_current=current)
    finally:
        await commander.stop()

    assert observed == [current]


@pytest.mark.asyncio
async def test_provider_replacement_cannot_retarget_queued_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    radio = _profile_bound_radio()
    entered = asyncio.Event()
    old_transport = _TrackedTransport(entered=entered)
    replacement = _TrackedTransport()
    radio._civ_transport = old_transport
    radio._connected = True
    radio._civ_min_interval = 0.0
    monkeypatch.setattr(radio._civ_runtime, "start_pump", lambda: None)
    commander = IcomCommander(radio._civ_runtime.execute_civ_raw)
    radio._commander = commander
    commander.start()
    blocker = asyncio.create_task(
        radio._send_civ_raw(
            build_civ_frame(radio._radio_addr, CONTROLLER_ADDR, 0x55, data=b"\x01"),
            wait_response=False,
        )
    )
    currency = {"current": True}
    on = None
    try:
        await asyncio.wait_for(entered.wait(), 1)
        on = asyncio.create_task(
            radio.actuate(
                _token(),
                ActuationOperation.PTT_ON,
                is_current=lambda: currency["current"],
            )
        )
        await asyncio.sleep(0)
        currency["current"] = False
        radio._civ_transport = replacement
        old_transport.release.set()
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(blocker, 1)
        with pytest.raises(ManagedTxActuationRefused) as refused:
            await asyncio.wait_for(on, 1)
        assert refused.value.reason is ManagedTxRefusalReason.OTHER
        assert len(old_transport.sent) == 1
        assert replacement.sent == []
    finally:
        old_transport.release.set()
        for task in (blocker, on):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (blocker, on) if task is not None),
            return_exceptions=True,
        )
        await commander.stop()
        radio._commander = None
        radio._civ_transport = None
        radio._connected = False


@pytest.mark.asyncio
async def test_a_key_written_in_time_is_accepted_when_its_limit_passes_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    radio = _profile_bound_radio()
    entered = asyncio.Event()
    transport = _TrackedTransport(entered=entered)
    radio._civ_transport = transport
    fake_connected(radio)
    radio._civ_min_interval = 0.0
    monkeypatch.setattr(radio._civ_runtime, "start_pump", lambda: None)
    in_time = {"yes": True}
    check = WriteCheck(ready=lambda: in_time["yes"], holds=lambda: True)
    on = asyncio.create_task(
        radio.actuate(_token(), ActuationOperation.PTT_ON, is_current=check)
    )
    await entered.wait()
    assert not check.written
    in_time["yes"] = False
    transport.release.set()
    assert await on is ActuationResult.ACCEPTED
    assert check.written
    assert len(transport.sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_response", [False, True])
async def test_serial_writer_rechecks_managed_currency(
    monkeypatch: pytest.MonkeyPatch, wait_response: bool
) -> None:
    gate = asyncio.Event()
    link, _, writer = await _make_link(writer=_FakeWriter(drain_gate=gate))
    transport = SerialCivTransport(link)
    radio = _profile_bound_radio()
    radio._civ_transport = transport
    fake_connected(radio)
    monkeypatch.setattr(radio._civ_runtime, "start_pump", lambda: None)
    state = {"current": True, "calls": 0}
    entered = asyncio.Event()
    on = None

    def is_current() -> bool:
        state["calls"] += 1
        if state["calls"] == 1 + wait_response:
            entered.set()
        return state["current"]

    try:
        await link.send(b"\x98\xe0\x03")
        await asyncio.wait_for(writer.drain_started.wait(), 1)
        on = asyncio.create_task(
            radio._civ_runtime.execute_civ_raw(
                radio._commands.ptt_on(to_addr=radio._radio_addr),
                wait_response=wait_response,
                is_current=is_current,
            )
        )
        await asyncio.wait_for(entered.wait(), 1)
        state["current"] = False
        gate.set()
        with pytest.raises(ConnectionError, match="managed TX attempt is stale"):
            await asyncio.wait_for(on, 1)
        assert len(writer.writes) == 1, "stale ON reached serial writer"
        assert transport.send_seq == transport._udp_error_count == 0
        assert radio._civ_request_tracker.pending_count == 0
        assert link.ready and link._write_queue.empty()
    finally:
        await _cleanup_writes(link, [on] if on else [], writer)


@pytest.fixture(params=["lan", "7610-serial", "7300-serial"])
async def _connected_release_radio(request, monkeypatch):
    from rigplane.backends.ic7300 import Ic7300SerialRadio
    from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
    from rigplane_testkit.icom import MockIcomRadio
    from rigplane_testkit.serial import CivSerialFake

    sim = None
    fake = None
    if request.param == "lan":
        sim = MockIcomRadio(stateful_ptt=True, unsolicited_civ=False)
        await sim.start()
        radio = IcomRadio(
            "127.0.0.1",
            port=sim.control_port,
            username="testuser",
            password="testpass",
            model="IC-7610",
        )
    else:
        model = "IC-7610" if request.param == "7610-serial" else "IC-7300"
        fake = CivSerialFake(model=model)
        link = SerialCivLink(
            device="/dev/fake", open_serial_connection=fake.open_serial_connection
        )
        cls = Icom7610SerialRadio if model == "IC-7610" else Ic7300SerialRadio
        radio = cls(
            device="/dev/fake", civ_link=link, _enumerate_serial_ports_fn=lambda: []
        )

    # Connect before installing virtual time so the UDP handshake can use its
    # own pacing. Keep the same startup shortcuts without patching asyncio.
    try:
        if sim is not None:
            with monkeypatch.context() as startup:
                control_phase = import_module("rigplane.runtime._control_phase")
                startup.setattr(
                    control_phase, "wait_for_radio_startup_ready", AsyncMock()
                )
                startup.setattr(CoreRadio, "_fetch_initial_state", AsyncMock())
                await radio.connect()
        else:
            await radio.connect()
        yield radio, sim, fake
    finally:
        try:
            await radio.disconnect()
        finally:
            if sim is not None:
                await sim.stop()


@pytest.fixture
async def release_radio(_connected_release_radio, virtual_clock, monkeypatch):
    from tx_observation_fakes import civ_transmit_state_reply

    radio, sim, fake = _connected_release_radio
    script = {"read": "rx", "off": "drop-ack", "reads": 0, "offs": 0}
    read_sent = asyncio.Event()

    def answer(frame, original):
        if frame.command == 0x1C and frame.sub == 0:
            if frame.data == b"\x00":
                script["offs"] += 1
                if script["off"] == "nak":
                    return build_civ_frame(CONTROLLER_ADDR, radio._radio_addr, 0xFA)
                return original if script["off"] == "ack" else None
            if not frame.data:
                script["reads"] += 1
                read_sent.set()
                return civ_transmit_state_reply(script["read"], radio._radio_addr)
        return original

    if sim is not None:
        dispatch = sim._dispatch_civ

        def lan(cmd, payload, from_addr):
            raw = build_civ_frame(sim._radio_addr, from_addr, cmd, data=payload)
            frame = parse_civ_frame(raw)
            original = (
                None
                if script["off"] == "lost" and frame.data == b"\x00" and cmd == 0x1C
                else dispatch(cmd, payload, from_addr)
            )
            return answer(frame, original)

        monkeypatch.setattr(sim, "_dispatch_civ", lan)
    else:
        dispatch = fake._answer

        def serial(frame, conn, raw):
            original = (
                None
                if script["off"] == "lost"
                and frame.command == 0x1C
                and frame.data == b"\x00"
                else dispatch(frame, conn, raw)
            )
            return answer(frame, original)

        monkeypatch.setattr(fake, "_answer", serial)
    script["ptt"] = (lambda: sim.ptt_on) if sim is not None else (lambda: fake.ptt)
    radio._civ_get_timeout = 0.03
    monkeypatch.setattr(CoreRadio, "_PTT_READBACK_SETTLE_S", 0.001)
    radio._civ_min_interval = 0
    radio._civ_runtime._ptt_ledger = None
    assert radio.connected
    runtime = radio._civ_runtime
    raw = build_civ_frame(radio._radio_addr, CONTROLLER_ADDR, 0x1C, sub=0)

    async def inject(shape="rx", generation=None):
        frame = parse_civ_frame(civ_transmit_state_reply(shape, radio._radio_addr))
        await runtime._route_civ_frame(
            frame, generation=radio._civ_epoch if generation is None else generation
        )
        return frame

    async def start_read(wait_response=False):
        read_sent.clear()
        pending = asyncio.create_task(
            runtime.execute_civ_raw(raw, wait_response=wait_response)
        )
        await await_until(
            read_sent.is_set, timeout=1, description="the fake's PTT read dispatch"
        )
        return pending, runtime._ptt_reply_ledger._owed[-1]

    async def replay(packet):
        packet_queue = radio._civ_transport._packet_queue
        packet_queue.put_nowait(packet)
        # A normal answer wakes a serial pump already awaiting its link reader.
        await runtime.execute_civ_raw(
            build_civ_frame(radio._radio_addr, CONTROLLER_ADDR, 0x03),
            wait_response=False,
        )
        await await_until(packet_queue.empty, description="the RX pump to take replay")

    with monkeypatch.context() as clock_scope:
        _scope_civ_clock(clock_scope, virtual_clock)
        yield radio, script, read_sent, replay, inject, start_read


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "_connected_release_radio,case,prior,answer,expected",
    [
        (transport, *row)
        for transport in ("lan", "7610-serial", "7300-serial")
        for row in [
            ("A1a-silent", "silence", "rx", "uncertain"),
            ("A1b-beyond-L", "expired", "stale", "accepted"),
            ("A2-malformed", "unmapped", "rx", "uncertain"),
            ("A2-broadcast", "broadcast", "rx", "uncertain"),
            ("A3a-owed", "silence", "rx", "uncertain"),
            ("A3b-twin", "cached", "twin", "uncertain"),
            ("A3c-after-Q", "cached", "twin", "uncertain"),
            ("A4-sink", "sink", "rx", "uncertain"),
            ("A5-nak", "refusal", "rx", "uncertain"),
            ("A6-rx", None, "rx", "accepted"),
            ("A6-tx", None, "tx_cat", "uncertain"),
            ("A7-second-emission", None, "rx", "accepted"),
            ("A8-orphan", "orphan", "rx", "uncertain"),
            ("A9-generation", "generation", "rx", "accepted"),
            ("A10-fb", None, "ack", "uncertain"),
            ("A10-fa", None, "refusal", "uncertain"),
            ("E0-single-reply-limit", None, "foreign", "accepted"),
            ("E-in-code-predispatch", "orphan", "rx", "uncertain"),
            ("E-in-code-settle-read", None, "settle", "uncertain"),
            ("E-in-code-settle-release", None, "settle", "uncertain"),
            ("FIFO-LAN-benign", None, "concurrent", "accepted"),
            ("new-header", None, "re-emitted", "accepted"),
            ("B-malformed", None, "unmapped", "uncertain"),
            ("B-broadcast", None, "broadcast", "uncertain"),
            ("clean-fb", None, "rx", "accepted"),
            ("clean-fa", None, "rx", "rejected"),
            ("ambiguous-fa", None, "rx", "accepted"),
            ("unsupported-read", None, "rx", "uncertain"),
        ]
        if row[1] != "cached" or transport == "lan"
    ],
    indirect=["_connected_release_radio"],
)
async def test_two_read_release_matrix(
    release_radio, monkeypatch, virtual_clock, case, prior, answer, expected
):
    from dataclasses import replace
    from _helpers import wrap_civ_in_udp
    from tx_observation_fakes import civ_transmit_state_reply
    from rigplane.core.civ import PttReplyLedger
    from rigplane.core.exceptions import CommandRejectedError, TimeoutError
    from rigplane.runtime._civ_rx import _PttReadContext

    radio, script, read_sent, replay, inject, start_read = release_radio
    runtime = radio._civ_runtime
    runtime._ptt_ledger = ledger = PttReplyLedger(clock=virtual_clock, answer_window=2)
    answer_window = radio._civ_get_timeout + 0.001

    blocked = prior not in (None, "expired", "cached", "generation")
    script["read"] = "silence"
    if prior not in (None, "orphan"):
        waiter = prior in ("unmapped", "broadcast", "refusal", "silence", "cached")
        pending, a = await start_read(waiter)
        if prior in ("unmapped", "broadcast", "refusal"):
            await inject(prior)
        if prior == "silence":
            await virtual_clock.elapse(answer_window)
        if prior in ("refusal", "silence"):
            with pytest.raises(
                CommandRejectedError if prior == "refusal" else TimeoutError
            ):
                await pending
        elif prior != "cached":
            await pending
        assert (
            ledger._owed[0] is a and a.answered_by is None and ledger.orphan_count == 0
        )
        if prior == "sink":
            radio._civ_request_tracker.expire_ack_sinks(answer_window=0.0)
        if prior == "generation":
            retired = radio._civ_epoch
            runtime.advance_generation("test replacement")
            # Every session change restarts the pump on the new generation
            # (``_control_phase.py: _connect_once``).
            runtime.retire_pump()
            runtime.start_pump()
            # MOR-6189: A's debt ended with its session, and the retired
            # pump's late answer neither pays a read of the new one nor
            # counts as an orphan.
            await inject("rx", generation=retired)
            assert ledger.owed_count == 0 and ledger.orphan_count == 0
    if prior == "orphan":
        await inject()
    # MOR-6189: the reads a replaced session owed hold the next one for as
    # long as their answers could still arrive.
    if prior in ("expired", "generation"):
        assert script["ptt"]() is False
        # While the ledger ages, virtual time can outrun LAN watchdog keepalives.
        if not isinstance(radio._civ_transport, SerialCivTransport):
            await runtime.stop_data_watchdog()
        await virtual_clock.elapse(ledger.lifetime + 0.001)
    if answer == "re-emitted" or case.startswith("A6-"):
        script["read"] = "rx"
        before = script["reads"]
        readback = asyncio.create_task(radio.read_transmit_state())
        await await_until(
            lambda: readback.done() or (script["reads"] > before and ledger.eligible()),
            description="the preliminary RX reply to reach the ledger",
        )
        if not readback.done():
            await virtual_clock.elapse(radio._PTT_READBACK_SETTLE_S)
        assert (await readback).value is False
        assert ledger.eligible() and ledger.orphan_count == 0
    if answer in ("stale", "re-emitted"):
        radio._civ_request_tracker.expire_ack_sinks(answer_window=0.0)
        await radio.actuate(
            _token(), ActuationOperation.PTT_ON, is_current=lambda: True
        )
        await await_until(
            lambda: not radio._civ_request_tracker.ack_sink_count,
            description="the keyed radio's stale ACK sinks to drain",
        )
        script["off"] = "lost"
    if case in ("clean-fb", "clean-fa", "ambiguous-fa"):
        script["off"] = "ack" if case == "clean-fb" else "nak"
        if case == "ambiguous-fa":
            radio._civ_request_tracker.note_ack_unclaimed()
    if case == "unsupported-read":
        radio._profile = replace(radio._profile, command_names=frozenset())
    held = answer in (
        "stale",
        "re-emitted",
        "foreign",
        "concurrent",
        "twin",
        "ack",
        "refusal",
    )
    script["read"] = "silence" if held else "rx" if answer == "settle" else answer
    if prior == "cached":
        packet = wrap_civ_in_udp(
            civ_transmit_state_reply("rx", radio._radio_addr), seq=0
        )
        await replay(packet)
        assert await pending is a.answered_by
        assert ledger.eligible() and ledger.orphan_count == 0
        if case == "A3c-after-Q":
            runtime._ptt_reply_packets[packet] -= 2.1
    read_sent.clear()
    before = script["reads"]
    offs_before = script["offs"]
    note_dispatch = runtime._note_ptt_dispatch
    read_context = None

    def observe(frame, is_current=None):
        nonlocal read_context
        entry = note_dispatch(frame, is_current)
        if not isinstance(is_current, _PttReadContext):
            return entry
        read_context = is_current
        if answer == "settle":
            current = is_current.is_current

            def settle_current():
                if (
                    asyncio.current_task() is task
                    and is_current.entry.answered_by is not None
                ):
                    ledger.note_reply(
                        parse_civ_frame(
                            civ_transmit_state_reply("rx", radio._radio_addr)
                        )
                    )
                return current is None or current()

            is_current.is_current = settle_current
        return entry

    monkeypatch.setattr(runtime, "_note_ptt_dispatch", observe)
    task = asyncio.create_task(
        radio.read_transmit_state()
        if case.endswith("settle-read")
        else _force_receive(radio)
    )
    try:
        if not case.endswith("settle-read") and script["off"] in ("drop-ack", "lost"):
            await await_until(
                lambda: script["offs"] > offs_before,
                description="the fake to receive the unanswered unkey",
            )
            await virtual_clock.elapse(answer_window)
        if held:
            await await_until(
                read_sent.is_set, timeout=1, description="the held release read"
            )
            if answer == "concurrent":
                pending, c = await start_read()
                await pending
                b = ledger._owed[0]
                # Both fake reads are silent. Injection routes B's first answer
                # before the settle timer can run, with C's entry still owed.
                assert await inject() is b.answered_by and c.answered_by is None
            elif answer == "twin":
                await replay(packet)
            elif answer == "re-emitted":
                await replay(
                    wrap_civ_in_udp(
                        civ_transmit_state_reply("rx", radio._radio_addr), seq=321
                    )
                )
            else:
                await inject(answer if answer in ("ack", "refusal") else "rx")
        if answer in ("twin", "ack"):
            # A duplicate packet and a bare FB cannot settle the held read.
            await virtual_clock.elapse(TX_READ_DEADLINE_SECONDS)
        else:
            await await_until(
                lambda: (
                    task.done()
                    or (
                        read_context is not None
                        and read_context.entry is not None
                        and read_context.entry.answered_by is not None
                        and read_context.entry.answered_by.data == b"\x00"
                    )
                ),
                timeout=1,
                description="the release result or its RX reply to reach the ledger",
            )
            if not task.done():
                await virtual_clock.elapse(radio._PTT_READBACK_SETTLE_S)
        result = await task
        if case.endswith("settle-read"):
            assert result.value is None and result.failure == "unverifiable-provenance"
        else:
            assert result is ActuationResult(expected)
        if answer == "settle":
            assert ledger.orphan_count == 1
            assert (await radio.read_transmit_state()).failure == "not-quiescent"
        no_read = blocked or case in ("clean-fb", "clean-fa", "unsupported-read")
        assert script["reads"] - before == (
            0 if no_read else 1 + (answer == "concurrent")
        )
        if answer in ("stale", "re-emitted"):
            assert script["ptt"]() is True
        if blocked and prior != "orphan":
            assert ledger._owed[0] is a and a.answered_by is None
            assert await inject() is a.answered_by
            assert ledger.owed_count == ledger.orphan_count == 0
        if case == "A7-second-emission":
            await inject()
            assert not runtime._ptt_reply_ledger.eligible()
        if not case.endswith("settle-read"):
            assert script["offs"] > 0
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.timeout(30)
async def test_normal_polling_confirms_on_first_eligible_retry(
    release_radio, monkeypatch, virtual_clock
):
    from rigplane.runtime._civ_rx import _PttReadContext

    radio, script, _, _, inject, start_read = release_radio
    runtime = radio._civ_runtime
    confirmations = []
    note_dispatch = runtime._note_ptt_dispatch

    def observe(frame, is_current=None):
        entry = note_dispatch(frame, is_current)
        if isinstance(is_current, _PttReadContext):
            confirmations.append(is_current.entry)
        return entry

    monkeypatch.setattr(runtime, "_note_ptt_dispatch", observe)
    raw = build_civ_frame(radio._radio_addr, CONTROLLER_ADDR, 0x1C, sub=0)
    script["read"] = "silence"
    pending, a = await start_read()
    await pending
    offs_before = script["offs"]
    initial_release = asyncio.create_task(_force_receive(radio))
    await await_until(
        lambda: script["offs"] > offs_before,
        description="the fake to receive the first unanswered unkey",
    )
    await virtual_clock.elapse(radio._civ_get_timeout + 0.001)
    assert await initial_release is ActuationResult.UNCERTAIN
    assert not confirmations
    assert await inject() is a.answered_by
    script["read"] = "rx"
    ledger = runtime._ptt_reply_ledger
    poll_period = 0.02
    poll_at = next_poll_at = virtual_clock.now

    async def polling():
        nonlocal next_poll_at
        while True:
            await runtime.execute_civ_raw(raw, wait_response=False)
            next_poll_at = virtual_clock.now + poll_period
            await asyncio.sleep(poll_period)

    async def confirmed_release() -> None:
        while True:
            result = await _force_receive(radio)
            if confirmations:
                assert result is ActuationResult.ACCEPTED
                assert confirmations[0].answered_by.data == b"\x00"
                return
            assert result is ActuationResult.UNCERTAIN

    offs_before = script["offs"]
    reads_before = script["reads"]
    poller = asyncio.create_task(polling())
    release = asyncio.create_task(confirmed_release())
    try:
        await await_until(
            lambda: script["offs"] > offs_before,
            description="the fake to receive the retry's unanswered unkey",
        )
        offs_before = script["offs"]
        unkey_deadline = virtual_clock.now + radio._civ_get_timeout
        max_steps = 8
        for _ in range(max_steps):
            # Stop at each poll wake or dropped ACK deadline. Let the pump
            # route the resulting reply with virtual time held at that point.
            if poll_at <= unkey_deadline:
                await virtual_clock.elapse(poll_at - virtual_clock.now)
                await await_until(
                    lambda: (
                        next_poll_at > poll_at
                        and script["reads"] > reads_before
                        and ledger.eligible()
                    ),
                    description="the poll reply to reach the ledger",
                )
                reads_before = script["reads"]
                poll_at = next_poll_at
                continue

            await virtual_clock.elapse(unkey_deadline - virtual_clock.now)
            await await_until(
                lambda: (
                    release.done()
                    or (confirmations and confirmations[0].answered_by is not None)
                    or script["offs"] > offs_before
                ),
                description="the confirmation reply or the next unanswered unkey",
            )
            if confirmations and not release.done():
                await virtual_clock.elapse(radio._PTT_READBACK_SETTLE_S)
                await await_until(release.done, description="the confirmed release")
            if release.done():
                break
            offs_before = script["offs"]
            unkey_deadline = virtual_clock.now + radio._civ_get_timeout
        else:
            pytest.fail(
                f"No eligible polling retry confirmed the release in {max_steps} steps"
            )
        await release
        assert script["reads"] >= 3
    finally:
        poller.cancel()
        release.cancel()
        await asyncio.gather(poller, release, return_exceptions=True)
