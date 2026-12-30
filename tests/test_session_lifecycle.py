"""Unit tests for the RadioSessionLifecycle state machine (task A2).

These tests drive the state machine through a *fake mechanism* — the policy
layer (``RadioSessionLifecycle``) is decoupled from the packet mechanism
(``ControlPhaseRuntime``) via the ``SessionMechanism`` protocol, so the state
machine can be exercised deterministically without real sockets.

They prove the design's governing invariants:

* every connect-failure path RELEASES the claimed session (token-remove +
  close) — graceful-close Holes 1, 2, 5, 8;
* the cooldown path RELEASES first, THEN waits (no held session during the
  wait) — the root-cause fix (Hole 4 / Cause A);
* a ``0xFEFFFFFF`` auth-credentials failure HARD-FAILS (no resident retry,
  D3);
* state transitions + events are emitted with correct reasons / countdown
  (D1 rich feedback);
* ``__aexit__`` and ``disconnect()`` ALWAYS release;
* SIGTERM-style ``request_shutdown()`` releases before returning (Hole 3).

The fake mechanism follows the queued-response spirit of
``tests/test_radio.py:MockTransport`` — outcomes are queued and consumed
in order.
"""

from __future__ import annotations

import asyncio

import pytest

from rigplane.core.exceptions import (
    AuthenticationError,
    ConnectionError,
    DiscoveryTimeout,
    RadioSessionBusyError,
    TimeoutError,
)
from rigplane.core.transport import DISCOVERY_TIMEOUT
from rigplane.runtime import session_lifecycle
from rigplane.runtime.session_lifecycle import (
    AttemptOutcome,
    AttemptResult,
    CoreRadioSessionLifecycle,
    LifecycleErrorReason,
    LifecycleEvent,
    LifecycleState,
    RadioPresence,
)
from rigplane.testing.timing import VirtualClock

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Fake mechanism — queued per-attempt outcomes; records release calls
# ---------------------------------------------------------------------------


class FakeMechanism:
    """A queued-outcome stand-in for ``ControlPhaseRuntime`` (the mechanism).

    Each ``connect_attempt()`` pops one queued :class:`AttemptResult`.  The
    mechanism records whether a release obligation is currently outstanding
    (``claimed``) and counts ``release()`` / ``soft_reconnect_once()`` calls so
    tests can assert release-on-every-exit.
    """

    def __init__(self) -> None:
        self._outcomes: list[AttemptResult] = []
        self.connect_calls = 0
        self.release_calls = 0
        self.soft_reconnect_calls = 0
        self.forget_calls = 0
        self.probe_calls = 0
        self.scan_calls = 0
        # True between a successful/partial claim and its release.
        self.claimed = False
        # Configurable scan result and soft-reconnect behaviour.
        self._scan_result: list[RadioPresence] = []
        self._soft_reconnect_failures = 0
        # Last packet of a kept control session; None: no session is kept.
        self.last_packet_at: float | None = None
        # Records the order of mechanism operations for ordering assertions.
        self.ops: list[str] = []

    def queue_outcome(self, result: AttemptResult) -> None:
        self._outcomes.append(result)

    def queue_ok(self) -> None:
        self.queue_outcome(AttemptResult(AttemptOutcome.CONNECTED))

    def queue_not_ready(self) -> None:
        self.queue_outcome(AttemptResult(AttemptOutcome.SESSION_NOT_READY))

    def queue_busy_reject(self) -> None:
        self.queue_outcome(AttemptResult(AttemptOutcome.SESSION_BUSY_REJECT))

    def queue_auth_fail(self) -> None:
        self.queue_outcome(AttemptResult(AttemptOutcome.AUTH_CREDENTIALS))

    def queue_exception(self, exc: BaseException) -> None:
        self.queue_outcome(AttemptResult(AttemptOutcome.CONNECTED, raises=exc))

    def queue_discovery_timeout(self) -> None:
        """Pre-login discovery timeout, as production raises it.

        An unanswered control-channel discovery surfaces as a
        ``DiscoveryTimeout`` from the transport: auth never ran, so the
        attempt sent no login and claimed nothing.  The fake mirrors
        that by raising instead of returning an outcome.
        """
        self.queue_outcome(
            AttemptResult(
                AttemptOutcome.CONNECTED,
                raises=DiscoveryTimeout(
                    "Radio did not respond to discovery after 10 attempts"
                ),
            )
        )

    def set_scan_result(self, presences: list[RadioPresence]) -> None:
        self._scan_result = presences

    async def forget_kept_session(self) -> None:
        self.forget_calls += 1
        self.ops.append("forget_kept_session")

    # Two-way path check (MOR-6716): True while the radio answers requests,
    # False under one-way loss (inbound only). Tests flip it.
    kept_session_answers = True

    async def probe_kept_session(self) -> bool:
        self.probe_calls += 1
        self.ops.append("probe_kept_session")
        return self.kept_session_answers

    def set_soft_reconnect_failures(self, n: int) -> None:
        self._soft_reconnect_failures = n

    # -- mechanism protocol ------------------------------------------------

    async def connect_attempt(self) -> AttemptResult:
        self.connect_calls += 1
        self.ops.append("connect_attempt")
        if not self._outcomes:
            raise AssertionError("FakeMechanism ran out of queued outcomes")
        result = self._outcomes.pop(0)
        # A claim happens on auth success, which for the fake is any outcome
        # except a pre-auth-style AUTH_CREDENTIALS reject.  CONNECTED/
        # NOT_READY/BUSY_REJECT all imply auth succeeded → session claimed.
        # A pre-auth timeout (discovery, login-response wait) claims
        # nothing: auth never ran, so the attempt holds no session.
        is_pre_auth_timeout = isinstance(result.raises, TimeoutError)
        if (
            result.outcome is not AttemptOutcome.AUTH_CREDENTIALS
            and not is_pre_auth_timeout
        ):
            self.claimed = True
        if result.raises is not None:
            raise result.raises
        return result

    async def release(self) -> None:
        self.release_calls += 1
        self.ops.append("release")
        self.claimed = False

    def last_control_packet_at(self) -> float | None:
        return self.last_packet_at

    async def soft_reconnect_once(self) -> None:
        self.soft_reconnect_calls += 1
        self.ops.append("soft_reconnect_once")
        if self._soft_reconnect_failures > 0:
            self._soft_reconnect_failures -= 1
            raise ConnectionError("soft reconnect failed (fake)")

    async def scan(
        self, targets: list[str] | None, *, timeout: float
    ) -> list[RadioPresence]:
        self.scan_calls += 1
        self.ops.append("scan")
        return list(self._scan_result)


def make_lifecycle(
    mech: FakeMechanism | None = None,
    **kwargs: object,
) -> tuple[CoreRadioSessionLifecycle, FakeMechanism, list[LifecycleEvent]]:
    """Build a lifecycle with a fast (near-zero) cooldown for deterministic tests."""
    mech = mech or FakeMechanism()
    lc = CoreRadioSessionLifecycle(
        mechanism=mech,
        not_ready_cooldown_s=0.0,
        reject_cooldown_s=0.0,
        max_recovery_attempts=3,
        recovery_backoff_s=(0.0, 0.0, 0.0),
        **kwargs,  # type: ignore[arg-type]
    )
    events: list[LifecycleEvent] = []
    lc.add_event_listener(events.append)
    return lc, mech, events


# ---------------------------------------------------------------------------
# Initial state / observable surface
# ---------------------------------------------------------------------------


async def test_initial_state_is_disconnected() -> None:
    lc, _mech, _events = make_lifecycle()
    assert lc.state is LifecycleState.DISCONNECTED
    assert lc.status.state is LifecycleState.DISCONNECTED
    assert lc.status.last_error is LifecycleErrorReason.NONE


# ---------------------------------------------------------------------------
# T1 — clean connect → disconnect, NO cooldown; release on disconnect
# ---------------------------------------------------------------------------


async def test_clean_connect_then_disconnect_releases_no_cooldown() -> None:
    lc, mech, events = make_lifecycle()
    mech.queue_ok()

    await lc.connect()
    assert lc.state is LifecycleState.CONNECTED
    assert mech.connect_calls == 1
    # No cooldown should have been entered on a clean connect.
    assert not any(e.to_state is LifecycleState.COOLDOWN for e in events)

    await lc.disconnect()
    assert lc.state is LifecycleState.DISCONNECTED
    # Release (token-remove + close) happened on disconnect.
    assert mech.release_calls >= 1
    assert not mech.claimed
    # Transition events present.
    states = [(e.from_state, e.to_state) for e in events]
    assert (LifecycleState.DISCONNECTED, LifecycleState.CONNECTING) in states
    assert (LifecycleState.CONNECTING, LifecycleState.CONNECTED) in states
    assert any(e.to_state is LifecycleState.CLOSING for e in events)
    assert events[-1].to_state is LifecycleState.DISCONNECTED


# ---------------------------------------------------------------------------
# Hole 1 / 5 / 8 — post-auth/pre-CONNECTED exception still releases
# ---------------------------------------------------------------------------


