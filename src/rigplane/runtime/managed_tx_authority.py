from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass, field, replace
from enum import StrEnum
from functools import partial
from typing import Any, Protocol

from rigplane.core.command_dispatch import DescriptorTxPolicy, command_descriptor
from rigplane.core.state_pipeline_contracts import CommandIntent
from rigplane.runtime.computer_sound_data import ComputerSoundData
from rigplane.runtime.controller_authority import (
    ControllerAuthority,
    ControllerError,
    ControllerTicket,
)
from rigplane.runtime.managed_tx_config import (
    ManagedTxTotConfig,
    ManagedTxTotConfigStore,
)
from rigplane.runtime.managed_tx_effect_lane import ManagedTxEffectLane, WriteCheck
from rigplane.runtime.managed_tx_fence import (
    TxAbortFence,
    TxAbortResult,
    TxAbortToken,
)
from rigplane.runtime.managed_tx_state import (
    COMPUTER_SOUND_NEEDS_DATA_ON_NOTICE,
    AbortOperation,
    ActuationDiagnostic,
    ActuationOperation,
    ActuationResult,
    ActuationSettled,
    EffectToken,
    RELEASE_UNCONFIRMED_NOTICE,
    ForceOff,
    ManagedTxEffect,
    ManagedTxEvent,
    ManagedTxIntent,
    ManagedTxIntentKind,
    ManagedTxOutcome,
    ManagedTxRefusalReason,
    ManagedTxState,
    ManagedTxTransition,
    PttDown,
    PttUp,
    RADIO_NOT_TRANSMITTING_LAST_ERROR,
    TX_STATE_UNKNOWN_LAST_ERROR,
    ReleaseGivenUp,
    RetryForceReceive,
    TransmitOn,
    reduce_managed_tx,
)
from rigplane.runtime.tx_interlock import RECEIVE_ONLY_REASON_CODE, RfState

logger = logging.getLogger(__name__)

ManagedTxChangeListener = Callable[[], None]


@dataclass(eq=False, slots=True)
class TxChannel:
    """One connection that can key as ``owner``; compared by identity."""

    owner: str
    #: A rigctl channel: a sibling's ``T 0`` does not end what it keyed.
    cat: bool = False
    #: Set once the transport is gone; its keys no longer count.
    closed: asyncio.Event | None = None


@dataclass(eq=False, slots=True)
class TxKey:
    """A received key, registered in the abort fence until it is admitted."""

    channel: TxChannel
    token: TxAbortToken = field(init=False)
    provider_generation: int | None
    expires_at_monotonic: float | None
    connection_generation: object | None
    #: The refusal, when the controller did not admit the frame's sender.
    ticket: ControllerTicket | ControllerError | None
    #: Its owner released after it was received.
    superseded: bool = False
    worker: asyncio.Task[Any] | None = None


class RadioTxProbe(Protocol):
    """The radio's PTT readback, as the composition observes it (MOR-3537)."""

    def radio_tx_since(self, since: float) -> bool:
        """Whether the radio reported TX in an observation newer than ``since``."""
        ...

    def radio_rx_since(self, since: float) -> bool:
        """Whether the radio reported RX in an observation newer than ``since``.

        The MOR-5433 accepted-but-silent verdict's readback leg: strictly
        receive, never unknown or stale. A probe without this leg (a radio
        that reports no TX state) yields no verdict; the authority calls
        it through ``getattr`` so such probes stay silent.
        """
        ...

    def tx_readback_supported(self) -> bool:
        """Whether the profile declares a TX-state readback at all.

        Optional on a probe: absent reads as supported (a probe that can
        answer the two legs above). A radio whose profile declares no
        TX-state observation (X6100, TX-500) returns ``False`` here, from
        the profile capability — never from a model name.
        """
        ...


# The refusal code for a TX start while the radio reports TX and Core holds
# and owes none (MOR-3537). One code whoever keyed the radio (MOR-3921).
RADIO_TX_REFUSAL = "radio_tx_unowned"


class _Wakeup(Protocol):
    async def wait_until(self, deadline: float | None) -> None: ...

    def wake(self) -> None: ...


class _EventWakeup:
    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._event = asyncio.Event()

    async def wait_until(self, deadline: float | None) -> None:
        event = self._event
        if deadline is None:
            await event.wait()
        else:
            timeout = max(0.0, deadline - self._clock())
            if timeout:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(event.wait(), timeout)
        if self._event is event:
            self._event = asyncio.Event()

    def wake(self) -> None:
        self._event.set()


class RadioTxReading(StrEnum):
    """What the radio's PTT readback says about the time after a command."""

    RECEIVE = "receive"
    TRANSMIT = "transmit"
    #: The radio can report its TX state but has not done so since.
    NO_ANSWER = "no_answer"
    #: The profile declares no TX readback, or it cannot be read here.
    UNAVAILABLE = "unavailable"


class ReleaseVerdict(StrEnum):
    CONFIRMED = "confirmed"
    STILL_TRANSMITTING = "still_transmitting"
    UNVERIFIED = "unverified"


@dataclass(frozen=True, slots=True)
class ReleaseRecord:
    """The outcome of the settled release's readback window (MOR-6459).

    ``reading`` is ``None`` when a new key came before the check, so that the
    radio's state no longer says anything about this release. A record only
    reports: it never sends, refuses or blocks anything.
    """

    attempt_id: str
    result: ActuationResult
    reading: RadioTxReading | None

    @property
    def verdict(self) -> ReleaseVerdict:
        if self.reading is RadioTxReading.RECEIVE:
            return ReleaseVerdict.CONFIRMED
        if self.reading is RadioTxReading.TRANSMIT:
            return ReleaseVerdict.STILL_TRANSMITTING
        return ReleaseVerdict.UNVERIFIED


@dataclass(frozen=True, slots=True)
class ManagedTxProjection:
    state: ManagedTxState
    configured_tot_seconds: float | None
    remaining_tot_seconds: float | None
    provider_generation: int | None
    #: ``None`` before the first release and until the last one is checked.
    last_release: ReleaseRecord | None = None


_SubmissionCompletion = asyncio.Task[
    tuple[ManagedTxTransition, ActuationSettled | None]
]


@dataclass(frozen=True, slots=True)
class ManagedTxSubmission:
    """Accepted or rejected intent plus its separately owned actuation result."""

    transition: ManagedTxTransition
    _completion: _SubmissionCompletion

    @property
    def outcome(self) -> ManagedTxOutcome:
        return self.transition.outcome

    @property
    def settlement_done(self) -> bool:
        return self._completion.done()

    @property
    def pending_release(self) -> bool:
        """Release debt was admitted without an available provider effect."""
        return (
            self.outcome is ManagedTxOutcome.ACCEPTED
            and self.transition.state.release_required
            and not self.transition.effects
        )

    async def wait_settlement(self) -> ActuationSettled | None:
        """Join provider settlement without transferring cancellation ownership."""
        _transition, settlement = await asyncio.shield(self._completion)
        return settlement


class ShutdownResult(StrEnum):
    DRAINED = "drained"
    TERMINATED = "terminated"


_ProviderRetirement = Callable[[int], Awaitable[None]]

# Defaults of ManagedTxAuthority's attempt_timeout_seconds and
# retry_delay_seconds.
ATTEMPT_TIMEOUT_S: float = 3.0
RETRY_DELAY_S: float = 1.0

# Upper bound for one admitted owner-specific TX audio push
# (``owned_tx_submission``). A stuck push must never hold the
# keying-exclusion lock, so the caller's body is cancelled (TimeoutError)
# once the budget expires.
TX_SUBMISSION_BUDGET_S: float = 0.25

#: What a drained TOT cut leaves in ``ManagedTxState.last_error`` (MOR-4978).
#: A plain code, not a sentence: the API already serves the field as a string
#: and the UI already renders a non-null one as the TX fault.
TOT_EXPIRED_LAST_ERROR = "tot_expired"

#: MOR-6189: how long a radio that answers reads is sent PTT-off without any
#: attempt being confirmed before the repeats end. A silent radio does not
#: spend it: it is retried until it answers (MOR-2860).
RELEASE_CONFIRM_BOUND_S: float = 5.0

#: A radio that has reported no PTT reading for this long is silent. Longer
#: than a slow poll cycle (rigctld: 2 s of pause plus every read before ``t``).
#: It only decides when the bound starts over; giving up always takes a
#: reading newer than the whole bound.
RELEASE_SILENCE_S: float = 5.0

#: Delay after an accepted key before the accepted-but-silent verdict reads
#: the existing readback (MOR-5433). Long enough for the regular TX-state
#: observation (Yaesu polls PTT at 5 Hz; Icom answers 0x1C and transceive
#: traffic) to arrive, short enough to tell the operator promptly.
NOT_TRANSMITTING_CHECK_DELAY_S: float = 1.0

#: Delay after a settled release before the same readback says how it ended
#: (MOR-6459); the same wait for the same observation.
RELEASE_CHECK_DELAY_S: float = NOT_TRANSMITTING_CHECK_DELAY_S


def _log_release_attempt(settled: ActuationSettled) -> None:
    """Log one settled FORCE_RECEIVE; an UNCERTAIN one also warns (MOR-2860)."""
    attempt = settled.token.attempt_id
    logger.info(
        "managed TX release attempt %s: force_receive %s",
        attempt,
        settled.result.value,
    )
    if settled.result is ActuationResult.UNCERTAIN:
        logger.warning(
            "managed TX release attempt %s: force_receive not confirmed (%s)",
            attempt,
            settled.error or settled.result.value,
        )


