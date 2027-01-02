"""Control WebSocket handler — JSON commands, events, state."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Literal, TypedDict

from ..._bounded_queue import BoundedQueue
from ...commands._frame import build_civ_frame
from ...core.command_service import (
    CommandExecutionResult,
    CommandService,
    admitted_level_for_intent,
    command_intent_from_request,
    resolve_power_level_target,
)
from ...core.command_dispatch import (
    CommandUnsupportedError,
    _int_param,
    _raw_int_level_from_param,
    command_descriptor,
    command_descriptors,
    enqueue_command_intent,
    prepare_command_intent,
)
from ...core.exceptions import (
    CommandError,
    CommandRejectedError,
    MemoryStoreRejectedError,
    ReceiverNotSelectedError,
    VfoNotRestoredError,
)
from ...core.exceptions import TimeoutError as RigplaneTimeoutError
from ...core.radio_protocol import TuningSource, physical_write_outcome_commands
from ...core.radio_transport import control_transport_of
from ...core.state_pipeline_contracts import CommandIntent, CommandSource, FieldPath
from ...core.types import MemoryProfile
from ...runtime.controller_authority import (
    ControllerAuthority,
    ControllerError,
    ControllerTicket,
    received_in_doubt,
)
from ...core.state_store import FreshnessState, StateStore
from ..monitor_mute import MonitorMuteState, apply_monitor_mute  # noqa: TID251
from ..mod_input_warning import (  # noqa: TID251
    ModInputWarningHost,
    warn_when_mod_input_blocks_voice,
)
from ...profiles import (
    CwTextSendCancelledError,
    MemoryWriteUnverifiedError,
    RadioProfile,
    admit_memory_clear,
    admit_memory_write,
    cw_text_sender,
    resolve_radio_profile,
)
from ...profiles.control_domain import encode_legacy_control, validate_control_raw_value
from ...runtime._poller_types import (
    POSITIVE_TX_ADMISSION_REJECTED,
    ControlReleases,
    SetNarrow,
    is_tuner_stop,
)
from ...runtime._dual_rx_runtime import require_receiver_for_profile
from ...runtime.local_tx_work import received_work_is_current
from ...runtime.tx_interlock import (
    RfState,
    TxInterlockRefusal,
    classify_raw_civ_frame_tx_family,
    evaluate_tx_interlock,
    is_exact_raw_stop_frame,
    is_exact_raw_transmission_end_frame,
    resolve_rf_state,
    send_civ_frame,
)
from ...runtime.managed_tx_authority import (
    ManagedTxAuthority,
    ManagedTxSubmission,
    TxChannel,
    TxKey,
)
from ...runtime.managed_tx_state import (
    ActuationOperation,
    ManagedTxActuationRefused,
    ManagedTxIntentKind,
    ManagedTxOutcome,
    ManagedTxRefusalReason,
    submission_refusal_reason,
)
from ..protocol import (  # noqa: TID251
    decode_json,
    encode_json,
)
from ..api_contract import AudioRetryResult  # noqa: TID251
from ..radio_poller import (  # noqa: TID251
    CommandQueue,
    ResetFilterWidth,
    ScanSetDfSpan,
    ScanSetResume,
    ScanStart,
    ScanStop,
    SelectVfo,
    SendCiv,
    SetAcc1ModLevel,
    SetAgc,
    SetAgcTimeConstant,
    SetAntenna1,
    SetAntenna2,
    SetApf,
    SetAutoNotch,
    SetBand,
    SetCompressor,
    SetCompressorLevel,
    SetBreakIn,
    SetCwPitch,
    SetDataMode,
    SetKeySpeed,
    SetDialLock,
    SetDigiSel,
    SetDualWatch,
    SetFilter,
    SetFilterShape,
    SetFilterWidth,
    SetFreq,
    SetVfoFreq,
    SetIfShift,
    SetIpPlus,
    SetLanModLevel,
    SetManualNotch,
    SetMicGain,
    SetMode,
    SetMonitor,
    SetMonitorGain,
    SetNB,
    SetNBLevel,
    SetNotchFilter,
    SetNR,
    SetNRLevel,
    SetPbtInner,
    SetPbtOuter,
    SetPower,
    SetPowerstat,
    SetPreamp,
    SetRitFrequency,
    SetRitStatus,
    SetRitTxStatus,
    SetRxAntennaAnt1,
    SetRxAntennaAnt2,
    SetScopeCenterType,
    SetScopeDuringTx,
    SetScopeEdge,
    SetScopeFixedEdge,
    SetScopeDual,
    SetScopeMode,
    SetScopeRbw,
    SetScopeSpeed,
    SetScopeRef,
    SetScopeHold,
    SetScopeVbw,
    SetSplit,
    SetSystemDate,
    SetSystemTime,
    SetTwinPeak,
    SetTunerStatus,
    SetDriveGain,
    SetUsbModLevel,
    SetVox,
    SwitchScopeReceiver,
    VfoEqualize,
    VfoSwap,
    SetMainSubTracking,
    SetSsbTxBandwidth,
    SetManualNotchWidth,
    SetBreakInDelay,
    SetVoxGain,
    SetAntiVoxGain,
    SetVoxDelay,
    SetNbDepth,
    SetNbWidth,
    SetDashRatio,
    SetRxAntenna,
    SetMemoryMode,
    MemoryWrite,
    MemoryToVfo,
    MemoryClear,
    SetMemoryContents,
    SetBsr,
    SetDataOffModInput,
    SetData1ModInput,
    SetData2ModInput,
    SetData3ModInput,
    SetAudioPeakFilter,
    SetDigiselShift,
    SetRefAdjust,
    SetCivTransceive,
    SetCivOutputAnt,
    SetAfMute,
    SetTuningStep,
    SetXfcStatus,
    SetUtcOffset,
    SetQuickSplit,
    SetQuickDualWatch,
    QuickSplit,
    QuickDualWatch,
    QuickDwTrigger,
    QuickSplitTrigger,
    Speak,
)
from ..runtime_helpers import (  # noqa: TID251
    VFO_CAPABILITY_TAGS,
    classify_radio_health,
    primary_receiver_snapshot_ids,
    projected_tuning_source_tag,
    projected_vfo_capability_tags,
    radio_ready,
    runtime_capabilities,
    vfo_select_supported,
)
from ..transport import BackpressureSource, Connection  # noqa: TID251
from ..transport.peer_link import Arrival  # noqa: TID251
from ...ws import WS_OP_TEXT  # noqa: TID251

if TYPE_CHECKING:
    from ...radio_protocol import Radio

from ...capabilities import (
    CAP_AF_LEVEL,
    CAP_ANTENNA,
    CAP_AUDIO,
    CAP_BAND_EDGE,
    CAP_BREAK_IN,
    CAP_CW,
    CAP_DATA_MODE,
    CAP_DUAL_WATCH,
    CAP_FILTER_WIDTH_RADIO_DEFAULT,
    CAP_POWER_CONTROL,
    CAP_SYSTEM_SETTINGS,
    CAP_TUNER,
    CAP_TUNING_STEP,
    CAP_XFC,
)
from ...radio_protocol import (
    AudioRetryCapable,
    CivCommandCapable,
    ControlDomainCapable,
    MemoryCapable,
    PowerControlCapable,
    ProviderOwnedStateCapable,
    provider_state_vfo_scheme,
)

__all__ = ["ControlHello", "ControlHandler", "control_hello_message"]

logger = logging.getLogger(__name__)

# Intent param carrying the TX owner `_enqueue_command` checked (MOR-3537).
_TX_OWNER_PARAM = "_tx_owner"
# Refusal wording when another owner holds the transmitter.
_TX_HOLDER_CONFLICT = "another client is transmitting"

#: Unsent bytes a data channel may hold before state updates are held back: a full
#: state (about 51 kB on an FTX-1) and some small deltas behind it, so a link that
#: keeps up gets every delta.
_STATE_BACKLOG_BYTES = 64 * 1024
#: At or below this many unsent bytes the channel counts as drained, and a state of
#: any size is sent.
_STATE_DRAINED_BYTES = 4 * 1024
#: How often a held-back channel is asked whether it has drained.
_STATE_DRAIN_POLL_S = 0.05


def _state_may_follow(source: BackpressureSource, state_end: int) -> bool:
    """Whether a state of any size may be sent: no earlier one still waits."""
    waiting = source.buffered_bytes()
    return (
        waiting <= _STATE_DRAINED_BYTES
        or source.accepted_bytes() - waiting >= state_end
    )


class _CwTxHeldByOther(ControllerError):  # type: ignore[misc, unused-ignore]
    def __init__(self) -> None:
        super().__init__(ManagedTxRefusalReason.TX_HELD_BY_OTHER)

    def __str__(self) -> str:
        return _TX_HOLDER_CONFLICT


class _ManagedPttRefused(CommandRejectedError):
    def __init__(self, message: str, reason: ManagedTxRefusalReason) -> None:
        super().__init__(message)
        self.reason = reason


class _ControlHelloRequired(TypedDict):
    type: Literal["hello"]
    proto: int
    server: str
    version: str
    radio: str
    connected: bool
    radio_ready: bool
    capabilities: list[str]


class ControlHello(_ControlHelloRequired, total=False):
    """The control-channel ``hello`` (server -> client) as ONE typed
    producer output: the handler sends it, and the api-channel payload
    contract and golden documents commit the same keys in the same
    order (key order is the wire order —
    :func:`control_hello_message` builds it, nothing else)."""

    commandOutcomes: list[str]


def control_hello_message(
    *,
    version: str,
    radio: str,
    connected: bool,
    radio_ready: bool,
    capabilities: Iterable[str],
    command_outcomes: Iterable[str] = (),
) -> ControlHello:
    """Build the control-channel ``hello`` payload (MOR-4489).

    The first server text frame on the control channel: it proves the
    attach (the control channel has no separate ack). ``capabilities``
    is the active radio's projected tag set; the builder sorts it, so
    the wire list is stable. ``command_outcomes`` are the commands that end
    with what the radio really did (MOR-7239); the key is absent without any.
    """
    hello = ControlHello(
        type="hello",
        proto=1,
        server="rigplane",
        version=version,
        radio=radio,
        connected=connected,
        radio_ready=radio_ready,
        capabilities=sorted(capabilities),
    )
    if outcomes := sorted(command_outcomes):
        hello["commandOutcomes"] = outcomes
    return hello


def _ptt_refusal_names_holder(submission: object, owner: str | None) -> bool:
    """Whether a refused managed-PTT receipt proves another PTT owner held.

    Only the receipt's immutable transition state is evidence: a rejected
    PttDown returns the held intent (``reduce_managed_tx``). A latched
    TRANSMIT intent holds no owner in its state, so it never names a
    holder here.
    """
    state = getattr(getattr(submission, "transition", None), "state", None)
    intent = getattr(state, "intent", None)
    return (
        getattr(submission, "outcome", None) is ManagedTxOutcome.REJECTED
        and intent is not None
        and getattr(intent, "kind", None) is ManagedTxIntentKind.PTT
        and bool(intent.owner_token)
        and intent.owner_token != owner
    )


def _queue_refused_for_ptt_holder(
    exc: BaseException, pending: asyncio.Task[Any] | None, owner: str | None
) -> bool:
    """Bind the holder wording to the queue's admission-rejection path only."""
    if (
        not isinstance(exc, CommandError)
        or isinstance(exc, CommandRejectedError)
        or str(exc) != POSITIVE_TX_ADMISSION_REJECTED
    ):
        return False
    return (
        pending is not None
        and pending.done()
        and not pending.cancelled()
        and pending.exception() is None
        and _ptt_refusal_names_holder(pending.result(), owner)
    )


@dataclass(slots=True)
class _ControlCommandExecutor:
    handler: "ControlHandler"
    wait_for_completion: bool = True
    recall_queued: asyncio.Event | None = None

    async def execute(self, intent: CommandIntent) -> CommandExecutionResult:
        return await self.handler._execute_intent(  # noqa: SLF001
            intent,
            wait_for_completion=self.wait_for_completion,
            recall_queued=self.recall_queued,
        )


@dataclass(frozen=True, slots=True)
class _CommandMetadataQueue:
    queue: Any
    command_id: str
    source: CommandSource
    session_id: str | None
    command_service: CommandService
    recall_queued: asyncio.Event | None = None
    limits: dict[str, float] = field(default_factory=dict)

    def put(self, command: Any) -> None:
        try:
            self.queue.put(
                command,
                command_id=self.command_id,
                source=self.source,
                session_id=self.session_id,
                command_service=self.command_service,
                **self.limits,
            )
        except TypeError:
            self.queue.put(command)

    def put_ordered(
        self,
        command: Any,
        *,
        future: asyncio.Future[None] | None = None,
    ) -> None:
        try:
            self.queue.put_ordered(
                command,
                future=future,
                command_id=self.command_id,
                source=self.source,
                session_id=self.session_id,
                command_service=self.command_service,
                **self.limits,
            )
        except TypeError:
            self.queue.put_ordered(command, future=future)


def _level_for_power(value: Any, radio: Any) -> int:
    """Coerce ``set_rf_power``/``set_power``'s type-dispatched level param.

    MOR-1579: dispatch on JSON type, never magnitude. A JSON float in
    ``[0.0, 1.0]`` is normalized — scaled to the radio's native wire
    range: 0-255 for Icom CI-V (``native_power_unit == "raw_255"``), or
    0-``max_watts`` for Yaesu CAT (``native_power_unit == "watts"``,
    using ``radio.profile.max_watts`` — the exact inverse of the ratio
    :meth:`backends.yaesu_cat.observations.ObservationBuilder._normalize_power_level`
    applies when reporting watts *back* as a normalized state value). A
    bare int is already the documented raw/watts value (HTTP/WS command
    catalog: "0-255 raw (Icom CI-V); watts (Yaesu CAT)") and is used
    as-is, regardless of unit — this restores ``set_rf_power(level=50)``
    on a watts radio to 50 W, which the old magnitude heuristic also
    produced (any value ``> 1`` passed through raw) but by accident of
    bucketing on magnitude rather than by declared type.
    """
    # The resolved byte keeps the profile-level (USB) meaning on every
    # transport (MOR-6506): a per-transport wire byte is converted at the
    # CI-V edge, in IcomRadio.set_rf_power.
    native, _ = resolve_power_level_target(
        value,
        power_native_unit=getattr(radio, "native_power_unit", "raw_255"),
        power_max_watts=getattr(getattr(radio, "profile", None), "max_watts", None),
        power_min_watts=getattr(getattr(radio, "profile", None), "min_watts", None),
        power_write_quantum=getattr(
            getattr(radio, "profile", None), "power_write_quantum", None
        ),
    )
    return int(native)


def _command_profile(
    radio: "Radio | None", configured_model: str | None = None
) -> RadioProfile | None:
    """The profile that admits a VFO command: the radio's own, or its model's.

    ``configured_model`` is tried last, the order in which the capability
    documents find the profile they publish.
    """
    profile = getattr(radio, "profile", None)
    if isinstance(profile, RadioProfile):
        return profile
    for model in (getattr(radio, "model", None), configured_model):
        if isinstance(model, str) and model.strip():
            try:
                return resolve_radio_profile(model=model)
            except KeyError:
                continue
    return None


def _refuse_unsupported_receiver(radio: Any, receiver: int, *, operation: str) -> None:
    """Refuse an unsupported receiver before enqueue (MOR-2484).

    Thin gate over the single runtime seat
    (:func:`require_receiver_for_profile`) for profiled radios; the
    profile-less fallback keeps the pre-MOR-2484 ``ValueError`` contract
    that ``test_enqueue_command_errors`` pins (a capabilities-only test
    double admits 0/1 via ``dual_rx``, refuses anything else).
    """
    if radio is None:
        return
    profile = getattr(radio, "profile", None)
    if not isinstance(profile, RadioProfile):
        capabilities = getattr(radio, "capabilities", None)
        receiver_count = (
            2
            if isinstance(capabilities, (set, frozenset)) and "dual_rx" in capabilities
            else 1
        )
        if 0 <= receiver < receiver_count:
            return
        raise ValueError(
            f"receiver={receiver} is not supported by active profile "
            f"(receivers={receiver_count})"
        )
    require_receiver_for_profile(profile, receiver, operation=operation)


# Commands whose control a shipped profile may declare a ``quantization =
# "reject"`` scalar domain for. Display-only entries carrying a band but no
# quantization (pbt_inner/pbt_outer, IC-7610 nb_depth/nr_level) are
# deliberately absent; a radio publishing no domain for an entry here is a
# no-op as well. Both limits are pinned by
# tests/test_handlers_coverage.py::test_enqueue_display_only_control_without_quantization_is_not_domain_checked
# and ::test_enqueue_icom_nb_level_without_reject_domain_is_not_domain_checked.
_PUBLISHED_DOMAIN_COMMANDS: dict[str, tuple[str, str]] = {
    "set_notch_filter": ("manual_notch_freq", "value"),
    "set_if_shift": ("if_shift", "offset"),
    "set_cw_pitch": ("cw_pitch", "value"),
    "set_nr_level": ("nr_level", "level"),
    "set_nb_level": ("nb_level", "level"),
    "set_rit_frequency": ("rit", "freq"),
}

_LEGACY_DOMAIN_KEYS = (
    "raw_min",
    "raw_max",
    "display_min",
    "display_max",
    "decode_quantum",
    "encode_rounding",
)


def _published_controls(radio: object) -> Mapping[str, object] | None:
    """Return the active profile's published control table, if any."""
    controls = getattr(getattr(radio, "profile", None), "controls", None)
    return controls if isinstance(controls, Mapping) else None


def _published_control_entry(
    radio: object, control: str
) -> Mapping[str, object] | None:
    """Return the active profile's declaration for *control*, if any."""
    controls = _published_controls(radio)
    entry = controls.get(control) if controls is not None else None
    return entry if isinstance(entry, Mapping) else None


def _refuse_off_domain_control(
    radio: object, name: str, params: Mapping[str, Any]
) -> None:
    """Refuse an off-domain value for a command whose control publishes a domain.

    ``set_notch_filter`` already answers ``400 invalid_request`` for a
    position outside the radio's published ``manual_notch_freq`` domain;
    every command in ``_PUBLISHED_DOMAIN_COMMANDS`` gets the same ingress
    check, so an off-domain value is refused before it is queued instead
    of being ACKed and dropped by the backend. Normalized domains carrying
    ``quantization = "reject"`` are validated as raw values and complete
    legacy rational domains as display values; a control the active
    profile does not publish is left untouched.
    """
    mapped = _PUBLISHED_DOMAIN_COMMANDS.get(name)
    if mapped is None:
        return
    control, param = mapped
    value = params.get(param)
    if value is None:
        return
    if isinstance(radio, ControlDomainCapable) and (
        radio.control_display_bounds(control) is not None
    ):
        raw = _int_param(value, param)
        if radio.decode_control_raw(control, raw) is None:
            raise ValueError(
                f"{control} value {raw!r} is outside the radio's published "
                f"{control} domain"
            )
        return
    entry = _published_control_entry(radio, control)
    if entry is None:
        return
    controls = _published_controls(radio)
    if entry.get("quantization") == "reject":
        validate_control_raw_value(controls, control, _int_param(value, param))
        return
    if all(key in entry for key in _LEGACY_DOMAIN_KEYS):
        encode_legacy_control(controls, control, _int_param(value, param))


def _notch_position_from_param(radio: "Radio | None", params: dict[str, Any]) -> int:
    """Resolve the raw manual-notch position for ``set_notch_filter``.

    Radios publishing a ``manual_notch_freq`` domain take any raw position
    that domain admits (validated at ingress by
    ``_refuse_off_domain_control``). Every other radio follows the
    documented raw 0-255 integer wire contract shared with
    ``set_rf_gain``/``set_sql``/``set_squelch``, enforced by the same
    coercion (``command_dispatch._raw_int_level_from_param``), which
    raises before the command is queued.
    """
    value = params["value"]
    if _published_control_entry(radio, "manual_notch_freq") is not None:
        position: int = _int_param(value, "value")
        return position
    wire_level: int = _raw_int_level_from_param(value)
    return wire_level


