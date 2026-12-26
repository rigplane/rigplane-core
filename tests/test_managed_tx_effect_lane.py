import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

import pytest

from rigplane.runtime.managed_tx_effect_lane import (
    ManagedTxActuator,
    ManagedTxEffectLane,
)
from rigplane.runtime.managed_tx_state import (
    AbortFailed,
    AbortOperation,
    ActuationOperation,
    ActuationResult,
    ActuationSettled,
    EffectToken,
    ForceOff,
    ManagedTxEffect,
    ManagedTxOutcome,
    ManagedTxState,
    RetryForceReceive,
    reduce_managed_tx,
)
from rigplane.testing.timing import VirtualClock

_Action = Callable[[], Awaitable[ActuationResult]]
_Operation = ActuationOperation | AbortOperation


class FakeActuator:
    def __init__(self) -> None:
        self.calls: list[tuple[EffectToken, _Operation]] = []
        self.guards: list[Callable[[], bool] | None] = []
        self.actions: dict[_Operation, ActuationResult | BaseException | _Action] = {}

    async def actuate(
        self,
        token: EffectToken,
        op: _Operation,
        *,
        is_current: Callable[[], bool] | None = None,
    ) -> ActuationResult:
        self.calls.append((token, op))
        self.guards.append(is_current)
        action = self.actions.get(op, ActuationResult.ACCEPTED)
        if isinstance(action, BaseException):
            raise action
        if callable(action):
            return await action()
        return action


def effect(
    operation: ActuationOperation = ActuationOperation.PTT_ON,
    generation: int = 7,
    epoch: int = 3,
    attempt: str = "attempt-1",
) -> ManagedTxEffect:
    return ManagedTxEffect(operation, EffectToken(generation, epoch, attempt))


async def settle(
    lane: ManagedTxEffectLane,
    requested: ManagedTxEffect,
    timeout: float = 1,
) -> ActuationSettled:
    deadline = time.monotonic() + timeout
    return await lane.settle(requested, deadline_monotonic=deadline)


def blocking_action(
    started: asyncio.Event,
    release: asyncio.Event,
    resist_cancellation: bool = False,
    cancelled: asyncio.Event | None = None,
) -> _Action:
    async def action() -> ActuationResult:
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            if not resist_cancellation:
                raise
            if cancelled is not None:
                cancelled.set()
            await release.wait()
        return ActuationResult.ACCEPTED

    return action


def poison_lane(actuator: FakeActuator, poisoned: list[int]) -> ManagedTxEffectLane:
    async def poison(generation: int) -> None:
        poisoned.append(generation)

    return ManagedTxEffectLane(actuator, poison_generation=poison)


@pytest.mark.asyncio
@pytest.mark.parametrize("result", list(ActuationResult))
async def test_preserves_explicit_normalized_result(result: ActuationResult) -> None:
    actuator = FakeActuator()
    actuator.actions[ActuationOperation.PTT_ON] = result
    lane = ManagedTxEffectLane(actuator)
    requested = effect()
    settled = await settle(lane, requested)
    assert isinstance(actuator, ManagedTxActuator)
    assert settled == ActuationSettled(
        requested.token,
        requested.operation,
        result,
        None if result is ActuationResult.ACCEPTED else result.value,
    )


@pytest.mark.asyncio
async def test_concurrent_duplicate_claim_executes_actuator_exactly_once() -> None:
    actuator = FakeActuator()
    started, release = asyncio.Event(), asyncio.Event()
    actuator.actions[ActuationOperation.PTT_ON] = blocking_action(started, release)
    lane = ManagedTxEffectLane(actuator)
    requested = effect()
    calls = [asyncio.create_task(settle(lane, requested)) for _ in range(3)]
    await asyncio.wait_for(started.wait(), 0.2)
    assert actuator.calls == [(requested.token, requested.operation)]
    release.set()
    results = await asyncio.gather(*calls)
    assert isinstance(results[0], ActuationSettled)
    assert results[1:] == [None, None]


