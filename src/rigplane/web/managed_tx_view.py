"""Normalized read-only view of one managed-transmit authority snapshot."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from math import floor
from typing import Literal, assert_never

from rigplane.core.tx_observation import ObservedPtt
from rigplane.runtime.managed_tx_authority import ManagedTxProjection
from rigplane.runtime.managed_tx_state import ManagedTxIntent, ManagedTxIntentKind

from .api_contract import (  # noqa: TID251
    ManagedTransmitDocument,
    ManagedTxIntentRecord,
    TxObservationRecord,
)

__all__ = ["build_managed_tx_view"]


def build_managed_tx_view(
    projection: ManagedTxProjection | None,
    observed_ptt: ObservedPtt,
    *,
    sampled_at: datetime,
    tx_readback_supported: bool = True,
) -> ManagedTransmitDocument:
    """Serialize one authority snapshot and independent observed PTT evidence.

    THE producer of the managed-transmit document record (MOR-4279): the
    HTTP endpoint and the control-WS ``managed_transmit_changed`` event
    serialize this same typed record. ``tx_readback_supported`` is the
    profile-declared ``tx_readback`` capability: whether a TX-state reading
    can arrive at all (MOR-5433 round 2).
    """

    sampled_at_text = _utc_milliseconds(sampled_at)
    # MOR-5433 round 4: `txObservation` keeps exactly the shape it had
    # before this feature — a browser tab opened before a server upgrade
    # validates it with an exact key set and must not reject every
    # snapshot. The readback capability therefore travels inside
    # `managedTransmit`, whose validator tolerates extra keys.
    observation: TxObservationRecord = {"observedPtt": observed_ptt.value}
    tx_readback: Literal["supported", "unsupported"] = (
        "supported" if tx_readback_supported else "unsupported"
    )
    if projection is None:
        return {
            "schemaVersion": 1,
            "sampledAt": sampled_at_text,
            "managedTransmit": {
                "status": "unavailable",
                "reason": "authority_not_composed",
                "txReadback": tx_readback,
            },
            "txObservation": observation,
        }

    state = projection.state
    has_deadline = state.tot_deadline_monotonic is not None
    has_remaining = projection.remaining_tot_seconds is not None
    if has_deadline != has_remaining:
        raise ValueError("TOT deadline and remaining time disagree")
    active = has_deadline
    remaining_ms = (
        None if not active else max(0, floor(projection.remaining_tot_seconds * 1000))
    )
    return {
        "schemaVersion": 1,
        "sampledAt": sampled_at_text,
        "managedTransmit": {
            "status": "available",
            "intent": _intent_view(state.intent),
            "releaseRequired": state.release_required,
            "lastError": state.last_error or projection.arm_failure_reason,
            "notice": state.notice,
            "txReadback": tx_readback,
            "lastActuation": (
                None
                if state.last_actuation is None
                else {
                    "operation": state.last_actuation.operation.value,
                    "result": state.last_actuation.result.value,
                    "attemptId": state.last_actuation.attempt_id,
                }
            ),
            "abortErrors": [
                {"operation": error.operation.value, "error": error.error}
                for error in state.abort_errors
            ],
            "tot": {
                "configuredSeconds": projection.configured_tot_seconds,
                "active": active,
                "remainingMs": remaining_ms,
                "expiresAt": (
                    None
                    if remaining_ms is None
                    else _utc_milliseconds(
                        sampled_at + timedelta(milliseconds=remaining_ms)
                    )
                ),
            },
        },
        "txObservation": observation,
    }


def _intent_view(intent: ManagedTxIntent) -> ManagedTxIntentRecord:
    if intent.kind is ManagedTxIntentKind.RX:
        return {"kind": "rx"}
    if intent.kind is ManagedTxIntentKind.TRANSMIT:
        return {"kind": "transmit"}
    if intent.kind is ManagedTxIntentKind.PTT:
        assert intent.owner_token is not None
        return {"kind": "ptt", "owner": intent.owner_token}
    assert_never(intent.kind)


def _utc_milliseconds(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("sampled_at must be timezone-aware")
    return (
        value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )
