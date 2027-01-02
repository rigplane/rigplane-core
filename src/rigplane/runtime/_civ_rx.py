"""CI-V receive pump and event dispatch for IcomRadio."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from dataclasses import replace as _replace_dataclass
from .managed_tx_composition import release_managed_tx_before_retirement
from .managed_tx_effect_lane import holds_after_write, note_written
from typing import TYPE_CHECKING, Any, cast
from typing import Literal

from rigplane.core.acquisition_scheduler import (
    AcquisitionPriority,
    AcquisitionScheduler,
    MeterObservationCoalescer,
    derive_active_receiver_value,
    derive_tx_active,
)
from rigplane.core.capabilities import CAP_AGC, CAP_NB, CAP_NR
from rigplane.core.civ import (
    CivEvent,
    CivEventType,
    CivRequestKey,
    FieldReplyLedger,
    OwedReplyEntry,
    PttReplyLedger,
    is_directed_ptt_reply,
    iter_civ_frames,
    read_identity_from_frame,
    request_key_from_frame,
)
from rigplane.commands.commander import IcomCommander, Priority
from rigplane.commands._memory_layout import memory_address_len
from rigplane.commands.scope import SCOPE_SELECTOR_MAIN, SCOPE_SELECTOR_SUB
from rigplane.commands import (
    CONTROLLER_ADDR,
    build_civ_frame,
    parse_bool_response,
    parse_powerstat,
    parse_system_date_response,
    parse_civ_frame,
    parse_frequency_response,
    parse_freq_offset_response,
    parse_level_response,
    parse_repeater_shift_response,
    parse_rit_frequency_response,
    parse_tone_freq_response,
    parse_tsql_freq_response,
    parse_scope_center_type_response,
    parse_scope_during_tx_response,
    parse_scope_edge_response,
    parse_scope_enabled_response,
    parse_scope_data_output_enabled_response,
    parse_scope_fixed_edge_response,
    parse_scope_hold_response,
    parse_scope_main_sub_response,
    parse_scope_mode_response,
    parse_scope_rbw_response,
    parse_scope_ref_response,
    parse_scope_single_dual_response,
    parse_scope_span_response,
    parse_scope_speed_response,
    parse_scope_vbw_response,
)
from rigplane.commands.scope import _span_index_for_hz
from rigplane.commands._frame import decode_wire_tuple, unwrap_receiver_prefix
from rigplane.commands.cw import stop_cw
from rigplane.core.exceptions import (
    CommandError,
    CommandRejectedError,
    ConnectionError,
    StaleBeforeWireError,
    TimeoutError,
)
from rigplane.core.command_service import (
    _WRITE_CONFIRMATION_MAX_AGE,
    expected_observations_for_command,
    observable_field_path,
    power_scale_for_radio,
)
from rigplane.core.radio_owned_modes import (
    ModeWriteCorrelation,
    mode_write_correlation,
)
from rigplane.core.radio_protocol import (
    PhysicalWriteDispatch,
    PhysicalWriteReadbackResult,
    PhysicalWriteReadbackStatus,
)
from rigplane.core.transport import IcomTransport
from rigplane.core.radio_transport import control_transport_of
from rigplane.core.serial_health import SerialLinkHealth, SerialResponse
from rigplane.core.tx_safety import ProviderPttObservation, RadioTx
from rigplane.core.tx_target import (
    KnownTxTarget,
    TxReceiver,
    TxTargetUnknownReason,
    UnknownTxTarget,
)
from rigplane.core.tx_observation import (
    OBSERVED_PTT_PATH,
    ObservedPtt,
    normalize_observed_ptt,
)
from rigplane.core.state_pipeline_contracts import (
    RECEIVER_ID_ALIASES,
    ChangeSet,
    FieldChange,
    FieldPath,
    Observation,
    ObservationSource,
    SourceMetadata,
)
from rigplane.core.state_diagnostics import StateDiagnosticsRecorder, UNKNOWN_STATUS
from rigplane.core.state_store import FreshnessState
from rigplane.profiles import RadioProfile
from rigplane.profiles.control_domain import decode_legacy_control
from rigplane.scope import ScopeFrame
from rigplane.core.types import (
    CivFrame,
    Mode,
    bcd_decode,
    ctcss_booleans_for_tone_squelch_type,
)
from rigplane.runtime.scope_session import ScopeSession, ScopeSetting
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.runtime._dual_rx_runtime import _relative_vfo_routing_available
from rigplane.runtime.callable_support import (
    _absolute_vfo_frequency_readback,
    _vfo_readback_for_transport,
    main_has_own_read,
)
from rigplane.runtime.commanded_memory import (
    _TRANSCEIVE_COMMANDS,
    CommandedMemoryWatch,
)
from rigplane.runtime.selected_read_fallback import SelectedReadFallback
from rigplane.runtime import radio_reconnect
from rigplane.runtime._state_queries import (
    acquisition_profile_for_transport,
    acquisition_query_resolver_for_profile,
    read_identity_for_query,
    tx_target_max_age,
)
from rigplane.runtime.meter_cal import interpolate_meter
from rigplane.runtime.tx_interlock import (
    classify_raw_civ_frame_tx_family,
    is_exact_raw_dekey_frame,
)

if TYPE_CHECKING:
    from ._runtime_protocols import CivRuntimeHost
    from rigplane.radio_state import RadioState

logger = logging.getLogger(__name__)

_ReadReceipt = asyncio.Future[tuple[asyncio.Future[CivFrame], asyncio.Future[CivFrame]]]


def _response_key(
    frame: CivFrame, memory_address_len: int | None = None
) -> CivRequestKey:
    # Concurrent menu reads must match the echoed control number. The
    # command/subcommand alone would let a different menu reply settle one.
    if frame.command == 0x1A and frame.sub == 0x05 and len(frame.data) == 2:
        return read_identity_from_frame(frame)
    return request_key_from_frame(frame, memory_address_len=memory_address_len)


CIV_HEADER_SIZE = 0x15
# Icom CI-V frequency payloads (cmd 0x00 unsolicited / 0x03 GET response) are
# always exactly 5 BCD bytes. Truncated/partial frames (e.g. from a flaky USB
# serial line such as the Xiegu X6200 CH342 bridge — MOR-237) must be skipped
# before reaching the 5-byte BCD decoder, otherwise every malformed frame
# raised a caught ValueError and spammed the debug log on each poll cycle.
_FREQ_BCD_LEN = 5
_SCOPE_BACKLOG_SHED_THRESHOLD = 256
_SCOPE_BACKLOG_KEEP_LATEST = 64
_RAW_RECEIVED_FRAME_BYTES_LIMIT = 256
_POWER_ON_PATH = FieldPath.global_("tx_state", "power_on")

#: Fallback freshness TTLs for CI-V observations, keyed ``(scope, family,
#: name)`` — rig-blind, and read by ``_observation_max_age`` only for a path
#: the loaded profile neither declares a ``field_policies`` entry for nor
#: polls (MOR-2574 step 2: a pollable path resolves to its class policy).
_OBSERVATION_MAX_AGE_SECONDS: dict[tuple[str, str, str], float] = {
    ("receiver", "freq_mode", "freq_hz"): 5.0,
    ("receiver", "freq_mode", "mode"): 5.0,
    ("receiver", "vfo", "active_slot"): 5.0,
    # MOR-334 (s_meter stuck-low, 3rd attempt): streaming meters arrive ~1/s on a
    # live IC-7610 (with occasional multi-second gaps). A 0.6s TTL is SHORTER than
    # the real inter-arrival interval, so the field decayed to ``stale`` between
    # every arrival even when the radio was streaming healthily — and a stale/
    # missing meter floors to S0 on the LCD layout. Use a TTL that exceeds the
    # real cadence so a streaming meter stays FRESH between samples; it still
    # expires promptly (2s) once the radio genuinely stops streaming.
    ("receiver", "meters", "s_meter"): 2.0,
    ("receiver", "operator_toggles", "nb"): 10.0,
    ("receiver", "operator_toggles", "nr"): 10.0,
    ("receiver", "operator_controls", "af_level"): 10.0,
    ("receiver", "operator_controls", "rf_gain"): 10.0,
    ("receiver", "operator_controls", "pbt_inner"): 10.0,
    ("receiver", "operator_controls", "pbt_outer"): 10.0,
    # MOR-2234 follow-up: declaring these observable in ``rigs/ic7300.toml``
    # left them with no entry here, so ``_observation`` gave them
    # ``max_age=None`` and ``state_store.py: StateStore.mark_stale_due``
    # never aged them. IC-7300 and IC-705 no longer reach these two rows —
    # each declares a field policy for both — but ``rigs/ic9700.toml`` binds
    # ``get_tone_freq``/``get_tsql_freq`` with no field policy for either.
    # Pinned by ``test_tone_and_tsql_freq_observations_fall_back_to_the_table``.
    ("receiver", "operator_controls", "tone_freq"): 25.0,
    ("receiver", "operator_controls", "tsql_freq"): 25.0,
    ("global", "slow_state", "active"): 5.0,
    ("global", "tx_state", "ptt"): 1.0,
    ("global", "tx_state", "rit_on"): 10.0,
    ("global", "tx_state", "rit_tx"): 10.0,
    ("global", "tx_state", "power_on"): 30.0,
    ("global", "operator_controls", "rit_freq"): 10.0,
    ("global", "operator_controls", "power_level"): 30.0,
    # See the s_meter note above: streaming TX/PA meters share the same ~1/s live
    # cadence, so they get the same 2s freshness TTL to avoid chronic staleness.
    ("global", "meters", "alc"): 2.0,
    ("global", "meters", "power"): 2.0,
    ("global", "meters", "swr"): 2.0,
    ("global", "meters", "comp"): 2.0,
    ("global", "meters", "vd"): 2.0,
    ("global", "meters", "id"): 2.0,
}

_CIV_STATE_FIELD_FAMILIES = {
    0x00: "freq_mode",
    0x01: "freq_mode",
    0x03: "freq_mode",
    0x04: "freq_mode",
    0x07: "vfo",
    0x0E: "slow_state",
    0x0F: "operator_toggles",
    0x10: "operator_controls",
    0x11: "operator_controls",
    0x12: "operator_controls",
    0x14: "operator_controls",
    0x15: "meters",
    0x16: "operator_toggles",
    0x1A: "operator_controls",
    0x1B: "operator_controls",
    0x1C: "tx_state",
    0x1E: "slow_state",
    0x21: "operator_controls",
    0x25: "freq_mode",
    0x26: "freq_mode",
    0x27: "scope_controls",
}

__all__ = [
    "CivRuntime",
    "CIV_HEADER_SIZE",
    "RawCivExpectation",
    "RawCivTransactionResult",
    "RawCivTransactionStatus",
]

RawCivExpectation = Literal["none", "ack", "data"]
RawCivTransactionStatus = Literal["sent", "ack", "nak", "response"]


@dataclass(frozen=True, slots=True)
class RawCivTransactionResult:
    """Deterministic result for one response-capable raw CI-V transaction."""

    status: RawCivTransactionStatus
    frame: CivFrame | None = None
    frame_bytes: bytes | None = None


@dataclass(slots=True)
class _CivDataTransaction:
    """Exact tracker state owned by one data-returning CI-V request.

    ``nak`` is ``None`` when the request was registered with
    ``nak_terminal=False``: it then owns no ACK/NAK waiter at all, and any
    refusal routed while it is open falls through to the tracker's orphan
    backlog instead of settling it.
    """

    response: asyncio.Future[CivFrame]
    nak: asyncio.Future[CivFrame] | None
    owner: object | None = None
    frame: CivFrame | None = None

    @property
    def futures(self) -> tuple[asyncio.Future[CivFrame], ...]:
        if self.nak is None:
            return (self.response,)
        return (self.response, self.nak)


@dataclass(frozen=True, slots=True)
class _ManagedTxPortToken:
    provider_generation: int
    binding_epoch: int
    civ_source_generation: int
    transport: Any


@dataclass(frozen=True, slots=True)
class _AuthoritativePttRead:
    observer: Callable[[ProviderPttObservation], None]
    token: _ManagedTxPortToken
    managed: bool


_CMD14_RECEIVER_LEVEL_FIELDS = {
    0x01: "af_level",
    0x02: "rf_gain",
    0x03: "squelch",
    0x05: "apf_type_level",
    0x06: "nr_level",
    0x07: "pbt_inner",
    0x08: "pbt_outer",
    0x0D: "notch_filter",  # per-receiver (MOR-1548; was misfiled as global)
    0x12: "nb_level",
    0x13: "digisel_shift",
}

_CMD14_GLOBAL_LEVEL_FIELDS = {
    0x0B: "mic_gain",
    0x0E: "compressor_level",
    0x0F: "break_in_delay",
    0x14: "drive_gain",
    0x15: "monitor_gain",
    0x16: "vox_gain",
    0x17: "anti_vox_gain",
}

_CMD16_RECEIVER_BOOL_FIELDS = {
    0x22: "nb",
    0x40: "nr",
    0x41: "auto_notch",
    0x42: "repeater_tone",
    0x43: "repeater_tsql",
    0x48: "manual_notch",
    0x4E: "digisel",
    0x4F: "twin_peak_filter",
    0x65: "ipplus",
}

_CMD16_RECEIVER_VALUE_FIELDS = {
    0x12: ("agc", 1),
    0x32: ("audio_peak_filter", 1),
    0x56: ("filter_shape", 1),
}

_CMD16_GLOBAL_BOOL_FIELDS = {
    0x44: "compressor_on",
    0x45: "monitor_on",
    0x46: "vox_on",
    0x50: "dial_lock",
    0x5E: "main_sub_tracking",
}

_CMD16_GLOBAL_VALUE_FIELDS = {
    0x47: ("break_in", 1),
    0x58: ("ssb_tx_bandwidth", 1),
}

# 0x16 toggle sub-commands whose RadioState mirror write was migrated to the
# StateStore observation pipeline (MOR-437). These still fire legacy
# ``_notify_change`` web/poller events, but the redundant ``setattr`` mirror is
# skipped because ``_observations_from_frame`` is the source of truth.
_CMD16_OBSERVATION_BACKED_SUBS = frozenset(
    {
        0x41,  # auto_notch
        0x42,  # repeater_tone (MOR-451)
        0x43,  # repeater_tsql (MOR-451)
        0x48,  # manual_notch
        0x4F,  # twin_peak_filter (MOR-452)
        0x44,  # compressor_on
        0x45,  # monitor_on
        0x46,  # vox_on
    }
)

# Sub-command to state-change event name for unsolicited 0x16 updates (web/poller).
_CMD16_NOTIFY_EVENTS = {
    0x12: "agc_changed",
    0x32: "audio_peak_filter_changed",
    0x56: "filter_shape_changed",
    0x41: "auto_notch_changed",
    0x42: "repeater_tone_changed",
    0x43: "repeater_tsql_changed",
    0x48: "manual_notch_changed",
    0x4F: "twin_peak_filter_changed",
    0x44: "compressor_changed",
    0x45: "monitor_changed",
    0x46: "vox_changed",
    0x50: "dial_lock_changed",
    0x47: "break_in_changed",
    0x58: "ssb_tx_bandwidth_changed",
    0x4E: "digisel_changed",
    0x65: "ipplus_changed",
}

_OBSERVABLE_CMD14_FIELDS = {
    0x01: ("receiver", "operator_controls", "af_level"),
    0x02: ("receiver", "operator_controls", "rf_gain"),
    0x03: ("receiver", "operator_controls", "squelch"),
    0x05: ("receiver", "operator_controls", "apf_type_level"),
    0x06: ("receiver", "operator_controls", "nr_level"),
    0x07: ("receiver", "operator_controls", "pbt_inner"),
    0x08: ("receiver", "operator_controls", "pbt_outer"),
    0x0A: ("global", "operator_controls", "power_level"),
    0x0B: ("global", "operator_controls", "mic_gain"),
    # notch_filter (MOR-1548, receiver-scoped): the ic7610.toml cmd29 route
    # for 0x14 0x0D is per-receiver by design (dual-RX notch independence —
    # see the route comment there), so this must mirror the classification
    # of the other per-receiver 0x14 subs (rf_gain 0x02, af_level 0x01,
    # squelch 0x03) rather than the plain global level fields below. It was
    # originally filed as global by MOR-1492; a verifier finding on PR #2461
    # caught that a SUB readback mirrored into and clobbered MAIN's fact.
    0x0D: ("receiver", "operator_controls", "notch_filter"),
    # break_in_delay (MOR-1493): documented BCD-pair 0x14 level, same decode
    # as the other global level fields below; the legacy ``_handle_14``
    # mirror write is suppressed for this sub via
    # ``_CMD14_OBSERVATION_BACKED_SUBS``.
    0x0E: ("global", "operator_controls", "compressor_level"),
    0x0F: ("global", "operator_controls", "break_in_delay"),
    0x12: ("receiver", "operator_controls", "nb_level"),
    0x15: ("global", "operator_controls", "monitor_gain"),
    0x16: ("global", "operator_controls", "vox_gain"),
    0x17: ("global", "operator_controls", "anti_vox_gain"),
}
_NORMALIZED_CMD14_OBSERVATION_SUBS = frozenset({0x01, 0x02, 0x03, 0x0A})

# 0x14 cw_pitch (sub 0x09) is observation-backed too; its raw level → Hz
# mapping is declared in the profile's ``[controls.cw_pitch]`` rational
# domain, so it is decoded via ``decode_legacy_control`` rather than the
# plain BCD ``_decode_level`` used for the other 0x14 levels (MOR-437).
_OBSERVABLE_CMD14_CW_PITCH_SUB = 0x09
_CMD14_CW_PITCH_FIELD = ("global", "operator_controls", "cw_pitch")

# 0x14 key_speed (sub 0x0C) is observation-backed too; its raw level → WPM
# mapping is declared in the profile's ``[controls.key_speed]`` rational
# domain, so it is decoded via ``decode_legacy_control`` rather than the
# plain BCD ``_decode_level`` used for the other 0x14 levels (MOR-493).
_OBSERVABLE_CMD14_KEY_SPEED_SUB = 0x0C
_CMD14_KEY_SPEED_FIELD = ("global", "operator_controls", "key_speed")

# 0x14 level sub-commands whose RadioState mirror write was migrated to the
# StateStore observation pipeline (MOR-437). ``_handle_14`` skips the redundant
# ``setattr`` mirror for these; ``_observations_from_frame`` is the source of
# truth and reuses the identical decode.
_CMD14_OBSERVATION_BACKED_SUBS = frozenset(
    {
        0x02,  # rf_gain (receiver)
        0x03,  # squelch (receiver)
        0x05,  # apf_type_level (receiver, interim 0-255 scale — MOR-452)
        0x06,  # nr_level (receiver)
        0x12,  # nb_level (receiver)
        0x0B,  # mic_gain (global)
        0x0D,  # notch_filter (receiver — MOR-1548; was global under MOR-1492)
        0x0E,  # compressor_level (global)
        0x0F,  # break_in_delay (global — MOR-1493)
        0x15,  # monitor_gain (global)
        0x09,  # cw_pitch (global)
        0x0C,  # key_speed (global, raw level → WPM — MOR-493)
        0x16,  # vox_gain (global, interim device scale — MOR-459)
        0x17,  # anti_vox_gain (global, interim device scale — MOR-459)
    }
)

# 0x16 value sub-commands whose RadioState mirror write was migrated to the
# StateStore observation pipeline (MOR-437). ``_handle_16`` skips the redundant
# ``setattr`` mirror for these (while still firing the legacy notify event);
# ``_observations_from_frame`` is the source of truth.
_CMD16_OBSERVATION_BACKED_VALUE_SUBS = frozenset(
    {
        0x02,  # preamp (receiver, raw byte)
        0x12,  # agc (receiver, BCD nibble)
        0x32,  # audio_peak_filter (receiver, BCD nibble — MOR-452)
        0x56,  # filter_shape (receiver, BCD nibble — MOR-1491)
        0x47,  # break_in (global, BCD nibble — MOR-1493)
    }
)

# 0x1B tone/TSQL-freq sub-commands whose RadioState mirror write was migrated to
# the StateStore observation pipeline (MOR-451). ``_handle_1b`` skips the
# redundant ``setattr`` mirror for these; ``_observations_from_frame`` is the
# source of truth and reuses the identical ``_decode_tone_freq`` decode.
_CMD1B_OBSERVATION_BACKED_SUBS = frozenset(
    {
        0x00,  # tone_freq (receiver)
        0x01,  # tsql_freq (receiver)
    }
)

# 0x1B sub-command → receiver FieldPath spec for tone/TSQL freq observations.
_OBSERVABLE_CMD1B_FIELDS = {
    0x00: ("receiver", "operator_controls", "tone_freq"),
    0x01: ("receiver", "operator_controls", "tsql_freq"),
}

_OBSERVABLE_CMD15_FIELDS = {
    0x02: ("receiver", "meters", "s_meter"),
    0x11: ("global", "meters", "power"),
    0x12: ("global", "meters", "swr"),
    0x13: ("global", "meters", "alc"),
    # PA-telemetry meters promoted to neutral observations (MOR-460). ``comp``
    # is the cross-vendor case (also Yaesu FTX-1 RM3); ``vd``/``id`` are Icom
    # CI-V ingress (``vd`` shared by Xiegu X6200 via the same backend). The
    # legacy ``RadioState`` mirror writes in ``_handle_15`` are removed.
    0x14: ("global", "meters", "comp"),
    0x15: ("global", "meters", "vd"),
    0x16: ("global", "meters", "id"),
}
_CMD15_METER_CALIBRATION_KEYS = {
    ("receiver", "meters", "s_meter"): "s_meter",
    ("global", "meters", "power"): "power",
    ("global", "meters", "swr"): "swr",
    ("global", "meters", "alc"): "alc",
    ("global", "meters", "comp"): "comp",
    ("global", "meters", "vd"): "vd",
    ("global", "meters", "id"): "id",
}

# Squelch-open / DCD (RX-busy) status. Unlike the 2-byte BCD meter levels above,
# this is a single-byte bool reported under cmd 0x15 sub 0x01 and sub 0x05; both
# subs feed the same neutral ``dcd`` receiver toggle (MOR-466). Handled by a
# dedicated bool branch in ``_observations_from_frame`` (the level branch is
# gated on ``len(frame.data) >= 2`` and never matches a single byte).
_OBSERVABLE_CMD15_SQL_OPEN_SUBS = frozenset({0x01, 0x05})
_CMD15_DCD_FIELD = ("receiver", "operator_toggles", "dcd")

_OBSERVABLE_CMD16_FIELDS = {
    0x22: ("receiver", "operator_toggles", "nb"),
    0x40: ("receiver", "operator_toggles", "nr"),
    0x41: ("receiver", "operator_toggles", "auto_notch"),
    0x42: ("receiver", "operator_toggles", "repeater_tone"),
    0x43: ("receiver", "operator_toggles", "repeater_tsql"),
    0x48: ("receiver", "operator_toggles", "manual_notch"),
    0x4E: ("receiver", "operator_toggles", "digisel"),
    0x4F: ("receiver", "operator_toggles", "twin_peak_filter"),
    0x65: ("receiver", "operator_toggles", "ipplus"),
    0x44: ("global", "tx_state", "compressor_on"),
    0x45: ("global", "tx_state", "monitor_on"),
    0x46: ("global", "tx_state", "vox_on"),
}

# 0x16 0x5D, the exclusive tone squelch selector (MOR-2573). What each code
# means is the profile's [tone_squelch_types] table (MOR-2131); the decoder
# publishes that type and derives the two CTCSS booleans from it, None on both
# for a type they cannot express (core/types.py:
# ctcss_booleans_for_tone_squelch_type).
_TONE_SQUELCH_TYPE_SUB = 0x5D

# 0x16 value sub-commands → (FieldPath spec, decode mode). ``raw`` keeps the
# data byte verbatim (preamp), ``bcd_nibble`` decodes the BCD-nibble pair the
# legacy mirror used for agc. Both reuse the exact decode of ``_handle_16``.
_OBSERVABLE_CMD16_VALUE_FIELDS = {
    0x02: (("receiver", "operator_controls", "preamp"), "raw"),
    0x12: (("receiver", "operator_controls", "agc"), "bcd_nibble"),
    0x32: (("receiver", "operator_controls", "audio_peak_filter"), "bcd_nibble"),
    # filter_shape (MOR-1491) / manual_notch_width (MOR-1492): same
    # BCD-nibble decode as agc/audio_peak_filter above
    # (``radio.get_manual_notch_width`` already reads this exact shape via
    # ``_get_bcd_level(..., bcd_bytes=1)``).
    0x56: (("receiver", "operator_controls", "filter_shape"), "bcd_nibble"),
    0x57: (("receiver", "operator_controls", "manual_notch_width"), "bcd_nibble"),
    # break_in (MOR-1493, global): same BCD-nibble decode, 3-valued
    # (OFF/SEMI/FULL) rather than a plain toggle.
    0x47: (("global", "operator_controls", "break_in"), "bcd_nibble"),
}


def _decode_bcd_nibble(value: int) -> int:
    """Decode a single packed BCD byte with the shared strict decoder."""
    from rigplane.commands import _bcd_decode_value

    return _bcd_decode_value(bytes([value]))


def _frame_native_id(frame: CivFrame) -> str:
    if frame.sub is None:
        return f"civ:{frame.command:02x}"
    return f"civ:{frame.command:02x}:{frame.sub:02x}"


def _field_paths_match(expected: FieldPath, observed: FieldPath) -> bool:
    if expected == observed:
        return True
    if (
        expected.scope != observed.scope
        or expected.family != observed.family
        or expected.name != observed.name
        or expected.slot != observed.slot
    ):
        return False
    if expected.receiver_id is None or observed.receiver_id is None:
        return bool(expected.receiver_id == observed.receiver_id)
    return bool(RECEIVER_ID_ALIASES.get(expected.receiver_id) == observed.receiver_id)


def _profile_path_for_observation(profile: Any, path: FieldPath) -> FieldPath:
    if path.receiver_id is None:
        return path
    candidates = [path]
    alias = RECEIVER_ID_ALIASES.get(path.receiver_id)
    if alias is not None:
        candidates.append(_replace_dataclass(path, receiver_id=alias))
    for candidate in candidates:
        capability = profile.capability_for(candidate)
        if capability.availability.value != "unknown":
            return candidate
    return path


def _observation_max_age(
    profile: Any, path: FieldPath, *, observed_active: str | None = None
) -> float | None:
    """Freshness TTL to stamp on one CI-V observation of ``path``.

    One source for the TTL: ``RadioAcquisitionProfile.policy_for``. The
    rig's own ``[state_acquisition.field_policies]`` entry wins where the
    profile declares one — including ``freshness_ttl_seconds = "never"``,
    which loads as ``None`` and leaves ``state_store.py:
    StateStore.mark_stale_due`` unable to age the field at all. A path
    with no entry of its own but a pollable capability resolves to its
    acquisition class policy (MOR-2574 step 2), so the stamped TTL always
    covers the cadence the class polls at; when the profile demotes the
    non-selected receiver (MOR-2599) and ``observed_active`` carries the
    observed value, the demoted path stamps its DEMOTED class's TTL —
    the same value the demoted poll itself carries — so it never ages to
    stale between demoted polls (PR #3643 finding 2). A path the profile
    does not poll at all keeps the rig-blind
    :data:`_OBSERVATION_MAX_AGE_SECONDS` entry where one exists; with
    neither a declaration, a pollable capability, nor a table entry, the
    stamp is the profile's ``default_policy`` TTL
    (MOR-1815 residual: ``policy_for`` already answers that default for
    such a path).
    """

    acquisition = getattr(profile, "state_acquisition", None)
    if acquisition is not None:
        profile_path = _profile_path_for_observation(acquisition, path)
        if profile_path in acquisition.field_policies or (
            acquisition.capability_for(profile_path).can_poll
        ):
            ttl: float | None = acquisition.policy_for(
                profile_path, observed_active=observed_active
            ).freshness_ttl_seconds
            return ttl
        table_ttl = _OBSERVATION_MAX_AGE_SECONDS.get(
            (path.scope.value, path.family.value, path.name)
        )
        if table_ttl is not None:
            return table_ttl
        return acquisition.policy_for(profile_path).freshness_ttl_seconds
    return _OBSERVATION_MAX_AGE_SECONDS.get(
        (path.scope.value, path.family.value, path.name)
    )


def _changeset_for_request_paths(
    changeset: ChangeSet,
    *,
    observed_path: FieldPath,
    request_paths: tuple[FieldPath, ...],
) -> ChangeSet:
    if (
        not changeset.changes
        and not changeset.observed_paths
        and not changeset.freshness_paths
    ):
        return changeset
    remapped_observed_paths = tuple(
        _request_path_for_observed_path(
            path,
            observed_path=observed_path,
            request_paths=request_paths,
        )
        or path
        for path in changeset.observed_paths
    )
    remapped_freshness_paths = tuple(
        _request_path_for_observed_path(
            path,
            observed_path=observed_path,
            request_paths=request_paths,
        )
        or path
        for path in changeset.freshness_paths
    )
    remapped: list[FieldChange] = []
    for change in changeset.changes:
        replacement = _request_path_for_observed_path(
            change.path,
            observed_path=observed_path,
            request_paths=request_paths,
        )
        remapped.append(
            change
            if replacement is None
            else _replace_dataclass(change, path=replacement)
        )
    return _replace_dataclass(
        changeset,
        changes=tuple(remapped),
        observed_paths=remapped_observed_paths,
        freshness_paths=remapped_freshness_paths,
    )


def _request_path_for_observed_path(
    path: FieldPath,
    *,
    observed_path: FieldPath,
    request_paths: tuple[FieldPath, ...],
) -> FieldPath | None:
    if not _field_paths_match(path, observed_path):
        return None
    for request_path in request_paths:
        if _field_paths_match(request_path, path):
            return request_path
    return None


_CMD1A_CTL_MEM_LEVEL_FIELDS = {
    b"\x00\x70": ("ref_adjust", 2),
    b"\x02\x28": ("dash_ratio", 1),
    b"\x02\x90": ("nb_depth", 1),
    b"\x02\x91": ("nb_width", 2),
    b"\x02\x92": ("vox_delay", 1),
}

# The ctl-mem prefix in ``_CMD1A_CTL_MEM_LEVEL_FIELDS`` whose RadioState
# mirror write was migrated to the StateStore observation pipeline (MOR-459);
# ``_handle_1a`` skips the redundant ``setattr`` mirror for it.
_CTL_MEM_VOX_DELAY_PREFIX = b"\x02\x92"

# 0x1A/0x05 menu replies observed into state (MOR-2975). The control number
# is profile data: the reply resolves through the profile's reverse index to
# the getter it answers (``CivRuntime._ctl_mem_getter``), and the getter names
# the field and its BCD width here.
_CTL_MEM_OBSERVED_GETTERS: dict[str, tuple[FieldPath, int]] = {
    "get_vox_delay": (FieldPath.global_("operator_controls", "vox_delay"), 1),
}

# CI-V data watchdog (wfview icomudpcivdata::watchdog)
# If no CI-V data for this long, send open_close to restart the stream.
_CIV_DATA_WATCHDOG_TIMEOUT = 2.0  # seconds (wfview: 2000ms)
_CIV_DATA_WATCHDOG_RETRY = 0.1  # retry interval (wfview: 100ms via startCivDataTimer)
# Patient OpenClose before handing a live-but-unanswered port to lifecycle
# recovery. A port that has gone completely silent gives up much sooner.
_OPENCLOSE_DEADLINE = 60.0
_SILENT_OPENCLOSE_DEADLINE = 5.0


class _PttNotQuiescent(CommandError):
    pass


@dataclass(slots=True)
class _PttReadContext:
    is_current: Callable[[], bool] | None
    entry: OwedReplyEntry | None = None

    def __call__(self) -> bool:
        return self.is_current is None or self.is_current()


#: How long after a write its field may still read the old value (MOR-7239).
_WRITE_SETTLE_S = 0.5
#: Added to a timer so that it finds the awaited instant passed.
_WRITE_TIMER_SLACK_S = 0.01
#: The writes whose outcome a later reading proves, by capability tag. Write
#: and read share their CI-V command, so the tag also names the getter.
_OUTCOME_COMMANDS = {"set_nb": CAP_NB, "set_nr": CAP_NR, "set_agc": CAP_AGC}

#: Writes that may bring another stored NB, NR or AGC value with them, as
#: (CI-V command, sub-command). Icom keeps AGC per mode, and NB and NR may
#: differ per VFO, band or memory channel.
_CONTEXT_COMMANDS: frozenset[tuple[int, int | None]] = frozenset(
    (
        # Frequency, mode, VFO or receiver select and exchange.
        *((command, None) for command in (0x05, 0x06, 0x07, 0x25, 0x26)),
        # Memory select, write, recall and clear; scan.
        *((command, None) for command in (0x08, 0x09, 0x0A, 0x0B, 0x0E)),
        # Filter shape, dual watch, main/sub tracking.
        *((0x16, sub) for sub in (0x56, 0x59, 0x5E)),
        # Memory contents, band stack, filter width, data mode.
        *((0x1A, sub) for sub in (0x00, 0x01, 0x03, 0x06)),
    )
)
#: Directed replies that show the same context, and the fields they carry.
_CONTEXT_REPLIES = frozenset(
    ((0x03, None), (0x04, None), (0x07, None), (0x1A, 0x06), (0x25, None), (0x26, None))
)
_CONTEXT_FIELDS = ("freq_hz", "mode", "data_mode", "active", "dual_watch")

#: CI-V command, sub-command, receiver.
_FieldKey = tuple[int, int | None, int]
#: (CI-V command, sub-command) -> command, readable path per receiver, values.
_OutcomeFields = dict[
    tuple[int, int | None], tuple[str, dict[int, FieldPath], tuple[int, ...]]
]


@dataclass(slots=True)
class _WriteWatch:
    """One command's write, until a reading proves what the radio did."""

    key: _FieldKey
    correlation: ModeWriteCorrelation
    path: FieldPath
    expected: Any
    #: The read was refused before; that refusal answers nothing here.
    refused: bool
    #: When the transport had written it; never while it is still writing.
    written_at: float = float("inf")
    #: A question went out while nothing sent before it was owed, so every
    #: later reply of the field answers a question sent after the write.
    clean: bool = False
    #: The same for a question sent once the radio had time to settle.
    settled: bool = False
    #: The field may have changed for another reason than this write.
    disturbed: bool = False
    replied: bool = False
    observed: Any = None
    verdict: PhysicalWriteReadbackStatus | None = None
    first_asked_at: float | None = None
    asked_at: float = 0.0
    retry_at: float = 0.0
    timer: asyncio.TimerHandle | None = None


@dataclass(slots=True)
class _Sending:
    """What one outgoing frame opened before it went to the transport."""

    owed: list[tuple[_FieldKey, OwedReplyEntry]] = field(default_factory=list)
    watch: _WriteWatch | None = None


@contextmanager
def _outcome_errors_logged() -> Iterator[None]:
    """Keep a failing outcome observer away from the frame it observes."""
    try:
        yield
    except Exception:
        logger.warning("write outcome: observer failed", exc_info=True)


class WriteOutcomes:
    """Proves by readback what NB, NR and AGC writes did (MOR-7239).

    It sees every frame this process sends and every reply, and it never
    waits: the scheduler sends the reads, timers and replies move it on.
    """

    def __init__(self, runtime: "CivRuntime") -> None:
        self._runtime = runtime
        self._host = runtime._host
        self._profile: object | None = None
        self._fields: _OutcomeFields = {}
        self._ledgers: dict[_FieldKey, FieldReplyLedger] = {}
        self._watches: dict[_FieldKey, _WriteWatch] = {}
        #: Until when a question this class asked may still be sent or owed.
        self._asked: dict[_FieldKey, float] = {}
        self.on_result: Callable[[PhysicalWriteReadbackResult], None] | None = None
        self.on_dispatch: Callable[[PhysicalWriteDispatch], None] | None = None

    @property
    def commands(self) -> frozenset[str]:
        """The commands whose field this radio reads back on this link."""
        return frozenset(field[0] for field in self._declared().values())

    def _declared(self) -> _OutcomeFields:
        profile = getattr(self._host, "_profile", None)
        if profile is not self._profile:
            self._profile = profile
            self._fields = {}
            if isinstance(profile, RadioProfile):
                # Every frame passes here, a PTT release too.
                with _outcome_errors_logged():
                    self._fields = self._resolve(profile)
        return self._fields

    def _resolve(self, profile: RadioProfile) -> _OutcomeFields:
        transport = control_transport_of(self._host)
        acquisition = acquisition_profile_for_transport(profile, transport)
        wire = profile.command_map
        if acquisition is None or wire is None:
            return {}
        tags = profile.capabilities_for_transport(transport, profile.capabilities)
        gaps = profile.transport_capability_gaps
        unapplied = gaps.unapplied_writes_for_transport(transport)
        fields: _OutcomeFields = {}
        for command, tag in _OUTCOME_COMMANDS.items():
            getter = f"get_{tag}"
            values: tuple[int, ...] = (0, 1)
            if tag == CAP_AGC:
                values = profile.agc_readback_modes or profile.agc_modes or ()
            if (
                tag not in tags
                or command in unapplied
                or not (wire.has(command) and wire.has(getter))
                or wire.get(command) != wire.get(getter)
            ):
                continue
            paths: dict[int, FieldPath] = {}
            for receiver in range(profile.receiver_count):
                for target in expected_observations_for_command(
                    command, {"receiver": receiver}
                ):
                    path = observable_field_path(target)
                    capability = acquisition.capability_for(path)
                    if capability.can_poll or capability.command_response_observable:
                        paths[receiver] = path
            number, sub, _ = decode_wire_tuple(wire.get(command))
            if paths and values:
                fields[number, sub] = (command, paths, values)
        return fields

    def _keys(
        self, frame: CivFrame | CivRequestKey, *, write: bool = False
    ) -> tuple[_FieldKey, ...]:
        """The fields a frame is about.

        Where two receivers are readable, a frame naming none may have
        written either, but asks and answers for neither.
        """
        field = self._declared().get((frame.command, frame.sub))
        if field is None:
            return ()
        receivers = tuple(field[1])
        if frame.receiver is not None:
            receivers = tuple(r for r in receivers if r == frame.receiver)
        elif len(receivers) > 1 and not write:
            return ()
        return tuple((frame.command, frame.sub, receiver) for receiver in receivers)

    def _ledger(self, key: _FieldKey) -> FieldReplyLedger:
        ledger = self._ledgers.get(key)
        if ledger is None:
            ledger = self._ledgers[key] = FieldReplyLedger(
                clock=time.monotonic, answer_window=self._host._civ_get_timeout
            )
        return ledger

    def tracks(self, civ_frame: bytes) -> bool:
        """Whether this is a write somebody wants the outcome of."""
        if self.on_dispatch is None:
            return False
        frame = parse_civ_frame(civ_frame)
        return bool(frame.data) and (frame.command, frame.sub) in self._declared()

    def _valid(self, frame: CivFrame) -> bool:
        """Whether the frame carries exactly one value its field may have."""
        field = self._declared().get((frame.command, frame.sub))
        return field is not None and len(frame.data) == 1 and frame.data[0] in field[2]

    def asked(self, frame: CivFrame) -> bool:
        """Whether this question is, or may be, one this class asked for."""
        now = time.monotonic()
        return not frame.data and any(
            now < self._asked.get(key, now) for key in self._keys(frame)
        )

    def transmitting(self) -> bool:
        """Whether a transmission is on, starting, or not yet released."""
        composition = getattr(self._host, "_managed_tx_composition", None)
        return (
            getattr(composition, "release_required", False)
            or self._host._civ_request_tracker.ptt_write_pending
            or derive_tx_active(self._host._state_store)
        )

    def is_reply(self, frame: CivFrame) -> bool:
        return (
            frame.to_addr == CONTROLLER_ADDR
            and frame.from_addr == self._host._radio_addr
            and bool(frame.data)
            and (frame.command, frame.sub) in self._declared()
        )

    # -- sends -------------------------------------------------------------

    def before_send(
        self, frame: CivFrame, correlation: ModeWriteCorrelation | None
    ) -> _Sending:
        write = bool(frame.data)
        sending = _Sending()
        if frame.to_addr != self._host._radio_addr:
            return sending
        now = time.monotonic()
        if write and frame.command == 0x1C:
            # A refusal from now on is the PTT write's, not a lost question's.
            self._host._civ_request_tracker.drop_read_sinks(
                {key[:2] for key, until in self._asked.items() if now < until}
            )
        if self._watches and self._changes_context(frame):
            self._disturb()
        if not write and frame.from_addr != CONTROLLER_ADDR:
            return sending
        keys = self._keys(frame, write=write)
        for key in keys:
            ledger = self._ledger(key)
            watch = self._watches.get(key)
            if write:
                # What is read from now on is this write's doing.
                self._end(key, "superseded" if correlation else "unverifiable")
            elif watch is not None and ledger.eligible():
                watch.clean = True
                watch.settled |= now >= watch.written_at + _WRITE_SETTLE_S
            sending.owed.append((key, ledger.owe(frame.data)))
        if write and correlation is not None and correlation.source is not None:
            number = (frame.command, frame.sub)
            key = keys[0] if len(keys) == 1 else (*number, -1)
            paths = self._declared()[number][1]
            path = paths.get(key[2]) or next(iter(paths.values()))
            sending.watch = watch = _WriteWatch(
                key=key,
                correlation=correlation,
                path=path,
                # A write carries its value exactly as the reply does.
                expected=self._value(frame) if self._valid(frame) else None,
                refused=self._refused(path),
            )
            if len(keys) == 1 and watch.expected is not None:
                self._watches[key] = watch
            else:
                # No reading of this link can prove it.
                watch.verdict = "unverifiable"
        return sending

    def discard(self, sending: _Sending) -> None:
        """The transport refused the frame before sending it."""
        for key, entry in sending.owed:
            self._ledger(key).discard(entry)
        if sending.watch is not None:
            self._forget(sending.watch)

    def note_written(self, sending: _Sending) -> None:
        for key, entry in sending.owed:
            self._ledger(key).note_written(entry)

    def after_send(self, sending: _Sending) -> None:
        now = time.monotonic()
        if sending.watch is not None:
            self._dispatched(sending.watch, now)
            return
        for key, entry in sending.owed:
            watch = self._watches.get(key)
            if watch is not None and not entry.payload:
                if watch.first_asked_at is None:
                    watch.first_asked_at = now
                watch.asked_at = now
                watch.retry_at = 0.0
                self._drive(key)

    def _dispatched(self, watch: _WriteWatch, now: float) -> None:
        correlation = watch.correlation
        assert correlation.source is not None  # ``before_send`` requires it
        if self.on_dispatch is None:
            self._forget(watch)
            return
        watch.written_at = now
        self.on_dispatch(
            PhysicalWriteDispatch(
                command_id=correlation.command_id,
                source=correlation.source,
                session_id=correlation.session_id,
                path=watch.path,
                close=lambda: self._close(watch),
            )
        )
        if watch.verdict is not None:
            # Decided while the transport was still writing, or before.
            self._publish(watch, watch.verdict)
        else:
            self._drive(watch.key)

    def _changes_context(self, frame: CivFrame) -> bool:
        return (frame.command, frame.sub) in _CONTEXT_COMMANDS and (
            # Memory to VFO acts without data too.
            frame.command == 0x0A or not self._runtime._civ_expects_response(frame)
        )

    def _disturb(self) -> None:
        for watch in self._watches.values():
            watch.disturbed = True

    # -- replies -----------------------------------------------------------

    def _shows_new_tuning(self, frame: CivFrame) -> bool:
        """Whether the radio reports a tuning or selection the store lacks.

        Called before the frame's own value reaches the store. With no value
        there to compare with, the tuning counts as new.
        """
        if frame.from_addr != self._host._radio_addr or not frame.data:
            return False
        if frame.command in _TRANSCEIVE_COMMANDS:
            return True
        if (frame.command, frame.sub) not in _CONTEXT_REPLIES:
            return False
        for item in self._decoded(frame):
            if item.path.name not in _CONTEXT_FIELDS:
                continue
            try:
                known = self._host._state_store.field(item.path)
            except KeyError:
                return True
            if known.value != item.value:
                return True
        return False

    def note_frame(self, frame: CivFrame) -> tuple[_FieldKey, ...]:
        """Account for one received frame; pass the result to :meth:`settle`."""
        if self._watches and self._shows_new_tuning(frame):
            self._disturb()
        if frame.to_addr != CONTROLLER_ADDR:
            return ()
        if frame.command in (0xFB, 0xFA):
            if not self._ledgers:
                return ()
            owner = self._host._civ_request_tracker.sole_ack_owner(
                frame, unclaimed_for=next(iter(self._ledgers.values())).lifetime
            )
            keys = () if owner is None else self._keys(owner, write=True)
            for key in keys:
                self._ledger(key).settle_write()
            return keys
        keys = self._keys(frame) if frame.data else ()
        for key in keys:
            # A malformed reply is an answer, but it pays and proves nothing.
            paid = self._ledger(key).note_reply(frame) if self._valid(frame) else None
            watch = self._watches.get(key)
            if watch is None:
                continue
            watch.replied = True
            if paid is None or not watch.clean:
                continue
            value = self._value(frame, watch.path)
            if value is None:
                continue
            watch.observed = value
            if value == watch.expected:
                watch.verdict = "reconciled"
            elif watch.settled:
                watch.verdict = "unverifiable" if watch.disturbed else "mismatched"
        return keys

    def settle(self, keys: tuple[_FieldKey, ...]) -> None:
        """Act on :meth:`note_frame` once the frame's value is in the store."""
        for key in keys:
            watch = self._watches.get(key)
            if watch is not None and watch.verdict is not None:
                self._end(key, watch.verdict)
            else:
                self._drive(key)

    def drop_session(self) -> None:
        """The CI-V session ended: nothing it owed or showed counts any more."""
        for ledger in self._ledgers.values():
            ledger.drop_owed()
        for key in tuple(self._watches):
            self._end(key, "provider_lost")

    def _decoded(self, frame: CivFrame) -> tuple[Observation, ...]:
        try:
            return self._runtime._observations_from_frame(frame)
        except (ValueError, IndexError, KeyError, AttributeError, TypeError):
            return ()

    def _value(self, frame: CivFrame, path: FieldPath | None = None) -> Any:
        return next(
            (
                item.value
                for item in self._decoded(frame)
                if path is None or _field_paths_match(path, item.path)
            ),
            None,
        )

    # -- progress ----------------------------------------------------------

    def _drive(self, key: _FieldKey) -> None:
        """Ask for the next reading when its moment has come, else set a timer."""
        watch = self._watches.get(key)
        if watch is None or watch.written_at == float("inf"):
            return
        if watch.timer is not None:
            watch.timer.cancel()
        now = time.monotonic()
        ledger = self._ledger(key)
        if not watch.clean:
            due = ledger.eligible_at()
        elif watch.observed is not None and not watch.settled:
            due = max(ledger.eligible_at(), watch.written_at + _WRITE_SETTLE_S)
        else:
            due = watch.asked_at + self._host._civ_get_timeout
        due = max(due, watch.retry_at)
        if now >= due:
            self._ask(watch)
            # Asked again if nothing was sent by then.
            due = watch.retry_at = now + _WRITE_SETTLE_S
        watch.timer = asyncio.get_running_loop().call_later(
            due - now + _WRITE_TIMER_SLACK_S, self._drive, key
        )

    def _scheduler(self) -> AcquisitionScheduler | None:
        scheduler = getattr(self._host, "_acquisition_scheduler", None)
        return scheduler if isinstance(scheduler, AcquisitionScheduler) else None

    def _refused(self, path: FieldPath) -> bool:
        scheduler = self._scheduler()
        return scheduler is not None and path in scheduler.refused_paths()

    def _ask(self, watch: _WriteWatch) -> None:
        scheduler = self._scheduler()
        # While transmitting the link is left to the transmit commands.
        if scheduler is None or self.transmitting():
            return
        # One answer window to reach the wire and one to be answered.
        self._asked[watch.key] = time.monotonic() + 2 * self._host._civ_get_timeout
        scheduler.ensure_fresh(
            (watch.path,),
            max_age=_WRITE_CONFIRMATION_MAX_AGE,
            priority=AcquisitionPriority.USER,
            reason="write_outcome",
            require_fresh_dispatch=True,
        )

    def _forget(self, watch: _WriteWatch) -> None:
        if watch.timer is not None:
            watch.timer.cancel()
        if self._watches.get(watch.key) is watch:
            del self._watches[watch.key]

    def _close(self, watch: _WriteWatch) -> PhysicalWriteReadbackResult:
        self._forget(watch)
        silent = (
            not watch.replied
            and watch.first_asked_at is not None
            and time.monotonic() >= watch.first_asked_at + self._host._civ_get_timeout
            # A refused reading is an answer, though it names no value.
            and (watch.refused or not self._refused(watch.path))
        )
        return self._result(watch, "timed_out" if silent else "unverifiable")

    def _end(self, key: _FieldKey, status: PhysicalWriteReadbackStatus) -> None:
        watch = self._watches.get(key)
        if watch is None:
            return
        self._forget(watch)
        watch.verdict = status
        if watch.written_at != float("inf"):
            self._publish(watch, status)

    def _publish(self, watch: _WriteWatch, status: PhysicalWriteReadbackStatus) -> None:
        if self.on_result is not None:
            with _outcome_errors_logged():
                self.on_result(self._result(watch, status))

    def _result(
        self, watch: _WriteWatch, status: PhysicalWriteReadbackStatus
    ) -> PhysicalWriteReadbackResult:
        assert watch.correlation.source is not None
        return PhysicalWriteReadbackResult(
            status=status,
            command_id=watch.correlation.command_id,
            source=watch.correlation.source,
            session_id=watch.correlation.session_id,
            path=watch.path,
            expected_value=watch.expected,
            observed_value=watch.observed,
            provider_generation=self._host._state_store.provider_generation,
        )


class CivRuntime:
    """Composed CI-V runtime; holds logic moved from _CivRxMixin (Phase 3).

    Uses self._host (CivRuntimeHost) for all state; host provides connect,
    disconnect, soft_reconnect, _force_cleanup_civ, _send_open_close.
    """

    def __init__(self, host: "CivRuntimeHost") -> None:
        self._host = host
        self.reply_health = SerialLinkHealth()
        self._ptt_ledger: PttReplyLedger | None = None
        self._ptt_reply_packets: dict[bytes, float] = {}
        # Detached reconnect task spawned from the watchdog escalation path.
        # Tracked here so stop_data_watchdog() can cancel it and prevent a
        # late soft_reconnect from firing after an explicit disconnect
        # (Codex P1 on PR #851).
        self._reconnect_task: asyncio.Task[None] | None = None
        # One in-flight fast-reconnect task owned by the recovery-wait poller
        # (MOR-2083). ``_wait_for_civ_transport_recovery`` runs its bounded
        # kick on this task and later waits reuse it while it is still
        # running, so a permanently stuck recovery cannot pile up one task
        # per poll. Tracked here so a later wait can reuse the in-flight
        # kick; teardown only forgets it, never cancels it — the task
        # awaits the lifecycle's shared recovery.
        self._fast_reconnect_task: asyncio.Task[None] | None = None
        # The live recovery task once it has finished ``_force_cleanup_civ``.
        # Past that point the host state is not CONNECTED, so "this task is
        # the recorded one AND the host is CONNECTED again" means the session
        # is re-established and the task is only running its tail
        # (TX re-arm, audio re-arm). Cleared when the
        # recorded task ends. A busy=0 notice in that state means the radio
        # dropped the session AGAIN, so the tail gives way to a fresh
        # recovery (MOR-3350); anything earlier is still re-establishing.
        self._recovery_cleaned_task: asyncio.Task[None] | None = None
        # Preempt handoff (MOR-3350): the (replacement, predecessor) pair
        # while a tail-parked recovery is being replaced, so the
        # predecessor's teardown leaves the replacement alone.
        self._pending_replacement: (
            tuple[asyncio.Task[None], asyncio.Task[None]] | None
        ) = None
        self._soft_recovery_epoch: int | None = None
        self._raw_received_frame_bytes: dict[int, tuple[CivFrame, bytes]] = {}
        self._ptt_observer: Callable[[ProviderPttObservation], None] | None = None
        self._ptt_observer_provider_generation: int | None = None
        self._ptt_observer_civ_generation: int | None = None
        self._ptt_observer_binding_epoch = 0
        self._ptt_observation_seq = 0
        self._ptt_read_lock = asyncio.Lock()
        self._active_ptt_read: _AuthoritativePttRead | None = None
        self._active_rx_source_generation: int | None = None
        self._pump_source_generation: int | None = None
        self._civ_data_transaction: _CivDataTransaction | None = None
        self._managed_tx_ports: dict[int, _ManagedTxPortToken] = {}
        self._poisoned_managed_tx_generations: set[int] = set()
        self._managed_tx_sends: dict[int, set[asyncio.Task[None]]] = {}
        self._managed_tx_retirements: dict[int, asyncio.Task[None]] = {}
        self.write_outcomes = WriteOutcomes(self)

    @property
    def _ptt_reply_ledger(self) -> PttReplyLedger:
        if self._ptt_ledger is None:
            self._ptt_ledger = PttReplyLedger(
                clock=time.monotonic, answer_window=self._host._civ_get_timeout
            )
        return self._ptt_ledger

    def _note_ptt_dispatch(
        self, frame: CivFrame, is_current: Callable[[], bool] | None = None
    ) -> OwedReplyEntry | None:
        ledger = self._ptt_reply_ledger
        if isinstance(is_current, _PttReadContext) and not ledger.eligible():
            raise _PttNotQuiescent("PTT replies are not quiescent")
        if (
            frame.to_addr != self._host._radio_addr
            or frame.from_addr != CONTROLLER_ADDR
        ):
            return None
        entry = ledger.note_dispatch(frame)
        if isinstance(is_current, _PttReadContext):
            is_current.entry = entry
        return entry

    async def _send_ptt_accounted(
        self,
        transport: Any,
        pkt: bytes,
        frame: CivFrame,
        is_current: Callable[[], bool] | None = None,
        write_guard: Callable[[], bool] | None = None,
        correlation: ModeWriteCorrelation | None = None,
    ) -> None:
        entry = self._note_ptt_dispatch(frame, is_current)
        watch = self._commanded_memory()
        if watch is not None:
            watch.note_sent(frame)
        sending = _Sending()
        with _outcome_errors_logged():
            sending = self.write_outcomes.before_send(frame, correlation)
        try:
            guard = {"is_current": write_guard} if write_guard is not None else {}
            await transport.send_tracked(pkt, **guard)
        except CommandError:
            self._ptt_reply_ledger.discard(entry)
            with _outcome_errors_logged():
                self.write_outcomes.discard(sending)
            raise
        finally:
            self._ptt_reply_ledger.note_written(entry)
            with _outcome_errors_logged():
                self.write_outcomes.note_written(sending)
        with _outcome_errors_logged():
            self.write_outcomes.after_send(sending)

    # ------------------------------------------------------------------
    # Public API (design doc)
    # ------------------------------------------------------------------

    def start_pump(self) -> None:
        """Start always-on CI-V receive pump."""
        if self._host._civ_rx_task is None or self._host._civ_rx_task.done():
            source_generation = self._host._civ_epoch
            self._pump_source_generation = source_generation
            store_provider_generation = self._host._state_store.provider_generation
            self._host._civ_rx_task = asyncio.create_task(
                self._civ_rx_loop(
                    source_generation=source_generation,
                    store_provider_generation=store_provider_generation,
                )
            )

    def bind_ptt_observer(
        self,
        *,
        provider_generation: int,
        observer: Callable[[ProviderPttObservation], None],
    ) -> None:
        """Bind authoritative PTT readback to this CI-V transport generation."""
        if provider_generation < 0:
            raise ValueError("provider_generation must be non-negative")
        self._poison_bound_managed_tx_port()
        if provider_generation in self._poisoned_managed_tx_generations:
            raise ConnectionError("managed TX provider generation is terminal")
        if provider_generation != self._ptt_observer_provider_generation:
            self._ptt_observation_seq = 0
        self._ptt_observer_binding_epoch += 1
        self._ptt_observer = observer
        self._ptt_observer_provider_generation = provider_generation
        self._ptt_observer_civ_generation = self._host._civ_epoch

    def capture_managed_port(
        self,
        provider_generation: int,
        observer: Callable[[ProviderPttObservation], None],
    ) -> bool:
        if provider_generation in self._managed_tx_ports:
            raise ConnectionError("managed TX provider generation already captured")
        self.bind_ptt_observer(
            provider_generation=provider_generation, observer=observer
        )
        transport = self._host._civ_transport
        if transport is None:
            self.unbind_ptt_observer()
            return False
        token = _ManagedTxPortToken(
            provider_generation,
            self._ptt_observer_binding_epoch,
            self._host._civ_epoch,
            transport,
        )
        self._managed_tx_ports[provider_generation] = token
        return True

    def unbind_ptt_observer(self) -> None:
        """Detach the callback while preserving this provider's sequence."""
        self._poison_bound_managed_tx_port()
        self._ptt_observer_binding_epoch += 1
        self._ptt_observer = None

    async def request_authoritative_ptt_read(
        self,
        civ_frame: bytes,
        *,
        provider_generation: int,
        observer: Callable[[ProviderPttObservation], None],
    ) -> bool:
        """Publish one exact PTT response only while its binding stays current.

        Registered with ``nak_terminal=False``, so this read owns no NAK
        waiter. ``write_managed_ptt`` sends with ``expect="none"`` and owns no
        waiter either, and ``core/tx_safety.py: TxSafetySupervisor`` issues
        this read as soon as that write returns — so a refusal of the write
        reaches the tracker with this read as the only ACK/NAK waiter in
        registration order, and would settle it. Declining the waiter leaves
        that refusal an orphan and lets the read wait for its own ``1C 00``
        answer (``tests/test_raw_civ_transaction.py:
        test_refused_managed_ptt_write_leaves_the_next_read_authoritative``).

        Two costs, both larger than "a slower failure of the same shape".

        A refusal genuinely aimed at *this* read no longer ends it: the read
        runs out ``_civ_get_timeout`` and raises ``asyncio.TimeoutError``
        instead of returning a NAK result. That much is pinned by
        ``tests/test_raw_civ_transaction.py:
        test_authoritative_ptt_read_waits_out_its_own_refusal``, which uses a
        shortened timeout and drives this method directly — no supervisor,
        no effect service. What follows is read from those modules, not
        exercised by any test here.

        ``core/tx_safety.py: TxSafetySupervisor`` emits this read with its
        ``_read_timeout``, and ``runtime/radio.py: CoreRadio.__init__``
        derives ``_civ_get_timeout`` as ``min(timeout, 2.0)``. Both are 2.0 s
        under shipped defaults, and the supervisor stamps its deadline first —
        so on a timeout the effect service's deadline has already expired and
        ``managed_tx_effect_service.py: _Service._wait`` poisons the attempt
        instead of settling it, retiring the managed-TX provider generation.
        On a timeout, ``settle_attempt`` is reached only when the radio was
        built with a timeout below 2.0 s; a read that answers in time settles
        normally, which is every ordinary one.

        The orphaned refusal lands in the tracker's ACK backlog. Under
        MOR-1980 that displaced the mis-charge rather than ending it, because
        ``_execute_civ_raw`` still claimed from the backlog; MOR-1977 unit A
        closed that, so no waiter in ``src/`` claims it. It is retired
        unclaimed by whichever comes first: the TTL prune inside
        ``register_ack``/``resolve``, eviction once the bounded backlog is
        full, the ``drop_ack_backlog`` that opens the next *response-capable*
        raw transaction (``expect="ack"``/``"data"`` — an ``expect="none"``
        send returns before that call), or ``fail_all`` on a generation
        advance or pump stop. Every one of those except ``fail_all``
        increments ``ack_backlog_drops``; arrival is always counted by
        ``ack_orphans``.
        """
        async with self._ptt_read_lock:
            token = self._managed_tx_ports.get(provider_generation)
            managed = token is not None
            if token is None:
                token = _ManagedTxPortToken(
                    provider_generation,
                    self._ptt_observer_binding_epoch,
                    self._host._civ_epoch,
                    self._host._civ_transport,
                )
            elif not self._managed_tx_port_is_current(token):
                return False
            read = _AuthoritativePttRead(observer, token, managed)
            if token.transport is None or not self._ptt_read_is_current(read):
                return False
            self._active_ptt_read = read
            try:
                result = await self.execute_civ_transaction(
                    civ_frame, expect="data", owner=read, nak_terminal=False
                )
                return (
                    result.status == "response"
                    and result.frame is not None
                    and self._ptt_read_is_current(read)
                    and self._emit_authoritative_ptt(
                        result.frame,
                        source_generation=read.token.civ_source_generation,
                        expected=read,
                    )
                )
            finally:
                if self._active_ptt_read is read:
                    self._active_ptt_read = None

    def _ptt_read_is_current(self, read: _AuthoritativePttRead) -> bool:
        token = read.token
        return (
            self._active_ptt_read in (None, read)
            and (not read.managed or self._managed_tx_port_is_current(token))
            and self._ptt_observer_binding_epoch == token.binding_epoch
            and self._ptt_observer is read.observer
            and self._ptt_observer_provider_generation == token.provider_generation
            and self._ptt_observer_civ_generation == token.civ_source_generation
            and self._host._civ_epoch == token.civ_source_generation
            and self._host._civ_transport is token.transport
        )

    def _managed_tx_port_is_current(self, token: _ManagedTxPortToken) -> bool:
        return (
            self._managed_tx_ports.get(token.provider_generation) is token
            and token.provider_generation not in self._poisoned_managed_tx_generations
            and self._ptt_observer_provider_generation == token.provider_generation
            and self._ptt_observer_binding_epoch == token.binding_epoch
            and self._ptt_observer_civ_generation == token.civ_source_generation
            and self._host._civ_epoch == token.civ_source_generation
            and self._host._civ_transport is token.transport
        )

    def _poison_managed_tx_port(self, token: _ManagedTxPortToken) -> None:
        self._poisoned_managed_tx_generations.add(token.provider_generation)
        for task in self._managed_tx_sends.get(token.provider_generation, ()):
            task.cancel()

    def _poison_bound_managed_tx_port(self) -> None:
        generation = self._ptt_observer_provider_generation
        if generation is not None and (token := self._managed_tx_ports.get(generation)):
            self._poison_managed_tx_port(token)

    def reset_managed_tx_generations(self) -> None:
        """Forget the managed-TX bookkeeping of a finished connect session.

        Four structures here are keyed by *provider generation*: the captured
        ports, the numbers retirement marked terminal, the in-flight sends, and
        the transport-close barriers. That key is a counter owned by a
        ``ManagedRadioRuntime``, and it starts at 1. While one runtime owned a
        radio for the life of the process the key was effectively unique and
        keeping entries forever was the safe choice — every mark blocked a
        stale caller from presenting a retired generation again.

        MOR-1016 ends that: ``CoreRadio.disconnect`` shuts the managed runtime
        down and drops it, and the next ``connect()`` builds a new one whose
        first generation is 1 again. Session 1's marks then answer for session
        2's numbers — ``capture_managed_port`` raises "already captured",
        ``bind_ptt_observer`` raises "terminal", the arming path swallows both
        as an arming failure, and the radio refuses TX for the rest of its
        life. So the bookkeeping has to end with the session that generated it.

        Clearing is safe because presence was never what made a retired port
        unusable — identity is. Every currency check compares
        ``_managed_tx_ports.get(generation) is token`` against the *token*, so a
        port from the finished session fails it whether the slot is empty or
        refilled by a successor. What clearing has to rule out is a stale
        caller *capturing* a freed number, and only a runtime can: capture has
        exactly one caller (``ManagedRadioRuntime.replace_provider``), under
        that runtime's lifecycle locks, presenting ``_provider_generation`` —
        a monotonic counter advanced immediately before every capture, so a
        live runtime never offers a generation twice. The runtime whose
        session this was cannot capture at all: its ``_shutdown_pending`` fence
        turns ``replace_provider`` into a NOT_READY no-op, permanently.

        Called by :meth:`~rigplane.runtime.radio.CoreRadio._shutdown_managed_tx`
        as it drops the runtime — the one moment the counter restarts — and
        never during a session, where retirement's own marks are load-bearing
        (a port whose close failed stays registered so the retirement can be
        retried). A retirement still in flight when this runs cannot undo it.
        """
        for tasks in self._managed_tx_sends.values():
            for task in tasks:
                task.cancel()
        self._managed_tx_ports.clear()
        self._poisoned_managed_tx_generations.clear()
        self._managed_tx_sends.clear()
        self._managed_tx_retirements.clear()

    async def write_managed_ptt(
        self,
        civ_frame: bytes,
        provider_generation: int,
        *,
        is_current: Callable[[], bool] | None = None,
    ) -> None:
        token = self._managed_tx_ports.get(provider_generation)
        if token is None or not self._managed_tx_port_is_current(token):
            raise ConnectionError("managed TX physical port is stale")
        await self.execute_civ_transaction(
            civ_frame, expect="none", owner=token, is_current=is_current
        )

    async def retire_managed_tx_port(self, provider_generation: int) -> None:
        token = self._managed_tx_ports.get(provider_generation)
        if token is None:
            raise ConnectionError("managed TX physical port was not captured")
        self._poison_managed_tx_port(token)
        if (
            self._ptt_observer_provider_generation == provider_generation
            and self._ptt_observer_binding_epoch == token.binding_epoch
        ):
            self.unbind_ptt_observer()
        if self._host._civ_epoch == token.civ_source_generation:
            self.advance_generation("managed TX physical port retired")
        retired_live_transport = self._host._civ_transport is token.transport
        if retired_live_transport:
            self._host._civ_transport = None
        barrier = self._managed_tx_retirements.get(provider_generation)
        if barrier is None or (
            barrier.done() and (barrier.cancelled() or barrier.exception() is not None)
        ):
            barrier = asyncio.create_task(token.transport.disconnect())
            self._managed_tx_retirements[provider_generation] = barrier
        await asyncio.shield(barrier)
        if retired_live_transport:
            self._host._civ_resume_seq = token.transport.send_seq

    def retire_pump(self) -> None:
        """Cancel and detach the previous receive pump."""
        task = self._host._civ_rx_task
        if task is not None and not task.done():
            logger.warning(
                "Retiring live CI-V pump: generation %s -> %s",
                self._pump_source_generation,
                self._host._civ_epoch,
            )
            task.cancel()
        self._host._civ_rx_task = None

    async def stop_pump(self) -> None:
        """Stop CI-V receive pump and fail pending request futures."""
        me = asyncio.current_task()
        cancelling = me.cancelling() if me is not None else 0
        self._host._civ_request_tracker.fail_all(
            ConnectionError("CI-V RX pump stopped")
        )
        if self._host._civ_rx_task is not None and not self._host._civ_rx_task.done():
            self._host._civ_rx_task.cancel()
            try:
                await self._host._civ_rx_task
            except asyncio.CancelledError:
                # Either the pump we just cancelled finished, or this task was
                # cancelled from outside and the pump swallowed the forwarded
                # cancel. Both end here; a pending outer cancellation is
                # re-raised below, once the pump is gone (MOR-2081: the same
                # Task.cancelling() discriminator IcomCommander._loop uses).
                pass
        self._host._civ_rx_task = None
        if me is not None and me.cancelling() > cancelling:
            raise asyncio.CancelledError

    @staticmethod
    async def defer_pump_cancellation(stop: Awaitable[None]) -> bool:
        """Report cancellation so the caller can finish teardown first."""
        try:
            await stop
        except asyncio.CancelledError:
            return True
        return False

    def start_data_watchdog(self) -> None:
        """Start CI-V data watchdog task."""
        task = self._host._civ_data_watchdog_task
        if task is not None and not task.done():
            return
        self._host._civ_data_watchdog_task = asyncio.create_task(
            self._civ_data_watchdog_loop(), name="civ-data-watchdog"
        )
        logger.info("civ-data-watchdog: started")

    async def stop_data_watchdog(self) -> None:
        """Stop CI-V data watchdog and any in-flight detached reconnect task.

        The reconnect helper (spawned from the escalation path as a detached
        task) is cancelled alongside the watchdog loop so an explicit
        disconnect during the cooldown cannot be undone by a late
        soft_reconnect.
        """
        task = getattr(self._host, "_civ_data_watchdog_task", None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._host._civ_data_watchdog_task = None

        rc_task = self._reconnect_task
        # Never cancel the detached recovery task if *it* is the caller.  The
        # recovery helper (``_watchdog_recover``) calls ``_force_cleanup_civ`` →
        # ``stop_data_watchdog`` from inside itself; cancelling the current task
        # here would self-cancel before the lifecycle ``soft_reconnect`` ever
        # runs, freezing recovery after a single attempt (#1217 invariant 2:
        # self-cancel guard).
        current = asyncio.current_task()
        pending = self._pending_replacement
        owned_recovery = rc_task is not None and (
            self._host._session_lifecycle.is_current_recovery_awaited_by(rc_task)
            or (
                pending is not None
                and rc_task is pending[0]
                and (
                    current is pending[1]
                    or self._host._session_lifecycle.is_current_recovery_awaited_by(
                        pending[1]
                    )
                )
            )
        )
        if (
            rc_task is not None
            and rc_task is not current
            and not owned_recovery
            and not rc_task.done()
        ):
            rc_task.cancel()
            try:
                await rc_task
            except asyncio.CancelledError:
                pass
            self._reconnect_task = None
        elif rc_task is not current and not owned_recovery:
            self._reconnect_task = None

        # Forget the poller's in-flight fast-reconnect task without cancelling
        # it (MOR-2083). The task only awaits the lifecycle's shared
        # ``_recover_task`` (``CoreRadioSessionLifecycle.soft_reconnect`` does
        # ``await recovery``), and cancelling a task that awaits another task
        # forwards the cancel to the awaited one — so cancelling here would
        # kill the shared recovery. This teardown can even run from inside
        # that very recovery: the stalled-transport branch of
        # ``ControlPhaseRuntime.soft_reconnect`` calls ``_force_cleanup_civ``
        # → ``stop_data_watchdog`` from within ``_run_recover``, which would
        # self-cancel the run in progress (cf. #1217 invariant 2 above, which
        # is why ``_reconnect_task`` uses ``is_current_recovery_awaited_by``).
        # The task ends by itself when the recovery ends or the lifecycle's
        # own disconnect cancels it; forgetting the reference only makes a
        # later wait start a fresh kick instead of reusing a stale one.
        self._fast_reconnect_task = None

    def advance_generation(self, reason: str) -> None:
        """Advance CI-V request generation and fail stale waiters."""
        source_generation = self._host._civ_epoch
        self._host.last_valid_frame_monotonic = None
        self.reply_health.last_reply_monotonic = None
        self._host._scope_assembler.shed_incomplete()
        self._host._civ_epoch = self._host._civ_request_tracker.advance_generation(
            ConnectionError(f"CI-V generation advanced: {reason}")
        )
        # MOR-6189: the debt of the reads the replaced session still owed
        # ends here, where every session change of every Icom path passes:
        # LAN connect and soft reconnect, serial connect and reopen,
        # watchdog, teardown.
        if self._ptt_ledger is not None and (dropped := self._ptt_ledger.drop_owed()):
            logger.info(
                "CI-V generation advanced (%s): %d PTT read reply(s) the ended "
                "session still owed dropped",
                reason,
                dropped,
            )
        self.write_outcomes.drop_session()
        self._host._state_store.begin_provider_generation()
        session = getattr(self._host, "_control_scope_session", None)
        if isinstance(session, ScopeSession):
            session.invalidate_now(
                connection_epoch=self._host._state_store.provider_generation
            )
        # A new generation may face a different selection: unknown until
        # the radio answers 0x07 0xD2 again (MOR-3591, fail closed).
        self._host._forget_selection()
        fallback = self._selected_read_fallback()
        if fallback is not None:
            fallback.reset()
        watch = self._commanded_memory()
        if watch is not None:
            watch.stop()
        for token in self._managed_tx_ports.values():
            if token.civ_source_generation == source_generation:
                self._poison_managed_tx_port(token)

    async def execute_civ_raw(
        self,
        civ_frame: bytes,
        wait_response: bool = True,
        *,
        is_current: Callable[[], bool] | None = None,
    ) -> "CivFrame | None":
        """Execute one CI-V command via request tracker (public API)."""
        return await self._execute_civ_raw(
            civ_frame,
            wait_response=wait_response,
            is_current=is_current,
        )

    async def execute_civ_transaction(
        self,
        civ_frame: bytes,
        *,
        expect: RawCivExpectation,
        timeout: float | None = None,
        owner: object | None = None,
        nak_terminal: bool = True,
        is_current: Callable[[], bool] | None = None,
    ) -> RawCivTransactionResult:
        """Execute one explicitly-scoped raw CI-V transaction.

        Unlike the poller/commander path, this does not infer whether a command
        should ACK or return data. The caller must choose ``none``, ``ack``, or
        ``data`` so vendor-specific commands remain deterministic.

        ``nak_terminal`` applies to ``expect="data"`` only. A CI-V refusal
        names no command, and ``core/civ.py: CivRequestTracker.resolve`` gives
        an ACK/NAK to the first eligible waiter in registration order, so a
        request that registers a NAK waiter can be settled by somebody else's
        refusal. Pass ``nak_terminal=False`` to register no NAK waiter: this
        request then waits for its exact response, and any refusal routed
        meanwhile falls through to the tracker's orphan ACK backlog without
        settling anything — no waiter in ``src/`` claims that backlog. It does
        not linger indefinitely: this method drops the whole backlog before
        registering, so the refusal survives only until the next
        response-capable transaction. An ``expect="none"`` send is not one —
        it returns before that drop — so a refusal can outlive several managed
        TX writes. The cost is that a refusal genuinely aimed at *this*
        request no longer ends it — it runs out ``timeout`` and fails as a
        timeout instead.
        """
        assert self._host._civ_transport is not None
        self._ensure_civ_runtime()

        if expect not in ("none", "ack", "data"):
            raise ValueError(f"unsupported CI-V expectation: {expect!r}")
        if timeout is not None and timeout <= 0:
            raise ValueError("timeout must be positive")

        parsed_frame = parse_civ_frame(civ_frame)
        request_key = _response_key(parsed_frame, self._profile_memory_address_len())
        # Bounds the *radio's* answer, so it is spent from the send onward
        # rather than from here: the ``_civ_min_interval`` gap inside
        # ``_send_civ_frame_now`` and the ACK-sink drain below are this
        # side's own scheduling.  ``tests/test_raw_civ_transaction.py:
        # test_pacing_gap_is_not_charged_to_the_answer_window`` fails when
        # they are charged to this budget; ``_execute_civ_raw`` carried the
        # same mis-charge.
        answer_timeout = timeout if timeout is not None else self._host._civ_get_timeout

        self._cleanup_stale_civ_waiters()

        if expect == "none":
            self.start_pump()
            await self._send_civ_frame_now(
                civ_frame, owner=owner, is_current=is_current
            )
            # No waiter claims whatever FB/FA answers this frame.
            self._host._civ_request_tracker.note_ack_unclaimed()
            return RawCivTransactionResult(status="sent")

        dropped_backlog = self._host._civ_request_tracker.drop_ack_backlog()
        if dropped_backlog:
            logger.debug(
                "Dropped %d orphan ACK/NAK backlog frame(s) before raw transaction",
                dropped_backlog,
            )

        pending_waiters: list[asyncio.Future[CivFrame]] = []
        data_transaction: _CivDataTransaction | None = None
        try:
            if expect == "ack":
                pending_or_token = self._host._civ_request_tracker.register_ack(
                    wait=True,
                    consume_backlog=False,
                    write_identity=read_identity_from_frame(parsed_frame),
                )
                if isinstance(pending_or_token, int):
                    raise RuntimeError("ACK waiter registration returned sink token")
                pending_waiters.append(pending_or_token)
            else:
                data_transaction = self._register_civ_data_transaction(
                    request_key, nak_terminal=nak_terminal
                )
                data_transaction.owner = owner
                pending_waiters.extend(data_transaction.futures)

            self.start_pump()
            await self._send_civ_frame_now(
                civ_frame,
                owner=owner,
                waiters=tuple(pending_waiters),
                is_current=is_current,
            )
            done, _ = await asyncio.wait(
                pending_waiters,
                timeout=answer_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                raise asyncio.TimeoutError("CI-V response timed out")
            if data_transaction is not None:
                frame = data_transaction.frame
                if frame is None:
                    # A future that completed with a *result* has already set
                    # ``frame`` (``_claim_civ_data_transaction`` runs in the
                    # same synchronous step as ``resolve``), so every future
                    # left here carries an exception to re-raise.
                    data_transaction.response.result()
                    assert data_transaction.nak is not None
                    frame = data_transaction.nak.result()
            else:
                frame = pending_waiters[0].result()
        except asyncio.TimeoutError:
            self._host._civ_request_tracker.note_timeout()
            if expect == "ack":
                self._host._civ_request_tracker.note_ack_unclaimed()
            logger.debug(
                "CI-V transaction 0x%02X timed out",
                request_key.command,
            )
            raise asyncio.TimeoutError("CI-V response timed out") from None
        finally:
            if data_transaction is not None:
                self._close_civ_data_transaction(data_transaction)
            else:
                for pending in pending_waiters:
                    self._host._civ_request_tracker.unregister(pending)

        if frame.command == 0xFA:
            status: RawCivTransactionStatus = "nak"
        elif frame.command == 0xFB:
            status = "ack"
        else:
            status = "response"
        return RawCivTransactionResult(
            status=status,
            frame=frame,
            frame_bytes=self._take_raw_received_frame_bytes(frame)
            or self._civ_frame_to_bytes(frame),
        )

    def _register_civ_data_transaction(
        self, request_key: CivRequestKey, *, nak_terminal: bool = True
    ) -> _CivDataTransaction:
        """Register exact response and NAK identities for one data request."""
        if self._civ_data_transaction is not None:
            raise RuntimeError("CI-V data transaction already active")
        tracker = self._host._civ_request_tracker
        response = tracker.register_response(request_key)
        nak: asyncio.Future[CivFrame] | None = None
        if nak_terminal:
            nak_or_token = tracker.register_ack(
                wait=True,
                consume_backlog=False,
                nak_only=True,
                paired_with=response,
            )
            if isinstance(nak_or_token, int):
                tracker.unregister(response)
                response.cancel()
                raise RuntimeError("ACK waiter registration returned sink token")
            nak = nak_or_token
        transaction = _CivDataTransaction(response=response, nak=nak)
        self._civ_data_transaction = transaction
        return transaction

    def _close_civ_data_transaction(self, transaction: _CivDataTransaction) -> None:
        """Idempotently detach and settle every future without yielding."""
        if self._civ_data_transaction is transaction:
            self._civ_data_transaction = None
        for future in transaction.futures:
            self._host._civ_request_tracker.unregister(future)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

    def _claim_civ_data_transaction(
        self, event: CivEvent
    ) -> _CivDataTransaction | None:
        """Synchronously claim the first routed response or NAK."""
        transaction = self._civ_data_transaction
        if transaction is None or event.type == CivEventType.ACK:
            return None
        winner = (
            transaction.nak if event.type == CivEventType.NAK else transaction.response
        )
        if winner is None or winner.cancelled() or not winner.done():
            return None
        try:
            frame = winner.result()
        except Exception:
            return None
        if frame is event.frame:
            transaction.frame = frame
            self._close_civ_data_transaction(transaction)
            return transaction
        return None

    async def send_civ_raw(
        self,
        civ_frame: bytes,
        *,
        priority: Priority = Priority.NORMAL,
        key: "str | None" = None,
        dedupe: bool = False,
        wait_response: bool = True,
        timeout: "float | None" = None,
        reply_timeout: float | None = None,
        wait_dispatch: bool = True,
        is_current: Callable[[], bool] | None = None,
    ) -> "CivFrame | None":
        """Enqueue a CI-V command and wait for its response (public API)."""
        return await self._send_civ_raw(
            civ_frame,
            priority=priority,
            key=key,
            dedupe=dedupe,
            wait_response=wait_response,
            timeout=timeout,
            reply_timeout=reply_timeout,
            wait_dispatch=wait_dispatch,
            is_current=is_current,
        )

    async def _send_civ_frame_now(
        self,
        civ_frame: bytes,
        *,
        owner: object | None = None,
        waiters: tuple[asyncio.Future[CivFrame], ...] = (),
        is_current: Callable[[], bool] | None = None,
    ) -> None:
        """Send one CI-V frame directly through the runtime transport.

        ``waiters`` are stamped as sent as the frame is handed over
        (``CivRequestTracker.mark_sent``, MOR-4384).
        """
        assert self._host._civ_transport is not None
        now = time.monotonic()
        delta = now - self._host._last_civ_send_monotonic
        if delta < self._host._civ_min_interval:
            await asyncio.sleep(self._host._civ_min_interval - delta)

        if is_current is not None and not is_current():
            raise StaleBeforeWireError("PTT key superseded before dispatch")
        token = owner if isinstance(owner, _ManagedTxPortToken) else None
        if isinstance(owner, _AuthoritativePttRead) and owner.managed:
            token = owner.token
        if token is not None and not self._managed_tx_port_is_current(token):
            # Before the frame reaches the transport (MOR-3743): the
            # subclass lets a caller prove its frame never hit the wire.
            raise StaleBeforeWireError(
                "managed TX physical port changed before dispatch"
            )
        if isinstance(owner, _AuthoritativePttRead) and not self._ptt_read_is_current(
            owner
        ):
            raise StaleBeforeWireError("PTT observer binding changed before dispatch")
        pkt = self._wrap_civ(civ_frame)
        transport = token.transport if token is not None else self._host._civ_transport
        assert transport is not None
        # MOR-3743: this frame is about to reach the wire without ever
        # entering the commander queue, so the worker's scope marking
        # never saw it.  Apply the same marking rule here — raw
        # transactions carry no priority and count as non-BACKGROUND.
        commander = self._host._commander
        if commander is not None:
            commander.note_foreign_dispatch(asyncio.current_task(), Priority.NORMAL)

        async def send() -> None:
            # Stamped with no loop yield before the hand-over (MOR-4384).
            if waiters:
                self._host._civ_request_tracker.mark_sent(
                    time.monotonic(), futures=waiters
                )
            await self._send_ptt_accounted(
                transport,
                pkt,
                parse_civ_frame(civ_frame),
                write_guard=is_current,
            )

        task = asyncio.create_task(send())
        tasks = None
        if token is not None:
            tasks = self._managed_tx_sends.setdefault(token.provider_generation, set())
            tasks.add(task)
        try:
            await task
        except asyncio.CancelledError:
            if token is not None and not self._managed_tx_port_is_current(token):
                raise ConnectionError("managed TX send invalidated") from None
            raise
        finally:
            if tasks is not None:
                tasks.discard(task)
        self._host._last_civ_send_monotonic = time.monotonic()

    @staticmethod
    def _civ_frame_to_bytes(frame: CivFrame) -> bytes:
        """Rebuild canonical CI-V bytes from a parsed frame."""
        return build_civ_frame(
            frame.to_addr,
            frame.from_addr,
            frame.command,
            sub=frame.sub,
            data=frame.data,
        )

    def _remember_raw_received_frame_bytes(
        self, frame: CivFrame, frame_bytes: bytes
    ) -> None:
        """Keep exact inbound bytes for parsed frames returned through futures.

        The frame is kept, not just its ``id``: ids of freed frames are
        reused, and a take for a frame that was never remembered (the
        synthesized FB of an echo-confirmed write) must miss rather than
        hit a stale entry's bytes.
        """
        self._raw_received_frame_bytes[id(frame)] = (frame, bytes(frame_bytes))
        while len(self._raw_received_frame_bytes) > _RAW_RECEIVED_FRAME_BYTES_LIMIT:
            self._raw_received_frame_bytes.pop(
                next(iter(self._raw_received_frame_bytes))
            )

    def _take_raw_received_frame_bytes(self, frame: CivFrame) -> bytes | None:
        """Return exact inbound bytes for a parsed frame when still available."""
        taken = self._raw_received_frame_bytes.pop(id(frame), None)
        return taken[1] if taken is not None else None

    def start_worker(self) -> None:
        """Start serialized CI-V commander."""
        self._ensure_civ_runtime()
        self.start_pump()
        if self._host._commander is None:
            self._host._commander = IcomCommander(self.execute_civ_raw)
        self._host._commander.start()

    async def stop_worker(self) -> None:
        """Stop CI-V commander and fail pending commands."""
        if self._host._commander is not None:
            await self._host._commander.stop()

    # ------------------------------------------------------------------
    # Generation / stale-waiter housekeeping (from mixin)
    # ------------------------------------------------------------------

    def _cleanup_stale_civ_waiters(self) -> None:
        """Expire sinks whose answer window closed; run periodic stale GC."""
        now = time.monotonic()
        self._host._civ_request_tracker.expire_ack_sinks(
            answer_window=self._host._civ_get_timeout, now_monotonic=now
        )
        if (
            now - self._host._civ_last_waiter_gc_monotonic
            < self._host._civ_waiter_ttl_gc_interval
        ):
            return
        cleaned = self._host._civ_request_tracker.cleanup_stale(now_monotonic=now)
        self._host._civ_last_waiter_gc_monotonic = now
        if cleaned:
            logger.debug("Cleaned %d stale CI-V waiter(s)", cleaned)

    # ------------------------------------------------------------------
    # CI-V data watchdog loop (from mixin)
    # ------------------------------------------------------------------

    async def _civ_data_watchdog_loop(self) -> None:
        """DETECT CI-V data stalls; nudge with OpenClose, then HAND OFF recovery.

        This is the stall DETECTOR only. It watches CI-V data flow, sends
        patient OpenClose nudges (wfview icomudpcivdata.cpp:31 pattern — never
        escalates), and at the safety-net deadline ``_OPENCLOSE_DEADLINE`` hands
        recovery off to a detached task (:meth:`_watchdog_recover`).

        The retry/backoff/exhaustion LADDER no longer lives here: it moved to
        the unified lifecycle RECOVERING loop
        (``CoreRadioSessionLifecycle._run_recover``), which owns the attempt
        count (``_MAX_RECONNECTS``, attempts on a silent link excepted while
        the radio may still hold the session), the backoff (``_RECONNECT_BACKOFF``), and
        exhaustion → CLOSING + full release. The detached handoff drives
        ``host.soft_reconnect()`` (now routed to that lifecycle loop) ONCE per
        detected stall episode and then unconditionally re-arms this watchdog in
        ``finally`` so a later stall is detected again (#1217).

        The task is detached so the recovery (including the lifecycle's backoff
        sleeps) survives this watchdog loop exiting (the self-cancel guard in
        :meth:`stop_data_watchdog` keeps it from cancelling itself).

        A quiet link is not a stall. Recovery starts only when payload has been
        idle past ``_CIV_DATA_WATCHDOG_TIMEOUT`` AND either the CI-V port itself
        has gone silent (``rx_packet_count`` stopped advancing, pings included)
        or a send made after the last payload is still unanswered. A port that
        is completely silent hands off after ``_SILENT_OPENCLOSE_DEADLINE``;
        a live port that merely leaves queries unanswered keeps the 60 s
        patience.

        Before that patience window starts, the control session itself is
        probed once (MOR-3703) — but only while a LAN control session is
        live; without one there is nothing to ask and the path is the old
        one, with no extra awaits. A renewal the radio answers with the
        recorded reject means the LAN session is gone, so recovery is
        requested immediately instead of after the deadline. An OK answer —
        a standby radio answers renewals while its CI-V DATA is silent —
        a late OK, no answer or a probe that cannot be sent keeps the
        patience.
        """
        recovering = False
        recovery_start: float = 0.0
        last_rx_advance: float | None = None
        rx_baseline: int | None = None
        baseline_transport: object | None = None
        first_unanswered_send: float | None = None
        quiet_logged = False
        try:
            while True:
                await asyncio.sleep(
                    _CIV_DATA_WATCHDOG_RETRY
                    if recovering
                    else _CIV_DATA_WATCHDOG_TIMEOUT / 2
                )

                now = time.monotonic()
                if last_rx_advance is None:
                    last_rx_advance = now

                last = getattr(self._host, "_last_civ_data_received", None)
                if last is None:
                    continue

                civ_t = getattr(self._host, "_civ_transport", None)
                raw_count = (
                    getattr(civ_t, "rx_packet_count", None)
                    if civ_t is not None
                    else None
                )
                rx_count = raw_count if isinstance(raw_count, int) else None
                if civ_t is not baseline_transport:
                    last_rx_advance = now
                    rx_baseline = rx_count
                    baseline_transport = civ_t
                elif rx_count is not None and rx_count != rx_baseline:
                    last_rx_advance = now
                    rx_baseline = rx_count
                port_silent = (
                    last_rx_advance is not None
                    and now - last_rx_advance > _CIV_DATA_WATCHDOG_TIMEOUT
                )

                last_send = getattr(self._host, "_last_civ_send_monotonic", None)
                if last_send is None or last_send <= last:
                    first_unanswered_send = None
                elif first_unanswered_send is None or first_unanswered_send <= last:
                    first_unanswered_send = last_send
                unanswered = (
                    first_unanswered_send is not None
                    and now - first_unanswered_send > _CIV_DATA_WATCHDOG_TIMEOUT
                )

                payload_idle = now - last > _CIV_DATA_WATCHDOG_TIMEOUT
                stalled = payload_idle and (port_silent or unanswered)
                if payload_idle and not stalled:
                    if not quiet_logged:
                        logger.debug(
                            "civ-data-watchdog: quiet but alive "
                            "(payload idle %.1fs, port answering, nothing asked)",
                            now - last,
                        )
                        quiet_logged = True
                    continue
                quiet_logged = False

                if stalled:
                    if not recovering:
                        logged_rx = rx_count if rx_count is not None else -1
                        q_size = civ_t._packet_queue.qsize() if civ_t else -1
                        evidence = (
                            "port silent" if port_silent else "queries unanswered"
                        )
                        ages = []
                        for attr in (
                            "_ctrl_transport",
                            "_civ_transport",
                            "_audio_transport",
                        ):
                            heard = getattr(
                                getattr(self._host, attr, None),
                                "last_rx_monotonic",
                                None,
                            )
                            ages.append(
                                f"{now - heard:.1f}s"
                                if isinstance(heard, float)
                                else "none"
                            )
                        logger.warning(
                            "civ-data-watchdog: no CI-V data for %.1fs, "
                            "requesting data start "
                            "(transport rx_count=%d, queue=%d) %s; "
                            "last packet from the radio: control %s, "
                            "CI-V %s, audio %s ago",
                            now - last,
                            logged_rx,
                            q_size,
                            evidence,
                            *ages,
                        )
                        # The stall may be the radio refusing OUR session, not
                        # the stream: ask before the patient OpenClose window
                        # (MOR-3703). A renewal answered with the recorded
                        # reject means no amount of OpenClose patience will
                        # restart the CI-V stream — escalate to a re-login
                        # now. Anything else (OK, a late OK, no answer, a
                        # probe that could not be sent, or no live control
                        # session to ask at all) keeps the patience: a
                        # standby radio answers renewals while CI-V stays
                        # quiet and must never escalate on this probe.
                        self._host._civ_stream_ready = False
                        dead = await self._probe_control_session()
                        if dead == "reject":
                            logger.warning(
                                "civ-data-watchdog: control session dead "
                                "(reject) before the OpenClose patience, "
                                "requesting recovery now"
                            )
                            if self.request_recovery_now(
                                "control session dead: reject"
                            ):
                                return
                            # Refused (MOR-4558): never exit with nothing
                            # watching the link. Fall through to the patience
                            # window, whose deadline hands recovery off as for
                            # any stall.
                        recovering = True
                        self._host._civ_recovering = True
                        # The patience window starts at this stall tick's
                        # ``now``: a probe that ran and said nothing consumes
                        # part of the window, it never extends it.
                        recovery_start = now

                    elapsed_recovery = now - recovery_start
                    deadline = (
                        _SILENT_OPENCLOSE_DEADLINE
                        if port_silent
                        or self._soft_recovery_epoch == self._host._civ_epoch
                        else _OPENCLOSE_DEADLINE
                    )

                    if elapsed_recovery < deadline:
                        try:
                            await self._host._send_open_close(open_stream=True)
                        except (ConnectionError, TimeoutError, OSError) as exc:
                            logger.debug(
                                "civ-data-watchdog: open_close failed: %s",
                                exc,
                            )
                        except Exception:
                            logger.warning(
                                "civ-data-watchdog: unexpected error in open_close",
                                exc_info=True,
                            )
                    else:
                        # Patient OpenClose exhausted: hand recovery off to the
                        # unified lifecycle RECOVERING loop in a DETACHED task.
                        # The lifecycle owns the retry/backoff/exhaustion policy;
                        # this detector only triggers it once and re-arms in
                        # ``finally`` (#1217 invariants preserved in
                        # ``_watchdog_recover``).
                        logger.warning(
                            "civ-data-watchdog: OpenClose failed for %.1fs, "
                            "handing off to lifecycle recovery",
                            elapsed_recovery,
                        )
                        live = self._reconnect_task
                        if live is None or live.done():
                            self._spawn_recovery_task()
                        return
                else:
                    if recovering:
                        logger.info("civ-data-watchdog: CI-V data resumed")
                        recovering = False
                        self._host._civ_recovering = False
                        self._host._civ_stream_ready = True
        except asyncio.CancelledError:
            pass

    async def _probe_control_session(self) -> str | None:
        """Ask the radio whether the control session is still ours.

        Thin wrapper over :meth:`ControlPhaseRuntime.probe_control_session`
        for the data watchdog's stall path (MOR-3703). Without a live LAN
        control session — the same ``_ctrl_transport._udp_transport`` read
        the post-recovery re-arm uses — there is nothing to ask, so the
        verdict is ``None`` without a single await and the caller keeps its
        OpenClose patience unchanged. A probe that cannot be sent (dead
        control transport) or fails unexpectedly says nothing about the
        session either; it maps to ``None`` — the same verdict an
        unanswered renewal gets.
        """
        ctrl = getattr(self._host, "_ctrl_transport", None)
        if ctrl is None or getattr(ctrl, "_udp_transport", None) is None:
            return None
        try:
            return await self._host._control_phase.probe_control_session()
        except (ConnectionError, TimeoutError, OSError) as exc:
            logger.debug(
                "civ-data-watchdog: control session probe failed: %s",
                exc,
            )
            return None
        except Exception:
            logger.warning(
                "civ-data-watchdog: unexpected error probing the control session",
                exc_info=True,
            )
            return None

    def _spawn_recovery_task(
        self,
        *,
        full_reconnect_reason: str | None = None,
        preempt: asyncio.Task[None] | None = None,
    ) -> asyncio.Task[None]:
        """Create the detached recovery task and track it as ``_reconnect_task``.

        Single construction point for the watchdog hand-off and
        :meth:`request_recovery_now` (including the tail-preempt restart).
        """
        self._reconnect_task = asyncio.create_task(
            self._watchdog_recover(
                full_reconnect_reason=full_reconnect_reason, preempt=preempt
            ),
            name="civ-watchdog-recover",
        )
        if preempt is not None:
            self._pending_replacement = (self._reconnect_task, preempt)
        return self._reconnect_task

    def request_recovery_now(self, reason: str) -> bool:
        """Start the detached recovery now, unless one is already under way.

        A radio "session free" notice calls this from the datagram callback.
        It is a no-op unless the session is CONNECTED, no recovery is already
        flagged, and no recovery task is still running — with one exception: a
        notice that arrives while a live recovery has already re-established
        the session (``_conn_state`` CONNECTED again while the recorded task
        is past ``_force_cleanup_civ``, i.e. only in its tail) means the radio
        dropped the session AGAIN, so the tail gives way to a fresh recovery.
        Every ignored notice logs exactly one line carrying the reason.

        Returns whether a recovery was started (MOR-4558: the data watchdog
        keeps watching when its own escalation is refused).
        """
        if self._host._conn_state != RadioConnectionState.CONNECTED:
            logger.info(
                "civ-data-watchdog: notice ignored (%s): "
                "no session to recover (state=%s)",
                reason,
                self._host._conn_state.value,
            )
            return False
        live = self._reconnect_task
        if live is not None and not live.done():
            if (
                live is self._recovery_cleaned_task
                and self._host._conn_state == RadioConnectionState.CONNECTED
            ):
                logger.warning(
                    "civ-data-watchdog: %s during the recovery tail, "
                    "restarting the recovery",
                    reason,
                )
                self._spawn_recovery_task(full_reconnect_reason=reason, preempt=live)
                return True
            logger.info(
                "civ-data-watchdog: notice ignored (%s): "
                "a recovery is still re-establishing the session",
                reason,
            )
            return False
        if self._host._civ_recovering:
            logger.info(
                "civ-data-watchdog: notice ignored (%s): "
                "the data watchdog is already recovering",
                reason,
            )
            return False
        self._spawn_recovery_task(full_reconnect_reason=reason)
        return True

    async def _watchdog_recover(
        self,
        *,
        full_reconnect_reason: str | None = None,
        preempt: asyncio.Task[None] | None = None,
    ) -> None:
        """Detached recovery handoff: force_cleanup → lifecycle soft_reconnect.

        Runs outside the watchdog loop so the lifecycle's RECOVERING backoff
        sleeps survive the watchdog task exiting (#1217 invariant 1: detached
        execution — recovery is not cancelled by the very stall that triggered
        it).

        ``host.soft_reconnect()`` is the unified lifecycle RECOVERING loop and
        is the SINGLE owner of the retry/backoff/exhaustion policy now: it
        resumes the session while the radio may still hold it (otherwise
        ``_MAX_RECONNECTS`` attempts with ``_RECONNECT_BACKOFF``) and,
        on exhaustion, routes through CLOSING + full release (after which the
        control session is gone and re-arming below correctly no-ops).

        ``preempt`` is a tail-parked recovery run this task replaces: it is
        cancelled and awaited first, so the new run never starts its work
        while the old one is still unwinding (the lifecycle coalesces
        ``soft_reconnect()`` onto a shared task that is only cleared when the
        cancelled run finishes). The slot already holds the new task — the old
        run's ``finally`` only clears the slot when it still holds itself.

        Re-arms in ``finally`` after uncancelled recovery (#1217). A released
        control session has no stream to watch.
        """
        owner_stop_epoch = self._host._owner_stop_epoch
        escalate = full_reconnect_reason is not None or (
            self._soft_recovery_epoch is not None
            and self._soft_recovery_epoch == self._host._civ_epoch
        )
        self._soft_recovery_epoch = None
        cancelled = False
        try:
            if preempt is not None:
                # Mark the shared lifecycle run as superseded first, so
                # callers coalesced onto it (not the predecessor) get a
                # recoverable ConnectionError rather than a foreign cancel.
                self._host._session_lifecycle.supersede_recovery()
                preempt.cancel()
                await asyncio.gather(preempt, return_exceptions=True)
                pending = self._pending_replacement
                if pending is not None and pending[0] is asyncio.current_task():
                    self._pending_replacement = None
            transport = self._host._civ_transport
            async with release_managed_tx_before_retirement(
                self._host,
                transport,
                eligible=getattr(transport, "_udp_transport", None) is not None,
            ):
                await self._host._force_cleanup_civ()
            self._recovery_cleaned_task = asyncio.current_task()
            if escalate:
                if full_reconnect_reason is not None:
                    logger.warning(
                        "civ-data-watchdog: %s, escalating to full reconnect",
                        full_reconnect_reason,
                    )
                else:
                    logger.warning(
                        "civ-data-watchdog: soft reconnect restored no data, "
                        "escalating to full reconnect"
                    )
                await self._host._control_phase.release()
                # remote_id == 0 makes IcomTransport.reconnect fall back to a
                # full connect() with discovery.
                self._host._ctrl_transport.remote_id = 0
            await self._host.soft_reconnect()
            if not escalate:
                self._soft_recovery_epoch = self._host._civ_epoch
        except asyncio.CancelledError:
            cancelled = True
            raise
        except (ConnectionError, TimeoutError, OSError) as exc:
            logger.error(
                "civ-data-watchdog: lifecycle recovery failed (exhausted or "
                "transient); watchdog will re-arm if the session survives",
                exc_info=True,
            )
            self._hand_off_exhaustion_to_reconnect_loop(exc, owner_stop_epoch)
        except Exception:
            logger.error(
                "civ-data-watchdog: unexpected error in lifecycle recovery",
                exc_info=True,
            )
        finally:
            pending = self._pending_replacement
            if pending is not None and pending[0] is asyncio.current_task():
                self._pending_replacement = None
            if self._recovery_cleaned_task is asyncio.current_task():
                self._recovery_cleaned_task = None
            if cancelled:
                if self._reconnect_task is asyncio.current_task():
                    self._reconnect_task = None
            else:
                if self._host._conn_state == RadioConnectionState.CONNECTED:
                    # MOR-4558: this recovery is over. A soft reconnect onto a
                    # CI-V session the radio no longer serves (back from a
                    # power cycle) returns with ``_civ_recovering`` still set
                    # and no data; left set, it refuses the next stall's
                    # escalation as "already recovering". Readiness stays
                    # with ``_civ_stream_ready``, which only real data sets.
                    self._host._civ_recovering = False
                self._rearm_data_watchdog_after_recovery()

    def _hand_off_exhaustion_to_reconnect_loop(
        self, exc: Exception, owner_stop_epoch: int
    ) -> None:
        """Start the resident reconnect loop after lifecycle recovery exhausted.

        The exhaustion is the ``RigplaneConnectionError`` that
        ``CoreRadioSessionLifecycle._run_recover`` raises after its release.
        ``owner_stop_epoch`` is the host's ``_owner_stop_epoch`` when the
        recovery started; an owner stop since then starts no loop.
        """
        host = self._host
        if not isinstance(exc, ConnectionError):
            return
        if host._owner_stop_epoch != owner_stop_epoch:
            return
        if host._conn_state is not RadioConnectionState.DISCONNECTED:
            return
        if not getattr(host, "_auto_reconnect", False):
            return
        live = getattr(host, "_reconnect_task", None)
        if live is not None and not live.done():
            return
        host._conn_state = RadioConnectionState.RECONNECTING
        radio_reconnect._emit_reconnect_status(
            host,
            "reconnecting",
            attempt=1,
            next_retry_seconds=host._reconnect_delay,
        )
        host._reconnect_task = asyncio.create_task(host._reconnect_loop())

    def _rearm_data_watchdog_after_recovery(self) -> None:
        """Re-arm the CI-V data watchdog after a detached recovery attempt.

        The recovery handoff runs as ``self._reconnect_task``; once it
        finishes, clear that handle and start a fresh watchdog so the next
        stall is detected and escalated again.  ``start_data_watchdog`` is a
        no-op when a healthy watchdog was already re-armed by a successful
        ``soft_reconnect``/``connect``, so this is safe to call unconditionally.

        A released control session prevents re-arming.
        """
        current = asyncio.current_task()
        if self._reconnect_task is current:
            self._reconnect_task = None
        ctrl = getattr(self._host, "_ctrl_transport", None)
        ctrl_alive = bool(ctrl and getattr(ctrl, "_udp_transport", None) is not None)
        if not ctrl_alive:
            return
        try:
            self.start_data_watchdog()
        except Exception:
            logger.debug(
                "civ-data-watchdog: re-arm after recovery failed",
                exc_info=True,
            )

    def _ensure_civ_runtime(self) -> None:
        """Ensure CI-V transport exists (tests may bypass connect())."""
        if self._host._civ_transport is None:
            raise ConnectionError("Not connected to radio")

    # ------------------------------------------------------------------
    # CI-V RX loop + routing (from mixin)
    # ------------------------------------------------------------------

    def _is_scope_chunk_packet(self, pkt: bytes) -> bool:
        """Return True when a UDP packet carries only scope chunk CI-V frame(s)."""
        if len(pkt) <= CIV_HEADER_SIZE:
            return False
        payload = pkt[CIV_HEADER_SIZE:]
        saw_frame = False
        for frame_bytes in iter_civ_frames(payload):
            saw_frame = True
            try:
                frame = parse_civ_frame(frame_bytes)
            except ValueError:
                return False
            if not (
                frame.command == 0x27 and frame.sub == 0x00 and len(frame.data) >= 3
            ):
                return False
        return saw_frame

    def _shed_scope_backlog(self, packets: list[bytes]) -> list[bytes]:
        """Drop stale scope-only packets when RX backlog gets dangerously large.

        Preserve all non-scope packets and keep only the newest scope packets.
        This intentionally favors control/state freshness over perfectly complete
        scope frames under overload conditions.
        """
        if len(packets) < _SCOPE_BACKLOG_SHED_THRESHOLD:
            return packets

        scope_packets: list[bytes] = []
        non_scope_packets: list[bytes] = []
        for pkt in packets:
            if self._is_scope_chunk_packet(pkt):
                scope_packets.append(pkt)
            else:
                non_scope_packets.append(pkt)

        if len(scope_packets) <= _SCOPE_BACKLOG_KEEP_LATEST:
            return packets

        kept_scope = scope_packets[-_SCOPE_BACKLOG_KEEP_LATEST:]
        dropped = len(scope_packets) - len(kept_scope)
        logger.warning(
            "civ-rx: shedding %d stale scope packet(s) under backlog pressure "
            "(batch=%d, kept_scope=%d, non_scope=%d)",
            dropped,
            len(packets),
            len(kept_scope),
            len(non_scope_packets),
        )
        return non_scope_packets + kept_scope

    async def _civ_rx_loop(
        self,
        *,
        source_generation: int,
        store_provider_generation: int,
    ) -> None:
        """Continuously consume CI-V transport packets and route events."""
        assert self._host._civ_transport is not None
        self._active_rx_source_generation = source_generation
        if source_generation == self._host._civ_epoch:
            self._host._last_civ_data_received = time.monotonic()
        try:
            while self._host._civ_transport is not None:
                receiving_transport = self._host._civ_transport
                try:
                    packet = await receiving_transport.receive_packet(timeout=0.2)
                except asyncio.TimeoutError:
                    self._cleanup_stale_civ_waiters()
                    continue

                packets = [packet]
                queue = getattr(receiving_transport, "_packet_queue", None)
                if queue is not None:
                    while not queue.empty():
                        try:
                            packets.append(queue.get_nowait())
                        except asyncio.QueueEmpty:
                            break

                packets = self._shed_scope_backlog(packets)

                for pkt in packets:
                    if len(pkt) <= CIV_HEADER_SIZE:
                        continue
                    if source_generation == self._host._civ_epoch:
                        self._host._last_civ_data_received = time.monotonic()
                        self._soft_recovery_epoch = None
                        if not getattr(
                            receiving_transport, "ingress_reanchoring", False
                        ):
                            self._host._civ_stream_ready = True
                        self._host._civ_recovering = False
                    payload = pkt[CIV_HEADER_SIZE:]
                    frames: list[tuple[bytes, CivFrame]] = []
                    for frame_bytes in iter_civ_frames(payload):
                        try:
                            frames.append((frame_bytes, parse_civ_frame(frame_bytes)))
                        except ValueError:
                            continue
                    now = time.monotonic()
                    lifetime = self._ptt_reply_ledger.lifetime
                    cache = self._ptt_reply_packets
                    for raw, received in tuple(cache.items()):
                        if now - received > lifetime:
                            del cache[raw]
                    if isinstance(receiving_transport, IcomTransport) and any(
                        is_directed_ptt_reply(f, self._host._radio_addr)
                        or self.write_outcomes.is_reply(f)
                        for _, f in frames
                    ):
                        if pkt in cache:
                            continue
                        cache[pkt] = now
                    for frame_bytes, frame in frames:
                        self._remember_raw_received_frame_bytes(frame, frame_bytes)
                        self.deliver_raw_civ(frame_bytes)
                        try:
                            response_kwargs: dict[str, Any] = {}
                            if isinstance(pkt, SerialResponse):
                                response_kwargs["record_response"] = pkt.record_response
                                response_kwargs["record_refusal"] = pkt.record_refusal
                            await self._route_civ_frame(
                                frame,
                                generation=source_generation,
                                store_provider_generation=store_provider_generation,
                                **response_kwargs,
                            )
                        except Exception:
                            logger.exception(
                                "Unhandled exception while routing CI-V frame"
                            )
                self._cleanup_stale_civ_waiters()
        except asyncio.CancelledError:
            pass
        finally:
            if self._active_rx_source_generation == source_generation:
                self._active_rx_source_generation = None

    async def _route_civ_frame(
        self,
        frame: CivFrame,
        *,
        generation: int,
        store_provider_generation: int | None = None,
        record_response: Callable[[], None] | None = None,
        record_refusal: Callable[[float, float], None] | None = None,
    ) -> None:
        """Route one parsed CI-V frame into command/scope event paths."""
        if generation != self._host._civ_epoch:
            # MOR-6189: a frame of a replaced CI-V session settles nothing.
            # The ledger forgot that session's debt when the generation
            # advanced (``advance_generation``), so this answer has no debt
            # left to pay -- and taken here it would pay the oldest read of
            # the NEW session, a stale "PTT off" answer confirming a release.
            return
        if frame.from_addr != self._host._radio_addr:
            return
        if frame.to_addr not in (CONTROLLER_ADDR, 0x00):
            return
        if frame.command != 0x27:
            logger.debug(
                "civ-rx: cmd=0x%02X sub=0x%02X to=0x%02X data=%s",
                frame.command,
                frame.sub or 0,
                frame.to_addr,
                frame.data.hex() if frame.data else "",
            )

        if frame.command == 0x27 and frame.sub == 0x00 and len(frame.data) >= 3:
            receiver = frame.data[0]
            self._host._scope_activity_event.set()
            scope_frame = self._host._scope_assembler.feed(frame.data[1:], receiver)
            if scope_frame is not None:
                self._stamp_liveness()
                self.reply_health.end_refusals()
                self._publish_scope_mode_observation(
                    scope_frame, receiver=receiver, frame=frame
                )
                self._publish_scope_span_observation(
                    scope_frame, receiver=receiver, frame=frame
                )
                self._publish_scope_frame(scope_frame)
            return

        previous_frame_stamp = self._host.last_valid_frame_monotonic
        is_ack_or_nak = frame.command in (0xFB, 0xFA)
        counts_as_reply = (
            frame.to_addr == CONTROLLER_ADDR
            and (
                store_provider_generation is None
                or store_provider_generation
                == self._host._state_store.provider_generation
            )
            and (not is_ack_or_nak or (frame.sub is None and not frame.data))
        )
        if counts_as_reply:
            self.reply_health.record_reply(time.monotonic())
        if record_response is None:
            # A LAN packet carries no serial session credit of its own.
            record_response = self.reply_health.record_response
            record_refusal = self.reply_health.record_refusal

        self._host._civ_request_tracker.expire_ack_sinks(
            answer_window=self._host._civ_get_timeout
        )
        outcome_keys: tuple[_FieldKey, ...] = ()
        with _outcome_errors_logged():
            outcome_keys = self.write_outcomes.note_frame(frame)
        transport = self._host._civ_transport
        if not is_ack_or_nak and self._host._civ_request_tracker.resolve_write_echo(
            frame,
            generation=generation,
            ordered_ingress=transport is not None and transport.ordered_ingress is True,
        ):
            logger.debug(
                "civ-rx: write confirmed by echo cmd=0x%02X sub=0x%02X",
                frame.command,
                frame.sub or 0,
            )
            self._update_state_cache_from_frame(
                frame,
                write_echo=True,
                source_generation=generation,
                store_provider_generation=store_provider_generation,
                record_response=record_response,
            )
            with _outcome_errors_logged():
                self.write_outcomes.settle(outcome_keys)
            if (
                counts_as_reply
                and self._host.last_valid_frame_monotonic == previous_frame_stamp
            ):
                self._notify_change("liveness", {})
            return

        if is_directed_ptt_reply(frame, self._host._radio_addr):
            self._ptt_reply_ledger.note_reply(frame)

        if frame.command == 0xFB:
            event = CivEvent(type=CivEventType.ACK, frame=frame)
        elif frame.command == 0xFA:
            event = CivEvent(type=CivEventType.NAK, frame=frame)
        else:
            event = CivEvent(type=CivEventType.RESPONSE, frame=frame)
            self._update_state_cache_from_frame(
                frame,
                source_generation=generation,
                store_provider_generation=store_provider_generation,
                record_response=record_response,
            )
        if event.type is CivEventType.ACK and frame.sub is None and not frame.data:
            record_response()
        elif (
            event.type is CivEventType.NAK
            and counts_as_reply
            and record_refusal is not None
        ):
            record_refusal(time.monotonic(), self._host._civ_get_timeout)
        claimed: _CivDataTransaction | None = None
        transport = self._host._civ_transport
        if self._host._civ_request_tracker.resolve(
            event,
            generation=generation,
            # MOR-4209: the transport's typed ingress-order contract; a test
            # double without it (e.g. a mock) reads as unordered.
            ordered_ingress=transport is not None and transport.ordered_ingress is True,
        ):
            claimed = self._claim_civ_data_transaction(event)
        if event.type is CivEventType.NAK:
            self._record_refused_reads()
        with _outcome_errors_logged():
            self.write_outcomes.settle(outcome_keys)
        if event.type is CivEventType.RESPONSE and not isinstance(
            claimed.owner if claimed is not None else None, _AuthoritativePttRead
        ):
            self._emit_authoritative_ptt(
                frame,
                source_generation=(
                    generation
                    if self._active_rx_source_generation is None
                    else self._active_rx_source_generation
                ),
            )
        if (
            counts_as_reply
            and self._host.last_valid_frame_monotonic == previous_frame_stamp
        ):
            self._notify_change("liveness", {})

    def _emit_authoritative_ptt(
        self,
        frame: CivFrame,
        *,
        source_generation: int,
        expected: _AuthoritativePttRead | None = None,
    ) -> bool:
        """Publish only exact, generation-bound CI-V PTT state responses."""
        observer = self._ptt_observer
        provider_generation = self._ptt_observer_provider_generation
        if (
            (expected is not None and not self._ptt_read_is_current(expected))
            or observer is None
            or provider_generation is None
            or source_generation != self._ptt_observer_civ_generation
            or source_generation != self._host._civ_epoch
            or frame.command != 0x1C
            or frame.sub != 0x00
            or len(frame.data) != 1
            or frame.data[0] not in (0x00, 0x01)
        ):
            return False
        self._ptt_observation_seq += 1
        observation = ProviderPttObservation(
            value=RadioTx.ON if frame.data[0] else RadioTx.OFF,
            provider_generation=provider_generation,
            ptt_observation_seq=self._ptt_observation_seq,
            observed_at_monotonic=time.monotonic(),
        )
        try:
            observer(observation)
        except (Exception, asyncio.CancelledError):  # noqa: BLE001
            logger.exception("Authoritative PTT observer raised")
            return False
        return True

    def deliver_raw_civ(self, frame_bytes: bytes) -> None:
        """Forward a raw inbound CI-V frame to registered raw-pipe listeners.

        Supports the Hamlib A1 transparent-bridge seam (MOR-164): listeners get
        the exact on-wire bytes (including bare ACK frames such as
        ``FE FE E0 98 FB FD``). Only frames from this radio addressed to the
        controller are delivered; unsolicited transceive broadcasts
        (``to_addr == 0x00``) are filtered out so they cannot pollute a
        Hamlib-owned byte stream.
        """
        listeners = self._host._raw_civ_listeners
        if not listeners:
            return
        # CI-V frame layout: FE FE <to_addr> <from_addr> <cmd> ... FD
        if len(frame_bytes) < 5 or frame_bytes[3] != self._host._radio_addr:
            return
        if frame_bytes[2] != CONTROLLER_ADDR:  # drops transceive broadcasts (0x00)
            return
        raw = bytes(frame_bytes)
        for listener in list(listeners):
            try:
                listener(raw)
            except Exception:  # noqa: BLE001 — isolate listener failures
                logger.exception("Raw CI-V listener raised")

    def _update_state_cache_from_frame(
        self,
        frame: CivFrame,
        *,
        write_echo: bool = False,
        source_generation: int | None = None,
        store_provider_generation: int | None = None,
        record_response: Callable[[], None] | None = None,
    ) -> None:
        """Best-effort update of state cache from an incoming CI-V frame."""
        self._apply_state_store_observations(
            frame,
            write_echo=write_echo,
            generation=(
                self._host._state_store.provider_generation
                if store_provider_generation is None
                else store_provider_generation
            ),
            record_response=record_response,
        )
        if (
            write_echo
            and frame.command == 0x1C
            and frame.sub == 0x00
            and frame.data == b"\x00"
        ):
            # MOR-7035: nor does the echo of a PTT-off clear the mirrors below:
            # they never age, so receive would stand for good.
            return

        host = self._host
        _rs = getattr(host, "_radio_state", None)
        _rx = None
        if _rs is not None:
            if frame.receiver is not None:
                _rx_name = "MAIN" if frame.receiver == 0x00 else "SUB"
            else:
                _rx_name = _rs.active
            _rx = _rs.receiver(_rx_name)
        try:
            if self._plain_frame_names_no_receiver(frame):
                pass  # the cache is MAIN's
            elif frame.command in (0x03, 0x00):
                # Frequency: 0x03 = response to GET, 0x00 = unsolicited (e.g. VFO knob)
                if len(frame.data) != _FREQ_BCD_LEN:
                    # Truncated/partial freq frame (flaky serial). Skip quietly
                    # so the 5-byte BCD decoder never sees a short payload.
                    logger.debug(
                        "civ-rx: skipping short freq frame cmd=0x%02x len=%d",
                        frame.command,
                        len(frame.data),
                    )
                else:
                    receiver_id, _ = self._receiver_context(frame)
                    if self._operating_frequency_path(frame) == self._freq_mode_path(
                        receiver_id=receiver_id, name="freq_hz"
                    ):
                        freq = parse_frequency_response(frame)
                        host._state_cache.update_freq(freq)
            elif frame.command in (0x04, 0x01):
                mode_name, filt = self._mode_status(frame)
                host._state_cache.update_mode(mode_name, filt)
                if mode_name == UNKNOWN_STATUS:
                    # The legacy typed Mode getter can only replay known modes.
                    host._state_cache.invalidate_mode()
                if filt is not None:
                    host._filter_width = filt
            elif frame.command == 0x1C and frame.sub == 0x00 and frame.data:
                host._state_cache.update_ptt(bool(frame.data[0]))
            elif frame.command == 0x18 and frame.data and len(frame.data) == 1:
                # Power status response (0x18): 0x00=off, 0x01=on
                power_on = bool(frame.data[0])
                host._state_cache.update_powerstat(power_on)
                if _rs is not None:
                    _rs.power_on = power_on
                self._notify_change("powerstat_changed", {"power_on": power_on})
            elif frame.command == 0x12:
                # Antenna select / RX-ANT state (plain CI-V): 0x12 0x00/0x01.
                # The RadioState mirror write (tx_antenna / rx_antenna_1/2) was
                # migrated to the StateStore observation pipeline (MOR-462);
                # ``_observations_from_frame`` is the source of truth and reuses
                # the identical sub→TX-antenna and data-byte→RX-ANT decode. This
                # command is NOT safe to poll, so the fields are ingress-gated.
                pass
            elif frame.command == 0x16:
                data = frame.data
                sub = frame.sub or 0
                # preamp (0x02) and agc (0x12) are now observation-backed
                # (MOR-437); their legacy RadioState mirror was removed here.
                if data and sub == 0x22 and _rx is not None:
                    # NB on/off (plain CI-V)
                    _rx.nb = bool(data[0])
                    self._notify_change("nb_changed", {"on": bool(data[0])})
                elif data and sub == 0x40 and _rx is not None:
                    # NR on/off (plain CI-V)
                    _rx.nr = bool(data[0])
                    self._notify_change("nr_changed", {"on": bool(data[0])})
                elif data and sub == 0x32:
                    host._state_cache.filter_width = ((data[0] >> 4) & 0x0F) * 10 + (
                        data[0] & 0x0F
                    )
                elif data and sub == 0x65:
                    self._notify_change("ipplus_changed", {"on": bool(data[0])})
            elif (
                frame.command == 0x1A
                and frame.sub == 0x03
                and frame.data
                and _rx is not None
            ):
                # filter_width RadioState mirror is now observation-backed
                # (MOR-437); only the private executor _state_cache fallback
                # (main receiver) is kept here, reusing the identical decode.
                # MOR-2823: a fixed-width mode's answer decodes to a raw
                # index, not Hz (MOR-2503) — skip it exactly as
                # ``_observations_from_frame`` does, so the cache keeps the
                # last decoded value instead of a raw index that rigctld
                # ``\m`` would map through its passband table.
                if not self._fixed_filter_width_mode(frame) and frame.receiver in (
                    None,
                    0x00,
                ):
                    host._state_cache.filter_width = self._decode_filter_width(frame)
            elif frame.command == 0x07 and frame.data and len(frame.data) >= 2:
                sub07 = frame.data[0]
                val07 = frame.data[1]
                if sub07 == 0xD2 and val07 in (0, 1):
                    # MOR-3591: only a well-formed selector establishes the
                    # selection; ignored while a receiver select is in flight.
                    host._record_selection("SUB" if val07 else "MAIN")
                elif sub07 == 0xC2:
                    host._state_cache.dual_watch = bool(val07)
                    self._notify_change("dual_watch_changed", {"on": bool(val07)})
            elif frame.command == 0x21:
                if frame.sub == 0x00 and len(frame.data) >= 3:
                    from rigplane.commands import parse_rit_frequency_response

                    hz = parse_rit_frequency_response(frame.data)
                    self._notify_change("rit_freq_changed", {"hz": hz})
                elif frame.sub == 0x01 and frame.data:
                    self._notify_change("rit_changed", {"on": bool(frame.data[0])})
                elif frame.sub == 0x02 and frame.data:
                    self._notify_change("rit_tx_changed", {"on": bool(frame.data[0])})
            elif frame.command == 0x0E and frame.data:
                # Only 0x00 (stop) and 0x01-0x23 (start variants) change scan state.
                # 0xA1-0xA7 (ΔF span) and 0xD0-0xD3 (resume mode) are config-only.
                sub_0e = frame.data[0]
                if sub_0e <= 0x23:
                    self._notify_change("scanning_changed", {"on": bool(sub_0e)})
            elif frame.command == 0x10 and frame.data:
                b = frame.data[0]
                step = ((b >> 4) & 0x0F) * 10 + (b & 0x0F)
                self._notify_change("tuning_step_changed", {"step": step})
        except (ValueError, IndexError, KeyError, AttributeError, TypeError) as exc:
            logger.debug("civ-rx: cache update failed: %s", exc)
        except Exception:
            logger.warning("civ-rx: unexpected error in cache update", exc_info=True)
        self._update_radio_state_from_frame(frame)

    def _update_radio_state_from_frame(self, frame: CivFrame) -> None:
        """Mirror confirmed observations into legacy RadioState compatibility.

        ``StateStore.apply(...)`` is the canonical semantic write path. These
        handlers remain only as compatibility shims for MOR-341/MOR-347 until
        Web and other consumers stop reading mutable ``RadioState`` directly.
        """
        rs: "RadioState | None" = getattr(self._host, "_radio_state", None)
        if rs is None:
            return
        try:
            if frame.receiver is not None:
                rx_name = "MAIN" if frame.receiver == 0x00 else "SUB"
            else:
                rx_name = rs.active
            rx = rs.receiver(rx_name)

            handler = self._RADIO_STATE_HANDLERS.get(frame.command)
            if handler is not None:
                self._record_state_diagnostic(
                    "direct_state_write",
                    "civ_rx",
                    command=f"0x{frame.command:02x}",
                    sub=None if frame.sub is None else f"0x{frame.sub:02x}",
                    receiver=rx_name,
                    field_family=_CIV_STATE_FIELD_FAMILIES.get(
                        frame.command, "unknown"
                    ),
                )
                handler(self, frame, rx, rs)

        except (ValueError, IndexError, KeyError, AttributeError, TypeError) as exc:
            logger.debug(
                "civ-rx: state update failed for cmd=0x%02x sub=0x%02x: %s",
                frame.command or 0,
                frame.sub or 0,
                exc,
            )
        except Exception:
            logger.warning("civ-rx: unexpected error in state update", exc_info=True)

    def _apply_state_store_observations(
        self,
        frame: CivFrame,
        *,
        write_echo: bool = False,
        generation: int | None = None,
        record_response: Callable[[], None] | None = None,
    ) -> None:
        """Project supported CI-V ingress fields into the runtime StateStore."""

        store_provider_generation = (
            self._host._state_store.provider_generation
            if generation is None
            else generation
        )
        if frame.command == 0x19 and frame.sub == 0x00:
            # Identity answers establish link liveness, but remain excluded
            # from StateStore startup/power inference (MOR-3071).
            if (
                len(frame.data) in (1, 2)
                and store_provider_generation
                == self._host._state_store.provider_generation
            ):
                if record_response is not None:
                    record_response()
                self._stamp_liveness(notify=True)
            return
        try:
            observations, decoded = self._decode_state_frame(frame)
        except (ValueError, IndexError, KeyError, AttributeError, TypeError) as exc:
            logger.debug(
                "civ-rx: observation decode failed for cmd=0x%02x sub=0x%02x: %s",
                frame.command,
                frame.sub or 0,
                exc,
            )
            return
        except Exception:
            logger.warning(
                "civ-rx: unexpected observation decode error for cmd=0x%02x sub=0x%02x",
                frame.command,
                frame.sub or 0,
                exc_info=True,
            )
            return

        # A PTT readback is a single 0x00/0x01 byte; the projection above keeps
        # its legacy tolerance for longer payloads, but they carry no
        # radio-originated information to credit.
        malformed_ptt = (
            frame.command == 0x1C
            and frame.sub == 0x00
            and frame.data not in (b"\x00", b"\x01")
        )
        if (
            write_echo
            and frame.command == 0x1C
            and frame.sub == 0x00
            and frame.data == b"\x00"
        ):
            # MOR-7035: the echo of a PTT-off says that the OFF arrived, not
            # that the radio obeyed. TX stands until the radio's own answer,
            # as on a radio that confirms with FB. The echo of an ON stays:
            # it may set TX at once.
            observations = ()
        qualifies_liveness = (
            not malformed_ptt
            and decoded
            and store_provider_generation == self._host._state_store.provider_generation
        )
        if qualifies_liveness:
            if record_response is not None:
                record_response()
            self._stamp_liveness(notify=not observations)
        watch = self._commanded_memory()
        if (
            watch is not None
            and store_provider_generation == self._host._state_store.provider_generation
            and watch.left_the_channel(frame)
        ):
            self._host._forget_commanded_tuning_state()
        observations = tuple(
            _replace_dataclass(
                observation,
                source=(
                    _replace_dataclass(observation.source, source="write_echo")
                    if write_echo
                    else observation.source
                ),
                provider_generation=store_provider_generation,
            )
            for observation in observations
        )
        fallback = self._selected_read_fallback()
        if fallback is not None and observations and not write_echo:
            # MOR-5004: label which plain read answered, replies only.
            fallback.note_reply(frame, observations, matches=_field_paths_match)

        if (
            frame.command in (0x00, 0x01, 0x03, 0x04, 0x25, 0x26)
            and self._vfo_readback() == "selected_unselected"
            # The relative pair is MAIN's: SUB's dial goes the common way.
            and not any(item.path.receiver_id == "1" for item in observations)
        ):
            changeset = self._host._state_store.apply_relative_vfo_observations(
                observations,
                generation=store_provider_generation,
            )
            self._record_scheduler_results_for_changeset(changeset)
            notified = self._notify_state_store_changed(changeset)
            if qualifies_liveness and not notified:
                self._notify_change("liveness", {})
            return

        if frame.command == 0x18 and len(frame.data) == 1:
            # Explicit power truth (a 0x18 readback): it overrides the
            # retained last-commanded power state. The power command's
            # acknowledgement never competes with it — ``_route_civ_frame``
            # turns 0xFB/0xFA into ACK/NAK events and they never reach
            # this function (the request tracker resolves only after
            # routing).
            self._host._last_commanded_powerstat = None
        elif self._host._profile.infers_power_on_from_liveness:
            # MOR-2544: the profile declares power control but no power-status
            # query, so a decoded frame from the radio is itself the power
            # evidence — a powered-off radio answers nothing. A response
            # that reaches this point re-stamps ``power_on=True`` whenever
            # ``_inferred_power_on_due`` says so (the relative-VFO early
            # return above — 0x00/0x01/0x03/0x04/0x25/0x26 on
            # ``selected_unselected`` profiles such as IC-7300/IC-705 —
            # observes no power and clears no retained command) so the
            # 30 s fallback TTL never decays it while answers keep
            # arriving at least once per half TTL. 0x18 readbacks are
            # excluded: they
            # carry the explicit truth and must not be clobbered. A fresh
            # answer here also overrides the retained last-commanded power
            # state. The observation is appended after the
            # generation-stamping loop above, so it is stamped explicitly
            # with the same ``store_provider_generation`` — it cannot join
            # that tuple because the relative-VFO early return routes it
            # through ``apply_relative_vfo_observations``, which stages
            # only its retention paths and would silently drop this global
            # observation.
            self._host._last_commanded_powerstat = None
            if self._inferred_power_on_due(generation=store_provider_generation):
                observations = observations + (
                    _replace_dataclass(
                        self._observation(
                            _POWER_ON_PATH,
                            True,
                            frame=frame,
                        ),
                        provider_generation=store_provider_generation,
                    ),
                )

        if frame.command == 0x0F and len(observations) > 1:
            # MOR-7029: one 0F reply carries the split and repeater-shift
            # halves of a single reading (plus an occasional power-on
            # re-stamp). Applying them one by one notifies between the
            # two: with split ON and a fresh simplex reading, a DUP-
            # reply first publishes split OFF, combines it with the old
            # simplex reading and publishes RX as the known transmit
            # frequency, and only the shift half corrects it afterwards.
            # One batch, one notification.
            pending: list[Observation] = []
            for observation in observations:
                try:
                    self.flush_due_meter_observations(
                        now=observation.timestamp_monotonic
                    )
                    if self._record_coalesced_meter_observation(observation):
                        continue
                    pending.append(observation)
                except Exception:
                    logger.warning(
                        "civ-rx: state-store apply failed for %s",
                        observation.path,
                        exc_info=True,
                    )
            try:
                changeset = self._host._state_store.apply_batch(tuple(pending))
                for observation in pending:
                    self._record_scheduler_result_for_observation(
                        observation,
                        changeset,
                    )
                self._notify_state_store_changed(changeset)
            except Exception:
                logger.warning(
                    "civ-rx: state-store batch apply failed for 0x0F",
                    exc_info=True,
                )
            return

        for observation in observations:
            try:
                self.flush_due_meter_observations(now=observation.timestamp_monotonic)
                if self._record_coalesced_meter_observation(observation):
                    continue
                changeset = self._host._state_store.apply(observation)
                self._record_scheduler_result_for_observation(
                    observation,
                    changeset,
                )
                self._notify_state_store_changed(changeset)
            except Exception:
                logger.warning(
                    "civ-rx: state-store apply failed for %s",
                    observation.path,
                    exc_info=True,
                )

    def _inferred_power_on_due(self, *, generation: int) -> bool:
        """Whether this answer must re-stamp the liveness-inferred ``power_on``.

        MOR-4211: the re-stamp only keeps the field from decaying, so an
        answer skips it while the store already holds a FRESH ``True`` of
        this provider generation stamped less than half its TTL ago.
        """

        try:
            field = self._host._state_store.field(_POWER_ON_PATH)
        except KeyError:
            return True
        if (
            field.value is not True
            or field.freshness is not FreshnessState.FRESH
            or field.provider_generation != generation
            or field.max_age is None
        ):
            return True
        return time.monotonic() - field.last_observed_monotonic >= field.max_age / 2

    def _record_coalesced_meter_observation(self, observation: Observation) -> bool:
        if observation.path.family.value != "meters":
            return False
        scheduler = getattr(self._host, "_acquisition_scheduler", None)
        if not isinstance(scheduler, AcquisitionScheduler):
            return False
        profile = getattr(scheduler, "_profile", None)
        if profile is None:
            return False
        policy = profile.policy_for(
            _profile_path_for_observation(profile, observation.path)
        )
        if policy.meter_coalescing is None:
            return False
        coalescer = getattr(self._host, "_meter_observation_coalescer", None)
        if not isinstance(coalescer, MeterObservationCoalescer):
            return False
        # MOR-334 (s_meter stuck-low, 3rd attempt): apply-unless-rapid-burst.
        #
        # ``flush_due`` only releases a path once its *latest* pending sample has
        # aged past the coalescing window, and the post-record flush below runs
        # with ``now`` equal to this sample's own timestamp — so the latest
        # sample is never due on its own arrival and stays held in the coalescer
        # until a *later* sample bypasses it. Coalescing must therefore apply
        # ONLY to genuine sub-window bursts; a sample that arrives more than one
        # coalescing window after the stored value must land immediately so the
        # public S-meter tracks the live reading and never decays to ``stale``
        # (which floors to S0 on the LCD layout via ``rx.sMeter ?? -54``).
        #
        # The previous attempt gated this on the freshness *TTL*
        # (``_state_store_value_is_fresh``). That conflated two unrelated
        # timescales: with the meter TTL now raised above the ~1/s live
        # inter-arrival interval (so the field stays FRESH between arrivals),
        # a TTL-based gate treats every ~1s-apart sample as a "fresh burst" and
        # coalesces it — re-introducing the stuck-low lag. Discriminate bursts
        # by the coalescing *window* instead: only samples within one window of
        # the stored value's own observation are throttled.
        if not self._store_value_within_coalescing_window(
            observation.path,
            now=observation.timestamp_monotonic,
            window=policy.meter_coalescing.window_seconds,
        ):
            changeset = self._host._state_store.apply(observation)
            self._record_scheduler_result_for_observation(observation, changeset)
            self._notify_state_store_changed(changeset)
            return True
        coalescer.record(observation, policy.meter_coalescing)
        self._record_state_diagnostic(
            "meter_coalescing",
            "civ_rx.coalescer",
            **coalescer.diagnostics(),
        )
        self.flush_due_meter_observations(now=observation.timestamp_monotonic)
        return True

    def _store_value_within_coalescing_window(
        self, path: FieldPath, *, now: float, window: float
    ) -> bool:
        """Return True only if the stored value for ``path`` is a rapid burst.

        "Rapid burst" means the store's current value for this path was observed
        within one coalescing ``window`` of ``now`` (this sample's timestamp).
        Such sub-window samples are throttled by the coalescer; anything older
        (the common ~1/s live-meter case) must apply immediately so the value
        tracks the radio and the field never decays to ``stale``.

        Discriminating on the observation timestamp (not the freshness state)
        decouples burst-throttling from the freshness TTL, so the TTL can exceed
        the live inter-arrival interval without turning every arrival into a
        coalesced "burst".
        """
        try:
            field = self._host._state_store.field(path)
        except KeyError:
            return False
        return now - field.last_observed_monotonic < window

    def flush_due_meter_observations(
        self, *, now: float | None = None
    ) -> ChangeSet | None:
        coalescer = getattr(self._host, "_meter_observation_coalescer", None)
        if not isinstance(coalescer, MeterObservationCoalescer):
            return None
        timestamp = time.monotonic() if now is None else now
        changeset = coalescer.flush_due(self._host._state_store, now=timestamp)
        if changeset is None:
            return None
        self._record_scheduler_results_for_changeset(changeset)
        self._record_state_diagnostic(
            "meter_coalescing",
            "civ_rx.coalescer",
            **coalescer.diagnostics(),
        )
        self._notify_state_store_changed(changeset)
        return changeset

    def _record_scheduler_result_for_observation(
        self,
        observation: Observation,
        changeset: ChangeSet,
    ) -> None:
        if observation.source.source == "write_echo":
            return
        scheduler = getattr(self._host, "_acquisition_scheduler", None)
        if not isinstance(scheduler, AcquisitionScheduler):
            return
        # MOR-4058: any accepted answer ends a refusal, requested or not.
        scheduler.end_refusals(
            path
            for path in scheduler.refused_paths()
            if _field_paths_match(path, observation.path)
        )
        for request in scheduler.pending_requests():
            matched_paths = tuple(
                path
                for path in request.paths
                if _field_paths_match(path, observation.path)
            )
            if not matched_paths:
                continue
            matched = _replace_dataclass(request, paths=matched_paths)
            # Path equality alone would credit this request from a frame that
            # was already on the wire before the request's own send.
            if not scheduler.may_credit(
                matched,
                observation_timestamp=observation.timestamp_monotonic,
            ):
                continue
            scheduler.record_acquisition_result(
                matched,
                _changeset_for_request_paths(
                    changeset,
                    observed_path=observation.path,
                    request_paths=matched_paths,
                ),
            )
            self._record_state_diagnostic(
                "acquisition_result",
                "civ_rx.scheduler",
                request_id=request.id,
                paths=[str(path) for path in matched_paths],
                changed=bool(changeset.changes),
            )

    def _record_refused_reads(self) -> None:
        """Tell the acquisition scheduler which declared reads were refused.

        MOR-4058: a refusal retired a fire-and-forget read's sink
        (``CivRequestTracker.take_refused_reads``). Every declared path whose
        query goes out under that read's request key is refused; the
        scheduler records it as a terminal answer for both polling seats.

        A refusal no installed scheduler — or no declared path — can take
        is re-queued on the tracker instead of dropped (MOR-4384), so the
        record of which read the radio refused survives for the owner.
        MOR-4063: the identity is matched under the DISPATCHED receiver —
        every selector the read could have gone out with — because the
        scope receiver can change between the send and the FA.
        """
        tracker = self._host._civ_request_tracker
        refused = tracker.take_refused_reads()
        if not refused:
            return
        scheduler = getattr(self._host, "_acquisition_scheduler", None)
        if not isinstance(scheduler, AcquisitionScheduler):
            # No consumer to hand them to: keep the record for the owner
            # instead of dropping it (MOR-4384). The take above still
            # ran, so spies on ``take_refused_reads`` keep seeing the
            # handoff.
            tracker.restore_refused_reads(refused)
            return
        profile = self._host._profile
        resolve = acquisition_query_resolver_for_profile(
            profile, transport=control_transport_of(self._host)
        )
        # MOR-4063: a scope read goes out under the receiver selected at
        # DISPATCH time, and the operator can flip that selection before the
        # refusal lands. The refusal identity carries the dispatched
        # receiver byte itself, so each declared read is matched under
        # every selector it could have been sent with -- the current
        # receiver plus both selector constants -- instead of only the
        # receiver selected when the FA arrived.
        refused_set = set(refused)
        receiver_candidates = {
            self._host._radio_state.scope_controls.receiver,
            SCOPE_SELECTOR_MAIN,
            SCOPE_SELECTOR_SUB,
        }
        paths = []
        delivered = set()
        fallback = self._selected_read_fallback()
        for path in scheduler.declared_paths():
            query = resolve(path)
            if query is None:
                continue
            queries = [query]
            # MOR-5004: a refused plain 03/04 belongs to the path only while
            # that plain read is the path's last read; otherwise it stays
            # unmapped and is re-queued below (MOR-4384).
            plain = None if fallback is None else fallback.refusal_query(path)
            if plain is not None:
                queries.append(plain)
            matched = {
                identity
                for candidate in queries
                for receiver in receiver_candidates
                if (
                    identity := read_identity_for_query(
                        candidate, receiver, profile.supports_cmd29
                    )
                )
                is not None
            } & refused_set
            if matched:
                paths.append(path)
                delivered |= matched
        unmapped = [key for key in refused if key not in delivered]
        if unmapped:
            # A refusal naming no declared path is still the only record
            # of which read the radio refused: re-queue it (MOR-4384).
            tracker.restore_refused_reads(unmapped)
        if paths:
            scheduler.record_read_refusal(paths, now=time.monotonic())
            self._record_state_diagnostic(
                "acquisition_refused",
                "civ_rx.scheduler",
                paths=sorted(str(path) for path in paths),
            )

    def _record_scheduler_results_for_changeset(self, changeset: ChangeSet) -> None:
        scheduler = getattr(self._host, "_acquisition_scheduler", None)
        if not isinstance(scheduler, AcquisitionScheduler):
            return
        change_by_path = {change.path: change for change in changeset.changes}
        paths = changeset.observed_paths or tuple(change_by_path)
        for path in paths:
            change = change_by_path.get(path)
            observation = Observation(
                path=path,
                value=None if change is None else change.current,
                source=changeset.sources[0]
                if changeset.sources
                else SourceMetadata(
                    source="command_response",
                    provider="icom_civ",
                    transport="civ",
                    native_id="coalesced",
                ),
                timestamp_monotonic=changeset.timestamp_monotonic,
            )
            self._record_scheduler_result_for_observation(observation, changeset)

    def _notify_state_store_changed(self, changeset: ChangeSet) -> bool:
        paths = {change.path for change in changeset.changes}
        paths.update(changeset.freshness_paths)
        paths.update(changeset.observed_paths)
        if not paths:
            return False
        self._notify_change(
            "state_store_changed",
            {
                "coalesced": changeset.coalesced,
                "paths": sorted(str(path) for path in paths),
            },
        )
        return True

    def _decode_state_frame(
        self, frame: CivFrame
    ) -> tuple[tuple[Observation, ...], bool]:
        observations = self._observations_from_frame(frame)
        if observations:
            return observations, any(
                observation.value is not None
                and observation.value is not ObservedPtt.UNKNOWN
                and not isinstance(observation.value, UnknownTxTarget)
                for observation in observations
            )

        if self._plain_frame_files_main(frame):
            # Says nothing about MAIN, but the radio did speak: the same
            # decoders tell a whole frame from a damaged one (ValueError).
            if frame.command in (0x01, 0x04):
                self._mode_status(frame)
                return observations, True
            if len(frame.data) != _FREQ_BCD_LEN:
                return observations, False
            parse_frequency_response(frame)
            return observations, True

        from rigplane.commands._frame import decode_wire_tuple

        command_map = self._host._profile.command_map
        for name in ("get_af_mute", "get_xfc_status", "get_system_date"):
            if command_map is None or not command_map.has(name):
                continue
            command, sub, prefix = decode_wire_tuple(command_map.get(name))
            if (frame.command, frame.sub) != (
                command,
                sub,
            ) or not frame.data.startswith(prefix):
                continue
            if name == "get_system_date":
                parse_system_date_response(frame, prefix=prefix)
            else:
                if frame.data[len(prefix) :] not in (b"\x00", b"\x01"):
                    raise ValueError("Invalid boolean response payload")
                parse_bool_response(frame, command=command, sub=sub, prefix=prefix)
            return observations, True
        return observations, False

    def _observations_from_frame(self, frame: CivFrame) -> tuple[Observation, ...]:
        """Decode one CI-V frame into supported observation contracts."""

        receiver_id, receiver_name = self._receiver_context(frame)
        observations: list[Observation] = []

        if (
            frame.command in (0x25, 0x26)
            and self._vfo_readback() == "selected_unselected"
            and getattr(self._host, "_relative_vfo_observations_suspended", False)
            is True
        ):
            # The poller publishes the transaction's post-ACK readback.
            return ()

        # Replies to unlabeled register queries belong to the write-routing
        # transaction. The selected readout comes from 0x03/0x04.
        if frame.command in (0x25, 0x26) and self._vfo_readback() == "unlabeled":
            return ()

        if (
            frame.command in (0x25, 0x26)
            and frame.data[:1] == b"\x01"
            and self._other_vfo_unreadable()
        ):
            return ()

        if self._plain_frame_files_main(frame):
            return ()

        if frame.command in (0x00, 0x03):
            path = self._operating_frequency_path(frame)
            if len(frame.data) == _FREQ_BCD_LEN and path is not None:
                observations.append(
                    self._observation(
                        path,
                        parse_frequency_response(frame),
                        frame=frame,
                    )
                )
        elif frame.command in (0x01, 0x04):
            mode_name, filt = self._mode_status(frame)
            observations.append(
                self._observation(
                    self._freq_mode_path(
                        receiver_id=receiver_id,
                        name="mode",
                    ),
                    mode_name,
                    frame=frame,
                )
            )
            if filt is not None:
                observations.append(
                    self._observation(
                        self._freq_mode_path(
                            receiver_id=receiver_id,
                            name="filter_num",
                        ),
                        int(filt),
                        frame=frame,
                    )
                )
                # MOR-2503: a fixed-width mode has no width readback (the
                # CI-V 1A 03 table has no FM row), but the profile declares
                # each slot's width. Publishing the declared slot width here
                # — marked ``declared``, never ``confirmed`` — lets the
                # passband draw without inventing a width for modes that
                # declare none.
                profile = getattr(self._host, "_profile", None)
                declared = (
                    profile.declared_filter_width(mode_name, int(filt))
                    if profile is not None
                    else None
                )
                if declared is not None:
                    observations.append(
                        self._observation(
                            self._freq_mode_path(
                                receiver_id=receiver_id,
                                name="filter_width",
                            ),
                            declared,
                            frame=frame,
                            quality=("declared",),
                        )
                    )
        elif frame.command == 0x25 and len(frame.data) >= 6 and frame.data[0] in (0, 1):
            if self._absolute_vfo_readback():
                return (
                    self._observation(
                        FieldPath.vfo_slot(
                            "0", "B" if frame.data[0] else "A", "freq_mode", "freq_hz"
                        ),
                        bcd_decode(frame.data[1:6]),
                        frame=frame,
                    ),
                )
            relative = self._relative_on_main()
            path = (
                FieldPath.unselected("0", "freq_mode", "freq_hz")
                if relative and frame.data[0] == 0x01
                else FieldPath.active(
                    "1" if frame.data[0] else "0", "freq_mode", "freq_hz"
                )
            )
            observations.append(
                self._observation(
                    path,
                    bcd_decode(frame.data[1:6]),
                    frame=frame,
                )
            )
        elif frame.command == 0x26 and len(frame.data) >= 2 and frame.data[0] in (0, 1):
            relative = self._relative_on_main()

            def path_for(name: str) -> FieldPath:
                if relative and frame.data[0] == 0x01:
                    return FieldPath.unselected("0", "freq_mode", name)
                return FieldPath.active(
                    "1" if frame.data[0] else "0", "freq_mode", name
                )

            observations.append(
                self._observation(
                    path_for("mode"),
                    self._observed_mode(frame.data[1]),
                    frame=frame,
                )
            )
            if len(frame.data) >= 3:
                # MOR-334 regression fix: the 0x26 answer carries the DATA-mode
                # flag in data[2]. The legacy ``_handle_26`` mirror reads it, but
                # the StateStore observation path dropped it, so D1/D2/D3 never
                # reached the web UI. Project it as the active-slot data_mode.
                observations.append(
                    self._observation(
                        path_for("data_mode"),
                        int(frame.data[2]),
                        frame=frame,
                    )
                )
            if len(frame.data) >= 4:
                observations.append(
                    self._observation(
                        path_for("filter_num"),
                        int(frame.data[3]),
                        frame=frame,
                    )
                )
        elif frame.command == 0x14 and len(frame.data) >= 2:
            sub14 = frame.sub or 0
            if sub14 == _OBSERVABLE_CMD14_CW_PITCH_SUB:
                # cw_pitch raw level → Hz — decoded through the profile's
                # declared control domain (MOR-437; MOR-2481 decode half).
                observations.append(
                    self._observation(
                        self._field_path(
                            _CMD14_CW_PITCH_FIELD, receiver_id=receiver_id
                        ),
                        decode_legacy_control(
                            self._host._profile.controls,
                            "cw_pitch",
                            self._decode_level(frame.data),
                        ),
                        frame=frame,
                    )
                )
            elif sub14 == _OBSERVABLE_CMD14_KEY_SPEED_SUB:
                # key_speed raw level → WPM — decoded through the profile's
                # declared control domain (MOR-493; MOR-2481 decode half).
                observations.append(
                    self._observation(
                        self._field_path(
                            _CMD14_KEY_SPEED_FIELD, receiver_id=receiver_id
                        ),
                        decode_legacy_control(
                            self._host._profile.controls,
                            "key_speed",
                            self._decode_level(frame.data),
                        ),
                        frame=frame,
                    )
                )
            else:
                mapping = _OBSERVABLE_CMD14_FIELDS.get(sub14)
                if mapping is not None:
                    raw_value = self._decode_level(frame.data)
                    value: int | float = raw_value
                    if sub14 in _NORMALIZED_CMD14_OBSERVATION_SUBS:
                        if sub14 == 0x0A:
                            value = self._decode_power_level(raw_value)
                        else:
                            value = raw_value / 255.0
                    observations.append(
                        self._observation(
                            self._field_path(mapping, receiver_id=receiver_id),
                            value,
                            frame=frame,
                        )
                    )
        elif frame.command == 0x15 and frame.sub in _OBSERVABLE_CMD15_SQL_OPEN_SUBS:
            # Squelch-open / DCD (RX-busy): single-byte bool under sub 0x01 and
            # sub 0x05, both promoted to the neutral receiver ``dcd`` toggle
            # (MOR-466). The legacy ``RadioState.s_meter_sql_open`` mirror write
            # in ``_handle_15`` is removed; the StateStore is the source of truth.
            if frame.data in (b"\x00", b"\x01"):
                observations.append(
                    self._observation(
                        self._field_path(_CMD15_DCD_FIELD, receiver_id=receiver_id),
                        frame.data == b"\x01",
                        frame=frame,
                    )
                )
        elif frame.command == 0x15 and len(frame.data) >= 2:
            mapping = _OBSERVABLE_CMD15_FIELDS.get(frame.sub or 0)
            if mapping is not None:
                raw_value = self._decode_level(frame.data)
                meter_value: int | float = raw_value
                quality: tuple[str, ...] = ("confirmed",)
                meter_key = _CMD15_METER_CALIBRATION_KEYS.get(mapping)
                if meter_key is not None:
                    meter_value, quality = self._calibrated_meter_value(
                        raw_value, meter_key
                    )
                observations.append(
                    self._observation(
                        self._field_path(mapping, receiver_id=receiver_id),
                        meter_value,
                        frame=frame,
                        quality=quality,
                    )
                )
        elif frame.command == 0x16:
            sub = frame.sub or 0
            data = frame.data
            if sub == 0 and len(data) >= 2:
                sub = data[0]
                data = data[1:]
            mapping = _OBSERVABLE_CMD16_FIELDS.get(sub)
            value_mapping = _OBSERVABLE_CMD16_VALUE_FIELDS.get(sub)
            if (
                sub == _TONE_SQUELCH_TYPE_SUB
                and data
                and self._host._profile.command_map is not None
                and self._host._profile.command_map.has("get_tone_squelch_type")
            ):
                types = self._host._profile.tone_squelch_types or {}
                tone_squelch_type = types.get(data[0])
                tone, tsql = ctcss_booleans_for_tone_squelch_type(tone_squelch_type)
                derived: tuple[tuple[str, str, bool | str | None], ...] = (
                    ("operator_toggles", "repeater_tone", tone),
                    ("operator_toggles", "repeater_tsql", tsql),
                    (
                        "operator_controls",
                        "tone_squelch_type",
                        None if tone_squelch_type is None else tone_squelch_type.value,
                    ),
                )
                for family, name, derived_value in derived:
                    observations.append(
                        self._observation(
                            self._field_path(
                                ("receiver", family, name),
                                receiver_id=receiver_id,
                            ),
                            derived_value,
                            frame=frame,
                        )
                    )
            elif mapping is not None and data:
                observations.append(
                    self._observation(
                        self._field_path(mapping, receiver_id=receiver_id),
                        bool(data[0]),
                        frame=frame,
                    )
                )
            elif value_mapping is not None and data:
                spec, decode_mode = value_mapping
                value = (
                    _decode_bcd_nibble(data[0])
                    if decode_mode == "bcd_nibble"
                    else data[0]
                )
                observations.append(
                    self._observation(
                        self._field_path(spec, receiver_id=receiver_id),
                        value,
                        frame=frame,
                    )
                )
        elif frame.command == 0x11 and frame.data:
            # Attenuator value (BCD nibbles → dB) — same decode as ``_handle_11``.
            observations.append(
                self._observation(
                    FieldPath.receiver(receiver_id, "operator_controls", "att"),
                    _decode_bcd_nibble(frame.data[0]),
                    frame=frame,
                )
            )
        elif frame.command == 0x12 and frame.sub in (0x00, 0x01):
            # Antenna selection (0x12): sub 0x00 → ANT1, 0x01 → ANT2; the data
            # byte (when present) carries the RX-ANT OFF/ON state for that
            # connector. Reuse the exact decode of ``_handle_12`` (and the inline
            # ``_update_state_cache_from_frame`` mirror), promoting both halves to
            # neutral global fields (MOR-462). TX-antenna selection is a global
            # operator-control int (1/2); the per-connector RX-ANT toggle is a
            # global slow-state bool. NOT safe to poll — ingress-gated only.
            observations.append(
                self._observation(
                    FieldPath.global_("operator_controls", "tx_antenna"),
                    frame.sub + 1,  # 0x00 → 1, 0x01 → 2
                    frame=frame,
                )
            )
            if frame.data:
                rx_ant_name = "rx_antenna_1" if frame.sub == 0x00 else "rx_antenna_2"
                observations.append(
                    self._observation(
                        FieldPath.global_("slow_state", rx_ant_name),
                        bool(frame.data[0]),
                        frame=frame,
                    )
                )
        elif frame.command == 0x1A and frame.sub == 0x03 and frame.data:
            # Filter width: profile-dependent CI-V index → Hz, reusing the exact
            # decode + receiver/profile context of ``_handle_1a`` (MOR-437).
            # MOR-2503: in a fixed-width mode the index maps to no Hz (the rule
            # has no ``segments``), so a non-NG answer would publish a raw
            # index over the declared width — publish nothing there instead.
            if not self._fixed_filter_width_mode(frame):
                observations.append(
                    self._observation(
                        self._freq_mode_path(
                            receiver_id=receiver_id,
                            name="filter_width",
                        ),
                        self._decode_filter_width(frame),
                        frame=frame,
                    )
                )
        elif frame.command == 0x1A and frame.sub == 0x04 and frame.data:
            # AGC time constant: 1-byte BCD, same decode as ``_handle_1a``.
            observations.append(
                self._observation(
                    FieldPath.receiver(
                        receiver_id, "operator_controls", "agc_time_constant"
                    ),
                    parse_level_response(frame, command=0x1A, sub=0x04, bcd_bytes=1),
                    frame=frame,
                )
            )
        elif frame.command == 0x1A and frame.sub == 0x06 and frame.data:
            # Data mode: raw byte, same as ``_handle_1a``.
            observations.append(
                self._observation(
                    self._freq_mode_path(
                        receiver_id=receiver_id,
                        name="data_mode",
                    ),
                    frame.data[0],
                    frame=frame,
                )
            )
        elif (
            frame.command == 0x1A
            and frame.sub == 0x05
            and len(frame.data) > 2
            and (
                observed := _CTL_MEM_OBSERVED_GETTERS.get(
                    self._ctl_mem_getter(frame) or ""
                )
            )
            is not None
        ):
            # A menu level the profile declares a getter for: BCD after the
            # 2-byte control number, the decode ``_handle_1a`` uses (MOR-459,
            # MOR-2975).
            path, bcd_bytes = observed
            observations.append(
                self._observation(
                    path,
                    parse_level_response(
                        frame,
                        command=0x1A,
                        sub=0x05,
                        prefix=bytes(frame.data[:2]),
                        bcd_bytes=bcd_bytes,
                    ),
                    frame=frame,
                )
            )
        elif frame.command == 0x1B and len(frame.data) >= 3:
            # Tone/TSQL freq: publish only exact centiHz values admitted by the
            # active profile. Parser failures abort this frame before StateStore.
            mapping = _OBSERVABLE_CMD1B_FIELDS.get(frame.sub or 0)
            if mapping is not None:
                parser = (
                    parse_tone_freq_response
                    if frame.sub == 0x00
                    else parse_tsql_freq_response
                )
                _, freq_centihz = parser(
                    frame,
                    ctcss_tones_centihz=self._host._profile.ctcss_tones_centihz,
                )

                observations.append(
                    self._observation(
                        self._field_path(mapping, receiver_id=receiver_id),
                        freq_centihz,
                        frame=frame,
                    )
                )
        elif frame.command == 0x18 and len(frame.data) == 1:
            observations.append(
                self._observation(
                    _POWER_ON_PATH,
                    parse_powerstat(frame),
                    frame=frame,
                )
            )
        elif frame.command == 0x1C and frame.sub == 0x00:
            if frame.data:
                observations.append(
                    self._observation(
                        FieldPath.global_("tx_state", "ptt"),
                        bool(frame.data[0]),
                        frame=frame,
                    )
                )
            observations.append(
                self._observation(
                    OBSERVED_PTT_PATH,
                    normalize_observed_ptt(
                        False
                        if frame.data == b"\x00"
                        else True
                        if frame.data == b"\x01"
                        else None
                    ),
                    frame=frame,
                )
            )
        elif frame.command == 0x1C and frame.sub == 0x01 and frame.data:
            observations.append(
                self._observation(
                    FieldPath.global_("operator_controls", "tuner_status"),
                    frame.data[0],
                    frame=frame,
                )
            )
        elif frame.command == 0x1C and frame.sub == 0x03 and len(frame.data) == 5:
            # Icom documents 1C/03 as the current transmit frequency, not the
            # boolean "TX frequency monitor" control exposed by older shared
            # command names.  Publish the decoded value through the existing
            # backend-neutral TX-target contract; this response does not carry
            # a VFO-slot identity, so keep that portion deliberately unknown.
            # The reply is transceiver-wide, so the receiver label follows the
            # profile-declared rule rather than the selected band.  When the
            # rule cannot name a receiver (no FRESH split fact) the reply is
            # still published -- as an UnknownTxTarget -- so the read closes
            # out its scheduler request (the observation is the only credit
            # path) and the target fails closed at once instead of lingering
            # until its TTL.
            receiver, unknown_reason = self._tx_receiver_for_transceiver_wide_reply(
                "SUB" if receiver_name == "SUB" else "MAIN"
            )
            tx_value: KnownTxTarget | UnknownTxTarget
            if receiver is not None:
                tx_value = KnownTxTarget(
                    receiver=receiver,
                    slot=None,
                    frequency_hz=bcd_decode(frame.data),
                )
            else:
                tx_value = UnknownTxTarget(reason=unknown_reason)
            observations.append(
                self._observation(
                    FieldPath.global_("tx_state", "tx_target"),
                    tx_value,
                    frame=frame,
                )
            )
        elif frame.command == 0x07 and len(frame.data) >= 2:
            sub07 = frame.data[0]
            val07 = frame.data[1]
            if sub07 == 0xD2 and val07 in (0, 1):
                observations.append(
                    self._observation(
                        FieldPath.global_("slow_state", "active"),
                        "SUB" if val07 else "MAIN",
                        frame=frame,
                    )
                )
            elif sub07 == 0xC2:
                observations.append(
                    self._observation(
                        FieldPath.global_("tx_state", "dual_watch"),
                        bool(val07),
                        frame=frame,
                    )
                )
        elif frame.command == 0x0F and frame.data:
            # 0F reads 00 = split OFF, 01 = split ON, 11 = DUP−, 12 = DUP+
            # (IC-705 CI-V Reference Guide p.3): only 01 is split ON (MOR-2929).
            observations.append(
                self._observation(
                    FieldPath.global_("tx_state", "split"),
                    frame.data[0] == 0x01,
                    frame=frame,
                )
            )
            # The same byte carries the repeater shift direction (MOR-2930),
            # published only where the profile declares the shift getter.
            shift = parse_repeater_shift_response(frame.data)
            command_map = self._host._profile.command_map
            if (
                shift is not None
                and command_map is not None
                and command_map.has("get_repeater_shift")
            ):
                observations.append(
                    self._observation(
                        FieldPath.receiver(
                            receiver_id, "operator_controls", "repeater_shift"
                        ),
                        int(shift),
                        frame=frame,
                    )
                )
        elif frame.command == 0x0C and frame.data:
            # The duplex offset magnitude (MOR-3624), published only where
            # the profile declares the offset getter.
            offset_hz = parse_freq_offset_response(frame.data)
            command_map = self._host._profile.command_map
            if (
                offset_hz is not None
                and command_map is not None
                and command_map.has("get_freq_offset")
            ):
                observations.append(
                    self._observation(
                        FieldPath.receiver(
                            receiver_id, "operator_controls", "repeater_offset_hz"
                        ),
                        offset_hz,
                        frame=frame,
                    )
                )
        elif frame.command == 0x10 and frame.data:
            # Tuning step: device step index (0-8), BCD nibble-pair byte.
            # Reuse the exact decode of ``_handle_10`` / ``get_tuning_step``;
            # the value is a device step code, not Hz (MOR-461). Promoted to a
            # neutral global slow-state int; Hz mapping is deferred to MOR-453.
            observations.append(
                self._observation(
                    FieldPath.global_("slow_state", "tuning_step"),
                    _decode_bcd_nibble(frame.data[0]),
                    frame=frame,
                )
            )
        elif frame.command == 0x21:
            if frame.sub == 0x00 and len(frame.data) >= 3:
                observations.append(
                    self._observation(
                        FieldPath.global_("operator_controls", "rit_freq"),
                        parse_rit_frequency_response(frame.data),
                        frame=frame,
                    )
                )
            elif frame.sub == 0x01 and frame.data:
                observations.append(
                    self._observation(
                        FieldPath.global_("tx_state", "rit_on"),
                        bool(frame.data[0]),
                        frame=frame,
                    )
                )
            elif frame.sub == 0x02 and frame.data:
                observations.append(
                    self._observation(
                        FieldPath.global_("tx_state", "rit_tx"),
                        bool(frame.data[0]),
                        frame=frame,
                    )
                )
        elif frame.command == 0x27 and frame.sub:
            observations.extend(self._scope_control_observations(frame))

        return tuple(observations)

    def _scope_control_observations(self, frame: CivFrame) -> list[Observation]:
        """Decode a 0x27 scope-control response into StateStore observations.

        Mirrors the ``_handle_27`` sub-command dispatch for the leaves the web
        layer publishes as ``scopeControls.*`` (MOR-557): receiver/dual/mode/
        span/edge/hold/ref_db/speed, plus the five ScopeSettingsPopover leaves
        registered by MOR-1302 (during_tx/center_type/vbw_narrow/fixed_edge/
        rbw, MOR-1329). Sub 0x00 (waterfall pixel data) never reaches here —
        ``_route_civ_frame`` short-circuits it — and command echoes are
        dropped earlier by the ``from_addr`` filter. Malformed payloads raise
        ``ValueError`` in the parse helpers and are swallowed by
        ``_apply_state_store_observations``.
        """
        receiver: int | None = None
        pairs: list[tuple[str, Any]] = []
        session = getattr(self._host, "_control_scope_session", None)
        if frame.sub in (0x10, 0x11):
            value = (
                parse_scope_enabled_response(frame)
                if frame.sub == 0x10
                else parse_scope_data_output_enabled_response(frame)
            )
            if isinstance(session, ScopeSession):
                session.observe("scope_on" if frame.sub == 0x10 else "output_on", value)
            return []
        if frame.sub == 0x12:
            pairs.append(("receiver", parse_scope_main_sub_response(frame)))
        elif frame.sub == 0x13:
            pairs.append(("dual", parse_scope_single_dual_response(frame)))
        elif frame.sub == 0x14:
            receiver, mode = parse_scope_mode_response(frame)
            pairs.append(("mode", mode))
        elif frame.sub == 0x15:
            receiver, span = parse_scope_span_response(
                frame, self._host._profile.scope_span_presets_hz
            )
            pairs.append(("span", span))
        elif frame.sub == 0x16:
            receiver, edge = parse_scope_edge_response(frame)
            pairs.append(("edge", edge))
        elif frame.sub == 0x17:
            receiver, hold = parse_scope_hold_response(frame)
            pairs.append(("hold", hold))
        elif frame.sub == 0x19:
            receiver, ref_db = parse_scope_ref_response(frame)
            pairs.append(("ref_db", ref_db))
        elif frame.sub == 0x1A:
            receiver, speed = parse_scope_speed_response(frame)
            pairs.append(("speed", speed))
        elif frame.sub == 0x1B:
            pairs.append(("during_tx", parse_scope_during_tx_response(frame)))
        elif frame.sub == 0x1C:
            receiver, center_type = parse_scope_center_type_response(frame)
            pairs.append(("center_type", center_type))
        elif frame.sub == 0x1D:
            receiver, vbw_narrow = parse_scope_vbw_response(frame)
            pairs.append(("vbw_narrow", vbw_narrow))
        elif frame.sub == 0x1E:
            pairs.append(("fixed_edge", parse_scope_fixed_edge_response(frame)))
        elif frame.sub == 0x1F:
            receiver, rbw = parse_scope_rbw_response(frame)
            pairs.append(("rbw", rbw))
        session = getattr(self._host, "_control_scope_session", None)
        if isinstance(session, ScopeSession):
            for name, value in pairs:
                # dual (0x13) parses without a receiver — it is radio-global —
                # so it forwards under the one radio-global key, receiver 0.
                if name in ("mode", "span", "edge", "fixed_edge", "dual"):
                    session.observe(cast(ScopeSetting, name), value, receiver or 0)
        if (
            receiver is not None
            and receiver != self._host._radio_state.scope_controls.receiver
        ):
            return []
        return [
            self._observation(
                FieldPath.scope_control("display", name), value, frame=frame
            )
            for name, value in pairs
        ]

    def _selected_read_fallback(self) -> SelectedReadFallback | None:
        """The radio's MOR-5004 fallback owner (``None`` on a host without one)."""

        fallback = getattr(self._host, "_selected_read_fallback", None)
        return fallback if isinstance(fallback, SelectedReadFallback) else None

    def _commanded_memory(self) -> CommandedMemoryWatch | None:
        """The radio's MOR-5861 watch (``None`` on a host without one)."""

        watch = getattr(self._host, "_commanded_memory", None)
        return watch if isinstance(watch, CommandedMemoryWatch) else None

    def _other_vfo_unreadable(self) -> bool:
        """Whether a selector 01 answer is wrong right now (MOR-5861)."""

        watch = self._commanded_memory()
        if watch is None or not watch.active:
            return False
        memory = self._host._profile.memory
        return memory is not None and not memory.other_vfo_readable

    def _vfo_readback(self) -> str:
        """Effective 0x25/0x26 semantics for this connection (MOR-5463)."""
        profile = getattr(self._host, "_profile", None)
        if profile is None:
            return "none"
        return _vfo_readback_for_transport(profile, control_transport_of(self._host))

    def _relative_on_main(self) -> bool:
        profile = self._host._profile
        return getattr(profile, "split_tx_target", "none") == "main_unselected" or (
            self._vfo_readback() == "selected_unselected"
            and profile.receiver_count == 1
        )

    def _absolute_vfo_readback(self) -> bool:
        """Whether 0x25 answers are absolute A/B slots on this connection."""
        profile = getattr(self._host, "_profile", None)
        if profile is None:
            return False
        return _absolute_vfo_frequency_readback(
            profile, control_transport_of(self._host)
        )

    def _receiver_context(self, frame: CivFrame) -> tuple[str, str]:
        """Return receiver id and name for a frame."""

        rs = getattr(self._host, "_radio_state", None)
        if frame.receiver is not None:
            receiver_name = "SUB" if frame.receiver else "MAIN"
            receiver_id = "1" if frame.receiver else "0"
        else:
            receiver_name = "SUB" if getattr(rs, "active", "MAIN") == "SUB" else "MAIN"
            receiver_id = "1" if receiver_name == "SUB" else "0"

        return receiver_id, receiver_name

    def _plain_frame_names_no_receiver(self, frame: CivFrame) -> bool:
        """Whether this is a plain 00/01/03/04 frame that says nothing about
        MAIN (``main_has_own_read``): it is the panel-selected receiver's,
        without saying which."""
        profile = getattr(self._host, "_profile", None)
        return (
            profile is not None
            and frame.receiver is None
            and frame.command in (0x00, 0x01, 0x03, 0x04)
            and main_has_own_read(profile, control_transport_of(self._host))
        )

    def _plain_frame_files_main(self, frame: CivFrame) -> bool:
        """Whether such a frame would be filed under MAIN; one that resolves
        to SUB is still filed as SUB."""
        if not self._plain_frame_names_no_receiver(frame):
            return False
        receiver_id, _ = self._receiver_context(frame)
        return receiver_id == "0"

    def _tx_receiver_for_transceiver_wide_reply(
        self, selected: TxReceiver
    ) -> tuple[TxReceiver, None] | tuple[None, TxTargetUnknownReason]:
        """Name the transmitting receiver for a reply that carries none.

        A transceiver-wide reply (1C 03) has no receiver of its own, so the
        label comes from profile data, not the selected band. With
        ``tx_receiver_rule = "main_unless_split"`` the TX band is MAIN, or
        SUB while the ``0F`` split readback is FRESH and ON. Without a
        declared rule the selected band labels the reply, which is exact
        for single-receiver radios; with ``split_tx_target =
        "main_unselected"`` both transmit VFOs are MAIN's, so it is MAIN.

        Returns ``(receiver, None)`` to label the reply, or
        ``(None, reason)`` when the split fact cannot license a label —
        missing/never observed, stale, or not a boolean. The caller then
        publishes an ``UnknownTxTarget`` carrying that reason: the request
        that asked for this reply is still credited (fail closed without
        stalling the read cadence), and any previously known target is
        withdrawn immediately.
        """

        profile = self._host._profile
        if getattr(profile, "split_tx_target", "none") == "main_unselected":
            return "MAIN", None
        if getattr(profile, "tx_receiver_rule", "none") != "main_unless_split":
            return selected, None
        store = getattr(self._host, "_state_store", None)
        snapshot = store.snapshot() if store is not None else None
        if snapshot is None:
            return None, "not-observed"
        try:
            split = snapshot.field(FieldPath.global_("tx_state", "split"))
        except KeyError:
            return None, "not-observed"
        if split.freshness is FreshnessState.STALE:
            return None, "stale"
        if split.freshness is not FreshnessState.FRESH:
            return None, "not-observed"
        if not isinstance(split.value, bool):
            return None, "contradiction"
        return ("SUB" if split.value else "MAIN"), None

    def _operating_frequency_path(self, frame: CivFrame) -> FieldPath | None:
        receiver_id, _ = self._receiver_context(frame)
        active = self._freq_mode_path(receiver_id=receiver_id, name="freq_hz")
        store = getattr(self._host, "_state_store", None)
        if frame.receiver is not None or store is None:
            return active
        profile = self._host._profile
        if not _relative_vfo_routing_available(
            profile,
            profile.command_map,
            ("get_selected_freq", "get_unselected_freq"),
            transport=control_transport_of(self._host),
        ):
            return active
        acquisition = profile.state_acquisition
        if (
            acquisition is None
            or not acquisition.capability_for(
                _profile_path_for_observation(acquisition, active)
            ).can_poll
        ):
            return active
        try:
            split = store.field(FieldPath.global_("tx_state", "split"))
        except KeyError:
            return active
        return None if split.value is True else active

    @staticmethod
    def _decode_level(data: bytes) -> int:
        from rigplane.commands import _level_bcd_decode

        return _level_bcd_decode(data)

    def _decode_power_level(self, raw_value: int) -> float:
        """Normalized power level for a ``14 0A`` raw byte (MOR-6506).

        The reply's wire byte decodes through the connection's real
        transport storage map (``power_scale_for_radio``) into the shared
        public scale — the profile-level (USB) number for the same watts —
        so the published level means the same watts on LAN and on USB, and
        write and readback of one watt agree exactly. A link without a
        declared scale keeps ``raw / 255``. Shared by
        ``_observations_from_frame`` (the StateStore source of truth).
        """
        scale = power_scale_for_radio(self._host)
        if scale is None:
            return raw_value / 255.0
        return scale.readback_level(raw_value)

    def _decode_filter_width(self, frame: CivFrame) -> int:
        """Decode a 0x1A/0x03 filter-width frame to Hz.

        Profile-dependent: ``segmented_bcd_index`` BCD-decodes the response
        byte, while ``segmented_binary_index`` and ``raw_byte_index`` use the
        first data byte directly. The encoding may be overridden per
        transport by ``[filters].encoding_by_transport`` (MOR-5172). The
        resulting index is mapped to Hz via the mode/data-mode filter rule.
        Shared by ``_observations_from_frame`` and ``_handle_1a`` (MOR-437).
        """

        from rigplane.commands import _bcd_decode_value, filter_index_to_hz

        profile = getattr(self._host, "_profile", None)
        if profile is not None:
            # MOR-5172: the index byte's encoding is per-transport profile
            # data (``[filters].encoding_by_transport``) — e.g. the G7250
            # answers 1A 03 with the index in packed BCD over USB serial and
            # in plain binary over LAN (LIVE 2026-12-02).
            encoding = profile.filter_width_encoding_for_transport(
                control_transport_of(self._host)
            )
        else:
            encoding = None
        if encoding in {"raw_byte_index", "segmented_binary_index"}:
            filter_index = frame.data[0]
        else:
            filter_index = _bcd_decode_value(frame.data)
        rx = self._resolve_filter_width_receiver(frame)
        if profile is not None and encoding in {
            "segmented_bcd_index",
            "segmented_binary_index",
            "raw_byte_index",
        }:
            rule = profile.resolve_filter_rule(
                getattr(rx, "mode", None),
                data_mode=int(getattr(rx, "data_mode", 0) or 0),
            )
            if rule is not None and rule.segments:
                return int(filter_index_to_hz(filter_index, segments=rule.segments))
            return filter_index
        return filter_index

    def _fixed_filter_width_mode(self, frame: CivFrame) -> bool:
        """Whether the frame's receiver sits in a fixed-width mode (MOR-2503).

        A fixed-width mode's filter rule has no ``segments``, so a
        0x1A/0x03 index cannot be mapped to Hz —
        :meth:`_decode_filter_width` would return the raw index. True only
        when a profile rule resolves and is fixed; an unknown mode keeps
        the raw-index fallback.
        """

        profile = getattr(self._host, "_profile", None)
        if profile is None:
            return False
        rx = self._resolve_filter_width_receiver(frame)
        rule = profile.resolve_filter_rule(
            getattr(rx, "mode", None),
            data_mode=int(getattr(rx, "data_mode", 0) or 0),
        )
        return rule is not None and rule.fixed

    def _resolve_filter_width_receiver(self, frame: CivFrame) -> Any:
        """Resolve the RadioState receiver providing mode/data_mode context."""

        rs = getattr(self._host, "_radio_state", None)
        if rs is None:
            return None
        if frame.receiver is not None:
            rx_name = "MAIN" if frame.receiver == 0x00 else "SUB"
        else:
            rx_name = rs.active
        return rs.receiver(rx_name)

    @staticmethod
    def _field_path(
        mapping: tuple[str, str, str],
        *,
        receiver_id: str,
    ) -> FieldPath:
        scope, family, name = mapping
        if scope == "global":
            return FieldPath.global_(family, name)
        return FieldPath.receiver(receiver_id, family, name)

    @staticmethod
    def _freq_mode_path(
        *,
        receiver_id: str,
        name: str,
    ) -> FieldPath:
        return FieldPath.active(receiver_id, "freq_mode", name)

    def _observation(
        self,
        path: FieldPath,
        value: Any,
        *,
        frame: CivFrame,
        quality: tuple[str, ...] = ("confirmed",),
    ) -> Observation:
        source: ObservationSource = "command_response"
        if frame.to_addr == 0x00 or frame.command in (0x00, 0x01):
            source = "civ_unsolicited"
        elif is_directed_ptt_reply(frame, self._host._radio_addr):
            source = "poll_response"
        max_age_path = (
            FieldPath.global_("tx_state", "ptt") if path == OBSERVED_PTT_PATH else path
        )
        # MOR-2599: a demoted path stamps its demoted class's TTL — read the
        # selected receiver from the same store the freshness tick reads.
        store = getattr(self._host, "_state_store", None)
        max_age = _observation_max_age(
            self._host._profile,
            max_age_path,
            observed_active=(
                derive_active_receiver_value(store) if store is not None else None
            ),
        )
        if path == FieldPath.global_("tx_state", "tx_target"):
            # MOR-2223: single source shared with
            # ``RadioPoller._tx_target_max_age`` — see
            # ``tx_target_max_age``'s docstring for the fail-open rationale
            # this TTL exists to prevent.
            max_age = tx_target_max_age(self._host._profile)
        return Observation(
            path=path,
            value=value,
            source=SourceMetadata(
                source=source,
                provider="icom_civ",
                transport="civ",
                native_id=_frame_native_id(frame),
                capability_id=str(path),
            ),
            timestamp_monotonic=time.monotonic(),
            max_age=max_age,
            quality=quality,
        )

    def _ctl_mem_getter(self, frame: CivFrame) -> str | None:
        """Name the profile getter a ``1A 05`` reply answers, or None.

        The reply's control number resolves through the profile's reverse
        index; a getter and its setter share the bytes, so the one ``get_``
        name among the candidates is the answer.
        """
        index = getattr(self._host._profile, "reverse_index", None)
        if index is None:
            return None
        result = index.resolve(frame.command, frame.sub, bytes(frame.data))
        names = {result.name} if result.name is not None else set(result.candidates)
        getters = [name for name in names if name.startswith("get_")]
        return getters[0] if len(getters) == 1 else None

    def _calibrated_meter_value(
        self, raw_value: int, meter_key: str
    ) -> tuple[int | float, tuple[str, ...]]:
        profile = getattr(self._host, "_profile", None)
        meter_calibrations = getattr(profile, "meter_calibrations", None)
        if not isinstance(meter_calibrations, dict):
            return raw_value, ("confirmed", "uncalibrated")
        value, calibrated = interpolate_meter(raw_value, meter_calibrations, meter_key)
        if not calibrated:
            return raw_value, ("confirmed", "uncalibrated")
        if meter_key == "s_meter":
            value = int(round(value))
        elif meter_key == "alc":
            value = value / 100.0
        return value, ("confirmed", "calibrated")

    # ------------------------------------------------------------------
    # Per-command handlers for _update_radio_state_from_frame.
    #
    # All handlers share the uniform signature
    # ``(self, frame, rx, rs)``. Some handlers ignore
    # ``rx``; the uniform shape keeps the dispatch
    # site at ``_update_radio_state_from_frame`` clean.
    # ------------------------------------------------------------------

    def _handle_freq(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x03 (GET freq response) and 0x00 (unsolicited freq).
        if self._plain_frame_files_main(frame):
            return
        if len(frame.data) != _FREQ_BCD_LEN:
            # Truncated/partial freq frame (flaky serial — MOR-237). Skip quietly
            # before the 5-byte BCD decoder rather than raising/logging per poll.
            logger.debug(
                "civ-rx: skipping short freq frame cmd=0x%02x len=%d",
                frame.command,
                len(frame.data),
            )
            return
        freq = parse_frequency_response(frame)
        receiver_id, _ = self._receiver_context(frame)
        if self._operating_frequency_path(frame) == self._freq_mode_path(
            receiver_id=receiver_id, name="freq_hz"
        ):
            rx.freq = freq

    def _observed_mode(self, raw: int) -> str:
        try:
            return Mode(raw).name
        except ValueError:
            return self._host._radio_state.diagnostics.status_name(
                field="mode", raw=raw, name=None, source="civ_rx"
            )

    def _mode_status(self, frame: CivFrame) -> tuple[str, int | None]:
        if not frame.data:
            raise ValueError("Mode response payload too short")
        filt = frame.data[1] if len(frame.data) > 1 else None
        return self._observed_mode(frame.data[0]), filt

    def _handle_mode(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x04 (GET mode response) and 0x01 (unsolicited mode).
        if self._plain_frame_files_main(frame):
            return
        rx.mode, filt = self._mode_status(frame)
        if filt is not None:
            rx.filter = filt

    def _handle_07(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x07: VFO active sub-sub (0xD2). Dual-watch (0xC2) is now
        # observation-backed (MOR-437); only the 0xD2 active mirror remains.
        if len(frame.data) >= 2:
            sub07 = frame.data[0]
            val07 = frame.data[1]
            if sub07 == 0xD2 and val07 in (0, 1):
                new_active = "SUB" if val07 else "MAIN"
                if rs.active != new_active:
                    rs.active = new_active
                    logger.debug("civ-rx: active receiver → %s", new_active)
                    self._notify_change(
                        "active_receiver_changed", {"active": new_active}
                    )

    def _handle_0e(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x0E: scan state.
        if frame.data:
            sub_0e = frame.data[0]
            # 0xA1-0xA7 (ΔF span) and 0xD0-0xD3 (resume) are config-only
            if sub_0e <= 0x23:
                rs.scanning = bool(sub_0e)

    def _handle_10(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x10: tuning step (BCD nibble pair).
        # Mirror write migrated to the StateStore observation pipeline (MOR-461);
        # ``_observations_from_frame`` is the source of truth and reuses the
        # identical device-step-index decode. The legacy ``tuning_step_changed``
        # ``_notify_change`` event (in ``_update_state_cache_from_frame``) is kept
        # for back-compat, mirroring the MOR-437 slow-state toggle events.
        return

    def _handle_11(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x11: attenuator value (BCD nibbles → dB).
        # Mirror write migrated to the StateStore observation pipeline (MOR-437);
        # ``_observations_from_frame`` is the source of truth.
        return

    def _handle_12(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x12: antenna selection (sub 0x00 → ANT1, 0x01 → ANT2; data byte
        # → RX-ANT OFF/ON). Mirror write migrated to the StateStore observation
        # pipeline (MOR-462); ``_observations_from_frame`` is the source of truth
        # and reuses the identical TX-antenna / RX-ANT decode.
        return

    def _handle_14(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x14: receiver/global levels (BCD pairs).
        if len(frame.data) >= 2:
            b0, b1 = frame.data[0], frame.data[1]
            raw = (b0 >> 4) * 1000 + (b0 & 0x0F) * 100 + (b1 >> 4) * 10 + (b1 & 0x0F)
            sub = frame.sub
            if sub in _CMD14_OBSERVATION_BACKED_SUBS:
                # rf_gain/squelch/nr_level/nb_level/mic_gain/compressor_level/
                # monitor_gain/cw_pitch mirror writes migrated to the StateStore
                # observation pipeline (MOR-437).
                return
            if sub in _CMD14_RECEIVER_LEVEL_FIELDS:
                setattr(rx, _CMD14_RECEIVER_LEVEL_FIELDS[sub], raw)
            elif sub == 0x0A:
                # The public profile-level byte (MOR-6506): the mirror
                # publishes the USB number for the stored watts, like the
                # StateStore observation and get_rf_power do.
                scale = power_scale_for_radio(self._host)
                rs.power_level = (
                    scale.public_raw_for_wire(raw) if scale is not None else raw
                )
            elif sub in _CMD14_GLOBAL_LEVEL_FIELDS:
                setattr(rs, _CMD14_GLOBAL_LEVEL_FIELDS[sub], raw)

    def _handle_15(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x15: meter/SQL reads.
        # The squelch-open / DCD status (sub 0x01 and sub 0x05) mirror writes
        # were migrated to the StateStore observation pipeline (MOR-466);
        # ``_observations_from_frame`` is the source of truth and emits the
        # neutral ``receiver.<id>.operator_toggles.dcd`` bool from the same byte.
        # ``RadioState.s_meter_sql_open`` is no longer written here.
        if frame.sub == 0x07 and frame.data:
            rs.overflow = bool(frame.data[0])
        elif len(frame.data) >= 2:
            b0, b1 = frame.data[0], frame.data[1]
            raw = (b0 >> 4) * 1000 + (b0 & 0x0F) * 100 + (b1 >> 4) * 10 + (b1 & 0x0F)
            if frame.sub == 0x02:
                rs.receiver(rs.active).s_meter = raw
            elif frame.sub == 0x11:
                rs.power_meter = raw
            elif frame.sub == 0x12:
                rs.swr_meter = raw
            elif frame.sub == 0x13:
                rs.alc_meter = raw
            # The comp (0x14), vd (0x15), id (0x16) PA-telemetry meter mirror
            # writes were migrated to the StateStore observation pipeline
            # (MOR-460); ``_OBSERVABLE_CMD15_FIELDS`` is the source of truth and
            # reuses this same BCD decode. ``RadioState.{comp,vd,id}_meter`` are
            # no longer written here.

    def _handle_16(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x16: function on/off + values (flags, BCD nibbles).
        sub = frame.sub or 0
        data = frame.data
        if sub == 0 and len(data) >= 2:
            sub = data[0]
            data = data[1:]
        if data:
            val = data[0]
            if (
                sub in _CMD16_OBSERVATION_BACKED_SUBS
                or sub in _CMD16_OBSERVATION_BACKED_VALUE_SUBS
            ):
                # Mirror write migrated to the StateStore observation pipeline
                # (MOR-437); only the legacy notify event below still fires.
                pass
            elif sub in _CMD16_RECEIVER_BOOL_FIELDS:
                setattr(rx, _CMD16_RECEIVER_BOOL_FIELDS[sub], bool(val))
            elif sub in _CMD16_RECEIVER_VALUE_FIELDS:
                field, _ = _CMD16_RECEIVER_VALUE_FIELDS[sub]
                setattr(rx, field, ((val >> 4) & 0x0F) * 10 + (val & 0x0F))
            elif sub in _CMD16_GLOBAL_BOOL_FIELDS:
                setattr(rs, _CMD16_GLOBAL_BOOL_FIELDS[sub], bool(val))
            elif sub in _CMD16_GLOBAL_VALUE_FIELDS:
                field, _ = _CMD16_GLOBAL_VALUE_FIELDS[sub]
                setattr(rs, field, ((val >> 4) & 0x0F) * 10 + (val & 0x0F))
            event_name = _CMD16_NOTIFY_EVENTS.get(sub)
            if event_name is not None:
                if (
                    sub in _CMD16_RECEIVER_BOOL_FIELDS
                    or sub in _CMD16_GLOBAL_BOOL_FIELDS
                ):
                    self._notify_change(event_name, {"on": bool(val)})
                elif (
                    sub in _CMD16_RECEIVER_VALUE_FIELDS
                    or sub in _CMD16_GLOBAL_VALUE_FIELDS
                ):
                    decoded = ((val >> 4) & 0x0F) * 10 + (val & 0x0F)
                    self._notify_change(event_name, {"value": decoded})

    def _handle_1a(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x1A: CTL mem levels + AF mute. Filter width (0x03), AGC time
        # constant (0x04) and data mode (0x06) are now observation-backed
        # (MOR-437); only the CTL-mem levels (0x05) and AF mute (0x09) still
        # mirror into RadioState here.
        sub = frame.sub
        if sub == 0x05:
            for prefix, (
                field,
                bcd_bytes,
            ) in _CMD1A_CTL_MEM_LEVEL_FIELDS.items():
                if frame.data.startswith(prefix):
                    # vox_delay's mirror write was migrated to the StateStore
                    # observation pipeline (MOR-459); ``_observations_from_frame``
                    # is the source of truth and reuses the identical decode.
                    if prefix == _CTL_MEM_VOX_DELAY_PREFIX:
                        break
                    setattr(
                        rs,
                        field,
                        parse_level_response(
                            frame,
                            command=0x1A,
                            sub=0x05,
                            prefix=prefix,
                            bcd_bytes=bcd_bytes,
                        ),
                    )
                    break
        elif sub == 0x09:
            rx.af_mute = parse_bool_response(frame, command=0x1A, sub=0x09)

    def _handle_1b(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x1B: tone/TSQL freq (frequency-encoded). The mirror write for
        # both subs was migrated to the StateStore observation pipeline
        # (MOR-451); ``_observations_from_frame`` is the source of truth and
        # reuses the identical ``_decode_tone_freq`` decode.
        if frame.sub in _CMD1B_OBSERVATION_BACKED_SUBS:
            return

    def _handle_1c(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x1C: PTT (sub 0x00). Tuner status (0x01) and tx-freq monitor
        # (0x03) are now observation-backed (MOR-437); only PTT mirrors here.
        if frame.sub == 0x00:
            if frame.data:
                rs.ptt = bool(frame.data[0])
                session = getattr(self._host, "_control_scope_session", None)
                if isinstance(session, ScopeSession) and frame.data in (
                    b"\x00",
                    b"\x01",
                ):
                    session.notify_tx(rs.ptt)

    def _handle_1e(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x1E: TX band edge (sub 0x01, payload ≥ 10 bytes).
        if frame.sub == 0x01 and len(frame.data) >= 10:
            from rigplane.commands.tx_band import parse_tx_band_edge_response
            from rigplane.radio_state import TxBandEdge

            start_hz, end_hz = parse_tx_band_edge_response(frame.data)
            tx_edge = TxBandEdge(start_hz=start_hz, end_hz=end_hz)
            if tx_edge not in rs.tx_band_edges:
                rs.tx_band_edges.append(tx_edge)

    def _handle_21(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x21: RIT freq, on/off, tx status.
        if frame.sub == 0x00 and len(frame.data) >= 3:
            from rigplane.commands import parse_rit_frequency_response

            rs.rit_freq = parse_rit_frequency_response(frame.data)
        elif frame.sub == 0x01 and frame.data:
            rs.rit_on = bool(frame.data[0])
        elif frame.sub == 0x02 and frame.data:
            rs.rit_tx = bool(frame.data[0])

    def _handle_25(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x25: dual-RX freq by receiver ID (selector 00/01 only).
        if len(frame.data) >= 6 and frame.data[0] in (0, 1):
            from rigplane.types import bcd_decode

            if self._absolute_vfo_readback() or self._vfo_readback() == "unlabeled":
                return
            self._update_selector(
                rs, frame.data[0], freq_hz=bcd_decode(frame.data[1:6])
            )

    def _update_selector(self, rs: "RadioState", selector: int, **fields: Any) -> None:
        if selector == 0 or not self._relative_on_main():
            rx = rs.receiver("SUB" if selector else "MAIN")
            rx.update_selected(**fields)
            if selector == 0 and rx.active_slot is None:
                cache = self._host._state_cache
                if "freq_hz" in fields:
                    cache.update_freq(rx.freq)
                if "data_mode" in fields:
                    cache.update_data_mode(bool(rx.data_mode))
                if "mode" in fields:
                    if rx.mode == UNKNOWN_STATUS:
                        cache.invalidate_mode()
                    else:
                        cache.update_mode(rx.mode, rx.filter)
        elif rs.main.active_slot is None:
            rs.main.unselected_vfo = _replace_dataclass(
                rs.main.unselected_vfo, **fields
            )
        elif rs.main.active_slot == "B":
            rs.main.vfo_a = _replace_dataclass(rs.main.vfo_a, **fields)
        else:
            rs.main.vfo_b = _replace_dataclass(rs.main.vfo_b, **fields)

    def _handle_26(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x26: dual-RX mode by receiver ID + optional data_mode + filter
        # (selector 00/01 only).
        if len(frame.data) >= 2 and frame.data[0] in (0, 1):
            if self._vfo_readback() == "unlabeled":
                return
            fields: dict[str, Any] = {"mode": self._observed_mode(frame.data[1])}
            if len(frame.data) >= 3:
                fields["data_mode"] = frame.data[2]
            if len(frame.data) >= 4:
                fields["filter_num"] = frame.data[3]
            self._update_selector(rs, frame.data[0], **fields)

    def _handle_27(
        self,
        frame: CivFrame,
        rx: Any,
        rs: "RadioState",
    ) -> None:
        # cmd 0x27: scope control (11 sub-subs).
        scope = rs.scope_controls
        if frame.sub == 0x12:
            scope.receiver = parse_scope_main_sub_response(frame)
        elif frame.sub == 0x13:
            scope.dual = parse_scope_single_dual_response(frame)
        elif frame.sub == 0x14:
            receiver, mode = parse_scope_mode_response(frame)
            if receiver is not None and receiver != scope.receiver:
                return
            scope.mode = mode
        elif frame.sub == 0x15:
            receiver, span = parse_scope_span_response(
                frame, self._host._profile.scope_span_presets_hz
            )
            if receiver is not None and receiver != scope.receiver:
                return
            scope.span = span
        elif frame.sub == 0x16:
            receiver, edge = parse_scope_edge_response(frame)
            if receiver is not None and receiver != scope.receiver:
                return
            scope.edge = edge
        elif frame.sub == 0x17:
            receiver, hold = parse_scope_hold_response(frame)
            if receiver is not None and receiver != scope.receiver:
                return
            scope.hold = hold
        elif frame.sub == 0x19:
            receiver, ref_db = parse_scope_ref_response(frame)
            if receiver is not None and receiver != scope.receiver:
                return
            scope.ref_db = ref_db
        elif frame.sub == 0x1A:
            receiver, speed = parse_scope_speed_response(frame)
            if receiver is not None and receiver != scope.receiver:
                return
            scope.speed = speed
        elif frame.sub == 0x1B:
            scope.during_tx = parse_scope_during_tx_response(frame)
        elif frame.sub == 0x1C:
            receiver, center_type = parse_scope_center_type_response(frame)
            if receiver is not None and receiver != scope.receiver:
                return
            scope.center_type = center_type
        elif frame.sub == 0x1D:
            receiver, vbw_narrow = parse_scope_vbw_response(frame)
            if receiver is not None and receiver != scope.receiver:
                return
            scope.vbw_narrow = vbw_narrow
        elif frame.sub == 0x1E:
            scope.fixed_edge = parse_scope_fixed_edge_response(frame)
        elif frame.sub == 0x1F:
            receiver, rbw = parse_scope_rbw_response(frame)
            if receiver is not None and receiver != scope.receiver:
                return
            scope.rbw = rbw

    # Top-level dispatch table for ``_update_radio_state_from_frame``.
    # Keyed by ``frame.command``; sub-cmd dispatch lives inside each
    # handler. 0x03/0x00 (freq) and 0x04/0x01 (mode) share handlers
    # because the unsolicited transceive variants have identical state
    # mutations as their GET-response counterparts.
    _RADIO_STATE_HANDLERS: dict[int, Any] = {
        0x00: _handle_freq,
        0x01: _handle_mode,
        0x03: _handle_freq,
        0x04: _handle_mode,
        0x07: _handle_07,
        0x0E: _handle_0e,
        0x10: _handle_10,
        0x11: _handle_11,
        0x12: _handle_12,
        0x14: _handle_14,
        0x15: _handle_15,
        0x16: _handle_16,
        0x1A: _handle_1a,
        0x1B: _handle_1b,
        0x1C: _handle_1c,
        0x1E: _handle_1e,
        0x21: _handle_21,
        0x25: _handle_25,
        0x26: _handle_26,
        0x27: _handle_27,
    }

    def _stamp_liveness(self, *, notify: bool = False) -> None:
        now = time.monotonic()
        previous = self._host.last_valid_frame_monotonic
        self._host.last_valid_frame_monotonic = now
        session = getattr(self._host, "_control_scope_session", None)
        if isinstance(session, ScopeSession):
            session.on_civ_activity(previous, now)
        if notify:
            self._notify_change("liveness", {})

    def _notify_change(self, event_name: str, data: dict[str, Any]) -> None:
        """Notify server of state change (best-effort)."""
        self._record_state_diagnostic(
            "revision_producing_event",
            "civ_rx.notify",
            event=event_name,
            data=data,
        )
        cb = getattr(self._host, "_on_state_change", None)
        if cb is not None:
            logger.debug("civ-rx: notify %s %s", event_name, data)
            try:
                cb(event_name, data)
            except Exception:
                logger.warning("civ-rx: notify failed", exc_info=True)
        else:
            logger.debug("civ-rx: no callback for %s", event_name)

    def _record_state_diagnostic(self, kind: str, source: str, **details: Any) -> None:
        recorder = getattr(self._host, "_state_diagnostics", None)
        if isinstance(recorder, StateDiagnosticsRecorder):
            recorder.record(kind, source, **details)

    def _publish_scope_mode_observation(
        self, scope_frame: ScopeFrame, *, receiver: int, frame: CivFrame
    ) -> None:
        """Emit a change-detected ``scope_controls.global.display.mode`` write.

        MOR-2222 moved the ``scope_controls.global.display.*`` paths out of
        the acquisition cadence (no more periodic ``0x27`` polls): the
        scope's own reads own them now. The waveform stream (``0x27``/
        ``0x00``) is the one unsolicited source that keeps ``mode`` current
        while it runs, so this republishes it — once per change, not once
        per frame, since the stream runs at up to ~15 fps. ``mode`` is
        validated against its documented 0-3 range (``ScopeFrame.mode``'s
        own docstring; the reply path can never produce anything else) —
        an out-of-range value publishes nothing. ``span`` is republished
        the same way by ``_publish_scope_span_observation`` below
        (MOR-2256, derived through the span-preset table, not a raw
        frequency). ``edge``/``fixed_edge`` are NOT republished: ``edge``
        is a preset index 1-4 with no frame-carried source, and
        ``fixed_edge`` a preset-table record (range_index/edge/start/end)
        with no declared table of legal values to derive it from — those
        stay display-only, carried to the web through the spectrum stream
        itself (``ScopeFrame``), not the StateStore.

        Unlike ``_publish_scope_span_observation`` below, this does NOT
        need an ``out_of_range`` guard: ``mode`` (``ScopeFrame.mode``)
        comes from ``raw_payload[2]``, decoded in
        ``rigplane.scope._ReceiverState.feed`` before the OOR check, and
        is unaffected by it -- only ``start_freq_hz``/``end_freq_hz``
        (which this method never reads) are left as raw, unexpanded
        values when ``out_of_range`` is set (#3063 review, second round;
        checked, confirmed not applicable here).

        The observation is bound to the store's CURRENT provider
        generation before ``apply`` — mirroring
        ``_apply_state_store_observations``'s own pattern below — because
        ``Observation.provider_generation`` defaults to 0 and
        ``StateStore.apply``/``_is_current_observation`` silently rejects
        anything that does not match ``advance_generation``'s bump on
        connect (#3063 review: a connected radio's stream observations
        were dropped from the moment of connect onward). The
        change-detect cache is updated only when ``apply`` reports the
        observation ACCEPTED -- ``changeset.observed_paths`` non-empty,
        the same signal ``StateStore._apply_one``/``_empty_changeset``
        use to distinguish a written observation from a rejected one --
        not merely after the call returns (#3063 review, second round):
        caching on every call, accepted or not, would mean a rejected
        value is never retried once the stream reports that same value
        again.
        """
        if not 0 <= scope_frame.mode <= 3:
            return
        session = getattr(self._host, "_control_scope_session", None)
        if isinstance(session, ScopeSession):
            session.observe("mode", scope_frame.mode, receiver)
        if receiver != self._host._radio_state.scope_controls.receiver:
            return
        last_modes = self._host._scope_stream_last_mode
        if last_modes.get(receiver) == scope_frame.mode:
            return
        store_provider_generation = self._host._state_store.provider_generation
        observation = _replace_dataclass(
            self._observation(
                FieldPath.scope_control("display", "mode"),
                scope_frame.mode,
                frame=frame,
            ),
            provider_generation=store_provider_generation,
        )
        changeset = self._host._state_store.apply(observation)
        if changeset.observed_paths:
            last_modes.clear()
            last_modes[receiver] = scope_frame.mode
        self._record_scheduler_result_for_observation(observation, changeset)
        self._notify_state_store_changed(changeset)

    def _publish_scope_span_observation(
        self, scope_frame: ScopeFrame, *, receiver: int, frame: CivFrame
    ) -> None:
        """Emit a change-detected ``scope_controls.global.display.span`` write.

        Center mode only (``scope_frame.mode == 0``) AND in-range
        (``scope_frame.out_of_range`` is False): when a waveform frame's
        OOR flag is set, ``rigplane.scope._ReceiverState.feed`` returns
        BEFORE the center-mode edge expansion (``center - span``/
        ``center + span``) — ``start_freq_hz``/``end_freq_hz`` are then
        the raw, unexpanded [center, span] pair, not edges, so
        ``end_freq_hz - start_freq_hz`` is ``span - center``, not
        ``2 * span`` (#3063 review, second round: a center-450kHz/
        span-500kHz OOR frame computed index 3 instead of 7 before this
        guard). Publishing from an OOR frame at all would also be
        publishing a span the operator cannot currently see confirmed on
        screen, which the mode/span republish exists to avoid guessing.

        Per the IC-7610 CI-V reference (p.14, "Scope waveform data") and
        the IC-7300 manual, an in-range center-mode payload carries the
        center frequency and the SPAN value itself — the same value the
        ``0x27 0x15`` span table encodes — not half of it.
        ``_ReceiverState.feed`` turns that pair into edges via
        ``center - span``, ``center + span``, so ``end_freq_hz -
        start_freq_hz == 2 * span``. The span to look up is therefore
        ``(end_freq_hz - start_freq_hz) / 2``, computed with an
        exact-division check (a remainder means this width did not come
        from that doubling and is untrustworthy) — not the raw
        difference, which is off by 2x (#3063 review, first round,
        verified against both manuals). Matched EXACTLY against this
        profile's declared ``scope_span_presets_hz`` (``rigs/*.toml``:
        ``[scope].span_presets_hz``, MOR-2258) via the shared
        ``_span_index_for_hz`` helper — the same lookup
        ``parse_scope_span_response`` (the 0x15 reply path) uses against
        the same profile-declared list, so the stream and a typed-getter
        reply agree on what index a given Hz value maps to. No match ->
        publish nothing, and do not clear whatever the field last held:
        a non-matching span is either drift outside the declared presets
        or an unexpected source, not something to overwrite a confirmed
        value with a guess. A profile with no declared presets (empty
        tuple) never matches, so this is a silent no-op for any rig that
        hasn't declared ``[scope].span_presets_hz``.

        SCROLL-C (mode 2) reports the same VFO +/- span window as CENTER,
        so its edges map back to a preset the same way (#4565 pre-review:
        a front-panel span change in SCROLL-C must renew the session's
        cached span, or a later request for the old preset is suppressed).

        FIX and SCROLL-F (modes 1 and 3) publish nothing: span does not
        apply there, and unlike span, there is no declared table of legal
        (start_hz, end_hz) pairs to match a fixed-mode frame's edges against —
        profile ``scope_fixed_edge_ranges`` only maps edges to a legal
        *band*, not to a specific stored (range, edge) preset, and a
        preset's actual edges are radio-side user-configured memory, not
        enumerable data. Publishing here would mean guessing which preset
        is active, which MOR-2256 rules out.

        Same generation-binding and cache-after-ACCEPTED-apply ordering
        as ``_publish_scope_mode_observation`` above — see its docstring.
        """
        if scope_frame.mode not in (0, 2) or scope_frame.out_of_range:
            return
        width_hz = scope_frame.end_freq_hz - scope_frame.start_freq_hz
        profile = self._host._profile
        if profile.scope_span_preset_semantics == "full_width":
            # A ``full_width`` preset (RadioProfile.scope_span_preset_semantics)
            # is the whole display width: the Xiegu G7250 sends 27 15 as
            # 192000 and its center-mode waveform as center +/- 96000 (LIVE
            # G7250 LAN 2026-11-13, MOR-4436), so the width itself is the
            # preset to look up.
            span_hz = width_hz
        else:
            if width_hz % 2 != 0:
                return
            span_hz = width_hz // 2
        presets = profile.scope_span_presets_hz
        span = _span_index_for_hz(span_hz, presets)
        if span is None:
            return
        session = getattr(self._host, "_control_scope_session", None)
        if isinstance(session, ScopeSession):
            session.observe("span", span, receiver)
        if receiver != self._host._radio_state.scope_controls.receiver:
            return
        last_spans = self._host._scope_stream_last_span
        if last_spans.get(receiver) == span:
            return
        store_provider_generation = self._host._state_store.provider_generation
        observation = _replace_dataclass(
            self._observation(
                FieldPath.scope_control("display", "span"),
                span,
                frame=frame,
            ),
            provider_generation=store_provider_generation,
        )
        changeset = self._host._state_store.apply(observation)
        if changeset.observed_paths:
            last_spans.clear()
            last_spans[receiver] = span
        self._record_scheduler_result_for_observation(observation, changeset)
        self._notify_state_store_changed(changeset)

    def _publish_scope_frame(self, frame: ScopeFrame) -> None:
        """Publish a frame to the registered callback and SDK adapters."""
        session = getattr(self._host, "_control_scope_session", None)
        if isinstance(session, ScopeSession):
            session.on_frame(frame)
        callback = self._host._scope_callback
        if callback is not None:
            try:
                callback(frame)
            except Exception:
                logger.exception("Scope callback raised an exception")
        if self._host._scope_stream_callbacks:
            for stream_callback in tuple(self._host._scope_stream_callbacks):
                stream_callback(frame)

    def _check_connected(self) -> None:
        """Raise ConnectionError if not connected."""
        ctrl = getattr(self._host, "_ctrl_transport", None)
        ctrl_alive = bool(ctrl and getattr(ctrl, "_udp_transport", None) is not None)
        recovering = bool(getattr(self._host, "_civ_recovering", False))
        if not self._host._connected or self._host._civ_transport is None:
            if ctrl_alive and recovering:
                return
            raise ConnectionError("Not connected to radio")

    @staticmethod
    def _retrieve_fast_reconnect_exception(task: asyncio.Task[None]) -> None:
        """Retrieve a finished fast-reconnect task's outcome (MOR-2083).

        A poller whose wait timed out abandons the task while it keeps
        running; without retrieval asyncio would log "exception was never
        retrieved" when it later fails.
        """
        if not task.cancelled():
            task.exception()

    def _get_or_start_fast_reconnect_task(self) -> asyncio.Task[None]:
        """Return the one in-flight fast-reconnect task, starting it if needed."""
        task = self._fast_reconnect_task
        if task is None or task.done():
            task = asyncio.ensure_future(self._host.soft_reconnect())
            task.add_done_callback(self._retrieve_fast_reconnect_exception)
            self._fast_reconnect_task = task
        return task

    async def _await_fast_soft_reconnect(self, deadline: float) -> None:
        """Run one fast soft_reconnect bounded by ``deadline`` (MOR-2083).

        Returns as soon as CI-V is usable again: the shared recovery goes on
        with its tail (state fetch, audio re-arm, up to 10 s for a silent audio
        port), which a waiting command does not need (MOR-6378).

        The poller's own wait must never cancel the recovery:
        ``host.soft_reconnect()`` coalesces onto the lifecycle's shared
        ``_recover_task`` (also awaited by the watchdog's detached
        recovery), so a bare ``asyncio.wait_for`` here would kill the
        lifecycle's retry ladder on a poller timeout. Instead the call runs
        as its own task and only this wait is abandoned — ``asyncio.wait``
        never cancels the waited task. On expiry this raises the same
        ``TimeoutError("CI-V transport recovery timed out")`` the caller
        raises at the deadline, so a lock held by the caller is released
        promptly. Outcome handling is unchanged: ``ConnectionError``/
        ``TimeoutError``/``OSError`` -> debug, anything else -> warning.
        The caller's own ``CancelledError`` propagates from the wait.
        """
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("CI-V transport recovery timed out")
        task = self._get_or_start_fast_reconnect_task()
        while True:
            done, _ = await asyncio.wait({task}, timeout=min(0.2, remaining))
            if done:
                break
            if self._host._civ_transport is not None and self._host._connected:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("CI-V transport recovery timed out")
        try:
            task.result()
        except (ConnectionError, TimeoutError, OSError) as exc:
            logger.debug(
                "Fast CI-V soft_reconnect attempt failed: %s",
                exc,
            )
        except asyncio.CancelledError:
            # The task itself was cancelled (e.g. the lifecycle's own
            # disconnect cancelled the shared recovery); the caller's own
            # cancellation already propagated via the wait.
            logger.debug("Fast CI-V soft_reconnect attempt was cancelled")
        except Exception:
            logger.warning(
                "Fast CI-V soft_reconnect: unexpected error",
                exc_info=True,
            )

    def _handoff_in_progress(self) -> bool:
        """A login is in flight or the watchdog still owes its recovery handoff."""
        lifecycle = self._host._session_lifecycle
        if lifecycle.connect_in_flight():
            return True
        live = self._reconnect_task
        if live is None or live.done():
            return False
        return not lifecycle.recovery_in_flight()

    async def _wait_for_civ_transport_recovery(
        self, timeout: "float | None" = None
    ) -> None:
        """Wait for CI-V transport recovery or trigger a fast soft-reconnect.

        Never a second recovery beside the data watchdog's own hand-off
        (MOR-5569): until that hand-off starts the lifecycle recovery, this
        wait only waits.
        """
        wait_timeout = (
            timeout
            if timeout is not None
            else getattr(self._host, "_civ_recovery_wait_timeout", 12.0)
        )
        deadline = time.monotonic() + max(0.5, float(wait_timeout))
        fast_attempted = False

        while time.monotonic() < deadline:
            ctrl = getattr(self._host, "_ctrl_transport", None)
            ctrl_alive = bool(
                ctrl and getattr(ctrl, "_udp_transport", None) is not None
            )
            if not ctrl_alive:
                raise ConnectionError("Not connected to radio")

            civ_t = getattr(self._host, "_civ_transport", None)
            if civ_t is not None and getattr(self._host, "_connected", False):
                return

            # Kick a fast soft_reconnect not only when the transport is gone,
            # but also when a transport object lingers in a stalled state
            # (``already_open_stalled``): the radio dropped, the stream is dead,
            # yet the FD still exists.  Previously this branch only fired for a
            # ``None`` transport, so a stalled transport spun here to timeout
            # without ever progressing recovery — the #1217 freeze.  With the
            # rebuild-on-stall fix in ``soft_reconnect``, kicking it now makes
            # the poller actively drive recovery.
            #
            # Not while the watchdog's own recovery still owes the lifecycle
            # its hand-off (MOR-5569). Between ``_force_cleanup_civ`` and that
            # ``soft_reconnect()`` the recovery releases the control session;
            # a kick inside that release ran the lifecycle recovery as a
            # second driver on the same transports. The re-login completed
            # first, the release then lost the old socket's close
            # confirmation behind the new endpoint, waited out its 1 s bound,
            # and its tail (``conn_state = DISCONNECTED``) landed on the fresh
            # session: the lifecycle stayed CONNECTED and nothing ever
            # reconnected. Once the lifecycle recovery runs, a kick only
            # coalesces onto it, as before.
            stalled = civ_t is not None and not getattr(self._host, "_connected", False)
            if (
                (civ_t is None or stalled)
                and not fast_attempted
                and not self._handoff_in_progress()
            ):
                fast_attempted = True
                lock = getattr(self._host, "_civ_recovery_lock", None)
                if isinstance(lock, asyncio.Lock):
                    async with lock:
                        civ_t2 = getattr(self._host, "_civ_transport", None)
                        still_stalled = civ_t2 is not None and not getattr(
                            self._host, "_connected", False
                        )
                        if (
                            (civ_t2 is None or still_stalled)
                            and ctrl_alive
                            and not self._handoff_in_progress()
                        ):
                            await self._await_fast_soft_reconnect(deadline)
                else:
                    await self._await_fast_soft_reconnect(deadline)

            await asyncio.sleep(0.2)

        raise TimeoutError("CI-V transport recovery timed out")

    def _wrap_civ(self, civ_frame: bytes) -> bytes:
        """Wrap a CI-V frame in a UDP data packet for the CI-V port."""
        import struct

        assert self._host._civ_transport is not None
        total_len = CIV_HEADER_SIZE + len(civ_frame)
        pkt = bytearray(total_len)
        struct.pack_into("<I", pkt, 0, total_len)
        struct.pack_into("<H", pkt, 4, 0x00)
        struct.pack_into("<I", pkt, 8, self._host._civ_transport.my_id)
        struct.pack_into("<I", pkt, 0x0C, self._host._civ_transport.remote_id)
        pkt[0x10] = 0xC1
        struct.pack_into("<H", pkt, 0x11, len(civ_frame))
        struct.pack_into(">H", pkt, 0x13, self._host._civ_send_seq)
        self._host._civ_send_seq = (self._host._civ_send_seq + 1) & 0xFFFF
        pkt[CIV_HEADER_SIZE:] = civ_frame
        return bytes(pkt)

    async def _send_civ_raw(
        self,
        civ_frame: bytes,
        *,
        priority: Priority = Priority.NORMAL,
        key: "str | None" = None,
        dedupe: bool = False,
        wait_response: bool = True,
        timeout: "float | None" = None,
        reply_timeout: float | None = None,
        wait_dispatch: bool = True,
        is_current: Callable[[], bool] | None = None,
    ) -> "CivFrame | None":
        """Enqueue a CI-V command and wait for its response."""
        transport = self._host._civ_transport
        composition = getattr(self._host, "_managed_tx_composition", None)
        retiring_release = (
            transport is not None
            and getattr(composition, "retiring_command_path", None) is transport
            and priority in (Priority.FORCE_RELEASE, Priority.ABORT)
            and is_current is not None
        )
        if transport is None or (not self._host._connected and not retiring_release):
            command_map = self._host._profile.command_map
            body = unwrap_receiver_prefix(civ_frame[4:-1])
            cw_start = (
                command_map is not None
                and command_map.has("send_cw")
                and body.startswith(bytes(command_map.get("send_cw")))
                and (
                    not command_map.has("stop_cw")
                    or body
                    != stop_cw(to_addr=self._host._radio_addr, cmd_map=command_map)[
                        4:-1
                    ]
                )
            )
            if cw_start or (
                classify_raw_civ_frame_tx_family(civ_frame) is not False
                and not is_exact_raw_dekey_frame(civ_frame)
            ):
                raise StaleBeforeWireError("CI-V transport unavailable before dispatch")
            try:
                await self._wait_for_civ_transport_recovery(timeout=timeout)
            except (ConnectionError, TimeoutError, asyncio.TimeoutError) as exc:
                raise StaleBeforeWireError(
                    "CI-V transport unavailable before dispatch"
                ) from exc
        assert self._host._civ_transport is not None
        self._ensure_civ_runtime()
        # The commander's worker runs outside the caller's context.
        correlation = mode_write_correlation.get()
        tracked: dict[str, Any] = (
            {"correlation": correlation}
            if correlation is not None and self.write_outcomes.tracks(civ_frame)
            else {}
        )

        async def dispatch() -> CivFrame | None:
            return await self._execute_civ_raw(
                civ_frame,
                wait_response=wait_response,
                is_current=is_current,
                reply_timeout=reply_timeout,
                **tracked,
            )

        if self._host._commander is None:
            coro = dispatch()
            if timeout is not None:
                return await asyncio.wait_for(coro, timeout=timeout)
            return await coro

        return await self._host._commander.send(
            civ_frame,
            priority=priority,
            key=key,
            dedupe=dedupe,
            wait_response=wait_response,
            timeout=timeout,
            wait_dispatch=wait_dispatch,
            is_current=is_current,
            **({"dispatch": dispatch} if reply_timeout is not None or tracked else {}),
        )

    def _profile_memory_address_len(self) -> int | None:
        """The loaded profile's ``1A 00`` address length, or None.

        MOR-6205: the read-or-write decision and the reply matcher both
        take the length from the profile's ``[memory]`` addressing via
        ``memory_address_len``. A profile with no memory section
        (or an unknown addressing) answers None: ``1A 00`` then stays a
        SET.
        """
        memory = getattr(self._host._profile, "memory", None)
        if memory is None:
            return None
        try:
            return memory_address_len(memory)
        except ValueError:
            return None

    def _civ_expects_response(self, frame: CivFrame) -> bool:
        """Determine if a CI-V frame expects a data RESPONSE or just an ACK/NAK."""
        if frame.command in (0x03, 0x04):
            return True
        if frame.command in (0x25, 0x26):
            # A GET carries only the selected/unselected selector. Adding
            # frequency or mode data is a SET whose completion is ACK/NAK.
            return len(frame.data) <= 1
        if frame.command == 0x07:
            # Only the dual-watch (0xC2) and main/sub-band (0xD2) queries read
            # data back; every other 0x07 form selects (the bare 07 is "Select
            # the VFO mode") and is answered with an ACK/NAK, like 0x08 below
            # (MOR-5759: a bare 07 misclassified as a read never settles on
            # the radio's ACK and the caller waits out the whole window).
            return frame.data in (b"\xc2", b"\xd2")
        if frame.command == 0x1A and frame.sub == 0x05 and len(frame.data) == 2:
            return True
        if frame.command == 0x1A and frame.sub == 0x01 and len(frame.data) == 2:
            # Band Stacking Register read: 1A 01 <band> <register>
            return True
        address_len = self._profile_memory_address_len()
        if (
            frame.command == 0x1A
            and frame.sub == 0x00
            and address_len is not None
            and len(frame.data) == address_len
            and frame.data[-1:] != b"\xff"
        ):
            # Memory channel read: 1A 00 + the profile's own address. A
            # clear writes FF after the address, a write carries a whole
            # record -- both longer than the address, both SETs (MOR-6205).
            return True
        if frame.command in (0x08, 0x09, 0x17):
            # Memory select (08) and memory write (09) both expect ACK/NAK,
            # including their bare forms.
            return False
        if frame.command == 0x27:
            # Scope-control GETs for subs 0x14, 0x15, 0x16, 0x17, 0x19, 0x1A,
            # 0x1D, 0x1F may carry a single receiver-prefix byte (00=MAIN,
            # 01=SUB) and still expect a data response. Subs without prefix
            # (0x12, 0x13, 0x1B, 0x1C) keep the empty-data heuristic.
            _SCOPE_GET_WITH_RX_PREFIX = (
                0x14,
                0x15,
                0x16,
                0x17,
                0x19,
                0x1A,
                0x1D,
                0x1F,
            )
            if frame.sub in _SCOPE_GET_WITH_RX_PREFIX:
                return len(frame.data) <= 1
            if frame.sub == 0x1E:
                # Fixed-edge GET requires a 2-byte <range><edge> selector
                # (MOR-662); the SET carries the 12-byte bounds payload.
                return len(frame.data) <= 2
            return len(frame.data) == 0
        return len(frame.data) == 0

    async def read_civ_after_dispatch(self, civ_frame: bytes) -> CivFrame:
        """Queue a read's send, then collect its tracked answer off the worker."""
        self._check_connected()
        if self._host._civ_transport is None or not self._host._connected:
            await self._wait_for_civ_transport_recovery()
        self._ensure_civ_runtime()
        tracker = self._host._civ_request_tracker
        epoch = self._host._civ_epoch
        receipt: _ReadReceipt = asyncio.get_running_loop().create_future()
        active = True

        def current() -> bool:
            return (
                active
                and self._host._civ_request_tracker is tracker
                and self._host._civ_epoch == epoch
            )

        async def dispatch() -> CivFrame | None:
            return await self._execute_civ_raw(
                civ_frame, is_current=current, deferred_read=receipt
            )

        try:
            commander = self._host._commander
            if commander is None:
                await dispatch()
            else:
                await commander.send(civ_frame, dispatch=dispatch)
            pending, nak = receipt.result()
            done, _ = await asyncio.wait(
                (pending, nak),
                timeout=self._host._civ_get_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not current():
                raise ConnectionError("CI-V read belongs to a retired session")
            if pending in done:
                return pending.result()
            if nak in done:
                nak.result()
                raise CommandRejectedError("CI-V read refused (NAK)")
            tracker.note_timeout()
            raise TimeoutError("CI-V response timed out")
        finally:
            active = False
            # Before handoff the dispatch still owns the waiters.
            if not receipt.cancel():
                for waiter in receipt.result():
                    tracker.unregister(waiter)
                    if not waiter.done():
                        waiter.cancel()
                    elif not waiter.cancelled():
                        waiter.exception()

    async def _execute_civ_raw(
        self,
        civ_frame: bytes,
        wait_response: bool = True,
        *,
        is_current: Callable[[], bool] | None = None,
        deferred_read: _ReadReceipt | None = None,
        reply_timeout: float | None = None,
        correlation: ModeWriteCorrelation | None = None,
    ) -> "CivFrame | None":
        """Execute one CI-V command via request tracker (serialized by worker).

        A response-expecting read settles on the first of its data response
        or its NAK-only ACK waiter (``CivRequestTracker.register_ack`` with
        ``nak_only=True``): a refusal logs ``CI-V command 0x%02X refused
        (NAK)`` and raises
        :class:`~rigplane.core.exceptions.CommandRejectedError` instead of
        waiting out ``_civ_get_timeout`` and reporting a timeout. A refusal
        names no command, so a late ``0xFA`` to an earlier
        ``wait_response=False`` write whose ACK sink was already dropped can
        settle this read — the same exposure the write branch
        (``register_ack(wait=True)``) and the raw transaction path's
        ``nak_terminal=True`` default already carry.
        """
        if self._host._civ_transport is None:
            raise StaleBeforeWireError("Not connected to radio")
        self._ensure_civ_runtime()
        transport = self._host._civ_transport
        tracker = self._host._civ_request_tracker
        epoch = self._host._civ_epoch

        # Once the frame is written, a limit on its write no longer counts.
        still = is_current

        def current_error(
            check: Callable[[], bool] | None, *, pre_wire: bool = False
        ) -> ConnectionError | None:
            if (
                self._host._civ_transport is not transport
                or self._host._civ_request_tracker is not tracker
                or self._host._civ_epoch != epoch
            ):
                error_type = StaleBeforeWireError if pre_wire else ConnectionError
                return error_type("CI-V execution belongs to a retired session")
            try:
                current = check is None or check()
            except Exception:
                current = False
            if current:
                return None
            # A refusal this side of the send proves the frame never
            # reached the wire (MOR-3743): carry the subclass so the
            # split-mode read-modify-write may retry. Before the send
            # that is any check here; inside the send it is only the
            # transport's own ``is_current`` guard refusal — ``sent`` is
            # reset for nothing else once submission has begun. Every
            # check after the send keeps the plain error — the frame
            # may already be applied and must not be repeated.
            if pre_wire:
                return StaleBeforeWireError("managed TX attempt is stale")
            return ConnectionError("managed TX attempt is stale")

        def check_current(*, pre_wire: bool = False) -> None:
            if error := current_error(still, pre_wire=pre_wire):
                raise error

        def write_is_current() -> bool:
            return current_error(is_current) is None and not (
                withheld and self.write_outcomes.transmitting()
            )

        parsed_frame = parse_civ_frame(civ_frame)
        request_key = _response_key(parsed_frame, self._profile_memory_address_len())
        expects_response = self._civ_expects_response(parsed_frame)
        # A question about a write's outcome leaves the link to a transmission
        # that started after it was queued; the transport asks before writing.
        withheld = not wait_response and self.write_outcomes.asked(parsed_frame)
        guard = {"is_current": write_is_current} if is_current or withheld else {}
        if deferred_read is not None and (not wait_response or not expects_response):
            raise ValueError("deferred CI-V response requires a read")

        self._cleanup_stale_civ_waiters()

        if not wait_response:
            ack_sink_token: "int | None" = None

            # Reads take a sink as well as writes: a refusal is a bare FA that
            # names no command, and it must land on the read it answers
            # (MOR-2748, MOR-4384).
            token_or_future = tracker.register_ack(
                wait=False,
                response_key=request_key if expects_response else None,
                refused_read=(
                    read_identity_from_frame(parsed_frame) if expects_response else None
                ),
                write_identity=(
                    read_identity_from_frame(parsed_frame)
                    if not expects_response
                    else None
                ),
            )
            if isinstance(token_or_future, int):
                ack_sink_token = token_or_future

            sent = False
            try:
                self.start_pump()
                now = time.monotonic()
                delta = now - self._host._last_civ_send_monotonic
                if delta < self._host._civ_min_interval:
                    await asyncio.sleep(self._host._civ_min_interval - delta)

                check_current(pre_wire=True)
                pkt = self._wrap_civ(civ_frame)
                # Submission begins at this call: the transport may write
                # before any of its own awaits (the serial link writes,
                # then drains), so every failure from here on is
                # potentially sent and must not be retried (MOR-3743).
                # The one exception is the transport's own explicit
                # refusal — its ``is_current`` guard raising
                # ``CommandError`` before it writes anything — which
                # proves the frame never left this side.
                sent = True
                if ack_sink_token is not None:
                    tracker.mark_sent(time.monotonic(), token=ack_sink_token)
                try:
                    await self._send_ptt_accounted(
                        transport,
                        pkt,
                        parsed_frame,
                        is_current,
                        guard.get("is_current"),
                        correlation,
                    )
                except CommandError:
                    # The transport refused before writing: the one
                    # failure behind the call still provably pre-wire.
                    sent = False
                    raise
                # The packet left the wire: stamp before the currency checks
                # below so a cancel or a stale attempt still paces the next
                # send from this one.
                self._host._last_civ_send_monotonic = time.monotonic()
                check_current()
            except (Exception, asyncio.CancelledError) as exc:
                if ack_sink_token is not None:
                    tracker.unregister_ack_sink(ack_sink_token)
                if not isinstance(exc, asyncio.CancelledError):
                    check_current(pre_wire=not sent)
                raise

            return None

        check_current(pre_wire=True)

        pending: "asyncio.Future[CivFrame] | None" = None
        nak_pending: "asyncio.Future[CivFrame] | None" = None
        sent = False
        try:
            if expects_response:
                pending = tracker.register_response(request_key)
                # A refusal is a bare 0xFA that names no command, and
                # ``CivRequestTracker.resolve`` hands ACK/NAK frames to ACK
                # waiters only, so without a waiter here the refusal parked
                # in the orphan backlog while the read waited out the whole
                # answer window (MOR-3297). Same call shape as the raw
                # transaction path's ``nak_terminal=True`` default
                # (``_register_civ_data_transaction``); ``consume_backlog=False``
                # because anything already parked belongs to another command.
                nak_or_token = tracker.register_ack(
                    wait=True,
                    consume_backlog=False,
                    nak_only=True,
                    paired_with=pending,
                )
                if isinstance(nak_or_token, int):
                    raise RuntimeError("ACK waiter registration returned sink token")
                nak_pending = nak_or_token
            else:
                # ``consume_backlog=False``: this waiter is registered before
                # the frame is sent, so anything already in the orphan ACK/NAK
                # backlog is necessarily some other command's.  The claim pops
                # the oldest entry whatever it is, so it charges a stranger's
                # NAK to this command -- or, worse, settles it from a stranger's
                # ACK, reporting success for a write the radio never answered.
                pending_or_token = tracker.register_ack(
                    wait=True,
                    consume_backlog=False,
                    write_identity=read_identity_from_frame(parsed_frame),
                )
                if isinstance(pending_or_token, int):
                    raise RuntimeError("ACK waiter registration returned sink token")
                pending = pending_or_token

            self.start_pump()

            now = time.monotonic()
            delta = now - self._host._last_civ_send_monotonic
            if delta < self._host._civ_min_interval:
                await asyncio.sleep(self._host._civ_min_interval - delta)

            check_current(pre_wire=True)
            pkt = self._wrap_civ(civ_frame)
            # Same seam as the fire-and-forget branch above (MOR-3743):
            # submission begins at this call, so failures from here on
            # are potentially sent; only the transport's own guard
            # refusal (``CommandError`` before it writes) is provably
            # pre-wire.
            sent = True
            assert pending is not None
            tracker.mark_sent(
                time.monotonic(),
                futures=(pending,) if nak_pending is None else (pending, nak_pending),
            )
            try:
                await self._send_ptt_accounted(
                    transport,
                    pkt,
                    parsed_frame,
                    is_current,
                    guard.get("is_current"),
                    correlation,
                )
            except CommandError:
                # The transport refused before writing: the one failure
                # behind the call still provably pre-wire.
                sent = False
                raise
            note_written(is_current)
            still = holds_after_write(is_current)
            check_current()
            self._host._last_civ_send_monotonic = time.monotonic()
            assert pending is not None
            # The answer window is spent from here, not from method entry:
            # ``_civ_get_timeout`` bounds how long the *radio* may take,
            # while the ``_civ_min_interval`` gap above is this side's own
            # scheduling.  Charging them to one budget cost a command sent
            # inside the pacing gap that whole gap of answer window, and all
            # of it whenever the pacing sleep overshot the remainder --
            # ``tests/test_radio.py:
            # TestResponseDeadlineOpensAtSend`` fails on that mis-charge.
            if deferred_read is not None:
                assert nak_pending is not None
                deferred_read.set_result((pending, nak_pending))
                pending = nak_pending = None  # The reader now owns cleanup.
                return None
            waiters: tuple[asyncio.Future[CivFrame], ...] = (
                (pending, nak_pending) if nak_pending is not None else (pending,)
            )
            done, _ = await asyncio.wait(
                waiters,
                timeout=(
                    self._host._civ_get_timeout
                    if reply_timeout is None
                    else reply_timeout
                ),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                check_current()
                tracker.note_timeout()
                logger.debug(
                    "CI-V command 0x%02X timed out",
                    request_key.command,
                )
                if reply_timeout is not None:
                    return None
                raise TimeoutError("CI-V response timed out")
            if pending in done:
                check_current()
                return pending.result()
            assert nak_pending is not None
            # A future settled with a *result* carries the 0xFA frame; one
            # settled by a generation advance or stale cleanup carries an
            # exception that ``result()`` re-raises here.
            nak_pending.result()
            logger.debug(
                "CI-V command 0x%02X refused (NAK); request=%s",
                request_key.command,
                civ_frame.hex(" "),
            )
            raise CommandRejectedError(
                f"CI-V command 0x{request_key.command:02X} refused (NAK); "
                f"request={civ_frame.hex(' ')}"
            )
        except Exception:
            check_current(pre_wire=not sent)
            raise
        finally:
            if pending is not None:
                tracker.unregister(pending)
                if not pending.done():
                    pending.cancel()
                elif not pending.cancelled():
                    pending.exception()
                # A sent write left without its FB/FA may still be answered.
                if (
                    sent
                    and not expects_response
                    and (pending.cancelled() or pending.exception() is not None)
                ):
                    tracker.note_ack_unclaimed()
            if nak_pending is not None:
                tracker.unregister(nak_pending)
                if not nak_pending.done():
                    nak_pending.cancel()
                elif not nak_pending.cancelled():
                    nak_pending.exception()