@pytest.mark.asyncio
async def test_fixed_primary_slots_bound_replay_and_conflicts() -> None:
    actuator = FakeActuator()
    lane = ManagedTxEffectLane(actuator)
    on = effect(attempt="on")
    force = effect(ActuationOperation.FORCE_RECEIVE, attempt="off")
    assert (await settle(lane, on)).result is ActuationResult.ACCEPTED
    assert (await settle(lane, force)).result is ActuationResult.ACCEPTED
    for attempt in range(1_000):
        retry = effect(ActuationOperation.FORCE_RECEIVE, attempt=str(attempt))
        assert await settle(lane, retry) is None
    assert (
        await settle(lane, effect(ActuationOperation.TRANSMIT_ON, attempt="on")) is None
    )
    assert len(lane._slots) == 2 and not lane._claims
    newer = effect(generation=8, epoch=4, attempt="newer")
    assert (await settle(lane, newer)).result is ActuationResult.ACCEPTED
    assert await settle(lane, effect(attempt="late-old")) is None
    assert [token for token, _ in actuator.calls] == [
        on.token,
        force.token,
        newer.token,
    ]


@pytest.mark.asyncio
async def test_expired_before_entry_is_rejected_without_provider_call() -> None:
    actuator = FakeActuator()
    lane = ManagedTxEffectLane(actuator, clock=lambda: 20.0)
    settled = await lane.settle(effect(), deadline_monotonic=20.0)
    assert settled.result is ActuationResult.REJECTED
    assert settled.error == "deadline expired before dispatch"
    assert actuator.calls == []


@pytest.mark.asyncio
async def test_started_timeout_is_uncertain_and_poisons_generation_once() -> None:
    actuator = FakeActuator()
    started, release, ignored_cancel = asyncio.Event(), asyncio.Event(), asyncio.Event()
    poisoned: list[int] = []
    actuator.actions[ActuationOperation.PTT_ON] = blocking_action(
        started, release, resist_cancellation=True, cancelled=ignored_cancel
    )
    lane = poison_lane(actuator, poisoned)
    settled = await settle(lane, effect(), 0.01)
    assert started.is_set() and settled.result is ActuationResult.UNCERTAIN
    assert settled.error == "attempt deadline expired"
    await asyncio.wait_for(ignored_cancel.wait(), 0.2)
    await asyncio.sleep(0)
    assert poisoned == [7]
    assert not lane._claims
    release.set()


@pytest.mark.asyncio
async def test_release_that_expires_in_a_stalled_transport_is_logged(
    caplog: pytest.LogCaptureFixture,
    virtual_clock: VirtualClock,
) -> None:
    """MOR-5576: a release that may never have been sent is not silent."""
    actuator = FakeActuator()
    actuator.actions[ActuationOperation.FORCE_RECEIVE] = blocking_action(
        asyncio.Event(), asyncio.Event()
    )
    lane = ManagedTxEffectLane(actuator, clock=virtual_clock)
    with caplog.at_level(logging.INFO, "rigplane.runtime.managed_tx_effect_lane"):
        pending = asyncio.create_task(
            lane.settle(
                effect(ActuationOperation.FORCE_RECEIVE),
                deadline_monotonic=virtual_clock() + 3.0,
            )
        )
        await virtual_clock.elapse(3.0)
        settled = await pending
    assert settled is not None and settled.error == "attempt deadline expired"
    [record] = [r for r in caplog.records if "may not have reached" in r.message]
    assert record.levelno == logging.INFO
    assert "attempt-1: transport FakeActuator stalled for 3.0 s" in record.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        ConnectionError("provider disconnected"),
        ConnectionError("attempt deadline expired"),
        asyncio.CancelledError(),
        ActuationResult.UNCERTAIN,
    ],
)
async def test_provider_failure_is_uncertain(
    failure: BaseException | ActuationResult,
) -> None:
    actuator = FakeActuator()
    poisoned: list[int] = []
    actuator.actions[ActuationOperation.PTT_ON] = failure
    lane = poison_lane(actuator, poisoned)
    settled = await settle(lane, effect())
    await asyncio.sleep(0)
    assert settled.result is ActuationResult.UNCERTAIN
    assert poisoned == []


