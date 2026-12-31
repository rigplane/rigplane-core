# mypy: disable-error-code=untyped-decorator
"""MOR-7023: the radio accepted our PTT-off and still transmits.

The user is told, and the next PTT-off from any program reaches the radio.
Core sends nothing by itself, and nothing at all once the radio has read
receive: from then on a transmission may be the operator's.

The rows run on the real effect lane; only the radio behind it is faked.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from rigplane.runtime.managed_tx_authority import (
    RELEASE_CHECK_DELAY_S,
    TOT_EXPIRED_LAST_ERROR,
    ManagedTxAuthority,
)
from rigplane.runtime.managed_tx_effect_lane import (
    ManagedTxEffectLane,
    note_received,
    note_written,
)
from rigplane.runtime.managed_tx_state import (
    RELEASE_UNCONFIRMED_NOTICE,
    AbortOperation,
    ActuationOperation,
    ActuationResult,
    EffectToken,
    ManagedTxOutcome,
)
from test_managed_tx_not_transmitting import (
    FakeClock,
    FakeProbe,
    LegacyProbe,
    _authority,
)
from test_managed_tx_release_record import _NoReadbackProbe

KEYED_AT = 100.0
RELEASED_AT = 105.0
CHECK_AT = RELEASED_AT + RELEASE_CHECK_DELAY_S
LIMIT_AT = KEYED_AT + 10.0  # ``FakeConfigStore`` allows 10 s
_OFF = ActuationOperation.FORCE_RECEIVE


class _Radio:
    """Asks right before each write, as a real backend does.

    ``before`` runs while a PTT-off waits for its write, ``after`` between the
    write and the answer.
    """

    def __init__(self) -> None:
        self.written: list[ActuationOperation] = []
        self.before: Callable[[], None] = lambda: None
        self.after: Callable[[Callable[[], bool]], None] = lambda _check: None
        self.on_result = ActuationResult.ACCEPTED
        self.off_result = ActuationResult.ACCEPTED

    @property
    def offs(self) -> int:
        return self.written.count(_OFF)

    def abort_applicable(self, operation: AbortOperation) -> bool:
        return False

    async def actuate(
        self,
        token: EffectToken,
        operation: ActuationOperation | AbortOperation,
        *,
        is_current: Callable[[], bool],
    ) -> ActuationResult:
        assert isinstance(operation, ActuationOperation)
        if operation is _OFF:
            self.before()
        if not is_current():
            return ActuationResult.REJECTED
        note_written(is_current)
        self.written.append(operation)
        if operation is not _OFF:
            return self.on_result
        self.after(is_current)
        return self.off_result


def _station(probe: object) -> tuple[ManagedTxAuthority, FakeClock, _Radio]:
    clock, radio = FakeClock(KEYED_AT), _Radio()
    lane = ManagedTxEffectLane(radio, clock=clock)
    managed, _, _ = _authority(probe, lane, clock)  # type: ignore[arg-type]
    return managed, clock, radio


async def _at(managed: ManagedTxAuthority, clock: FakeClock, now: float) -> None:
    clock.now = now
    for _ in range(3):  # the scheduler takes one due item per pass
        await managed._process_due()


def _read(managed: ManagedTxAuthority, probe: FakeProbe, at: float, tx: bool) -> None:
    """The radio reports its PTT, as the composition hands it over."""
    probe.observe(at, tx=tx)
    managed.note_radio_reading()


async def _released(probe: object) -> tuple[ManagedTxAuthority, FakeClock, _Radio]:
    managed, clock, radio = _station(probe)
    assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
    clock.now = RELEASED_AT
    assert await managed.ptt_up("owner") is ManagedTxOutcome.ACCEPTED
    assert radio.offs == 1
    return managed, clock, radio


async def _still_keyed() -> tuple[ManagedTxAuthority, FakeClock, _Radio, FakeProbe]:
    probe = FakeProbe()
    managed, clock, radio = await _released(probe)
    _read(managed, probe, RELEASED_AT + 0.3, True)
    await _at(managed, clock, CHECK_AT)
    assert await _notice(managed) == RELEASE_UNCONFIRMED_NOTICE
    assert radio.offs == 1
    return managed, clock, radio, probe


async def _notice(managed: ManagedTxAuthority) -> str | None:
    return (await managed.snapshot()).state.notice


async def _assert_nothing_kept(managed: ManagedTxAuthority, radio: _Radio) -> None:
    """No notice, and an off from a program writes nothing."""
    assert await _notice(managed) is None
    offs = radio.offs
    await managed.ptt_up("a-new-client")
    assert radio.offs == offs


@pytest.mark.parametrize("asks", ["owner", "a-new-client"])
async def test_the_next_off_reaches_the_radio(asks: str) -> None:
    managed, _, radio, probe = await _still_keyed()
    try:
        assert await managed.ptt_up(asks) is ManagedTxOutcome.ACCEPTED
        assert radio.offs == 2
        _read(managed, probe, CHECK_AT + 0.3, False)  # it obeys now
        await _assert_nothing_kept(managed, radio)
    finally:
        await managed.close()


async def test_every_off_reaches_a_radio_that_ignores_them() -> None:
    managed, _, radio, _ = await _still_keyed()
    try:
        await managed.ptt_up("owner")
        radio.off_result = ActuationResult.UNCERTAIN
        await managed.ptt_up("owner")
        assert not (await managed.snapshot()).state.release_required
        await managed.force_off()  # UNKEY keeps its own repeats
        assert (await managed.snapshot()).state.release_required
        radio.off_result = ActuationResult.ACCEPTED
        await managed.force_off()
        await managed.ptt_up("owner")
        assert radio.offs == 6
    finally:
        await managed.close()


async def test_core_sends_nothing_by_itself() -> None:
    """The end of the session, a lost link and the time limit are as before."""
    managed, clock, radio, _ = await _still_keyed()
    try:
        await managed.owner_disconnect("owner")
        await managed.release_ours()
        await _at(managed, clock, LIMIT_AT)
        await _at(managed, clock, LIMIT_AT + 60)
        await managed.provider_unavailable()
        assert not (await managed.snapshot()).state.release_required
        await managed.provider_available(8)
        assert radio.offs == 1
    finally:
        await managed.close()


@pytest.mark.parametrize("read_by", ["poll", "poll-before-the-answer", "backend"])
async def test_receive_in_between_ends_the_key(read_by: str) -> None:
    """The operator takes the microphone within the second after our over."""
    probe = FakeProbe()
    managed, clock, radio = _station(probe)

    def answers(check: Callable[[], bool]) -> None:
        if read_by == "backend":
            note_received(check)
        elif read_by == "poll-before-the-answer":
            _read(managed, probe, RELEASED_AT + 0.05, False)

    radio.after = answers
    try:
        await managed.ptt_down("owner")
        clock.now = RELEASED_AT
        await managed.ptt_up("owner")
        if read_by == "poll":
            _read(managed, probe, RELEASED_AT + 0.2, False)
        _read(managed, probe, RELEASED_AT + 0.5, True)
        await _at(managed, clock, CHECK_AT)
        await _assert_nothing_kept(managed, radio)
    finally:
        await managed.close()


async def _new_key(managed: ManagedTxAuthority) -> None:
    assert await managed.ptt_down("next") is ManagedTxOutcome.ACCEPTED
    managed.note_local_tx_start()  # that over is not the subject here


async def _local_tx(managed: ManagedTxAuthority) -> None:
    managed.note_local_tx_start()


async def _new_connection(managed: ManagedTxAuthority) -> None:
    await managed.provider_unavailable()
    await managed.provider_available(8)


@pytest.mark.parametrize("starts", [_new_key, _local_tx, _new_connection])
async def test_what_began_later_is_not_the_kept_key(
    starts: Callable[[ManagedTxAuthority], Awaitable[None]],
) -> None:
    probe = FakeProbe()
    managed, clock, radio = await _released(probe)
    try:
        await starts(managed)
        _read(managed, probe, RELEASED_AT + 0.5, True)
        await _at(managed, clock, CHECK_AT)
        await _assert_nothing_kept(managed, radio)
    finally:
        await managed.force_off()
        await managed.close()


@pytest.mark.parametrize("starts", [_new_key, _local_tx, _new_connection])
async def test_the_notice_goes_with_the_kept_key(
    starts: Callable[[ManagedTxAuthority], Awaitable[None]],
) -> None:
    managed, _, radio, probe = await _still_keyed()
    try:
        if starts is _new_key:
            _read(managed, probe, CHECK_AT + 0.1, False)  # else it is refused
        await starts(managed)
        await _assert_nothing_kept(managed, radio)
    finally:
        await managed.force_off()
        await managed.close()


async def test_a_radio_that_answers_only_after_the_check() -> None:
    probe = FakeProbe()
    managed, clock, radio = await _released(probe)
    try:
        await _at(managed, clock, CHECK_AT)
        assert await _notice(managed) is None  # it has said nothing yet
        _read(managed, probe, CHECK_AT + 0.2, True)
        assert await _notice(managed) == RELEASE_UNCONFIRMED_NOTICE
        await managed.ptt_up("a-new-client")
        assert radio.offs == 2
    finally:
        await managed.close()


async def test_cw_started_during_the_over_may_go_on_after_it() -> None:
    """Only that over: the next one is watched again."""
    probe = FakeProbe()
    managed, clock, radio = _station(probe)
    try:
        await managed.ptt_down("owner")
        managed.note_local_tx_start()
        clock.now = RELEASED_AT
        await managed.ptt_up("owner")
        _read(managed, probe, RELEASED_AT + 0.5, True)
        await _at(managed, clock, CHECK_AT)
        await _assert_nothing_kept(managed, radio)

        _read(managed, probe, CHECK_AT + 1, False)
        clock.now = CHECK_AT + 2
        await managed.ptt_down("owner")
        await managed.ptt_up("owner")
        _read(managed, probe, CHECK_AT + 2.5, True)
        await _at(managed, clock, CHECK_AT + 2 + RELEASE_CHECK_DELAY_S)
        assert await _notice(managed) == RELEASE_UNCONFIRMED_NOTICE
    finally:
        await managed.close()


async def test_the_time_limit_stays_the_reason() -> None:
    probe = FakeProbe()
    managed, clock, radio = _station(probe)
    try:
        await managed.ptt_down("owner")
        await _at(managed, clock, LIMIT_AT)
        assert radio.offs == 1
        _read(managed, probe, LIMIT_AT + 0.5, True)
        await _at(managed, clock, LIMIT_AT + RELEASE_CHECK_DELAY_S)
        state = (await managed.snapshot()).state
        assert state.notice == RELEASE_UNCONFIRMED_NOTICE
        assert state.last_error == TOT_EXPIRED_LAST_ERROR
        _read(managed, probe, LIMIT_AT + 2, False)
        state = (await managed.snapshot()).state
        assert (state.notice, state.last_error) == (None, TOT_EXPIRED_LAST_ERROR)
    finally:
        await managed.close()


@pytest.mark.parametrize("instead", ["receive", "cw-or-tune"])
async def test_an_off_that_still_waits_is_dropped(instead: str) -> None:
    """It was asked for our key; what is on the air now may be the operator."""
    managed, _, radio, probe = await _still_keyed()

    def meanwhile() -> None:
        if instead == "receive":
            _read(managed, probe, CHECK_AT + 0.1, False)
            _read(managed, probe, CHECK_AT + 0.2, True)
        else:
            managed.note_local_tx_start()

    radio.before = meanwhile
    try:
        await managed.ptt_up("owner")
        assert radio.offs == 1
        assert await _notice(managed) is None
        assert not (await managed.snapshot()).state.release_required
    finally:
        await managed.close()


async def test_a_key_that_was_never_sent_is_not_kept() -> None:
    probe = FakeProbe()
    managed, clock, radio = _station(probe)
    preparing, go_on = asyncio.Event(), asyncio.Event()

    async def route_is_ready() -> bool:
        preparing.set()
        await go_on.wait()
        return True

    try:
        key = managed.start_ptt_submission(True, "owner", before_on=route_is_ready)
        await preparing.wait()
        await managed.ptt_up("owner")
        go_on.set()
        await (await key).wait_settlement()
        assert radio.written == [_OFF]
        _read(managed, probe, KEYED_AT + 0.3, True)
        await _at(managed, clock, KEYED_AT + RELEASE_CHECK_DELAY_S)
        await _assert_nothing_kept(managed, radio)
    finally:
        await managed.close()


async def test_a_key_the_radio_refused_is_not_kept() -> None:
    """It may refuse because the operator transmits: that stays theirs."""
    probe = FakeProbe()
    managed, clock, radio = _station(probe)
    radio.on_result = ActuationResult.REJECTED
    try:
        await managed.ptt_down("owner")
        await _at(managed, clock, KEYED_AT + 2)  # the owed release goes out
        assert radio.offs == 1
        _read(managed, probe, KEYED_AT + 2.3, True)
        await _at(managed, clock, KEYED_AT + 3)
        await _assert_nothing_kept(managed, radio)
    finally:
        await managed.close()


@pytest.mark.parametrize("probe", [_NoReadbackProbe(), LegacyProbe(), None])
async def test_a_radio_without_a_readback_is_as_before(probe: object) -> None:
    managed, clock, radio = await _released(probe)
    try:
        if isinstance(probe, FakeProbe):
            probe.observe(RELEASED_AT + 0.3, tx=True)
        managed.note_radio_reading()
        await _at(managed, clock, CHECK_AT)
        await _assert_nothing_kept(managed, radio)
    finally:
        await managed.close()
