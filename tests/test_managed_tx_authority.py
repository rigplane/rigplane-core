import asyncio
import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, cast

import pytest

from rigplane.core.exceptions import CommandError
from rigplane.core.transport import IcomTransport
from rigplane.runtime.controller_authority import ControllerError
from rigplane.runtime.managed_tx_authority import (
    TOT_EXPIRED_LAST_ERROR,
    ManagedTxAuthority,
    ShutdownResult,
    TxChannel,
)
from rigplane.runtime.managed_tx_config import ManagedTxTotConfig
from rigplane.runtime.managed_tx_effect_lane import (
    ManagedTxEffectLane,
)
from rigplane.runtime.managed_tx_fence import TxAbortFence
from rigplane.runtime.managed_tx_state import (
    AbortFailed,
    AbortOperation,
    ActuationOperation,
    ActuationResult,
    ActuationSettled,
    EffectToken,
    ManagedTxEffect,
    ManagedTxIntent,
    ManagedTxIntentKind,
    ManagedTxOutcome,
    ReleaseGivenUp,
    ReleasePlan,
)
from rigplane.testing.timing import VirtualClock


@dataclass
class FakeClock:
    now: float = 100.0

    def __call__(self) -> float:
        return self.now


class FakeWakeup:
    def __init__(self) -> None:
        self.revision = 0
        self.deadline: float | None = None
        self._entered: asyncio.Queue[int] = asyncio.Queue()
        self._gate = asyncio.Event()

    async def wait_until(self, deadline: float | None) -> None:
        self.revision += 1
        self.deadline = deadline
        self._entered.put_nowait(self.revision)
        gate = self._gate
        await gate.wait()
        if self._gate is gate:
            self._gate = asyncio.Event()

    def wake(self) -> None:
        self._gate.set()

    async def wait_after(self, revision: int) -> float | None:
        while self.revision <= revision:
            await asyncio.wait_for(self._entered.get(), 0.2)
        return self.deadline


class FakeConfigStore:
    def __init__(self, seconds: float | None = 10.0) -> None:
        self._config = ManagedTxTotConfig(seconds)
        self.values: list[object] = []
        self.fail = False

    @property
    def config(self) -> ManagedTxTotConfig:
        return self._config

    def set_timeout_seconds(self, value: object) -> ManagedTxTotConfig:
        self.values.append(value)
        if self.fail:
            raise OSError("persistence failed")
        seconds = None if value in (None, 0) else float(value)
        self._config = ManagedTxTotConfig(seconds)
        return self._config


# Event log shared between FakeFence and FakeLane within one test. Each
# entry is appended synchronously at the top of the corresponding fake
# method, before any gate/await, so its position in the log reflects call
# order rather than completion order -- what the fence-before-provider-I/O
# rule is actually about.
FenceOrderLog = list[tuple[str, object] | tuple[str]]


class FakeFence(TxAbortFence):
    def __init__(self, log: FenceOrderLog | None = None) -> None:
        super().__init__()
        self.calls = 0
        self.log: FenceOrderLog = log if log is not None else []

    def force_off(self):
        self.calls += 1
        self.log.append(("fence",))
        return super().force_off()


class FakeLane:
    def __init__(self, log: FenceOrderLog | None = None) -> None:
        self.results: deque[ActuationResult] = deque()
        self.effects: list[ManagedTxEffect] = []
        self.aborts: list[tuple[EffectToken, AbortOperation]] = []
        self.guards: list[Callable[[], bool] | None] = []
        self.abort_guards: list[Callable[[], bool] | None] = []
        self.abort_results: dict[AbortOperation, ActuationResult] = {}
        self.stale_once = False
        self.gates: deque[asyncio.Event | None] = deque()
        self.started: asyncio.Queue[ManagedTxEffect] = asyncio.Queue()
        self.log: FenceOrderLog = log if log is not None else []
        #: The settlement error of the next attempts, when not the result's.
        self.error: str | None = None
        #: Whether the next attempts are sent at all.
        self.delivered = True

    def block_next(self) -> asyncio.Event:
        gate = asyncio.Event()
        self.gates.append(gate)
        return gate

    async def settle(
        self,
        effect: ManagedTxEffect,
        *,
        deadline_monotonic: float,
        is_current: Callable[[], bool] | None = None,
    ) -> ActuationSettled:
        self.guards.append(is_current)
        self.effects.append(effect)
        self.log.append(("effect", effect.operation))
        self.started.put_nowait(effect)
        result = self.results.popleft() if self.results else ActuationResult.ACCEPTED
        gate = self.gates.popleft() if self.gates else None
        if gate is not None:
            await gate.wait()
        token = effect.token
        if self.stale_once:
            self.stale_once = False
            token = EffectToken(
                token.provider_generation, token.effect_epoch - 1, "stale"
            )
        return ActuationSettled(
            token,
            effect.operation,
            result,
            None if result is ActuationResult.ACCEPTED else self.error or result.value,
            delivered=self.delivered,
        )

    async def settle_abort(
        self,
        token: EffectToken,
        operation: AbortOperation,
        *,
        deadline_monotonic: float,
        is_current: Callable[[], bool] | None = None,
    ) -> AbortFailed | None:
        self.abort_guards.append(is_current)
        self.aborts.append((token, operation))
        self.log.append(("abort", operation))
        result = self.abort_results.get(operation, ActuationResult.ACCEPTED)
        return (
            None
            if result is ActuationResult.ACCEPTED
            else AbortFailed(token, operation, result.value)
        )


def authority(
    *,
    generation: int | None = 7,
    seconds: float | None = 10.0,
    radio_tx: "_Answering | None" = None,
) -> tuple[
    ManagedTxAuthority, FakeClock, FakeWakeup, FakeConfigStore, FakeFence, FakeLane
]:
    clock, wakeup = FakeClock(), FakeWakeup()
    log: FenceOrderLog = []
    store, fence, lane = FakeConfigStore(seconds), FakeFence(log), FakeLane(log)
    managed = ManagedTxAuthority(
        lane,
        store,
        fence,
        provider_generation=generation,
        clock=clock,
        wakeup=wakeup,
        attempt_timeout_seconds=1.0,
        retry_delay_seconds=2.0,
        radio_tx=radio_tx,
    )
    return managed, clock, wakeup, store, fence, lane


def _our_cw_is_playing(managed: ManagedTxAuthority) -> None:
    """What ``LocalTxWorkRunner`` leaves: ours, with no intent (MOR-6200).

    A shutdown from plain receive has nothing to release and sends nothing.
    """
    managed._abort_fence.unrecorded_tx = True


@dataclass
class _Answering:
    """A radio that reports transmit every ``period`` seconds while ``answers``.

    The producer of these two legs is ``ManagedTxComposition``: a reading
    counts when its observation time is newer than ``since``.
    """

    answers: bool
    clock: FakeClock | VirtualClock | None = None
    period: float = 0.0
    last: float = float("-inf")

    def _read(self) -> None:
        assert self.clock is not None
        if self.answers and self.clock.now - self.last >= self.period:
            self.last = self.clock.now

    def radio_tx_since(self, since: float) -> bool:
        self._read()
        return self.last > since

    def radio_rx_since(self, since: float) -> bool:
        return False


async def _retry_ticks(clock: FakeClock, wakeup: FakeWakeup, count: int) -> None:
    for _ in range(count):
        revision = wakeup.revision
        clock.now += 2
        wakeup.wake()
        await wakeup.wait_after(revision)
        for _ in range(20):
            await asyncio.sleep(0)


def _force_receives(lane: FakeLane) -> int:
    return sum(e.operation is ActuationOperation.FORCE_RECEIVE for e in lane.effects)


async def _owed_release(
    probe: _Answering, *, delivered: bool = True
) -> tuple[ManagedTxAuthority, FakeClock, FakeWakeup, FakeLane]:
    """A key and its release, no attempt of which is ever confirmed."""
    managed, clock, wakeup, _, _, lane = authority(seconds=None, radio_tx=probe)
    probe.clock = clock
    lane.delivered = delivered
    lane.results.append(ActuationResult.ACCEPTED)
    lane.results.extend([ActuationResult.UNCERTAIN] * 60)
    # Silent until the over has ended: a radio reporting TX before the key
    # refuses the key (MOR-3537).
    answers, probe.answers = probe.answers, False
    assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
    assert await managed.ptt_up("owner") is ManagedTxOutcome.ACCEPTED
    probe.answers = answers
    return managed, clock, wakeup, lane


@pytest.mark.asyncio
async def test_release_repeats_end_when_an_answering_radio_never_confirms() -> None:
    probe = _Answering(True)
    managed, clock, wakeup, lane = await _owed_release(probe)
    await _retry_ticks(clock, wakeup, 10)
    state = (await managed.snapshot()).state
    assert not state.release_required
    assert state.notice == "release_unconfirmed"
    assert state.last_error is None
    sent = _force_receives(lane)
    # The release itself and the repeats until a reading 5 s after the first.
    assert 3 <= sent <= 5
    await _retry_ticks(clock, wakeup, 5)
    assert _force_receives(lane) == sent
    lane.results.clear()
    probe.answers, probe.last = False, float("-inf")  # it reads receive now
    assert await managed.ptt_down("next") is ManagedTxOutcome.ACCEPTED
    assert (await managed.snapshot()).state.notice is None
    await managed.force_off()
    await managed.close()


@pytest.mark.asyncio
async def test_release_is_repeated_without_limit_while_the_radio_is_silent() -> None:
    """MOR-2860: the bound is spent only by a radio that answers."""
    probe = _Answering(False)
    managed, clock, wakeup, lane = await _owed_release(probe)
    await _retry_ticks(clock, wakeup, 30)
    assert (await managed.snapshot()).state.release_required
    assert _force_receives(lane) == 31
    probe.answers = True
    await _retry_ticks(clock, wakeup, 3)
    # It answers again: the bound starts at the first answer, not before it.
    assert (await managed.snapshot()).state.release_required
    assert _force_receives(lane) == 34
    await _retry_ticks(clock, wakeup, 3)
    assert not (await managed.snapshot()).state.release_required
    await managed.close()


@pytest.mark.asyncio
async def test_a_radio_polled_less_often_than_the_repeats_still_ends_them() -> None:
    """rigctld reads PTT every 2 s; a repeat tick without a new reading is not
    silence."""
    probe = _Answering(True, period=2.5)
    managed, clock, wakeup, lane = await _owed_release(probe)
    await _retry_ticks(clock, wakeup, 10)
    assert not (await managed.snapshot()).state.release_required
    await managed.close()


@pytest.mark.asyncio
async def test_giving_up_does_not_admit_a_key_over_a_reported_transmission() -> None:
    managed, clock, wakeup, lane = await _owed_release(_Answering(True))
    await _retry_ticks(clock, wakeup, 10)
    assert not (await managed.snapshot()).state.release_required
    sent = len(lane.effects)
    with pytest.raises(ControllerError, match="radio_tx_unowned"):
        await managed.ptt_down("over-the-transmission")
    assert len(lane.effects) == sent
    await managed.close()