@pytest.mark.asyncio
async def test_force_receive_cancels_and_joins_inflight_on_without_poison() -> None:
    actuator = FakeActuator()
    started, release, cancelled = (asyncio.Event() for _ in range(3))
    poisoned: list[int] = []

    actuator.actions[ActuationOperation.PTT_ON] = blocking_action(
        started, release, resist_cancellation=True, cancelled=cancelled
    )
    lane = poison_lane(actuator, poisoned)
    on_task = asyncio.create_task(settle(lane, effect()))
    await asyncio.wait_for(started.wait(), 0.2)
    stale = effect(ActuationOperation.PTT_ON, generation=6, attempt="stale")
    assert await settle(lane, stale) is None
    assert not on_task.done()
    force = effect(ActuationOperation.FORCE_RECEIVE, epoch=4, attempt="off")
    forced_task = asyncio.create_task(settle(lane, force))
    displaced = await asyncio.wait_for(on_task, 0.2)
    await asyncio.wait_for(cancelled.wait(), 0.2)
    assert not forced_task.done()
    async with asyncio.timeout(0.2):
        while len(actuator.calls) < 2:
            await asyncio.sleep(0)
    assert actuator.calls[-1] == (force.token, ActuationOperation.FORCE_RECEIVE)
    release.set()
    forced = await asyncio.wait_for(forced_task, 0.2)
    assert forced.result is ActuationResult.ACCEPTED
    assert displaced.result is ActuationResult.UNCERTAIN
    assert displaced.error == "superseded after dispatch"
    assert actuator.calls[-2:] == [(force.token, force.operation)] * 2
    await asyncio.sleep(0)
    assert poisoned == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation", [ActuationOperation.PTT_ON, ActuationOperation.TRANSMIT_ON]
)
async def test_force_receive_does_not_repeat_for_drained_provider(
    virtual_clock: VirtualClock,
    operation: ActuationOperation,
) -> None:
    actuator = FakeActuator()
    started, release = asyncio.Event(), asyncio.Event()
    actuator.actions[operation] = blocking_action(started, release)
    lane = ManagedTxEffectLane(actuator, clock=virtual_clock)
    on = effect(operation)
    force = effect(ActuationOperation.FORCE_RECEIVE, epoch=4, attempt="off")
    # Deadlines come from the virtual clock, not the shared ``settle`` helper:
    # the helper reads the real clock, which the realtime guard refuses in a
    # test outside the shrink-only baseline. Same 1 s bound, virtual time.
    deadline = virtual_clock() + 1
    on_task = asyncio.create_task(lane.settle(on, deadline_monotonic=deadline))
    forced_task = None
    try:
        await virtual_clock.elapse(0)
        assert started.is_set()
        provider = lane._claims[(on.token, on.operation)].provider
        assert provider is not None
        forced_task = asyncio.create_task(
            lane.settle(force, deadline_monotonic=deadline)
        )
        await virtual_clock.elapse(0)
        assert provider.cancelled()
        forced = await forced_task
        assert forced.result is ActuationResult.ACCEPTED
        assert (await on_task).result is ActuationResult.UNCERTAIN
        assert actuator.calls == [(on.token, operation), (force.token, force.operation)]
    finally:
        release.set()
        tasks = [on_task] if forced_task is None else [on_task, forced_task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if lane._isolation is not None:
            await lane._isolation[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["success", "failure", "already_isolated", "deadline", "cancel"]
)
async def test_force_receive_awaits_isolation_and_maps_failure(mode: str) -> None:
    actuator = FakeActuator()
    on_started, on_release = asyncio.Event(), asyncio.Event()
    isolation_started, isolated = asyncio.Event(), asyncio.Event()
    off_started = asyncio.Event()

    async def isolate(_: int) -> None:
        isolation_started.set()
        if mode == "failure":
            raise RuntimeError("isolation failed")
        if mode == "cancel":
            raise asyncio.CancelledError
        await isolated.wait()

    async def force_receive() -> ActuationResult:
        off_started.set()
        return ActuationResult.ACCEPTED

    actuator.actions[ActuationOperation.PTT_ON] = blocking_action(
        on_started, on_release, resist_cancellation=True
    )
    actuator.actions[ActuationOperation.FORCE_RECEIVE] = force_receive
    lane = ManagedTxEffectLane(actuator, poison_generation=isolate)
    on = asyncio.create_task(settle(lane, effect(attempt="on"), 0.01))
    force = None
    try:
        await asyncio.wait_for(on_started.wait(), 0.2)
        assert (await on).result is ActuationResult.UNCERTAIN
        await asyncio.wait_for(isolation_started.wait(), 0.2)
        if mode == "already_isolated":
            on_release.set()
            isolated.set()
            assert lane._isolation is not None
            await asyncio.wait_for(asyncio.shield(lane._isolation[1]), 0.2)
        force = asyncio.create_task(
            settle(
                lane,
                effect(ActuationOperation.FORCE_RECEIVE, attempt="off"),
                0.01 if mode == "deadline" else 1,
            )
        )
        await asyncio.wait_for(isolation_started.wait(), 0.2)
        if mode == "success":
            await asyncio.wait_for(off_started.wait(), 0.2)
            assert not force.done()
            on_release.set()
            isolated.set()
        forced = await asyncio.wait_for(force, 0.2)
        assert forced.result is (
            ActuationResult.ACCEPTED
            if mode in ("success", "already_isolated")
            else ActuationResult.UNCERTAIN
        )
        errors = {
            "failure": "isolation failed",
            "deadline": "isolation deadline expired",
            "cancel": "CancelledError",
        }
        assert forced.error == errors.get(mode)
        if mode == "deadline":
            assert lane._isolation is not None and not lane._isolation[1].cancelled()
        isolated.set()
        if mode in ("success", "already_isolated"):
            retry = effect(ActuationOperation.FORCE_RECEIVE, epoch=4, attempt="retry")
            assert (await settle(lane, retry)).result is ActuationResult.ACCEPTED
    finally:
        isolated.set()
        on_release.set()
        await asyncio.wait_for(
            asyncio.gather(on, *(() if force is None else (force,))), 1
        )


@pytest.mark.asyncio
async def test_force_receive_rejects_queued_on_without_dispatch_or_poison() -> None:
    actuator = FakeActuator()
    poisoned: list[int] = []
    lane = poison_lane(actuator, poisoned)
    await lane._on_lane.acquire()
    queued_effect = effect(attempt="queued")
    queued = asyncio.create_task(settle(lane, queued_effect))
    await asyncio.sleep(0)
    force = effect(ActuationOperation.FORCE_RECEIVE, attempt="off")
    await settle(lane, force)
    queued_result = await queued
    assert queued_result.result is ActuationResult.REJECTED
    assert queued_result.error == "superseded before dispatch"
    assert queued_effect.token not in [token for token, _ in actuator.calls]
    await asyncio.sleep(0)
    assert poisoned == []
    lane._on_lane.release()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result,error",
    [
        (ActuationResult.ACCEPTED, None),
        (ActuationResult.REJECTED, "rejected"),
        (ActuationResult.UNCERTAIN, "uncertain"),
    ],
)
async def test_abort_binding(result: ActuationResult, error: str | None) -> None:
    actuator = FakeActuator()
    actuator.actions[AbortOperation.STOP_CW] = result
    lane = ManagedTxEffectLane(actuator)
    token = EffectToken(9, 5, "force")
    failed = await lane.settle_abort(
        token,
        AbortOperation.STOP_CW,
        deadline_monotonic=time.monotonic() + 1,
    )
    assert failed == (
        None if error is None else AbortFailed(token, AbortOperation.STOP_CW, error)
    )


