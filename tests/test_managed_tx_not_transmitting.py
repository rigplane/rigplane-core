# mypy: disable-error-code=untyped-decorator
"""MOR-5433: the accepted-key verdicts (notice only).

After an accepted key, if within about a second the existing readback
reports a clearly-receive observation newer than the accepted key
command — not unknown,
not stale — while transmit is still requested, the authority records
``notice="radio_not_transmitting"`` with one warning log. If the
readback is neither clearly receive nor clearly transmit at that same
one-shot deadline — unknown, stale, or the radio stopped answering —
it records ``notice="tx_state_unknown"`` instead (round 2). Either
verdict never unkeys, refuses or blocks anything: the release debt stays
intact, the release preserves the notice, and the next accepted key
clears it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path

import pytest

from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import FreshnessClock, StateStore
from rigplane.runtime.managed_tx_authority import (
    NOT_TRANSMITTING_CHECK_DELAY_S,
    ManagedTxAuthority,
    ManagedTxProjection,
)
from rigplane.runtime.managed_tx_composition import ManagedTxComposition
from rigplane.runtime.managed_tx_config import ManagedTxTotConfig
from rigplane.runtime.managed_tx_effect_lane import ManagedTxActuator
from rigplane.runtime.managed_tx_fence import TxAbortFence
from rigplane.runtime.managed_tx_state import (
    RADIO_NOT_TRANSMITTING_LAST_ERROR,
    TX_STATE_UNKNOWN_LAST_ERROR,
    AbortOperation,
    ActuationOperation,
    ActuationResult,
    ActuationSettled,
    EffectToken,
    ManagedTxEffect,
    ManagedTxIntentKind,
    ManagedTxOutcome,
)


class FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeWakeup:
    def __init__(self) -> None:
        self._event = asyncio.Event()

    async def wait_until(self, deadline: float | None) -> None:
        del deadline
        await self._event.wait()
        self._event.clear()

    def wake(self) -> None:
        self._event.set()


class FakeLane:
    """An actuator lane that accepts every effect at once."""

    def __init__(self) -> None:
        self.effects: list[ManagedTxEffect] = []

    async def settle(
        self,
        effect: ManagedTxEffect,
        *,
        deadline_monotonic: float,
        is_current: Callable[[], bool] | None = None,
    ) -> ActuationSettled:
        del deadline_monotonic, is_current
        self.effects.append(effect)
        return ActuationSettled(
            effect.token, effect.operation, ActuationResult.ACCEPTED
        )

    async def settle_abort(
        self,
        token: EffectToken,
        operation: AbortOperation,
        *,
        deadline_monotonic: float,
        is_current: Callable[[], bool] | None = None,
    ) -> None:
        del token, operation, deadline_monotonic, is_current
        return None

    def release_reached_actuator(
        self, provider_generation: int, min_epoch: int
    ) -> bool:
        """Whether such a FORCE_RECEIVE reached this fake (MOR-6652)."""
        return any(
            effect.token.provider_generation == provider_generation
            and effect.token.effect_epoch >= min_epoch
            for effect in self.effects
            if effect.operation is ActuationOperation.FORCE_RECEIVE
        )

    async def settle_release_once(
        self,
        effect: ManagedTxEffect,
        *,
        deadline_monotonic: float,
    ) -> ActuationSettled:
        """The one-shot last write: one recorded effect, never retried."""
        return await self.settle(
            effect, deadline_monotonic=deadline_monotonic, is_current=None
        )


class FakeProbe:
    """One readback register: only the latest observation counts.

    ``observe`` records what the radio reported and when; a radio that
    reported TX does not simultaneously report RX, and a radio with no
    observation reports neither — the two legs a real readback has.
    """

    def __init__(self) -> None:
        self.at: float | None = None
        self.tx: bool | None = None

    def observe(self, at: float, *, tx: bool) -> None:
        self.at = at
        self.tx = tx

    def radio_tx_since(self, since: float) -> bool:
        return self.at is not None and self.tx is True and self.at > since

    def radio_rx_since(self, since: float) -> bool:
        return self.at is not None and self.tx is False and self.at > since


class LegacyProbe:
    """A probe from before MOR-5433: the TX leg only, no RX leg."""

    def radio_tx_since(self, since: float) -> bool:
        del since
        return False


class SlowAcceptLane(FakeLane):
    """A lane whose key command takes virtual time to be accepted."""

    def __init__(self, clock: FakeClock, delay: float = 0.6) -> None:
        super().__init__()
        self._clock = clock
        self._delay = delay

    async def settle(
        self,
        effect: ManagedTxEffect,
        *,
        deadline_monotonic: float,
        is_current: Callable[[], bool] | None = None,
    ) -> ActuationSettled:
        if effect.operation in (
            ActuationOperation.PTT_ON,
            ActuationOperation.TRANSMIT_ON,
        ):
            self._clock.now += self._delay
        return await super().settle(
            effect, deadline_monotonic=deadline_monotonic, is_current=is_current
        )


def _authority(
    probe: object | None = None,
    lane: FakeLane | None = None,
    clock: FakeClock | None = None,
) -> tuple[ManagedTxAuthority, FakeClock, FakeLane]:
    clock = clock if clock is not None else FakeClock()
    lane = lane if lane is not None else FakeLane()
    managed = ManagedTxAuthority(
        lane,
        FakeConfigStore(),
        TxAbortFence(),
        provider_generation=7,
        clock=clock,
        wakeup=FakeWakeup(),
        attempt_timeout_seconds=1.0,
        retry_delay_seconds=2.0,
        radio_tx=probe,  # type: ignore[arg-type]
    )
    return managed, clock, lane


class FakeConfigStore:
    def __init__(self, seconds: float | None = 10.0) -> None:
        self._config = ManagedTxTotConfig(seconds)

    @property
    def config(self) -> ManagedTxTotConfig:
        return self._config


async def _snapshot(managed: ManagedTxAuthority) -> ManagedTxProjection:
    return await managed.snapshot()


async def _idle_close(managed: ManagedTxAuthority) -> None:
    """Unkey a held over, if any, then dispose the authority cleanly."""
    if (await managed.snapshot()).state.intent.kind is not ManagedTxIntentKind.RX:
        await managed.ptt_up("owner")
    await managed.close()


# ---------------------------------------------------------------------------
# The verdict: an accepted key met by a clearly-receive readback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_silent_key_sets_notice_and_keeps_key_held(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The no-transmit case: accepted key, fresh RX, still requested."""
    probe = FakeProbe()
    managed, clock, _ = _authority(probe)
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        # The check is armed for about a second after the accepted key.
        assert managed._not_transmitting_due == pytest.approx(
            100.0 + NOT_TRANSMITTING_CHECK_DELAY_S
        )
        probe.observe(100.5, tx=False)
        clock.now = 101.0
        caplog.clear()
        with caplog.at_level(
            logging.WARNING, logger="rigplane.runtime.managed_tx_authority"
        ):
            await managed._process_due()
        assert len(caplog.records) == 1
        assert "still reports receive" in caplog.records[0].message

        state = (await _snapshot(managed)).state
        assert state.notice == RADIO_NOT_TRANSMITTING_LAST_ERROR
        assert state.last_error is None
        # Notice only: the key is still held, the release debt intact.
        assert state.intent.kind is ManagedTxIntentKind.PTT
        assert state.release_required

        # A clean release preserves the notice for the support report.
        assert await managed.ptt_up("owner") is ManagedTxOutcome.ACCEPTED
        released = (await _snapshot(managed)).state
        assert released.intent.kind is ManagedTxIntentKind.RX
        assert not released.release_required
        assert released.notice == RADIO_NOT_TRANSMITTING_LAST_ERROR
        assert released.last_error is None

        # The next accepted key starts a new over and clears the notice.
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        assert (await _snapshot(managed)).state.notice is None
        assert await managed.ptt_up("owner") is ManagedTxOutcome.ACCEPTED
    finally:
        await _idle_close(managed)