@pytest.mark.asyncio
async def test_the_bound_starts_only_once_a_release_reached_the_radio() -> None:
    managed, clock, wakeup, lane = await _owed_release(
        _Answering(True), delivered=False
    )
    await _retry_ticks(clock, wakeup, 10)
    assert (await managed.snapshot()).state.release_required
    lane.delivered = True
    await _retry_ticks(clock, wakeup, 2)
    assert (await managed.snapshot()).state.release_required
    await _retry_ticks(clock, wakeup, 4)
    assert not (await managed.snapshot()).state.release_required
    await managed.close()


@pytest.mark.asyncio
async def test_repeats_do_not_end_on_releases_that_were_not_sent() -> None:
    """One release was sent; the link then takes none of the next ones."""
    managed, clock, wakeup, lane = await _owed_release(_Answering(True))
    await _retry_ticks(clock, wakeup, 1)
    lane.delivered = False
    await _retry_ticks(clock, wakeup, 10)
    assert (await managed.snapshot()).state.release_required
    lane.delivered = True
    await _retry_ticks(clock, wakeup, 6)
    assert not (await managed.snapshot()).state.release_required
    await managed.close()


@pytest.mark.asyncio
async def test_a_refused_key_does_not_start_the_release_bound() -> None:
    """No release was attempted yet, and none of the attempts gets through."""
    probe = _Answering(False)
    managed, clock, wakeup, _, _, lane = authority(seconds=None, radio_tx=probe)
    probe.clock = clock
    lane.results.append(ActuationResult.REJECTED)
    lane.results.extend([ActuationResult.UNCERTAIN] * 60)
    await managed.ptt_down("owner")
    assert (await managed.snapshot()).state.release_required
    probe.answers, lane.delivered = True, False
    await _retry_ticks(clock, wakeup, 10)
    assert (await managed.snapshot()).state.release_required
    lane.delivered = True
    await _retry_ticks(clock, wakeup, 6)
    assert not (await managed.snapshot()).state.release_required
    await managed.close()


@pytest.mark.asyncio
async def test_a_new_stop_starts_the_release_bound_over() -> None:
    managed, clock, wakeup, lane = await _owed_release(_Answering(True))
    await _retry_ticks(clock, wakeup, 2)
    assert (await managed.snapshot()).state.release_required
    await managed.force_off()
    sent = _force_receives(lane)
    await _retry_ticks(clock, wakeup, 2)
    assert (await managed.snapshot()).state.release_required
    assert _force_receives(lane) == sent + 2
    await _retry_ticks(clock, wakeup, 8)
    assert not (await managed.snapshot()).state.release_required
    await managed.close()


@pytest.mark.asyncio
async def test_a_missing_confirmation_alone_never_blocks_a_key() -> None:
    managed, clock, wakeup, _, _, lane = authority(seconds=None)
    lane.results.append(ActuationResult.UNCERTAIN)
    await managed.force_off()
    assert (await managed.snapshot()).state.release_required
    assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
    sent = _force_receives(lane)
    await _retry_ticks(clock, wakeup, 5)
    assert _force_receives(lane) == sent
    assert (await managed.snapshot()).state.intent == ManagedTxIntent.ptt("owner")
    await managed.force_off()
    await managed.close()


def _assert_force_off_precedes_provider_io(
    log: FenceOrderLog, since: int, *, prefix: tuple[str, ...] = ()
) -> None:
    """Pin the ForceOff ordering rule: within one full-force pass, the fence
    entry must be logged before the provider I/O (settle/settle_abort) that
    pass performs, and nothing but `prefix` may precede the fence.

    `since` bookmarks the log length right before the action that triggers
    the pass. `prefix` names the tags permitted before the fence entry in
    the window -- empty for a pass that starts with the fence, or
    `("effect",)` for the UNCERTAIN-followup case, where the on-attempt
    settle that itself decided to force off is logged first. Exactly one
    fence entry is required, everything before it must equal `prefix`
    exactly, and at least one provider-I/O entry must follow it.
    """
    window = log[since:]
    tags = [entry[0] for entry in window]
    assert tags.count("fence") == 1, f"expected exactly one fence entry, got {tags}"
    index = tags.index("fence")
    assert tuple(tags[:index]) == prefix, (
        f"unexpected provider I/O before the fence: {tags}"
    )
    after = window[index + 1 :]
    assert after, "expected provider I/O logged after the fence"


@pytest.mark.asyncio
async def test_ptt_owner_idempotency_and_disconnect_force_off() -> None:
    managed, clock, _, _, fence, lane = authority()
    assert await managed.ptt_down("owner-a") is ManagedTxOutcome.ACCEPTED
    first = await managed.snapshot()
    clock.now = 105
    assert await managed.ptt_down("owner-a") is ManagedTxOutcome.ACCEPTED
    assert await managed.ptt_down("owner-b") is ManagedTxOutcome.REJECTED
    assert await managed.ptt_up("owner-b") is ManagedTxOutcome.REJECTED
    assert (await managed.snapshot()).state == first.state
    # One owner's end stops the unowned CW work and keeps another owner's key.
    cw, waiting = fence.issue(), fence.issue()
    fence.register(cw, lambda: None)
    fence.register(waiting, lambda: None, scope="owner-b")
    disconnect = managed.start_owner_disconnect("owner-a")
    assert not fence.is_registered(cw) and fence.is_registered(waiting)
    assert len(lane.effects) == 1
    assert await disconnect is ManagedTxOutcome.ACCEPTED
    fence.remove(waiting)
    released = await managed.snapshot()
    assert released.state.intent.kind is ManagedTxIntentKind.RX
    assert not released.state.release_required
    assert fence.calls == 0
    assert [item.operation for item in lane.effects] == [
        ActuationOperation.PTT_ON,
        ActuationOperation.FORCE_RECEIVE,
    ]
    force = lane.effects[-1]
    assert lane.aborts == [(force.token, AbortOperation.STOP_CW)]
    await managed.close()


@pytest.mark.asyncio
async def test_transmit_is_latched_and_force_off_runs_one_abort_family() -> None:
    managed, clock, _, _, fence, lane = authority()
    assert await managed.transmit_on() is ManagedTxOutcome.ACCEPTED
    started = await managed.snapshot()
    clock.now = 106
    assert await managed.transmit_on() is ManagedTxOutcome.ACCEPTED
    assert await managed.owner_disconnect("browser") is ManagedTxOutcome.REJECTED
    assert (await managed.snapshot()).state == started.state
    since = len(fence.log)
    assert await managed.force_off() is ManagedTxOutcome.ACCEPTED
    _assert_force_off_precedes_provider_io(fence.log, since)
    assert fence.calls == 1
    force = lane.effects[-1]
    assert force.operation is ActuationOperation.FORCE_RECEIVE
    assert lane.aborts == [(force.token, AbortOperation.STOP_CW)]
    await managed.close()


@pytest.mark.parametrize("poison", ["force_off", "provider_unavailable"])
async def test_waiting_transmit_on_membership_is_poisoned_before_admission(
    poison: str,
) -> None:
    managed, _, _, _, _, lane = authority()
    ready = asyncio.get_running_loop().create_future()
    pending = managed.start_transmit_on_submission(ready=ready)

    if poison == "force_off":
        receipt = await managed.submit_force_off()
        await receipt.wait_settlement()
    else:
        await managed.provider_unavailable()

    await asyncio.wait_for(asyncio.gather(pending, return_exceptions=True), timeout=0.2)
    assert pending.cancelled()
    assert not ready.done()
    assert all(
        effect.operation is not ActuationOperation.TRANSMIT_ON
        for effect in lane.effects
    )
    if poison == "provider_unavailable":
        await managed.provider_available(8)
    await managed.close()


@pytest.mark.asyncio
async def test_offline_force_off_retries_immediately_when_provider_appears() -> None:
    managed, _, _, _, fence, lane = authority(generation=None)
    since = len(fence.log)
    assert await managed.force_off() is ManagedTxOutcome.ACCEPTED
    # Provider offline: ForceOff's reducer emits no effect (see ForceOff
    # handling in managed_tx_state.reduce_managed_tx), so this full-force
    # pass has no provider I/O for the fence to precede -- only the fence
    # call itself is logged.
    assert fence.log[since:] == [("fence",)]
    assert (await managed.snapshot()).state.release_required
    assert lane.effects == [] and fence.calls == 1
    await managed.provider_available(8)
    assert not (await managed.snapshot()).state.release_required
    assert [effect.operation for effect in lane.effects] == [
        ActuationOperation.FORCE_RECEIVE
    ]
    assert lane.effects[-1].token.provider_generation == 8
    await managed.close()


@pytest.mark.asyncio
async def test_ptt_up_without_provider_retains_owner_scoped_release_debt() -> None:
    managed, _, _, _, fence, lane = authority(generation=7)
    assert await managed.ptt_down("owner-a") is ManagedTxOutcome.ACCEPTED

    async with managed._lock:
        managed._provider_generation = None

    assert await managed.ptt_up("owner-a") is ManagedTxOutcome.ACCEPTED
    released = await managed.snapshot()
    assert released.state.intent.kind is ManagedTxIntentKind.RX
    assert released.state.release_plan is ReleasePlan.PTT_RELEASE
    assert released.state.pending_effect is None
    assert fence.calls == 0
    assert [effect.operation for effect in lane.effects] == [ActuationOperation.PTT_ON]

    await managed.provider_available(8)
    assert [effect.operation for effect in lane.effects] == [
        ActuationOperation.PTT_ON,
        ActuationOperation.FORCE_RECEIVE,
    ]
    assert not (await managed.snapshot()).state.release_required
    await managed.close()