async def test_exception_after_claim_releases_session() -> None:
    lc, mech, _events = make_lifecycle()
    boom = RuntimeError("post-auth explosion")
    mech.queue_exception(boom)

    with pytest.raises(RuntimeError, match="post-auth explosion"):
        await lc.connect()

    # The claim was registered (auth side-effect of the fake) and MUST be
    # released even though the attempt raised mid-way (Hole 1).
    assert mech.release_calls >= 1
    assert not mech.claimed
    assert lc.state is LifecycleState.DISCONNECTED


# ---------------------------------------------------------------------------
# Hole 2 — __aenter__ raises before __aexit__ still releases
# ---------------------------------------------------------------------------


async def test_aenter_failure_releases_via_context_manager() -> None:
    lc, mech, _events = make_lifecycle()
    mech.queue_exception(RuntimeError("connect blew up in aenter"))

    with pytest.raises(RuntimeError):
        async with lc:
            pytest.fail("body must not run when __aenter__ raises")  # pragma: no cover

    assert mech.release_calls >= 1
    assert not mech.claimed
    assert lc.state is LifecycleState.DISCONNECTED


async def test_aexit_always_releases_on_clean_path() -> None:
    lc, mech, _events = make_lifecycle()
    mech.queue_ok()

    async with lc as entered:
        assert entered is lc
        assert lc.state is LifecycleState.CONNECTED
    assert lc.state is LifecycleState.DISCONNECTED
    assert mech.release_calls >= 1
    assert not mech.claimed


async def test_aexit_releases_even_when_body_raises() -> None:
    lc, mech, _events = make_lifecycle()
    mech.queue_ok()

    with pytest.raises(ValueError, match="body error"):
        async with lc:
            raise ValueError("body error")
    assert lc.state is LifecycleState.DISCONNECTED
    assert mech.release_calls >= 1
    assert not mech.claimed


# ---------------------------------------------------------------------------
# Hole 4 / Cause A — cooldown RELEASES first, THEN waits, THEN retries
# ---------------------------------------------------------------------------


async def test_not_ready_releases_before_cooldown_then_connects() -> None:
    lc, mech, events = make_lifecycle()
    mech.queue_not_ready()  # first attempt: civ_port == 0
    mech.queue_ok()  # retry succeeds

    await lc.connect()
    assert lc.state is LifecycleState.CONNECTED
    assert mech.connect_calls == 2

    # The CRITICAL invariant: release happened BEFORE the cooldown wait, i.e.
    # the session was NOT held during the cooldown.  In the op log, the first
    # release must precede the second connect_attempt.
    first_release = mech.ops.index("release")
    second_connect = [i for i, op in enumerate(mech.ops) if op == "connect_attempt"][1]
    assert first_release < second_connect, mech.ops
    assert not mech.claimed or lc.state is LifecycleState.CONNECTED

    # A COOLDOWN transition was emitted with the not-ready reason + countdown.
    cooldown_events = [e for e in events if e.to_state is LifecycleState.COOLDOWN]
    assert cooldown_events
    assert cooldown_events[0].reason is LifecycleErrorReason.SESSION_NOT_READY
    assert cooldown_events[0].cooldown_remaining_s is not None


async def test_busy_reject_releases_before_cooldown_then_connects() -> None:
    lc, mech, events = make_lifecycle()
    mech.queue_busy_reject()  # first attempt: 0xFFFFFFFF
    mech.queue_ok()

    await lc.connect()
    assert lc.state is LifecycleState.CONNECTED
    assert mech.connect_calls == 2
    cooldown_events = [e for e in events if e.to_state is LifecycleState.COOLDOWN]
    assert cooldown_events
    assert cooldown_events[0].reason is LifecycleErrorReason.SESSION_BUSY_REJECT
    # release-before-wait ordering
    first_release = mech.ops.index("release")
    second_connect = [i for i, op in enumerate(mech.ops) if op == "connect_attempt"][1]
    assert first_release < second_connect, mech.ops


async def test_first_connect_busy_passes_do_not_consume_the_attempt_budget() -> None:
    """MOR-3391: first-connect busy re-logins stay out of the retry budget.

    ``CoreRadio`` constructs the lifecycle with ``max_connect_attempts=4``;
    busy passes consumed by the start-up hold must not leave a following
    not-ready with zero retries (main gave three). The busy passes retry
    under the start-up busy budget instead.
    """
    lc, mech, _events = make_lifecycle(
        max_connect_attempts=4,
        first_connect_busy_cooldown_s=0.0,
        first_connect_busy_budget_s=600.0,
    )
    for _ in range(3):
        mech.queue_busy_reject()
    mech.queue_not_ready()
    mech.queue_ok()

    await lc.connect()

    assert lc.state is LifecycleState.CONNECTED
    # 3 busy re-logins + 1 not-ready + the connecting attempt.
    assert mech.connect_calls == 5


# ---------------------------------------------------------------------------
# D3 — hard-fail on 0xFEFFFFFF (auth credentials); NO resident retry
# ---------------------------------------------------------------------------


async def test_auth_credentials_hard_fails_no_retry() -> None:
    lc, mech, events = make_lifecycle()
    mech.queue_auth_fail()
    # Even if a follow-up OK were queued, it must NOT be consumed.
    mech.queue_ok()

    with pytest.raises(AuthenticationError):
        await lc.connect()

    assert mech.connect_calls == 1  # no retry
    assert lc.state is LifecycleState.DISCONNECTED
    assert lc.status.last_error is LifecycleErrorReason.AUTH_CREDENTIALS
    # Even a pre-claim auth failure must not leave a held session.
    assert not mech.claimed
    closing = [e for e in events if e.to_state is LifecycleState.CLOSING]
    assert closing
    assert closing[-1].reason is LifecycleErrorReason.AUTH_CREDENTIALS


# ---------------------------------------------------------------------------
# disconnect() idempotency
# ---------------------------------------------------------------------------


async def test_disconnect_on_idle_is_noop() -> None:
    lc, mech, _events = make_lifecycle()
    await lc.disconnect()  # never connected
    assert lc.state is LifecycleState.DISCONNECTED
    assert mech.release_calls == 0  # nothing claimed → nothing to release


async def test_double_disconnect_is_idempotent() -> None:
    lc, mech, _events = make_lifecycle()
    mech.queue_ok()
    await lc.connect()
    await lc.disconnect()
    releases_after_first = mech.release_calls
    await lc.disconnect()
    assert lc.state is LifecycleState.DISCONNECTED
    # Second disconnect releases nothing new.
    assert mech.release_calls == releases_after_first


# ---------------------------------------------------------------------------
# T9 — concurrent / duplicate connect coalesced
# ---------------------------------------------------------------------------


async def test_concurrent_connect_coalesced_single_session() -> None:
    lc, mech, _events = make_lifecycle()

    started = asyncio.Event()

    class SlowMech(FakeMechanism):
        async def connect_attempt(self) -> AttemptResult:
            started.set()
            await asyncio.sleep(0.02)
            return await super().connect_attempt()

    slow = SlowMech()
    slow.queue_ok()
    lc2, _m, _e = make_lifecycle(mech=slow)

    t1 = asyncio.create_task(lc2.connect())
    await started.wait()
    t2 = asyncio.create_task(lc2.connect())
    await asyncio.gather(t1, t2)

    assert lc2.state is LifecycleState.CONNECTED
    # Exactly one attempt — the second connect coalesced onto the first.
    assert slow.connect_calls == 1
    await lc2.disconnect()


# ---------------------------------------------------------------------------
# disconnect() during cooldown cancels the resident runner → CLOSING + release
# ---------------------------------------------------------------------------


async def test_disconnect_during_cooldown_cancels_and_releases() -> None:
    mech = FakeMechanism()
    mech.queue_not_ready()
    # Use a long cooldown so we can interrupt it mid-wait.
    lc = CoreRadioSessionLifecycle(
        mechanism=mech,
        not_ready_cooldown_s=10.0,
        reject_cooldown_s=10.0,
    )
    events: list[LifecycleEvent] = []
    lc.add_event_listener(events.append)

    connect_task = asyncio.create_task(lc.connect())
    # Wait until we are in COOLDOWN (release already happened).
    for _ in range(200):
        if lc.state is LifecycleState.COOLDOWN:
            break
        await asyncio.sleep(0.005)
    assert lc.state is LifecycleState.COOLDOWN
    assert mech.release_calls >= 1  # released BEFORE the wait

    await lc.disconnect()
    with pytest.raises(asyncio.CancelledError):
        await connect_task
    assert lc.state is LifecycleState.DISCONNECTED
    assert not mech.claimed


# ---------------------------------------------------------------------------
# SIGTERM-style graceful shutdown (Hole 3) — releases before returning
# ---------------------------------------------------------------------------