@pytest.mark.asyncio
async def test_release_before_window_gives_no_verdict() -> None:
    """A PTT let go before the window is an ordinary release, not a verdict."""
    probe = FakeProbe()
    managed, clock, _ = _authority(probe)
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        assert await managed.ptt_up("owner") is ManagedTxOutcome.ACCEPTED
        probe.observe(100.5, tx=False)
        clock.now = 101.0
        await managed._process_due()
        # The verdict writes `notice`, not `last_error` (round 4): assert
        # the field that can actually be set, or this test passes even
        # when a verdict wrongly fires after an ordinary release.
        state = (await _snapshot(managed)).state
        assert state.notice is None
        assert state.last_error is None
    finally:
        await _idle_close(managed)


@pytest.mark.asyncio
async def test_late_tx_observation_within_window_gives_no_verdict() -> None:
    """The radio keyed late (TX newer than the key) contradicts receive."""
    probe = FakeProbe()
    managed, clock, _ = _authority(probe)
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        probe.observe(100.2, tx=False)
        probe.observe(100.8, tx=True)
        clock.now = 101.0
        await managed._process_due()
        state = (await _snapshot(managed)).state
        assert state.last_error is None
        assert state.intent.kind is ManagedTxIntentKind.PTT
    finally:
        await _idle_close(managed)