@pytest.mark.asyncio
async def test_rejected_on_retries_release_with_new_epoch() -> None:
    managed, clock, wakeup, _, _, lane = authority()
    lane.results.extend((ActuationResult.REJECTED, ActuationResult.ACCEPTED))
    assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
    failed = await managed.snapshot()
    assert failed.state.intent.kind is ManagedTxIntentKind.RX
    assert failed.state.release_plan is ReleasePlan.FORCE_RELEASE
    retry_epoch = failed.state.effect_epoch + 1
    revision = wakeup.revision
    clock.now += 2
    wakeup.wake()
    await wakeup.wait_after(revision + 1)
    assert lane.effects[-1].token.effect_epoch == retry_epoch
    assert not (await managed.snapshot()).state.release_required
    await managed.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ingress", "operation"),
    [
        ("ptt", ActuationOperation.PTT_ON),
        ("transmit", ActuationOperation.TRANSMIT_ON),
    ],
)
@pytest.mark.parametrize(
    ("release", "cleared"),
    [
        (ActuationResult.ACCEPTED, True),
        (ActuationResult.REJECTED, False),
        (ActuationResult.UNCERTAIN, False),
    ],
)
async def test_uncertain_on_immediately_runs_one_force_off_family(
    ingress: str,
    operation: ActuationOperation,
    release: ActuationResult,
    cleared: bool,
) -> None:
    managed, _, _, _, fence, lane = authority()
    lane.results.extend((ActuationResult.UNCERTAIN, release))
    since = len(fence.log)
    outcome = (
        await managed.ptt_down("owner")
        if ingress == "ptt"
        else await managed.transmit_on()
    )
    assert outcome is ManagedTxOutcome.ACCEPTED
    _assert_force_off_precedes_provider_io(fence.log, since, prefix=("effect",))
    assert fence.calls == 1
    assert [effect.operation for effect in lane.effects] == [
        operation,
        ActuationOperation.FORCE_RECEIVE,
    ]
    force = lane.effects[-1]
    assert force.token.effect_epoch == lane.effects[0].token.effect_epoch + 1
    assert lane.aborts == [(force.token, AbortOperation.STOP_CW)]
    assert (await managed.snapshot()).state.release_required is not cleared
    if not cleared:
        await managed.force_off()
    await managed.close()


@pytest.mark.asyncio
async def test_stale_on_settlement_does_not_run_force_off() -> None:
    managed, _, _, _, fence, lane = authority()
    lane.stale_once = True
    lane.results.append(ActuationResult.UNCERTAIN)
    await managed.ptt_down("owner")
    assert fence.calls == 0 and len(lane.effects) == 1
    await managed.force_off()
    await managed.close()


@pytest.mark.asyncio
async def test_stale_effect_settlement_cannot_clear_current_debt() -> None:
    managed, _, _, _, _, lane = authority()
    lane.stale_once = True
    await managed.force_off()
    projected = await managed.snapshot()
    assert projected.state.release_required
    assert projected.state.pending_effect is not None
    await managed.force_off()
    await managed.close()


@pytest.mark.asyncio
async def test_tot_expiry_uses_the_single_scheduler_and_force_off() -> None:
    managed, clock, wakeup, _, fence, lane = authority(seconds=10)
    await managed.ptt_down("owner")
    revision = wakeup.revision
    assert (await managed.snapshot()).remaining_tot_seconds == 10
    clock.now = 110
    since = len(fence.log)
    wakeup.wake()
    await wakeup.wait_after(revision + 1)
    _assert_force_off_precedes_provider_io(fence.log, since)
    projected = await managed.snapshot()
    assert projected.state.intent.kind is ManagedTxIntentKind.RX
    assert projected.remaining_tot_seconds is None
    assert fence.calls == 1
    assert lane.effects[-1].operation is ActuationOperation.FORCE_RECEIVE
    await managed.close()


@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_ptt_up_after_unconfirmed_tot_release_is_rejected(
    virtual_clock: VirtualClock,
) -> None:
    lane, fence = FakeLane(), FakeFence()
    probe = _Answering(False, clock=virtual_clock)
    managed = ManagedTxAuthority(
        lane,
        FakeConfigStore(10),
        fence,
        provider_generation=7,
        clock=virtual_clock,
        radio_tx=probe,
    )
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        probe.answers = True
        lane.results.extend([ActuationResult.UNCERTAIN] * 20)
        await virtual_clock.elapse_until(
            lambda: fence.unrecorded_tx, limit=20, description="unconfirmed TOT release"
        )
        state = (await managed.snapshot()).state
        assert state.intent.kind is ManagedTxIntentKind.RX
        assert not state.release_required
        written = list(lane.effects)
        assert await managed.ptt_up("owner") is ManagedTxOutcome.REJECTED
        assert lane.effects == written
    finally:
        lane.results.clear()
        await managed.force_off()
        await managed.close()


@pytest.mark.asyncio
async def test_tot_cut_leaves_a_reason_in_state_and_one_warning_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """MOR-4978 (S11): a TOT cut must say the TOT fired.

    Before, the over ended with ``lastError`` null, ``lastActuation``
    ``force_receive``, and only a nameless "release attempt" line in the
    log. The clock here is the file's fake one: no real sleeps.
    """
    managed, clock, wakeup, _, _, lane = authority(seconds=10)
    await managed.ptt_down("owner")
    revision = wakeup.revision
    clock.now = 110
    with caplog.at_level(logging.INFO, logger=_AUTHORITY_LOGGER):
        wakeup.wake()
        await wakeup.wait_after(revision + 1)
    force = lane.effects[-1]
    assert force.operation is ActuationOperation.FORCE_RECEIVE
    projected = await managed.snapshot()
    assert projected.state.intent.kind is ManagedTxIntentKind.RX
    assert projected.state.last_error == TOT_EXPIRED_LAST_ERROR
    assert _authority_log(caplog) == [
        (
            "WARNING",
            "managed TX TOT expired after 10.0s (limit 10.0s); forcing unkey",
        ),
        (
            "INFO",
            f"managed TX release attempt {force.token.attempt_id}: "
            "force_receive accepted",
        ),
    ]
    # The reason brands the ended over, not the radio: a new over starts clean.
    assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
    assert (await managed.snapshot()).state.last_error is None
    await managed.force_off()
    await managed.close()


@pytest.mark.asyncio
async def test_live_tot_edit_persists_then_recomputes_from_original_start() -> None:
    managed, clock, _, store, _, _ = authority(seconds=10)
    await managed.ptt_down("owner")
    original_start = (await managed.snapshot()).state.tx_started_at_monotonic
    clock.now = 105
    assert (await managed.set_tot_seconds(20)).timeout_seconds == 20
    projected = await managed.snapshot()
    assert store.values == [20]
    assert projected.state.tx_started_at_monotonic == original_start
    assert projected.state.tot_deadline_monotonic == 120
    assert projected.remaining_tot_seconds == 15
    assert (await managed.set_tot_seconds(None)).timeout_seconds is None
    assert (await managed.snapshot()).remaining_tot_seconds is None
    await managed.force_off()
    await managed.close()


@pytest.mark.asyncio
async def test_live_tot_edit_at_or_below_elapsed_forces_off_immediately(
    caplog: pytest.LogCaptureFixture,
) -> None:
    managed, clock, _, store, fence, lane = authority(seconds=20)
    await managed.ptt_down("owner")
    clock.now = 105
    since = len(fence.log)
    with caplog.at_level(logging.INFO, logger=_AUTHORITY_LOGGER):
        assert (await managed.set_tot_seconds(5)).timeout_seconds == 5
    _assert_force_off_precedes_provider_io(fence.log, since)
    projected = await managed.snapshot()
    assert store.values == [5]
    assert projected.state.intent.kind is ManagedTxIntentKind.RX
    assert projected.state.last_error == TOT_EXPIRED_LAST_ERROR
    assert projected.remaining_tot_seconds is None
    assert [line for line in _authority_log(caplog) if line[0] == "WARNING"] == [
        (
            "WARNING",
            "managed TX TOT expired after 5.0s (limit 5.0s); forcing unkey",
        ),
    ]
    assert fence.calls == 1
    assert lane.effects[-1].operation is ActuationOperation.FORCE_RECEIVE
    await managed.close()


@pytest.mark.asyncio
async def test_config_failure_does_not_activate_value() -> None:
    managed, _, _, store, _, _ = authority(seconds=10)
    await managed.ptt_down("owner")
    before = await managed.snapshot()
    store.fail = True
    with pytest.raises(OSError, match="persistence failed"):
        await managed.set_tot_seconds(30)
    after = await managed.snapshot()
    assert after.configured_tot_seconds == 10
    assert after.state.tot_deadline_monotonic == before.state.tot_deadline_monotonic
    await managed.force_off()
    await managed.close()


@pytest.mark.asyncio
async def test_simultaneous_tot_and_retry_due_chooses_force_off() -> None:
    managed, clock, _, _, fence, lane = authority()
    await managed.ptt_down("owner")
    managed._retry_due = 110
    clock.now = 110
    since = len(fence.log)
    await managed._process_due()
    _assert_force_off_precedes_provider_io(fence.log, since)
    assert fence.calls == 1
    assert lane.effects[-1].operation is ActuationOperation.FORCE_RECEIVE
    await managed.close()


@pytest.mark.asyncio
async def test_repeated_force_off_is_accepted_and_advances_epoch() -> None:
    managed, _, _, _, fence, lane = authority()
    since = len(fence.log)
    assert await managed.force_off() is ManagedTxOutcome.ACCEPTED
    _assert_force_off_precedes_provider_io(fence.log, since)
    first = lane.effects[-1].token.effect_epoch
    since = len(fence.log)
    assert await managed.force_off() is ManagedTxOutcome.ACCEPTED
    _assert_force_off_precedes_provider_io(fence.log, since)
    assert lane.effects[-1].token.effect_epoch == first + 1
    assert fence.calls == 2
    await managed.close()


@pytest.mark.asyncio
async def test_unavailable_start_is_synchronous_idempotent_and_generation_is_strict() -> (
    None
):
    managed, _, _, _, fence, lane = authority(generation=7)
    first = managed.start_provider_unavailable()
    second = managed.start_provider_unavailable()

    assert first is second
    assert managed._provider_generation is None
    assert managed._state.intent.kind is ManagedTxIntentKind.RX
    assert not managed._state.release_required
    assert fence.calls == 1 and lane.effects == []
    await first
    for stale_generation in (6, 7):
        with pytest.raises(ValueError, match="increase"):
            await managed.provider_available(stale_generation)
    await managed.provider_available(8)
    assert (await managed.snapshot()).provider_generation == 8
    with pytest.raises(RuntimeError, match="unavailable first"):
        await managed.provider_available(9)
    await managed.close()


@pytest.mark.asyncio
async def test_fence_only_then_scheduled_unavailable_can_admit_old_ptt() -> None:
    managed, _, _, _, fence, lane = authority(generation=7)
    cleanup = fence.force_off()
    allow_unavailable = asyncio.Event()

    async def delayed_unavailable() -> None:
        await allow_unavailable.wait()
        await managed.provider_unavailable()

    unavailable = asyncio.create_task(delayed_unavailable())
    submission = managed.start_ptt_submission(True, "owner")
    accepted = await submission

    assert accepted.outcome is ManagedTxOutcome.ACCEPTED
    assert lane.effects[0].token.provider_generation == 7
    allow_unavailable.set()
    await unavailable
    await cleanup
    await managed.provider_available(8)
    await managed.close()