async def test_request_shutdown_releases_session() -> None:
    lc, mech, events = make_lifecycle()
    mech.queue_ok()
    await lc.connect()
    assert lc.state is LifecycleState.CONNECTED

    await lc.request_shutdown()
    assert lc.state is LifecycleState.DISCONNECTED
    assert mech.release_calls >= 1
    assert not mech.claimed


async def test_request_shutdown_during_cooldown_releases() -> None:
    mech = FakeMechanism()
    mech.queue_not_ready()
    lc = CoreRadioSessionLifecycle(
        mechanism=mech,
        not_ready_cooldown_s=10.0,
        reject_cooldown_s=10.0,
    )
    connect_task = asyncio.create_task(lc.connect())
    for _ in range(200):
        if lc.state is LifecycleState.COOLDOWN:
            break
        await asyncio.sleep(0.005)
    assert lc.state is LifecycleState.COOLDOWN

    await lc.request_shutdown()
    with pytest.raises(asyncio.CancelledError):
        await connect_task
    assert lc.state is LifecycleState.DISCONNECTED
    assert not mech.claimed


# ---------------------------------------------------------------------------
# T6 — scan() opens NO session, does not disturb ownership
# ---------------------------------------------------------------------------


async def test_scan_opens_no_session() -> None:
    lc, mech, events = make_lifecycle()
    mech.set_scan_result([RadioPresence(host="192.168.1.10", remote_id=0xDEADBEEF)])
    result = await lc.scan()
    assert result == [RadioPresence(host="192.168.1.10", remote_id=0xDEADBEEF)]
    # scan must never claim a session or release one.
    assert not mech.claimed
    assert mech.release_calls == 0
    assert "connect_attempt" not in mech.ops
    assert lc.state is LifecycleState.DISCONNECTED
    # SCANNING transitions emitted around the probe.
    assert any(e.to_state is LifecycleState.SCANNING for e in events)


async def test_scan_while_connected_does_not_disturb_session() -> None:
    lc, mech, _events = make_lifecycle()
    mech.queue_ok()
    await lc.connect()
    mech.set_scan_result([])
    await lc.scan()
    # Still connected; no release happened from scan.
    assert lc.state is LifecycleState.CONNECTED
    assert mech.release_calls == 0
    await lc.disconnect()


# ---------------------------------------------------------------------------
# T7 / T8 — soft_reconnect: RECOVERING → CONNECTED, control+token reused
# ---------------------------------------------------------------------------


async def test_soft_reconnect_recovers_to_connected() -> None:
    lc, mech, events = make_lifecycle()
    mech.queue_ok()
    await lc.connect()

    await lc.soft_reconnect()
    assert lc.state is LifecycleState.CONNECTED
    assert mech.soft_reconnect_calls == 1
    # No new login (no second connect_attempt) — control + token reused.
    assert mech.connect_calls == 1
    recovering = [e for e in events if e.to_state is LifecycleState.RECOVERING]
    assert recovering
    assert recovering[0].recovery_attempt == 1
    assert recovering[0].recovery_max == 3
    await lc.disconnect()


async def test_soft_reconnect_retries_then_recovers() -> None:
    lc, mech, events = make_lifecycle()
    mech.queue_ok()
    await lc.connect()
    mech.set_soft_reconnect_failures(2)  # fail twice, succeed on 3rd

    await lc.soft_reconnect()
    assert lc.state is LifecycleState.CONNECTED
    assert mech.soft_reconnect_calls == 3
    attempts = [
        e.recovery_attempt
        for e in events
        if e.to_state is LifecycleState.RECOVERING and e.recovery_attempt is not None
    ]
    assert attempts == [1, 2, 3]
    await lc.disconnect()


# ---------------------------------------------------------------------------
# T11 — recovery exhaustion → CLOSING + full release
# ---------------------------------------------------------------------------


async def test_recovery_exhaustion_closes_and_releases() -> None:
    lc, mech, events = make_lifecycle()
    mech.queue_ok()
    await lc.connect()
    mech.set_soft_reconnect_failures(99)  # never recovers

    with pytest.raises(ConnectionError):
        await lc.soft_reconnect()

    assert mech.soft_reconnect_calls == 3  # max_recovery_attempts
    assert lc.state is LifecycleState.DISCONNECTED
    assert mech.release_calls >= 1  # full release through CLOSING
    assert not mech.claimed
    closing = [e for e in events if e.to_state is LifecycleState.CLOSING]
    assert closing
    assert closing[-1].reason is LifecycleErrorReason.RECOVERY_EXHAUSTED


# ---------------------------------------------------------------------------
# MOR-3350 P1 — a preempted recovery tail must not cancel unrelated waiters
# ---------------------------------------------------------------------------


async def test_cancelling_lan_joiner_still_cancels_the_run(
    virtual_clock: VirtualClock,
) -> None:
    lc, mech, _events = make_lifecycle()
    mech.queue_ok()
    await lc.connect()
    gate = asyncio.Event()
    mech.soft_reconnect_once = gate.wait  # type: ignore[method-assign,assignment]
    driver = asyncio.create_task(lc.soft_reconnect())
    joiner = asyncio.create_task(lc.soft_reconnect())
    try:
        await virtual_clock.elapse(0)
        run = lc._recover_task
        assert run is not None and len(lc._recovery_waiters) == 2
        joiner.cancel()
        await virtual_clock.elapse(0)
        assert run.cancelled() and driver.cancelled() and joiner.cancelled()
    finally:
        gate.set()
        await asyncio.gather(driver, joiner, return_exceptions=True)
        await lc.disconnect()


@pytest.mark.parametrize("superseded", [True, False])
async def test_coalesced_waiters_on_a_cancelled_recovery(superseded: bool) -> None:
    """MOR-3350 P1: callers coalesced onto a cancelled recovery run.

    Two callers share one ``_run_recover`` run. When a preempting replacement
    supersedes it (``supersede_recovery``), neither caller was cancelled, so
    both get ``RigplaneConnectionError("session recovery was superseded")``
    rather than a foreign ``CancelledError`` that reads as their own
    cancellation. A plain cancel of the shared run (the teardown path) is not
    marked: callers keep ``CancelledError``.
    """
    lc, mech, _events = make_lifecycle()
    mech.queue_ok()
    await lc.connect()

    release = asyncio.Event()

    async def parked_once() -> None:
        await release.wait()

    mech.soft_reconnect_once = parked_once  # type: ignore[method-assign]
    first = asyncio.ensure_future(lc.soft_reconnect())
    second = asyncio.ensure_future(lc.soft_reconnect())
    try:
        for _ in range(100):
            if lc._recover_task is not None and len(lc._recovery_waiters) == 2:
                break
            await asyncio.sleep(0)
        assert lc._recover_task is not None
        assert len(lc._recovery_waiters) == 2

        if superseded:
            lc.supersede_recovery()
            expected: type[BaseException] = ConnectionError
        else:
            lc._recover_task.cancel()
            expected = asyncio.CancelledError
        for caller in (first, second):
            with pytest.raises(expected):
                await caller
    finally:
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)
        await lc.disconnect()


# ---------------------------------------------------------------------------
# D1 — event listener add/remove + exceptions swallowed
# ---------------------------------------------------------------------------


async def test_listener_add_remove_idempotent() -> None:
    lc, mech, _events = make_lifecycle()
    seen: list[LifecycleEvent] = []
    cb = seen.append
    lc.add_event_listener(cb)
    lc.add_event_listener(cb)  # duplicate ignored
    mech.queue_ok()
    await lc.connect()
    before = len(seen)
    assert before > 0
    lc.remove_event_listener(cb)
    lc.remove_event_listener(cb)  # double-remove no-op
    await lc.disconnect()
    assert len(seen) == before  # no events after removal


async def test_listener_exception_is_swallowed() -> None:
    lc, mech, _events = make_lifecycle()

    def boom(_e: LifecycleEvent) -> None:
        raise RuntimeError("listener blew up")

    lc.add_event_listener(boom)
    mech.queue_ok()
    # Must not propagate the listener error.
    await lc.connect()
    assert lc.state is LifecycleState.CONNECTED
    await lc.disconnect()


async def test_status_snapshot_in_cooldown_has_countdown() -> None:
    mech = FakeMechanism()
    mech.queue_not_ready()
    lc = CoreRadioSessionLifecycle(
        mechanism=mech,
        not_ready_cooldown_s=10.0,
        reject_cooldown_s=10.0,
    )
    connect_task = asyncio.create_task(lc.connect())
    for _ in range(200):
        if lc.state is LifecycleState.COOLDOWN:
            break
        await asyncio.sleep(0.005)
    snap = lc.status
    assert snap.state is LifecycleState.COOLDOWN
    assert snap.cooldown_total_s == 10.0
    assert snap.cooldown_remaining_s is not None
    assert 0.0 <= snap.cooldown_remaining_s <= 10.0
    assert snap.last_error is LifecycleErrorReason.SESSION_NOT_READY
    await lc.disconnect()
    with pytest.raises(asyncio.CancelledError):
        await connect_task


