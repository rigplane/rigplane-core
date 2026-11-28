"""Normalized read-only view of one managed-transmit authority snapshot."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from math import floor
from typing import assert_never

from rigplane.core.tx_observation import ObservedPtt
from rigplane.runtime.managed_tx_authority import ManagedTxProjection
from rigplane.runtime.managed_tx_state import ManagedTxIntent, ManagedTxIntentKind

from .api_contract import ManagedTransmitDocument, ManagedTxIntentRecord  # noqa: TID251

__all__ = ["build_managed_tx_view"]


def build_managed_tx_view(
    projection: ManagedTxProjection | None,
    observed_ptt: ObservedPtt,
    *,
    sampled_at: datetime,
) -> ManagedTransmitDocument:
    """Serialize one authority snapshot and independent observed PTT evidence.

    THE producer of the managed-transmit document record (MOR-4279): the
    HTTP endpoint and the control-WS ``managed_transmit_changed`` event
    serialize this same typed record.
    """

    sampled_at_text = _utc_milliseconds(sampled_at)
    if projection is None:
        return {
            "schemaVersion": 1,
            "sampledAt": sampled_at_text,
            "managedTransmit": {
                "status": "unavailable",
                "reason": "authority_not_composed",
            },
            "txObservation": {"observedPtt": observed_ptt.value},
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
    document: ManagedTransmitDocument = {
        "schemaVersion": 1,
        "sampledAt": sampled_at_text,
        "managedTransmit": {
            "status": "available",
            "intent": _intent_view(state.intent),
            "releaseRequired": state.release_required,
            "lastError": state.last_error,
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
        "txObservation": {"observedPtt": observed_ptt.value},
    }
    if state.last_force_off is not None:
        # Present only with an outcome (MOR-4927): documents without one keep
        # their exact pre-MOR-4927 shape for strict older readers.
        document["managedTransmit"]["lastForceOff"] = state.last_force_off.value
    return document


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