@pytest.mark.asyncio
async def test_unavailable_start_invalidates_active_effect_before_return() -> None:
    managed, _, _, _, fence, lane = authority(generation=7)
    allow_old_on = lane.block_next()
    old_on = asyncio.create_task(managed.transmit_on())
    effect = await asyncio.wait_for(lane.started.get(), 0.2)
    guard = lane.guards[-1]
    assert effect.operation is ActuationOperation.TRANSMIT_ON
    assert callable(guard) and guard()

    completion = managed.start_provider_unavailable()

    assert managed._provider_generation is None
    assert managed._state.intent.kind is ManagedTxIntentKind.RX
    assert managed._state.release_plan is ReleasePlan.FORCE_RELEASE
    assert managed._state.pending_effect is None
    assert fence.calls == 1
    assert callable(guard) and not guard()

    await completion
    await managed.provider_available(8)
    allow_old_on.set()
    assert await old_on is ManagedTxOutcome.ACCEPTED
    assert [item.operation for item in lane.effects] == [
        ActuationOperation.TRANSMIT_ON,
        ActuationOperation.FORCE_RECEIVE,
    ]
    assert lane.effects[-1].token.provider_generation == 8
    assert not managed._state.release_required
    await managed.close()


@pytest.mark.asyncio
async def test_unavailable_start_blocks_pending_and_new_on_while_cleanup_waits() -> (
    None
):
    managed, _, _, _, fence, lane = authority(generation=7)
    cleanup_started, allow_cleanup = asyncio.Event(), asyncio.Event()

    async def cleanup() -> None:
        cleanup_started.set()
        await allow_cleanup.wait()

    fence.register(fence.issue(), cleanup)
    ready = asyncio.get_running_loop().create_future()
    pending = managed.start_ptt_submission(True, "pending", ready=ready)

    completion = managed.start_provider_unavailable()
    after = managed.start_ptt_submission(True, "after")
    transmit = asyncio.create_task(managed.submit_transmit_on())
    after_receipt, transmit_receipt = await asyncio.gather(after, transmit)

    await asyncio.wait_for(cleanup_started.wait(), 0.2)
    await asyncio.wait_for(asyncio.gather(pending, return_exceptions=True), timeout=0.2)
    assert cleanup_started.is_set()
    assert not completion.done()
    assert after_receipt.outcome is ManagedTxOutcome.REJECTED
    assert transmit_receipt.outcome is ManagedTxOutcome.REJECTED
    assert lane.effects == []
    assert pending.cancelled()

    allow_cleanup.set()
    await completion
    await managed.provider_available(8)
    await managed.close()


@pytest.mark.asyncio
async def test_cancelled_unavailable_waiter_does_not_cancel_owned_cleanup() -> None:
    managed, _, _, _, fence, _ = authority(generation=7)
    cleanup_started, allow_cleanup = asyncio.Event(), asyncio.Event()

    async def cleanup() -> None:
        cleanup_started.set()
        await allow_cleanup.wait()

    fence.register(fence.issue(), cleanup)
    completion = managed.start_provider_unavailable()
    waiter = asyncio.create_task(managed.provider_unavailable())
    await asyncio.wait_for(cleanup_started.wait(), 0.2)

    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    assert not completion.cancelled() and not completion.done()
    assert managed.start_provider_unavailable() is completion

    allow_cleanup.set()
    await completion
    await managed.provider_available(8)
    await managed.close()


@pytest.mark.asyncio
async def test_stale_old_release_acceptance_cannot_clear_replacement_debt() -> None:
    managed, _, _, _, _, lane = authority(generation=7)
    lane.results.extend((ActuationResult.ACCEPTED, ActuationResult.REJECTED))
    old_gate = lane.block_next()
    old_release = asyncio.create_task(managed.force_off())
    old_effect = await asyncio.wait_for(lane.started.get(), 0.2)
    assert old_effect.token.provider_generation == 7

    await managed.provider_unavailable()
    await managed.provider_available(8)
    current = lane.effects[-1]
    assert current.operation is ActuationOperation.FORCE_RECEIVE
    assert current.token.provider_generation == 8
    assert (await managed.snapshot()).state.release_required

    old_gate.set()
    await old_release
    projected = await managed.snapshot()
    assert (
        projected.state.release_required and projected.state.last_actuation is not None
    )
    assert projected.state.last_actuation.attempt_id == current.token.attempt_id

    await managed.force_off()
    await managed.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "old_result",
    [ActuationResult.ACCEPTED, ActuationResult.REJECTED, ActuationResult.UNCERTAIN],
    ids=["accepted", "rejected", "uncertain"],
)
async def test_rekey_while_release_pending_keeps_the_new_over(
    old_result: ActuationResult,
) -> None:
    """MOR-5576: a quick re-key is admitted while our release is pending.

    The late old-release settlement — success, failure or timeout — must
    not unkey, retry against, or corrupt the new transmission: the new
    over keeps its own release debt for a later release, link drop and
    TOT cut.
    """
    managed, clock, _, _, _, lane = authority(generation=7)
    assert await managed.ptt_down("a") is ManagedTxOutcome.ACCEPTED
    old_on = await lane.started.get()
    assert old_on.operation is ActuationOperation.PTT_ON
    lane.results.append(old_result)
    release_gate = lane.block_next()
    release = await managed.submit_ptt(False, "a")
    old_release = await lane.started.get()
    assert old_release.operation is ActuationOperation.FORCE_RECEIVE

    clock.now = 105.0
    rekey = await managed.submit_ptt(True, "b")
    assert rekey.outcome is ManagedTxOutcome.ACCEPTED
    new_on = await lane.started.get()
    assert new_on.operation is ActuationOperation.PTT_ON
    assert new_on.token.effect_epoch == old_release.token.effect_epoch + 1
    assert managed.tx_holder_nowait() == "b"
    assert (await managed.snapshot()).state.release_required

    release_gate.set()
    await release.wait_settlement()
    settled = await rekey.wait_settlement()
    assert settled is not None and settled.result is ActuationResult.ACCEPTED
    state = (await managed.snapshot()).state
    assert state.intent == ManagedTxIntent.ptt("b")
    assert state.release_required is True
    assert state.pending_effect is None
    assert state.last_error is None
    assert state.tot_deadline_monotonic == 115.0

    assert await managed.ptt_up("b") is ManagedTxOutcome.ACCEPTED
    assert not (await managed.snapshot()).state.release_required
    assert await managed.ptt_down("c") is ManagedTxOutcome.ACCEPTED
    assert await managed.owner_disconnect("c") is ManagedTxOutcome.ACCEPTED
    assert not (await managed.snapshot()).state.release_required
    assert await managed.ptt_down("d") is ManagedTxOutcome.ACCEPTED
    clock.now = 115.0
    await managed._process_due()
    assert not (await managed.snapshot()).state.release_required
    assert [effect.operation for effect in lane.effects] == [
        ActuationOperation.PTT_ON,
        ActuationOperation.FORCE_RECEIVE,
        ActuationOperation.PTT_ON,
        ActuationOperation.FORCE_RECEIVE,
        ActuationOperation.PTT_ON,
        ActuationOperation.FORCE_RECEIVE,
        ActuationOperation.PTT_ON,
        ActuationOperation.FORCE_RECEIVE,
    ]
    await managed.close()


async def _cat_key(managed: ManagedTxAuthority, owner: str) -> None:
    submission = await managed.start_ptt_submission(
        True, owner, channel=TxChannel(owner, cat=True)
    )
    await submission.wait_settlement()
    assert submission.outcome is ManagedTxOutcome.ACCEPTED


@pytest.mark.asyncio
async def test_microphone_may_feed_nowait_page_key_is_true() -> None:
    """A page key may feed; receive before and after may not."""
    managed, *_ = authority()
    assert managed.microphone_may_feed_nowait() is False
    assert await managed.ptt_down("a") is ManagedTxOutcome.ACCEPTED
    assert managed.microphone_may_feed_nowait() is True
    assert await managed.ptt_up("a") is ManagedTxOutcome.ACCEPTED
    assert managed.microphone_may_feed_nowait() is False
    await managed.close()


@pytest.mark.asyncio
async def test_microphone_may_feed_nowait_cat_key_is_false() -> None:
    """A CAT key may not feed; the settled receive after it may not either."""
    managed, *_ = authority()
    assert managed.microphone_may_feed_nowait() is False
    await _cat_key(managed, "a")
    assert managed.microphone_may_feed_nowait() is False
    assert await managed.ptt_up("a") is ManagedTxOutcome.ACCEPTED
    assert managed.microphone_may_feed_nowait() is False
    await managed.close()


@pytest.mark.asyncio
async def test_microphone_may_feed_nowait_owed_cat_release_is_false() -> None:
    """Owed and settled receive after a CAT key may not feed."""
    managed, *_ = authority()
    await _cat_key(managed, "a")
    gate = managed._lane.block_next()
    release = await managed.submit_ptt(False, "a")
    assert release.outcome is ManagedTxOutcome.ACCEPTED
    assert (await managed.snapshot()).state.release_required
    assert managed.microphone_may_feed_nowait() is False
    gate.set()
    await release.wait_settlement()
    assert not (await managed.snapshot()).state.release_required
    assert managed.microphone_may_feed_nowait() is False
    assert await managed.ptt_down("a") is ManagedTxOutcome.ACCEPTED
    assert managed.microphone_may_feed_nowait() is True
    assert await managed.ptt_up("a") is ManagedTxOutcome.ACCEPTED
    assert managed.microphone_may_feed_nowait() is False
    await managed.close()


@pytest.mark.asyncio
async def test_microphone_may_feed_nowait_given_up_cat_release_is_false() -> None:
    """A given-up CAT release leaves receive, so nothing may feed."""
    managed, *_ = authority()
    await _cat_key(managed, "a")
    managed._lane.results.append(ActuationResult.UNCERTAIN)
    release = await managed.submit_ptt(False, "a")
    assert release.outcome is ManagedTxOutcome.ACCEPTED
    await release.wait_settlement()
    assert (await managed.snapshot()).state.release_required
    async with managed._lock:
        given_up = managed._reduce_locked(ReleaseGivenUp())  # noqa: SL001
    assert given_up.outcome is not ManagedTxOutcome.REJECTED
    assert not (await managed.snapshot()).state.release_required
    assert managed.microphone_may_feed_nowait() is False
    await managed.close()


@pytest.mark.asyncio
async def test_microphone_may_feed_nowait_latched_transmit_is_true() -> None:
    """A latched transmit may feed; the force-off receive after it may not."""
    managed, *_ = authority()
    await _cat_key(managed, "a")
    assert await managed.ptt_up("a") is ManagedTxOutcome.ACCEPTED
    assert await managed.transmit_on() is ManagedTxOutcome.ACCEPTED
    assert managed.microphone_may_feed_nowait() is True
    await managed.force_off()
    assert managed.microphone_may_feed_nowait() is False
    await managed.close()