@pytest.mark.asyncio
async def test_force_receive_and_both_aborts_have_independent_slots() -> None:
    actuator = FakeActuator()
    actuator.actions.update(
        {
            AbortOperation.STOP_CW: ActuationResult.REJECTED,
            AbortOperation.STOP_TUNE: ActuationResult.UNCERTAIN,
        }
    )
    lane = ManagedTxEffectLane(actuator)
    token = EffectToken(9, 5, "force")
    primary, cw, tune = await asyncio.gather(
        lane.settle(
            ManagedTxEffect(ActuationOperation.FORCE_RECEIVE, token),
            deadline_monotonic=time.monotonic() + 1,
        ),
        lane.settle_abort(
            token, AbortOperation.STOP_CW, deadline_monotonic=time.monotonic() + 1
        ),
        lane.settle_abort(
            token, AbortOperation.STOP_TUNE, deadline_monotonic=time.monotonic() + 1
        ),
    )
    assert primary.result is ActuationResult.ACCEPTED
    assert (cw, tune) == (
        AbortFailed(token, AbortOperation.STOP_CW, "rejected"),
        AbortFailed(token, AbortOperation.STOP_TUNE, "uncertain"),
    )
    assert len(actuator.calls) == len(lane._slots) == 3


@pytest.mark.asyncio
async def test_stale_lane_settlement_cannot_clear_current_release_debt() -> None:
    lane = ManagedTxEffectLane(FakeActuator())
    transition = reduce_managed_tx(ManagedTxState(), ForceOff(8, "current"))
    current = transition.state.pending_effect
    assert current is not None
    stale = effect(current.operation, 8, current.token.effect_epoch - 1, "stale")
    stale_settlement = await settle(lane, stale)
    reduced = reduce_managed_tx(transition.state, stale_settlement)
    assert reduced.outcome is ManagedTxOutcome.STALE
    assert reduced.state.release_required