# ---------------------------------------------------------------------------
# A3 — tests moved from tests/test_radio_connect.py, re-expressed against the
# lifecycle (the legacy ControlPhaseRuntime.connect() retry wrapper they used to
# exercise was deleted in A3; the cooldown-retry + release policy now lives
# here).
# ---------------------------------------------------------------------------


async def test_data_port_not_ready_retries_in_process_then_connects() -> None:
    """Moved from ``test_data_port_discovery_timeout_retries_*``.

    A CI-V data-port discovery timeout surfaces as SESSION_NOT_READY; the
    resident runner RELEASES the partial attempt, waits out the cooldown, then
    retries CONNECTING in-process and connects on the second attempt — exactly
    what the deleted ``connect()`` wrapper's ``_DATA_PORT_COOLDOWN_RETRIES``
    loop did, but now release-before-cooldown.
    """
    lc, mech, events = make_lifecycle(max_connect_attempts=4)
    mech.queue_not_ready()  # attempt 1: data-port discovery timeout
    mech.queue_ok()  # attempt 2: succeeds

    await lc.connect()
    assert lc.state is LifecycleState.CONNECTED
    assert mech.connect_calls == 2
    # release ran before the second attempt (release-before-cooldown).
    first_release = mech.ops.index("release")
    second_connect = [i for i, op in enumerate(mech.ops) if op == "connect_attempt"][1]
    assert first_release < second_connect, mech.ops
    not_ready = [
        e for e in events if e.reason is LifecycleErrorReason.SESSION_NOT_READY
    ]
    assert not_ready
    await lc.disconnect()


async def test_persistent_busy_reject_raises_after_resident_attempts() -> None:
    """Moved from ``test_connect_raises_on_status_rejection_after_retries``.

    A radio that persistently busy-rejects (0xFFFFFFFF) is retried in-process up
    to ``max_connect_attempts`` (each attempt RELEASED first), then surfaces a
    ConnectionError rather than spinning forever — and never holds a session.
    """
    lc, mech, _events = make_lifecycle(max_connect_attempts=3)
    for _ in range(3):
        mech.queue_busy_reject()

    with pytest.raises(ConnectionError, match="never became ready"):
        await lc.connect()

    assert mech.connect_calls == 3  # bounded resident retry
    # Every attempt released its partial claim (release-before-cooldown).
    assert mech.release_calls >= 3
    assert not mech.claimed
    assert lc.state is LifecycleState.DISCONNECTED


# ---------------------------------------------------------------------------
# A2-verifier-recommended regressions (A3)
# ---------------------------------------------------------------------------


async def test_cancel_after_claim_still_releases() -> None:
    """A cancel arriving AFTER the session is claimed still token-removes.

    Models the SIGTERM/disconnect-mid-CONNECTING race: ``connect_attempt`` is
    cancelled after auth succeeded (session claimed).  ``_attempt_with_release``
    MUST release the (now-claimed) session before the CancelledError propagates,
    so the token-remove always goes out (Note 2 — release must not be truncated
    by the cancel).
    """

    class CancelAfterClaimMech(FakeMechanism):
        async def connect_attempt(self) -> AttemptResult:
            # Claim the session (auth success side-effect), THEN get cancelled
            # before returning an outcome.
            self.connect_calls += 1
            self.ops.append("connect_attempt")
            self.claimed = True
            raise asyncio.CancelledError()

    mech = CancelAfterClaimMech()
    lc = CoreRadioSessionLifecycle(mechanism=mech)

    with pytest.raises(asyncio.CancelledError):
        await lc.connect()

    # The claimed session was released (token-remove sent) despite the cancel.
    assert mech.release_calls >= 1
    assert not mech.claimed
    # The op log proves release ran after the claim.
    assert "release" in mech.ops
    assert mech.ops.index("connect_attempt") < mech.ops.index("release")


async def test_release_raising_does_not_crash_disconnect() -> None:
    """A mechanism ``release()`` that raises must not crash ``disconnect()``.

    The lifecycle swallows release errors in teardown and still ends in
    DISCONNECTED, so a flaky/raising release never propagates out of
    disconnect() (defensive graceful-close).
    """

    class ReleaseBoomMech(FakeMechanism):
        async def release(self) -> None:
            self.release_calls += 1
            self.ops.append("release")
            self.claimed = False
            raise RuntimeError("release blew up")

    mech = ReleaseBoomMech()
    mech.queue_ok()
    lc = CoreRadioSessionLifecycle(mechanism=mech)

    await lc.connect()
    assert lc.state is LifecycleState.CONNECTED

    # disconnect() must NOT raise even though release() does.
    await lc.disconnect()
    assert lc.state is LifecycleState.DISCONNECTED
    assert mech.release_calls >= 1


# ---------------------------------------------------------------------------
# MOR-3355 — a connect attempt failing with a connection error leaves the
# lifecycle DISCONNECTED (not stuck at CONNECTING)
# ---------------------------------------------------------------------------


async def test_connection_error_attempt_drives_machine_to_disconnected() -> None:
    """MOR-3355: RigplaneConnectionError from the attempt ends CLOSING→DISCONNECTED.

    Models the startup-readiness abort inside ``ControlPhaseRuntime._connect_once``
    (or any other ConnectionError from the attempt): ``_attempt_with_release``
    already released the claim, so ``_run_connect`` must drive the observable
    machine home before re-raising instead of leaving it at CONNECTING.
    """
    lc, mech, events = make_lifecycle()
    mech.queue_exception(ConnectionError("startup-readiness abort (fake)"))

    with pytest.raises(ConnectionError, match="startup-readiness abort"):
        await lc.connect()

    assert mech.release_calls >= 1
    assert not mech.claimed
    assert lc.state is LifecycleState.DISCONNECTED
    assert [e.to_state for e in events] == [
        LifecycleState.CONNECTING,
        LifecycleState.CLOSING,
        LifecycleState.DISCONNECTED,
    ]
    assert events[1].reason is LifecycleErrorReason.CANCELLED


async def test_auth_hard_fail_emits_disconnected_exactly_once() -> None:
    """MOR-3355: the auth hard-fail path still emits DISCONNECTED exactly once."""
    lc, mech, events = make_lifecycle()
    mech.queue_auth_fail()

    with pytest.raises(AuthenticationError):
        await lc.connect()

    assert lc.state is LifecycleState.DISCONNECTED
    assert sum(1 for e in events if e.to_state is LifecycleState.CLOSING) == 1
    assert sum(1 for e in events if e.to_state is LifecycleState.DISCONNECTED) == 1


async def test_exhaustion_emits_disconnected_exactly_once() -> None:
    """MOR-3355: the attempt-exhaustion path still emits DISCONNECTED exactly once."""
    lc, mech, events = make_lifecycle(max_connect_attempts=3)
    for _ in range(3):
        mech.queue_busy_reject()

    with pytest.raises(ConnectionError, match="never became ready"):
        await lc.connect()

    assert lc.state is LifecycleState.DISCONNECTED
    assert sum(1 for e in events if e.to_state is LifecycleState.DISCONNECTED) == 1


async def test_cancel_during_attempt_reraises_without_extra_emits() -> None:
    """MOR-3355: CancelledError still propagates with no CLOSING/DISCONNECTED emits."""

    class CancelMech(FakeMechanism):
        async def connect_attempt(self) -> AttemptResult:
            self.connect_calls += 1
            self.ops.append("connect_attempt")
            self.claimed = True
            raise asyncio.CancelledError()

    mech = CancelMech()
    lc, _m, events = make_lifecycle(mech=mech)

    with pytest.raises(asyncio.CancelledError):
        await lc.connect()

    assert mech.release_calls >= 1
    assert not mech.claimed
    assert events
    assert events[-1].to_state is LifecycleState.CONNECTING
    assert all(
        e.to_state is not LifecycleState.CLOSING
        and e.to_state is not LifecycleState.DISCONNECTED
        for e in events
    )


# ---------------------------------------------------------------------------
# MOR-3391 part 1b — stop the start-up busy retry on a proven LIVE holder
# ---------------------------------------------------------------------------


class _VirtualClock:
    """Controllable clock seam for the start-up busy-cadence tests.

    The lifecycle sizes the start-up busy wait in its own clock seam
    (``session_lifecycle.time.monotonic``); advancing it inside the fake
    cooldown sleep plays a 0/30/60/90 s cadence in real milliseconds.
    """

    def __init__(self) -> None:
        self.now = 1_000.0

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.now += delay