@pytest.mark.asyncio
async def test_microphone_may_feed_nowait_force_off_is_false_until_page_key() -> None:
    """A force off after a CAT key may not feed, until the page's own key."""
    managed, *_ = authority()
    await _cat_key(managed, "a")
    assert await managed.force_off() is ManagedTxOutcome.ACCEPTED
    assert not (await managed.snapshot()).state.release_required
    assert managed.microphone_may_feed_nowait() is False
    assert await managed.ptt_down("a") is ManagedTxOutcome.ACCEPTED
    assert managed.microphone_may_feed_nowait() is True
    assert await managed.ptt_up("a") is ManagedTxOutcome.ACCEPTED
    assert managed.microphone_may_feed_nowait() is False
    await managed.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ingress", "operation"),
    [
        ("ptt", ActuationOperation.PTT_ON),
        ("transmit", ActuationOperation.TRANSMIT_ON),
    ],
)
@pytest.mark.parametrize("shutdown", [False, True], ids=["replacement", "shutdown"])
async def test_active_replacement_never_replays_on(
    ingress: str, operation: ActuationOperation, shutdown: bool
) -> None:
    managed, _, _, _, fence, lane = authority(generation=7)
    outcome = (
        await managed.ptt_down("owner")
        if ingress == "ptt"
        else await managed.transmit_on()
    )
    assert outcome is ManagedTxOutcome.ACCEPTED

    retired: list[int] = []
    if shutdown:
        assert (
            await managed.shutdown(
                retire_provider=lambda generation: _append_async(retired, generation),
                termination=asyncio.Event(),
            )
            is ShutdownResult.DRAINED
        )
    else:
        await managed.provider_unavailable()
        assert (await managed.snapshot()).provider_generation is None
        assert (await managed.snapshot()).state.release_required
        await managed.provider_available(8)

    assert [effect.operation for effect in lane.effects] == [
        operation,
        ActuationOperation.FORCE_RECEIVE,
    ]
    assert lane.effects[-1].token.provider_generation == (7 if shutdown else 8)
    assert fence.calls == 1
    assert retired == ([7] if shutdown else [])
    assert not (await managed.snapshot()).state.release_required
    if not shutdown:
        await managed.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replacement_first", [True, False], ids=["replacement-first", "shutdown-first"]
)
async def test_unavailable_start_and_shutdown_overlap_drains_new_generation(
    replacement_first: bool,
) -> None:
    managed, _, _, _, _, lane = authority(generation=7)
    _our_cw_is_playing(managed)
    retired: list[int] = []
    old_gate: asyncio.Event | None = None

    if replacement_first:
        await managed.start_provider_unavailable()
        shutdown = asyncio.create_task(
            managed.shutdown(
                retire_provider=lambda generation: _append_async(retired, generation),
                termination=asyncio.Event(),
            )
        )
        while not managed._shutting_down:
            await asyncio.sleep(0)
    else:
        old_gate = lane.block_next()
        shutdown = asyncio.create_task(
            managed.shutdown(
                retire_provider=lambda generation: _append_async(retired, generation),
                termination=asyncio.Event(),
            )
        )
        old_release = await asyncio.wait_for(lane.started.get(), 0.2)
        assert old_release.token.provider_generation == 7
        await managed.start_provider_unavailable()
        assert lane.guards[-1]() is True

    await managed.provider_available(8)
    if old_gate is not None:
        old_gate.set()
    assert await asyncio.wait_for(shutdown, 0.2) is ShutdownResult.DRAINED
    assert retired == [8]
    assert not managed._state.release_required


@pytest.mark.asyncio
async def test_unavailable_start_after_clean_shutdown_barrier_does_not_mutate() -> None:
    managed, _, _, _, fence, _ = authority(generation=7)
    retirement_started, allow_retirement = asyncio.Event(), asyncio.Event()

    async def retire_provider(_generation: int) -> None:
        retirement_started.set()
        await allow_retirement.wait()

    shutdown = asyncio.create_task(
        managed.shutdown(
            retire_provider=retire_provider,
            termination=asyncio.Event(),
        )
    )
    await asyncio.wait_for(retirement_started.wait(), 0.2)
    state_before = managed._state
    generation_before = managed._provider_generation
    fence_calls_before = fence.calls

    with pytest.raises(RuntimeError, match="shutdown drain is complete"):
        managed.start_provider_unavailable()

    assert managed._state is state_before
    assert managed._provider_generation == generation_before
    assert fence.calls == fence_calls_before
    allow_retirement.set()
    assert await asyncio.wait_for(shutdown, 0.2) is ShutdownResult.DRAINED


@pytest.mark.asyncio
async def test_inflight_on_settlement_is_stale_after_replacement() -> None:
    managed, _, _, _, fence, lane = authority(generation=7)
    on_gate = lane.block_next()
    pending_on = asyncio.create_task(managed.transmit_on())
    old_on = await asyncio.wait_for(lane.started.get(), 0.2)
    assert old_on.operation is ActuationOperation.TRANSMIT_ON

    await managed.provider_unavailable()
    await managed.provider_available(8)
    on_gate.set()
    assert await pending_on is ManagedTxOutcome.ACCEPTED

    assert [effect.operation for effect in lane.effects] == [
        ActuationOperation.TRANSMIT_ON,
        ActuationOperation.FORCE_RECEIVE,
    ]
    assert lane.effects[-1].token.provider_generation == 8
    assert fence.calls == 1
    assert not (await managed.snapshot()).state.release_required
    await managed.close()


@pytest.mark.asyncio
async def test_provider_arrival_wins_retry_tie_without_duplicate_effect() -> None:
    managed, clock, _, _, _, lane = authority(generation=None)
    await managed._stop_scheduler(managed._scheduler_task)
    await managed.force_off()
    managed._retry_due = clock.now

    release_gate = lane.block_next()
    arrival = asyncio.create_task(managed.provider_available(8))
    try:
        pending = await asyncio.wait_for(lane.started.get(), 0.2)
        due = asyncio.create_task(managed._process_due())
        await asyncio.wait_for(due, 0.2)
        retry_due_while_pending = managed._retry_due
    finally:
        release_gate.set()
        await arrival

    assert len(lane.effects) == 1
    assert lane.effects[0] == pending
    assert pending.operation is ActuationOperation.FORCE_RECEIVE
    assert pending.token.provider_generation == 8
    assert retry_due_while_pending is None
    settled = await managed.snapshot()
    assert not settled.state.release_required
    assert settled.state.pending_effect is None
    assert managed._retry_due is None
    await managed.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_result", [ActuationResult.REJECTED, ActuationResult.UNCERTAIN]
)
async def test_shutdown_retries_each_nonacceptance_before_retirement(
    first_result: ActuationResult,
) -> None:
    managed, clock, wakeup, _, _, lane = authority(generation=7)
    _our_cw_is_playing(managed)
    lane.results.extend((first_result, ActuationResult.ACCEPTED))
    retired: list[int] = []

    async def retire(generation: int) -> None:
        retired.append(generation)

    task = asyncio.create_task(
        managed.shutdown(retire_provider=retire, termination=asyncio.Event())
    )
    await asyncio.wait_for(lane.started.get(), 0.2)
    while managed._retry_due is None:
        await asyncio.sleep(0)
    assert retired == []
    revision = wakeup.revision
    clock.now = managed._retry_due
    wakeup.wake()
    await wakeup.wait_after(revision + 1)

    assert await asyncio.wait_for(task, 0.2) is ShutdownResult.DRAINED
    assert retired == [7]
    assert [effect.operation for effect in lane.effects] == [
        ActuationOperation.FORCE_RECEIVE,
        ActuationOperation.FORCE_RECEIVE,
    ]
    assert not (await managed.snapshot()).state.release_required
    assert managed._scheduler_task.done()


@pytest.mark.asyncio
async def test_offline_shutdown_drains_after_replacement_arrives() -> None:
    managed, _, _, _, _, lane = authority(generation=None)
    _our_cw_is_playing(managed)
    retired: list[int] = []

    async def retire(generation: int) -> None:
        retired.append(generation)

    task = asyncio.create_task(
        managed.shutdown(retire_provider=retire, termination=asyncio.Event())
    )
    await asyncio.sleep(0)
    assert (await managed.snapshot()).state.release_required
    assert retired == [] and not task.done()

    await managed.provider_available(8)
    assert await asyncio.wait_for(task, 0.2) is ShutdownResult.DRAINED
    assert retired == [8]
    assert [effect.operation for effect in lane.effects] == [
        ActuationOperation.FORCE_RECEIVE
    ]


@pytest.mark.asyncio
async def test_replacement_during_shutdown_stales_old_release() -> None:
    managed, _, _, _, _, lane = authority(generation=7)
    _our_cw_is_playing(managed)
    old_gate = lane.block_next()
    shutdown = asyncio.create_task(
        managed.shutdown(
            retire_provider=lambda _generation: asyncio.sleep(0),
            termination=asyncio.Event(),
        )
    )
    old = await asyncio.wait_for(lane.started.get(), 0.2)
    assert old.token.provider_generation == 7

    await managed.provider_unavailable()
    await managed.provider_available(8)
    old_gate.set()

    assert await asyncio.wait_for(shutdown, 0.2) is ShutdownResult.DRAINED
    assert lane.effects[-1].token.provider_generation == 8
    assert not (await managed.snapshot()).state.release_required


@pytest.mark.asyncio
async def test_termination_before_initial_release_acceptance_preserves_debt() -> None:
    managed, _, _, _, _, lane = authority(generation=7)
    _our_cw_is_playing(managed)
    release_gate = lane.block_next()
    termination = asyncio.Event()
    retired: list[int] = []
    shutdown = asyncio.create_task(
        managed.shutdown(
            retire_provider=lambda generation: _append_async(retired, generation),
            termination=termination,
        )
    )
    await asyncio.wait_for(lane.started.get(), 0.2)
    before = await managed.snapshot()
    termination.set()
    asyncio.get_running_loop().call_soon(release_gate.set)
    result = await asyncio.wait_for(shutdown, 0.2)

    assert result is ShutdownResult.TERMINATED
    assert retired == []
    assert await managed.snapshot() == before
    assert managed._scheduler_task.done()
    with pytest.raises(RuntimeError, match="clean RX state"):
        await managed.close()