@pytest.mark.asyncio
async def test_ten_thousand_authority_epochs_keep_lane_bounded() -> None:
    actuator = FakeActuator()
    actuator.actions[ActuationOperation.FORCE_RECEIVE] = ActuationResult.REJECTED
    lane = ManagedTxEffectLane(actuator)
    state = reduce_managed_tx(ManagedTxState(), ForceOff(8, "initial")).state
    for attempt in range(10_000):
        assert state.pending_effect is not None
        settled = await settle(lane, state.pending_effect)
        state = reduce_managed_tx(state, settled).state
        transition = reduce_managed_tx(state, RetryForceReceive(8, str(attempt)))
        assert transition.outcome is ManagedTxOutcome.ACCEPTED
        state = transition.state
        assert len(lane._slots) == 1 and not lane._claims


@pytest.mark.asyncio
@pytest.mark.parametrize("result", list(ActuationResult))
async def test_retry_epoch_prevents_stale_release_clear(
    result: ActuationResult,
) -> None:
    actuator = FakeActuator()
    actuator.actions[ActuationOperation.FORCE_RECEIVE] = result
    lane = ManagedTxEffectLane(actuator)
    forced = reduce_managed_tx(ManagedTxState(), ForceOff(8, "force"))
    assert forced.state.pending_effect is not None
    settled = await settle(lane, forced.state.pending_effect)
    state = reduce_managed_tx(forced.state, settled).state
    retry = reduce_managed_tx(state, RetryForceReceive(8, "retry"))
    if result is ActuationResult.ACCEPTED:
        assert retry.outcome is ManagedTxOutcome.REJECTED
        assert not state.release_required
    else:
        stale = reduce_managed_tx(retry.state, settled)
        assert retry.outcome is ManagedTxOutcome.ACCEPTED
        assert stale.outcome is ManagedTxOutcome.STALE
        assert stale.state.release_required


