"""Pure state transitions for managed transmit intent and release debt."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TypeAlias, assert_never

from rigplane.core.exceptions import CommandError


class ManagedTxIntentKind(StrEnum):
    RX = "rx"
    PTT = "ptt"
    TRANSMIT = "transmit"


class ManagedTxOutcome(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    APPLIED = "applied"
    STALE = "stale"


class ManagedTxRefusalReason(StrEnum):
    """Closed producer vocabulary for managed-TX HTTP/WS refusal ``code``.

    Receivers must tolerate unknown codes: show a generic refusal and retain
    the original code in support diagnostics. ``radio_refused`` is reserved
    for a radio refusal; it must not be inferred from an admission rejection.
    """

    TX_HELD_BY_OTHER = "tx_held_by_other"
    # Part of the refusal wire contract; nothing refuses with it since MOR-6189.
    RELEASE_IN_PROGRESS = "release_in_progress"
    AUTHORITY_UNAVAILABLE = "authority_unavailable"
    READ_ONLY = "read_only"
    CONTROLLER_REFUSED = "controller_refused"
    RADIO_REFUSED = "radio_refused"
    OTHER = "other"


class ManagedTxActuationRefused(CommandError):
    def __init__(self, reason: ManagedTxRefusalReason) -> None:
        super().__init__("positive TX actuation was rejected")
        self.reason = reason


#: What an accepted-but-silent key leaves in ``ManagedTxState.notice``
#: (MOR-5433): the key command was accepted yet the existing readback kept
#: reporting receive. A plain code, not a sentence. It is a notice, not
#: an error: it lives in its own field so no projection can read it as a
#: failed state, it survives the release that follows so the notice
#: outlives the over, and the next accepted key clears it (``_on``).
RADIO_NOT_TRANSMITTING_LAST_ERROR = "radio_not_transmitting"

#: What an accepted key with an unreadable TX state leaves in
#: ``ManagedTxState.notice`` (MOR-5433 round 2): the key command was
#: accepted yet at the same one-shot deadline the readback was neither
#: clearly-receive nor clearly-transmit — unknown, stale, or the radio
#: stopped answering. Same notice-only lifecycle as
#: ``RADIO_NOT_TRANSMITTING_LAST_ERROR``: it survives the release that
#: follows, the next accepted key clears it, and it never refuses, unkeys,
#: or blocks anything.
TX_STATE_UNKNOWN_LAST_ERROR = "tx_state_unknown"

#: What ``ManagedTxState.notice`` holds after the repeats of an owed release
#: ended unconfirmed (MOR-6189). Same notice-only lifecycle as the two above:
#: it is not a failed state and the next accepted key clears it.
RELEASE_UNCONFIRMED_NOTICE = "release_unconfirmed"

#: Every notice code (kept name for existing importers).
NOTICE_LAST_ERRORS = frozenset(
    {
        RADIO_NOT_TRANSMITTING_LAST_ERROR,
        TX_STATE_UNKNOWN_LAST_ERROR,
        RELEASE_UNCONFIRMED_NOTICE,
    }
)


class ReleasePlan(StrEnum):
    PTT_RELEASE = "ptt_release"
    FORCE_RELEASE = "force_release"


class ActuationOperation(StrEnum):
    PTT_ON = "ptt_on"
    TRANSMIT_ON = "transmit_on"
    FORCE_RECEIVE = "force_receive"


class AbortOperation(StrEnum):
    STOP_CW = "stop_cw"
    STOP_TUNE = "stop_tune"


class ActuationResult(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class ManagedTxIntent:
    kind: ManagedTxIntentKind
    owner_token: str | None = None

    def __post_init__(self) -> None:
        if self.kind is ManagedTxIntentKind.PTT and not self.owner_token:
            raise ValueError("PTT intent requires an owner token")
        if self.kind is not ManagedTxIntentKind.PTT and self.owner_token is not None:
            raise ValueError("only PTT intent may have an owner token")

    @classmethod
    def rx(cls) -> ManagedTxIntent:
        return cls(ManagedTxIntentKind.RX)

    @classmethod
    def ptt(cls, owner_token: str) -> ManagedTxIntent:
        return cls(ManagedTxIntentKind.PTT, owner_token)


@dataclass(frozen=True, slots=True)
class EffectToken:
    provider_generation: int
    effect_epoch: int
    attempt_id: str


@dataclass(frozen=True, slots=True)
class ManagedTxEffect:
    operation: ActuationOperation
    token: EffectToken


@dataclass(frozen=True, slots=True)
class ActuationDiagnostic:
    operation: ActuationOperation
    result: ActuationResult
    attempt_id: str


@dataclass(frozen=True, slots=True)
class AbortError:
    operation: AbortOperation
    error: str


@dataclass(frozen=True, slots=True)
class ManagedTxState:
    intent: ManagedTxIntent = field(default_factory=ManagedTxIntent.rx)
    release_plan: ReleasePlan | None = None
    tx_started_at_monotonic: float | None = None
    tot_deadline_monotonic: float | None = None
    effect_epoch: int = 0
    pending_effect: ManagedTxEffect | None = None
    current_abort_token: EffectToken | None = None
    last_actuation: ActuationDiagnostic | None = None
    last_error: str | None = None
    #: MOR-5433 notice about what the radio answered; never an error.
    notice: str | None = None
    abort_errors: tuple[AbortError, ...] = ()

    def __post_init__(self) -> None:
        active = self.intent.kind is not ManagedTxIntentKind.RX
        if active and (
            self.release_plan is None or self.tx_started_at_monotonic is None
        ):
            raise ValueError("active intent requires release debt and a start time")
        if not active and (
            self.tx_started_at_monotonic is not None
            or self.tot_deadline_monotonic is not None
        ):
            raise ValueError("RX state cannot retain TOT times")

    @property
    def release_required(self) -> bool:
        return self.release_plan is not None


@dataclass(frozen=True, slots=True)
class PttDown:
    owner_token: str
    provider_generation: int
    attempt_id: str
    tx_started_at_monotonic: float
    tot_deadline_monotonic: float | None


@dataclass(frozen=True, slots=True)
class PttUp:
    owner_token: str
    provider_generation: int
    attempt_id: str


@dataclass(frozen=True, slots=True)
class TransmitOn:
    provider_generation: int
    attempt_id: str
    tx_started_at_monotonic: float
    tot_deadline_monotonic: float | None


@dataclass(frozen=True, slots=True)
class ForceOff:
    provider_generation: int | None
    attempt_id: str


@dataclass(frozen=True, slots=True)
class RetryForceReceive:
    provider_generation: int
    attempt_id: str


@dataclass(frozen=True, slots=True)
class ActuationSettled:
    token: EffectToken
    operation: ActuationOperation
    result: ActuationResult
    error: str | None = None
    refusal_reason: ManagedTxRefusalReason | None = None
    superseded: bool = False

    @property
    def rejection_reason(self) -> ManagedTxRefusalReason:
        if self.refusal_reason is not None:
            return self.refusal_reason
        return (
            ManagedTxRefusalReason.RADIO_REFUSED
            if self.result is ActuationResult.REJECTED
            and self.error in (None, ActuationResult.REJECTED.value)
            else ManagedTxRefusalReason.OTHER
        )


@dataclass(frozen=True, slots=True)
class ReleaseGivenUp:
    """MOR-6189: the bounded repeats of an owed release ended unconfirmed."""


@dataclass(frozen=True, slots=True)
class ReleaseConfirmed:
    """MOR-5400: an owed release confirmed by a later verified RECEIVE poll.

    The radio's ordinary state poll answered receive, solicited and verified,
    strictly newer than the last PTT-off write. Settles the owed release the
    way a confirmed readback would; carries no effect and no second state.
    """


@dataclass(frozen=True, slots=True)
class AbortFailed:
    token: EffectToken
    operation: AbortOperation
    error: str


ManagedTxEvent: TypeAlias = (
    PttDown
    | PttUp
    | TransmitOn
    | ForceOff
    | RetryForceReceive
    | ReleaseGivenUp
    | ReleaseConfirmed
    | ActuationSettled
    | AbortFailed
)


@dataclass(frozen=True, slots=True)
class ManagedTxTransition:
    state: ManagedTxState
    outcome: ManagedTxOutcome
    effects: tuple[ManagedTxEffect, ...] = ()
    reason: ManagedTxRefusalReason | None = None


def submission_refusal_reason(
    submission: object, owner: str | None = None
) -> ManagedTxRefusalReason:
    """Read this rejected receipt, without consulting mutable authority state."""
    if getattr(submission, "outcome", None) is not ManagedTxOutcome.REJECTED:
        return ManagedTxRefusalReason.OTHER
    transition = getattr(submission, "transition", None)
    reason = getattr(transition, "reason", None)
    if isinstance(reason, ManagedTxRefusalReason):
        return reason
    intent = getattr(getattr(transition, "state", None), "intent", None)
    owner_token = getattr(intent, "owner_token", None)
    if (
        getattr(intent, "kind", None) is ManagedTxIntentKind.PTT
        and bool(owner_token)
        and owner_token != owner
    ):
        return ManagedTxRefusalReason.TX_HELD_BY_OTHER
    return ManagedTxRefusalReason.OTHER


def _token(
    state: ManagedTxState,
    provider_generation: int,
    attempt_id: str,
    effect_epoch: int | None = None,
) -> EffectToken:
    return EffectToken(
        provider_generation,
        state.effect_epoch if effect_epoch is None else effect_epoch,
        attempt_id,
    )


def _on(
    state: ManagedTxState,
    event: PttDown | TransmitOn,
    intent: ManagedTxIntent,
    operation: ActuationOperation,
) -> ManagedTxTransition:
    epoch = state.effect_epoch + 1
    token = _token(state, event.provider_generation, event.attempt_id, epoch)
    effect = ManagedTxEffect(operation, token)
    next_state = replace(
        state,
        intent=intent,
        release_plan=ReleasePlan.PTT_RELEASE,
        tx_started_at_monotonic=event.tx_started_at_monotonic,
        tot_deadline_monotonic=event.tot_deadline_monotonic,
        effect_epoch=epoch,
        pending_effect=effect,
        current_abort_token=None,
        last_error=None,
        notice=None,
    )
    return ManagedTxTransition(next_state, ManagedTxOutcome.ACCEPTED, (effect,))


def _settle(state: ManagedTxState, event: ActuationSettled) -> ManagedTxTransition:
    pending = state.pending_effect
    if (
        pending is None
        or event.token != pending.token
        or event.operation is not pending.operation
    ):
        return ManagedTxTransition(state, ManagedTxOutcome.STALE)

    diagnostic = ActuationDiagnostic(
        event.operation, event.result, event.token.attempt_id
    )
    settled = replace(state, pending_effect=None, last_actuation=diagnostic)
    if event.operation is ActuationOperation.FORCE_RECEIVE:
        settled = replace(
            settled,
            release_plan=(
                None
                if event.result is ActuationResult.ACCEPTED
                else settled.release_plan
            ),
            # MOR-5433 notices live in ``notice`` and are untouched here:
            # a clean release must not clear them, and the next accepted
            # key clears them in ``_on``.
            last_error=(
                None
                if event.result is ActuationResult.ACCEPTED
                else event.error or event.result.value
            ),
        )
    elif event.result is ActuationResult.ACCEPTED:
        settled = replace(settled, last_error=None)
    else:
        settled = replace(
            settled,
            intent=ManagedTxIntent.rx(),
            release_plan=ReleasePlan.FORCE_RELEASE,
            tx_started_at_monotonic=None,
            tot_deadline_monotonic=None,
            last_error=(
                event.rejection_reason.value
                if event.result is ActuationResult.REJECTED
                and (
                    event.refusal_reason is not None
                    or event.error in (None, ActuationResult.REJECTED.value)
                )
                else event.error or event.result.value
            ),
        )
    return ManagedTxTransition(settled, ManagedTxOutcome.APPLIED)


def reduce_managed_tx(
    state: ManagedTxState, event: ManagedTxEvent
) -> ManagedTxTransition:
    """Return the next immutable state and its declarative effect plan."""
    if isinstance(event, PttDown):
        if state.intent == ManagedTxIntent.ptt(event.owner_token):
            return ManagedTxTransition(state, ManagedTxOutcome.ACCEPTED)
        if state.intent.kind is not ManagedTxIntentKind.RX:
            return ManagedTxTransition(
                state,
                ManagedTxOutcome.REJECTED,
                reason=(
                    ManagedTxRefusalReason.TX_HELD_BY_OTHER
                    if state.intent.kind is ManagedTxIntentKind.PTT
                    else ManagedTxRefusalReason.OTHER
                ),
            )
        return _on(
            state,
            event,
            ManagedTxIntent.ptt(event.owner_token),
            ActuationOperation.PTT_ON,
        )

    if isinstance(event, TransmitOn):
        if state.intent.kind is ManagedTxIntentKind.TRANSMIT:
            return ManagedTxTransition(state, ManagedTxOutcome.ACCEPTED)
        if state.intent.kind is not ManagedTxIntentKind.RX:
            return ManagedTxTransition(
                state,
                ManagedTxOutcome.REJECTED,
                reason=ManagedTxRefusalReason.TX_HELD_BY_OTHER,
            )
        return _on(
            state,
            event,
            ManagedTxIntent(ManagedTxIntentKind.TRANSMIT),
            ActuationOperation.TRANSMIT_ON,
        )

    if isinstance(event, PttUp):
        if state.intent != ManagedTxIntent.ptt(event.owner_token):
            return ManagedTxTransition(state, ManagedTxOutcome.REJECTED)
        effect = ManagedTxEffect(
            ActuationOperation.FORCE_RECEIVE,
            _token(state, event.provider_generation, event.attempt_id),
        )
        next_state = replace(
            state,
            intent=ManagedTxIntent.rx(),
            tx_started_at_monotonic=None,
            tot_deadline_monotonic=None,
            pending_effect=effect,
        )
        return ManagedTxTransition(next_state, ManagedTxOutcome.ACCEPTED, (effect,))

    if isinstance(event, RetryForceReceive):
        if (
            state.intent.kind is not ManagedTxIntentKind.RX
            or state.release_plan is None
            or state.pending_effect is not None
        ):
            return ManagedTxTransition(state, ManagedTxOutcome.REJECTED)
        epoch = state.effect_epoch + 1
        effect = ManagedTxEffect(
            ActuationOperation.FORCE_RECEIVE,
            _token(state, event.provider_generation, event.attempt_id, epoch),
        )
        next_state = replace(
            state,
            effect_epoch=epoch,
            pending_effect=effect,
        )
        return ManagedTxTransition(next_state, ManagedTxOutcome.ACCEPTED, (effect,))

    if isinstance(event, ReleaseGivenUp):
        if (
            state.intent.kind is not ManagedTxIntentKind.RX
            or state.release_plan is None
            or state.pending_effect is not None
        ):
            return ManagedTxTransition(state, ManagedTxOutcome.REJECTED)
        return ManagedTxTransition(
            replace(
                state,
                release_plan=None,
                current_abort_token=None,
                last_error=None,
                notice=RELEASE_UNCONFIRMED_NOTICE,
            ),
            ManagedTxOutcome.APPLIED,
        )

    if isinstance(event, ReleaseConfirmed):
        if (
            state.intent.kind is not ManagedTxIntentKind.RX
            or state.release_plan is None
            or state.pending_effect is not None
        ):
            return ManagedTxTransition(state, ManagedTxOutcome.REJECTED)
        # The same clearing a confirmed FORCE_RECEIVE readback performs in
        # ``_settle``: no debt, no stale error, notices untouched.
        return ManagedTxTransition(
            replace(state, release_plan=None, last_error=None),
            ManagedTxOutcome.APPLIED,
        )

    if isinstance(event, ForceOff):
        epoch = state.effect_epoch + 1
        force_effect = (
            None
            if event.provider_generation is None
            else ManagedTxEffect(
                ActuationOperation.FORCE_RECEIVE,
                _token(state, event.provider_generation, event.attempt_id, epoch),
            )
        )
        next_state = replace(
            state,
            intent=ManagedTxIntent.rx(),
            release_plan=ReleasePlan.FORCE_RELEASE,
            tx_started_at_monotonic=None,
            tot_deadline_monotonic=None,
            effect_epoch=epoch,
            pending_effect=force_effect,
            current_abort_token=None if force_effect is None else force_effect.token,
            abort_errors=(),
        )
        effects = () if force_effect is None else (force_effect,)
        return ManagedTxTransition(next_state, ManagedTxOutcome.ACCEPTED, effects)

    if isinstance(event, ActuationSettled):
        return _settle(state, event)

    if isinstance(event, AbortFailed):
        if event.token != state.current_abort_token:
            return ManagedTxTransition(state, ManagedTxOutcome.STALE)
        error = AbortError(event.operation, event.error)
        return ManagedTxTransition(
            replace(state, abort_errors=(*state.abort_errors, error)),
            ManagedTxOutcome.APPLIED,
        )

    assert_never(event)