def _busy_lifecycle(
    clock: _VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    *,
    busy_cooldown_s: float = 30.0,
    live_holder_after_s: float | None = 90.0,
) -> tuple[CoreRadioSessionLifecycle, FakeMechanism, list[LifecycleEvent]]:
    """Lifecycle with the production start-up busy wiring on a virtual clock."""
    monkeypatch.setattr(
        "rigplane.runtime.session_lifecycle.time.monotonic", clock.monotonic
    )
    monkeypatch.setattr("rigplane.runtime.session_lifecycle.asyncio.sleep", clock.sleep)
    mech = FakeMechanism()
    lc = CoreRadioSessionLifecycle(
        mechanism=mech,
        not_ready_cooldown_s=busy_cooldown_s,
        reject_cooldown_s=busy_cooldown_s,
        max_connect_attempts=4,
        first_connect_busy_cooldown_s=busy_cooldown_s,
        first_connect_busy_budget_s=600.0,
        first_connect_busy_live_holder_after_s=live_holder_after_s,
    )
    events: list[LifecycleEvent] = []
    lc.add_event_listener(events.append)
    return lc, mech, events


async def test_live_holder_stop_on_the_threshold_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-3391 part 1b: busy at 0/30/60 then at the 90 s threshold stops.

    A busy reject on an attempt that starts at or after first-busy + 90 s
    proves a LIVE session holds the radio, so the loop raises the honest
    error instead of retrying into the 600 s budget. Exactly four logins,
    each released, none after the stop.
    """
    clock = _VirtualClock()
    lc, mech, _events = _busy_lifecycle(clock, monkeypatch)
    for _ in range(5):
        mech.queue_busy_reject()

    with pytest.raises(ConnectionError) as excinfo:
        await lc.connect()

    message = str(excinfo.value)
    assert "another client holds the session" in message
    assert "Check for another active radio client before retrying." in message
    assert "this computer" not in message
    assert "runs here" not in message
    assert "stop one of them" not in message
    assert mech.connect_calls == 4
    assert mech.release_calls == 4
    assert not mech.claimed
    assert lc.state is LifecycleState.DISCONNECTED


async def test_live_holder_stop_raises_held_subclass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The live-owner stop raises RadioSessionHeldError.

    The stop keeps raising the established connection error (every
    existing ``except`` still catches it) through a dedicated subclass,
    so the CLI can map it to exit code 3.
    """
    from rigplane.core.exceptions import (
        ConnectionError as RigplaneConnectionError,
    )
    from rigplane.core.exceptions import RadioSessionHeldError

    clock = _VirtualClock()
    lc, mech, _events = _busy_lifecycle(clock, monkeypatch)
    for _ in range(5):
        mech.queue_busy_reject()

    with pytest.raises(
        RadioSessionHeldError, match="another client holds the session"
    ) as excinfo:
        await lc.connect()

    assert isinstance(excinfo.value, RigplaneConnectionError)
    assert mech.connect_calls == 4
    assert mech.release_calls == 4
    assert not mech.claimed
    assert lc.state is LifecycleState.DISCONNECTED


async def test_dead_hold_granted_before_the_threshold_connects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-3391 part 1b: a hold that ends between attempts grants in time.

    Two busy passes, then the radio grants on the third attempt (started at
    +60 s, before the +90 s threshold): the loop connects and never trips
    the live-holder stop.
    """
    clock = _VirtualClock()
    lc, mech, _events = _busy_lifecycle(clock, monkeypatch)
    mech.queue_busy_reject()
    mech.queue_busy_reject()
    mech.queue_ok()

    await lc.connect()

    assert lc.state is LifecycleState.CONNECTED
    assert mech.connect_calls == 3


async def test_live_holder_boundary_just_before_threshold_continues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-3391 part 1b: an attempt starting just before +90 s does not stop.

    With a 29 s cadence the fourth attempt starts at +87 s — still a dead
    hold as far as the rule knows — so only the fifth attempt (at +116 s)
    trips the stop.
    """
    clock = _VirtualClock()
    lc, mech, _events = _busy_lifecycle(
        clock, monkeypatch, busy_cooldown_s=29.0, live_holder_after_s=90.0
    )
    for _ in range(6):
        mech.queue_busy_reject()

    with pytest.raises(ConnectionError, match="another client holds the session"):
        await lc.connect()

    assert mech.connect_calls == 5
    assert mech.release_calls == 5


async def test_startup_busy_budget_cap_without_live_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-3391 part 1b: with the live-holder stop unset the 600 s cap stays.

    The outer budget is the backstop for lifecycles constructed without the
    threshold: a persistent busy still ends in the resident never-ready
    error, every pass released.
    """
    clock = _VirtualClock()
    lc, mech, _events = _busy_lifecycle(clock, monkeypatch, live_holder_after_s=None)
    for _ in range(22):
        mech.queue_busy_reject()

    with pytest.raises(ConnectionError, match="never became ready"):
        await lc.connect()

    # Attempts start at +0/+30/...; the first start at or past the +600 s
    # deadline is the 21st.
    assert mech.connect_calls == 21
    assert mech.release_calls == 21
    assert not mech.claimed


# ---------------------------------------------------------------------------
# MOR-3391 part 1b round 2 — a discovery timeout inside the busy loop is a
# busy pass
# ---------------------------------------------------------------------------


async def test_discovery_timeout_after_busy_is_a_busy_pass_then_connects(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """MOR-3391 round 2 (bench second run): busy, a retry whose discovery
    times out, then a grant.

    The mid-loop discovery timeout counts as one more busy pass — same
    30 s cadence, one status line naming its kind — instead of exiting on
    the discovery error, so the later attempt connects.
    """
    clock = _VirtualClock()
    lc, mech, _events = _busy_lifecycle(clock, monkeypatch)
    mech.queue_busy_reject()
    mech.queue_discovery_timeout()
    mech.queue_ok()

    with caplog.at_level("WARNING", logger="rigplane.runtime.session_lifecycle"):
        await lc.connect()

    assert lc.state is LifecycleState.CONNECTED
    assert mech.connect_calls == 3
    # The granted attempt holds its session: only the two failed attempts
    # released.
    assert mech.release_calls == 2
    busy_lines = [
        rec.getMessage()
        for rec in caplog.records
        if rec.name == "rigplane.runtime.session_lifecycle"
        and "Radio session busy" in rec.getMessage()
    ]
    discovery_lines = [
        rec.getMessage()
        for rec in caplog.records
        if rec.name == "rigplane.runtime.session_lifecycle"
        and "discovery" in rec.getMessage().lower()
    ]
    assert len(busy_lines) == 1
    assert len(discovery_lines) == 1
    assert "attempt 1" in busy_lines[0]
    assert "attempt 2" in discovery_lines[0]
    assert "fresh login" not in discovery_lines[0]


async def test_discovery_timeouts_until_threshold_stop_with_busy_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-3391 round 2: busy, then unanswered discoveries until the
    threshold attempt stops with the busy reason — never the discovery
    message.  A hold that still answers nothing at the threshold proves a
    live session either way.
    """
    clock = _VirtualClock()
    lc, mech, _events = _busy_lifecycle(clock, monkeypatch)
    mech.queue_busy_reject()
    mech.queue_discovery_timeout()
    mech.queue_discovery_timeout()
    mech.queue_discovery_timeout()

    with pytest.raises(ConnectionError) as excinfo:
        await lc.connect()

    message = str(excinfo.value)
    assert "another client holds the session" in message
    assert "Check for another active radio client before retrying." in message
    assert "this computer" not in message
    assert "runs here" not in message
    assert "stop one of them" not in message
    assert "did not respond to discovery" not in message
    # Attempts start at +0/+30/+60/+90 s; the fourth is at the threshold.
    assert mech.connect_calls == 4
    assert mech.release_calls == 4
    assert not mech.claimed
    assert lc.state is LifecycleState.DISCONNECTED


async def test_discovery_timeout_before_any_busy_stays_fatal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """MOR-3391 part 1b(c) (bench first run): silent first discoveries
    retry, then stay fatal with today's message.

    Nine unanswered first-connect discoveries — before any busy reject —
    raise the discovery error (never the busy reason), one log line per
    attempt.  No busy cooldown runs between them (MOR-6463): each discovery
    listens for ten seconds, so nine of them keep the 90 s of patience.  A
    radio that is off looks the same and fails here.
    """
    clock = _VirtualClock()
    lc, mech, _events = _busy_lifecycle(clock, monkeypatch)
    for _ in range(9):
        mech.queue_discovery_timeout()

    with pytest.raises(TimeoutError, match="did not respond to discovery"):
        await lc.connect()

    message_lines = [
        rec.getMessage()
        for rec in caplog.records
        if rec.name == "rigplane.runtime.session_lifecycle"
    ]
    assert mech.connect_calls == 9
    assert [f"discovery attempt {n}/9 got no answer" for n in range(1, 10)] == [
        line for line in message_lines if line.startswith("discovery attempt")
    ]
    assert not any("busy" in line.lower() for line in message_lines)
    assert clock.now == 1_000.0
    assert lc.state is LifecycleState.DISCONNECTED