@pytest.mark.parametrize("edge", ["caller", "cancel", "deadline"])
async def test_live_claim_currency_blocks_resistant_write(edge: str) -> None:
    actuator = FakeActuator()
    started, release, cancelled, finish_isolation = (asyncio.Event() for _ in range(4))
    now, caller_current, writes = [100.0], [True], []

    async def action() -> ActuationResult:
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
        guard = actuator.guards[-1]
        assert callable(guard), "lane did not supply a live claim predicate"
        if guard():
            writes.append("ON")
        return ActuationResult.REJECTED if not writes else ActuationResult.ACCEPTED

    actuator.actions[ActuationOperation.PTT_ON] = action
    lane = ManagedTxEffectLane(
        actuator,
        clock=lambda: now[0],
        poison_generation=lambda _: finish_isolation.wait(),
    )
    kwargs = {"is_current": lambda: caller_current[0]} if edge == "caller" else {}
    task = asyncio.create_task(lane.settle(effect(), deadline_monotonic=103, **kwargs))
    task.add_done_callback(lambda _: started.set())
    try:
        await asyncio.wait_for(started.wait(), 1)
        if not actuator.calls:
            await task
        guard = actuator.guards[0]
        assert callable(guard), "lane did not supply a live claim predicate"
        assert guard()
        if edge == "caller":
            caller_current[0] = False
        elif edge == "deadline":
            now[0] = 103
        else:
            task.cancel()
            await asyncio.wait_for(task, 1)
            await asyncio.wait_for(cancelled.wait(), 1)
        assert not guard(), f"{edge} left the old pre-write callback current"
        release.set()
        finish_isolation.set()
        await asyncio.wait_for(task, 1)
        assert writes == []
    finally:
        release.set()
        finish_isolation.set()
        if not task.done():
            task.cancel()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
        if lane._isolation is not None:
            await asyncio.wait_for(lane._isolation[1], 1)


async def test_timed_out_claim_has_no_currency_during_isolation() -> None:
    actuator = FakeActuator()
    isolating, release = asyncio.Event(), asyncio.Event()
    claims = []

    async def uncertain() -> ActuationResult:
        claims.extend(lane._claims.values())
        await release.wait()
        return ActuationResult.ACCEPTED

    async def isolate(_: int) -> None:
        isolating.set()
        await release.wait()

    actuator.actions[ActuationOperation.PTT_ON] = uncertain
    lane = ManagedTxEffectLane(actuator, poison_generation=isolate)
    task = asyncio.create_task(settle(lane, effect(), 0.01))
    try:
        await asyncio.wait_for(isolating.wait(), 1)
        assert len(claims) == 1
        assert not lane._claims
        guard = actuator.guards[0]
        assert callable(guard), "lane did not supply a live claim predicate"
        assert not guard(), "unfinished result does not prove claim ownership"
    finally:
        release.set()
        await asyncio.wait_for(task, 1)