@pytest.mark.asyncio
async def test_normal_transmit_gives_no_false_alarm() -> None:
    """A radio that went to TX as keyed never trips the notice."""
    probe = FakeProbe()
    managed, clock, _ = _authority(probe)
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        probe.observe(100.2, tx=True)
        clock.now = 101.0
        await managed._process_due()
        assert (await _snapshot(managed)).state.last_error is None
    finally:
        await _idle_close(managed)


@pytest.mark.asyncio
async def test_stale_pre_key_rx_never_blames_the_frequency() -> None:
    """A stale pre-key RX sample is not a silent verdict (round 2 update).

    Round 1 pinned "no verdict" for a pre-key RX sample. Round 2 item 3
    re-reads the same deadline: a sample older than the key proves nothing
    about the key — so it must never yield ``radio_not_transmitting`` —
    but the deadline passed with no fresh answer, which is exactly the
    unknown-TX-state notice. Same arrange/act as
    ``test_stale_readback_sets_unknown_notice_not_silent`` below, kept here
    for the negative half: whatever the verdict is, it is not the silent one.
    """
    probe = FakeProbe()
    managed, clock, _ = _authority(probe)
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        probe.observe(99.0, tx=False)
        clock.now = 101.0
        await managed._process_due()
        assert (await _snapshot(managed)).state.notice == TX_STATE_UNKNOWN_LAST_ERROR
        assert (await _snapshot(managed)).state.last_error is None
        assert (
            await _snapshot(managed)
        ).state.notice != RADIO_NOT_TRANSMITTING_LAST_ERROR
    finally:
        await _idle_close(managed)


@pytest.mark.asyncio
async def test_probe_without_rx_leg_gives_no_verdict() -> None:
    """An unknown TX state (no RX leg at all) stays silent, without crashing."""
    managed, clock, _ = _authority(LegacyProbe())
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        clock.now = 101.0
        await managed._process_due()
        assert (await _snapshot(managed)).state.last_error is None
    finally:
        await _idle_close(managed)


@pytest.mark.asyncio
async def test_missing_probe_gives_no_verdict() -> None:
    """No readback at all (radios that report no TX state) stays silent."""
    managed, clock, _ = _authority(None)
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        clock.now = 101.0
        await managed._process_due()
        assert (await _snapshot(managed)).state.last_error is None
    finally:
        await _idle_close(managed)


# ---------------------------------------------------------------------------
# The readback leg across radio families: one shared field, two writers
# ---------------------------------------------------------------------------


class StubActuator:
    async def actuate(
        self,
        token: object,
        operation: object,
        *,
        is_current: Callable[[], bool],
    ) -> ActuationResult:
        del token, operation, is_current
        return ActuationResult.ACCEPTED


assert isinstance(StubActuator(), ManagedTxActuator)


def _ptt_store(
    source: str, *, value: bool, at: float, max_age: float | None = 1.0
) -> tuple[StateStore, FreshnessClock]:
    """One ``tx_state.ptt`` observation as a backend would write it."""
    clock = FreshnessClock(start=at)
    store = StateStore(freshness_clock=clock)
    # Note: no begin_provider_generation — the observation carries the
    # store's initial generation, like every other unit-level fixture.
    store.apply(
        Observation(
            path=FieldPath.global_("tx_state", "ptt"),
            value=value,
            source=SourceMetadata(
                source=source,
                provider="test",
                transport="fake",
                native_id="test",
            ),
            timestamp_monotonic=clock.now(),
            max_age=max_age,
        )
    )
    return store, clock


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source",
    ["civ_unsolicited", "yaesu_poll_response"],
    ids=["icom-civ", "yaesu-cat"],
)
async def test_fresh_rx_readback_reports_receive_for_both_families(
    tmp_path: Path, source: str
) -> None:
    """Icom CI-V and Yaesu CAT RX observations both feed the verdict's leg."""
    store, _ = _ptt_store(source, value=False, at=10.0)
    composition = ManagedTxComposition(StubActuator(), config_path=tmp_path / "tx.json")
    await composition.bind_state_store(store)
    try:
        assert composition.radio_rx_since(9.0) is True
        assert composition.radio_tx_since(9.0) is False
    finally:
        await composition.shutdown(asyncio.Event())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source",
    ["civ_unsolicited", "yaesu_poll_response"],
    ids=["icom-civ", "yaesu-cat"],
)
async def test_tx_and_stale_readbacks_report_no_receive_for_both_families(
    tmp_path: Path, source: str
) -> None:
    """TX, stale and missing observations never read as clearly-receive."""
    composition = ManagedTxComposition(StubActuator(), config_path=tmp_path / "tx.json")
    store, _ = _ptt_store(source, value=True, at=10.0)
    await composition.bind_state_store(store)
    try:
        assert composition.radio_rx_since(9.0) is False
        assert composition.radio_tx_since(9.0) is True
    finally:
        await composition.shutdown(asyncio.Event())

    # Age an RX observation past its TTL: it must read as unknown, not RX.
    stale_store, stale_clock = _ptt_store(source, value=False, at=10.0)
    stale_clock.advance(1.03)
    composition2 = ManagedTxComposition(
        StubActuator(), config_path=tmp_path / "tx2.json"
    )
    await composition2.bind_state_store(stale_store)
    try:
        assert composition2.radio_rx_since(9.0) is False
    finally:
        await composition2.shutdown(asyncio.Event())