async def test_non_discovery_timeout_inside_loop_stays_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-3391 round 2 scope pin: only the discovery timeout converts.

    A timeout from a later stage (here a login-response wait, which runs
    after discovery already answered) stays fatal even after a busy
    reject — the busy-pass conversion covers discovery attempts, which
    sent no login, not attempts that already spoke to the radio.
    """
    clock = _VirtualClock()
    lc, mech, _events = _busy_lifecycle(clock, monkeypatch)
    mech.queue_busy_reject()
    mech.queue_exception(TimeoutError("login response timed out"))

    with pytest.raises(TimeoutError, match="login response timed out"):
        await lc.connect()

    assert mech.connect_calls == 2


async def test_discovery_timeout_after_a_clean_connect_stays_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-3391 round 2: reconnects keep today's behaviour.

    A discovery timeout on a later connect — with no busy reject on this
    connect — is fatal even though an earlier connect succeeded.
    """
    clock = _VirtualClock()
    lc, mech, _events = _busy_lifecycle(clock, monkeypatch)
    mech.queue_ok()
    await lc.connect()
    await lc.disconnect()
    mech.queue_discovery_timeout()

    with pytest.raises(TimeoutError, match="did not respond to discovery"):
        await lc.connect()

    assert lc.state is LifecycleState.DISCONNECTED


# ---------------------------------------------------------------------------
# MOR-3391 part 1b(c) — a silent first discovery retries, then gives up
# ---------------------------------------------------------------------------