async def test_new_epoch_does_not_cancel_or_stale_running_unkey() -> None:
    actuator = FakeActuator()
    started, release, cancelled = (asyncio.Event() for _ in range(3))
    actuator.actions[ActuationOperation.FORCE_RECEIVE] = blocking_action(
        started, release, resist_cancellation=True, cancelled=cancelled
    )
    lane = ManagedTxEffectLane(actuator)
    first = asyncio.create_task(settle(lane, effect(ActuationOperation.FORCE_RECEIVE)))
    await asyncio.wait_for(started.wait(), 1)
    guard = actuator.guards[0]
    second = asyncio.create_task(
        settle(lane, effect(ActuationOperation.FORCE_RECEIVE, epoch=4, attempt="next"))
    )
    async with asyncio.timeout(1):
        while len(actuator.calls) < 2:
            await asyncio.sleep(0)
    assert not cancelled.is_set() and guard is not None and guard()
    release.set()
    results = await asyncio.gather(first, second)
    assert all(item.result is ActuationResult.ACCEPTED for item in results)
    late = effect(ActuationOperation.FORCE_RECEIVE, epoch=2, attempt="late")
    assert (await settle(lane, late)).result is ActuationResult.ACCEPTED
    await settle(lane, effect(epoch=5, attempt="new-on"))
    assert not guard() and not actuator.guards[-2]()
    assert await settle(lane, late) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "release_result",
    [ActuationResult.ACCEPTED, ActuationResult.REJECTED, ActuationResult.UNCERTAIN],
    ids=["accepted", "rejected", "uncertain"],
)
async def test_older_release_is_never_dropped_for_a_newer_key(
    virtual_clock: VirtualClock,
    release_result: ActuationResult,
) -> None:
    """MOR-5576: a newer key never drops the older pending release.

    The old OFF keeps its wire turn even after the re-key is claimed:
    nothing the newer key does makes it stale, cancelled or rejected
    before dispatch, and the key itself is never held for the release.
    Wire order (OFF before ON) is the transport queue's job; the lane
    guarantees both are dispatched. Deadlines come from the virtual
    clock, not the shared ``settle`` helper: the helper reads the real
    clock, which the realtime guard refuses in a test outside the
    shrink-only baseline.
    """
    actuator = FakeActuator()
    started, allow_release = asyncio.Event(), asyncio.Event()

    async def release_action() -> ActuationResult:
        started.set()
        await allow_release.wait()
        return release_result

    actuator.actions[ActuationOperation.FORCE_RECEIVE] = release_action
    lane = ManagedTxEffectLane(actuator, clock=virtual_clock)
    deadline = virtual_clock() + 1
    old = effect(ActuationOperation.FORCE_RECEIVE, epoch=3, attempt="old-off")
    new = effect(epoch=4, attempt="new-on")
    old_settlement = asyncio.create_task(lane.settle(old, deadline_monotonic=deadline))
    await virtual_clock.elapse(0)
    assert started.is_set()
    new_settlement = asyncio.create_task(lane.settle(new, deadline_monotonic=deadline))
    await virtual_clock.elapse(0)
    # The key is already out while the release is still unconfirmed:
    # only the wire handoff was awaited, never the settlement.
    assert [call[1] for call in actuator.calls] == [
        ActuationOperation.FORCE_RECEIVE,
        ActuationOperation.PTT_ON,
    ]
    assert not old_settlement.done()
    new_settled = await new_settlement
    assert new_settled is not None and new_settled.result is ActuationResult.ACCEPTED
    allow_release.set()
    old_settled = await old_settlement
    assert old_settled is not None and old_settled.result is release_result
    assert [call[1] for call in actuator.calls] == [
        ActuationOperation.FORCE_RECEIVE,
        ActuationOperation.PTT_ON,
    ]
    # A duplicate of the old release after the new key completed never
    # reaches the wire again.
    assert await lane.settle(old, deadline_monotonic=deadline) is None