@pytest.mark.asyncio
async def test_termination_poisons_a_concurrent_arrival_settlement() -> None:
    managed, _, _, _, _, lane = authority(generation=7)
    _our_cw_is_playing(managed)
    lane.results.append(ActuationResult.REJECTED)
    termination = asyncio.Event()
    retired: list[int] = []
    shutdown = asyncio.create_task(
        managed.shutdown(
            retire_provider=lambda generation: _append_async(retired, generation),
            termination=termination,
        )
    )
    await asyncio.wait_for(lane.started.get(), 0.2)
    while managed._retry_due is None:
        await asyncio.sleep(0)

    await managed.provider_unavailable()
    arrival_gate = lane.block_next()
    arrival = asyncio.create_task(managed.provider_available(8))
    current_release = await asyncio.wait_for(lane.started.get(), 0.2)
    assert current_release.token.provider_generation == 8
    termination.set()

    assert await asyncio.wait_for(shutdown, 0.2) is ShutdownResult.TERMINATED
    before = await managed.snapshot()
    assert before.state.release_required and retired == []
    assert managed._scheduler_task.done()
    arrival_gate.set()
    await arrival
    assert await managed.snapshot() == before
    with pytest.raises(RuntimeError, match="clean RX state"):
        await managed.close()


@pytest.mark.asyncio
async def test_retirement_failure_does_not_close_authority() -> None:
    managed, _, _, _, _, _ = authority(generation=7)
    failure = RuntimeError("retirement failed")

    async def fail_retirement(_generation: int) -> None:
        raise failure

    with pytest.raises(RuntimeError, match="retirement failed") as raised:
        await managed.shutdown(
            retire_provider=fail_retirement, termination=asyncio.Event()
        )
    assert raised.value is failure
    assert not managed._scheduler_task.done()
    await managed.close()


@pytest.mark.asyncio
async def test_shutdown_is_shielded_idempotent_and_blocks_new_ingress() -> None:
    managed, _, _, _, _, lane = authority(generation=7)
    _our_cw_is_playing(managed)
    gate = lane.block_next()
    retired: list[int] = []
    termination = asyncio.Event()

    async def retire(generation: int) -> None:
        retired.append(generation)

    first = asyncio.create_task(
        managed.shutdown(retire_provider=retire, termination=termination)
    )
    await asyncio.wait_for(lane.started.get(), 0.2)
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)

    with pytest.raises(RuntimeError, match="shutting down"):
        await managed.ptt_down("owner")
    second = asyncio.create_task(
        managed.shutdown(retire_provider=retire, termination=termination)
    )
    gate.set()

    assert await asyncio.wait_for(second, 0.2) is ShutdownResult.DRAINED
    assert retired == [7]


async def _append_async(values: list[int], value: int) -> None:
    values.append(value)


@pytest.mark.asyncio
async def test_close_refuses_active_debt_or_pending_without_mutation() -> None:
    managed, _, _, _, fence, lane = authority()
    scheduler = managed._scheduler_task
    await managed.transmit_on()
    for prepare in (
        None,
        ActuationResult.REJECTED,
        "stale",
    ):
        if prepare is ActuationResult.REJECTED:
            await managed.force_off()
            lane.results.append(prepare)
            await managed.ptt_down("owner")
        elif prepare == "stale":
            await managed.force_off()
            lane.stale_once = True
            await managed.force_off()
        state, calls, effects = managed._state, fence.calls, tuple(lane.effects)
        with pytest.raises(RuntimeError, match="clean RX state"):
            await managed.close()
        assert managed._state is state
        assert managed._scheduler_task is scheduler and not scheduler.done()
        assert (fence.calls, tuple(lane.effects)) == (calls, effects)
    await managed.force_off()
    await managed.close()


@pytest.mark.asyncio
async def test_close_disposes_clean_scheduler_idempotently_without_effects() -> None:
    managed, _, _, _, fence, lane = authority()
    scheduler, state = managed._scheduler_task, managed._state
    await managed.close()
    assert scheduler.done() and managed._state is state
    assert fence.calls == 0 and lane.effects == [] and lane.aborts == []
    await managed.close()
    assert fence.calls == 0


@pytest.mark.asyncio
async def test_cleanup_drain_reaps_done_task_before_queued_discard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    managed, _, _, _, fence, _ = authority()
    await managed._stop_scheduler(managed._scheduler_task)
    managed._pending_abort_cleanup.append(fence.force_off())
    managed._start_abort_cleanup()
    (cleanup,) = managed._abort_cleanup
    gather = asyncio.gather

    def bounded_gather(*tasks, **kwargs):
        assert not tasks or not all(
            isinstance(task, asyncio.Future) and task.done() for task in tasks
        ), "drain awaited completed owned cleanup before queued discard"
        return gather(*tasks, **kwargs)

    async def drain() -> None:
        assert cleanup.done() and cleanup in managed._abort_cleanup
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "gather", bounded_gather)
            await managed._finish_abort_cleanup()
        assert not managed._abort_cleanup

    try:
        await asyncio.create_task(drain())
    finally:
        cleanup.result()
        managed._abort_cleanup.discard(cleanup)
        await asyncio.wait_for(managed.close(), 1)


@pytest.mark.asyncio
async def test_ten_thousand_idempotent_commands_keep_one_scheduler() -> None:
    managed, _, _, _, _, lane = authority()
    scheduler = managed._scheduler_task
    await managed.transmit_on()
    for _ in range(10_000):
        assert await managed.transmit_on() is ManagedTxOutcome.ACCEPTED
    assert managed._scheduler_task is scheduler and not scheduler.done()
    assert [effect.operation for effect in lane.effects] == [
        ActuationOperation.TRANSMIT_ON
    ]
    assert not hasattr(managed, "observed_ptt")
    await managed.force_off()
    await managed.close()


@pytest.mark.asyncio
async def test_managed_admission_fails_closed_for_unrepresentable_descriptor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rigplane.core import command_dispatch
    from rigplane.core.state_pipeline_contracts import CommandIntent

    descriptor = command_dispatch.command_descriptor("set_repeater_shift")
    assert descriptor is not None
    invalid = replace(descriptor, tx_policy=cast(Any, "relay-ish"))
    monkeypatch.setattr(
        command_dispatch, "_COMMAND_DESCRIPTORS", {invalid.name: invalid}
    )
    managed, _, _, _, _, _ = authority()
    command = CommandIntent("unsafe", invalid.name, {"direction": 1}, "test")
    try:
        with pytest.raises(CommandError, match="is not admitted"):
            await managed.admit_managed_write(command)
    finally:
        await managed.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["force_off", "shutdown", "offline_shutdown"])
async def test_real_fence_releases_before_cleanup_and_shutdown_waits_for_cleanup(
    entry: str,
) -> None:
    fence = TxAbortFence()
    old = fence.issue()
    cleanup_started, finish_cleanup = asyncio.Event(), asyncio.Event()
    off_written = asyncio.Event()
    writes: list[bool] = []
    retired: list[int] = []

    class Actuator:
        async def actuate(self, token, operation, *, is_current=None):
            assert not fence.is_current(old)
            state = (await managed.snapshot()).state
            assert state.intent.kind is ManagedTxIntentKind.RX
            if operation is ActuationOperation.FORCE_RECEIVE:
                writes.append(False)
                off_written.set()
            return ActuationResult.ACCEPTED

    async def cleanup() -> None:
        assert (await managed.snapshot()).state.intent.kind is ManagedTxIntentKind.RX
        cleanup_started.set()
        await finish_cleanup.wait()

    fence.register(old, cleanup)
    managed = ManagedTxAuthority(
        ManagedTxEffectLane(Actuator()),
        FakeConfigStore(None),
        fence,
        provider_generation=None if entry == "offline_shutdown" else 7,
    )
    _our_cw_is_playing(managed)
    task = asyncio.create_task(
        managed.force_off()
        if entry == "force_off"
        else managed.shutdown(
            retire_provider=lambda generation: _append_async(retired, generation),
            termination=asyncio.Event(),
        )
    )
    try:
        if entry == "offline_shutdown":
            while not (await managed.snapshot()).state.release_required:
                await asyncio.sleep(0)
            assert not fence.is_current(old)
            await managed.provider_available(8)
        await asyncio.wait_for(cleanup_started.wait(), 1)
        await asyncio.wait_for(off_written.wait(), 1)
        assert writes == [False]
        if entry == "force_off":
            assert (
                await asyncio.wait_for(asyncio.shield(task), 1)
                is ManagedTxOutcome.ACCEPTED
            )
            assert not (await managed.snapshot()).state.release_required
        else:
            assert not task.done() and retired == []
    finally:
        finish_cleanup.set()
        if entry == "force_off" and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await managed.force_off()
        if (await managed.snapshot()).provider_generation is None:
            await managed.provider_available(8)
        if not task.cancelled():
            await task
        await managed.close()
    assert retired == (
        [] if entry == "force_off" else [8 if entry == "offline_shutdown" else 7]
    )