def _with_admitted_level(
    intent: CommandIntent, details: dict[str, Any]
) -> dict[str, Any]:
    """Attach the intent's admitted normalized target to its response result.

    Additive optional ``admitted_level`` for ``set_af_level``/
    ``set_rf_power``/``set_power`` only; every legacy key stays untouched,
    and an intent without a valid target returns *details* as-is.
    """
    if intent.name not in ("set_af_level", "set_rf_power", "set_power"):
        return details
    admitted = admitted_level_for_intent(intent)
    if admitted is None or "admitted_level" in details:
        return details
    return {**details, "admitted_level": admitted}


def _observed_receiver_mode(server: Any, receiver: int) -> str | None:
    """The state store's fresh observed mode for *receiver*, if any.

    Snapshots key the primary receiver under "0" (legacy Icom poller) or
    "main" (Yaesu CAT, rigctld) — see
    ``runtime/computer_sound_data._SNAPSHOT_RECEIVER_IDS`` — so both spellings are
    probed, "0" first to preserve the historical Icom-first lookup order
    documented on ``primary_receiver_snapshot_ids``. A stale mode is omitted
    rather than used to admit against the wrong table. Pinned by
    ``test_set_filter_width_omits_admitted_width_when_observed_mode_is_stale``
    and the receiver-1 case in tests/test_filter_width_admitted_width.py.
    """
    state_store = getattr(server, "command_state_store", None)
    if not isinstance(state_store, StateStore):
        return None
    snapshot = state_store.snapshot()
    receiver_ids = primary_receiver_snapshot_ids() if receiver == 0 else ("1", "sub")
    for receiver_id in receiver_ids:
        try:
            field = snapshot.field(FieldPath.active(receiver_id, "freq_mode", "mode"))
        except KeyError:
            continue
        if (
            field.freshness is FreshnessState.FRESH
            and isinstance(field.value, str)
            and field.value
        ):
            return field.value
    return None


def _observed_receiver_narrow(server: Any, receiver: int) -> bool | None:
    """The state store's fresh observed narrow flag for *receiver*, if any.

    Sibling of :func:`_observed_receiver_mode`: snapshots key the primary
    receiver under "0" (legacy Icom poller) or "main" (Yaesu CAT, rigctld),
    and the same receiver-id order is probed. A stale or absent narrow
    observation reads as unknown (``None``) rather than as wide — the
    caller keeps today's wide-table mapping then, exactly as before narrow
    data existed. The narrow flag lives on a receiver-scoped path
    (``FieldPath.receiver``, no VFO slot — the same path the command
    service resolves for ``set_narrow``): a slotted
    ``FieldPath.active`` lookup is invalid here outside ``freq_mode``.
    """
    state_store = getattr(server, "command_state_store", None)
    if not isinstance(state_store, StateStore):
        return None
    snapshot = state_store.snapshot()
    receiver_ids = primary_receiver_snapshot_ids() if receiver == 0 else ("1", "sub")
    for receiver_id in receiver_ids:
        try:
            field = snapshot.field(
                FieldPath.receiver(receiver_id, "operator_toggles", "narrow")
            )
        except KeyError:
            continue
        if field.freshness is FreshnessState.FRESH and isinstance(field.value, bool):
            return field.value
    return None


def _with_admitted_width(
    intent: CommandIntent,
    details: dict[str, Any],
    *,
    profile: RadioProfile | None,
    mode: str | None,
    narrow: bool | None = None,
) -> dict[str, Any]:
    """Attach the profile-admitted width to a ``set_filter_width`` response.

    Additive optional ``admitted_width`` (integer Hz) for
    ``set_filter_width`` only — a sibling of ``admitted_level``, which
    stays normalized 0..1 for AF/RF. ``None`` admission (unknown mode, no
    table, non-table profile) leaves *details* untouched; the client then
    confirms on plain equality with the requested width. Pinned by
    tests/test_filter_width_admitted_width.py.

    When the narrow state is freshly observed (MOR-4428/MOR-4433), the hint
    maps through the mode's narrow table — the same table the backend
    write uses — so NARROW-on writes confirm exactly. Freshly observed
    off keeps today's wide-table mapping. When the narrow state is unknown
    or stale (MOR-4434) and the resolved rule declares a narrow variant,
    neither table is trustworthy, so the hint is omitted and the client
    confirms on plain equality with the requested width. Rules without a
    narrow variant keep today's hints byte-for-byte.
    """
    if intent.name != "set_filter_width":
        return details
    width = intent.params.get("width")
    if (
        profile is None
        or isinstance(width, bool)
        or not isinstance(width, int)
        or "admitted_width" in details
    ):
        return details
    if narrow is None:
        rule = profile.resolve_filter_rule(mode)
        if rule is not None and rule.narrow_table:
            return details
    admitted = profile.admitted_filter_width(mode, width, narrow=narrow is True)
    if not isinstance(admitted, int):
        return details
    return {**details, "admitted_width": admitted}


def _consume_normalized_level_unit(name: str, params: dict[str, Any]) -> dict[str, Any]:
    if "level_unit" not in params:
        return dict(params)
    if name not in {"set_af_level", "set_rf_power", "set_power"}:
        raise ValueError("level_unit is only valid for AF level and RF power")
    if params["level_unit"] != "normalized":
        raise ValueError("level_unit must be 'normalized'")
    level = params.get("level")
    if (
        isinstance(level, bool)
        or not isinstance(level, (int, float))
        or not math.isfinite(level)
        or not 0.0 <= level <= 1.0
    ):
        raise ValueError("normalized level must be a finite number from 0.0 to 1.0")
    normalized = dict(params)
    normalized.pop("level_unit")
    normalized["level"] = float(level)
    return normalized


# ``ControlHandler._send_command_failure`` logs these exception types at
# ERROR with a traceback and every other failure as one WARNING line; the
# client reply is the same for both. Client command parameters are
# validated before they can raise these types on the paths pinned by
# tests/test_command_param_validation.py; anything else that raises them
# is treated as a bug. Pinned by
# tests/test_control_command_programmer_errors.py.
_PROGRAMMER_ERRORS: tuple[type[Exception], ...] = (AttributeError, TypeError, NameError)


def _send_civ_params_frame(params: Mapping[str, Any]) -> bytes | None:
    """The frame ``send_civ`` params build, or None when they build none.

    Re-runs, raise-free, the param checks ``_enqueue_rc_frequency``
    applies before it builds the ``SendCiv``: None for anything malformed,
    out of range, or requesting ``wait_response``.
    """
    if params.get("wait_response", False):
        return None
    try:
        command = _int_param(params["command"], "command")
        if not 0 <= command <= 0xFF:
            return None
        raw_sub = params.get("sub")
        sub = None if raw_sub is None else _int_param(raw_sub, "sub")
        if sub is not None and not 0 <= sub <= 0xFF:
            return None
        raw_data = params.get("data", "")
        if (
            not isinstance(raw_data, str)
            or len(raw_data) % 2 != 0
            or any(ch not in "0123456789abcdefABCDEF" for ch in raw_data)
        ):
            return None
        data = bytes.fromhex(raw_data)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    # Annotated local: under the web-scoped mypy run the runtime import
    # resolves to Any (follow_imports = "skip").
    frame: bytes | None = send_civ_frame(command, sub, data)
    return frame


def _send_civ_params_end_transmission(params: Mapping[str, Any]) -> bool:
    """True when ``send_civ`` params build a frame that ends a transmission.

    Params that build no frame do not end a transmission here, so the
    controller gate captures exactly as before and the ``send_civ`` path
    answers with its own error.  Pinned by
    tests/test_web_send_civ_dekey_capture.py.
    """
    frame = _send_civ_params_frame(params)
    # Annotated local: under the web-scoped mypy run the runtime import
    # resolves to Any (follow_imports = "skip"), and a bare return would
    # trip no-any-return while the value is a real bool.
    verdict: bool = frame is not None and is_exact_raw_transmission_end_frame(frame)
    return verdict


def is_typed_transmission_end_command(name: str, params: Mapping[str, Any]) -> bool:
    """True when a typed command only ends a transmission, never keys one.

    The closed de-key set the remote HTTP route gate lets through without
    a controller credential: ``ptt_off``, ``ptt`` with ``state`` false, and
    a ``send_civ`` whose frame ends a transmission.  Reads are not part of
    it: the handler still exempts ``get_*`` from capture, but the route
    keeps reads credential-gated.
    """
    return (
        name == "ptt_off"
        or (name == "ptt" and params.get("state") is False)
        or (name == "send_civ" and _send_civ_params_end_transmission(params))
    )


def starts_transmission(name: str, params: Mapping[str, Any]) -> bool:
    """True when a typed command can key the transmitter, never just end one.

    The single shared classifier for "this command starts TX": a command
    that only ends a transmission (see
    :func:`is_typed_transmission_end_command`) never starts one; a raw
    ``send_civ`` or ``transmit_on`` is transmit-capable (the remote control
    seat refuses both); otherwise the managed-TX admission set — CW text,
    VOX enable, tuner start, break-in enable. The control seat uses it for
    its remote refusal, and the ``api`` data channel uses it (via
    :func:`rigplane.web.web_routing.api_channel_tx_refusal`) to refuse
    TX-capable REST before dispatch.
    """
    if is_typed_transmission_end_command(name, params):
        return False
    if name in ("send_civ", "transmit_on"):
        return True
    return (
        name == "send_cw_text"
        or (name == "set_vox" and params.get("on", params.get("value")) is not False)
        or (name == "set_tuner_status" and params.get("value") == 2)
        or (name == "set_break_in" and params.get("mode") != 0)
    )


def _strict_memory_address(
    params: Mapping[str, Any], memory: MemoryProfile
) -> tuple[int, int]:
    """The strict ``(group, channel)`` memory address the profile admits.

    The same rules the shared encoder applies (``_encode_memory_address``
    and ``_required_memory_group``): a boolean or fractional address must
    never silently encode 1 or its integer part, and a GROUPED radio
    (IC-705 memory groups, IC-9700 band codes) never accepts an unnamed
    or null group -- a channel-only request would silently hit group 0
    while the UI's store path may have selected another group, erasing an
    unrelated slot. Checked before anything is enqueued so a malformed
    address is a client error, not an ok answer that fails at the radio.
    """
    channel = params["channel"]
    group = params.get("group")
    if group is None:
        if memory.addressing != "channel":
            raise ValueError(
                "a group/band is required to address a memory channel on this radio"
            )
        group = 0
    for name, value in (("channel", channel), ("group", group)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} must be an integer, got {value!r}")
    if not memory.first_group <= group <= memory.last_group:
        raise ValueError(
            f"group must be {memory.first_group}-{memory.last_group}, got {group}"
        )
    if not memory.first_channel <= channel <= memory.last_channel:
        raise ValueError(
            f"channel must be {memory.first_channel}-{memory.last_channel}, "
            f"got {channel}"
        )
    return group, channel


def _verified_write_memory(radio: "Radio | None") -> MemoryProfile:
    """The memory section of a profile the admission gate just passed."""
    memory = getattr(getattr(radio, "profile", None), "memory", None)
    if not isinstance(memory, MemoryProfile):
        raise ValueError("this radio's memory has no verified write layout")
    return memory