@pytest.mark.asyncio
async def test_last_write_actuates_once_and_returns_at_bound_during_isolation(
    virtual_clock: VirtualClock,
) -> None:
    """MOR-6652: the one-shot last write actuates exactly once at its bound.

    A key is displaced by a release while its isolation never finishes; the
    one-shot write still dispatches exactly once and returns when its bound
    passes, without repeating for the pending isolation. Routing this write
    through ``settle`` instead repeats the actuation and reports the
    isolation, so this row fails on that routing.
    """
    actuator = FakeActuator()
    on_started, on_release = asyncio.Event(), asyncio.Event()
    actuator.actions[ActuationOperation.PTT_ON] = blocking_action(
        on_started, on_release, resist_cancellation=True
    )
    actuator.actions[ActuationOperation.FORCE_RECEIVE] = blocking_action(
        asyncio.Event(), asyncio.Event()
    )
    lane = ManagedTxEffectLane(actuator, clock=virtual_clock)
    on = asyncio.create_task(
        lane.settle(effect(attempt="on"), deadline_monotonic=virtual_clock() + 100)
    )
    await virtual_clock.elapse(0)
    assert on_started.is_set()
    first_off = asyncio.create_task(
        lane.settle(
            effect(ActuationOperation.FORCE_RECEIVE, epoch=4, attempt="off-1"),
            deadline_monotonic=virtual_clock() + 100,
        )
    )
    try:
        await virtual_clock.elapse_until(
            lambda: len(actuator.calls) == 2, limit=1, description="both dispatches"
        )
        assert lane._isolation is not None and not lane._isolation[1].done()
        last = effect(ActuationOperation.FORCE_RECEIVE, epoch=5, attempt="last")
        pending = asyncio.create_task(
            lane.settle_release_once(last, deadline_monotonic=virtual_clock() + 0.25)
        )
        await virtual_clock.elapse_until(
            lambda: len(actuator.calls) == 3, limit=1, description="the last write"
        )
        assert not pending.done()
        await virtual_clock.elapse(0.24)
        assert not pending.done()
        await virtual_clock.elapse(0.02)
        assert pending.done()
        settled = await pending
        assert settled.result is ActuationResult.UNCERTAIN
        assert settled.error == "attempt deadline expired"
        assert actuator.calls == [
            (effect(attempt="on").token, ActuationOperation.PTT_ON),
            (
                effect(
                    ActuationOperation.FORCE_RECEIVE, epoch=4, attempt="off-1"
                ).token,
                ActuationOperation.FORCE_RECEIVE,
            ),
            (last.token, last.operation),
        ]
    finally:
        on_release.set()
        for task in (on, first_off, pending):
            task.cancel()
        await asyncio.gather(on, first_off, pending, return_exceptions=True)
        if lane._isolation is not None:
            await lane._isolation[1]


@pytest.mark.asyncio
async def test_settle_release_once_guard_expires_at_bound(
    virtual_clock: VirtualClock,
) -> None:
    """MOR-6652: the one-shot release guard retires at its bound.

    The predicate handed to the actuator is current right after dispatch
    and stale once the 0.25 s bound has passed, so a late Icom LAN resend
    of the kept packet never reaches the wire. Without the claim's own
    ``is_current`` the guard stays true for ever and the row below fails.
    Deadlines come from the virtual clock, never the real one.
    """
    actuator = FakeActuator()
    started, release = asyncio.Event(), asyncio.Event()
    actuator.actions[ActuationOperation.FORCE_RECEIVE] = blocking_action(
        started, release
    )
    lane = ManagedTxEffectLane(actuator, clock=virtual_clock)
    last = effect(ActuationOperation.FORCE_RECEIVE, epoch=5, attempt="last-guard")
    pending = asyncio.create_task(
        lane.settle_release_once(last, deadline_monotonic=virtual_clock() + 0.25)
    )
    try:
        await virtual_clock.elapse_until(
            lambda: len(actuator.calls) == 1, limit=1, description="the last write"
        )
        assert started.is_set()
        guard = actuator.guards[-1]
        assert callable(guard), "lane did not supply a live claim predicate"
        assert guard()
        await virtual_clock.elapse(0.26)
        assert pending.done()
        assert not guard(), "release guard stayed current past its bound"
        settled = await pending
        assert settled.result is ActuationResult.UNCERTAIN
        assert settled.error == "attempt deadline expired"
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_older_release_attempt_does_not_replace_newer_record(
    virtual_clock: VirtualClock,
) -> None:
    """MOR-6652: a late re-send of an older release keeps the newest record."""
    actuator = FakeActuator()
    lane = ManagedTxEffectLane(actuator, clock=virtual_clock)
    new = effect(ActuationOperation.FORCE_RECEIVE, epoch=4, attempt="new")
    assert (
        await lane.settle(new, deadline_monotonic=virtual_clock() + 1)
    ).result is ActuationResult.ACCEPTED
    assert lane._force_receive_started == new.token
    old = effect(ActuationOperation.FORCE_RECEIVE, epoch=3, attempt="old")
    assert (
        await lane.settle(old, deadline_monotonic=virtual_clock() + 1)
    ).result is ActuationResult.ACCEPTED
    assert lane._force_receive_started == new.token