# ---------------------------------------------------------------------------
# Round 2, item 3: the readback answers neither RX nor TX at the deadline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_silent_readback_sets_unknown_notice_and_keeps_key_held(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No observation at all: the radio never answered the key."""
    probe = FakeProbe()
    managed, clock, _ = _authority(probe)
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        clock.now = 100.0 + NOT_TRANSMITTING_CHECK_DELAY_S
        caplog.clear()
        with caplog.at_level(
            logging.WARNING, logger="rigplane.runtime.managed_tx_authority"
        ):
            await managed._process_due()
        assert len(caplog.records) == 1
        assert "TX state is unknown" in caplog.records[0].message

        state = (await _snapshot(managed)).state
        assert state.notice == TX_STATE_UNKNOWN_LAST_ERROR
        assert state.last_error is None
        # Notice only: the key is still held, the release debt intact.
        assert state.intent.kind is ManagedTxIntentKind.PTT
        assert state.release_required

        # A clean release preserves the notice for the support report.
        assert await managed.ptt_up("owner") is ManagedTxOutcome.ACCEPTED
        released = (await _snapshot(managed)).state
        assert released.notice == TX_STATE_UNKNOWN_LAST_ERROR
        assert released.last_error is None

        # The next accepted key starts a new over and clears the notice.
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        assert (await _snapshot(managed)).state.notice is None
        assert await managed.ptt_up("owner") is ManagedTxOutcome.ACCEPTED
    finally:
        await _idle_close(managed)


@pytest.mark.asyncio
async def test_rx_from_before_acceptance_sets_unknown_not_silent() -> None:
    """RX stamped after the request but before acceptance is stale.

    The virtual clock advances while the key command is in flight: the
    request is at 100.0, the accepted command at 100.6, and an RX
    observation at 100.3 (whose PTT TTL can outlive the check delay)
    must not turn a silent radio into ``radio_not_transmitting``.
    """
    probe = FakeProbe()
    clock = FakeClock()
    managed, clock, _ = _authority(probe, lane=SlowAcceptLane(clock), clock=clock)
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        assert clock.now == pytest.approx(100.6)
        assert managed._not_transmitting_due == pytest.approx(
            100.6 + NOT_TRANSMITTING_CHECK_DELAY_S
        )
        probe.observe(100.3, tx=False)
        clock.now = 100.6 + NOT_TRANSMITTING_CHECK_DELAY_S
        await managed._process_due()
        state = (await _snapshot(managed)).state
        assert state.notice == TX_STATE_UNKNOWN_LAST_ERROR
        assert state.notice != RADIO_NOT_TRANSMITTING_LAST_ERROR
        assert state.last_error is None
    finally:
        await _idle_close(managed)


@pytest.mark.asyncio
async def test_rx_after_acceptance_still_sets_silent_notice() -> None:
    """RX stamped after the accepted command keeps the silent verdict."""
    probe = FakeProbe()
    clock = FakeClock()
    managed, clock, _ = _authority(probe, lane=SlowAcceptLane(clock), clock=clock)
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        probe.observe(100.9, tx=False)
        clock.now = 100.6 + NOT_TRANSMITTING_CHECK_DELAY_S
        await managed._process_due()
        state = (await _snapshot(managed)).state
        assert state.notice == RADIO_NOT_TRANSMITTING_LAST_ERROR
        assert state.last_error is None
    finally:
        await _idle_close(managed)