class ManagedTxAuthority:
    def __init__(
        self,
        lane: ManagedTxEffectLane,
        config_store: ManagedTxTotConfigStore,
        abort_fence: TxAbortFence,
        *,
        provider_generation: int | None,
        clock: Callable[[], float] | None = None,
        wakeup: _Wakeup | None = None,
        attempt_timeout_seconds: float = ATTEMPT_TIMEOUT_S,
        retry_delay_seconds: float = RETRY_DELAY_S,
        radio_tx: RadioTxProbe | None = None,
        release_readback_is_current: Callable[[int], bool] | None = None,
        control_rf_state_since: Callable[[float], RfState] | None = None,
        is_receive_only: bool = False,
        computer_sound: ComputerSoundData | None = None,
    ) -> None:
        if not 0 < attempt_timeout_seconds < float("inf") or not 0 < (
            retry_delay_seconds
        ) < float("inf"):
            raise ValueError("managed TX timeouts must be positive")
        if provider_generation is not None and provider_generation < 0:
            raise ValueError("provider generation must be non-negative")
        self._lane = lane
        self._config_store = config_store
        self._abort_fence = abort_fence
        self._pending_abort_cleanup: list[Coroutine[Any, Any, TxAbortResult]] = []
        self._abort_cleanup: set[asyncio.Task[TxAbortResult]] = set()
        self._settlement_tasks: set[_SubmissionCompletion] = set()
        self._clock = clock or time.monotonic
        self._wakeup = wakeup or _EventWakeup(self._clock)
        self._attempt_timeout = attempt_timeout_seconds
        self._retry_delay = retry_delay_seconds
        self._lock = asyncio.Lock()
        self._provider_retiring = False
        # Serializes an admitted owner-specific TX audio push
        # (``owned_tx_submission``) and the ``before_on`` keying preparation
        # against every Core-client keying transition. Lock order is this
        # lock BEFORE ``self._lock`` (only ``_begin_positive_operation`` takes
        # both); unkeying, settlement, scheduler and shutdown never take it.
        self._tx_admission_lock = asyncio.Lock()
        self._state = ManagedTxState()
        self._change_listeners: set[ManagedTxChangeListener] = set()
        self._provider_generation = provider_generation
        self._generation_high_water = (
            provider_generation if provider_generation is not None else -1
        )
        self._attempt = 0
        self._retry_due: float | None = None
        # MOR-5433: one-shot due for the accepted-but-silent verdict, armed
        # when an accepted key settles and read by the existing scheduler.
        self._not_transmitting_due: float | None = None
        # The accepted key command's clock reading, stamped when the
        # accepted settlement is processed; readback older than this is
        # stale for the verdict even when newer than the key request.
        self._not_transmitting_since: float | None = None
        # MOR-6459: pending release diagnostic, settlement time and provider.
        self._release_check: tuple[ActuationDiagnostic, float, int | None] | None = None
        self._last_release: ReleaseRecord | None = None
        self._release_readback_is_current = release_readback_is_current
        self._release_drained = asyncio.Event()
        self._release_drained.set()
        self._shutting_down = False
        self._shutdown_requested = False
        self._terminated = False
        self._shutdown_termination: asyncio.Event | None = None
        self._shutdown_task: asyncio.Task[ShutdownResult] | None = None
        self._provider_unavailable_task: asyncio.Task[None] | None = None
        self._closing = False
        self._closed = False
        self._controller: ControllerAuthority | None = None
        self._controller_effects: dict[EffectToken, ControllerTicket] = {}
        # Owner of a latched TRANSMIT intent (MOR-3534): the controller session
        # that sent transmit_on, or None for a sessionless one.
        self._transmit_owner: str | None = None
        # The key that started the current PTT transmission and the effect
        # epoch it was admitted with; stale once either moved on.
        self._started_by: tuple[TxKey, int] | None = None
        self._on_write: tuple[EffectToken, WriteCheck] | None = None
        # MOR-3537: the radio's PTT readback, and the clock reading at which
        # Core's own TX last ended. A TX the radio reports after that refuses
        # every TX start; it never blocks force_off.
        self._radio_tx = radio_tx
        # Keep admission and the release retry bound on the same RF projection
        # as the other control paths. Verdicts use the stricter radio_tx probe.
        self._control_rf_state_since = control_rf_state_since
        # Whether the radio's profile forbids transmit (MOR-7010), read once
        # from the composition at build time: the admission refusal below.
        self._is_receive_only = bool(is_receive_only)
        # The computer-sound DATA switch (MOR-4822), built by the
        # composition from its actuator and state store; None without one.
        self._computer_sound = computer_sound
        # When an owed DATA restore may run; armed only on a clean state.
        self._computer_sound_restore_due: float | None = None
        self._computer_sound_restore_task: asyncio.Task[None] | None = None
        self._computer_sound_restore_attempts = 0
        self._idle_since = float("-inf")
        # MOR-6189: since when the radio has answered while a release is owed.
        self._release_answering_since: float | None = None
        # Whether the last attempt of the owed release was sent at all.
        self._release_delivered = False
        self._scheduler_task = asyncio.create_task(self._scheduler())

    def bind_controller(self, controller: ControllerAuthority) -> None:
        if self._controller is not None and self._controller is not controller:
            raise RuntimeError("managed TX controller is already bound")
        self._controller = controller

    def controller_quiescent(self) -> bool:
        """Positive safety proof for a controlling-seat handoff, without awaits."""
        return bool(
            self._provider_generation is not None
            and not (
                self._closing
                or self._closed
                or self._provider_retiring
                or self._shutdown_requested
                or self._shutting_down
                or self._terminated
            )
            and self._state_is_clean_locked()
            and not self._pending_settlements_locked()
            and not self._pending_abort_cleanup
            and not self._abort_cleanup
        )

    async def ptt_down(self, owner: str) -> ManagedTxOutcome:
        """Compatibility helper which deliberately drains provider settlement."""
        submission = await self.submit_ptt(True, owner)
        await submission.wait_settlement()
        return submission.outcome

    async def ptt_up(self, owner: str) -> ManagedTxOutcome:
        """Compatibility helper which deliberately drains provider settlement."""
        submission = await self.submit_ptt(False, owner)
        await submission.wait_settlement()
        return submission.outcome

    async def submit_ptt(
        self,
        on: bool,
        owner: str,
        *,
        ready: asyncio.Future[Any] | None = None,
        expires_at_monotonic: float | None = None,
    ) -> ManagedTxSubmission:
        """Return admission after starting the authority-owned submission."""
        return await self.start_ptt_submission(
            on,
            owner,
            ready=ready,
            expires_at_monotonic=expires_at_monotonic,
        )

    def start_ptt_submission(
        self,
        on: bool,
        owner: str,
        *,
        ready: asyncio.Future[Any] | None = None,
        expires_at_monotonic: float | None = None,
        before_on: Callable[[], Awaitable[bool]] | None = None,
        channel: TxChannel | None = None,
        key: TxKey | None = None,
    ) -> asyncio.Task[ManagedTxSubmission]:
        """Start one managed key, or release at once.

        A release takes effect before this returns (:meth:`_release_ptt`);
        the returned task only hands out its receipt, so cancelling it leaves
        the release in flight.

        A key continues ``key``, which its ingress registered with
        :meth:`receive_key` when the frame arrived; without one it counts as
        received now.

        ``before_on`` (MOR-3821, spec 7.3a) runs inside the admitted key:
        after the intent commits to ``PTT(owner)`` and before the PTT_ON
        effect is dispatched, bounded by the attempt timeout. It must
        return ``True``; anything else —
        a falsy return, an exception, a timeout — takes the existing "ON
        rejected before effect" path (intent back to RX, release debt,
        scheduled ``force_receive``), with no RF effect and a rejection
        for the requester. Only a key-down takes it: an unkey with a hook
        is a programming error (``ValueError``).
        """
        if before_on is not None and not on:
            raise ValueError("before_on applies only to a key-down")
        if not on:
            return self._start_release(channel or TxChannel(owner))
        started = asyncio.get_running_loop().create_future()
        worker, admitted = self._begin_positive_operation(
            "ptt_down",
            owner,
            ready=ready,
            started=started,
            expires_at_monotonic=expires_at_monotonic,
            before_on=before_on,
            channel=channel,
            key=key,
        )
        return self._publish_started_submission(worker, admitted, started)

    def receive_key(
        self,
        channel: TxChannel,
        *,
        expires_at_monotonic: float | None = None,
        connection_generation: object | None = None,
    ) -> TxKey:
        """Register a key the moment its frame is received (MOR-6862).

        From here on every release of the owner and every forced release
        cancels it, wherever the frame still waits. Nothing is decided yet:
        the key is admitted or refused through :meth:`start_ptt_submission`,
        or given back with :meth:`drop_key`.
        """
        ticket: ControllerTicket | ControllerError | None = None
        if self._controller is not None:
            try:
                ticket = self._controller.capture()
            except ControllerError as refusal:
                ticket = refusal
        key = TxKey(
            channel,
            self._provider_generation,
            expires_at_monotonic,
            connection_generation,
            ticket,
        )
        key.token = self._abort_fence.issue(key)
        self._abort_fence.register(key.token, lambda: None, scope=channel.owner)
        return key

    def drop_key(self, key: TxKey) -> None:
        """Give back a received key that will not be submitted."""
        self._abort_fence.remove(key.token)

    def key_is_registered(self, key: TxKey) -> bool:
        return self._abort_fence.is_registered(key.token)

    def receive_work(self) -> Callable[[], bool]:
        """Mark the receipt of a CW or tune frame.

        The returned check turns false with the next forced release, and with
        the close of a connection that transmits, which also stops such work
        already running. Work has no owner: a plain release does not touch it.
        """
        return partial(self._abort_fence.is_work_current, self._abort_fence.issue())

    def _is_past(self, limit: float | None) -> bool:
        return limit is not None and self._clock() >= limit

    def _key_is_live(self, key: TxKey) -> bool:
        closed, worker = key.channel.closed, key.worker
        return (
            self._abort_fence.is_registered(key.token)
            and not self._is_past(key.expires_at_monotonic)
            and (closed is None or not closed.is_set())
            and (worker is None or not (worker.done() or worker.cancelling()))
        )

    def _live_cat_keys(self, owner: str) -> list[TxKey]:
        return [
            token.key
            for token in self._abort_fence.registered(owner)
            if isinstance(token.key, TxKey)
            and token.key.channel.cat
            and self._key_is_live(token.key)
        ]

    def _transmitting_key(self, owner: str) -> TxKey | None:
        """The key that started ``owner``'s current PTT transmission."""
        if self._started_by is None or not self._key_intact_locked(owner):
            return None
        key, epoch = self._started_by
        return key if epoch == self._state.effect_epoch else None

    def sibling_cat_key(self, channel: TxChannel) -> bool:
        """Whether another CAT channel of the owner keys or is about to."""
        current = self._transmitting_key(channel.owner)
        keys = self._live_cat_keys(channel.owner)
        if current is not None and current.channel.cat:
            keys.append(current)
        return any(key.channel is not channel for key in keys)

    def _release_spares(self, channel: TxChannel) -> bool:
        """Whether a release from ``channel`` leaves the transmission alone.

        Only a CAT release can: it never ends what another CAT channel keyed,
        and while a CAT key of the owner waits it cancels that key instead. A
        transmission begins with its written ON; until then it is a waiting key.
        """
        current = self._transmitting_key(channel.owner)
        if not channel.cat or current is None or current.channel is channel:
            return False
        if self._on_waits():
            return False
        return current.channel.cat or bool(self._live_cat_keys(channel.owner))

    def _start_release(self, channel: TxChannel) -> asyncio.Task[ManagedTxSubmission]:
        receipt: ManagedTxSubmission | None = None
        error: RuntimeError | None = None
        try:
            receipt = self._release_ptt(channel)
        except RuntimeError as exc:  # closed or shutting down
            error = exc

        async def submit() -> ManagedTxSubmission:
            if receipt is None:
                assert error is not None
                raise error
            return receipt

        submission = asyncio.create_task(submit())
        submission.add_done_callback(
            lambda task: None if task.cancelled() else task.exception()
        )
        return submission

    def _release_ptt(self, channel: TxChannel) -> ManagedTxSubmission:
        """Release at once: cancel older keys, end the transmission if allowed.

        Synchronous on purpose, and safe without ``self._lock``: no block
        under that lock contains an await, so a call on the event loop never
        lands inside one (``tests/test_tx_release_order.py`` pins that).
        """
        if type(channel.owner) is not str:
            raise TypeError("PTT requires a bool and a builtin str owner")
        if not channel.owner:
            raise ValueError("PTT intent requires an owner token")
        spares = self._release_spares(channel)
        for token in self._abort_fence.registered(channel.owner):
            if isinstance(token.key, TxKey):
                token.key.superseded = True
        self.cancel_received(channel.owner)
        self._require_ingress_open_locked(release=True)
        if spares:
            holder = self._transmitting_key(channel.owner)
            if holder is not None and holder.channel.cat:
                transition = ManagedTxTransition(
                    self._state,
                    ManagedTxOutcome.REJECTED,
                    reason=ManagedTxRefusalReason.TX_HELD_BY_OTHER,
                )
            else:  # it cancelled a waiting key over the window's transmission
                transition = ManagedTxTransition(self._state, ManagedTxOutcome.ACCEPTED)
        else:
            if (current := self._transmitting_key(channel.owner)) is not None:
                current.superseded = True
            ended, _full_force = self._transition_locked("ptt_up", channel.owner)
            transition = ended or ManagedTxTransition(
                self._state, ManagedTxOutcome.REJECTED
            )
            self._wakeup.wake()
        return ManagedTxSubmission(
            transition, self._start_release_effects(transition, full_force=False)
        )

    def _start_release_effects(
        self, transition: ManagedTxTransition, *, full_force: bool
    ) -> _SubmissionCompletion:
        """Write a committed release in a task no caller can cancel."""

        async def run() -> tuple[ManagedTxTransition, ActuationSettled | None]:
            try:
                return transition, await self._execute(
                    transition.effects, full_force=full_force
                )
            except Exception as exc:
                logger.exception("managed TX release failed; it will be repeated")
                settled = None
                async with self._lock:
                    for effect in transition.effects:
                        settled = ActuationSettled(
                            effect.token,
                            effect.operation,
                            ActuationResult.UNCERTAIN,
                            repr(exc),
                        )
                        self._reduce_locked(settled)
                    self._refresh_retry_locked()
                    self._wakeup.wake()
                return transition, settled

        worker = asyncio.create_task(run())
        self._own_submission(worker)
        return worker

    def _publish_started_submission(
        self,
        worker: _SubmissionCompletion,
        admitted: asyncio.Future[ManagedTxTransition],
        started: asyncio.Future[None],
    ) -> asyncio.Task[ManagedTxSubmission]:
        """Publish admission while retaining authority ownership of settlement."""

        async def submit() -> ManagedTxSubmission:
            if not started.done():
                started.set_result(None)
            try:
                transition = await asyncio.shield(admitted)
            except asyncio.CancelledError:
                worker.cancel()
                await self._drain_cancelled(worker)
                raise
            return ManagedTxSubmission(transition, worker)

        submission = asyncio.create_task(submit())

        def own_submission(task: asyncio.Task[ManagedTxSubmission]) -> None:
            if task.cancelled():
                worker.cancel()
            else:
                task.exception()

        submission.add_done_callback(own_submission)
        return submission

    def _begin_positive_operation(
        self,
        action: str,
        owner: str | None,
        *,
        ready: asyncio.Future[Any] | None,
        started: asyncio.Future[None] | None = None,
        expires_at_monotonic: float | None = None,
        before_on: Callable[[], Awaitable[bool]] | None = None,
        channel: TxChannel | None = None,
        key: TxKey | None = None,
    ) -> tuple[_SubmissionCompletion, asyncio.Future[ManagedTxTransition]]:
        """Register one cancellable positive transition before it can admit."""
        if action not in ("ptt_down", "transmit_on"):
            raise ValueError("positive managed TX action is invalid")
        controller_ticket = None
        if self._controller is not None:
            received = None if key is None else key.ticket
            if isinstance(received, ControllerError):
                raise received
            controller_ticket = received or self._controller.capture()
            self._controller.validate_positive(controller_ticket)
            if controller_ticket.remote and (
                action != "ptt_down" or controller_ticket.session_id != owner
            ):
                raise ControllerError("controller_tx_unsupported")
            if controller_ticket.tx_owner is not None:
                # A session keys only as itself; its latched transmit_on is
                # owned by the session too.
                if action == "transmit_on":
                    owner = controller_ticket.tx_owner
                elif owner != controller_ticket.tx_owner:
                    raise ControllerError("controller_tx_unsupported")
        if action == "ptt_down":
            if type(owner) is not str:
                raise TypeError("PTT requires a builtin str owner")
            if not owner:
                raise ValueError("PTT intent requires an owner token")
        if ready is not None and not isinstance(ready, asyncio.Future):
            raise TypeError("positive TX readiness must be an existing Future or Task")
        if action == "ptt_down" and key is None:
            assert owner is not None
            key = self.receive_key(
                channel or TxChannel(owner),
                expires_at_monotonic=expires_at_monotonic,
            )
        if key is None:
            token = self._abort_fence.issue()
            generation = self._provider_generation
            channel_closed = None
        else:
            token = key.token
            generation = key.provider_generation
            channel_closed = key.channel.closed
            if expires_at_monotonic is None:
                expires_at_monotonic = key.expires_at_monotonic

        admitted: asyncio.Future[ManagedTxTransition] = (
            asyncio.get_running_loop().create_future()
        )

        async def run() -> tuple[ManagedTxTransition, ActuationSettled | None]:
            execution: asyncio.Task[ActuationSettled | None] | None = None
            try:
                if started is not None:
                    await asyncio.wait((started,))
                if ready is not None:
                    await asyncio.wait((ready,))
                # The admission lock is taken BEFORE ``self._lock`` so an
                # admitted frame's push and this keying transition can never
                # interleave.
                async with self._tx_admission_lock:
                    async with self._lock:
                        self._require_ingress_open_locked()
                        if self._provider_retiring:
                            raise RuntimeError("managed TX provider is retiring")
                        if controller_ticket is not None:
                            controller_ticket.authority.validate_positive(
                                controller_ticket
                            )
                        if not (
                            self._provider_generation == generation
                            and self._abort_fence.is_current(token)
                            and self._abort_fence.remove(token)
                            and (channel_closed is None or not channel_closed.is_set())
                        ):
                            return ManagedTxTransition(
                                self._state, ManagedTxOutcome.REJECTED
                            ), None
                        if self._is_past(expires_at_monotonic):
                            return ManagedTxTransition(
                                self._state, ManagedTxOutcome.REJECTED
                            ), None
                        if (refusal := self._radio_tx_refusal_locked()) is not None:
                            # MOR-3537: never key over a TX the radio reports.
                            raise ControllerError(refusal, 409)
                        transition, full_force = self._transition_locked(action, owner)
                        if transition is None:
                            transition = ManagedTxTransition(
                                self._state,
                                ManagedTxOutcome.REJECTED,
                                reason=ManagedTxRefusalReason.AUTHORITY_UNAVAILABLE,
                            )
                        if key is not None and transition.effects:
                            self._started_by = (key, transition.state.effect_epoch)
                    try:
                        computer_sound_failed = await self._prepare_computer_sound(
                            generation=generation,
                            token=token,
                            channel_closed=channel_closed,
                            expires_at_monotonic=expires_at_monotonic,
                        )
                    except asyncio.CancelledError:
                        # The key is cancelled while it switches DATA (a
                        # dropped submission cancels its worker): unwind the
                        # committed intent through the same rejection path
                        # as a cancelled ``before_on``, then propagate — the
                        # submission still ends cancelled, but nothing stays
                        # stranded.
                        async with self._lock:
                            on_effect = next(
                                (
                                    effect
                                    for effect in transition.effects
                                    if effect.operation
                                    in (
                                        ActuationOperation.PTT_ON,
                                        ActuationOperation.TRANSMIT_ON,
                                    )
                                ),
                                None,
                            )
                            intact = False
                            if (
                                on_effect is not None
                                and transition.outcome is ManagedTxOutcome.ACCEPTED
                            ):
                                if on_effect.operation is ActuationOperation.PTT_ON:
                                    intact = self._key_intact_locked(owner)
                                else:
                                    intact = (
                                        self._state.intent,
                                        self._state.effect_epoch,
                                    ) == (
                                        transition.state.intent,
                                        transition.state.effect_epoch,
                                    )
                            if intact:
                                assert on_effect is not None
                                self._reduce_locked(
                                    ActuationSettled(
                                        token=on_effect.token,
                                        operation=on_effect.operation,
                                        result=ActuationResult.REJECTED,
                                        error="computer-sound prepare cancelled",
                                    )
                                )
                                # The normal dispatch path refreshes the
                                # release retry inside _execute; this path
                                # never starts one, so refresh here.
                                self._refresh_retry_locked()
                                self._wakeup.wake()
                        raise
                    if (
                        before_on is not None
                        and transition.outcome is ManagedTxOutcome.ACCEPTED
                    ):
                        # The route-preparation hook runs WITHOUT ``self._lock``:
                        # it awaits routing writes whose admission takes it
                        # (spec 7.3a), so holding it would deadlock. It still
                        # holds ``_tx_admission_lock``: no rival key or audio
                        # push can interleave, only this lock's readers and
                        # writers (admission, snapshots, an unkey).
                        transition = await self._prepare_key_inside_admission(
                            transition, before_on, expires_at_monotonic
                        )
                    async with self._lock:
                        if transition.outcome is ManagedTxOutcome.ACCEPTED and (
                            self._state.intent,
                            self._state.effect_epoch,
                        ) != (
                            transition.state.intent,
                            transition.state.effect_epoch,
                        ):
                            # A release committed since the block above, while
                            # the hook ran or this one waited its turn for the
                            # lock: the stale ON must not dispatch. The
                            # teardown already settled, so report the
                            # rejection without further effects.
                            transition = ManagedTxTransition(
                                self._state, ManagedTxOutcome.REJECTED
                            )
                            execution = None
                        else:
                            self._wakeup.wake()
                            if controller_ticket is not None:
                                controller_effects = {
                                    effect.token: controller_ticket
                                    for effect in transition.effects
                                    if isinstance(effect, ManagedTxEffect)
                                    and effect.operation
                                    is not ActuationOperation.FORCE_RECEIVE
                                }
                                if controller_effects:
                                    self._controller_effects = controller_effects
                            execution = asyncio.create_task(
                                self._execute(
                                    transition.effects,
                                    full_force=full_force,
                                    expires_at_monotonic=expires_at_monotonic,
                                )
                            )
                        if not admitted.done():
                            admitted.set_result(transition)
                        if (
                            computer_sound_failed
                            and transition.outcome is ManagedTxOutcome.ACCEPTED
                        ):
                            # ACCEPTED here is still current: the stale branch
                            # above replaces it with REJECTED.
                            self._note_computer_sound_locked()
                        self._refresh_computer_sound_restore_locked()
                if execution is None:
                    return transition, None
                return transition, await asyncio.shield(execution)
            except asyncio.CancelledError:
                if execution is not None:
                    await self._drain_cancelled(execution)
                raise

        def finished(
            task: asyncio.Task[tuple[ManagedTxTransition, ActuationSettled | None]],
        ) -> None:
            self._abort_fence.remove(token)
            error = None if task.cancelled() else task.exception()
            if not admitted.done():
                if task.cancelled():
                    admitted.cancel()
                elif error is not None:
                    admitted.set_exception(error)
                else:
                    admitted.set_result(task.result()[0])

        worker = asyncio.create_task(run())
        self._own_submission(worker)
        worker.add_done_callback(finished)

        def cancel_pending() -> None:
            worker.cancel()

        if key is not None:
            # A key cancelled since its receipt stays cancelled: ``run`` finds
            # its token gone and refuses it.
            self._abort_fence.attach(token, cancel_pending)
            key.worker = worker
        else:
            self._abort_fence.register(token, cancel_pending, scope=owner)
        return worker, admitted

    def _key_intact_locked(self, owner: str | None) -> bool:
        """Whether the committed ``PTT(owner)`` intent still holds.

        No await between reads: call holding ``_lock`` after the
        route-preparation hook ran without it, to catch an unkey or
        force-off that committed meanwhile. A ``None`` owner never
        matches: only a ``PTT`` intent carries an owner token.
        """
        intent = self._state.intent
        return intent.kind is ManagedTxIntentKind.PTT and intent.owner_token == owner

    async def _prepare_key_inside_admission(
        self,
        transition: ManagedTxTransition,
        before_on: Callable[[], Awaitable[bool]],
        expires_at_monotonic: float | None = None,
    ) -> ManagedTxTransition:
        """Run the keying preparation inside the admitted key (spec 7.3a).

        Runs holding ``_tx_admission_lock`` but NOT ``_lock`` — the hook
        awaits routing writes whose admission takes it — after the
        admission block committed the intent to ``PTT(owner)`` (so no
        other owner can key meanwhile) and before the PTT_ON effect is
        dispatched. Bounded by the attempt timeout and the key's deadline;
        a hook the worker's own cancellation interrupts propagates as
        cancellation, anything
        else (a falsy return, an exception, a timeout) takes the existing
        "ON rejected before effect" path: the PTT_ON settlement is
        reduced as rejected (intent back to RX, release debt, scheduled
        ``force_receive``) and the admitted transition reports REJECTED.
        """
        on_effect = next(
            (
                effect
                for effect in transition.effects
                if effect.operation is ActuationOperation.PTT_ON
            ),
            None,
        )
        if on_effect is None:
            return transition
        owner = transition.state.intent.owner_token
        budget = self._attempt_timeout
        if expires_at_monotonic is not None:
            budget = min(budget, max(0.0, expires_at_monotonic - self._clock()))
        try:
            async with asyncio.timeout(budget):
                prepared = await before_on()
        except TimeoutError:
            error = "before_on timed out"
            prepared = False
        except asyncio.CancelledError:
            # The key is cancelled while it prepares (a dropped requester
            # cancels its submission): unwind the committed intent through
            # the same rejection path, then propagate — the submission
            # still ends cancelled, but nothing stays stranded.
            async with self._lock:
                if owner is not None and self._key_intact_locked(owner):
                    self._reduce_locked(
                        ActuationSettled(
                            token=on_effect.token,
                            operation=ActuationOperation.PTT_ON,
                            result=ActuationResult.REJECTED,
                            error="before_on cancelled",
                        )
                    )
                    # The normal dispatch path refreshes the release retry
                    # inside _execute; this path never starts one, so refresh
                    # here — otherwise the debt below would wait for an
                    # explicit force_off with no deadline scheduled.
                    self._refresh_retry_locked()
                    self._wakeup.wake()
            raise
        except Exception as exc:
            error = f"before_on raised {exc!r}"
            prepared = False
        else:
            error = "before_on reported failure"
        if prepared:
            return transition
        async with self._lock:
            if owner is None or not self._key_intact_locked(owner):
                # An unkey or force-off committed while the hook ran: the
                # teardown already settled, so report the rejection without
                # piling release debt onto the new state.
                return ManagedTxTransition(self._state, ManagedTxOutcome.REJECTED)
            rejected = self._reduce_locked(
                ActuationSettled(
                    token=on_effect.token,
                    operation=ActuationOperation.PTT_ON,
                    result=ActuationResult.REJECTED,
                    error=error,
                )
            )
        # The empty effect list still schedules the owed release retry
        # when ``_execute`` refreshes the retry.
        return ManagedTxTransition(rejected.state, ManagedTxOutcome.REJECTED)

    async def _prepare_computer_sound(
        self,
        *,
        generation: int | None,
        token: TxAbortToken,
        channel_closed: asyncio.Event | None,
        expires_at_monotonic: float | None,
    ) -> bool:
        """Switch DATA on for a key carrying the computer's sound (MOR-4822).

        Runs holding ``_tx_admission_lock`` but NOT ``_lock``: the switch
        awaits radio I/O, which ``_lock`` holders also await. A short
        read-only look under ``_lock`` first skips the preparation
        whenever the commit block above would refuse the key anyway — no
        ingress, a retiring provider, a revoked token, a closed channel,
        a past limit, an unclean state, or a radio TX report — so DATA is
        never changed under somebody else's transmission. Nothing is
        committed yet, so a release or a cancellation meanwhile simply
        revokes the token and the commit refuses the key.

        True means the switch failed and the accepted key must carry the
        notice; anything else (switched, nothing to do) reads False. A
        failed switch never refuses the key. Cancellation propagates and
        the recorded debt stays.
        """
        sound = self._computer_sound
        if sound is None:
            return False
        async with self._lock:
            willing = (
                not (self._closing or self._closed or self._terminated)
                and not (self._shutdown_requested or self._shutting_down)
                and not self._provider_retiring
                and generation is not None
                and self._provider_generation == generation
                and self._abort_fence.is_current(token)
                and (channel_closed is None or not channel_closed.is_set())
                and not self._is_past(expires_at_monotonic)
                and self._state_is_clean_locked()
                and self._radio_tx_refusal_locked() is None
            )
        if not willing:
            return False
        return not await sound.prepare()

    def _note_computer_sound_locked(self) -> None:
        """Notice-only verdict for a key whose DATA switch failed (MOR-4822).

        The key was accepted yet DATA could not be turned on for the
        computer's sound, so the voice may not go out. Same notice-only
        lifecycle as the other notices: it never unkeys, refuses or blocks
        anything, it survives the release that follows, and the next
        accepted key clears it in ``_on``.
        """
        state = self._state
        if state.intent.kind is ManagedTxIntentKind.RX or state.notice is not None:
            return
        self._state = replace(state, notice=COMPUTER_SOUND_NEEDS_DATA_ON_NOTICE)
        logger.warning(
            "managed TX key accepted but DATA could not be turned on for "
            "the computer's sound; leaving the key held (notice only)"
        )
        self._notify_changed_locked()

    def _refresh_computer_sound_restore_locked(self) -> None:
        """Arm (or disarm) the post-release DATA restore (MOR-4822).

        Armed when a DATA debt is owed and the state is clean — a release
        that just settled, a refused key that left the switch behind; the
        scheduler then starts one background restore. Disarmed whenever
        anything is held, owed or in flight, so the restore never fires
        mid-key; a committing new key disarms it through ``_reduce_locked``.
        """
        sound = self._computer_sound
        if sound is None:
            return
        if sound.restore_owed and self._state_is_clean_locked():
            task = self._computer_sound_restore_task
            if self._computer_sound_restore_due is None and (
                task is None or task.done()
            ):
                self._computer_sound_restore_due = (
                    self._clock() + RELEASE_CHECK_DELAY_S
                )
                self._wakeup.wake()
        else:
            self._computer_sound_restore_due = None

    def _computer_sound_tx_reported_locked(self) -> bool:
        """Whether the radio reads as transmitting (MOR-4822 restore gate).

        The same readback as the admission refusal, without its clean-state
        and receive-only legs: the caller already holds a clean state, and
        a receive-only radio never owes a DATA debt.
        """
        if self._control_rf_state_since is not None:
            return self._control_rf_state_since(self._idle_since) is RfState.TX
        return self._radio_tx is not None and self._radio_tx.radio_tx_since(
            self._idle_since
        )

    def _start_computer_sound_restore(self) -> None:
        """Start one background DATA restore; the scheduler never awaits it."""
        task = self._computer_sound_restore_task
        if task is not None and not task.done():
            return
        started = asyncio.create_task(self._restore_computer_sound())
        self._computer_sound_restore_task = started
        started.add_done_callback(self._forget_computer_sound_restore)

    def _forget_computer_sound_restore(self, task: asyncio.Task[None]) -> None:
        if self._computer_sound_restore_task is task:
            self._computer_sound_restore_task = None

    async def _restore_computer_sound(self) -> None:
        """Restore DATA after the release, one attempt per scheduler due.

        Never awaited by the scheduler or the release: the OFF went out
        before this runs, and releasing paths never wait on it. It holds
        ``_tx_admission_lock`` so no new key can commit under the check
        and the bounded write; a key that arrives meanwhile waits out the
        write instead of racing it.
        """
        sound = self._computer_sound
        if sound is None:
            return
        async with self._tx_admission_lock:
            async with self._lock:
                if not self._state_is_clean_locked():
                    return
                if self._provider_generation is None:
                    # The provider is gone; ``provider_available`` arms an
                    # attempt once it is back and the state is still clean.
                    return
                if self._computer_sound_tx_reported_locked():
                    self._computer_sound_restore_due = (
                        self._clock() + RELEASE_CHECK_DELAY_S
                    )
                    self._wakeup.wake()
                    return
            restored = await sound.restore()
            async with self._lock:
                if restored:
                    self._computer_sound_restore_attempts = 0
                else:
                    self._computer_sound_restore_attempts += 1
                    if self._computer_sound_restore_attempts >= 3:
                        sound.drop_debt()
                        self._computer_sound_restore_attempts = 0
                        logger.warning(
                            "managed TX DATA restore failed 3 times; "
                            "the debt is dropped"
                        )
                    else:
                        self._computer_sound_restore_due = (
                            self._clock() + RELEASE_CHECK_DELAY_S
                        )
                        self._wakeup.wake()

    async def _cancel_computer_sound_restore(self) -> None:
        """Cancel and join the background DATA restore; no leaked task."""
        task = self._computer_sound_restore_task
        self._computer_sound_restore_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _start_ptt_operation(
        self, on: bool, owner: str, *, ready: asyncio.Future[Any] | None = None
    ) -> _SubmissionCompletion:
        """Compatibility seam for internal pre-admission cancellation tests.

        Production ingress must use :meth:`submit_ptt`; this returns the private
        operation task which the abort fence may cancel before admission.
        """
        if type(on) is not bool or type(owner) is not str:
            raise TypeError("PTT requires a bool and a builtin str owner")
        if on:
            return self._begin_positive_operation("ptt_down", owner, ready=ready)[0]
        return self._release_ptt(TxChannel(owner))._completion

    def cancel_received(self, owner: str) -> None:
        """Cancel ``owner``'s received, not yet admitted keys; end nothing."""
        self._pending_abort_cleanup.append(self._abort_fence.cancel_scope(owner))
        self._start_abort_cleanup()

    def close_channel(self, channel: TxChannel) -> asyncio.Task[ManagedTxOutcome]:
        """Cancel the keys of a gone channel and end only what it keyed.

        In effect when this returns; the task only reports the outcome.
        """
        self._pending_abort_cleanup.append(
            self._abort_fence.cancel(
                tuple(
                    token
                    for token in self._abort_fence.registered(channel.owner)
                    if isinstance(token.key, TxKey) and token.key.channel is channel
                )
            )
        )
        self._start_abort_cleanup()
        current = self._transmitting_key(channel.owner)
        ends = current is not None and current.channel is channel
        return self._start_owner_end(channel.owner, ends=ends)

    def start_owner_disconnect(self, owner: str) -> asyncio.Task[ManagedTxOutcome]:
        """End everything ``owner`` keyed or is about to key.

        In effect when this returns; the task only reports the outcome.
        """
        self.cancel_received(owner)
        return self._start_owner_end(owner, ends=self.tx_holder_nowait() == owner)

    def _start_owner_end(
        self, owner: str, *, ends: bool
    ) -> asyncio.Task[ManagedTxOutcome]:
        """Force off for one owner's end, unless shutdown already owns that.

        The caller has cancelled the keys that end with it; unlike a forced
        release of everything this leaves the others registered. CW and tune
        work has no owner and is cancelled as well.
        """
        release: _SubmissionCompletion | None = None
        if ends and not (
            self._shutdown_requested
            or self._shutting_down
            or self._closing
            or self._closed
            or self._terminated
        ):
            transition = self._force_off_locked(everyone=False)
            self._wakeup.wake()
            release = self._start_release_effects(transition, full_force=True)

        async def report() -> ManagedTxOutcome:
            if release is None:
                return ManagedTxOutcome.REJECTED
            ended, _settlement = await asyncio.shield(release)
            return ended.outcome

        return asyncio.create_task(report())

    def _own_submission(self, task: _SubmissionCompletion) -> None:
        self._settlement_tasks.add(task)

        def finished(owned: _SubmissionCompletion) -> None:
            self._settlement_tasks.discard(owned)
            if not owned.cancelled():
                owned.exception()

        task.add_done_callback(finished)

    @staticmethod
    async def _drain_cancelled(task: asyncio.Task[Any]) -> None:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()

    async def transmit_on(self) -> ManagedTxOutcome:
        """Compatibility helper which deliberately drains provider settlement."""
        submission = await self.submit_transmit_on()
        await submission.wait_settlement()
        return submission.outcome

    async def force_off(self) -> ManagedTxOutcome:
        """Compatibility helper which deliberately drains provider settlement."""
        submission = await self.submit_force_off()
        await submission.wait_settlement()
        return submission.outcome

    async def submit_transmit_on(
        self,
        *,
        ready: asyncio.Future[Any] | None = None,
        expires_at_monotonic: float | None = None,
    ) -> ManagedTxSubmission:
        """Return the latched-ON admission separately from provider settlement."""
        return await self.start_transmit_on_submission(
            ready=ready, expires_at_monotonic=expires_at_monotonic
        )

    def start_transmit_on_submission(
        self,
        *,
        ready: asyncio.Future[Any] | None = None,
        expires_at_monotonic: float | None = None,
    ) -> asyncio.Task[ManagedTxSubmission]:
        """Install cancellable TRANSMIT_ON membership before queue insertion."""
        started = asyncio.get_running_loop().create_future()
        worker, admitted = self._begin_positive_operation(
            "transmit_on",
            None,
            ready=ready,
            started=started,
            expires_at_monotonic=expires_at_monotonic,
        )
        return self._publish_started_submission(worker, admitted, started)

    async def submit_force_off(self) -> ManagedTxSubmission:
        """Advance the abort fence and return before provider settlement."""
        return await self._submit_ingress("force_off")

    async def submit_release_ours(self) -> ManagedTxSubmission:
        """The release nobody asked for: PTT-off only if the TX may be ours.

        MOR-6200: a link loss, a quit, an ended session or lost audio must not
        cut a transmission RigPlane did not start. Queued keys and unsent CW
        are cancelled either way.
        """
        return await self._submit_ingress("release_ours")

    async def release_ours(self) -> ManagedTxOutcome:
        """:meth:`submit_release_ours`, drained like :meth:`force_off`."""
        submission = await self.submit_release_ours()
        await submission.wait_settlement()
        return submission.outcome

    async def admit_managed_write(self, intent: CommandIntent) -> bool:
        """Apply the sole managed-intent relay policy without altering ``intent``."""
        if not isinstance(intent, CommandIntent):
            raise TypeError("managed write admission requires a CommandIntent")
        descriptor = command_descriptor(intent.name)
        async with self._lock:
            managed_tx = self._state.intent.kind is not ManagedTxIntentKind.RX
            if not managed_tx:
                return True
            if descriptor is not None:
                if descriptor.tx_policy is DescriptorTxPolicy.ANTENNA_SWITCH:
                    return False
                if descriptor.tx_policy is DescriptorTxPolicy.TUNER_CONTROL:
                    value = intent.params.get("value")
                    return type(value) is int and value == 0
                return True
            if intent.name == "set_func" and intent.params.get("func") == "TUNER":
                return intent.params.get("on") is False
            return True

    def is_effect_current(
        self,
        token: EffectToken,
        operation: ActuationOperation | AbortOperation,
    ) -> bool:
        """Whether the effect still counts; read again at the write."""
        if operation is ActuationOperation.FORCE_RECEIVE:
            return not (self._closing or self._closed or self._terminated) and not (
                self._shutdown_termination is not None
                and self._shutdown_termination.is_set()
            )
        pending = self._state.pending_effect
        if isinstance(operation, AbortOperation):
            operation = ActuationOperation.FORCE_RECEIVE
        if operation is not ActuationOperation.FORCE_RECEIVE:
            if self._shutdown_requested or self._provider_retiring:
                return False
            if self._started_by is not None:
                key, epoch = self._started_by
                closed = key.channel.closed
                if epoch == token.effect_epoch and closed and closed.is_set():
                    # The close reached the transport; its release follows.
                    return False
            ticket = self._controller_effects.get(token)
            if ticket is None and self._controller is not None:
                if self._controller.mode == "remote":
                    return False
            if ticket is not None:
                try:
                    ticket.authority.validate_positive(ticket)
                except ControllerError:
                    return False
        return bool(
            not (self._closing or self._closed or self._terminated)
            and not (
                self._shutdown_termination is not None
                and self._shutdown_termination.is_set()
            )
            and self._provider_generation == token.provider_generation
            and pending is not None
            and pending.token == token
            and pending.operation is operation
        )

    def _write_check(self, effect: ManagedTxEffect, limit: float | None) -> WriteCheck:
        """``limit`` ends the time in which a key may be written."""
        holds = partial(self.is_effect_current, effect.token, effect.operation)
        check = WriteCheck(
            ready=lambda: not self._is_past(limit) and holds(), holds=holds
        )
        if effect.operation is not ActuationOperation.FORCE_RECEIVE:
            self._on_write = (effect.token, check)
        return check

    def _on_waits(self) -> bool:
        """Whether the current ON has not left for the radio yet."""
        pending = self._state.pending_effect
        if pending is None or pending.operation is ActuationOperation.FORCE_RECEIVE:
            return False
        token, check = self._on_write or (None, None)
        return check is None or token != pending.token or not check.written

    async def owner_disconnect(self, owner: str) -> ManagedTxOutcome:
        """:meth:`start_owner_disconnect`, drained."""
        return await self.start_owner_disconnect(owner)

    async def get_tot_config(self) -> ManagedTxTotConfig:
        async with self._lock:
            return self._config_store.config

    def subscribe_changes(
        self, listener: ManagedTxChangeListener
    ) -> Callable[[], None]:
        """Register a change listener; the return value unregisters it.

        Listeners run synchronously on state, release, TOT-config and
        provider mutations, and an exception from a listener is contained.
        """
        self._change_listeners.add(listener)

        def unsubscribe() -> None:
            self._change_listeners.discard(listener)

        return unsubscribe

    def _notify_changed_locked(self) -> None:
        for listener in tuple(self._change_listeners):
            try:
                listener()
            except Exception:
                logger.warning("managed TX change listener failed", exc_info=True)

    async def set_tot_seconds(self, value: object) -> ManagedTxTotConfig:
        transition = None
        tot_cut = False
        async with self._lock:
            self._require_ingress_open_locked()
            config = self._config_store.set_timeout_seconds(value)
            self._notify_changed_locked()
            deadline = self._tot_deadline_locked(config.timeout_seconds)
            if deadline is not None and deadline <= self._clock():
                self._note_tot_cut_locked()
                transition = self._force_off_locked()
                tot_cut = True
            self._wakeup.wake()
        if transition is not None:
            await self._execute(transition.effects, full_force=True)
        if tot_cut:
            await self._stamp_tot_cut()
        return config

    async def snapshot(self) -> ManagedTxProjection:
        async with self._lock:
            return self._projection_locked()

    def snapshot_nowait(self) -> ManagedTxProjection:
        """:meth:`snapshot` without the lock, for shutdown diagnostics that must
        not wait on a stuck authority (MOR-2875); no ``await`` runs between
        its reads."""
        return self._projection_locked()

    def fence_provider_retirement(self) -> None:
        self._provider_retiring = True

    @property
    def provider_retiring(self) -> bool:
        return self._provider_retiring

    def note_unconfirmed_retirement(self) -> None:
        self._state = replace(
            self._state,
            last_error="unkey unconfirmed; the radio may still be transmitting",
        )
        self._notify_changed_locked()

    def tx_holder_nowait(self) -> str | None:
        """Owner of the held transmitter, read without the lock (MOR-3534).

        The PTT owner, or the owner of a latched transmit_on (``None`` for a
        sessionless one); ``None`` in RX.
        """
        intent = self._state.intent
        if intent.kind is ManagedTxIntentKind.TRANSMIT:
            return self._transmit_owner
        return intent.owner_token

    def held_by_other(self, owner: str | None) -> bool:
        """Whether the transmitter is held by an owner other than ``owner``."""
        return (
            self._state.intent.kind is not ManagedTxIntentKind.RX
            and self.tx_holder_nowait() != owner
        )

    def radio_tx_refusal_nowait(self) -> str | None:
        """Refusal code for a TX start: receive-only, or TX the radio reports
        while Core holds and owes none (MOR-3537).

        Read without the lock, like :meth:`held_by_other`: a TX the radio
        reports while Core holds and owes none, whoever keyed it;
        ``None`` otherwise.
        """
        return self._radio_tx_refusal_locked()

    @contextlib.asynccontextmanager
    async def owned_tx_submission(self, owner: str) -> AsyncIterator[bool]:
        """Owner-specific TX audio admission, atomic with the push (MOR-3821).

        Yields True only while ALL hold, evaluated synchronously at the
        submission (no await between reading the state and yielding): the
        authority is open (not closing/closed/shutting down/terminated) with
        a provider generation and no ``last_error``; and the held intent is
        ``PTT(owner)`` — a frame for A admitted before A's unkey never
        survives into B's over.

        Guarantee: a frame admitted for owner A completes before owner B's
        keying transition is applied, or not at all after it. The caller's
        body after a True yield is bounded by ``TX_SUBMISSION_BUDGET_S``;
        on expiry the body is cancelled and ``TimeoutError`` propagates to
        the caller. This context never takes ``self._lock``; the keying side
        holds ``_tx_admission_lock`` before ``self._lock``, so unkeying never
        waits behind audio.
        """
        async with self._tx_admission_lock:
            if not self._owned_tx_admitted_locked(owner):
                yield False
                return
            async with asyncio.timeout(TX_SUBMISSION_BUDGET_S):
                yield True

    def _owned_tx_admitted_locked(self, owner: str) -> bool:
        """The owned-TX admission rule; no await between reads."""
        if (
            self._closing
            or self._closed
            or self._shutdown_requested
            or self._shutting_down
            or self._terminated
        ):
            return False
        if self._provider_generation is None:
            return False
        if self._state.last_error is not None:
            return False
        return self._state.intent == ManagedTxIntent.ptt(owner)

    def _projection_locked(self) -> ManagedTxProjection:
        deadline = self._tot_deadline_locked()
        state = replace(self._state, tot_deadline_monotonic=deadline)
        remaining = None if deadline is None else max(0.0, deadline - self._clock())
        return ManagedTxProjection(
            state,
            self._config_store.config.timeout_seconds,
            remaining,
            self._provider_generation,
            self._last_release,
        )

    def start_provider_unavailable(self) -> asyncio.Task[None]:
        """Invalidate provider authority before returning and own cleanup."""
        self._require_open_locked()
        self._require_provider_change_locked()
        task = self._provider_unavailable_task
        if self._provider_generation is None and task is not None:
            return task

        self._provider_generation = None
        self._retry_due = None
        self._pending_abort_cleanup.append(self._abort_fence.force_off())
        if self._ours_or_unknown_locked():
            self._reduce_locked(ForceOff(None, self._attempt_id_locked()))
        else:
            self._notify_changed_locked()
        self._wakeup.wake()
        self._start_abort_cleanup()

        task = asyncio.create_task(self._finish_abort_cleanup())
        self._provider_unavailable_task = task

        def harvest(completion: asyncio.Task[None]) -> None:
            if not completion.cancelled():
                completion.exception()

        task.add_done_callback(harvest)
        return task

    async def provider_unavailable(self) -> None:
        await asyncio.shield(self.start_provider_unavailable())

    async def provider_available(self, generation: int) -> None:
        transition = None
        async with self._lock:
            self._require_open_locked()
            self._require_provider_change_locked()
            if generation == self._provider_generation:
                return
            if self._provider_generation is not None:
                raise RuntimeError("current provider must become unavailable first")
            if generation <= self._generation_high_water:
                raise ValueError("provider generation must increase")
            self._generation_high_water = generation
            self._provider_generation = generation
            self._provider_retiring = False
            if self._release_is_retryable_locked():
                transition = self._reduce_locked(
                    RetryForceReceive(generation, self._attempt_id_locked())
                )
            else:
                self._notify_changed_locked()
            # A DATA debt outlives the provider loss; a clean return arms it.
            self._refresh_computer_sound_restore_locked()
            self._wakeup.wake()
        if transition is not None:
            await self._execute(transition.effects, full_force=False)

    def close_ingress_for_shutdown(self) -> None:
        self._shutdown_requested = True

    async def shutdown(
        self,
        *,
        retire_provider: _ProviderRetirement,
        termination: asyncio.Event,
    ) -> ShutdownResult:
        async with self._lock:
            task = self._shutdown_task
            if task is None:
                self._require_open_locked()
                self._shutting_down = True
                self._shutdown_termination = termination
                transition = self._release_ours_locked()
                self._wakeup.wake()
        if task is None:
            task = asyncio.create_task(
                self._complete_shutdown(transition, retire_provider, termination)
            )
            self._shutdown_task = task
        return await asyncio.shield(task)

    async def close(self) -> None:
        await self._dispose_clean(from_shutdown=False)

    async def _complete_shutdown(
        self,
        transition: ManagedTxTransition,
        retire_provider: _ProviderRetirement,
        termination: asyncio.Event,
    ) -> ShutdownResult:
        try:
            self._start_abort_cleanup()
            drain = asyncio.create_task(
                self._wait_for_release_or_termination(termination)
            )
            release = asyncio.create_task(
                self._execute(transition.effects, full_force=True)
            )
            try:
                done, _ = await asyncio.wait(
                    (drain, release), return_when=asyncio.FIRST_COMPLETED
                )
                if release in done:
                    await release
                drained = await drain
            finally:
                for task in (drain, release):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(drain, release, return_exceptions=True)
            if not drained:
                async with self._lock:
                    self._note_release(RadioTxReading.UNAVAILABLE)
                    scheduler = self._scheduler_task
                await self._stop_scheduler(scheduler)
                await self._cancel_computer_sound_restore()
                await self._cancel_abort_cleanup()
                logger.warning(
                    "managed TX shutdown: terminated before an accepted "
                    "force_receive drained the release"
                )
                return ShutdownResult.TERMINATED

            async with self._lock:
                if not self._state_is_clean_locked():
                    raise RuntimeError("managed TX shutdown drain lost clean state")
                generation = self._provider_generation
            if transition.state.release_required:
                logger.info(
                    "managed TX shutdown: force_receive accepted; release drained"
                )
            else:
                logger.info("managed TX shutdown: no transmission of ours to release")
            if self._computer_sound is not None and self._computer_sound.restore_owed:
                # The OFF is already confirmed above; put DATA back before
                # the provider goes away. Bounded and best effort.
                with contextlib.suppress(Exception):
                    await self._computer_sound.restore()
            if generation is not None:
                await retire_provider(generation)
            async with self._lock:
                if self._provider_generation != generation:
                    raise RuntimeError("managed TX provider changed during retirement")
                self._provider_generation = None
            await self._dispose_clean(from_shutdown=True)
            return ShutdownResult.DRAINED
        except BaseException:
            async with self._lock:
                self._shutting_down = False
                if self._shutdown_task is asyncio.current_task():
                    self._shutdown_termination = None
                    self._shutdown_task = None
            raise

    async def _wait_for_release_or_termination(
        self, termination: asyncio.Event
    ) -> bool:
        async with self._lock:
            if (
                self._state_is_clean_locked()
                and not self._abort_cleanup
                and not self._pending_settlements_locked()
            ):
                return True
        drained = asyncio.create_task(self._wait_for_clean_release())
        terminated = asyncio.create_task(termination.wait())
        try:
            done, _ = await asyncio.wait(
                (drained, terminated), return_when=asyncio.FIRST_COMPLETED
            )
            async with self._lock:
                if self._terminated:
                    return False
                if (
                    drained in done
                    and self._state_is_clean_locked()
                    and not self._pending_settlements_locked()
                ):
                    return True
                if terminated in done:
                    self._terminated = True
                    return False
                raise RuntimeError("managed TX drain signalled before clean RX state")
        finally:
            for waiter in (drained, terminated):
                if not waiter.done():
                    waiter.cancel()
            await asyncio.gather(drained, terminated, return_exceptions=True)

    async def wait_for_pending_release(self) -> None:
        """Observe an owed OFF without starting or cancelling shutdown."""
        if self._shutdown_task is not None:
            await asyncio.wait({self._shutdown_task})
        else:
            await self._wait_for_clean_release()

    async def _wait_for_clean_release(self) -> None:
        while True:
            await self._release_drained.wait()
            await self._finish_abort_cleanup()
            async with self._lock:
                settlements = self._pending_settlements_locked()
            if settlements:
                await asyncio.gather(
                    *(asyncio.shield(task) for task in settlements),
                    return_exceptions=True,
                )
                continue
            if self._release_drained.is_set():
                return

    def _start_abort_cleanup(self) -> None:
        pending, self._pending_abort_cleanup = self._pending_abort_cleanup, []
        for cleanup in pending:
            task = asyncio.create_task(cleanup)
            self._abort_cleanup.add(task)
            task.add_done_callback(self._abort_cleanup.discard)

    async def _finish_abort_cleanup(self) -> None:
        self._start_abort_cleanup()
        while self._abort_cleanup:
            for task in tuple(self._abort_cleanup):
                if task.done():
                    self._abort_cleanup.discard(task)
                    task.result()
            await asyncio.gather(
                *(asyncio.shield(task) for task in tuple(self._abort_cleanup))
            )
            self._start_abort_cleanup()

    async def _cancel_abort_cleanup(self) -> None:
        self._start_abort_cleanup()
        tasks = tuple(self._abort_cleanup)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _dispose_clean(self, *, from_shutdown: bool) -> None:
        async with self._lock:
            if self._closed:
                return
            if not self._state_is_clean_locked():
                raise RuntimeError("managed TX disposal requires clean RX state")
            if self._pending_settlements_locked():
                raise RuntimeError(
                    "managed TX disposal requires settled provider operations"
                )
            if self._shutting_down and not from_shutdown:
                raise RuntimeError("managed TX shutdown is in progress")
            self._closing = True
            self._note_release(RadioTxReading.UNAVAILABLE)
            scheduler = self._scheduler_task
        await self._stop_scheduler(scheduler)
        await self._cancel_computer_sound_restore()
        await self._finish_abort_cleanup()
        async with self._lock:
            self._closed = True
            self._closing = False

    @staticmethod
    async def _stop_scheduler(scheduler: asyncio.Task[None]) -> None:
        scheduler.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await scheduler

    async def _submit_ingress(
        self, action: str, owner: str | None = None
    ) -> ManagedTxSubmission:
        async with self._lock:
            self._require_ingress_open_locked(
                release=action in ("force_off", "release_ours")
            )
            transition, full_force = self._transition_locked(action, owner)
            if transition is None:
                transition = ManagedTxTransition(self._state, ManagedTxOutcome.REJECTED)
            self._wakeup.wake()

        async def settle() -> tuple[ManagedTxTransition, ActuationSettled | None]:
            result = await self._execute(
                transition.effects,
                full_force=full_force,
            )
            return transition, result

        completion = asyncio.create_task(settle())
        self._own_submission(completion)
        return ManagedTxSubmission(transition, completion)

    def _transition_locked(
        self, action: str, owner: str | None
    ) -> tuple[ManagedTxTransition | None, bool]:
        generation = self._provider_generation
        if action == "force_off":
            return self._force_off_locked(), True
        if action == "release_ours":
            return self._release_ours_locked(), True
        if (
            action == "ptt_up"
            and owner is not None
            and self._state.intent.kind is ManagedTxIntentKind.RX
            and not self._abort_fence.unrecorded_tx
        ):
            # MOR-6828: accept an idle unkey or leave an owed release to
            # its existing retries. Unrecorded TX can remain on the air
            # after those retries give up, even with RX intent.
            return ManagedTxTransition(self._state, ManagedTxOutcome.ACCEPTED), False
        if owner is not None and self._state.intent == ManagedTxIntent.ptt(owner):
            if action == "ptt_down":
                return self._reduce_locked(
                    PttDown(owner, generation or 0, self._attempt_id_locked(), 0, None)
                ), False
            if action == "ptt_up" and generation is None:
                state = replace(
                    self._state,
                    intent=ManagedTxIntent.rx(),
                    tx_started_at_monotonic=None,
                    tot_deadline_monotonic=None,
                    pending_effect=None,
                )
                transition = ManagedTxTransition(state, ManagedTxOutcome.ACCEPTED)
                self._state = state
                self._release_drained.clear()
                self._notify_changed_locked()
                return transition, False
        if (
            action == "transmit_on"
            and self._state.intent.kind is ManagedTxIntentKind.TRANSMIT
        ):
            if owner != self._transmit_owner:
                return ManagedTxTransition(
                    self._state,
                    ManagedTxOutcome.REJECTED,
                    reason=ManagedTxRefusalReason.TX_HELD_BY_OTHER,
                ), False
            return self._reduce_locked(
                TransmitOn(
                    generation or max(0, self._generation_high_water),
                    self._attempt_id_locked(),
                    0,
                    None,
                )
            ), False
        if generation is None:
            return None, False
        now = self._clock()
        attempt = self._attempt_id_locked()
        if action == "ptt_down":
            assert owner is not None
            event: ManagedTxEvent = PttDown(
                owner, generation, attempt, now, self._deadline_from(now)
            )
        elif action == "ptt_up":
            assert owner is not None
            event = PttUp(owner, generation, attempt)
        else:
            event = TransmitOn(generation, attempt, now, self._deadline_from(now))
            if self._state.intent.kind is ManagedTxIntentKind.RX:
                self._transmit_owner = owner
        return self._reduce_locked(event), False

    def _force_off_locked(self, *, everyone: bool = True) -> ManagedTxTransition:
        self._retry_due = None
        self._pending_abort_cleanup.append(
            self._abort_fence.force_off()
            if everyone
            else self._abort_fence.cancel_work()
        )
        return self._reduce_locked(
            ForceOff(self._provider_generation, self._attempt_id_locked())
        )

    def _release_ours_locked(self) -> ManagedTxTransition:
        if self._ours_or_unknown_locked():
            return self._force_off_locked()
        self._pending_abort_cleanup.append(self._abort_fence.force_off())
        return ManagedTxTransition(self._state, ManagedTxOutcome.ACCEPTED)

    def _note_tot_cut_locked(self) -> None:
        """Name the TOT cut about to fire: one WARNING line (MOR-4978).

        Runs under the lock, before the ``ForceOff`` that ends the over, so
        the cause precedes the release-attempt lines ``_execute`` then logs.
        """
        now = self._clock()
        started = self._state.tx_started_at_monotonic
        limit = self._config_store.config.timeout_seconds
        assert started is not None and limit is not None
        logger.warning(
            "managed TX TOT expired after %.1fs (limit %.1fs); forcing unkey",
            now - started,
            limit,
        )

    async def _stamp_tot_cut(self) -> None:
        """Record a drained TOT cut as the last TX reason (MOR-4978).

        ``ForceOff`` carries no cause and an accepted ``FORCE_RECEIVE``
        clears ``last_error``, so without this the API shows a clean
        ``force_receive`` with nothing saying the TOT fired. Stamped only
        onto a still-clean RX state — a key admitted after the release
        drained is a new over, not this cut — and never over a failed
        release's own error.
        """
        async with self._lock:
            state = self._state
            if (
                state.intent.kind is ManagedTxIntentKind.RX
                and not state.release_required
                and state.pending_effect is None
                and state.last_error is None
                and state.notice is None
            ):
                self._state = replace(state, last_error=TOT_EXPIRED_LAST_ERROR)
                self._notify_changed_locked()

    def _arm_not_transmitting_locked(self) -> None:
        """Schedule the one-shot accepted-but-silent verdict (MOR-5433).

        Runs under the lock when an accepted key settles. The existing
        scheduler wakes at the due; the existing readback then decides —
        no new polling loop, no new guard.
        """
        self._not_transmitting_since = self._clock()
        self._not_transmitting_due = (
            self._not_transmitting_since + NOT_TRANSMITTING_CHECK_DELAY_S
        )

    def _radio_tx_reading_since(self, since: float) -> RadioTxReading:
        """The radio's own TX state from an observation newer than ``since``."""
        rx_probe = getattr(self._radio_tx, "radio_rx_since", None)
        tx_probe = getattr(self._radio_tx, "radio_tx_since", None)
        supported = getattr(self._radio_tx, "tx_readback_supported", None)
        try:
            if rx_probe is None or (callable(supported) and not supported()):
                return RadioTxReading.UNAVAILABLE
            if rx_probe(since):
                return RadioTxReading.RECEIVE
            if tx_probe is not None and tx_probe(since):
                return RadioTxReading.TRANSMIT
        except Exception:
            logger.debug("managed TX readback failed", exc_info=True)
            return RadioTxReading.UNAVAILABLE
        return RadioTxReading.NO_ANSWER

    def _arm_release_check_locked(self, generation: int | None) -> None:
        """Schedule the one reading that says how this release ended (MOR-6459)."""
        self._note_release(RadioTxReading.UNAVAILABLE)
        settled = self._state.last_actuation
        self._last_release = None
        if settled is not None:
            self._release_check = settled, self._clock(), generation

    def note_local_tx_start(self) -> None:
        """Close the pending readback window synchronously as local keying starts."""
        self._note_release(None)

    def _note_release(self, reading: RadioTxReading | None) -> None:
        """Record how the pending release ended; report only, never act."""
        if self._release_check is None:
            return
        settled, _, _ = self._release_check
        self._release_check = None
        self._last_release = record = ReleaseRecord(
            settled.attempt_id, settled.result, reading
        )
        logger.log(
            logging.WARNING
            if record.verdict is ReleaseVerdict.STILL_TRANSMITTING
            else logging.INFO,
            "managed TX release attempt %s: %s (command %s, radio reads %s)",
            record.attempt_id,
            record.verdict.value,
            record.result.value,
            "nothing, a new key came first"
            if record.reading is None
            else record.reading.value,
        )

    def _note_not_transmitting_locked(self) -> None:
        """Notice-only verdicts for an accepted key the readback never confirms.

        Fires about a second after an accepted key while transmit is still
        requested. A clearly-receive observation newer than the accepted
        key command records
        ``radio_not_transmitting``; a readback that is neither clearly
        receive nor clearly transmit — unknown, stale, or the radio stopped
        answering — records ``tx_state_unknown``. Never unknown-from-before
        the key, never stale-as-receive: short unknown samples around key
        and release resolve before this one-shot deadline, so they produce
        no verdict on their own and the line never flickers. Sets
        ``notice`` — not ``last_error`` — so no projection can read it as
        a failed state (the UI notice line and the support report carry
        it) with one warning log; it never unkeys, refuses or blocks
        anything. A radio whose profile declares no TX readback gives no
        verdict at all: the frontend already renders its key as
        unconfirmed from that same profile capability.
        """
        state = self._state
        # Newer than the ACCEPTED key command, not the key request: an
        # observation stamped while the command was still in flight (the
        # PTT TTL can exceed the check delay) proves nothing about the key.
        started = self._not_transmitting_since
        if (
            state.intent.kind is ManagedTxIntentKind.RX
            or started is None
            or state.last_error is not None
            or state.notice is not None
        ):
            return
        reading = self._radio_tx_reading_since(started)
        if reading is RadioTxReading.RECEIVE:
            self._state = replace(state, notice=RADIO_NOT_TRANSMITTING_LAST_ERROR)
            logger.warning(
                "managed TX key accepted but the radio still reports receive; "
                "leaving the key held (notice only)"
            )
            self._notify_changed_locked()
            return
        if reading is not RadioTxReading.NO_ANSWER:
            return
        self._state = replace(state, notice=TX_STATE_UNKNOWN_LAST_ERROR)
        logger.warning(
            "managed TX key accepted but the radio's TX state is unknown; "
            "leaving the key held (notice only)"
        )
        self._notify_changed_locked()

    def _reduce_locked(self, event: ManagedTxEvent) -> ManagedTxTransition:
        transition = reduce_managed_tx(self._state, event)
        changed = transition.state != self._state
        was_clean = self._state_is_clean_locked()
        release_was_owed = self._release_is_owed_locked()
        self._state = transition.state
        if not release_was_owed and self._release_is_owed_locked():
            # This release is for what began before it; what begins while it
            # finishes is ours again (MOR-6200).
            self._abort_fence.unrecorded_tx = False
        if self._state.intent.kind is not ManagedTxIntentKind.TRANSMIT:
            self._transmit_owner = None
        # A new stop, a new key and a finished release each start the bound over.
        if isinstance(event, ForceOff) or not self._release_is_owed_locked():
            self._release_answering_since = None
            self._release_delivered = False
        elif (
            isinstance(event, ActuationSettled)
            and event.operation is ActuationOperation.FORCE_RECEIVE
            and transition.outcome is ManagedTxOutcome.APPLIED
        ):
            self._release_delivered = event.delivered
        if (
            changed
            and isinstance(event, (PttDown, TransmitOn))
            and transition.outcome is ManagedTxOutcome.ACCEPTED
        ):
            self._retry_due = None
            self._not_transmitting_due = None
            self._computer_sound_restore_due = None
            self._note_release(None)
        if transition.outcome is ManagedTxOutcome.APPLIED and (
            isinstance(event, ReleaseGivenUp)
            or (
                isinstance(event, ActuationSettled)
                and event.operation is ActuationOperation.FORCE_RECEIVE
                and event.result is ActuationResult.ACCEPTED
            )
        ):
            generation = (
                event.token.provider_generation
                if isinstance(event, ActuationSettled)
                else self._provider_generation
            )
            self._arm_release_check_locked(generation)
        if self._state_is_clean_locked():
            # A release given up on did not end the transmission: a reading
            # that says transmit still refuses the next key (MOR-3537), and
            # it still counts as ours (MOR-6200).
            if not was_clean:
                if isinstance(event, ReleaseGivenUp):
                    self._abort_fence.unrecorded_tx = True
                else:
                    self._idle_since = self._clock()
            self._release_drained.set()
        else:
            self._release_drained.clear()
        self._refresh_computer_sound_restore_locked()
        if changed:
            self._notify_changed_locked()
        return transition

    async def _execute(
        self,
        effects: tuple[ManagedTxEffect, ...],
        *,
        full_force: bool,
        expires_at_monotonic: float | None = None,
    ) -> ActuationSettled | None:
        original_effects = effects
        original_settlement = None
        while True:
            self._start_abort_cleanup()
            deadline = self._clock() + self._attempt_timeout
            events: list[ManagedTxEvent] = []
            for effect in effects:
                if full_force:
                    # Releasing managed TX must preserve the user's persistent
                    # tuner setting; STOP_TUNE would switch the tuner OFF.
                    aborts = [
                        asyncio.create_task(
                            self._lane.settle_abort(
                                effect.token,
                                operation,
                                deadline_monotonic=deadline,
                                is_current=partial(
                                    self.is_effect_current, effect.token, operation
                                ),
                            )
                        )
                        for operation in (AbortOperation.STOP_CW,)
                    ]
                settled = await self._lane.settle(
                    effect,
                    deadline_monotonic=deadline,
                    is_current=self._write_check(effect, expires_at_monotonic),
                )
                if (
                    settled is None
                    and effect.operation is not ActuationOperation.FORCE_RECEIVE
                    and self._is_past(expires_at_monotonic)
                ):
                    # The lane drops a stale effect in silence, because what
                    # made it stale releases it. Nothing follows a passed
                    # limit, so settle it here: back to receive, and refused.
                    settled = ActuationSettled(
                        effect.token,
                        effect.operation,
                        ActuationResult.REJECTED,
                        "the key expired before its write",
                    )
                if settled is not None:
                    events.append(settled)
                    if settled.operation is ActuationOperation.FORCE_RECEIVE:
                        _log_release_attempt(settled)
                    if any(
                        settled.token == requested.token
                        and settled.operation is requested.operation
                        for requested in original_effects
                    ):
                        original_settlement = settled
                if full_force:
                    events.extend(
                        item for item in await asyncio.gather(*aborts) if item
                    )
            followup = None
            async with self._lock:
                if self._terminated or (
                    self._shutdown_termination is not None
                    and self._shutdown_termination.is_set()
                ):
                    self._terminated = True
                    return None
                for event in events:
                    transition = self._reduce_locked(event)
                    if (
                        transition.outcome is ManagedTxOutcome.APPLIED
                        and isinstance(event, ActuationSettled)
                        and event.operation
                        in (ActuationOperation.PTT_ON, ActuationOperation.TRANSMIT_ON)
                    ):
                        if event.result is ActuationResult.UNCERTAIN:
                            followup = self._force_off_locked()
                        elif event.result is ActuationResult.ACCEPTED:
                            self._arm_not_transmitting_locked()
                self._refresh_retry_locked()
                self._wakeup.wake()
            if followup is None:
                return original_settlement
            effects, full_force = followup.effects, True

    async def _scheduler(self) -> None:
        while True:
            async with self._lock:
                if self._closing or self._closed or self._terminated:
                    return
                deadline = self._next_due_locked()
            await self._wakeup.wait_until(deadline)
            await self._process_due()
            # MOR-4518: a due attempt settles even when this task is cancelled
            # mid-attempt (the lane records the cancelled attempt and returns
            # it). Honour that cancellation here, or an owed release re-arms
            # its retry forever and ``asyncio.run``'s final cancel never ends.
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError

    async def _process_due(self) -> None:
        transition = None
        full_force = False
        tot_cut = False
        async with self._lock:
            if self._closing or self._closed or self._terminated:
                return
            now = self._clock()
            tot_due = self._tot_deadline_locked()
            if tot_due is not None and tot_due <= now:
                self._note_tot_cut_locked()
                transition = self._force_off_locked()
                full_force = True
                tot_cut = True
            elif self._retry_due is not None and self._retry_due <= now:
                generation = self._provider_generation
                self._retry_due = None
                if generation is not None and self._release_is_retryable_locked():
                    if self._release_bound_spent_locked(now):
                        logger.warning(
                            "managed TX release not confirmed in %.0f s of an "
                            "answering radio: PTT-off is no longer repeated (%s)",
                            RELEASE_CONFIRM_BOUND_S,
                            RELEASE_UNCONFIRMED_NOTICE,
                        )
                        self._reduce_locked(ReleaseGivenUp())
                    else:
                        transition = self._reduce_locked(
                            RetryForceReceive(generation, self._attempt_id_locked())
                        )
            elif (
                self._not_transmitting_due is not None
                and self._not_transmitting_due <= now
            ):
                self._not_transmitting_due = None
                self._note_not_transmitting_locked()
            elif self._release_check is not None:
                _, since, generation = self._release_check
                if since + RELEASE_CHECK_DELAY_S <= now:
                    reading = RadioTxReading.UNAVAILABLE
                    if (
                        generation is not None
                        and generation == self._provider_generation
                        and (
                            self._release_readback_is_current is None
                            or self._release_readback_is_current(generation)
                        )
                    ):
                        reading = self._radio_tx_reading_since(since)
                    self._note_release(reading)
            elif (
                self._computer_sound_restore_due is not None
                and self._computer_sound_restore_due <= now
            ):
                self._computer_sound_restore_due = None
                self._start_computer_sound_restore()
        if transition is not None:
            await self._execute(transition.effects, full_force=full_force)
        if tot_cut:
            await self._stamp_tot_cut()

    def _tot_deadline_locked(self, seconds: float | None = None) -> float | None:
        if seconds is None:
            seconds = self._config_store.config.timeout_seconds
        started = self._state.tx_started_at_monotonic
        return None if seconds is None or started is None else started + seconds

    def _deadline_from(self, started: float) -> float | None:
        seconds = self._config_store.config.timeout_seconds
        return None if seconds is None else started + seconds

    def _next_due_locked(self) -> float | None:
        due = [
            item
            for item in (
                self._tot_deadline_locked(),
                self._retry_due,
                self._not_transmitting_due,
                self._release_check_due_locked(),
                self._computer_sound_restore_due,
            )
            if item is not None
        ]
        return min(due, default=None)

    def _release_check_due_locked(self) -> float | None:
        if self._release_check is None:
            return None
        return self._release_check[1] + RELEASE_CHECK_DELAY_S

    def _release_is_owed_locked(self) -> bool:
        return (
            self._state.intent.kind is ManagedTxIntentKind.RX
            and self._state.release_required
        )

    def _release_bound_spent_locked(self, now: float) -> bool:
        """Whether the radio still answers a whole bound after it began to."""
        if self._shutting_down:  # the shutdown drain reports what was confirmed
            return False
        if not self._radio_answered_since(now - RELEASE_SILENCE_S):
            self._release_answering_since = None
            return False
        if not self._release_delivered:
            # A release that never left says nothing about the radio.
            return False
        if self._release_answering_since is None:
            self._release_answering_since = now
        return self._radio_answered_since(
            self._release_answering_since + RELEASE_CONFIRM_BOUND_S
        )

    def _radio_answered_since(self, since: float) -> bool:
        """Whether the retry bound has fresh PTT traffic after ``since``."""
        if self._control_rf_state_since is not None:
            return self._control_rf_state_since(since) is not RfState.UNKNOWN
        return any(
            probe(since)
            for name in ("radio_tx_since", "radio_rx_since")
            if callable(probe := getattr(self._radio_tx, name, None))
        )

    def _release_is_retryable_locked(self) -> bool:
        return (
            self._state.intent.kind is ManagedTxIntentKind.RX
            and self._state.release_required
            and self._state.pending_effect is None
        )

    def _refresh_retry_locked(self) -> None:
        if (
            self._provider_generation is not None
            and self._release_is_retryable_locked()
        ):
            if self._retry_due is None:
                self._retry_due = self._clock() + self._retry_delay
        else:
            self._retry_due = None

    def _attempt_id_locked(self) -> str:
        self._attempt += 1
        return str(self._attempt)

    def _require_open_locked(self) -> None:
        if self._terminated:
            raise RuntimeError("managed TX authority runtime has terminated")
        if self._closing or self._closed:
            raise RuntimeError("managed TX authority is closed")

    def _require_ingress_open_locked(self, *, release: bool = False) -> None:
        """Refuse ingress once shutdown has begun.

        ``close_ingress_for_shutdown`` stops new keying only: a release
        (``force_off`` or a ``ptt_up``) is still admitted until the
        shutdown itself starts,
        as :meth:`is_effect_current` still admits FORCE_RECEIVE. A release
        only adds an obligation the shutdown drain then owes (MOR-4186: the
        release of an aborted startup publication must survive the closed
        ingress, or shutdown would drain a possibly keyed rig as clean).
        """
        self._require_open_locked()
        if self._shutting_down or (self._shutdown_requested and not release):
            raise RuntimeError("managed TX authority is shutting down")

    def _require_provider_change_locked(self) -> None:
        if self._shutting_down and self._state_is_clean_locked():
            raise RuntimeError("managed TX shutdown drain is complete")

    def _state_is_clean_locked(self) -> bool:
        return (
            self._state.intent.kind is ManagedTxIntentKind.RX
            and not self._state.release_required
            and self._state.pending_effect is None
        )

    def _ours_or_unknown_locked(self) -> bool:
        """Whether a transmission on the air may be ours (MOR-6200).

        The one question every automatic release asks. A radio's PTT reading
        is no part of it: it never says who keyed. An unrecorded transmission
        counts until a release that began after it has finished.
        """
        return not self._state_is_clean_locked() or self._abort_fence.unrecorded_tx

    def _radio_tx_refusal_locked(self) -> str | None:
        """Refusal code while the radio transmits and Core holds and owes no TX."""
        if self._is_receive_only:
            # A receive-only profile refuses every transmit start at
            # admission (MOR-7010): before anything is armed, so no lease,
            # no effect and no release is ever scheduled for the key.
            return RECEIVE_ONLY_REASON_CODE
        if not self._state_is_clean_locked():
            return None
        if self._control_rf_state_since is not None:
            transmitting = self._control_rf_state_since(self._idle_since) is RfState.TX
        else:
            transmitting = self._radio_tx is not None and self._radio_tx.radio_tx_since(
                self._idle_since
            )
        return RADIO_TX_REFUSAL if transmitting else None

    def _pending_settlements_locked(self) -> tuple[_SubmissionCompletion, ...]:
        return tuple(task for task in self._settlement_tasks if not task.done())
