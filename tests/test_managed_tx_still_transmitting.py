"""MOR-7023: the radio accepted our PTT-off and still transmits.

The user is told, and nothing else happens: no write, no debt, no refusal.
The notice goes with the first receive reading or the next key.
"""

from __future__ import annotations

import pytest

from rigplane.runtime.managed_tx_authority import (
    RELEASE_CHECK_DELAY_S,
    TOT_EXPIRED_LAST_ERROR,
    ManagedTxAuthority,
)
from rigplane.runtime.managed_tx_state import (
    RELEASE_UNCONFIRMED_NOTICE,
    ActuationOperation,
    ManagedTxOutcome,
)
from test_managed_tx_not_transmitting import (
    FakeClock,
    FakeLane,
    FakeProbe,
    LegacyProbe,
    _authority,
)
from test_managed_tx_release_record import _NoReadbackProbe

KEYED_AT = 100.0
RELEASED_AT = 105.0
CHECK_AT = RELEASED_AT + RELEASE_CHECK_DELAY_S
LIMIT_AT = KEYED_AT + 10.0  # ``FakeConfigStore`` allows 10 s


async def _at(managed: ManagedTxAuthority, clock: FakeClock, now: float) -> None:
    clock.now = now
    for _ in range(3):  # the scheduler takes one due item per pass
        await managed._process_due()


def _read(managed: ManagedTxAuthority, probe: FakeProbe, at: float, tx: bool) -> None:
    """The radio reports its PTT, as the composition hands it over."""
    probe.observe(at, tx=tx)
    managed.note_radio_reading()


async def _notice(managed: ManagedTxAuthority) -> str | None:
    return (await managed.snapshot()).state.notice


async def _released(probe: object) -> tuple[ManagedTxAuthority, FakeClock, FakeLane]:
    managed, clock, lane = _authority(probe)
    clock.now = KEYED_AT
    assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
    clock.now = RELEASED_AT
    assert await managed.ptt_up("owner") is ManagedTxOutcome.ACCEPTED
    return managed, clock, lane


async def _told() -> tuple[ManagedTxAuthority, FakeClock, FakeLane, FakeProbe]:
    probe = FakeProbe()
    managed, clock, lane = await _released(probe)
    _read(managed, probe, RELEASED_AT + 0.3, True)
    assert await _notice(managed) is None  # a radio needs a moment to obey
    await _at(managed, clock, CHECK_AT)
    assert await _notice(managed) == RELEASE_UNCONFIRMED_NOTICE
    return managed, clock, lane, probe


async def test_it_is_a_notice_and_nothing_else() -> None:
    managed, clock, lane, _ = await _told()
    try:
        sent = len(lane.effects)
        assert await managed.ptt_up("a-new-client") is ManagedTxOutcome.ACCEPTED
        await managed.owner_disconnect("owner")
        await _at(managed, clock, LIMIT_AT + 60)
        state = (await managed.snapshot()).state
        assert (state.release_required, state.last_error) == (False, None)
        assert len(lane.effects) == sent
    finally:
        await managed.close()


async def test_receive_takes_it_back() -> None:
    managed, _, _, probe = await _told()
    try:
        _read(managed, probe, CHECK_AT + 0.5, True)
        assert await _notice(managed) == RELEASE_UNCONFIRMED_NOTICE
        _read(managed, probe, CHECK_AT + 1, False)
        assert await _notice(managed) is None
    finally:
        await managed.close()


async def test_unkey_sends_the_off_and_receive_takes_it_back() -> None:
    managed, clock, lane, probe = await _told()
    try:
        sent = len(lane.effects)
        clock.now = CHECK_AT + 1
        await managed.force_off()
        assert [effect.operation for effect in lane.effects[sent:]] == [
            ActuationOperation.FORCE_RECEIVE
        ]
        _read(managed, probe, CHECK_AT + 1.5, False)
        assert await _notice(managed) is None
    finally:
        await managed.close()


async def test_a_new_key_takes_it_back() -> None:
    """Without a receive reading in between: the old reading has aged out."""
    managed, clock, _, probe = await _told()
    try:
        probe.at = None
        clock.now = CHECK_AT + 5
        assert await managed.ptt_down("next") is ManagedTxOutcome.ACCEPTED
        assert await _notice(managed) is None
    finally:
        await managed.force_off()
        await managed.close()


@pytest.mark.parametrize("instead", ["receive", "cw-or-tune", "no-answer"])
async def test_no_notice_without_a_radio_that_still_transmits(instead: str) -> None:
    probe = FakeProbe()
    managed, clock, _ = await _released(probe)
    try:
        if instead != "no-answer":
            _read(managed, probe, RELEASED_AT + 0.5, instead != "receive")
        if instead == "cw-or-tune":
            managed.note_local_tx_start()
        await _at(managed, clock, CHECK_AT)
        assert await _notice(managed) is None
    finally:
        await managed.close()


@pytest.mark.parametrize("probe", [_NoReadbackProbe(), LegacyProbe(), None])
async def test_a_radio_without_a_readback_shows_nothing(probe: object) -> None:
    managed, clock, _ = await _released(probe)
    try:
        if isinstance(probe, FakeProbe):
            probe.observe(RELEASED_AT + 0.3, tx=True)
        managed.note_radio_reading()
        await _at(managed, clock, CHECK_AT)
        assert await _notice(managed) is None
    finally:
        await managed.close()


async def test_the_time_limit_stays_the_reason() -> None:
    probe = FakeProbe()
    managed, clock, _ = _authority(probe)
    try:
        clock.now = KEYED_AT
        await managed.ptt_down("owner")
        await _at(managed, clock, LIMIT_AT)
        _read(managed, probe, LIMIT_AT + 0.5, True)
        await _at(managed, clock, LIMIT_AT + RELEASE_CHECK_DELAY_S)
        state = (await managed.snapshot()).state
        assert state.notice == RELEASE_UNCONFIRMED_NOTICE
        assert state.last_error == TOT_EXPIRED_LAST_ERROR
    finally:
        await managed.close()