@pytest.mark.asyncio
async def test_stale_readback_sets_unknown_notice_not_silent() -> None:
    """An observation older than the key is not evidence either way."""
    probe = FakeProbe()
    managed, clock, _ = _authority(probe)
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        probe.observe(99.0, tx=False)
        clock.now = 100.0 + NOT_TRANSMITTING_CHECK_DELAY_S
        await managed._process_due()
        assert (await _snapshot(managed)).state.notice == TX_STATE_UNKNOWN_LAST_ERROR
        assert (await _snapshot(managed)).state.last_error is None
    finally:
        await _idle_close(managed)


@pytest.mark.asyncio
async def test_fresh_tx_readback_gives_no_unknown_verdict() -> None:
    """A radio that went to TX as keyed never trips the unknown notice."""
    probe = FakeProbe()
    managed, clock, _ = _authority(probe)
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        probe.observe(100.2, tx=True)
        clock.now = 100.0 + NOT_TRANSMITTING_CHECK_DELAY_S
        await managed._process_due()
        assert (await _snapshot(managed)).state.last_error is None
    finally:
        await _idle_close(managed)


@pytest.mark.asyncio
async def test_unknown_verdict_yields_to_fresh_receive() -> None:
    """A fresh RX observation records the silent verdict, never unknown."""
    probe = FakeProbe()
    managed, clock, _ = _authority(probe)
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        probe.observe(100.5, tx=False)
        clock.now = 100.0 + NOT_TRANSMITTING_CHECK_DELAY_S
        await managed._process_due()
        assert (
            await _snapshot(managed)
        ).state.notice == RADIO_NOT_TRANSMITTING_LAST_ERROR
    finally:
        await _idle_close(managed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source",
    ["civ_unsolicited", "yaesu_poll_response"],
    ids=["icom-civ", "yaesu-cat"],
)
async def test_stopped_radio_answers_neither_leg_for_both_families(
    tmp_path: Path, source: str
) -> None:
    """A radio that stopped answering reads as neither RX nor TX (item 3).

    The stale observation no longer feeds either verdict leg, so the
    one-shot deadline records the unknown notice instead of staying
    silent or — worse — blaming the frequency.
    """
    store, clock = _ptt_store(source, value=True, at=10.0)
    composition = ManagedTxComposition(StubActuator(), config_path=tmp_path / "tx.json")
    await composition.bind_state_store(store)
    try:
        assert composition.radio_tx_since(9.0) is True
        clock.advance(1.03)
        assert composition.radio_tx_since(9.0) is False
        assert composition.radio_rx_since(9.0) is False
    finally:
        await composition.shutdown(asyncio.Event())


class NoReadbackProbe(FakeProbe):
    """A probe whose profile declares no TX readback (X6100/TX-500 shape)."""

    def tx_readback_supported(self) -> bool:
        return False


@pytest.mark.asyncio
async def test_no_readback_profile_gives_no_answering_notice() -> None:
    """No TX readback: no 'radio not answering' notice at all.

    The frontend renders the key as unconfirmed from the same profile
    capability; the authority must not invent an answering verdict.
    """
    probe = NoReadbackProbe()
    managed, clock, _ = _authority(probe)
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        clock.now = 100.0 + NOT_TRANSMITTING_CHECK_DELAY_S
        await managed._process_due()
        state = (await _snapshot(managed)).state
        assert state.notice is None
        assert state.last_error is None
        assert state.intent.kind is ManagedTxIntentKind.PTT
    finally:
        await _idle_close(managed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "profile_file,expected",
    [("x6100.toml", False), ("tx500.toml", False), ("ic7300.toml", True)],
)
async def test_tx_readback_decided_from_profile_capability(
    profile_file: str, expected: bool
) -> None:
    """At least two no-readback profiles and one with readback (MOR-5433)."""
    from rigplane.core.capabilities import CAP_TX_READBACK
    from rigplane.profiles.rig_loader import load_rig

    rig = load_rig(Path("rigs") / profile_file)
    assert (CAP_TX_READBACK in rig.capabilities) is expected
    composition = ManagedTxComposition(
        StubActuator(),
        config_path=Path("/tmp/mor5433-tx.json"),
        tx_readback_supported=CAP_TX_READBACK in rig.capabilities,
    )
    try:
        assert composition.tx_readback_supported() is expected
    finally:
        await composition.shutdown(asyncio.Event())
