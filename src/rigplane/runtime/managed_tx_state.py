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


class ForceOffOutcome(StrEnum):
    """What the latest force-off found (MOR-4927).

    Closed producer vocabulary for ``managedTransmit.lastForceOff``.
    Receivers must keep or ignore unknown values.
    """

    #: No radio provider to command and no release owed: nothing can be
    #: keyed through this authority, so the force-off creates no debt.
    NOTHING_TO_RELEASE = "nothing_to_release"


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
    abort_errors: tuple[AbortError, ...] = ()
    last_force_off: ForceOffOutcome | None = None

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
    #: Release only what this authority owes (MOR-4927). With no provider and
    #: no debt, record ``NOTHING_TO_RELEASE`` instead of new debt. Internal
    #: callers that hold evidence of a keyed rig (the MOR-4186 startup
    #: release) keep the default and record the debt.
    owed_only: bool = False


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
    if submission_refused_for_release_debt(submission):
        return ManagedTxRefusalReason.RELEASE_IN_PROGRESS
    intent = getattr(getattr(transition, "state", None), "intent", None)
    owner_token = getattr(intent, "owner_token", None)
    if (
        getattr(intent, "kind", None) is ManagedTxIntentKind.PTT
        and bool(owner_token)
        and owner_token != owner
    ):
        return ManagedTxRefusalReason.TX_HELD_BY_OTHER
    return ManagedTxRefusalReason.OTHER


def submission_refused_for_release_debt(submission: object) -> bool:
    """Whether a refused receipt proves a release is still owed (MOR-3810).

    Only the receipt's immutable transition state is evidence (the MOR-3684
    discipline): a rejected key-down returns the held state, and
    ``release_required`` together with an RX intent means a release is
    being sought, not a latched transmit (which also owes a release) or a
    missing authority.
    """
    state = getattr(getattr(submission, "transition", None), "state", None)
    return (
        getattr(submission, "outcome", None) is ManagedTxOutcome.REJECTED
        and state is not None
        and bool(getattr(state, "release_required", False))
        and getattr(getattr(state, "intent", None), "kind", None)
        is ManagedTxIntentKind.RX
    )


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
        last_force_off=None,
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
        if state.intent.kind is not ManagedTxIntentKind.RX or state.release_required:
            return ManagedTxTransition(
                state,
                ManagedTxOutcome.REJECTED,
                reason=(
                    ManagedTxRefusalReason.RELEASE_IN_PROGRESS
                    if state.intent.kind is ManagedTxIntentKind.RX
                    else ManagedTxRefusalReason.TX_HELD_BY_OTHER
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
        if state.intent.kind is not ManagedTxIntentKind.RX or state.release_required:
            return ManagedTxTransition(
                state,
                ManagedTxOutcome.REJECTED,
                reason=(
                    ManagedTxRefusalReason.RELEASE_IN_PROGRESS
                    if state.intent.kind is ManagedTxIntentKind.RX
                    else ManagedTxRefusalReason.TX_HELD_BY_OTHER
                ),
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

    if isinstance(event, ForceOff):
        if (
            event.owed_only
            and event.provider_generation is None
            and state.release_plan is None
        ):
            # No radio to command and nothing owed (MOR-4927): a release debt
            # here could only be cleared by a radio that is not there. A rig
            # found keyed when it returns is released by the startup release.
            return ManagedTxTransition(
                replace(
                    state,
                    last_force_off=ForceOffOutcome.NOTHING_TO_RELEASE,
                    abort_errors=(),
                ),
                ManagedTxOutcome.ACCEPTED,
            )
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
            last_force_off=None,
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