@pytest.mark.asyncio
async def test_shutdown_termination_cancels_owned_cleanup_without_waiting_for_gate() -> (
    None
):
    fence = TxAbortFence()
    started, stopped, never, termination = (asyncio.Event() for _ in range(4))

    async def cleanup() -> None:
        started.set()
        try:
            await never.wait()
        finally:
            stopped.set()

    fence.register(fence.issue(), cleanup)
    managed = ManagedTxAuthority(
        FakeLane(), FakeConfigStore(None), fence, provider_generation=None
    )
    _our_cw_is_playing(managed)
    task = asyncio.create_task(
        managed.shutdown(
            retire_provider=lambda _: asyncio.sleep(0), termination=termination
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 1)
        termination.set()
        assert (
            await asyncio.wait_for(asyncio.shield(task), 1) is ShutdownResult.TERMINATED
        )
        assert stopped.is_set() and not never.is_set()
        assert (await managed.snapshot()).state.release_required
    finally:
        termination.set()
        never.set()
        await asyncio.wait_for(task, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_isolation", [False, True])
async def test_late_physical_on_retains_debt_until_a_fresh_off(
    with_isolation: bool,
) -> None:
    clock, wakeup = FakeClock(), FakeWakeup()
    started, allow_late_on, late_on, off_written = (asyncio.Event() for _ in range(4))
    writes: list[tuple[str, EffectToken]] = []

    class Actuator:
        async def actuate(self, token, operation, *, is_current=None):
            if operation is ActuationOperation.TRANSMIT_ON:
                started.set()
                try:
                    await allow_late_on.wait()
                except asyncio.CancelledError:
                    await allow_late_on.wait()
                writes.append(("ON", token))
                late_on.set()
            elif operation is ActuationOperation.FORCE_RECEIVE:
                writes.append(("OFF", token))
                off_written.set()
            return ActuationResult.ACCEPTED

    async def isolate(generation: int) -> None:
        await late_on.wait()

    lane = ManagedTxEffectLane(
        Actuator(), clock=clock, poison_generation=isolate if with_isolation else None
    )
    managed = ManagedTxAuthority(
        lane,
        FakeConfigStore(None),
        TxAbortFence(),
        provider_generation=7,
        clock=clock,
        wakeup=wakeup,
        retry_delay_seconds=2,
    )
    await managed._stop_scheduler(managed._scheduler_task)
    on = asyncio.create_task(managed.transmit_on())
    off = None
    try:
        await asyncio.wait_for(started.wait(), 1)
        off = asyncio.create_task(managed.force_off())
        await asyncio.wait_for(on, 1)
        await asyncio.wait_for(off_written.wait(), 0.2)
        assert managed._state.release_required
        allow_late_on.set()
        await asyncio.wait_for(late_on.wait(), 1)
        await asyncio.wait_for(asyncio.gather(on, off), 1)
        state = (await managed.snapshot()).state
        assert not state.release_required
        assert state.last_actuation.result is ActuationResult.ACCEPTED
        assert [value for value, _ in writes] == ["OFF", "ON", "OFF"]
        assert managed._retry_due is None
    finally:
        allow_late_on.set()
        await asyncio.wait_for(asyncio.gather(on, *(() if off is None else (off,))), 1)
        state = (await managed.snapshot()).state
        if state.release_required or state.intent.kind is not ManagedTxIntentKind.RX:
            await asyncio.wait_for(managed.force_off(), 1)
        await asyncio.wait_for(managed.close(), 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["termination", "late_on", "late_on_isolated"])
async def test_startup_wait_failure_leaves_no_pending_tasks(
    scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = asyncio.all_tasks()
    captured: dict[str, object] = {}
    wait_for = asyncio.wait_for
    task = None

    async def fail_startup(awaitable, timeout):
        if asyncio.current_task() is task and not captured:
            frame = task.get_coro().cr_frame
            assert frame is not None
            assert awaitable.cr_code is asyncio.Event.wait.__code__
            assert awaitable.cr_frame.f_locals["self"] is frame.f_locals["started"]
            captured.update(frame.f_locals)
            awaitable.close()
            raise TimeoutError("injected startup wait failure")
        return await wait_for(awaitable, timeout)

    with monkeypatch.context() as patch:
        patch.setattr(asyncio, "wait_for", fail_startup)
        task = asyncio.create_task(
            test_shutdown_termination_cancels_owned_cleanup_without_waiting_for_gate()
            if scenario == "termination"
            else test_late_physical_on_retains_debt_until_a_fresh_off(
                scenario == "late_on_isolated"
            )
        )
        try:
            done, _ = await asyncio.wait((task,), timeout=0.2)
            assert captured, "startup fault did not reach the intended Event.wait"
            assert task in done, "startup failure stranded scenario teardown"
            with pytest.raises(TimeoutError, match="injected startup wait failure"):
                task.result()
            assert not (asyncio.all_tasks() - before), "startup failure leaked tasks"
        finally:
            for value in captured.values():
                if isinstance(value, asyncio.Event):
                    value.set()
            pending = asyncio.all_tasks() - before
            for pending_task in pending:
                pending_task.cancel()
            if pending:
                await asyncio.wait(pending, timeout=1)


@pytest.mark.asyncio
async def test_repeated_force_off_and_retry_leave_cleanup_owned_until_close() -> None:
    fence, clock = TxAbortFence(), FakeClock()
    cleanup_started, finish_cleanup = asyncio.Event(), asyncio.Event()
    calls: list[EffectToken] = []

    class Actuator:
        async def actuate(self, token, operation, *, is_current=None):
            if operation is ActuationOperation.FORCE_RECEIVE:
                calls.append(token)
                if len(calls) == 1:
                    return ActuationResult.REJECTED
            return ActuationResult.ACCEPTED

    async def cleanup() -> None:
        cleanup_started.set()
        await finish_cleanup.wait()

    fence.register(fence.issue(), cleanup)
    managed = ManagedTxAuthority(
        ManagedTxEffectLane(Actuator(), clock=clock),
        FakeConfigStore(None),
        fence,
        provider_generation=7,
        clock=clock,
    )
    await managed._stop_scheduler(managed._scheduler_task)
    try:
        await asyncio.wait_for(managed.force_off(), 1)
        await asyncio.wait_for(cleanup_started.wait(), 1)
        assert managed._retry_due is not None
        clock.now = managed._retry_due
        await managed._process_due()
        assert not (await managed.snapshot()).state.release_required
        await managed.force_off()
        assert len(set(calls)) == 3 and fence.epoch == 2
        closing = asyncio.create_task(managed.close())
        await asyncio.sleep(0)
        assert not closing.done()
    finally:
        finish_cleanup.set()
        await managed.close()
    await closing


@pytest.mark.asyncio
async def test_ptt_up_does_not_cancel_unrelated_registered_work() -> None:
    fence = TxAbortFence()
    token = fence.issue()
    cancelled: list[bool] = []
    fence.register(token, lambda: cancelled.append(True))
    managed = ManagedTxAuthority(
        FakeLane(), FakeConfigStore(None), fence, provider_generation=7
    )
    await managed.ptt_down("owner")
    assert await managed.ptt_up("other") is ManagedTxOutcome.REJECTED
    assert await managed.ptt_up("owner") is ManagedTxOutcome.ACCEPTED
    assert fence.is_current(token) and cancelled == []
    await managed.close()


@pytest.mark.asyncio
async def test_cancelled_close_can_be_rejoined_until_cleanup_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fence = TxAbortFence()
    finish_cleanup, closing = asyncio.Event(), asyncio.Event()
    fence.register(fence.issue(), finish_cleanup.wait)
    managed = ManagedTxAuthority(
        FakeLane(), FakeConfigStore(None), fence, provider_generation=7
    )
    await managed.force_off()
    finish = managed._finish_abort_cleanup

    async def tracked_finish() -> None:
        closing.set()
        await finish()

    monkeypatch.setattr(managed, "_finish_abort_cleanup", tracked_finish)
    first = asyncio.create_task(managed.close())
    second = None
    try:
        await asyncio.wait_for(closing.wait(), 1)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        with pytest.raises(RuntimeError, match="closed"):
            await managed.ptt_down("owner")
        second = asyncio.create_task(managed.close())
        await asyncio.sleep(0)
        assert not second.done()
    finally:
        finish_cleanup.set()
        await asyncio.gather(first, return_exceptions=True)
        if second is not None:
            await second
    assert managed._closed and not managed._closing


@pytest.mark.parametrize(
    "release", ["ptt_up", "offline_ptt_up", "force_off", "replace"]
)
async def test_effect_currency_tracks_pending_owner_release(release: str) -> None:
    managed, _, _, _, fence, lane = authority(seconds=None)
    await managed._stop_scheduler(managed._scheduler_task)
    allow_on, allow_off = lane.block_next(), asyncio.Event()
    on = asyncio.create_task(managed.ptt_down("owner"))
    releasing = None
    try:
        old = await asyncio.wait_for(lane.started.get(), 1)
        guard = lane.guards[0]
        assert callable(guard), "authority did not supply per-attempt currency"
        assert guard()
        epoch = fence.epoch
        assert await managed.ptt_up("other") is ManagedTxOutcome.REJECTED
        assert guard() and fence.epoch == epoch
        if release == "offline_ptt_up":
            managed._provider_generation = None
            assert await managed.ptt_up("owner") is ManagedTxOutcome.ACCEPTED
            assert managed._state.pending_effect is None
        else:
            lane.gates.append(allow_off)

            async def replace_provider() -> None:
                await managed.provider_unavailable()
                await managed.provider_available(8)

            releasing = asyncio.create_task(
                replace_provider()
                if release == "replace"
                else managed.force_off()
                if release == "force_off"
                else managed.ptt_up("owner")
            )
            current = await asyncio.wait_for(lane.started.get(), 1)
            assert current.operation is ActuationOperation.FORCE_RECEIVE
            assert callable(lane.guards[-1]) and lane.guards[-1]()
            if release == "ptt_up":
                assert old.token.effect_epoch == current.token.effect_epoch
                assert old.token.attempt_id != current.token.attempt_id
        assert not guard(), "old ON stayed writable after its pending effect changed"
        if release in {"ptt_up", "offline_ptt_up"}:
            assert fence.epoch == epoch
    finally:
        allow_on.set()
        allow_off.set()
        await asyncio.wait_for(
            asyncio.gather(on, *(() if releasing is None else (releasing,))), 1
        )
        if managed._provider_generation is None:
            await managed.provider_available(8)
        await managed.force_off()
        await managed.close()


async def test_abort_currency_ends_when_current_force_receive_settles() -> None:
    managed, _, _, _, _, lane = authority(seconds=None)
    try:
        await managed.force_off()
        assert lane.aborts == [(lane.effects[-1].token, AbortOperation.STOP_CW)]
        assert len(lane.abort_guards) == 1
        assert managed._state.current_abort_token is not None
        assert managed._state.pending_effect is None
        for guard in lane.abort_guards:
            assert callable(guard), "abort attempt has no runtime currency"
            assert not guard(), "diagnostic abort token outlived release-write currency"
    finally:
        await managed.close()


async def test_shutdown_currency_observes_termination_synchronously() -> None:
    managed, _, _, _, _, lane = authority(seconds=None)
    _our_cw_is_playing(managed)
    allow_off, termination = lane.block_next(), asyncio.Event()
    task = asyncio.create_task(
        managed.shutdown(
            retire_provider=lambda _: asyncio.sleep(0), termination=termination
        )
    )
    try:
        current = await asyncio.wait_for(lane.started.get(), 1)
        assert current.operation is ActuationOperation.FORCE_RECEIVE
        guard = lane.guards[-1]
        assert callable(guard), "shutdown OFF has no runtime currency"
        assert managed._shutting_down and guard()
        termination.set()
        assert not guard(), "termination must fence writes without another loop turn"
    finally:
        termination.set()
        allow_off.set()
        await asyncio.wait_for(task, 1)


async def test_change_subscription_signals_only_real_state_mutations() -> None:
    managed, _, _, _, _, _ = authority()
    changes: list[None] = []
    unsubscribe = managed.subscribe_changes(lambda: changes.append(None))
    try:
        assert await managed.ptt_down("owner-a") is ManagedTxOutcome.ACCEPTED
        # Two real mutations: RX -> PTT admission, then the settled effect
        # clearing ``pending_effect``.
        assert len(changes) == 2, changes
        changes.clear()
        assert await managed.ptt_down("owner-a") is ManagedTxOutcome.ACCEPTED
        assert await managed.ptt_up("owner-b") is ManagedTxOutcome.REJECTED
        assert changes == [], "no-op outcomes must not signal subscribers"
        changes.clear()
        assert await managed.force_off() is ManagedTxOutcome.ACCEPTED
        # ForceOff admission (debt) then accepted settle clearing the debt.
        assert len(changes) == 2, changes
    finally:
        unsubscribe()
        await managed.close()


async def test_tot_expiry_notifies_subscribers_through_the_real_scheduler() -> None:
    managed, clock, wakeup, _, _, lane = authority(seconds=10)
    changes: list[None] = []
    managed.subscribe_changes(lambda: changes.append(None))
    try:
        await managed.ptt_down("owner")
        changes.clear()
        revision = wakeup.revision
        clock.now = 110
        wakeup.wake()
        await wakeup.wait_after(revision + 1)
        assert lane.effects[-1].operation is ActuationOperation.FORCE_RECEIVE
        projected = await managed.snapshot()
        assert projected.state.intent.kind is ManagedTxIntentKind.RX
        # TOT ForceOff admission, the settled release clearing the debt, plus
        # the TOT reason stamp (MOR-4978).
        assert len(changes) == 3, changes
    finally:
        await managed.close()


async def test_provider_config_and_unreduced_mutations_signal_subscribers() -> None:
    managed, _, _, _, _, _ = authority(generation=7)
    changes: list[None] = []
    unsubscribe = managed.subscribe_changes(lambda: changes.append(None))
    try:
        await managed.start_provider_unavailable()
        # Provider flip alone is a real mutation from clean RX state.
        assert len(changes) == 1, changes
        changes.clear()
        await managed.provider_available(8)
        assert len(changes) == 1, changes
        changes.clear()
        assert (await managed.set_tot_seconds(30)).timeout_seconds == 30
        assert len(changes) == 1, changes
        changes.clear()
        # MOR-6828: an unkey with nothing keyed is an accepted no-op.
        assert await managed.ptt_up("nobody") is ManagedTxOutcome.ACCEPTED
        assert changes == []

        # The no-generation ptt_up replacement mutates outside _reduce_locked.
        assert await managed.ptt_down("owner-a") is ManagedTxOutcome.ACCEPTED
        changes.clear()
        async with managed._lock:
            managed._provider_generation = None
        assert await managed.ptt_up("owner-a") is ManagedTxOutcome.ACCEPTED
        assert len(changes) == 1, changes
    finally:
        unsubscribe()
        if managed._provider_generation is None:
            await managed.provider_available(9)
        await managed.force_off()
        await managed.close()


@pytest.mark.parametrize("generation", [7, None], ids=("provider", "no-provider"))
async def test_ptt_up_with_nothing_keyed_is_an_accepted_no_op(
    generation: int | None,
) -> None:
    """MOR-6828: an unkey with nothing keyed is taken, and writes nothing.

    With or without a provider the state, the lane and the subscribers are
    left as they were: there is no release to run and nothing to signal.
    """
    managed, _, _, _, fence, lane = authority(generation=generation)
    changes: list[None] = []
    unsubscribe = managed.subscribe_changes(lambda: changes.append(None))
    try:
        before = await managed.snapshot()
        assert await managed.ptt_up("nobody") is ManagedTxOutcome.ACCEPTED
        assert await managed.snapshot() == before
        assert lane.effects == []
        assert lane.guards == [] and fence.calls == 0
        assert changes == [], "a no-op must not signal subscribers"
    finally:
        unsubscribe()
        await managed.close()


async def test_ptt_up_leaves_an_owed_release_on_the_books() -> None:
    """MOR-6828: an unkey during an owed release is a no-op, never a takeover.

    A keyed and lost its link; the station owes A's release. B's unkey,
    with nothing of B's keyed, is taken and changes nothing: the debt and
    its retries are neither B's to run nor B's to clear.
    """
    managed, _, _, _, _, lane = authority()
    try:
        assert await managed.ptt_down("a") is ManagedTxOutcome.ACCEPTED
        await managed.provider_unavailable()
        owed = await managed.snapshot()
        assert owed.state.intent.kind is ManagedTxIntentKind.RX
        assert owed.state.release_required
        written = list(lane.effects)
        assert await managed.ptt_up("b") is ManagedTxOutcome.ACCEPTED
        assert await managed.snapshot() == owed
        assert lane.effects == written
    finally:
        await managed.provider_available(8)
        await managed.close()


async def test_holders_unkey_is_admitted_after_ingress_closes_for_shutdown() -> None:
    """MOR-6828: closing the ingress stops new keying, never a held release."""
    managed, _, _, _, _, lane = authority()
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        managed.close_ingress_for_shutdown()
        release = await managed.submit_ptt(False, "owner")
        assert release.outcome is ManagedTxOutcome.ACCEPTED
        await release.wait_settlement()
        state = (await managed.snapshot()).state
        assert state.intent.kind is ManagedTxIntentKind.RX
        assert not state.release_required and state.pending_effect is None
        assert [effect.operation for effect in lane.effects] == [
            ActuationOperation.PTT_ON,
            ActuationOperation.FORCE_RECEIVE,
        ]
        # Keying stays closed, and the refusal writes nothing.
        with pytest.raises(RuntimeError, match="shutting down"):
            await managed.ptt_down("owner")
        assert lane.effects[-1].operation is ActuationOperation.FORCE_RECEIVE
    finally:
        await managed.close()


async def test_an_idle_unkey_after_ingress_closes_is_still_a_no_op() -> None:
    """MOR-6828: closed ingress adds no release to an unkey of nothing."""
    managed, _, _, _, _, lane = authority()
    try:
        managed.close_ingress_for_shutdown()
        assert await managed.ptt_up("nobody") is ManagedTxOutcome.ACCEPTED
        assert lane.effects == []
        with pytest.raises(RuntimeError, match="shutting down"):
            await managed.ptt_down("nobody")
        assert lane.effects == []
    finally:
        await managed.close()


async def test_change_subscription_is_lifecycle_safe() -> None:
    managed, _, _, _, _, _ = authority()
    changes: list[None] = []

    def broken() -> None:
        changes.append(None)
        raise RuntimeError("subscriber bug")

    unsubscribe = managed.subscribe_changes(broken)
    try:
        assert await managed.ptt_down("owner-a") is ManagedTxOutcome.ACCEPTED
        assert len(changes) == 2, changes
        projected = await managed.snapshot()
        assert projected.state.intent.kind is ManagedTxIntentKind.PTT
    finally:
        unsubscribe()
    changes.clear()
    assert await managed.ptt_up("owner-a") is ManagedTxOutcome.ACCEPTED
    assert changes == [], "unsubscribed listeners must not be invoked"
    await managed.close()


_AUTHORITY_LOGGER = "rigplane.runtime.managed_tx_authority"


def _authority_log(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str]]:
    return [
        (record.levelname, record.getMessage())
        for record in caplog.records
        if record.name == _AUTHORITY_LOGGER
    ]


@pytest.mark.asyncio
async def test_uncertain_release_is_retried_until_accepted_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    managed, clock, _, _, _, lane = authority(seconds=None)
    await managed._stop_scheduler(managed._scheduler_task)
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        lane.results.extend((ActuationResult.UNCERTAIN, ActuationResult.ACCEPTED))
        with caplog.at_level(logging.INFO, logger=_AUTHORITY_LOGGER):
            assert await managed.ptt_up("owner") is ManagedTxOutcome.ACCEPTED
            assert (await managed.snapshot()).state.release_required
            assert managed._retry_due is not None
            clock.now = managed._retry_due
            await managed._process_due()

        first, second = (
            effect.token.attempt_id
            for effect in lane.effects
            if effect.operation is ActuationOperation.FORCE_RECEIVE
        )
        assert not (await managed.snapshot()).state.release_required
        assert _authority_log(caplog) == [
            ("INFO", f"managed TX release attempt {first}: force_receive uncertain"),
            (
                "WARNING",
                f"managed TX release attempt {first}: force_receive not confirmed"
                " (uncertain)",
            ),
            ("INFO", f"managed TX release attempt {second}: force_receive accepted"),
        ]
    finally:
        await managed.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [True, False], ids=["confirmed", "unconfirmed"])
async def test_shutdown_logs_whether_its_release_was_confirmed(
    caplog: pytest.LogCaptureFixture, confirmed: bool
) -> None:
    managed, _, _, _, _, lane = authority(seconds=None)
    _our_cw_is_playing(managed)
    if not confirmed:
        lane.results.append(ActuationResult.UNCERTAIN)
    termination = asyncio.Event()
    with caplog.at_level(logging.INFO, logger=_AUTHORITY_LOGGER):
        shutdown = asyncio.create_task(
            managed.shutdown(
                retire_provider=lambda _: asyncio.sleep(0), termination=termination
            )
        )
        release = await asyncio.wait_for(lane.started.get(), 1)
        if not confirmed:
            termination.set()
        result = await asyncio.wait_for(shutdown, 1)

    assert release.operation is ActuationOperation.FORCE_RECEIVE
    assert result is (
        ShutdownResult.DRAINED if confirmed else ShutdownResult.TERMINATED
    )
    assert [line for line in _authority_log(caplog) if "shutdown" in line[1]] == [
        ("INFO", "managed TX shutdown: force_receive accepted; release drained")
        if confirmed
        else (
            "WARNING",
            "managed TX shutdown: terminated before an accepted force_receive"
            " drained the release",
        )
    ]


async def test_offline_force_off_retains_debt_and_retries_after_rearm() -> None:
    managed, clock, _, _, _, lane = authority(generation=None)
    try:
        submission = await managed.submit_force_off()
        assert submission.pending_release
        assert await submission.wait_settlement() is None
        assert managed._state.release_required and not lane.effects
        lane.results.append(ActuationResult.UNCERTAIN)
        await managed.provider_available(7)
        assert managed._state.release_required
        assert managed._retry_due == clock.now + managed._retry_delay
        clock.now = managed._retry_due
        await managed._process_due()
        assert not managed._state.release_required and len(lane.effects) == 2
    finally:
        await managed.close()


async def test_running_and_completed_unkeys_retire_on_new_key_on(monkeypatch) -> None:
    managed, _, _, _, _, _ = authority()
    entered, release, wire = asyncio.Event(), asyncio.Event(), []
    transport = IcomTransport()
    monkeypatch.setattr(transport, "_raw_send", wire.append)

    class Actuator:
        async def actuate(self, token, operation, *, is_current):
            if isinstance(operation, ActuationOperation):
                off = operation is ActuationOperation.FORCE_RECEIVE
                if off and not entered.is_set():
                    entered.set()
                    await release.wait()
                await transport.send_tracked(
                    bytes(16) + operation.value.encode(), is_current=is_current
                )
            return ActuationResult.ACCEPTED

    managed._lane = ManagedTxEffectLane(Actuator(), clock=managed._clock)
    first = asyncio.create_task(managed.force_off())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await managed.force_off()
        assert not managed._state.release_required
        seq, frame = next(iter(transport.tx_buffer.items()))
        transport._retransmit(seq)
        assert wire == [frame, frame]
        await managed.transmit_on()
        transport._retransmit(seq)
        assert wire[-1] != frame and wire[-1][4:6] == b"\x00\x00"
        release.set()
        await asyncio.wait_for(first, 1)
        assert wire.count(frame) == 2 and len(wire) == 4
        assert managed._state.intent.kind is ManagedTxIntentKind.TRANSMIT
    finally:
        release.set()
        await first
        await managed.force_off()
        await managed.close()
