# mypy: disable-error-code=untyped-decorator
"""MOR-7023: a key whose OFF the radio accepted, but which may still be on.

An accepted OFF is not the end of a transmission: the radio's own receive
reading is. Until it comes the key stays ours, so the next off, the end of its
session and its own time limit still send PTT-off. A radio that cannot report
transmit has nothing but the accepted command, which then ends the key.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from rigplane.runtime.managed_tx_authority import (
    RELEASE_CHECK_DELAY_S,
    ManagedTxAuthority,
    ReleaseVerdict,
    ShutdownResult,
    TxChannel,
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
    ReleaseGivenUp,
)
from test_managed_tx_not_transmitting import (
    FakeClock,
    FakeConfigStore,
    FakeProbe,
    LegacyProbe,
    _authority,
)
from test_managed_tx_release_record import _NoReadbackProbe

KEYED_AT = 100.0
RELEASED_AT = 105.0
CHECK_AT = RELEASED_AT + RELEASE_CHECK_DELAY_S
#: ``FakeConfigStore`` allows 10 s.
LIMIT_AT = KEYED_AT + 10.0


_OFF = ActuationOperation.FORCE_RECEIVE


class _Radio:
    """A radio behind the real effect radio; it asks right before each write.

    ``before`` runs while a PTT-off waits for its write, ``after`` between the
    write and the answer.
    """

    def __init__(self) -> None:
        self.written: list[ActuationOperation] = []
        self.before: Callable[[], None] = lambda: None
        self.after: Callable[[Callable[[], bool]], None] = lambda _check: None
        self.off_result = ActuationResult.ACCEPTED
        self.on_result = ActuationResult.ACCEPTED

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
    clock, radio = FakeClock(), _Radio()
    radio = ManagedTxEffectLane(radio, clock=clock)
    managed, _, _ = _authority(probe, radio, clock)  # type: ignore[arg-type]
    return managed, clock, radio


def _offs(radio: _Radio) -> int:
    return radio.written.count(_OFF)


async def _at(managed: ManagedTxAuthority, clock: FakeClock, now: float) -> None:
    """One step of the scheduler at ``now``."""
    clock.now = now
    await managed._process_due()


def _read(managed: ManagedTxAuthority, probe: FakeProbe, at: float, tx: bool) -> None:
    """The radio reports its PTT, as the composition hands it over."""
    probe.observe(at, tx=tx)
    managed.note_radio_reading()


async def _released(
    probe: object, *, limit: float | None = 10.0
) -> tuple[ManagedTxAuthority, FakeClock, _Radio]:
    managed, clock, radio = _station(probe)
    managed._config_store = FakeConfigStore(limit)  # type: ignore[assignment]
    clock.now = KEYED_AT
    assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
    clock.now = RELEASED_AT
    assert await managed.ptt_up("owner") is ManagedTxOutcome.ACCEPTED
    assert _offs(radio) == 1
    return managed, clock, radio


async def _still_keyed() -> tuple[ManagedTxAuthority, FakeClock, _Radio, FakeProbe]:
    """The radio accepted the OFF and still reads transmit a second later."""
    probe = FakeProbe()
    managed, clock, radio = await _released(probe)
    _read(managed, probe, RELEASED_AT + 0.3, True)
    await _at(managed, clock, CHECK_AT)
    return managed, clock, radio, probe


@pytest.mark.parametrize("asks", ["owner", "a-new-client"])
async def test_the_next_off_reaches_a_radio_that_still_transmits(asks: str) -> None:
    managed, clock, radio, probe = await _still_keyed()
    try:
        assert (await managed.snapshot()).state.notice == RELEASE_UNCONFIRMED_NOTICE
        assert _offs(radio) == 1, "nothing is sent until somebody asks"
        assert await managed.ptt_up(asks) is ManagedTxOutcome.ACCEPTED
        assert _offs(radio) == 2
        # It obeys now: the key is over, and a further off writes nothing.
        _read(managed, probe, CHECK_AT + 0.3, False)
        await _at(managed, clock, CHECK_AT + RELEASE_CHECK_DELAY_S)
        assert (await managed.snapshot()).state.notice is None
        assert await managed.ptt_up(asks) is ManagedTxOutcome.ACCEPTED
        assert _offs(radio) == 2
    finally:
        await managed.close()


@pytest.mark.parametrize(("owner", "sent"), [("owner", 1), ("another", 0)])
async def test_only_the_end_of_its_own_session_releases_it(
    owner: str, sent: int
) -> None:
    managed, _, radio, _ = await _still_keyed()
    try:
        await managed.owner_disconnect(owner)
        assert _offs(radio) == 1 + sent
    finally:
        await managed.close()


async def test_a_receive_reading_ends_the_key_whatever_is_read_later() -> None:
    """The operator takes the microphone right after our transmission."""
    probe = FakeProbe()
    managed, clock, radio = await _released(probe)
    try:
        _read(managed, probe, RELEASED_AT + 0.2, False)
        _read(managed, probe, RELEASED_AT + 0.5, True)
        for now in (CHECK_AT, LIMIT_AT, LIMIT_AT + 60):
            await _at(managed, clock, now)
        assert (await managed.snapshot()).state.notice is None
        await managed.ptt_up("owner")
        await managed.owner_disconnect("owner")
        assert await managed.release_ours() is ManagedTxOutcome.ACCEPTED
        assert _offs(radio) == 1
    finally:
        await managed.close()


async def test_a_receive_reading_after_the_notice_ends_the_key_too() -> None:
    """A slow radio: the release is confirmed after all, and the notice goes."""
    managed, clock, radio, probe = await _still_keyed()
    try:
        _read(managed, probe, CHECK_AT + 0.5, False)
        assert (await managed.snapshot()).state.notice is None
        _read(managed, probe, CHECK_AT + 1.0, True)
        await _at(managed, clock, LIMIT_AT)
        await managed.release_ours()
        assert _offs(radio) == 1
    finally:
        await managed.close()


@pytest.mark.parametrize(
    ("reads_transmit", "notice"),
    [
        # A microphone pressed before the first reading looks the same.
        pytest.param(True, RELEASE_UNCONFIRMED_NOTICE, id="still-transmits"),
        pytest.param(False, None, id="radio-does-not-answer"),
    ],
)
async def test_the_time_limit_sends_one_off_at_its_original_deadline(
    reads_transmit: bool, notice: str | None
) -> None:
    probe = FakeProbe()
    managed, clock, radio = await _released(probe)
    try:
        if reads_transmit:
            _read(managed, probe, RELEASED_AT + 0.3, True)
        await _at(managed, clock, CHECK_AT)
        assert (await managed.snapshot()).state.notice == notice
        assert managed._next_due_locked() == pytest.approx(LIMIT_AT)
        await _at(managed, clock, LIMIT_AT - 0.01)
        assert _offs(radio) == 1
        await _at(managed, clock, LIMIT_AT)
        assert _offs(radio) == 2
        for now in (LIMIT_AT + 2, LIMIT_AT + 20, LIMIT_AT + 200):
            await _at(managed, clock, now)
        assert _offs(radio) == 2
    finally:
        await managed.close()


async def test_another_off_does_not_move_the_deadline() -> None:
    managed, clock, radio, _ = await _still_keyed()
    try:
        clock.now = CHECK_AT + 1
        assert await managed.force_off() is ManagedTxOutcome.ACCEPTED
        assert _offs(radio) == 2
        await _at(managed, clock, CHECK_AT + 1 + RELEASE_CHECK_DELAY_S)
        assert managed._next_due_locked() == pytest.approx(LIMIT_AT)
    finally:
        await managed.close()


@pytest.mark.parametrize("probe", [_NoReadbackProbe(), LegacyProbe(), None])
async def test_without_a_readback_the_accepted_off_ends_the_key(probe: object) -> None:
    managed, clock, radio = await _released(probe)
    try:
        await _at(managed, clock, CHECK_AT)
        assert managed._next_due_locked() is None
        await _at(managed, clock, LIMIT_AT)
        assert await managed.ptt_up("owner") is ManagedTxOutcome.ACCEPTED
        await managed.owner_disconnect("owner")
        assert _offs(radio) == 1
        assert (await managed.snapshot()).state.notice is None
    finally:
        await managed.close()


async def test_no_time_limit_stays_no_time_limit() -> None:
    managed, clock, radio = await _released(FakeProbe(), limit=None)
    try:
        await _at(managed, clock, CHECK_AT)
        assert managed._next_due_locked() is None
        await _at(managed, clock, LIMIT_AT + 1000)
        assert _offs(radio) == 1
    finally:
        await managed.close()


async def test_an_off_of_the_limit_itself_is_not_repeated() -> None:
    probe = FakeProbe()
    managed, clock, radio = _station(probe)
    try:
        clock.now = KEYED_AT
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        await _at(managed, clock, LIMIT_AT)
        assert _offs(radio) == 1
        _read(managed, probe, LIMIT_AT + 0.3, True)
        for now in (LIMIT_AT + RELEASE_CHECK_DELAY_S, LIMIT_AT + 30, LIMIT_AT + 300):
            await _at(managed, clock, now)
        assert _offs(radio) == 1
        assert (await managed.snapshot()).state.notice == RELEASE_UNCONFIRMED_NOTICE
        assert await managed.ptt_up("owner") is ManagedTxOutcome.ACCEPTED
        assert _offs(radio) == 2
    finally:
        await managed.close()


async def _new_key(managed: ManagedTxAuthority) -> None:
    assert await managed.ptt_down("next") is ManagedTxOutcome.ACCEPTED


async def _local_tx(managed: ManagedTxAuthority) -> None:
    managed.note_local_tx_start()


async def _new_connection(managed: ManagedTxAuthority) -> None:
    await managed.provider_unavailable()
    await managed.provider_available(8)


@pytest.mark.parametrize(
    "starts",
    [
        pytest.param(_new_key, id="new-key"),
        pytest.param(_local_tx, id="cw-or-tune"),
        pytest.param(_new_connection, id="new-connection"),
    ],
)
async def test_what_comes_next_is_not_cut_at_the_old_deadline(
    starts: Callable[[ManagedTxAuthority], Awaitable[None]],
) -> None:
    managed, clock, radio = await _released(FakeProbe())
    try:
        clock.now = RELEASED_AT + 0.5
        await starts(managed)
        sent = _offs(radio)
        await _at(managed, clock, LIMIT_AT)
        assert _offs(radio) == sent
        if starts is _new_key:
            assert managed.tx_holder_nowait() == "next"
            await managed.ptt_up("next")
    finally:
        await managed.close()


async def test_a_key_the_radio_refused_was_never_ours() -> None:
    """It may refuse because the operator transmits: that stays theirs."""
    probe = FakeProbe()
    managed, clock, radio = _station(probe)
    radio.on_result = ActuationResult.REJECTED
    try:
        clock.now = KEYED_AT
        await managed.ptt_down("owner")
        await _at(managed, clock, KEYED_AT + 2)  # the owed release goes out
        assert _offs(radio) == 1
        _read(managed, probe, KEYED_AT + 2.3, True)
        for now in (KEYED_AT + 3, LIMIT_AT, LIMIT_AT + 60):
            await _at(managed, clock, now)
        assert (await managed.snapshot()).state.notice is None
        await managed.owner_disconnect("owner")
        assert _offs(radio) == 1
    finally:
        await managed.close()


async def _keyed() -> tuple[ManagedTxAuthority, FakeClock, _Radio, FakeProbe]:
    probe = FakeProbe()
    managed, clock, radio = _station(probe)
    clock.now = KEYED_AT
    assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
    clock.now = RELEASED_AT
    return managed, clock, radio, probe


async def test_a_key_released_before_its_write_was_never_on_the_air() -> None:
    probe = FakeProbe()
    managed, clock, radio = _station(probe)
    preparing, go_on = asyncio.Event(), asyncio.Event()

    async def route_is_ready() -> bool:
        preparing.set()
        await go_on.wait()
        return True

    try:
        clock.now = KEYED_AT
        key = managed.start_ptt_submission(True, "owner", before_on=route_is_ready)
        await preparing.wait()
        await managed.ptt_up("owner")
        go_on.set()
        await (await key).wait_settlement()
        assert radio.written == [_OFF]
        # The operator's own transmission.
        _read(managed, probe, KEYED_AT + 0.3, True)
        for now in (KEYED_AT + RELEASE_CHECK_DELAY_S, LIMIT_AT, LIMIT_AT + 60):
            await _at(managed, clock, now)
        await managed.owner_disconnect("owner")
        assert (await managed.snapshot()).state.notice is None
        assert _offs(radio) == 1
    finally:
        await managed.close()


@pytest.mark.parametrize("confirmed_by", ["poll", "backend"])
async def test_receive_read_before_the_answer_to_the_off_counts(
    confirmed_by: str,
) -> None:
    """The operator takes the microphone as soon as our OFF has worked."""
    managed, clock, radio, probe = await _keyed()

    def receives(check: Callable[[], bool]) -> None:
        if confirmed_by == "backend":
            note_received(check)
        else:
            _read(managed, probe, RELEASED_AT + 0.05, False)

    radio.after = receives
    try:
        await managed.ptt_up("owner")
        _read(managed, probe, RELEASED_AT + 0.3, True)
        for now in (CHECK_AT, LIMIT_AT, LIMIT_AT + 60):
            await _at(managed, clock, now)
        await managed.release_ours()
        after = await managed.snapshot()
        assert after.state.notice is None
        assert after.last_release is not None
        assert after.last_release.verdict is ReleaseVerdict.CONFIRMED
        assert _offs(radio) == 1
    finally:
        await managed.close()


async def test_receive_read_before_the_off_was_written_does_not_count() -> None:
    """A late answer from before the key: the radio has not got the OFF yet."""
    managed, clock, radio, probe = await _keyed()
    radio.before = lambda: _read(managed, probe, RELEASED_AT + 0.01, False)
    try:
        await managed.ptt_up("owner")
        _read(managed, probe, RELEASED_AT + 0.3, True)
        await _at(managed, clock, CHECK_AT)
        assert (await managed.snapshot()).state.notice == RELEASE_UNCONFIRMED_NOTICE
    finally:
        await managed.close()


async def test_a_second_ignored_off_does_not_give_the_key_away() -> None:
    managed, _, radio, _ = await _still_keyed()
    try:
        await managed.ptt_up("owner")
        assert _offs(radio) == 2
        await managed.owner_disconnect("owner")  # before anything new is read
        assert _offs(radio) == 3
    finally:
        await managed.close()


async def test_a_limit_that_passes_while_the_off_is_on_its_way_is_kept() -> None:
    managed, clock, radio, _ = await _keyed()

    def slow(_check: object) -> None:
        clock.now = LIMIT_AT + 0.2
        radio.after = lambda _check: None

    clock.now = LIMIT_AT - 0.2
    radio.after = slow
    try:
        await managed.ptt_up("owner")
        for now in (LIMIT_AT + 0.2, LIMIT_AT + 5, LIMIT_AT + 60):
            await _at(managed, clock, now)
        assert _offs(radio) == 2
    finally:
        await managed.close()


async def test_a_limit_that_has_fired_is_not_armed_by_a_longer_one() -> None:
    managed, clock, radio, _ = await _keyed()
    try:
        await _at(managed, clock, LIMIT_AT)
        assert _offs(radio) == 1
        managed._config_store = FakeConfigStore(30.0)  # type: ignore[assignment]
        await _at(managed, clock, KEYED_AT + 30)
        assert _offs(radio) == 1
    finally:
        await managed.close()


async def _limit(managed: ManagedTxAuthority, clock: FakeClock) -> None:
    await _at(managed, clock, LIMIT_AT)


async def _another_off(managed: ManagedTxAuthority, _clock: FakeClock) -> None:
    await managed.ptt_up("a-new-client")


async def _session_end(managed: ManagedTxAuthority, _clock: FakeClock) -> None:
    await managed.owner_disconnect("owner")


@pytest.mark.parametrize("instead", ["cw-or-tune", "receive"])
@pytest.mark.parametrize("again", [_limit, _another_off, _session_end])
async def test_a_repeated_off_that_still_waits_is_dropped(
    again: Callable[[ManagedTxAuthority, FakeClock], Awaitable[None]], instead: str
) -> None:
    """What follows in that moment is the operator's, or our own CW."""
    managed, clock, radio, probe = await _still_keyed()

    def meanwhile() -> None:
        if instead == "receive":
            _read(managed, probe, clock.now + 0.01, False)
        else:
            managed.note_local_tx_start()

    radio.before = meanwhile
    try:
        await again(managed, clock)
        assert _offs(radio) == 1
        assert not (await managed.snapshot()).state.release_required
        assert managed._retry_due is None
    finally:
        await managed.close()