_PttRelease = asyncio.Task[ManagedTxSubmission]
_Stop = asyncio.Task[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class _PendingControlCommand:
    """One received frame and what its receipt fixed."""

    msg: dict[str, Any]
    #: The registered key of a PTT press.
    ptt_key: TxKey | None = None
    #: The CW or tune stop received before this frame.
    stop: _Stop | None = None
    #: For CW text and tune: whether no forced release came since.
    is_current: Callable[[], bool] | None = None
    #: Whether the controller link was in doubt when the frame was received.
    in_doubt: bool = False
    #: It crossed a break of the link: only its refusal is sent, in its turn.
    refused: bool = False


class _StaleCommandRefused(ControllerError):  # type: ignore[misc, unused-ignore]
    """The command crossed a break of the link; logged when it arrived."""


def runs_late(name: object, params: object) -> bool:
    """Whether a command may run however old it is (MOR-6982).

    Reads, and what ends or stops a transmission.
    """
    if not isinstance(name, str) or not isinstance(params, dict):
        return True  # malformed: answered as today
    if name == "send_civ":
        frame = _send_civ_params_frame(params)
        return frame is not None and bool(is_exact_raw_stop_frame(frame))
    return (
        name.startswith("get_")
        or name == "stop_cw_text"
        or is_tuner_stop(name, params.get("value"))
        or is_typed_transmission_end_command(name, params)
    )


def _starts_local_tx_work(msg: Mapping[str, Any]) -> bool:
    return msg.get("type") == "cmd" and msg.get("name") in (
        "send_cw_text",
        "set_tuner_status",
    )


class ControlHandler:
    """Handles the /api/v1/ws control WebSocket channel.

    Receives JSON commands from the client and enqueues them via the
    server's CommandQueue.  Receives broadcast events from RadioPoller
    via an asyncio.Queue and forwards them to the WebSocket.

    Args:
        ws: Established WebSocket connection.
        radio: Radio protocol instance (may be None in standalone mode).
        server_version: Version string for the hello message.
        radio_model: Radio model string for the hello message.
        server: WebServer instance for command_queue and event broadcast.
        clock: Monotonic clock for command pacing and intent-expiry
            decisions; defaults to ``time.monotonic``.
    """

    _closing: bool = False
    # CW-send route ingress ("http" or "api"); None on every other seat. A
    # class default like ``_closing``: a handler built without ``__init__``
    # reads as no ingress, not as a programmer error.
    _cw_send_ingress: Literal["http", "api"] | None = None

    # Each name's client metadata (params, state path, effect class) lives
    # in ``command_metadata.py``; an unclassified name is published as
    # ``forbidden`` (``contracts/command-vocabulary.json``).
    _COMMANDS = frozenset(
        [
            "set_freq",
            "set_vfo_freq",
            "set_band",
            "set_mode",
            "send_civ",
            "set_filter",
            "set_filter_width",
            "reset_filter_width",
            "set_filter_shape",
            "set_if_shift",
            "ptt",
            "set_rf_power",
            "set_power",  # backward-compat alias for set_rf_power
            "set_powerstat",
            "set_rf_gain",
            "set_af_level",
            "set_sql",
            "set_squelch",
            "set_nb",
            "set_nr",
            "set_nr_level",
            "set_nb_level",
            "set_auto_notch",
            "set_manual_notch",
            "set_narrow",
            "set_notch_filter",
            "set_digisel",
            "set_ip_plus",
            "set_ipplus",  # backward-compat alias for set_ip_plus
            "set_att",
            "set_attenuator",
            "set_preamp",
            "set_pbt_inner",
            "set_pbt_outer",
            "set_cw_pitch",
            "set_key_speed",
            "set_break_in",
            "set_apf",
            "set_twin_peak",
            "set_drive_gain",
            "scan_start",
            "scan_stop",
            "scan_set_df_span",
            "scan_set_resume",
            "set_data_mode",
            "set_digital_voice",
            "set_mic_gain",
            "set_vox",
            "set_compressor_level",
            "set_monitor",
            "set_monitor_gain",
            "set_dial_lock",
            "set_agc_time_constant",
            "set_agc",
            "set_rit_status",
            "set_rit_tx_status",
            "set_rit_frequency",
            "set_split",
            "set_vfo",
            "select_vfo",  # backward-compat alias for set_vfo
            "ptt_on",
            "ptt_off",
            "vfo_swap",
            "vfo_equalize",
            "switch_scope_receiver",
            "set_scope_during_tx",
            "set_scope_center_type",
            "set_scope_edge",
            "set_scope_fixed_edge",
            "set_scope_vbw",
            "set_scope_rbw",
            "set_scope_dual",
            "set_scope_mode",
            "set_scope_span",
            "set_scope_speed",
            "set_scope_ref",
            "set_scope_hold",
            "set_antenna_1",
            "set_antenna_2",
            "set_rx_antenna_ant1",
            "set_rx_antenna_ant2",
            "get_system_date",
            "set_system_date",
            "get_system_time",
            "set_system_time",
            "set_acc1_mod_level",
            "set_usb_mod_level",
            "set_lan_mod_level",
            "get_dual_watch",
            "set_dual_watch",
            "get_tuner_status",
            "set_tuner_status",
            "set_comp",
            "set_compressor",
            "set_tone_freq",
            "set_tsql_freq",
            "set_main_sub_tracking",
            "set_ssb_tx_bw",
            "set_manual_notch_width",
            "send_cw_text",
            "stop_cw_text",
            "get_break_in_delay",
            "get_dash_ratio",
            "set_break_in_delay",
            "set_vox_gain",
            "set_anti_vox_gain",
            "set_vox_delay",
            "set_nb_depth",
            "set_nb_width",
            "set_dash_ratio",
            "set_repeater_tone",
            "set_repeater_tsql",
            "set_rx_antenna",
            "set_memory_mode",
            "memory_write",
            "memory_to_vfo",
            "memory_clear",
            "set_memory_contents",
            "set_bsr",
            "get_acc1_mod_level",
            "get_usb_mod_level",
            "get_lan_mod_level",
            "get_data_off_mod_input",
            "set_data_off_mod_input",
            "get_data1_mod_input",
            "set_data1_mod_input",
            "get_data2_mod_input",
            "set_data2_mod_input",
            "get_data3_mod_input",
            "set_data3_mod_input",
            "set_audio_peak_filter",
            "set_digisel_shift",
            "speak",
            # Issue #410 — system/config
            "get_ref_adjust",
            "set_ref_adjust",
            "get_civ_transceive",
            "set_civ_transceive",
            "get_civ_output_ant",
            "set_civ_output_ant",
            "get_af_mute",
            "set_af_mute",
            "set_monitor_mute",
            "audio_retry",
            "get_tuning_step",
            "set_tuning_step",
            "get_utc_offset",
            "set_utc_offset",
            # Issue #411 — band/split advanced
            "get_band_edge_freq",
            "get_xfc_status",
            "set_xfc_status",
            "get_quick_split",
            "set_quick_split",
            "get_quick_dual_watch",
            "set_quick_dual_watch",
            # Epic #774 — Quick-DW / Quick-Split composite triggers
            # (emulate the IC-7610 front-panel long-press: equalize M→S
            # then enable DW/Split).  Distinct from the get_/set_quick_*
            # menu-toggle pair above, which reads/writes the persistent
            # Quick Split / Quick Dual Watch toggles (MOR-2007, MOR-2045).
            "quick_dualwatch",
            "quick_split",
            # Issue #677 — CW auto-tune via FFT peak detection
            "cw_auto_tune",
        ]
    ) | frozenset(command_descriptors())

    # Commands that can transmit or send arbitrary radio writes — rejected when read_only=True.
    # set_tuner_status value=2 (TUNING) is handled inline in _enqueue_read_only.
    _TX_COMMANDS: frozenset[str] = frozenset(
        {
            "ptt",
            "ptt_on",
            "ptt_off",
            "send_civ",
            "send_cw_text",
        }
    )
    _MANAGED_PTT_COMMANDS: frozenset[str] = frozenset({"ptt", "ptt_on", "ptt_off"})

    # MOR-1499: SELECTOR commands — the param carries a discrete TARGET
    # (which filter/VFO/band), not a continuous magnitude — so the
    # coalescing key also includes the selected target (see
    # ``_coalesce_key``). Two different targets inside the pacing window
    # (e.g. the frontend filter-preset flow: switch filter -> write width
    # -> switch back) must both reach the radio instead of the first
    # switch being silently superseded by the second. Deliberately NOT
    # applied to value-carrying commands (levels, offsets, gains, ...):
    # last-value-wins across DIFFERENT values is the whole point of
    # coalescing those (MOR-1427).
    _COALESCE_TARGET_PARAM: dict[str, str] = {
        "set_filter": "filter",
        "set_vfo": "vfo",
        "select_vfo": "vfo",
        "set_band": "band",
    }

    def __init__(
        self,
        ws: Connection,
        radio: "Radio | None",
        server_version: str,
        radio_model: str,
        server: Any = None,
        read_only: bool = False,
        session_id: str | None = None,
        managed_tx_authority: "ManagedTxAuthority | None" = None,
        clock: Callable[[], float] = time.monotonic,
        tx_owner: str | None = None,
        leaf_state_deltas: bool = False,
        cw_send_ingress: Literal["http", "api"] | None = None,
    ) -> None:
        self._ws = ws
        # MOR-4206: the client asked for leaf state deltas (``?state_delta=2``).
        self._leaf_state_deltas = leaf_state_deltas
        self._radio = radio
        self._version = server_version
        self._radio_model = radio_model
        self._server = server
        self._clock = clock
        self._read_only = read_only
        self._cw_send_ingress = cw_send_ingress
        self._session_id = (
            session_id if session_id is not None else f"websocket-{time.monotonic_ns()}"
        )
        # Managed-TX owner (MOR-3534): the controller session this channel is
        # attached to, else the socket itself.
        self._tx_owner = tx_owner if tx_owner is not None else self._session_id
        # MOR-3562: closing a session's channel ends only what this channel
        # keyed; the session's end releases the rest. A sessionless socket is
        # the owner and always releases everything.
        self._session_attached = tx_owner is not None
        self._tx_channel = TxChannel(self._tx_owner)
        self._releases = ControlReleases(self._tx_owner)
        self._stops: set[_Stop] = set()
        self._heartbeat_ack: asyncio.Task[None] | None = None
        self._ticket: ControllerTicket | None = None
        self._disconnect_task: asyncio.Task[ManagedTxOutcome] | None = None
        self._managed_tx_authority = managed_tx_authority
        self._subscribed_streams: set[str] = set()
        self._event_queue: BoundedQueue[dict[str, Any]] = BoundedQueue(
            maxsize=100,
        )
        # Per-command rate limiting: coalesce_key -> last physical-enqueue
        # time (MOR-1499: keyed by ``_coalesce_key``, not the bare name).
        self._cmd_last: dict[str, float] = {}
        # Minimum interval between same command (seconds).
        # Continuous slider/knob drag sends dozens of set_* per second.
        self._CMD_MIN_INTERVAL = 0.05  # 50ms = max 20 commands/sec per client
        # MOR-1427: last-value-wins coalescing for commands arriving inside
        # the pacing window above, instead of the old silent hard-drop.
        # MOR-1499: all four dicts below are keyed by the *coalescing key*
        # from ``_coalesce_key`` (name + receiver + selector target), not
        # the bare command name — see that method's docstring.
        # coalesce_key -> (command_id, name, params) of the most recent
        # frame still waiting for its paced flush.
        self._cmd_pending: dict[str, tuple[Any, str, dict[str, Any]]] = {}
        # coalesce_key -> the single deferred-flush task scheduled for it
        # (one handle per (session, key) — this session owns them all).
        self._cmd_flush_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_command_flushes: set[asyncio.Task[None]] = set()
        self._recall_response_tasks: set[asyncio.Task[None]] = set()
        # coalesce_key -> count of frames coalesced (superseded before they
        # could flush) in the current burst — reset once that burst flushes.
        self._cmd_coalesced: dict[str, int] = {}
        shared_service = getattr(server, "command_service", None)
        if isinstance(shared_service, CommandService):
            self._command_service = shared_service
        else:
            state_store = getattr(server, "command_state_store", None)
            if not isinstance(state_store, StateStore):
                # Non-canonical, non-decaying fallback (MOR-432): only reached
                # when the server exposes neither a shared CommandService nor a
                # command_state_store. The production control channel uses the
                # server's shared service/store, over which the web server
                # drives a StateFreshnessService; this bare store has no such
                # driver and never ages fields to STALE.
                state_store = StateStore()
            self._command_service = CommandService(
                executor=_ControlCommandExecutor(self),
                state_store=state_store,
            )

    async def run(self) -> None:
        """Run the control channel lifecycle."""
        controller = getattr(self._radio, "_controller_authority", None)
        if not isinstance(controller, ControllerAuthority):
            controller = getattr(self._server, "_controller", None)
        if isinstance(controller, ControllerAuthority):
            # A close callback need not run in the reader's ticket context.
            try:
                ticket = controller.capture()
            except ControllerError:
                ticket = None
            if (
                isinstance(ticket, ControllerTicket)
                and ticket.session_id == self._session_id
            ):
                self._ticket = ticket
        on_close = getattr(self._ws, "on_close", None)
        if callable(on_close):
            on_close(self._end_lease)
        await self._run_channel()

    def _end_lease(self) -> None:
        if self._closing:
            return
        self._closing = True
        if self._heartbeat_ack is not None and not self._heartbeat_ack.done():
            self._heartbeat_ack.cancel()
        try:
            self._disconnect_task = self._start_managed_ptt_disconnect()
        except Exception:
            logger.warning("control: managed PTT disconnect failed", exc_info=True)
        if self._ticket is not None:
            self._ticket.authority.detach(self._ticket)
        else:
            controller = getattr(self._radio, "_controller_authority", None)
            if isinstance(controller, ControllerAuthority):
                controller.disconnect_control(self._session_id)

    async def _run_channel(self) -> None:
        commands: asyncio.Queue[_PendingControlCommand | None] = asyncio.Queue()

        def ingress_reply_failed() -> None:
            self._end_lease()
            abort = getattr(self._ws, "abort", None)
            if callable(abort):
                abort()
            else:
                receive_task.cancel()

        receive_task = asyncio.create_task(
            self._receive_commands(commands, ingress_reply_failed)
        )
        event_task = command_task = None
        registered = drained = cancelled = False
        try:
            # Write hello first. While a drain is parked the reader can already
            # accept releases, but ordinary replies wait for the initial state.
            await self._send_hello()
            await self._wait_radio_ready(timeout=2.0)
            if self._server is not None:
                initial = self._server.register_control_event_queue(
                    self._event_queue,
                    session_id=self._session_id,
                    leaf_deltas=self._leaf_state_deltas,
                )
                registered = True
                if not isinstance(initial, dict):
                    initial = {"type": "full", "data": {}}
                try:
                    msg = {"type": "state_update", "data": initial}
                    await self._send_direct(encode_json(msg))
                    self._enqueue_current_dx_spots()
                    await self._send_current_audio_session()
                    await self._send_current_managed_tx_document()
                except Exception:
                    logger.debug("control: failed to send initial state", exc_info=True)
                    return
            event_task = asyncio.create_task(self._event_sender_loop())
            command_task = asyncio.create_task(self._run_commands(commands))
            await asyncio.wait(
                (receive_task, command_task), return_when=asyncio.FIRST_COMPLETED
            )
            event_task.cancel()
            # A finished reader queues the sentinel even when recv raises.
            # Let the worker reach it before surfacing the receive result.
            # Teardown owns cancellation of the worker.
            await asyncio.shield(command_task)
            drained = True
        except EOFError:
            pass
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            self._end_lease()
            pending_flushes = self._cancel_pending_command_flushes()
            stopping = [receive_task, *self._recall_response_tasks]
            if event_task is not None:
                stopping.append(event_task)
            in_flight = list(self._active_command_flushes)
            if command_task is not None:
                in_flight.append(command_task)
            for task in stopping:
                task.cancel()
            if not drained:
                for task in in_flight:
                    task.cancel()
            unregister_error: Exception | None = None
            try:
                # Accepted stops keep their queue identity until radio completion.
                await asyncio.gather(
                    *stopping,
                    *pending_flushes,
                    *in_flight,
                    *self._stops,
                    return_exceptions=True,
                )
            finally:
                # Keep session liveness until the FIFO and active flushes settle.
                self._publish_session_liveness(live=False)
                try:
                    if registered:
                        self._server.unregister_control_event_queue(
                            self._event_queue, session_id=self._session_id
                        )
                except Exception as exc:
                    unregister_error = exc
            # An authority-owned release continues even when run is cancelled.
            if self._disconnect_task is not None and not cancelled:
                try:
                    await asyncio.shield(self._disconnect_task)
                except Exception:
                    logger.warning(
                        "control: managed PTT owner disconnect failed",
                        exc_info=True,
                    )
        if drained:
            if not receive_task.cancelled():
                receive_task.result()
            if unregister_error is not None:
                raise unregister_error
        if (
            event_task is not None
            and not event_task.cancelled()
            and (sender_error := event_task.exception()) is not None
        ):
            raise sender_error

    async def _receive_commands(
        self,
        commands: asyncio.Queue[_PendingControlCommand | None],
        ingress_reply_failed: Callable[[], None],
    ) -> None:
        try:
            self._publish_session_liveness(live=True)
            while True:
                opcode, payload = await self._ws.recv()
                if opcode != WS_OP_TEXT:
                    continue
                try:
                    text = payload.decode("utf-8")
                except UnicodeDecodeError as exc:
                    logger.debug("control: invalid UTF-8: %s", exc)
                    continue
                await self._handle_text(
                    text, commands=commands, ingress_reply_failed=ingress_reply_failed
                )
        except EOFError:
            pass
        finally:
            # A transport can report closure before its last buffered release.
            self._end_lease()
            commands.put_nowait(None)

    async def _run_commands(
        self, commands: asyncio.Queue[_PendingControlCommand | None]
    ) -> None:
        while True:
            item = await commands.get()
            if item is None:
                pending_flushes = self._cancel_pending_command_flushes()
                if pending_flushes:
                    await asyncio.gather(*pending_flushes, return_exceptions=True)
                return
            msg, ptt_key, stop = item.msg, item.ptt_key, item.stop
            name = msg.get("name")
            if item.refused:
                await self._send_command_failure(
                    msg.get("id", ""),
                    str(name),
                    _StaleCommandRefused("controller_not_ready", 503),
                )
                continue
            if _starts_local_tx_work(msg):
                if stop is not None and not stop.done():
                    await asyncio.wait((stop,))
                if (
                    self._closing
                    or stop is not self._releases.stops.get(name)
                    or (item.is_current is not None and not item.is_current())
                ):
                    await self._send_superseded(msg.get("id", ""))
                    continue
            scope = received_work_is_current.set(item.is_current)
            doubt = received_in_doubt.set(item.in_doubt)
            try:
                await self._handle_message(msg, ptt_key=ptt_key)
            finally:
                received_in_doubt.reset(doubt)
                received_work_is_current.reset(scope)
                if ptt_key is not None and self._managed_tx_authority is not None:
                    self._managed_tx_authority.drop_key(ptt_key)

    async def _event_sender_loop(self) -> None:
        """Drain event queue and forward events to WebSocket.

        A data channel accepts every message at once, so on a slow link state
        updates would pile up in front of heartbeat ACKs and replies. Past
        ``_STATE_BACKLOG_BYTES`` they are dropped instead, and the client gets
        one full state when the last one sent has left the channel (MOR-6805).
        Every other event is always sent, and none of them keeps the state away:
        the channel waits for all channels of the peer, so a radio that reports
        in many small events never lets it run empty.
        """
        source = self._ws if isinstance(self._ws, BackpressureSource) else None
        # ``accepted_bytes`` behind the last state sent, at first the initial one.
        state_end = 0 if source is None else source.accepted_bytes()
        baseline_owed = False
        holds = 0
        try:
            while True:
                if source is not None and baseline_owed:
                    # Events already queued go first: a full state must neither
                    # delay a transmit notice nor push it out of a full queue.
                    try:
                        event = self._event_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        if _state_may_follow(source, state_end):
                            # Raises while the radio connection is being replaced.
                            with contextlib.suppress(RuntimeError):
                                self._server.enqueue_control_state_baseline(
                                    self._event_queue
                                )
                                baseline_owed = False
                                continue
                        # Wait on the queue, so that a new event goes out at once.
                        try:
                            async with asyncio.timeout(_STATE_DRAIN_POLL_S):
                                event = await self._event_queue.get()
                        except TimeoutError:
                            continue
                    if event.get("type") != "state_update":
                        await self._forward_event(event)
                    continue
                event = await self._event_queue.get()
                if source is not None and event.get("type") == "state_update":
                    text = encode_json(event)
                    if source.buffered_bytes() + len(
                        text
                    ) > _STATE_BACKLOG_BYTES and not _state_may_follow(
                        source, state_end
                    ):
                        holds += 1
                        if holds == 1 or holds % 100 == 0:
                            logger.warning(
                                "control: slow link, state updates held back (#%d)",
                                holds,
                            )
                        baseline_owed = True
                        continue
                    await self._ws.send_text(text)
                    state_end = source.accepted_bytes()
                    continue
                await self._forward_event(event)
        except asyncio.CancelledError:
            pass

    async def _forward_event(self, event: dict[str, Any]) -> None:
        """Send one queued event if this client gets events of its type."""
        msg_type = event.get("type")
        # State updates, notifications and managed-transmit invalidations (clients
        # refresh canonical state) need no stream subscription.
        if (
            msg_type in ("notification", "state_update")
            or (msg_type == "event" and event.get("name") == "managed_transmit_changed")
            or "state" in self._subscribed_streams
            or "events" in self._subscribed_streams
        ):
            await self._send_json(event)

    async def _send_hello(self) -> None:
        raw_connected = (
            getattr(self._radio, "connected", False) if self._radio else False
        )
        msg = control_hello_message(
            version=self._version,
            radio=self._radio_model,
            connected=raw_connected if isinstance(raw_connected, bool) else False,
            radio_ready=self._radio_ready(),
            capabilities=self._capabilities(),
            # Only the server connects the radio's evidence to the commands.
            command_outcomes=(
                ()
                if self._server is None
                else physical_write_outcome_commands(self._radio)
            ),
        )
        await self._send_direct(encode_json(msg))

    def _capabilities(self) -> set[str]:
        caps = set(runtime_capabilities(self._radio)) - (
            VFO_CAPABILITY_TAGS | {"select_tuning_source"}
        )
        if self._radio is None:
            return caps
        # getattr, not self._radio_model: a few TestCommandGuards fixtures
        # build ControlHandler via __new__ (bypassing __init__), setting
        # only ._radio. Those radios always carry a resolved RadioProfile,
        # so this argument is never actually read for them.
        configured_model = getattr(self, "_radio_model", None)
        # The hello carries the VFO primitives and the tuning-source tag
        # from the same admissions the HTTP endpoints use; the per-receiver
        # tags of ``projected_runtime_capabilities`` stay on the HTTP side.
        return (
            caps
            | projected_vfo_capability_tags(self._radio, configured_model)
            | projected_tuning_source_tag(self._radio)
        )

    def _ensure_capability(self, capability: str, command_name: str) -> None:
        if self._radio is None:
            return
        caps = self._capabilities()
        # Also check profile capabilities (runtime_capabilities may strip
        # protocol-gated tags even when the profile supports them).
        raw_profile = getattr(self._radio, "profile", None)
        if isinstance(raw_profile, RadioProfile):
            if capability in raw_profile.capabilities_for_transport(
                control_transport_of(self._radio), raw_profile.capabilities
            ):
                return
        if capability in caps:
            return
        logger.debug(
            "Skipping %s: capability '%s' not supported by %s",
            command_name,
            capability,
            getattr(self, "_radio_model", "unknown"),
        )
        raise ValueError(
            f"command {command_name!r} is not supported by active profile "
            f"(missing capability: {capability})"
        )

    def _radio_ready(self) -> bool:
        """Return backend radio readiness (CI-V healthy), with fallback."""
        return bool(radio_ready(self._radio))

    async def _wait_radio_ready(self, *, timeout: float = 2.0) -> None:
        """Wait until radio reports ready, with *timeout* fallback.

        If the radio is ``None`` (offline/test mode) or already ready,
        returns immediately.  Otherwise polls every 100 ms up to
        *timeout* seconds, then gives up silently so the client still
        gets a (possibly incomplete) snapshot.
        """
        if self._radio is None or self._radio_ready():
            return
        deadline = self._clock() + timeout
        while self._clock() < deadline:
            await asyncio.sleep(0.1)
            if self._radio_ready():
                return
        logger.debug(
            "control: radio not ready after %.1fs, sending snapshot anyway",
            timeout,
        )

    def _backend_recovering(self) -> bool:
        """Whether backend is already managing a reconnect/recovery path."""
        if self._radio is None:
            return False
        conn_state = getattr(self._radio, "conn_state", None)
        state_value = getattr(conn_state, "value", conn_state)
        if state_value in {"connecting", "reconnecting", "disconnecting"}:
            return True
        connected = getattr(self._radio, "connected", False)
        connected_bool = connected if isinstance(connected, bool) else False
        if not connected_bool or self._radio_ready():
            return False
        # MOR-5777: a switched-off radio on an open link is not a recovery.
        return not (
            getattr(self._radio, "_civ_recovering", False) is not True
            and classify_radio_health(self._radio)["likelyCause"]
            == "radio_powered_off_likely"
        )

    async def _handle_text(
        self,
        text: str,
        *,
        commands: asyncio.Queue[_PendingControlCommand | None] | None = None,
        ingress_reply_failed: Callable[[], None] | None = None,
    ) -> None:
        try:
            msg = decode_json(text)
        except ValueError as exc:
            logger.debug("control: invalid JSON: %s", exc)
            return

        kind = msg.get("type")
        if kind == "controller_heartbeat":
            if self._closing:
                return
            controller = getattr(self._radio, "_controller_authority", None)
            if self._ticket is not None:
                controller = self._ticket.authority
            if isinstance(controller, ControllerAuthority):
                try:
                    ack = encode_json(controller.heartbeat(controller.capture()))
                except ControllerError as exc:
                    logger.debug("control: heartbeat refused: %s", exc)
                    return
                except Exception:
                    logger.exception("control: heartbeat failed")
                    return
                # ACKs carry only the generation. Renew every time, but a
                # stalled write for this channel already carries that ACK.
                if ingress_reply_failed is None:
                    await self._send_direct(ack)
                elif self._heartbeat_ack is None or self._heartbeat_ack.done():
                    self._heartbeat_ack = self._start_background_response(
                        self._send_direct(ack), on_failure=ingress_reply_failed
                    )
            return

        stop = None
        if kind == "cmd" and commands is not None:
            name, params = msg.get("name"), msg.get("params")
            if params is None:
                params = {}
            if isinstance(name, str) and isinstance(params, dict):
                if (
                    name in ("ptt_off", "stop_cw_text")
                    or (name == "ptt" and params.get("state") is False)
                    or is_tuner_stop(name, params.get("value"))
                ):
                    await self._dispatch_command(
                        msg.get("id", ""),
                        name,
                        params,
                        ingress_reply_failed=ingress_reply_failed,
                    )
                    return
                stop = self._releases.stops.get(name)
        if self._closing:
            return
        if kind == "subscribe":
            await self._handle_subscribe(msg, enqueue=commands is not None)
        elif kind == "unsubscribe":
            await self._handle_unsubscribe(msg)
        elif commands is None:
            await self._handle_message(msg)
        else:
            # A plain socket has no stamps, a data channel only from a client
            # that sends them.
            arrival = getattr(self._ws, "arrival", None)
            if not isinstance(arrival, Arrival):
                arrival = None
            if (
                arrival is not None
                and arrival.stale
                and kind == "cmd"
                and not runs_late(msg.get("name"), msg.get("params") or {})
            ):
                logger.warning(
                    "control: %s refused, %s ms old: it crossed a break of the link",
                    msg.get("name"),
                    arrival.age_ms,
                )
                commands.put_nowait(_PendingControlCommand(msg, refused=True))
                return
            authority = self._managed_tx_authority
            commands.put_nowait(
                _PendingControlCommand(
                    msg,
                    self._receive_ptt_key(msg),
                    stop,
                    authority.receive_work()
                    if authority is not None and _starts_local_tx_work(msg)
                    else None,
                    arrival is None  # a stamp knows better than the heartbeats
                    and self._ticket is not None
                    and self._ticket.authority.link_in_doubt(self._ticket),
                )
            )

    def _receive_ptt_key(self, msg: dict[str, Any]) -> TxKey | None:
        """Register a press before it waits behind older commands.

        A release that arrives while it waits cancels it there (MOR-6862).
        """
        name, params = msg.get("name"), msg.get("params")
        if msg.get("type") != "cmd" or not (
            name == "ptt_on"
            or (
                name == "ptt"
                and isinstance(params, dict)
                and params.get("state") is True
            )
        ):
            return None
        return self._register_ptt_key()

    def _register_ptt_key(self) -> TxKey | None:
        authority = self._managed_tx_authority
        if authority is None or self._server is None or self._read_only:
            return None
        try:
            generation = self._server.command_queue.capture_connection_generation()
        except RuntimeError:  # no radio connection: refused in its turn
            generation = None
        return authority.receive_key(
            self._tx_channel,
            expires_at_monotonic=asyncio.get_running_loop().time() + 10.0,
            connection_generation=generation,
        )

    async def _handle_message(
        self,
        msg: dict[str, Any],
        *,
        ptt_key: TxKey | None = None,
    ) -> None:
        msg_type = msg.get("type")
        if msg_type == "cmd":
            await self._handle_command(msg, ptt_key=ptt_key)
        elif msg_type == "ping":
            await self._send_direct(encode_json({"type": "pong"}))
        else:
            # Radio connect/disconnect is REST-only (``POST
            # /api/v1/radio/{connect,disconnect}``, MOR-3777); the old
            # ``radio_connect``/``radio_disconnect`` messages land here.
            logger.debug("control: unknown message type: %r", msg_type)

    async def _send_direct(self, text: str) -> None:
        if not self._closing:
            try:
                await self._ws.send_text(text)
            except (EOFError, OSError):
                if not self._closing:
                    raise

    async def _send_json(self, obj: dict[str, Any]) -> None:
        """Send a JSON message to the WebSocket client."""
        await self._ws.send_text(encode_json(obj))

    async def _handle_subscribe(
        self, msg: dict[str, Any], *, enqueue: bool = False
    ) -> None:
        streams = msg.get("streams", [])
        if isinstance(streams, list):
            self._subscribed_streams.update(str(s) for s in streams)
        if streams == ["events"]:
            # Every client got the full state when it connected. Tens of kB more
            # would only make the sound of a new remote session wait (MOR-6805).
            return
        await self._send_state_snapshot(enqueue=enqueue)
        # Yield once so the sole sender loop can begin the queued baseline
        # before an immediately-following receive/EOF tears the session down.
        await asyncio.sleep(0)

    async def _handle_unsubscribe(self, msg: dict[str, Any]) -> None:
        streams = msg.get("streams", [])
        if isinstance(streams, list):
            for s in streams:
                self._subscribed_streams.discard(str(s))

    async def _send_state_snapshot(self, *, enqueue: bool = False) -> None:
        # The initial WS full state has a single canonical shape: the
        # snapshot-based envelope from the server's StateStore. When a server is
        # attached (production), that envelope is authoritative.
        payload: dict[str, Any]
        enqueue_baseline = getattr(self._server, "enqueue_control_state_baseline", None)
        if callable(enqueue_baseline):
            enqueue_baseline(self._event_queue)
            payload = {}
        elif self._server is not None:
            # Focused legacy handler doubles predate C's queued-baseline API.
            # They exercise envelope shape only, never the live sender path.
            payload = self._server.build_state_update_envelope(force_full=True)
        else:
            # Server-less handler-test path only: no StateStore is available, so
            # emit a minimal empty full-state envelope. Production always takes
            # the branch above; this fallback never runs with a live server.
            payload = {"type": "full", "data": {}}

        if not callable(enqueue_baseline):
            msg_out = {"type": "state_update", "data": payload}
            if enqueue:
                self._event_queue.put_drop_oldest(msg_out)
            else:
                await self._send_direct(encode_json(msg_out))

        self._enqueue_current_dx_spots()

    def _enqueue_current_dx_spots(self) -> None:
        """Queue buffered DX spots after the current state baseline."""
        if self._server is not None and hasattr(self._server, "_spot_buffer"):
            spots = self._server._spot_buffer.get_spots()
            try:
                self._event_queue.put_nowait({"type": "dx_spots", "spots": spots})
            except asyncio.QueueFull:
                logger.debug("control: dropping DX spots behind full state queue")

    async def _send_current_audio_session(self) -> None:
        """MOR-2792: deliver the live audio-session snapshot on connect.

        Edges arrive later on the existing ``audio_session`` event. A page
        that connects after the silence edge still needs the current value,
        so it is sent directly (not via the event queue) next to hello and
        the initial state.
        """
        getter = getattr(self._server, "current_audio_session_event_json", None)
        if not callable(getter):
            return
        try:
            data = getter()
        except Exception:
            logger.debug("control: audio_session snapshot failed", exc_info=True)
            return
        if data is None:
            return
        try:
            await self._send_direct(
                encode_json({"type": "event", "name": "audio_session", "data": data})
            )
        except BaseException as exc:
            logger.debug(
                "control: failed to send audio_session snapshot", exc_info=True
            )
            if isinstance(exc, (asyncio.CancelledError, EOFError)):
                raise

    async def _send_current_managed_tx_document(self) -> None:
        """MOR-4279: deliver the live managed-transmit document on connect.

        The same record the ``managed_transmit_changed`` event carries on
        change and ``GET /api/v1/managed-transmit`` serves; a fresh client
        starts from it instead of an initial HTTP fetch. Sent directly
        (not via the event queue) next to hello and the initial state.
        """
        getter = getattr(self._server, "current_managed_tx_document", None)
        if not callable(getter):
            return
        try:
            document = await getter()
        except Exception:
            logger.debug(
                "control: managed-transmit document snapshot failed", exc_info=True
            )
            return
        if document is None:
            return
        try:
            await self._send_direct(
                encode_json(
                    {
                        "type": "event",
                        "name": "managed_transmit_changed",
                        "data": document,
                    }
                )
            )
        except BaseException as exc:
            logger.debug(
                "control: failed to send managed-transmit document snapshot",
                exc_info=True,
            )
            if isinstance(exc, (asyncio.CancelledError, EOFError)):
                raise

    async def _handle_command(
        self,
        msg: dict[str, Any],
        *,
        ptt_key: TxKey | None = None,
    ) -> None:
        cmd_id = msg.get("id", "")
        name = msg.get("name", "")
        params = msg.get("params", {})

        # A non-string ``name`` is malformed client input: answer it with
        # the same ``unknown_command`` reply an unknown string gets, logged
        # at WARNING, before the params refusal below — that refusal calls
        # ``command_descriptor(name)``, which raises TypeError on an
        # unhashable list/dict name and would end the control session
        # instead of answering it. Pinned by
        # tests/test_command_param_validation.py.
        if not isinstance(name, str):
            logger.warning("control: command with a non-string name refused: %r", name)
            await self._send_unknown_command(cmd_id, name)
            return

        # ``params: null`` is a client spelling of "no params" and behaves
        # exactly like an omitted ``params``. Any other non-object ``params``
        # (a list, a string, a number) is malformed client input, not a
        # programmer error: refuse it here, before the MOD-input
        # interception, rate limiting and coalescing, so it can never reach
        # a coercion site (``dict(params)``, ``params.get``) as a
        # TypeError/AttributeError. Same refusal wording as the HTTP
        # single-command ingress (``server.py:
        # WebServer._handle_http_single_command``). Pinned by
        # tests/test_command_param_validation.py.
        if params is None:
            params = {}
        if not isinstance(params, dict):
            await self._send_command_failure(
                cmd_id, name, ValueError("params must be an object")
            )
            return

        if (
            isinstance(name, str)
            and name in self._COMMANDS
            and isinstance(params, dict)
        ):
            try:
                params = _consume_normalized_level_unit(name, params)
            except Exception as exc:
                await self._send_command_failure(cmd_id, name, exc)
                return

        # ── Server-side rate limiting (per client, per command) ──
        # Only pace SET commands (continuous slider/knob drag). GET and
        # read-only commands pass through. MOR-1427: a command arriving
        # inside the pacing window is coalesced (last-value-wins) instead
        # of hard-dropped — see _coalesce_command / _flush_coalesced_command.
        if name == "set_memory_mode" and "source" in params:
            # An older paced memory selection still waiting for its flush
            # must reach the queue before this source switch adds its
            # ordered entry, or the late flush would put the radio back in
            # memory after a Return to VFO.
            for key in [
                k for k in self._cmd_pending if k.startswith("set_memory_mode:")
            ]:
                task = self._cmd_flush_tasks.pop(key, None)
                if task is not None:
                    task.cancel()
                pending_id, pending_name, pending_params = self._cmd_pending.pop(key)
                self._cmd_last[key] = self._clock()
                self._cmd_coalesced[key] = 0
                await self._dispatch_command(pending_id, pending_name, pending_params)
        elif name.startswith("set_") and name not in (
            "set_vfo_freq",
            "set_tuner_status",
        ):
            now = self._clock()
            key = self._coalesce_key(name, params)
            if name == "set_memory_mode" and params.get("recall") is True:
                key = "set_memory_mode:recall"
            last = self._cmd_last.get(key, 0.0)
            # MOR-1427 review B1: a pending frame for this key must always
            # win the race, even if the deferred flush task is running late
            # (event loop briefly busy past its deadline). Consulting only
            # the elapsed time here lets a newer frame slip past the gate
            # and dispatch immediately while an OLDER frame is still queued
            # for flush — the flush then overwrites the newer value with the
            # stale one. Checking `_cmd_pending` closes that window: as long
            # as a frame is still waiting to flush, every new frame joins the
            # coalesce path instead of racing it.
            if now - last < self._CMD_MIN_INTERVAL or key in self._cmd_pending:
                await self._coalesce_command(key, name, cmd_id, params, now, last)
                return
            self._cmd_last[key] = now

        await self._dispatch_command(cmd_id, name, params, ptt_key=ptt_key)

    def _coalesce_key(self, name: str, params: dict[str, Any]) -> str:
        """Coalescing-bucket key for a SET command (MOR-1499).

        MOR-1427 originally coalesced purely by command NAME, so two
        frames with the same name but different meaning could wrongly
        supersede each other:

        - cross-receiver: ``set_nb`` on MAIN then SUB inside the pacing
          window superseded MAIN's frame with SUB's — MAIN's toggle never
          reached the radio.
        - cross-target selectors: the frontend filter-preset flow
          dispatches ``set_filter(A)``, ``set_filter_width(W)``,
          ``set_filter(B)`` in one tick; both ``set_filter`` frames shared
          one key, so the first switch was superseded and never applied —
          the width landed on whichever filter was still active.

        Fix: the key always includes the receiver (defaulting to 0, same
        default every receiver-scoped command already applies) so distinct
        receivers never collide — this is safe for receiver-less commands
        too, since they always resolve to the same default and behave
        exactly as before. For the small set of discrete-target SELECTOR
        commands in ``_COALESCE_TARGET_PARAM``, the selected target also
        joins the key, so two different targets are tracked (and flushed)
        independently while repeated selections of the SAME target still
        coalesce exactly as before. Continuous value-carrying commands
        (levels, offsets, gains, ...) are deliberately excluded from
        target-keying — last-value-wins across DIFFERENT values remains
        the point of coalescing them.

        NOTE (review B2): target-keying trades away MOR-1427's total
        order PER NAME -- a coalesced frame for target A can flush after
        a later immediate frame for target B. No in-tree dispatch site
        emits same-target twice then a different target inside one 50 ms
        window, so this is latent; if such a flow appears, flush pending
        sibling keys of the same (name, receiver) family first.

        NOTE (review B5): the target is interpolated with !r (int 1 and
        str "1" under-coalesce -- the safe direction; the frontend sends
        integers consistently), while receiver is interpolated bare after
        normalization below, so 0/"0"/absent share one key.
        """
        # Review B1: params comes straight off the wire and this runs
        # BEFORE the _dispatch_command try/except -- a non-dict must not
        # raise here (one malformed frame would otherwise tear down the
        # whole control session); it just gets the default key.
        if not isinstance(params, dict):
            return f"{name}:0"
        receiver_raw = params.get("receiver", 0)
        # Review B3: normalize to the validated receiver domain so a
        # hostile client cannot mint unbounded pacing buckets via
        # receiver=0..N garbage; anything outside {0, 1} shares the
        # default bucket (dispatch validation rejects it later anyway).
        receiver = receiver_raw if receiver_raw in (0, 1) else 0
        target_param = self._COALESCE_TARGET_PARAM.get(name)
        if target_param is not None:
            return f"{name}:{receiver}:{params.get(target_param)!r}"
        return f"{name}:{receiver}"

    async def _coalesce_command(
        self,
        key: str,
        name: str,
        cmd_id: Any,
        params: dict[str, Any],
        now: float,
        last: float,
    ) -> None:
        """Last-value-wins coalescing for a frame inside the pacing window (MOR-1427).

        The most recent frame for *key* always survives to the next paced
        flush. Any frame it replaces gets an honest ``superseded`` reply
        right away instead of the old silent-drop ``throttled`` ack — it
        never reaches the command queue, so it must not claim it did.
        Physical-enqueue pacing (``_CMD_MIN_INTERVAL``) is unchanged: this
        only decides *which* frame's value is the one flushed when the
        window reopens, never how often the window opens. *key* is the
        MOR-1499 coalescing key (``_coalesce_key``); *name* is the actual
        command name, carried alongside it for dispatch/logging.
        """
        previous = self._cmd_pending.get(key)
        if previous is not None:
            prev_cmd_id, _, _ = previous
            count = self._cmd_coalesced.get(key, 0) + 1
            self._cmd_coalesced[key] = count
            if count == 1 or count % 50 == 0:
                logger.warning(
                    "rate-limit: coalescing %s (%.0fms since last, coalesced=%d)",
                    key,
                    (now - last) * 1000,
                    count,
                )
            await self._send_superseded(prev_cmd_id)
        self._cmd_pending[key] = (cmd_id, name, params)
        if key not in self._cmd_flush_tasks:
            delay = max(self._CMD_MIN_INTERVAL - (now - last), 0.0)
            self._cmd_flush_tasks[key] = asyncio.create_task(
                self._flush_coalesced_command(key, delay)
            )

    async def _flush_coalesced_command(self, key: str, delay: float) -> None:
        """Deferred physical enqueue for a coalesced burst (MOR-1427).

        Fires once, at the pacing boundary, and dispatches whichever frame
        is the most recently pending one for *key* at that moment — never
        necessarily the frame that originally triggered the delay.
        """
        try:
            if delay > 0.0:
                await asyncio.sleep(delay)
        finally:
            self._cmd_flush_tasks.pop(key, None)
        pending = self._cmd_pending.pop(key, None)
        if pending is None:
            return
        cmd_id, name, params = pending
        self._cmd_last[key] = self._clock()
        self._cmd_coalesced[key] = 0
        task = asyncio.current_task()
        assert task is not None
        self._active_command_flushes.add(task)
        try:
            await self._dispatch_command(cmd_id, name, params)
        except asyncio.CancelledError:
            raise
        except Exception:
            # MOR-1427 review N3: this task is fire-and-forget (nothing
            # awaits it in production — only tests do, via
            # _cmd_flush_tasks). _dispatch_command already catches command
            # failures internally and replies with an error frame; this
            # guards the outer edge case (e.g. the reply write itself
            # failing on a dead socket) so it cannot escape as an
            # unretrieved task exception.
            logger.warning(
                "control: deferred flush of %r (id=%r) failed",
                name,
                cmd_id,
                exc_info=True,
            )
        finally:
            self._active_command_flushes.discard(task)

    def _cancel_pending_command_flushes(self) -> tuple[asyncio.Task[None], ...]:
        """Cancel deferred flushes still waiting when the command worker stops.

        Return the cancelled tasks so teardown can join them. Flushes that
        already started dispatch are tracked in _active_command_flushes.
        """
        pending_flushes = tuple(self._cmd_flush_tasks.values())
        for task in pending_flushes:
            task.cancel()
        self._cmd_flush_tasks.clear()
        self._cmd_pending.clear()
        return pending_flushes

    async def _dispatch_command(
        self,
        cmd_id: Any,
        name: str,
        params: dict[str, Any],
        *,
        ptt_key: TxKey | None = None,
        ingress_reply_failed: Callable[[], None] | None = None,
    ) -> None:
        """Validate, enqueue, and ACK a single command."""
        if name not in self._COMMANDS:
            await self._send_unknown_command(cmd_id, name)
            return

        early = ingress_reply_failed is not None
        queued = None
        ptt_release = None
        stop = None
        if early and self._radio is not None:
            if name in self._MANAGED_PTT_COMMANDS:
                authority = self._managed_tx_authority
                if authority is not None and not self._read_only:
                    # In effect before this yields: it cancels every older
                    # press of this owner, wherever it waits.
                    ptt_release = authority.start_ptt_submission(False, self._tx_owner)
            else:
                # Keep the radio operation alive independently of its reply.
                stop = asyncio.create_task(
                    self._enqueue_command(name, params, command_id=str(cmd_id))
                )
                start = "send_cw_text" if name == "stop_cw_text" else name
                self._releases.stops[start] = stop
                self._stops.add(stop)
                stop.add_done_callback(self._stops.discard)
        elif (
            name == "set_memory_mode"
            and (params.get("recall") is True or "source" in params)
        ) or name in ("memory_write", "memory_clear"):
            queued = asyncio.Event()

        reply = self._respond_to_command(
            cmd_id,
            name,
            params,
            recall_queued=queued,
            ptt_key=ptt_key,
            ptt_release=ptt_release,
            stop=stop,
        )
        if not early and queued is None:
            await reply
            return
        self._start_background_response(
            reply, queued=queued, on_failure=ingress_reply_failed
        )
        if queued is not None:
            await queued.wait()

    def _start_background_response(
        self,
        reply: Coroutine[Any, Any, None],
        *,
        queued: asyncio.Event | None = None,
        on_failure: Callable[[], None] | None = None,
    ) -> asyncio.Task[None]:
        task = asyncio.create_task(reply)
        self._recall_response_tasks.add(task)

        def finish(response: asyncio.Task[None]) -> None:
            self._recall_response_tasks.discard(response)
            if queued is not None:
                queued.set()
            if not response.cancelled() and (exc := response.exception()) is not None:
                logger.debug("control: failed to send background reply", exc_info=exc)
                if on_failure is not None:
                    on_failure()

        task.add_done_callback(finish)
        return task

    async def _send_superseded(self, cmd_id: Any) -> None:
        await self._send_direct(
            encode_json(
                {
                    "type": "response",
                    "id": cmd_id,
                    "ok": True,
                    "result": {"superseded": True},
                }
            )
        )

    async def _respond_to_command(
        self,
        cmd_id: Any,
        name: str,
        params: dict[str, Any],
        *,
        recall_queued: asyncio.Event | None = None,
        ptt_key: TxKey | None = None,
        ptt_release: _PttRelease | None = None,
        stop: _Stop | None = None,
    ) -> None:
        if self._radio is None:
            await self._send_direct(
                encode_json(
                    {
                        "type": "response",
                        "id": cmd_id,
                        "ok": False,
                        "error": "no_radio",
                        "message": "no radio connected",
                        **(
                            {"code": ManagedTxRefusalReason.OTHER}
                            if name in self._MANAGED_PTT_COMMANDS
                            else {}
                        ),
                    }
                ),
            )
            return
        try:
            if stop is not None:
                result = await asyncio.shield(stop)
            else:
                result = await self._enqueue_command(
                    name,
                    params,
                    command_id=str(cmd_id),
                    source="websocket",
                    recall_queued=recall_queued,
                    ptt_key=ptt_key,
                    ptt_release=ptt_release,
                )
        except Exception as exc:
            await self._send_command_failure(cmd_id, name, exc)
        else:
            await self._send_direct(
                encode_json(
                    {
                        "type": "response",
                        "id": cmd_id,
                        "ok": True,
                        "result": result,
                    }
                ),
            )

    async def _send_unknown_command(self, cmd_id: Any, name: Any) -> None:
        """Answer a command whose name is unknown (or not a string at all)."""
        await self._send_direct(
            encode_json(
                {
                    "type": "response",
                    "id": cmd_id,
                    "ok": False,
                    "error": "unknown_command",
                    "message": f"unknown command: {name!r}",
                }
            ),
        )

    async def _send_command_failure(
        self, cmd_id: Any, name: str, exc: Exception
    ) -> None:
        if isinstance(exc, _PROGRAMMER_ERRORS):
            logger.error(
                "control: command %r failed with a programmer error: %s",
                name,
                exc,
                exc_info=exc,
            )
        elif isinstance(exc, _ManagedPttRefused):
            logger.warning(
                "control: command %r failed: %s code=%s", name, exc, exc.reason.value
            )
        elif not isinstance(exc, _StaleCommandRefused):
            logger.warning("control: command %r failed: %s", name, exc)
        message = str(exc)
        if isinstance(exc, CwTextSendCancelledError):
            # MOR-3700: a CW stop or a transmit abort ended the send.
            error = "command_cancelled"
        elif isinstance(
            exc,
            (
                MemoryStoreRejectedError,
                MemoryWriteUnverifiedError,
                ReceiverNotSelectedError,
                VfoNotRestoredError,
            ),
        ):
            error = exc.reason_code
        elif isinstance(exc, CommandUnsupportedError):
            error = "unsupported_command"
        elif isinstance(exc, CommandRejectedError):
            error = "radio_nak"
        elif isinstance(exc, (TimeoutError, RigplaneTimeoutError)):
            error = "command_timeout"
        elif isinstance(exc, CommandError):
            error = "command_failed"
        elif command_descriptor(name) is None and (
            "does not support" in message or "not supported" in message
        ):
            error = "unsupported_command"
        else:
            error = "command_failed"
        refusal: dict[str, object] = {}
        if name in self._MANAGED_PTT_COMMANDS:
            reason = ManagedTxRefusalReason.OTHER
            if isinstance(exc, _ManagedPttRefused):
                reason = exc.reason
            elif isinstance(exc, ControllerError):
                if exc.code.startswith("controller_"):
                    reason = ManagedTxRefusalReason.CONTROLLER_REFUSED
            elif isinstance(exc, PermissionError) and self._read_only:
                reason = ManagedTxRefusalReason.READ_ONLY
            refusal["code"] = reason
        await self._send_direct(
            encode_json(
                {
                    "type": "response",
                    "id": cmd_id,
                    "ok": False,
                    "error": error,
                    "message": message,
                    **refusal,
                }
            ),
        )

    def _start_managed_ptt_disconnect(self) -> asyncio.Task[ManagedTxOutcome] | None:
        authority = self._managed_tx_authority
        if authority is None:
            return None
        release: asyncio.Task[ManagedTxOutcome] = (
            authority.close_channel(self._tx_channel)
            if self._session_attached
            else authority.start_owner_disconnect(self._tx_owner)
        )
        return release

    def _publish_session_liveness(self, *, live: bool) -> None:
        """Publish this session's liveness on the queue the poller drains.

        The poller keys on behalf of a session it cannot see (MOR-1013 D1-a), so
        the command queue — the one object both ends already hold — carries the
        record. At EOF the authority revokes pending keys immediately,
        while queue liveness lets the received ordinary commands settle.
        """
        queue = getattr(self._server, "command_queue", None)
        if not isinstance(queue, CommandQueue):
            return
        if live:
            releases = queue.register_session(self._session_id, tx_owner=self._tx_owner)
            if releases is not None:
                self._releases = releases
        else:
            queue.unregister_session(self._session_id)

    def _validate_controller_command(
        self,
        name: str,
        params: dict[str, Any],
        *,
        owner_checked: bool = False,
        owner: str | None = None,
    ) -> str | None:
        """Refuse what the controller forbids; return the TX owner checked."""
        controller = getattr(self._radio, "_controller_authority", None)
        if not isinstance(controller, ControllerAuthority):
            return None
        if (
            name.startswith("get_")
            or name == "stop_cw_text"
            or (
                self._closing
                and self._ticket is not None
                and is_tuner_stop(name, params.get("value"))
            )
            or is_typed_transmission_end_command(name, params)
        ):
            # Reads, CW stop, and typed transmission ends bypass ticket capture.
            return None
        ticket = controller.capture()
        if received_in_doubt.get() and (
            name == "send_cw_text"
            or (name == "set_tuner_status" and params.get("value") == 2)
        ):
            # Nobody holds these: the operator saw them fail in the cut, and
            # they would go on the air seconds later (MOR-6805).
            logger.warning("control: %s refused: sent before or in a link gap", name)
            raise ControllerError("controller_not_ready", 503)
        # Break-in arms CW keying (MOR-3537), so enabling it is a TX start.
        # Raw CI-V and transmit_on have their own managed-TX checks.
        starts_tx = (
            name == "send_cw_text"
            or (
                name == "set_vox" and params.get("on", params.get("value")) is not False
            )
            or (name == "set_tuner_status" and params.get("value") == 2)
            or (name == "set_break_in" and params.get("mode") != 0)
        )
        authority = self._managed_tx_authority
        if ticket.remote and starts_transmission(name, params):
            if name != "send_cw_text" or self._cw_send_ingress != "api":
                raise ControllerError("controller_tx_unsupported")
            controller.validate_positive(ticket)
            if not isinstance(authority, ManagedTxAuthority):
                raise ControllerError("controller_not_ready", 503)
            # The HTTP credential has no socket identity. Capture requires a
            # live primary, which heads the controller's channel list.
            owner = owner or controller.control_session_ids(ticket)[0]
        # MOR-3534: the TX owner is server-known identity only. A request
        # field never names it.
        if (
            starts_tx
            and isinstance(authority, ManagedTxAuthority)
            and (refusal := authority.radio_tx_refusal_nowait()) is not None
        ):
            # MOR-3537: the radio transmits while no owner holds TX, whoever
            # keyed it (MOR-3921); nothing keys over it. Checked on admission and again
            # when the command runs, for every owner.
            raise ControllerError(refusal, 409)
        if (
            starts_tx
            and not owner_checked
            and isinstance(authority, ManagedTxAuthority)
        ):
            owner = owner or ticket.tx_owner or self._tx_owner
            if authority.held_by_other(owner):
                if name == "send_cw_text" and self._cw_send_ingress is not None:
                    raise _CwTxHeldByOther()
                raise ControllerError("controller_tx_unsupported")
            return owner
        return None

    async def _enqueue_command(
        self,
        name: str,
        params: dict[str, Any],
        *,
        command_id: str | None = None,
        source: CommandSource = "websocket",
        recall_queued: asyncio.Event | None = None,
        ptt_key: TxKey | None = None,
        ptt_release: _PttRelease | None = None,
    ) -> dict[str, Any]:
        if self._closing and starts_transmission(name, params):
            raise CommandError("positive TX admission was revoked")
        tx_owner = self._validate_controller_command(name, params)
        if name in self._MANAGED_PTT_COMMANDS:
            return await self._enqueue_managed_ptt(
                name,
                params,
                source=source,
                ptt_key=ptt_key,
                ptt_release=ptt_release,
            )
        intent_params = dict(params)
        # MOR-3537: the executor re-checks a TX start as this owner. Server
        # stamped only; a client-sent value never survives.
        intent_params.pop(_TX_OWNER_PARAM, None)
        if tx_owner is not None:
            intent_params[_TX_OWNER_PARAM] = tx_owner
        if self._server is not None:
            intent_params["_control_server"] = self._server
        if name in ("set_vfo", "select_vfo") and "receiver_count" not in intent_params:
            receiver_count = getattr(
                getattr(self._radio, "profile", None), "receiver_count", None
            )
            if isinstance(receiver_count, int) and not isinstance(receiver_count, bool):
                intent_params["receiver_count"] = receiver_count
        power_max_watts = None
        power_min_watts = None
        power_native_unit = getattr(self._radio, "native_power_unit", "raw_255")
        profile = getattr(self._radio, "profile", None)
        # MOR-4352: the whole-watt write quantum needs the watts scale on a
        # raw_255 radio too, so the max is threaded whenever either applies.
        power_write_quantum = getattr(profile, "power_write_quantum", None)
        if power_native_unit == "watts":
            power_max_watts = getattr(profile, "max_watts", None)
            power_min_watts = getattr(profile, "min_watts", None)
        elif power_write_quantum is not None:
            power_max_watts = getattr(profile, "max_watts", None)
        descriptor = command_descriptor(name)
        if (
            descriptor is not None
            and descriptor.name == "set_tuner_status"
            and self._managed_tx_authority is None
        ):
            descriptor = None
        if descriptor is not None and (
            self._server is None or getattr(self._server, "command_queue", None) is None
        ):
            raise RuntimeError("no command queue available")
        if descriptor is not None:
            intent = prepare_command_intent(
                self._radio,
                name,
                intent_params,
                source=source,
                command_id=command_id,
                session_id=self._session_id if source == "websocket" else None,
            )
        else:
            intent = command_intent_from_request(
                name,
                intent_params,
                source=source,
                command_id=command_id,
                session_id=self._session_id if source == "websocket" else None,
                power_native_unit=power_native_unit,
                power_max_watts=power_max_watts,
                power_min_watts=power_min_watts,
                power_write_quantum=power_write_quantum,
                publish_vfo_slot=not (
                    isinstance(profile, RadioProfile)
                    and profile.vfo_letter_unclaimed(control_transport_of(self._radio))
                ),
            )
        executor = None
        if descriptor is not None and descriptor.queue_policy == "coalesced":
            executor = _ControlCommandExecutor(self, wait_for_completion=False)
        elif (
            recall_queued is not None
            or self._cw_send_ingress is not None
            or is_tuner_stop(name, params.get("value"))
        ):
            # Keep the issuing channel's identity on the executor recheck.
            executor = _ControlCommandExecutor(self, recall_queued=recall_queued)
        result = await self._command_service.execute(intent, executor=executor)
        return dict(result.executor_result.details or {})

    async def _enqueue_managed_ptt(
        self,
        name: str,
        params: dict[str, Any],
        *,
        source: CommandSource,
        ptt_key: TxKey | None = None,
        ptt_release: _PttRelease | None = None,
    ) -> dict[str, Any]:
        if self._read_only:
            raise PermissionError(f"read-only mode: {name} rejected")
        if source != "websocket":
            raise CommandUnsupportedError(
                "momentary PTT requires a stable WebSocket owner; "
                "use managed force_off for unconditional release"
            )
        authority = self._managed_tx_authority
        if authority is None:
            raise _ManagedPttRefused(
                "managed transmit authority unavailable",
                ManagedTxRefusalReason.AUTHORITY_UNAVAILABLE,
            )
        if name == "ptt":
            on = params.get("state")
            if type(on) is not bool:
                raise ValueError("PTT state must be a boolean")
        else:
            on = name == "ptt_on"
        pending: asyncio.Task[ManagedTxSubmission] | None = None
        submission: ManagedTxSubmission
        try:
            if on:
                if self._server is None:
                    raise RuntimeError("no command queue available")
                if ptt_key is None:
                    ptt_key = self._register_ptt_key()
                    assert ptt_key is not None
                if self._closing or not authority.key_is_registered(ptt_key):
                    raise CommandError("positive TX admission was revoked")
                connection_generation = ptt_key.connection_generation
                if connection_generation is None:
                    raise RuntimeError("no radio connection when the key arrived")
                ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
                expires_at = ptt_key.expires_at_monotonic
                assert expires_at is not None
                pending = authority.start_ptt_submission(
                    True,
                    self._tx_owner,
                    ready=ready,
                    expires_at_monotonic=expires_at,
                    key=ptt_key,
                )
                submission = await self._server.enqueue_managed_positive_tx(
                    ready=ready,
                    submission=pending,
                    source=source,
                    session_id=self._session_id,
                    expires_at_monotonic=expires_at,
                    connection_generation=connection_generation,
                )
            elif ptt_release is None:
                submission = await authority.submit_ptt(False, self._tx_owner)
            else:
                # Cancelling the reply task must leave the release in flight.
                submission = await asyncio.shield(ptt_release)
        except (CommandError, RuntimeError, TimeoutError) as exc:
            if isinstance(exc, ManagedTxActuationRefused):
                raise _ManagedPttRefused(
                    "positive TX actuation was rejected", exc.reason
                ) from exc
            if _queue_refused_for_ptt_holder(exc, pending, self._tx_owner):
                raise _ManagedPttRefused(
                    _TX_HOLDER_CONFLICT, ManagedTxRefusalReason.TX_HELD_BY_OTHER
                ) from exc
            reason = (
                ManagedTxRefusalReason.OTHER
                if isinstance(exc, CommandError)
                else ManagedTxRefusalReason.AUTHORITY_UNAVAILABLE
            )
            if (
                type(exc) is CommandError
                and str(exc) == POSITIVE_TX_ADMISSION_REJECTED
                and pending is not None
                and pending.done()
                and not pending.cancelled()
                and pending.exception() is None
            ):
                reason = submission_refusal_reason(pending.result(), self._tx_owner)
            if (
                ptt_key is not None
                and ptt_key.superseded
                and reason is ManagedTxRefusalReason.OTHER
            ):
                # A press revoked before admission may have no receipt.
                # Preserve the holder refusal if another owner still holds TX.
                holder = (
                    authority.tx_holder_nowait()
                    if pending is None or pending.cancelled()
                    else None
                )
                if holder is not None and holder != self._tx_owner:
                    raise _ManagedPttRefused(
                        _TX_HOLDER_CONFLICT, ManagedTxRefusalReason.TX_HELD_BY_OTHER
                    ) from exc
                return {"superseded": True}
            if reason is ManagedTxRefusalReason.AUTHORITY_UNAVAILABLE:
                # MOR-6600: an expired wait in the command queue answers with
                # the same code as a missing authority; the log says which.
                logger.warning("control: command %r refused on %r", name, exc)
            raise _ManagedPttRefused(
                "managed transmit authority unavailable", reason
            ) from exc
        if submission.outcome is not ManagedTxOutcome.ACCEPTED:
            if _ptt_refusal_names_holder(submission, self._tx_owner):
                raise _ManagedPttRefused(
                    _TX_HOLDER_CONFLICT, ManagedTxRefusalReason.TX_HELD_BY_OTHER
                )
            reason = submission_refusal_reason(submission, self._tx_owner)
            if (
                ptt_key is not None
                and ptt_key.superseded
                and reason is ManagedTxRefusalReason.OTHER
            ):
                return {"superseded": True}
            raise _ManagedPttRefused("managed PTT admission rejected", reason)
        server, radio = self._server, self._radio
        if (
            on
            and radio is not None
            and isinstance(server, ModInputWarningHost)
            and any(
                effect.operation is ActuationOperation.PTT_ON
                for effect in submission.transition.effects
            )
        ):
            server._spawn(
                warn_when_mod_input_blocks_voice(server, radio, self._session_id)
            )
        return {"state": on} if name == "ptt" else {}

    async def _execute_intent(
        self,
        intent: CommandIntent,
        *,
        wait_for_completion: bool = True,
        recall_queued: asyncio.Event | None = None,
    ) -> CommandExecutionResult:
        # A websocket intent is built only by ``_enqueue_command``, which ran
        # the owner check as the issuing socket; this executor may be a fresh
        # handler with no socket identity of its own. Another owner may have
        # keyed since that check (MOR-3537), so a TX start is checked again
        # here as the owner it was stamped with. A descriptor intent drops
        # the stamp: its TUNE is refused at the write by
        # ``admit_managed_write`` while any owner holds TX.
        stamped = (
            intent.params.get(_TX_OWNER_PARAM) if intent.source == "websocket" else None
        )
        self._validate_controller_command(
            intent.name,
            dict(intent.params),
            owner_checked=intent.source == "websocket" and not isinstance(stamped, str),
            owner=stamped if isinstance(stamped, str) else None,
        )
        if intent.name == "set_vfo_freq":
            if self._read_only:
                raise PermissionError("read-only mode: set_vfo_freq rejected")
            if "vfo_freq_direct" not in self._capabilities():
                raise CommandUnsupportedError("direct VFO frequency is unavailable")
            params = dict(intent.params)
            if self._server is None:
                raise RuntimeError("no command queue available")
            queue = self._server.command_queue
            vfo_future = asyncio.get_running_loop().create_future()
            vfo_generation = queue.capture_connection_generation()
            result = self._enqueue_rc_frequency(
                intent.name,
                params,
                queue,
                self._radio,
                ordered_context=dict(
                    future=vfo_future,
                    command_id=intent.id,
                    source=intent.source,
                    session_id=params.get("session_id"),
                    command_service=self._command_service,
                    provider_generation=params["provider_generation"],
                    connection_generation=vfo_generation,
                    expires_at_monotonic=self._clock() + (intent.timeout or 2.0),
                ),
            )
            observation = await asyncio.wait_for(
                vfo_future, timeout=intent.timeout or 2.0
            )
            # No await between this guard and executor-result delivery: another
            # selection may have run after the poller's transaction lock released.
            store = self._server.command_state_store
            if (
                queue.capture_connection_generation() != vfo_generation
                or store.provider_generation != params["provider_generation"]
            ):
                raise CommandRejectedError(
                    "VFO identity changed before readback delivery"
                )
            if params["expected_active_slot"] != "selected":
                try:
                    field = store.snapshot().field(FieldPath.active_slot("0"))
                except KeyError as exc:
                    raise CommandRejectedError(
                        "VFO identity lost before readback delivery"
                    ) from exc
                if (
                    field.provider_generation != params["provider_generation"]
                    or field.freshness is not FreshnessState.FRESH
                    or field.value != params["expected_active_slot"]
                ):
                    raise CommandRejectedError(
                        "VFO identity changed before readback delivery"
                    )
            return CommandExecutionResult(
                observations=() if observation is None else (observation,),
                details=result,
            )
        descriptor = command_descriptor(intent.name)
        if (
            descriptor is not None
            and descriptor.name == "set_tuner_status"
            and self._managed_tx_authority is None
        ):
            descriptor = None
        if descriptor is not None:
            if self._server is None:
                raise RuntimeError("no command queue available")
            queue = self._server.command_queue
            future: asyncio.Future[None] | None = (
                asyncio.get_running_loop().create_future()
                if wait_for_completion
                else None
            )
            raw_session_id = intent.params.get("session_id")
            session_id = None if raw_session_id is None else str(raw_session_id)
            provider_generation: int | None = None
            connection_generation: object | None = None
            if self._managed_tx_authority is not None:
                provider_generation = (
                    self._server.command_state_store.provider_generation
                )
                connection_generation = queue.capture_connection_generation()
            enqueue_command_intent(
                queue,
                intent,
                future=future,
                command_id=intent.id,
                source=intent.source,
                session_id=session_id,
                command_service=self._command_service,
                timeout=intent.timeout,
                expires_at_monotonic=(
                    None
                    if intent.timeout is None
                    else asyncio.get_running_loop().time() + intent.timeout
                ),
                provider_generation=provider_generation,
                connection_generation=connection_generation,
            )
            if future is None:
                return CommandExecutionResult(
                    details=_with_admitted_level(intent, descriptor.result(intent))
                )
            try:
                await asyncio.wait_for(future, timeout=intent.timeout)
            except asyncio.CancelledError:
                if not future.done():
                    future.cancel()
                raise
            finally:
                if not future.done():
                    future.cancel()
            return CommandExecutionResult(
                details=_with_admitted_level(intent, descriptor.result(intent))
            )

        params = dict(intent.params)
        params.pop("_control_server", None)
        params.pop(_TX_OWNER_PARAM, None)
        result = await self._enqueue_legacy_command(
            intent.name,
            params,
            command_id=intent.id,
            source=intent.source,
            command_service=self._command_service,
            recall_queued=recall_queued,
        )
        details = _with_admitted_level(intent, result)
        if intent.name == "set_filter_width":
            receiver = int(params.get("receiver", 0))
            details = _with_admitted_width(
                intent,
                details,
                profile=getattr(self._radio, "profile", None),
                mode=_observed_receiver_mode(self._server, receiver),
                narrow=_observed_receiver_narrow(self._server, receiver),
            )
        return CommandExecutionResult(details=details)

    async def _enqueue_legacy_command(
        self,
        name: str,
        params: dict[str, Any],
        *,
        command_id: str,
        source: CommandSource,
        command_service: CommandService,
        recall_queued: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        """Build a Command dataclass, enqueue it, and return the ack result.

        Delegates to group-specific handlers to keep each branch focused.
        """
        logger.info("enqueue_command: %s params=%s", name, params)
        radio = self._radio

        # Transmit safety gate — must come before any dispatch.
        if self._read_only and name in self._TX_COMMANDS:
            raise PermissionError(f"read-only mode: {name} rejected")

        # Read-only commands — bypass command queue
        result = await self._enqueue_read_only(name, params, radio)
        if result is not None:
            return result

        _refuse_off_domain_control(radio, name, params)

        q = self._server.command_queue if self._server is not None else None
        if q is None:
            raise RuntimeError("no command queue available")
        q = _CommandMetadataQueue(
            q,
            command_id=command_id,
            source=source,
            session_id=None
            if params.get("session_id") is None
            else str(params["session_id"]),
            command_service=command_service,
            recall_queued=recall_queued,
            # The page waits 15 s for an outcome: 10 to go out, 5 to be proved.
            limits=(
                {"expires_at_monotonic": self._clock() + 10.0}
                if name in physical_write_outcome_commands(radio)
                else {}
            ),
        )

        # Dispatch to group handlers
        for handler in (
            self._enqueue_rc_frequency,
            self._enqueue_rc_power,
            self._enqueue_rc_dsp,
            self._enqueue_rc_audio,
            self._enqueue_rc_scope,
            self._enqueue_rc_antenna,
            self._enqueue_rc_system,
        ):
            result = handler(name, params, q, radio)
            if result is not None:
                return result

        result = await self._enqueue_rc_memory(name, params, q, radio)
        if result is None:
            result = self._enqueue_rc_misc(name, params, q, radio)
        if result is not None:
            return result

        raise ValueError(f"unhandled command: {name!r}")

    # ------------------------------------------------------------------
    # Read-only commands (no command queue needed)
    # ------------------------------------------------------------------

    async def _enqueue_read_only(
        self,
        name: str,
        params: dict[str, Any],
        radio: "Radio | None",
    ) -> dict[str, Any] | None:
        """Handle get_* and CW text commands that bypass the command queue.

        Returns None if *name* is not a read-only command.
        """
        handler = self._READ_ONLY_HANDLERS.get(name)
        if handler is None:
            return None
        return await handler(self, params, radio)

    async def _apply_digital_voice(
        self,
        params: dict[str, Any],
        radio: "Radio | None",  # noqa: ARG002
    ) -> dict[str, Any]:
        """Admit ``set_digital_voice`` (MOR-3139).

        Server-owned like monitor mute: the flag lives on the web server,
        not in the radio, so it bypasses the radio queue — the web page
        sends the ordinary ``set_mode`` command itself. Read-only sessions
        keep the same permission as a mode change: this never keys, so it
        stays out of ``_TX_COMMANDS``.
        """
        enabled = params.get("enabled")
        if type(enabled) is not bool:
            raise ValueError("set_digital_voice 'enabled' must be a boolean")
        rx = _int_param(params.get("receiver", 0), "receiver")
        _refuse_unsupported_receiver(self._radio, rx, operation="set_digital_voice")
        server = self._server
        if server is None:
            raise RuntimeError("no command queue available")
        set_voice = getattr(server, "set_digital_voice", None)
        if not callable(set_voice):
            raise RuntimeError("digital voice is not available")
        result: dict[str, Any] = set_voice(enabled=enabled, receiver=rx)
        return result

    async def _apply_monitor_mute(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        """Save or restore the pre-MUTE AF levels, then write them (MOR-2583).

        Runs here rather than through the command queue: one operator action
        writes every receiver the radio has, and the saved levels are server
        process state, not a radio field the queue can carry.
        """
        if radio is None:
            raise RuntimeError("radio connection not available")
        if "af_level" not in self._capabilities():
            raise CommandUnsupportedError("radio does not support AF level control")
        server = self._server
        state = getattr(server, "monitor_mute", None)
        store = getattr(server, "command_state_store", None)
        if not isinstance(state, MonitorMuteState) or not isinstance(store, StateStore):
            raise RuntimeError("monitor mute state is not available")
        on = params.get("on")
        if type(on) is not bool:
            raise ValueError("monitor mute 'on' must be a boolean")
        await apply_monitor_mute(state, radio, store, on=on)
        if hasattr(server, "publish_monitor_mute"):
            server.publish_monitor_mute()
        return {"on": on}

    # ------------------------------------------------------------------
    # Read-only command handlers (one per command, dispatched via table)
    # ------------------------------------------------------------------

    async def _ro_get_system_date(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        if radio is None:
            raise RuntimeError("radio connection not available")
        if CAP_SYSTEM_SETTINGS not in radio.capabilities:
            raise RuntimeError("radio does not support this command")
        year, month, day = await radio.get_system_date()
        return {"year": year, "month": month, "day": day}

    async def _ro_audio_retry(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        result: AudioRetryResult
        if not isinstance(radio, AudioRetryCapable):
            result = {"accepted": False, "reason": "unsupported"}
        elif await radio.retry_audio(wait=False):
            result = {"accepted": True}
        else:
            result = {"accepted": False, "reason": "not_applicable"}
        return dict(result)

    async def _ro_get_system_time(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        if radio is None:
            raise RuntimeError("radio connection not available")
        if CAP_SYSTEM_SETTINGS not in radio.capabilities:
            raise RuntimeError("radio does not support this command")
        hour, minute = await radio.get_system_time()
        return {"hour": hour, "minute": minute}

    async def _ro_get_dual_watch(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        if radio is None:
            raise RuntimeError("radio connection not available")
        if CAP_DUAL_WATCH not in radio.capabilities:
            raise RuntimeError("radio does not support this command")
        on = await radio.get_dual_watch()
        return {"on": on}

    async def _ro_get_tuner_status(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        if radio is None:
            raise RuntimeError("radio connection not available")
        if CAP_TUNER not in radio.capabilities:
            raise RuntimeError("radio does not support this command")
        status = await radio.get_tuner_status()
        label = {0: "OFF", 1: "ON", 2: "TUNING"}.get(status, "UNKNOWN")
        return {"status": status, "label": label}

    async def _ro_send_cw_text(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        if radio is None:
            raise RuntimeError("radio connection not available")
        # MOR-3678: the radio's send_cw_text admits the text against its
        # profile's ``cw_text`` (``admit_cw_text``), the one check shared
        # with the CLI; the handler passes the text through unchanged. The
        # ``cw`` tag (decoder, console, keyer controls) is not a second gate.
        # A backend with no send_cw_text at all (external rigctld) is an
        # unsupported command, not a programmer error.
        send_cw_text = cw_text_sender(radio)
        if send_cw_text is None:
            raise RuntimeError("radio does not support this command")
        text = str(params.get("text", ""))
        await send_cw_text(text)
        return {"text": text}

    async def _ro_stop_cw_text(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        if radio is None:
            raise RuntimeError("radio connection not available")
        profile = getattr(radio, "profile", None)
        sends_cw_text = isinstance(profile, RadioProfile) and profile.cw_text.supported
        # MOR-3678: a radio that can send CW text can stop it, cw tag or not.
        if CAP_CW not in radio.capabilities and not sends_cw_text:
            raise RuntimeError("radio does not support this command")
        await radio.stop_cw_text()
        return {}

    async def _ro_get_break_in_delay(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        if radio is None:
            raise RuntimeError("radio connection not available")
        if CAP_BREAK_IN not in radio.capabilities:
            raise RuntimeError("radio does not support this command")
        level = await radio.get_break_in_delay()
        return {"level": level}

    async def _ro_get_dash_ratio(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        if radio is None:
            raise RuntimeError("radio connection not available")
        if CAP_CW not in radio.capabilities:
            raise RuntimeError("radio does not support this command")
        value = await radio.get_dash_ratio()
        return {"value": value}

    async def _get_mod_level(self, attr: str, radio: "Radio | None") -> dict[str, Any]:
        # Shared body for get_acc1_mod_level / get_usb_mod_level / get_lan_mod_level.
        if radio is None:
            raise RuntimeError("radio connection not available")
        if CAP_DATA_MODE not in radio.capabilities:
            raise RuntimeError("radio does not support this command")
        level = await getattr(radio, attr)()
        return {"level": level}

    async def _ro_get_acc1_mod_level(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        return await self._get_mod_level("get_acc1_mod_level", radio)

    async def _ro_get_usb_mod_level(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        return await self._get_mod_level("get_usb_mod_level", radio)

    async def _ro_get_lan_mod_level(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        return await self._get_mod_level("get_lan_mod_level", radio)

    async def _get_data_mod_input(
        self, attr: str, radio: "Radio | None"
    ) -> dict[str, Any]:
        # Shared body for get_data{off,1,2,3}_mod_input.
        if radio is None:
            raise RuntimeError("radio connection not available")
        if CAP_DATA_MODE not in radio.capabilities:
            raise RuntimeError("radio does not support this command")
        source = await getattr(radio, attr)()
        return {"source": source}

    async def _ro_get_data_off_mod_input(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        return await self._get_data_mod_input("get_data_off_mod_input", radio)

    async def _ro_get_data1_mod_input(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        return await self._get_data_mod_input("get_data1_mod_input", radio)

    async def _ro_get_data2_mod_input(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        return await self._get_data_mod_input("get_data2_mod_input", radio)

    async def _ro_get_data3_mod_input(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        return await self._get_data_mod_input("get_data3_mod_input", radio)

    async def _ro_set_tuner_status(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        if "value" not in params:
            raise ValueError("missing required 'value' parameter")
        value = params["value"]
        if type(value) is not int or value not in (0, 1, 2):
            raise ValueError(f"tuner value must be 0, 1, or 2; got {value!r}")
        if self._read_only and value == 2:
            raise PermissionError("read-only mode: set_tuner_status TUNING rejected")

        rf_state = self._observed_rf_state()

        command = SetTunerStatus(value)
        decision = evaluate_tx_interlock(command, rf_state=rf_state)
        if not decision.allowed:
            raise CommandError(decision.reason)

        # Try direct call if the radio has the method
        if radio is not None and CAP_TUNER in radio.capabilities:
            outcome = await radio.set_tuner_status(value)
        else:
            # Await the poller's real completion instead of acknowledging a
            # fire-and-forget enqueue that may subsequently fail.
            from ..server import _COMMAND_BATCH_STEP_TIMEOUT  # noqa: TID251

            q = self._server.command_queue if self._server is not None else None
            if q is None:
                raise RuntimeError("no command queue available")
            put_ordered = getattr(q, "put_ordered", None)
            if not callable(put_ordered):
                raise RuntimeError("tuner command completion is unavailable")
            completion: asyncio.Future[object] = (
                asyncio.get_running_loop().create_future()
            )
            if value == 0 and self._ticket is not None:
                put_ordered(command, future=completion, session_id=self._session_id)
            else:
                put_ordered(command, future=completion)
            outcome = await asyncio.wait_for(
                completion, timeout=_COMMAND_BATCH_STEP_TIMEOUT
            )
        if outcome is False:
            raise CommandError("tuner command was rejected by the backend")
        label = {0: "OFF", 1: "ON", 2: "TUNING"}[value]
        return {"value": value, "label": label}

    def _observed_rf_state(self) -> RfState:
        """Resolve current RF state through the shared strict resolver."""
        state_store = getattr(self._server, "command_state_store", None)
        if isinstance(state_store, StateStore):
            return resolve_rf_state(state_store.snapshot())
        return RfState.UNKNOWN

    async def _ro_get_ref_adjust(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        if radio is None:
            raise RuntimeError("radio connection not available")
        if CAP_SYSTEM_SETTINGS not in radio.capabilities:
            raise RuntimeError("radio does not support this command")
        value = await radio.get_ref_adjust()
        return {"value": value}

    async def _ro_get_civ_transceive(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        if radio is None:
            raise RuntimeError("radio connection not available")
        if CAP_SYSTEM_SETTINGS not in radio.capabilities:
            raise RuntimeError("radio does not support this command")
        on = await radio.get_civ_transceive()
        return {"on": on}

    async def _ro_get_civ_output_ant(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        if radio is None:
            raise RuntimeError("radio connection not available")
        if CAP_ANTENNA not in radio.capabilities:
            raise RuntimeError("radio does not support this command")
        on = await radio.get_civ_output_ant()
        return {"on": on}

    async def _ro_get_af_mute(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        if radio is None:
            raise RuntimeError("radio connection not available")
        if CAP_AF_LEVEL not in radio.capabilities:
            raise RuntimeError("radio does not support this command")
        rx = _int_param(params.get("receiver", 0), "receiver")
        _refuse_unsupported_receiver(self._radio, rx, operation="get_af_mute")
        on = await radio.get_af_mute(receiver=rx)
        return {"on": on, "receiver": rx}

    async def _ro_get_tuning_step(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        if radio is None:
            raise RuntimeError("radio connection not available")
        if CAP_TUNING_STEP not in radio.capabilities:
            raise RuntimeError("radio does not support this command")
        step = await radio.get_tuning_step()
        return {"step": step}

    async def _ro_get_utc_offset(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        if radio is None:
            raise RuntimeError("radio connection not available")
        if CAP_SYSTEM_SETTINGS not in radio.capabilities:
            raise RuntimeError("radio does not support this command")
        hours, minutes, is_negative = await radio.get_utc_offset()
        return {"hours": hours, "minutes": minutes, "is_negative": is_negative}

    async def _ro_get_band_edge_freq(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        if radio is None:
            raise RuntimeError("radio connection not available")
        if CAP_BAND_EDGE not in radio.capabilities:
            raise RuntimeError("radio does not support this command")
        freq = await radio.get_band_edge_freq()
        return {"freq": freq}

    async def _ro_get_xfc_status(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        if radio is None:
            raise RuntimeError("radio connection not available")
        if CAP_XFC not in radio.capabilities:
            raise RuntimeError("radio does not support this command")
        on = await radio.get_xfc_status()
        return {"on": on}

    async def _ro_cw_auto_tune(
        self, params: dict[str, Any], radio: "Radio | None"
    ) -> dict[str, Any]:
        return await self._cw_auto_tune()

    # Dispatch table: command name → read-only handler.
    # Entries returning None mean the command is not handled here and the
    # caller (``_enqueue_command``) routes it through the command queue.
    _READ_ONLY_HANDLERS: ClassVar[
        dict[
            str,
            Callable[
                ["ControlHandler", dict[str, Any], "Radio | None"],
                Awaitable[dict[str, Any]],
            ],
        ]
    ] = {
        "get_system_date": _ro_get_system_date,
        "audio_retry": _ro_audio_retry,
        "get_system_time": _ro_get_system_time,
        "get_dual_watch": _ro_get_dual_watch,
        "get_tuner_status": _ro_get_tuner_status,
        "send_cw_text": _ro_send_cw_text,
        "stop_cw_text": _ro_stop_cw_text,
        "get_break_in_delay": _ro_get_break_in_delay,
        "get_dash_ratio": _ro_get_dash_ratio,
        "get_acc1_mod_level": _ro_get_acc1_mod_level,
        "get_usb_mod_level": _ro_get_usb_mod_level,
        "get_lan_mod_level": _ro_get_lan_mod_level,
        "get_data_off_mod_input": _ro_get_data_off_mod_input,
        "get_data1_mod_input": _ro_get_data1_mod_input,
        "get_data2_mod_input": _ro_get_data2_mod_input,
        "get_data3_mod_input": _ro_get_data3_mod_input,
        "set_tuner_status": _ro_set_tuner_status,
        "get_ref_adjust": _ro_get_ref_adjust,
        "get_civ_transceive": _ro_get_civ_transceive,
        "get_civ_output_ant": _ro_get_civ_output_ant,
        "get_af_mute": _ro_get_af_mute,
        "set_monitor_mute": _apply_monitor_mute,
        "set_digital_voice": _apply_digital_voice,
        "get_tuning_step": _ro_get_tuning_step,
        "get_utc_offset": _ro_get_utc_offset,
        "get_band_edge_freq": _ro_get_band_edge_freq,
        "get_xfc_status": _ro_get_xfc_status,
        "cw_auto_tune": _ro_cw_auto_tune,
    }

    async def _cw_auto_tune(self) -> dict[str, Any]:
        """Detect CW tone via FFT and shift VFO to zero-beat."""
        from ...cw_auto_tuner import CwAutoTuner

        if self._server is None:
            raise RuntimeError("server not available")
        if (
            not {CAP_CW, CAP_AUDIO}.issubset(runtime_capabilities(self._radio))
            or getattr(self._server, "_audio_scope_source", None) is None
        ):
            raise RuntimeError("CW auto-tune requires RX audio FFT")

        state_store = getattr(self._server, "command_state_store", None)
        if not isinstance(state_store, StateStore):
            raise RuntimeError("CW auto-tune requires observed active RX")
        try:
            active_field = state_store.snapshot().field(
                FieldPath.global_("slow_state", "active")
            )
        except KeyError:
            raise RuntimeError("CW auto-tune requires observed active RX") from None
        active = active_field.value
        if active_field.freshness is not FreshnessState.FRESH or active not in (
            "MAIN",
            "SUB",
        ):
            raise RuntimeError("CW auto-tune requires observed active RX")

        state = self._server._radio_state
        receiver = 1 if active == "SUB" else 0
        freq = state.sub.freq if receiver else state.main.freq

        broadcaster = self._server._audio_broadcaster
        tuner = CwAutoTuner()

        done: asyncio.Event = asyncio.Event()
        result: list[int | None] = []

        def _on_detected(hz: int | None) -> None:
            result.append(hz)
            done.set()

        tuner.start_collection(_on_detected)
        # MOR-5865: the tuner corrects the ACTIVE receiver, so it reads that
        # receiver's channel (the stereo contract: L=MAIN, R=SUB). The shared
        # tap hands out MAIN otherwise, and SUB was retuned from MAIN's tone.
        tap_handle = broadcaster._tap_registry.register(
            "cw_auto_tune",
            tuner.feed_audio,
            channel="right" if receiver == 1 else "left",
        )
        await broadcaster.ensure_relay()

        try:
            await asyncio.wait_for(done.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            tuner.cancel()
            return {"detected": None, "applied": False}
        finally:
            broadcaster._tap_registry.unregister(tap_handle)
            await broadcaster.release_relay_if_idle()

        hz = result[0] if result else None
        if hz is None:
            return {"detected": None, "applied": False}

        # Read current CW pitch from state, compute VFO shift.
        # MOR-2482: an unobserved pitch (never reported by the radio) must
        # not be replaced by a fabricated default — without it no honest
        # delta exists, so the VFO stays put and the response says so.
        cw_pitch = state.cw_pitch
        if cw_pitch <= 0:
            return {
                "detected": hz,
                "cw_pitch": None,
                "delta": None,
                "applied": False,
                "reason": "cw_pitch_unknown",
            }
        delta = hz - cw_pitch

        if abs(delta) > 5:
            # Shift VFO frequency to zero-beat
            command = SetFreq(freq + delta, receiver=receiver)
            q = self._server.command_queue
            q.put(command)

        return {
            "detected": hz,
            "cw_pitch": cw_pitch,
            "delta": delta,
            "applied": abs(delta) > 5,
        }

    # ------------------------------------------------------------------
    # Frequency / mode / band / VFO / RIT / split
    # ------------------------------------------------------------------

    def _enqueue_rc_frequency(
        self,
        name: str,
        params: dict[str, Any],
        q: Any,
        radio: "Radio | None",
        *,
        ordered_context: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        match name:
            case "set_vfo_freq":
                if ordered_context is None:
                    raise CommandRejectedError(
                        "direct VFO write requires completion context"
                    )
                q.put_ordered(
                    SetVfoFreq(
                        freq=params["freq"],
                        receiver=params["receiver"],
                        slot=params["slot"],
                        expected_active_slot=params["expected_active_slot"],
                        provider_generation=params["provider_generation"],
                    ),
                    **ordered_context,
                )
                return {
                    key: params[key]
                    for key in (
                        "freq",
                        "receiver",
                        "slot",
                        "expected_active_slot",
                        "provider_generation",
                    )
                }
            case "send_civ":
                if radio is None or not isinstance(radio, CivCommandCapable):
                    raise RuntimeError("radio does not support send_civ")
                if "command" not in params:
                    raise ValueError("missing required 'command' parameter")
                command = _int_param(params["command"], "command")
                if not 0 <= command <= 0xFF:
                    raise ValueError(f"command must be 0-255, got {command}")
                raw_sub = params.get("sub")
                sub = None if raw_sub is None else _int_param(raw_sub, "sub")
                if sub is not None and not 0 <= sub <= 0xFF:
                    raise ValueError(f"sub must be 0-255, got {sub}")
                wait_response = bool(params.get("wait_response", False))
                if wait_response:
                    raise ValueError(
                        "wait_response is not supported for HTTP send_civ yet"
                    )
                raw_data = params.get("data", "")
                if not isinstance(raw_data, str):
                    raise ValueError("data must be a hex string")
                if len(raw_data) % 2 != 0:
                    raise ValueError("data must be an even-length hex string")
                if any(ch not in "0123456789abcdefABCDEF" for ch in raw_data):
                    raise ValueError("data must be a compact hex string")
                data = bytes.fromhex(raw_data)
                if self._managed_tx_authority is not None and (
                    classify_raw_civ_frame_tx_family(
                        build_civ_frame(0x00, 0x00, command, sub, data)
                    )
                    is not False
                ):
                    raise TxInterlockRefusal(
                        "raw CI-V TX-family send_civ is refused while the "
                        "radio is under managed TX authority",
                        reason_code="managed_tx_refused",
                    )
                queue_cmd = SendCiv(command=command, sub=sub, data=data)
                put_ordered = getattr(q, "put_ordered", None)
                if callable(put_ordered):
                    put_ordered(queue_cmd)
                else:
                    q.put(queue_cmd)
                return {
                    "command": command,
                    "sub": sub,
                    "data": data.hex().upper(),
                    "wait_response": False,
                }
            case "set_band":
                band = _int_param(params["band"], "band")
                rx = _int_param(params.get("receiver", 0), "receiver")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_band")
                q.put(SetBand(band, receiver=rx))
                return {"band": band}
            case "set_freq":
                freq = _int_param(params["freq"], "freq")
                rx = _int_param(params.get("receiver", 0), "receiver")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_freq")
                q.put(SetFreq(freq, receiver=rx))
                return {"freq": freq, "receiver": rx}
            case "set_mode":
                mode = str(params["mode"])
                rx = _int_param(params.get("receiver", 0), "receiver")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_mode")
                # MOR-495: an optional filter (1-3) recalls the destination
                # mode's remembered filter, mirroring the radio front panel.
                # Accept either `filter` or `filter_num`; absent → mode-only
                # (radio applies its mode-default filter).
                fil_raw = params.get("filter", params.get("filter_num"))
                fil_num = None if fil_raw is None else _int_param(fil_raw, "filter")
                q.put(SetMode(mode, filter_width=fil_num, receiver=rx))
                result: dict[str, Any] = {"mode": mode, "receiver": rx}
                if fil_num is not None:
                    result["filter"] = fil_num
                return result
            case "set_filter":
                fil_str = str(params.get("filter", "FIL1"))
                fil_num = int(fil_str[-1]) if fil_str[-1].isdigit() else 1
                rx = _int_param(params.get("receiver", 0), "receiver")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_filter")
                q.put(SetFilter(fil_num, receiver=rx))
                return {"filter": fil_str, "receiver": rx}
            case "set_filter_width":
                width = _int_param(params["width"], "width")
                rx = _int_param(params.get("receiver", 0), "receiver")
                _refuse_unsupported_receiver(
                    self._radio, rx, operation="set_filter_width"
                )
                q.put(SetFilterWidth(width, receiver=rx))
                return {"width": width, "receiver": rx}
            case "reset_filter_width":
                # MOR-2535: no width parameter — the radio resolves its own
                # mode-dependent default, so the response carries no
                # ``admitted_width`` either. Capability-gated: the tag exists
                # exactly when the profile declares a writeable
                # radio-default code.
                receiver = params.get("receiver", 0)
                if type(receiver) is not int or receiver not in (0, 1):
                    raise ValueError("receiver must be the integer 0 or 1")
                rx = receiver
                self._ensure_capability(
                    CAP_FILTER_WIDTH_RADIO_DEFAULT, "reset_filter_width"
                )
                _refuse_unsupported_receiver(
                    self._radio, rx, operation="reset_filter_width"
                )
                q.put(ResetFilterWidth(receiver=rx))
                return {"receiver": rx}
            case "set_filter_shape":
                shape = _int_param(params["shape"], "shape")
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("filter_shape", "set_filter_shape")
                _refuse_unsupported_receiver(
                    self._radio, rx, operation="set_filter_shape"
                )
                q.put(SetFilterShape(shape, receiver=rx))
                return {"shape": shape, "receiver": rx}
            case "set_if_shift":
                offset = _int_param(params["offset"], "offset")
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("if_shift", "set_if_shift")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_if_shift")
                q.put(SetIfShift(offset, receiver=rx))
                return {"offset": offset, "receiver": rx}
            case "set_rit_status":
                on = bool(params.get("on", False))
                self._ensure_capability("rit", "set_rit_status")
                q.put(SetRitStatus(on))
                return {"on": on}
            case "set_rit_tx_status":
                on = bool(params.get("on", False))
                self._ensure_capability("rit", "set_rit_tx_status")
                q.put(SetRitTxStatus(on))
                return {"on": on}
            case "set_rit_frequency":
                freq = _int_param(params.get("freq", 0), "freq")
                self._ensure_capability("rit", "set_rit_frequency")
                q.put(SetRitFrequency(freq))
                return {"freq": freq}
            case "set_split":
                on = bool(params.get("on", False))
                self._ensure_capability("split", "set_split")
                q.put(SetSplit(on))
                return {"on": on}
            case "set_vfo" | "select_vfo":
                vfo = str(params.get("vfo", "A"))
                # getattr: a few tests build the handler without __init__.
                profile = _command_profile(radio, getattr(self, "_radio_model", None))
                # MOR-7261: one shared rule with the published ``vfoSelect``.
                # On a radio's own ``ab_shared`` profile the letters name its
                # two receivers; a backend that owns its state answers itself.
                names_receiver = (
                    provider_state_vfo_scheme(radio) is None
                    and profile is not None
                    and profile.vfo_scheme == "ab_shared"
                )
                if (
                    vfo.strip().upper() in ("A", "B", "VFOA", "VFOB")
                    and not names_receiver
                    and vfo_select_supported(radio, profile) is False
                ):
                    raise ValueError(
                        f"command {name!r} is not supported by active profile"
                    )
                q.put(SelectVfo(vfo))
                return {"vfo": vfo}
            case "vfo_swap" | "vfo_equalize":
                profile = _command_profile(radio)
                # One shared rule with capability projection
                # (``web/runtime_helpers.py: projected_vfo_capability_tags``).
                if profile is None or not profile.supports_vfo_command(name):
                    raise ValueError(
                        f"command {name!r} is not supported by active profile"
                    )
                q.put(VfoSwap() if name == "vfo_swap" else VfoEqualize())
                return {}
            case "set_data_mode":
                dm = _int_param(params["mode"], "mode")
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("data_mode", "set_data_mode")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_data_mode")
                q.put(SetDataMode(dm, receiver=rx))
                return {"mode": dm, "receiver": rx}
            case _:
                return None

    # ------------------------------------------------------------------
    # Power / PTT / RF power
    # ------------------------------------------------------------------

    def _enqueue_rc_power(
        self,
        name: str,
        params: dict[str, Any],
        q: Any,
        radio: "Radio | None",
    ) -> dict[str, Any] | None:
        match name:
            case "set_rf_power" | "set_power":
                if radio is None:
                    raise RuntimeError("radio connection not available")
                if not isinstance(radio, PowerControlCapable):
                    raise ValueError(
                        "command set_rf_power is not supported by this radio "
                        "(radio does not implement PowerControlCapable)"
                    )
                if isinstance(
                    radio, ProviderOwnedStateCapable
                ) and not radio.supports_command("set_rf_power"):
                    # MOR-6177: the structural protocol above passes for a
                    # provider-owned backend whose daemon never listed the
                    # set level (its methods all exist) -- the daemon's own
                    # statement decides, so the write is refused at
                    # admission instead of failing at execution. Only a
                    # provider-owned backend is asked: a native backend's
                    # ``supports_command`` never promised this command, so
                    # its admission stays the structural check above,
                    # exactly as before MOR-6177.
                    raise ValueError(
                        "command set_rf_power is not supported by this radio "
                        "(radio does not list the RFPOWER set level)"
                    )
                level = _level_for_power(params["level"], radio)
                # Tag the unit per radio's wire-level scale. Icom CI-V
                # backends expose ``native_power_unit = "raw_255"``,
                # Yaesu CAT exposes ``"watts"`` — see
                # :class:`PowerControlCapable.native_power_unit`.
                # ``isinstance`` above narrows ``radio`` to
                # :class:`PowerControlCapable`, so the attribute is
                # typed ``Literal["raw_255", "watts"]`` with no
                # ``getattr`` fallback needed.
                q.put(SetPower(level, unit=radio.native_power_unit))
                return {"level": level}
            case "set_powerstat":
                if radio is None:
                    raise RuntimeError("radio connection not available")
                if CAP_POWER_CONTROL not in radio.capabilities:
                    raise ValueError(
                        "command set_powerstat is not supported by this radio "
                        "(missing power_control capability)"
                    )
                on = bool(params.get("on", True))
                q.put(SetPowerstat(on))
                return {"on": on}
            case "set_drive_gain":
                level = _int_param(params["level"], "level")
                self._ensure_capability("drive_gain", "set_drive_gain")
                q.put(SetDriveGain(level))
                return {"level": level}
            case _:
                return None

    # ------------------------------------------------------------------
    # DSP: NR / NB / AGC / notch / PBT / IF-shift / digisel / IP+
    # ------------------------------------------------------------------

    def _enqueue_rc_dsp(
        self,
        name: str,
        params: dict[str, Any],
        q: Any,
        radio: "Radio | None",
    ) -> dict[str, Any] | None:
        match name:
            case "set_nb":
                on = bool(params.get("on", False))
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("nb", "set_nb")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_nb")
                q.put(SetNB(on, receiver=rx))
                return {"on": on, "receiver": rx}
            case "set_nr":
                on = bool(params.get("on", False))
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("nr", "set_nr")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_nr")
                q.put(SetNR(on, receiver=rx))
                return {"on": on, "receiver": rx}
            case "set_nr_level":
                level = _int_param(params["level"], "level")
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("nr", "set_nr_level")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_nr_level")
                q.put(SetNRLevel(level, receiver=rx))
                return {"level": level, "receiver": rx}
            case "set_nb_level":
                level = _int_param(params["level"], "level")
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("nb", "set_nb_level")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_nb_level")
                q.put(SetNBLevel(level, receiver=rx))
                return {"level": level, "receiver": rx}
            case "set_nb_depth":
                level = _int_param(params["level"], "level")
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("nb", "set_nb_depth")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_nb_depth")
                q.put(SetNbDepth(level, receiver=rx))
                return {"level": level, "receiver": rx}
            case "set_nb_width":
                level = _int_param(params["level"], "level")
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("nb", "set_nb_width")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_nb_width")
                q.put(SetNbWidth(level, receiver=rx))
                return {"level": level, "receiver": rx}
            case "set_auto_notch":
                on = bool(params.get("on", False))
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("notch", "set_auto_notch")
                _refuse_unsupported_receiver(
                    self._radio, rx, operation="set_auto_notch"
                )
                q.put(SetAutoNotch(on, receiver=rx))
                return {"on": on, "receiver": rx}
            case "set_manual_notch":
                on = bool(params.get("on", False))
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("notch", "set_manual_notch")
                _refuse_unsupported_receiver(
                    self._radio, rx, operation="set_manual_notch"
                )
                q.put(SetManualNotch(on, receiver=rx))
                return {"on": on, "receiver": rx}
            case "set_narrow":
                on = bool(params.get("on", False))
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("narrow", "set_narrow")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_narrow")
                q.put(SetNarrow(on, receiver=rx))
                return {"on": on, "receiver": rx}
            case "set_notch_filter":
                rx = _int_param(params.get("receiver", 0), "receiver")
                level = _notch_position_from_param(radio, params)
                self._ensure_capability("notch", "set_notch_filter")
                _refuse_unsupported_receiver(
                    self._radio, rx, operation="set_notch_filter"
                )
                q.put(SetNotchFilter(level, receiver=rx))
                return {"value": level, "receiver": rx}
            case "set_manual_notch_width":
                value = _int_param(params["value"], "value")
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("notch", "set_manual_notch_width")
                _refuse_unsupported_receiver(
                    self._radio, rx, operation="set_manual_notch_width"
                )
                q.put(SetManualNotchWidth(value, receiver=rx))
                return {"value": value, "receiver": rx}
            case "set_digisel":
                on = bool(params.get("on", False))
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("digisel", "set_digisel")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_digisel")
                q.put(SetDigiSel(on, receiver=rx))
                return {"on": on, "receiver": rx}
            case "set_digisel_shift":
                level = _int_param(params["level"], "level")
                rx = _int_param(params.get("receiver", 0), "receiver")
                # Distinct from "digisel" (0x16/0x4E toggle): DIGI-SEL Shift
                # is 0x14/0x13 (MOR-1544).
                self._ensure_capability("digisel_shift", "set_digisel_shift")
                _refuse_unsupported_receiver(
                    self._radio, rx, operation="set_digisel_shift"
                )
                q.put(SetDigiselShift(level, receiver=rx))
                return {"level": level, "receiver": rx}
            case "set_ip_plus" | "set_ipplus":
                on = bool(params.get("on", False))
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("ip_plus", "set_ip_plus")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_ip_plus")
                q.put(SetIpPlus(on, receiver=rx))
                return {"on": on, "receiver": rx}
            case "set_pbt_inner":
                level = _int_param(params["value"], "value")
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("pbt", "set_pbt_inner")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_pbt_inner")
                q.put(SetPbtInner(level, receiver=rx))
                return {"value": level, "receiver": rx}
            case "set_pbt_outer":
                level = _int_param(params["value"], "value")
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("pbt", "set_pbt_outer")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_pbt_outer")
                q.put(SetPbtOuter(level, receiver=rx))
                return {"value": level, "receiver": rx}
            case "set_agc_time_constant":
                value = _int_param(params["value"], "value")
                rx = _int_param(params.get("receiver", 0), "receiver")
                _refuse_unsupported_receiver(
                    self._radio, rx, operation="set_agc_time_constant"
                )
                q.put(SetAgcTimeConstant(value, receiver=rx))
                return {"value": value, "receiver": rx}
            case "set_agc":
                agc_mode = _int_param(params["mode"], "mode")
                rx = _int_param(params.get("receiver", 0), "receiver")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_agc")
                q.put(SetAgc(agc_mode, receiver=rx))
                return {"mode": agc_mode, "receiver": rx}
            case "set_apf":
                apf_mode = _int_param(params["mode"], "mode")
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("apf", "set_apf")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_apf")
                q.put(SetApf(apf_mode, receiver=rx))
                return {"mode": apf_mode, "receiver": rx}
            case "set_audio_peak_filter":
                on = bool(params.get("on", False))
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("apf", "set_audio_peak_filter")
                _refuse_unsupported_receiver(
                    self._radio, rx, operation="set_audio_peak_filter"
                )
                q.put(SetAudioPeakFilter(on, receiver=rx))
                return {"on": on, "receiver": rx}
            case "set_twin_peak":
                on = bool(params.get("on", False))
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("twin_peak", "set_twin_peak")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_twin_peak")
                q.put(SetTwinPeak(on, receiver=rx))
                return {"on": on, "receiver": rx}
            case _:
                return None

    # ------------------------------------------------------------------
    # Audio: AF level / squelch / monitor / mute / mic / compressor
    # ------------------------------------------------------------------

    def _enqueue_rc_audio(
        self,
        name: str,
        params: dict[str, Any],
        q: Any,
        radio: "Radio | None",
    ) -> dict[str, Any] | None:
        match name:
            case "set_mic_gain":
                level = _int_param(params["level"], "level")
                q.put(SetMicGain(level))
                return {"level": level}
            case "set_compressor_level":
                level = _int_param(params["level"], "level")
                self._ensure_capability("compressor", "set_compressor_level")
                q.put(SetCompressorLevel(level))
                return {"level": level}
            case "set_comp" | "set_compressor":
                on = bool(params.get("on", True))
                q.put(SetCompressor(on))
                return {"on": on}
            case "set_monitor":
                on = bool(params.get("on", False))
                self._ensure_capability("monitor", "set_monitor")
                q.put(SetMonitor(on))
                return {"on": on}
            case "set_monitor_gain":
                level = _int_param(params["level"], "level")
                self._ensure_capability("monitor", "set_monitor_gain")
                q.put(SetMonitorGain(level))
                return {"level": level}
            case "set_af_mute":
                on = bool(params["on"])
                rx = _int_param(params.get("receiver", 0), "receiver")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_af_mute")
                q.put(SetAfMute(on, receiver=rx))
                return {"on": on, "receiver": rx}
            case "set_acc1_mod_level":
                level = _int_param(params["level"], "level")
                q.put(SetAcc1ModLevel(level))
                return {"level": level}
            case "set_usb_mod_level":
                level = _int_param(params["level"], "level")
                q.put(SetUsbModLevel(level))
                return {"level": level}
            case "set_lan_mod_level":
                level = _int_param(params["level"], "level")
                q.put(SetLanModLevel(level))
                return {"level": level}
            case "set_data_off_mod_input":
                source = _int_param(params["source"], "source")
                q.put(SetDataOffModInput(source))
                return {"source": source}
            case "set_data1_mod_input":
                source = _int_param(params["source"], "source")
                q.put(SetData1ModInput(source))
                return {"source": source}
            case "set_data2_mod_input":
                source = _int_param(params["source"], "source")
                q.put(SetData2ModInput(source))
                return {"source": source}
            case "set_data3_mod_input":
                source = _int_param(params["source"], "source")
                q.put(SetData3ModInput(source))
                return {"source": source}
            case "set_ssb_tx_bw":
                value = _int_param(params["value"], "value")
                self._ensure_capability("ssb_tx_bw", "set_ssb_tx_bw")
                q.put(SetSsbTxBandwidth(value))
                return {"value": value}
            case _:
                return None

    # ------------------------------------------------------------------
    # Scope commands
    # ------------------------------------------------------------------

    def _enqueue_rc_scope(
        self,
        name: str,
        params: dict[str, Any],
        q: Any,
        radio: "Radio | None",
    ) -> dict[str, Any] | None:
        match name:
            case "switch_scope_receiver":
                receiver = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("scope", "switch_scope_receiver")
                _refuse_unsupported_receiver(
                    self._radio, receiver, operation="switch_scope_receiver"
                )
                q.put(SwitchScopeReceiver(receiver))
                return {"receiver": receiver}
            case "set_scope_during_tx":
                on = bool(params["on"])
                self._ensure_capability("scope", "set_scope_during_tx")
                q.put(SetScopeDuringTx(on))
                return {"on": on}
            case "set_scope_center_type":
                center_type = _int_param(params["center_type"], "center_type")
                self._ensure_capability("scope", "set_scope_center_type")
                q.put(SetScopeCenterType(center_type))
                return {"center_type": center_type}
            case "set_scope_edge":
                edge = _int_param(params["edge"], "edge")
                self._ensure_capability("scope", "set_scope_edge")
                q.put(SetScopeEdge(edge))
                return {"edge": edge}
            case "set_scope_fixed_edge":
                edge = _int_param(params["edge"], "edge")
                start_hz = _int_param(params["start_hz"], "start_hz")
                end_hz = _int_param(params["end_hz"], "end_hz")
                self._ensure_capability("scope", "set_scope_fixed_edge")
                q.put(SetScopeFixedEdge(edge, start_hz, end_hz))
                return {"edge": edge, "start_hz": start_hz, "end_hz": end_hz}
            case "set_scope_vbw":
                narrow = bool(params.get("narrow", False))
                self._ensure_capability("scope", "set_scope_vbw")
                q.put(SetScopeVbw(narrow))
                return {"narrow": narrow}
            case "set_scope_rbw":
                rbw = _int_param(params.get("rbw", 0), "rbw")
                self._ensure_capability("scope", "set_scope_rbw")
                q.put(SetScopeRbw(rbw))
                return {"rbw": rbw}
            case "set_scope_dual":
                dual = bool(params["dual"])
                self._ensure_capability("scope", "set_scope_dual")
                q.put(SetScopeDual(dual))
                return {"dual": dual}
            case "set_scope_mode":
                scope_mode = _int_param(params["mode"], "mode")
                self._ensure_capability("scope", "set_scope_mode")
                q.put(SetScopeMode(scope_mode))
                return {"mode": scope_mode}
            case "set_scope_span":
                raise CommandUnsupportedError(
                    "set_scope_span is refused; use the scope subscription view"
                )
            case "set_scope_speed":
                speed = _int_param(params["speed"], "speed")
                self._ensure_capability("scope", "set_scope_speed")
                q.put(SetScopeSpeed(speed))
                return {"speed": speed}
            case "set_scope_ref":
                ref = _int_param(params["ref"], "ref")
                self._ensure_capability("scope", "set_scope_ref")
                # MOR-3694: refuse (never clamp) a REF outside the active
                # profile's declared range. The check lives HERE because
                # the queue below acks immediately — the ValueError the
                # encoder would raise inside the poller task never reaches
                # the client. No declared range fails closed too: the UI
                # disables its REF steppers for the same fact.
                profile = getattr(self._radio, "profile", None)
                ref_min = getattr(profile, "scope_ref_min_db", None)
                ref_max = getattr(profile, "scope_ref_max_db", None)
                if ref_min is None or ref_max is None:
                    raise ValueError(
                        "set_scope_ref refused: active profile declares no "
                        "scope reference range ([scope] ref_min_db/ref_max_db)"
                    )
                if not ref_min <= ref <= ref_max:
                    raise ValueError(
                        f"scope ref must be {ref_min} to {ref_max} dB for "
                        f"this radio, got {ref}"
                    )
                q.put(SetScopeRef(ref))
                return {"ref": ref}
            case "set_scope_hold":
                on = bool(params["on"])
                self._ensure_capability("scope", "set_scope_hold")
                q.put(SetScopeHold(on))
                return {"on": on}
            case _:
                return None

    # ------------------------------------------------------------------
    # Antenna: attenuator / preamp / antenna select
    # ------------------------------------------------------------------

    def _enqueue_rc_antenna(
        self,
        name: str,
        params: dict[str, Any],
        q: Any,
        radio: "Radio | None",
    ) -> dict[str, Any] | None:
        match name:
            case "set_preamp":
                level = _int_param(params["level"], "level")
                rx = _int_param(params.get("receiver", 0), "receiver")
                self._ensure_capability("preamp", "set_preamp")
                _refuse_unsupported_receiver(self._radio, rx, operation="set_preamp")
                q.put(SetPreamp(level, receiver=rx))
                return {"level": level, "receiver": rx}
            case "set_antenna_1":
                on = bool(params.get("on", False))
                q.put(SetAntenna1(on))
                return {"on": on}
            case "set_antenna_2":
                on = bool(params.get("on", False))
                q.put(SetAntenna2(on))
                return {"on": on}
            case "set_rx_antenna_ant1":
                on = bool(params.get("on", False))
                q.put(SetRxAntennaAnt1(on))
                return {"on": on}
            case "set_rx_antenna_ant2":
                on = bool(params.get("on", False))
                q.put(SetRxAntennaAnt2(on))
                return {"on": on}
            case "set_rx_antenna":
                antenna = _int_param(params["antenna"], "antenna")
                on = bool(params.get("on", False))
                self._ensure_capability("rx_antenna", "set_rx_antenna")
                q.put(SetRxAntenna(antenna, on))
                return {"antenna": antenna, "on": on}
            case "set_civ_output_ant":
                on = bool(params["on"])
                q.put(SetCivOutputAnt(on))
                return {"on": on}
            case _:
                return None

    # ------------------------------------------------------------------
    # System: date/time / CW / VOX / dial-lock / dual-watch / scan
    # ------------------------------------------------------------------

    def _enqueue_rc_system(
        self,
        name: str,
        params: dict[str, Any],
        q: Any,
        radio: "Radio | None",
    ) -> dict[str, Any] | None:
        match name:
            case "set_system_date":
                year = _int_param(params["year"], "year")
                month = _int_param(params["month"], "month")
                day = _int_param(params["day"], "day")
                q.put(SetSystemDate(year, month, day))
                return {"year": year, "month": month, "day": day}
            case "set_system_time":
                hour = _int_param(params["hour"], "hour")
                minute = _int_param(params["minute"], "minute")
                q.put(SetSystemTime(hour, minute))
                return {"hour": hour, "minute": minute}
            case "set_cw_pitch":
                value = _int_param(params["value"], "value")
                self._ensure_capability("cw", "set_cw_pitch")
                q.put(SetCwPitch(value))
                return {"value": value}
            case "set_key_speed":
                speed = _int_param(params["speed"], "speed")
                self._ensure_capability("cw", "set_key_speed")
                q.put(SetKeySpeed(speed))
                return {"speed": speed}
            case "set_break_in":
                break_in_mode = _int_param(params["mode"], "mode")
                self._ensure_capability("break_in", "set_break_in")
                q.put(SetBreakIn(break_in_mode))
                return {"mode": break_in_mode}
            case "set_break_in_delay":
                level = _int_param(params["level"], "level")
                self._ensure_capability("break_in", "set_break_in_delay")
                q.put(SetBreakInDelay(level))
                return {"level": level}
            case "set_dash_ratio":
                value = _int_param(params["value"], "value")
                self._ensure_capability("cw", "set_dash_ratio")
                q.put(SetDashRatio(value))
                return {"value": value}
            case "set_vox":
                on = bool(params.get("on", False))
                self._ensure_capability("vox", "set_vox")
                q.put(SetVox(on))
                return {"on": on}
            case "set_vox_gain":
                level = _int_param(params["level"], "level")
                self._ensure_capability("vox", "set_vox_gain")
                q.put(SetVoxGain(level))
                return {"level": level}
            case "set_anti_vox_gain":
                level = _int_param(params["level"], "level")
                self._ensure_capability("vox", "set_anti_vox_gain")
                q.put(SetAntiVoxGain(level))
                return {"level": level}
            case "set_vox_delay":
                level = _int_param(params["level"], "level")
                self._ensure_capability("vox", "set_vox_delay")
                q.put(SetVoxDelay(level))
                return {"level": level}
            case "speak":
                mode = _int_param(params.get("mode", 0), "mode")
                self._ensure_capability("speech", "speak")
                q.put(Speak(mode))
                return {"mode": mode}
            case "set_dial_lock":
                on = bool(params.get("on", False))
                q.put(SetDialLock(on))
                return {"on": on}
            case "set_dual_watch":
                on = bool(params.get("on", False))
                self._ensure_capability("dual_rx", "set_dual_watch")
                q.put(SetDualWatch(on))
                return {"on": on}
            case "set_main_sub_tracking":
                on = bool(params.get("on", False))
                self._ensure_capability("main_sub_tracking", "set_main_sub_tracking")
                q.put(SetMainSubTracking(on))
                return {"on": on}
            case "scan_start":
                self._ensure_capability("scan", "scan_start")
                scan_type = _int_param(params.get("type", 0x01), "type")
                q.put(ScanStart(scan_type=scan_type))
                return {"type": scan_type}
            case "scan_stop":
                self._ensure_capability("scan", "scan_stop")
                q.put(ScanStop())
                return {}
            case "scan_set_df_span":
                self._ensure_capability("scan", "scan_set_df_span")
                span = _int_param(params["span"], "span")
                if span not in range(0xA1, 0xA8):
                    raise ValueError(
                        f"scan_set_df_span: span must be 0xA1-0xA7, got {span:#x}"
                    )
                q.put(ScanSetDfSpan(span=span))
                return {"span": span}
            case "scan_set_resume":
                self._ensure_capability("scan", "scan_set_resume")
                resume_mode = _int_param(params["mode"], "mode")
                if resume_mode not in range(0xD0, 0xD4):
                    raise ValueError(
                        f"scan_set_resume: mode must be 0xD0-0xD3, got {resume_mode:#x}"
                    )
                q.put(ScanSetResume(mode=resume_mode))
                return {"mode": resume_mode}
            case "set_ref_adjust":
                value = _int_param(params["value"], "value")
                q.put(SetRefAdjust(value))
                return {"value": value}
            case "set_civ_transceive":
                on = bool(params["on"])
                q.put(SetCivTransceive(on))
                return {"on": on}
            case "set_tuning_step":
                step = _int_param(params["step"], "step")
                q.put(SetTuningStep(step))
                return {"step": step}
            case "set_utc_offset":
                hours = _int_param(params["hours"], "hours")
                minutes = _int_param(params["minutes"], "minutes")
                is_negative = bool(params["is_negative"])
                q.put(SetUtcOffset(hours, minutes, is_negative))
                return {"hours": hours, "minutes": minutes, "is_negative": is_negative}
            case _:
                return None

    # ------------------------------------------------------------------
    # Memory channels / BSR
    # ------------------------------------------------------------------

    async def _queue_memory_selection(
        self, command: SetMemoryMode, q: _CommandMetadataQueue, *, confirm: bool
    ) -> None:
        if not confirm or q.source != "websocket":
            q.put(command)
            return
        from ..server import _COMMAND_BATCH_STEP_TIMEOUT  # noqa: TID251

        completion: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        q.put_ordered(command, future=completion)
        if q.recall_queued is not None:
            q.recall_queued.set()
        await asyncio.wait_for(completion, timeout=_COMMAND_BATCH_STEP_TIMEOUT)

    async def _confirm_memory_command(
        self, command: MemoryWrite | MemoryClear, q: _CommandMetadataQueue
    ) -> None:
        """MOR-6205: ok-after-drain for the window's write path.

        The Memory window reads the slot back right after the write, so
        the ok reply must mean the radio took the command — not merely
        that it was enqueued (the HTTP read bypasses the queue and would
        otherwise race the drain). A refused or unanswered write answers
        the failure instead of ok-then-silence. Non-WebSocket ingress
        keeps the enqueue reply.
        """
        if q.source != "websocket":
            q.put(command)
            return
        from ..server import _COMMAND_BATCH_STEP_TIMEOUT  # noqa: TID251

        completion: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        q.put_ordered(command, future=completion)
        if q.recall_queued is not None:
            q.recall_queued.set()
        await asyncio.wait_for(completion, timeout=_COMMAND_BATCH_STEP_TIMEOUT)

    async def _enqueue_rc_memory(
        self,
        name: str,
        params: dict[str, Any],
        q: _CommandMetadataQueue,
        radio: "Radio | None",
    ) -> dict[str, Any] | None:
        match name:
            case "set_memory_mode":
                if "source" in params:
                    if {"channel", "group", "recall"} & params.keys():
                        raise ValueError(
                            "source cannot be combined with channel, group or recall"
                        )
                    source = params["source"]
                    match source:
                        case "vfo":
                            target = TuningSource.VFO
                        case "memory":
                            target = TuningSource.MEMORY
                        case _:
                            raise ValueError("source must be 'vfo' or 'memory'")
                    if not isinstance(
                        radio, MemoryCapable
                    ) or not radio.supports_command("select_tuning_source"):
                        raise CommandUnsupportedError(
                            "this radio does not support VFO/Memory selection"
                        )
                    await self._queue_memory_selection(
                        SetMemoryMode(target), q, confirm=True
                    )
                    return {"source": source}
                if "channel" not in params:
                    raise ValueError("channel is required when source is absent")
                recall = params.get("recall", False)
                if not isinstance(recall, bool):
                    raise ValueError("recall must be a boolean")
                if not isinstance(radio, MemoryCapable):
                    if recall:
                        raise CommandUnsupportedError(
                            "this radio does not support recall"
                        )
                    raise ValueError(
                        "command set_memory_mode is not supported by this radio "
                        "(missing MemoryCapable)"
                    )
                has_group = "group" in params
                if has_group or recall:
                    for field in ("group", "channel") if has_group else ("channel",):
                        value = params[field]
                        if isinstance(value, bool) or (
                            isinstance(value, float) and not value.is_integer()
                        ):
                            raise ValueError(
                                f"{field} must be an integer, got {value!r}"
                            )
                channel = _int_param(params["channel"], "channel")
                if not has_group and not recall:
                    if not 1 <= channel <= 101:
                        raise ValueError(f"channel must be 1-101, got {channel}")
                    q.put(SetMemoryMode(channel))
                    return {"channel": channel}
                memory = getattr(getattr(radio, "profile", None), "memory", None)
                if recall and (
                    not isinstance(memory, MemoryProfile) or not memory.recall
                ):
                    raise CommandUnsupportedError(
                        "this radio's profile does not support recall"
                    )
                if not isinstance(memory, MemoryProfile):
                    raise ValueError("this radio's memory has no groups")
                if not memory.recall:
                    raise ValueError("this radio's profile does not support recall")
                group = (
                    _int_param(params["group"], "group")
                    if has_group
                    else memory.first_group
                )
                if not memory.first_group <= group <= memory.last_group:
                    raise ValueError(
                        f"group must be {memory.first_group}-{memory.last_group}, "
                        f"got {group}"
                    )
                if not memory.first_channel <= channel <= memory.last_channel:
                    raise ValueError(
                        f"channel must be {memory.first_channel}-"
                        f"{memory.last_channel}, got {channel}"
                    )
                await self._queue_memory_selection(
                    SetMemoryMode(channel, group), q, confirm=recall
                )
                return {"group": group, "channel": channel}
            case "memory_write":
                if not isinstance(radio, MemoryCapable):
                    raise ValueError(
                        "command memory_write is not supported by this radio "
                        "(missing MemoryCapable)"
                    )
                if "channel" not in params and "group" not in params:
                    # The bare ``{}`` verb: the old window and other
                    # clients send it; it stores into the selected slot.
                    await self._confirm_memory_command(MemoryWrite(), q)
                    return {}
                if "channel" not in params:
                    raise ValueError("channel is required when group is given")
                memory = getattr(getattr(radio, "profile", None), "memory", None)
                if memory is None:
                    # No [memory] section (IC-905): the channel-only slot
                    # write stays open, but a named group has no bounds to
                    # check against.
                    if "group" in params:
                        raise ValueError("this radio's memory has no groups")
                    channel = _int_param(params["channel"], "channel")
                    if not 1 <= channel <= 101:
                        raise ValueError(f"channel must be 1-101, got {channel}")
                    await self._confirm_memory_command(MemoryWrite(channel, None), q)
                    return {"channel": channel}
                group, channel = _strict_memory_address(params, memory)
                await self._confirm_memory_command(MemoryWrite(channel, group), q)
                return {"channel": channel}
            case "memory_to_vfo":
                if not isinstance(radio, MemoryCapable):
                    raise ValueError(
                        "command memory_to_vfo is not supported by this radio "
                        "(missing MemoryCapable)"
                    )
                channel = _int_param(params["channel"], "channel")
                if not 1 <= channel <= 101:
                    raise ValueError(f"channel must be 1-101, got {channel}")
                q.put(MemoryToVfo(channel))
                return {"channel": channel}
            case "memory_clear":
                if not isinstance(radio, MemoryCapable):
                    raise ValueError(
                        "command memory_clear is not supported by this radio "
                        "(missing MemoryCapable)"
                    )
                # MOR-3644: every ingress (WS, HTTP) shares this arm; the
                # profile is the only authority on the write record layout,
                # and the address it needs is validated strictly here --
                # before anything is enqueued, an accepted clear never
                # answers ok and fails later at the radio.
                admit_memory_clear(getattr(radio, "profile", None))
                memory = _verified_write_memory(radio)
                group, channel = _strict_memory_address(params, memory)
                await self._confirm_memory_command(MemoryClear(channel, group), q)
                return {"channel": channel}
            case "set_memory_contents":
                if not isinstance(radio, MemoryCapable):
                    raise ValueError(
                        "command set_memory_contents is not supported by this "
                        "radio (missing MemoryCapable)"
                    )
                # MOR-3644: same shared-arm gate as memory_clear above, and
                # the same strict, explicit address validation.
                admit_memory_write(getattr(radio, "profile", None))
                memory = _verified_write_memory(radio)
                from ...types import MemoryChannel

                mem_params = dict(params)
                mem_params.pop("session_id", None)
                mem = MemoryChannel(**mem_params)
                _strict_memory_address(
                    {"channel": mem.channel, "group": mem.group}, memory
                )
                from ...commands.memory import build_memory_contents_set

                profile = radio.profile
                if profile.command_map is None:
                    raise ValueError("memory write requires the active command map")
                # Use the wire builder's validation before enqueueing as well
                # as at execution; never admit a record it cannot encode.
                build_memory_contents_set(
                    mem,
                    memory,
                    to_addr=profile.civ_addr,
                    cmd_map=profile.command_map,
                    modes=profile.modes,
                    ctcss_tones_centihz=profile.ctcss_tones_centihz,
                    data_mode_count=profile.data_mode_count,
                )
                q.put(SetMemoryContents(mem))
                return {"channel": mem.channel}
            case "set_bsr":
                if not isinstance(radio, MemoryCapable):
                    raise ValueError(
                        "command set_bsr is not supported by this radio "
                        "(missing MemoryCapable)"
                    )
                from ...types import BandStackRegister

                bsr_params = dict(params)
                bsr_params.pop("session_id", None)
                bsr = BandStackRegister(**bsr_params)
                q.put(SetBsr(bsr))
                return {"band": bsr.band, "register": bsr.register}
            case _:
                return None

    # ------------------------------------------------------------------
    # Misc: XFC / TX freq monitor / quick split / quick dual watch
    # ------------------------------------------------------------------

    def _enqueue_rc_misc(
        self,
        name: str,
        params: dict[str, Any],
        q: Any,
        radio: "Radio | None",
    ) -> dict[str, Any] | None:
        match name:
            case "set_xfc_status":
                on = bool(params["on"])
                q.put(SetXfcStatus(on))
                return {"on": on}
            case "get_quick_split":
                q.put(QuickSplit())
                return {}
            case "set_quick_split":
                on = bool(params["on"])
                q.put(SetQuickSplit(on))
                return {"on": on}
            case "get_quick_dual_watch":
                q.put(QuickDualWatch())
                return {}
            case "set_quick_dual_watch":
                on = bool(params["on"])
                q.put(SetQuickDualWatch(on))
                return {"on": on}
            case "quick_dualwatch":
                self._ensure_capability("dual_rx", "quick_dualwatch")
                q.put(QuickDwTrigger())
                return {}
            case "quick_split":
                self._ensure_capability("dual_rx", "quick_split")
                q.put(QuickSplitTrigger())
                return {}
            case _:
                return None

    @property
    def subscribed_streams(self) -> frozenset[str]:
        """Current subscribed stream names."""
        return frozenset(self._subscribed_streams)