async def test_silent_first_discovery_then_grant_connects(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """MOR-3391 part 1b(c) (bench second run): a silent first discovery
    retries once and connects.

    The unanswered first attempt logs exactly one ``discovery attempt 1/9
    got no answer`` line; the next discovery starts at once (MOR-6463: no
    login was refused, so no busy cooldown) and the granted retry connects.
    """
    clock = _VirtualClock()
    lc, mech, _events = _busy_lifecycle(clock, monkeypatch)
    mech.queue_discovery_timeout()
    mech.queue_ok()

    with caplog.at_level("WARNING", logger="rigplane.runtime.session_lifecycle"):
        await lc.connect()

    assert lc.state is LifecycleState.CONNECTED
    assert mech.connect_calls == 2
    lines = [
        rec.getMessage()
        for rec in caplog.records
        if rec.name == "rigplane.runtime.session_lifecycle"
    ]
    assert lines.count("discovery attempt 1/9 got no answer") == 1
    assert not any(
        line.startswith("discovery attempt")
        and line != "discovery attempt 1/9 got no answer"
        for line in lines
    )
    assert not any("busy" in line.lower() for line in lines)
    assert clock.now == 1_000.0


async def test_silent_first_discovery_then_busy_uses_busy_rules(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """MOR-3391 part 1b(c): a busy reject after a silent discovery takes
    over under the #4178 rules.

    One silent discovery, then busy rejects until the live-holder stop:
    the loop stops with "radio busy: another client holds the session"
    (never the discovery message), and the single silent attempt logged
    its one line.
    """
    clock = _VirtualClock()
    lc, mech, _events = _busy_lifecycle(clock, monkeypatch)
    mech.queue_discovery_timeout()
    for _ in range(4):
        mech.queue_busy_reject()

    with pytest.raises(ConnectionError) as excinfo:
        await lc.connect()

    message = str(excinfo.value)
    assert "another client holds the session" in message
    assert "did not respond to discovery" not in message
    # Silent attempt and first busy pass at +0, then +30/+60, stop at +90.
    assert mech.connect_calls == 5
    lines = [
        rec.getMessage()
        for rec in caplog.records
        if rec.name == "rigplane.runtime.session_lifecycle"
    ]
    assert lines.count("discovery attempt 1/9 got no answer") == 1
    assert lc.state is LifecycleState.DISCONNECTED


@pytest.mark.timeout(20)
@pytest.mark.parametrize("finish", ["connect", "cancel", "exhaust"])
async def test_silent_discovery_serves_not_ready_without_a_countdown(
    finish: str,
) -> None:
    """The hold signal is up from the first silent discovery to the end.

    Start-up serves not-ready on that signal while the connect keeps
    trying. No cooldown runs, so no retry countdown is published.
    """
    mech = FakeMechanism()
    mech.queue_discovery_timeout()
    retrying = asyncio.Event()
    answer = asyncio.Event()
    scripted_attempt = mech.connect_attempt

    async def _attempt() -> AttemptResult:
        if mech.connect_calls == 1:
            retrying.set()
            await answer.wait()
        return await scripted_attempt()

    mech.connect_attempt = _attempt  # type: ignore[method-assign]
    if finish == "exhaust":
        for _ in range(8):
            mech.queue_discovery_timeout()
    else:
        mech.queue_ok()
    lc = CoreRadioSessionLifecycle(
        mechanism=mech,
        first_connect_busy_budget_s=600.0,
        first_connect_busy_cooldown_s=30.0,
    )
    task = asyncio.create_task(lc.connect())
    try:
        await asyncio.wait_for(retrying.wait(), timeout=10.0)
        assert lc.startup_busy_hold_event.is_set()
        assert lc.state is LifecycleState.CONNECTING
        assert lc.startup_busy_hold_retry_in_seconds is None
        assert lc.status.cooldown_remaining_s is None
        if finish == "cancel":
            await lc.disconnect()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            answer.set()
            if finish == "exhaust":
                with pytest.raises(DiscoveryTimeout):
                    await task
                assert mech.connect_calls == 9
            else:
                await task
                assert mech.connect_calls == 2
        assert not lc.startup_busy_hold_event.is_set()
        assert lc.startup_busy_hold_retry_in_seconds is None
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await lc.disconnect()


@pytest.mark.parametrize("fail_remove", [False, True])
async def test_data_port_timeout_removes_token_before_control_close(
    fail_remove: bool,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from rigplane.runtime._control_phase import ControlPhaseRuntime
    from rigplane.runtime._connection_state import RadioConnectionState

    events: list[str] = []

    async def remove(magic: int) -> None:
        assert magic == 0x01
        events.append("remove")
        if fail_remove:
            raise OSError("simulated token-remove send failure")

    async def close() -> None:
        events.append("close")

    host = SimpleNamespace(
        _token=1,
        _civ_sock_pending=None,
        _audio_sock_pending=None,
        _civ_transport=None,
        _ctrl_transport=SimpleNamespace(disconnect=close),
        _conn_state=RadioConnectionState.CONNECTING,
        _civ_stream_ready=True,
        _civ_recovering=True,
    )
    phase = ControlPhaseRuntime(host)
    phase._send_token = AsyncMock(side_effect=remove)
    await phase._cleanup_data_port_discovery_timeout()
    assert events == ["remove", "close"]
    assert host._conn_state is RadioConnectionState.DISCONNECTED
    assert not host._civ_stream_ready
    assert not host._civ_recovering


# ---------------------------------------------------------------------------
# MOR-6378 — automatic reconnect busy: paced, uncapped, signalled;
# a user Connect keeps the base immediate retries
# ---------------------------------------------------------------------------


def _mor6378_lifecycle(
    clock: _VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    *,
    max_recovery_attempts: int = 1,
) -> tuple[CoreRadioSessionLifecycle, FakeMechanism, list[LifecycleEvent]]:
    """Lifecycle with production later-connect wiring on a virtual clock.

    User-Connect cooldowns are zero like production CoreRadio; the
    recovery backoff is 45 s so a busy retry proves it replaces the
    backoff rather than adding to it. The start-up busy policy is
    constructed but inert here: every test below connects once first
    (or marks the lifecycle used), and the later-connect rules own the
    busy after that.
    """
    monkeypatch.setattr(
        "rigplane.runtime.session_lifecycle.time.monotonic", clock.monotonic
    )
    monkeypatch.setattr("rigplane.runtime.session_lifecycle.asyncio.sleep", clock.sleep)
    mech = FakeMechanism()
    lc = CoreRadioSessionLifecycle(
        mech,
        not_ready_cooldown_s=0.0,
        reject_cooldown_s=0.0,
        max_connect_attempts=4,
        max_recovery_attempts=max_recovery_attempts,
        recovery_backoff_s=(45.0, 45.0, 45.0),
        first_connect_busy_cooldown_s=30.0,
        first_connect_busy_budget_s=600.0,
        first_connect_busy_live_holder_after_s=90.0,
    )
    events: list[LifecycleEvent] = []
    lc.add_event_listener(events.append)
    return lc, mech, events


async def test_reconnect_task_busy_refusals_paced_and_uncapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Busy refusals on the reconnect task wait 30 s and never hit the cap.

    Six busy passes cross the four-attempt cap without counting against
    it: every refused login is released, the fresh login lands exactly
    one busy cooldown later, and the hold signal is up from the first
    wait until the grant clears it.
    """
    clock = _VirtualClock()
    lc, mech, _events = _mor6378_lifecycle(clock, monkeypatch)
    lc._connected_once = True
    lc._reconnect_loop_caller = True
    try:
        for _ in range(6):
            mech.queue_busy_reject()
        mech.queue_ok()
        seen: list[tuple[float, bool]] = []
        original_attempt = mech.connect_attempt

        async def _probing_attempt() -> AttemptResult:
            seen.append((clock.now, lc.startup_busy_hold_event.is_set()))
            return await original_attempt()

        mech.connect_attempt = _probing_attempt  # type: ignore[method-assign]
        await lc.connect()
    finally:
        lc._reconnect_loop_caller = False

    assert lc.state is LifecycleState.CONNECTED
    assert mech.connect_calls == 7
    # Every refused login was released before the wait.
    assert mech.release_calls == 6
    times = [at for at, _hold in seen]
    gaps = [later - earlier for earlier, later in zip(times, times[1:], strict=False)]
    assert gaps == [30.0] * 6
    assert [hold for _at, hold in seen] == [False] + [True] * 6
    assert lc.startup_busy_hold_event.is_set() is False
    assert lc.startup_busy_hold_retry_in_seconds is None


async def test_disconnect_cancels_reconnect_task_busy_wait_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """disconnect() cancels the reconnect task's busy wait immediately.

    The wait is parked on a sleep that never returns; disconnect() must
    cancel it without waiting the 30 s cooldown out, ending DISCONNECTED
    with the hold signal cleared and the refused login long released.
    """
    monkeypatch.setattr(
        "rigplane.runtime.session_lifecycle.time.monotonic", _VirtualClock().monotonic
    )
    parked = asyncio.Event()

    async def _parking_sleep(_delay: float) -> None:
        parked.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        "rigplane.runtime.session_lifecycle.asyncio.sleep", _parking_sleep
    )
    mech = FakeMechanism()
    lc = CoreRadioSessionLifecycle(
        mech,
        not_ready_cooldown_s=0.0,
        reject_cooldown_s=0.0,
        max_connect_attempts=4,
    )
    lc._connected_once = True
    lc._reconnect_loop_caller = True
    mech.queue_busy_reject()
    connect_task = asyncio.ensure_future(lc.connect())
    await asyncio.wait_for(parked.wait(), timeout=10.0)
    assert lc.state is LifecycleState.COOLDOWN
    assert lc.startup_busy_hold_event.is_set() is True
    assert mech.release_calls == 1

    await asyncio.wait_for(lc.disconnect(), timeout=10.0)

    assert lc.state is LifecycleState.DISCONNECTED
    assert lc.startup_busy_hold_event.is_set() is False
    assert connect_task.done()


async def test_user_later_connect_reports_busy_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user Connect on a busy radio: one login, given back, typed error.

    Each further login could end another program's session, so there is no
    retry, no cooldown wait and no hold signal.
    """
    clock = _VirtualClock()
    lc, mech, _events = _mor6378_lifecycle(clock, monkeypatch)
    lc._connected_once = True
    mech.queue_busy_reject()
    before = clock.now
    with pytest.raises(RadioSessionBusyError, match="in use"):
        await lc.connect()

    assert clock.now == before
    assert (mech.connect_calls, mech.release_calls) == (1, 1)
    assert lc.startup_busy_hold_event.is_set() is False
    assert lc.state is LifecycleState.DISCONNECTED


async def test_recovery_busy_refusals_wait_the_busy_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Busy refusals on the soft full-connect route are paced by 30 s.

    Each refused login was already released inside the soft route, so
    the recovery loop waits the busy cooldown with the hold signal
    raised — the wait REPLACES the 45 s recovery backoff — and the
    fresh login lands a cooldown after the refused one. The grant
    clears the signal.
    """
    clock = _VirtualClock()
    lc, mech, _events = _mor6378_lifecycle(clock, monkeypatch, max_recovery_attempts=3)
    busy_left = [2]
    seen: list[tuple[float, bool]] = []

    async def _flaky_soft_reconnect() -> None:
        seen.append((clock.now, lc.startup_busy_hold_event.is_set()))
        if busy_left[0] > 0:
            busy_left[0] -= 1
            raise RadioSessionBusyError(
                "Radio rejected session allocation during recovery (error=0xFFFFFFFF)."
            )

    mech.soft_reconnect_once = _flaky_soft_reconnect  # type: ignore[method-assign]
    await lc.soft_reconnect()

    assert lc.state is LifecycleState.CONNECTED
    (first_at, first_hold), (second_at, second_hold), (third_at, third_hold) = seen
    assert (first_hold, second_hold, third_hold) == (False, True, True)
    assert second_at - first_at == pytest.approx(30.0)
    assert third_at - second_at == pytest.approx(30.0)
    assert lc.startup_busy_hold_event.is_set() is False
    assert lc.startup_busy_hold_retry_in_seconds is None


async def test_recovery_holds_a_silent_session_for_the_radio_hold_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A silent link is retried until 90 s after its last packet.

    Every attempt here fails instantly (a local interface that is down), so
    this also pins the pace: one attempt a second, never a tight loop.
    """
    clock = _VirtualClock()
    lc, mech, _events = _mor6378_lifecycle(clock, monkeypatch, max_recovery_attempts=3)
    mech.set_soft_reconnect_failures(10_000)
    mech.last_packet_at = clock.now - 8.0
    started = clock.now

    with pytest.raises(ConnectionError, match="Soft reconnect exhausted"):
        await lc.soft_reconnect()

    assert clock.now - started == pytest.approx(82.0)
    assert mech.soft_reconnect_calls == 83
    assert mech.release_calls == 1


async def test_recovery_resumes_the_held_session_when_the_link_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _VirtualClock()
    lc, mech, events = _mor6378_lifecycle(clock, monkeypatch, max_recovery_attempts=3)
    mech.set_soft_reconnect_failures(60)
    mech.last_packet_at = clock.now - 8.0

    await lc.soft_reconnect()

    assert lc.state is LifecycleState.CONNECTED
    assert (mech.connect_calls, mech.release_calls) == (0, 0)
    recovering = [e for e in events if e.to_state is LifecycleState.RECOVERING]
    assert [e.recovery_attempt for e in recovering] == list(range(1, 62))
    assert all(
        e.recovery_attempt is not None
        and e.recovery_max is not None
        and e.recovery_attempt <= e.recovery_max
        for e in recovering
    )


@pytest.mark.timeout(10)
async def test_a_wake_ends_only_the_pause_between_attempts(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    virtual_clock.scope_to(monkeypatch, session_lifecycle)
    lc, mech, _events = make_lifecycle()
    mech.last_packet_at = virtual_clock.now
    mech.set_soft_reconnect_failures(2)

    async with asyncio.TaskGroup() as tasks:
        recovery = tasks.create_task(lc.soft_reconnect())
        await virtual_clock.elapse(0)
        assert mech.soft_reconnect_calls == 1

        lc.wake_recovery()
        await virtual_clock.elapse(0)
        assert mech.soft_reconnect_calls == 2
        assert not recovery.done()

        await virtual_clock.elapse(DISCOVERY_TIMEOUT)
        assert mech.soft_reconnect_calls == 3
        assert recovery.result() is None
        assert lc.state is LifecycleState.CONNECTED


@pytest.mark.timeout(10)
async def test_a_wake_never_shortens_the_wait_after_a_busy_answer(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    """A Connect press during the busy cooldown does not log in any earlier."""
    from rigplane.runtime._control_phase import ControlPhaseRuntime

    virtual_clock.scope_to(monkeypatch, session_lifecycle)
    mech = FakeMechanism()
    lc = CoreRadioSessionLifecycle(mech, max_recovery_attempts=2)
    logins = 0

    async def _busy_once() -> None:
        nonlocal logins
        logins += 1
        if logins == 1:
            raise RadioSessionBusyError("busy")

    mech.soft_reconnect_once = _busy_once  # type: ignore[method-assign]
    cooldown = ControlPhaseRuntime._STATUS_REJECT_COOLDOWN
    async with asyncio.TaskGroup() as tasks:
        recovery = tasks.create_task(lc.soft_reconnect())
        await virtual_clock.elapse(0)
        assert lc.startup_busy_hold_event.is_set()

        lc.wake_recovery()
        await virtual_clock.elapse(cooldown - 1.0)
        assert logins == 1

        await virtual_clock.elapse(1.0)
        assert logins == 2 and recovery.result() is None


async def test_recovery_attempts_the_radio_answers_stay_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Control answers, only CI-V is dead: the link is not cut.

    The last packet keeps moving, so a time bound alone would never end.
    """
    clock = _VirtualClock()
    lc, mech, _events = _mor6378_lifecycle(clock, monkeypatch, max_recovery_attempts=3)

    async def _civ_dead() -> None:
        mech.soft_reconnect_calls += 1
        await clock.sleep(10.0)
        mech.last_packet_at = clock.now
        raise ConnectionError("Failed to reconnect CI-V")

    mech.soft_reconnect_once = _civ_dead  # type: ignore[method-assign]
    with pytest.raises(ConnectionError, match="exhausted after 3 attempts"):
        await lc.soft_reconnect()
    assert mech.soft_reconnect_calls == 3


async def test_instant_failures_beside_a_live_control_channel_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pings are answered between the attempts, never within one."""
    clock = _VirtualClock()
    lc, mech, _events = _mor6378_lifecycle(clock, monkeypatch, max_recovery_attempts=3)
    lc._recovery_backoff_s = (0.0,)
    monkeypatch.setattr(mech, "last_control_packet_at", lambda: clock.now - 0.25)
    mech.set_soft_reconnect_failures(10_000)

    with pytest.raises(ConnectionError, match="Soft reconnect exhausted"):
        await lc.soft_reconnect()

    assert mech.soft_reconnect_calls <= 7
    assert clock.now - 1_000.0 <= 7.0
    # MOR-6716: never silent, so the kept session is not given up early.
    assert mech.forget_calls == 0


async def test_a_link_that_answers_again_gives_the_kept_session_up_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Silent for 30 s, then answering while every resume still fails."""
    clock = _VirtualClock()
    lc, mech, _events = _mor6378_lifecycle(clock, monkeypatch, max_recovery_attempts=3)
    lc._recovery_backoff_s = (0.0,)
    silent_from = clock.now
    back_at = silent_from + 30.0
    attempts: list[float] = []
    released_after: list[int] = []

    async def resume() -> None:
        attempts.append(clock.now)
        raise ConnectionError("soft reconnect failed (fake)")

    async def forget() -> None:
        released_after.append(len(attempts))

    def last_packet() -> float | None:
        if released_after:
            return None  # the session was given back: nothing is kept
        return silent_from if clock.now < back_at else clock.now - 0.25

    mech.soft_reconnect_once = resume  # type: ignore[method-assign]
    mech.forget_kept_session = forget  # type: ignore[method-assign]
    monkeypatch.setattr(mech, "last_control_packet_at", last_packet)

    with pytest.raises(ConnectionError, match="Soft reconnect exhausted"):
        await lc.soft_reconnect()

    assert len(released_after) == 1
    # The logins after the released session are paced.
    after = attempts[released_after[0] :]
    assert len(after) == 2 and after[1] - after[0] >= 2.0, attempts


async def test_one_way_path_never_gives_the_kept_session_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-6716 review: inbound packets alone must not end the session.

    The link comes back one way only: the radio's packets reach us (so
    ``last_control_packet_at`` keeps moving and every resume is counted),
    but our packets never reach it — a token renewal sent to check gets
    no answer. Forgetting the session now would close it locally while
    the radio still holds it, and the full recovery afterwards would
    need a fresh login plus a busy wait. The kept session survives to
    exhaustion instead, and the two-way check ran on every counted
    attempt.
    """
    clock = _VirtualClock()
    lc, mech, _events = _mor6378_lifecycle(clock, monkeypatch, max_recovery_attempts=3)
    lc._recovery_backoff_s = (0.0,)
    silent_from = clock.now
    back_at = silent_from + 30.0
    mech.kept_session_answers = False

    async def resume() -> None:
        raise ConnectionError("soft reconnect failed (fake)")

    def last_packet() -> float | None:
        # Silent, then inbound only: the radio transmits, we cannot tell
        # whether it hears us.
        return silent_from if clock.now < back_at else clock.now - 0.25

    mech.soft_reconnect_once = resume  # type: ignore[method-assign]
    monkeypatch.setattr(mech, "last_control_packet_at", last_packet)

    with pytest.raises(ConnectionError, match="Soft reconnect exhausted"):
        await lc.soft_reconnect()

    assert mech.probe_calls == 3
    assert mech.forget_calls == 0
    assert mech.release_calls == 1


async def test_probe_error_counts_as_no_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A two-way probe that itself fails keeps the session too.

    The control transport may be torn down under the check; that error
    proves nothing about the path, so the attempt is counted and
    retried instead of giving the kept session up.
    """
    clock = _VirtualClock()
    lc, mech, _events = _mor6378_lifecycle(clock, monkeypatch, max_recovery_attempts=3)
    lc._recovery_backoff_s = (0.0,)
    silent_from = clock.now
    back_at = silent_from + 30.0
    calls = 0

    async def _boom() -> bool:
        nonlocal calls
        calls += 1
        raise OSError("control transport gone")

    async def resume() -> None:
        raise ConnectionError("soft reconnect failed (fake)")

    def last_packet() -> float | None:
        return silent_from if clock.now < back_at else clock.now - 0.25

    mech.probe_kept_session = _boom  # type: ignore[method-assign]
    mech.soft_reconnect_once = resume  # type: ignore[method-assign]
    monkeypatch.setattr(mech, "last_control_packet_at", last_packet)

    with pytest.raises(ConnectionError, match="Soft reconnect exhausted"):
        await lc.soft_reconnect()

    assert calls == 3
    assert mech.forget_calls == 0
    assert mech.release_calls == 1


async def test_a_control_channel_that_drops_again_keeps_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-6716: a release the radio cannot hear would leave it holding on."""
    clock = _VirtualClock()
    lc, mech, _events = _mor6378_lifecycle(clock, monkeypatch, max_recovery_attempts=3)
    lc._recovery_backoff_s = (0.0,)
    silent_from = clock.now
    heard = [silent_from]

    async def resume() -> None:
        mech.soft_reconnect_calls += 1
        if mech.soft_reconnect_calls == 12:
            heard.append(clock.now - 0.25)  # a reply as this resume ends
        if mech.soft_reconnect_calls == 13:
            heard.append(clock.now - 0.25)  # one more as the next one starts
            clock.now += 10.0  # and silent again while it runs
        raise ConnectionError("soft reconnect failed (fake)")

    mech.soft_reconnect_once = resume  # type: ignore[method-assign]
    monkeypatch.setattr(mech, "last_control_packet_at", lambda: heard[-1])

    with pytest.raises(ConnectionError, match="Soft reconnect exhausted"):
        await lc.soft_reconnect()

    assert mech.soft_reconnect_calls > 13
    assert mech.forget_calls == 0


async def test_recovery_busy_wait_is_cut_for_a_release_owed_at_quit() -> None:
    """MOR-6465: the quit drain does not wait out a busy refusal's cooldown."""
    mech = FakeMechanism()
    lc = CoreRadioSessionLifecycle(mech, max_recovery_attempts=2)
    logins = 0

    async def _busy_once() -> None:
        nonlocal logins
        logins += 1
        if logins == 1:
            raise RadioSessionBusyError("busy")

    mech.soft_reconnect_once = _busy_once  # type: ignore[method-assign]
    recovery = asyncio.ensure_future(lc.soft_reconnect())
    await asyncio.wait_for(lc.startup_busy_hold_event.wait(), timeout=10.0)

    lc.reconnect_pause.cut()  # what ``reopen_release_link`` does
    await asyncio.wait_for(recovery, timeout=10.0)

    assert logins == 2
    assert lc.state is LifecycleState.CONNECTED


async def _parked_busy_wait(
    lc: CoreRadioSessionLifecycle, monkeypatch: pytest.MonkeyPatch
) -> asyncio.Event:
    """Hold the lifecycle in its busy wait until the caller cancels it."""
    parked = asyncio.Event()

    async def _park(_cooldown: float) -> None:
        parked.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(lc, "_busy_cooldown_wait", _park)
    return parked


async def test_connect_during_recovery_busy_wait_sends_no_second_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Power-on or Retry during the data-path wait must not start a second loop."""
    from rigplane.radio import IcomRadio

    radio = IcomRadio("127.0.0.1", model="IC-7610")
    lc, mech, _events = _mor6378_lifecycle(
        _VirtualClock(), monkeypatch, max_recovery_attempts=3
    )
    radio._session_lifecycle = lc
    parked = await _parked_busy_wait(lc, monkeypatch)

    async def _busy_soft_reconnect() -> None:
        raise RadioSessionBusyError("busy")

    mech.soft_reconnect_once = _busy_soft_reconnect  # type: ignore[method-assign]
    recovery = asyncio.ensure_future(lc.soft_reconnect())
    await asyncio.wait_for(parked.wait(), timeout=10.0)

    await asyncio.wait_for(radio.connect(), timeout=10.0)
    assert mech.connect_calls == 0
    assert not radio.connected and not recovery.done()

    recovery.cancel()
    await asyncio.wait({recovery})


async def test_second_connect_during_reconnect_task_wait_sends_no_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Power-on during the reconnect task's wait answers at once, no login."""
    from rigplane.radio import IcomRadio

    radio = IcomRadio("127.0.0.1", model="IC-7610")
    lc, mech, _events = _mor6378_lifecycle(_VirtualClock(), monkeypatch)
    radio._session_lifecycle = lc
    lc._connected_once = True
    parked = await _parked_busy_wait(lc, monkeypatch)
    mech.queue_busy_reject()

    async def _automatic() -> None:
        radio._reconnect_task = asyncio.current_task()
        await radio.connect()

    first = asyncio.ensure_future(_automatic())
    await asyncio.wait_for(parked.wait(), timeout=10.0)
    await asyncio.wait_for(radio.connect(), timeout=10.0)
    assert mech.connect_calls == 1
    assert not radio.connected and not first.done()
    assert lc._reconnect_loop_caller is True

    first.cancel()
    await asyncio.wait({first})