async def test_a_repeated_off_without_an_answer_leaves_no_debt() -> None:
    managed, clock, radio, _ = await _still_keyed()
    radio.off_result = ActuationResult.UNCERTAIN
    try:
        await managed.ptt_up("owner")
        await _at(managed, clock, CHECK_AT + 3)
        assert _offs(radio) == 2
        assert not (await managed.snapshot()).state.release_required
        await managed.ptt_up("owner")
        assert _offs(radio) == 3, "it is still ours"
    finally:
        await managed.close()


@pytest.mark.parametrize("reads_on", [False, True])
async def test_a_disconnect_that_released_it_leaves_nothing_for_the_next_link(
    reads_on: bool,
) -> None:
    managed, clock, radio, probe = await _still_keyed()
    await managed.release_ours()
    assert _offs(radio) == 2
    if reads_on:  # not even that OFF has ended it
        _read(managed, probe, CHECK_AT + 0.5, True)
    await managed.provider_unavailable()
    assert (await managed.snapshot()).state.release_required is reads_on
    await managed.provider_available(8)
    assert _offs(radio) == 2 + reads_on
    await managed.close()


@pytest.mark.parametrize("confirmed_by", ["poll", "backend"])
async def test_receive_before_the_give_up_ends_the_key(confirmed_by: str) -> None:
    """The answers to our OFF stay unclear, but the radio did obey one."""
    managed, clock, radio, probe = await _keyed()
    radio.off_result = ActuationResult.UNCERTAIN
    if confirmed_by == "backend":
        radio.after = note_received
    try:
        await managed.ptt_up("owner")
        if confirmed_by == "poll":
            _read(managed, probe, RELEASED_AT + 0.2, False)
        assert (await managed.snapshot()).state.release_required
        async with managed._lock:
            managed._reduce_locked(ReleaseGivenUp())
        _read(managed, probe, RELEASED_AT + 6, True)  # the operator
        await _at(managed, clock, LIMIT_AT)
        await managed.owner_disconnect("owner")
        await managed.release_ours()
        assert _offs(radio) == 1
    finally:
        await managed.close()


async def test_receive_after_a_release_given_up_ends_the_key() -> None:
    managed, clock, radio, probe = await _keyed()
    radio.off_result = ActuationResult.UNCERTAIN
    try:
        await managed.ptt_up("owner")
        async with managed._lock:
            given_up = managed._reduce_locked(ReleaseGivenUp())
        assert given_up.outcome is ManagedTxOutcome.APPLIED
        radio.off_result = ActuationResult.ACCEPTED
        _read(managed, probe, RELEASED_AT + 3, False)
        assert (await managed.snapshot()).state.notice is None
        _read(managed, probe, RELEASED_AT + 4, True)
        await _at(managed, clock, LIMIT_AT)
        await managed.release_ours()
        assert _offs(radio) == 1
    finally:
        await managed.close()


async def test_the_limit_leaves_a_shutdown_alone() -> None:
    managed, clock, radio = await _released(FakeProbe())

    async def retire(_generation: int) -> None:
        await _at(managed, clock, LIMIT_AT)

    result = await managed.shutdown(retire_provider=retire, termination=asyncio.Event())
    assert result is ShutdownResult.DRAINED
    assert _offs(radio) == 1


async def test_only_the_channel_that_keyed_releases_it_when_it_closes() -> None:
    probe = FakeProbe()
    managed, clock, radio = _station(probe)
    keyer, sibling = TxChannel("session", cat=True), TxChannel("session", cat=True)
    try:
        clock.now = KEYED_AT
        key = managed.start_ptt_submission(True, "session", channel=keyer)
        await (await key).wait_settlement()
        clock.now = RELEASED_AT
        off = managed.start_ptt_submission(False, "session", channel=keyer)
        await (await off).wait_settlement()
        _read(managed, probe, RELEASED_AT + 0.3, True)
        await _at(managed, clock, CHECK_AT)
        await managed.close_channel(sibling)
        assert _offs(radio) == 1
        await managed.close_channel(keyer)
        assert _offs(radio) == 2
        await managed.owner_disconnect("session")  # a TCP client ends with both
        assert _offs(radio) == 2
    finally:
        await managed.close()


async def test_a_microphone_after_receive_is_not_reported_as_our_release() -> None:
    probe = FakeProbe()
    managed, clock, _ = await _released(probe)
    try:
        _read(managed, probe, RELEASED_AT + 0.2, False)
        _read(managed, probe, RELEASED_AT + 0.5, True)
        await _at(managed, clock, CHECK_AT)
        record = (await managed.snapshot()).last_release
        assert record is not None and record.verdict is ReleaseVerdict.CONFIRMED
    finally:
        await managed.close()


async def test_a_late_transmit_reading_is_noticed_after_the_check() -> None:
    probe = FakeProbe()
    managed, clock, radio = await _released(probe)
    try:
        await _at(managed, clock, CHECK_AT)
        assert (await managed.snapshot()).state.notice is None
        _read(managed, probe, CHECK_AT + 0.5, True)
        assert (await managed.snapshot()).state.notice == RELEASE_UNCONFIRMED_NOTICE
        await managed.ptt_up("owner")
        assert _offs(radio) == 2
    finally:
        await managed.close()
