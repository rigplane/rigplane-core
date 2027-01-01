"""WebSocket + HTTP server for the rigplane Web UI.

Implements:
- Minimal asyncio HTTP server (no external deps)
- RFC 6455 WebSocket upgrade
- HTTP endpoints: GET /, GET /api/v1/info, GET /api/v1/capabilities
- WebSocket channels: /api/v1/ws, /api/v1/scope, /api/v1/audio

Architecture
------------
Single asyncio.start_server accepts raw TCP. For each connection:
1. Read HTTP request line + headers
2. If Upgrade: websocket → perform RFC 6455 handshake, route to WS handler
3. Else → serve HTTP response (static file or JSON API)

The server holds an optional radio protocol instance and uses it for
command dispatch and scope data delivery.
"""

from __future__ import annotations

import asyncio
import copy
import ctypes
import ctypes.util
import functools
import gzip as _gzip
import ipaddress
import binascii
import contextlib
import hashlib
import json
import logging
import math
import mimetypes
import os
import pathlib
import signal as _signal
import sys
import threading
import time
import urllib.parse
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Mapping,
)
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from inspect import getattr_static
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol, TextIO, cast

from .. import __version__
from .._bounded_queue import BoundedQueue
from ..audio.route import resolve_audio_route
from ..commands._frame import build_civ_frame
from ..core.acquisition_scheduler import (
    AcquisitionScheduler,
    MeterObservationCoalescer,
    RadioStateModelService,
    StateFreshnessService,
    civ_transport_budget_hz,
)
from ..core.state_diagnostics import StateDiagnosticsRecorder
from ..core.command_service import (
    COMMAND_OUTCOME_INVALIDATED,
    FrequencyRefusal,
    CommandExecutionResult,
    CommandService,
    command_intent_from_request,
)
from ..core.command_dispatch import (
    CommandUnsupportedError,
    command_descriptor,
    prepare_command_intent,
)
from ..core.exceptions import (
    CommandError,
    CommandRejectedError,
    MemoryStoreRejectedError,
    RadioSessionBusyError,
    RadioSessionHeldError,
    ReceiverNotSelectedError,
    VfoNotRestoredError,
)
from ..core.exceptions import ConnectionError as RadioConnectionError
from ..profiles import MemoryWriteUnverifiedError, RadioProfile
from ..core.state_pipeline_contracts import (
    CommandIntent,
    CommandLifecycleEvent,
    CommandSource,
    FieldPath,
    Observation,
    SourceMetadata,
)
from ..core.radio_transport import RadioTransport, control_transport_of
from ..core.state_acquisition_policy import UnavailableReason
from ..diagnostics.redaction import redact_credentials, redact_tokens
from ..core.state_store import FreshnessState, StateSnapshot, StateStore
from ..core.transport import IcomTransport
from ..core.tx_observation import (
    OBSERVED_PTT_PATH,
    ObservedPtt,
    TxMeterLog,
    project_observed_ptt,
)
from ..runtime._poller_types import POSITIVE_TX_ADMISSION_REJECTED, SetMode
from ..runtime._state_queries import acquisition_profile_for_transport
from ..runtime.controller_authority import (
    ControllerAuthority,
    ControllerError,
    ControllerTicket,
    without_controller_ticket,
)
from ..runtime.local_tx_work import ReceivedWork, running_received_work
from ..runtime.managed_tx_authority import ManagedTxAuthority
from ..runtime.managed_tx_composition import ManagedTxPublicationObservable
from ..runtime.managed_tx_state import (
    ManagedTxActuationRefused,
    ManagedTxIntentKind,
    ManagedTxOutcome,
    ManagedTxRefusalReason,
    submission_refusal_reason,
)
from ..runtime.tx_gate import tx_gate_open
from ..runtime.tx_interlock import (
    RECEIVE_ONLY_REASON_CODE,
    RfState,
    TxInterlockRefusal,
    classify_raw_civ_frame_tx_family,
    is_exact_raw_dekey_frame,
    is_exact_raw_transmission_end_frame,
    resolve_rf_state,
    send_civ_frame,
)
from ..sdr import (
    IqSource,
    IqSourceSpec,
    SdrConfig,
    SoapySourceSpec,
)
from ..sdr.controller import IqTxSink, SdrScopeController
from ..sdr.runtime import build_source
from ..sdr.scope_source import FRAME_STALE_S, IqFftSource, iq_scope_capabilities
from ..sdr.stream_hub import IqStationState, IqStreamHub
from ..sdr.types import (
    IqDisplayConfig,
    IqFailureReason,
    IqSourceError,
    IqSourceStatsSnapshot,
)
from ..scope.hub import ScopeHub
from ..scope.models import ScopeTarget, SourceCapabilities, SourceKind
from ..runtime.radio_scope_source import RadioScopeSource, radio_scope_capabilities
from .scope_sources import WebScopePcmTap  # noqa: TID251
from ..runtime.scope_session import (
    ScopeHiddenCause,
    ScopeHiddenDiagnostics,
    ScopeSession,
    ScopeSessionProvider,
)
from ..diagnostics.breadcrumbs import add_breadcrumb
from ..audio.scope_source import AudioFftSource
from ..radio_state import RadioState
from ..capabilities import CAP_AUDIO, CAP_DIGITAL_VOICE, CAP_MOD_INPUT_ROUTING
from ..exceptions import TimeoutError as RigplaneTimeoutError
from ..audio.session import AudioSession, AudioSessionEvent
from ..audio.usb_driver import bounded_portaudio_pool
from ..audio_analyzer import AudioAnalyzer
from ..env_config import (
    get_audio_rx_jitter_ceiling_ms,
    get_audio_rx_jitter_floor_ms,
)
from ._delta_encoder import (  # noqa: TID251
    DeltaEncoder,
    StateUpdateFrame,
    copy_state_tree,
    top_level_delta,
)
from .api_contract import (  # noqa: TID251
    SCOPE_SUMMARY_PATH,
    WEB_API_CONTRACT_VERSION,
    CivIngressPayload,
    ConnectionIdentityRecord,
    ConnectionSessionRecord,
    FrontPanelVfoChangeCapability,
    ManagedTransmitCommandReply,
    ManagedTransmitDocument,
    MemoryCapability,
    OperatorStop,
    PreampBandGroup,
    UnappliedWritesCapability,
)
from .handlers.scope_summary import (  # noqa: TID251
    ScopeSummaryQuery,
    collect_scope_summary,
    scope_summary_or_disconnect,
)
from .api_channel import ApiChannelHandler  # noqa: TID251
from .channel_attach import (  # noqa: TID251
    AudioStartHook,
    ATTACH_ACK_KINDS,
    RIGCTL_VERSIONS,
    ChannelAttachedAck,
    ChannelKind,
    ClientChannelParams,
    TransportKind,
)
from .discovery import DiscoveryResponder  # noqa: TID251
from .dx_cluster import DXClusterClient, SpotBuffer  # noqa: TID251
from .handlers import (  # noqa: TID251
    AudioBroadcaster,
    AudioHandler,
    ControlHandler,
    DiagnosticsHandler,
    ScopeHandler,
)
from .handlers.audio import (  # noqa: TID251
    LISTENING_VOICE_MODES,
    ListeningPipelineFactory,
    VoiceDemodStatus,
    VoiceDemodulatorFactory,
    browser_tx_audio_facts,
    listening_settings_factory,
)
from .handlers.control import _consume_normalized_level_unit  # noqa: TID251
from .handlers.rigctl import OpenRigctlChannel, RigctlChannelHandler  # noqa: TID251
from .handlers.scope import SCOPE_FEATURES, scope_source_caps  # noqa: TID251
from ..core.host_guard import (  # noqa: TID251
    MISDIRECTED_BODY,
    ORIGIN_FORBIDDEN_BODY,
    host_header_allowed,
    same_origin_allowed,
    validate_trusted_origins,
)
from .managed_tx_view import build_managed_tx_view  # noqa: TID251
from .transport.webrtc import webrtc_available  # noqa: TID251
from .transport.webrtc_contract import (  # noqa: TID251
    WebRtcClose,
    WebRtcCloseResult,
    WebRtcIceCandidate,
    WebRtcOffer,
    WebRtcRequestError,
    WebRtcTransportStatus,
)
from .radio_poller import (  # noqa: TID251
    CommandQueue,
    CommandQueueEntry,
    RadioPoller,
)
from .monitor_mute import MonitorMuteState  # noqa: TID251
from .runtime_helpers import (  # noqa: TID251
    build_public_state_payload_from_snapshot,
    classify_radio_health,
    _conn_state_value,
    connection_liveness_payload,
    connection_reply_stamp,
    primary_receiver_snapshot_ids,
    radio_ready,
    projected_runtime_capabilities,
    runtime_capabilities,
    snapshot_field_status_inputs,
    store_has_radio_observation,
)
from .tx_safety_view import build_tx_safety_payload  # noqa: TID251
from .protocol import ScopeSourceCapabilities, encode_scope_frame_v2  # noqa: TID251
from ..ws import WS_KEEPALIVE_INTERVAL, WebSocketConnection  # noqa: TID251
from ..core.reconnect_attempts import (  # noqa: TID251
    ReconnectAttempt,
    ReconnectAttemptRow,
    ReconnectAttemptsCapable,
)
from ..radio_protocol import (
    CivTransactionCapable,
    ProviderOwnedStateCapable,
    ReceiveOnlyCapable,
    attenuator_steps,
    provider_meter_calibrations,
    provider_mode_catalog,
    provider_preamp_values,
    provider_state_vfo_scheme,
    ProviderAcquisitionProfileCapable,
    RadioIdentity,
    RadioIdentityStatus,
    StateStoreCapable,
    UsbAudioTreeWarmupCapable,
    radio_audio_ready,
)

if TYPE_CHECKING:
    from rigplane.audio.bridge import AudioBridge, BridgeDirection

    from ..radio_protocol import Radio
    from ..runtime.managed_tx_composition import ManagedTxCompositionPort
    from .transport.connection import Connection  # noqa: TID251
    from .transport.webrtc_session import WebRtcSessionManager  # noqa: TID251

__all__ = ["WebConfig", "WebServer", "run_web_server"]

logger = logging.getLogger(__name__)

# MOR-3078: how often the deferred audio-bridge auto-start re-checks the
# radio's readiness (connected, no identity hold — MOR-2922). A coarse
# poll — not a hot loop; the wait ends at the radio's answer or the
# server's stop, whichever comes first.
_BRIDGE_DEFER_POLL_S: float = 0.25

# MOR-2880: minimum spacing between refusal WARNINGs, so a page
# hammering the port cannot flood the log.
_REFUSAL_LOG_WINDOW_SECONDS = 10.0


class _RuntimeCapabilitiesFn(Protocol):
    def __call__(self, radio: "Radio | None") -> set[str]: ...


class _ClassifyRadioHealthFn(Protocol):
    def __call__(
        self,
        radio: "Radio | None",
        *,
        server_reachable: bool = True,
        now_monotonic: float | None = None,
        served_with_silent_link: bool = False,
        served_without_port: bool = False,
        operator_disconnected: bool = False,
    ) -> dict[str, Any]: ...


class _PublicStatePayloadFromSnapshotFn(Protocol):
    def __call__(
        self,
        snapshot: StateSnapshot,
        *,
        radio: "Radio | None",
        receiver_count: int,
        availability: Mapping[FieldPath, bool | None] | None = None,
        declared: Collection[FieldPath] | None = None,
        read_refusals: Mapping[FieldPath, str] | None = None,
        mode_blocked_fields: Mapping[FieldPath, str | None] | None = None,
        unavailable_reasons: Mapping[FieldPath, UnavailableReason] | None = None,
        updated_at: str | None = None,
        scope_clients: int = 0,
        control_clients: int = 0,
        audio_clients: int = 0,
        radio_health: dict[str, Any] | None = None,
        health_revision: int = 0,
        monitor_mute: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]: ...


_runtime_capabilities_impl: _RuntimeCapabilitiesFn = runtime_capabilities
_classify_radio_health_impl: _ClassifyRadioHealthFn = classify_radio_health
_build_public_state_payload_from_snapshot_impl: _PublicStatePayloadFromSnapshotFn = (
    build_public_state_payload_from_snapshot
)

# serve_forever's on_tx_release: (the release task, its name, its bound in s).
_TxReleaseHook = Callable[["asyncio.Future[Any]", str, float], None]


def _install_shutdown_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    on_signal: Callable[[], None],
) -> None:
    for sig in (_signal.SIGTERM, _signal.SIGINT):
        try:
            loop.add_signal_handler(sig, on_signal)
        except NotImplementedError:
            _signal.signal(sig, lambda _signum, _frame: on_signal())


_DEFAULT_STATIC_DIR = pathlib.Path(__file__).parent / "static"
# Sentinel default for WebConfig.radio_model. Deliberately not a real rig
# model: callers (CLI) inject the connected radio's model, and an
# unconfigured server must not silently impersonate IC-7610 (MOR-174).
_RADIO_MODEL_UNSPECIFIED = "unspecified"
_MAX_POST_BODY = 256 * 1024  # 256 KiB — hard ceiling for all POST body reads
_MAX_COMMAND_BATCH_STEPS = 128
_COMMAND_BATCH_STEP_TIMEOUT = 10.0
_DELIVERY_EPOCH_ATTEMPTS = 2
_SCOPE_HEALTH_TICK = 1.0
_SCOPE_PAUSE_SILENCE = 3.0
# MOR-4244 (docs/architecture/state-delivery-liveness.md): a state change whose
# delivery key differs only in ``PublicStateDeliveryKey.liveness`` goes out at
# most once per this interval; a content change goes out at once.
LIVENESS_DELIVERY_INTERVAL_S = 1.0
# After any command lifecycle event, liveness-only changes go out unthrottled
# for this long so a same-value post-write read-back confirms the command at once.
COMMAND_FOLLOWUP_WINDOW_S = 3.0
# MOR-5847: the least gap between two state broadcasts to control clients.
# A change inside the gap is held back for the rest of it.
# ``time.monotonic`` is what ``asyncio.sleep`` waits on (a loop's ``time()``
# is that same clock), and MOR-4244's liveness tests pin these windows on
# this module's own ``time`` name.
STATE_BROADCAST_MIN_INTERVAL_S = 0.05
# Digital voice (FreeDV receive, MOR-3139): how long the station waits for
# the USB mode readback confirming the queued mode change before switching
# FreeDV back off and telling the operator why.
DIGITAL_VOICE_USB_CONFIRM_TIMEOUT_S = 5.0


# SDR scope tick cadence (MOR-3157): within the issue's 50-100 ms
# window, faster than the 150 ms retune debounce.
_SDR_TICK_INTERVAL_S = 0.075
# Ceiling on the managed TX rebind that fronts recovery, derived from what the
# rebind actually costs: one provider retirement (a transport disconnect) plus
# one serviced effect chain — the durable OFF write and the authoritative PTT
# read confirming it, that read itself capped by ``_civ_get_timeout``, at most
# 2.0s.  ``ManagedRadioRuntime`` budgets 3.0s for the effect chain alone at
# shutdown, so 5.0s is that budget plus room for the retirement it excludes.
# Past it the link is not slow, it is gone: the OFF is abandoned exactly as a
# refused one is, stays pending in the supervisor for the next reconnect to
# re-arm, and recovery goes on and reopens the scope gate it would have shut.
_MANAGED_TX_REBIND_TIMEOUT = 5.0
_CIV_TRANSACTION_BATCH_STEP_TYPE = "raw_civ_transaction"
_CIV_TRANSACTION_BATCH_STEP_KEYS = frozenset(
    {"type", "id", "command", "sub", "data", "expect", "timeout_ms"}
)
_LEGACY_RECEIVER_FREQ_MODE_FIELDS: tuple[tuple[str, str], ...] = (
    ("freq", "freq_hz"),
    ("mode", "mode"),
    ("filter", "filter"),
    ("data_mode", "data_mode"),
    ("filter_width", "filter_width"),
    ("filter_width_radio_default", "filter_width_radio_default"),
)
_LEGACY_VFO_SLOT_FIELDS: tuple[tuple[str, str], ...] = (
    ("freq_hz", "freq_hz"),
    ("mode", "mode"),
    ("filter_num", "filter_num"),
    ("data_mode", "data_mode"),
)
_LEGACY_RECEIVER_METER_FIELDS: tuple[tuple[str, str, float | None], ...] = (
    ("s_meter", "s_meter", 0.5),
)
_LEGACY_RECEIVER_CONTROL_FIELDS: tuple[tuple[str, str], ...] = (
    ("af_level", "af_level"),
    ("rf_gain", "rf_gain"),
    ("squelch", "squelch"),
    ("att", "att"),
    ("preamp", "preamp"),
    ("pbt_inner", "pbt_inner"),
    ("pbt_outer", "pbt_outer"),
    ("nr_level", "nr_level"),
    ("nb_level", "nb_level"),
    ("if_shift", "if_shift"),
    ("agc", "agc"),
    ("agc_time_constant", "agc_time_constant"),
    ("audio_peak_filter", "audio_peak_filter"),
    ("apf_type_level", "apf_type_level"),
    ("apf_freq", "apf_freq"),
    ("filter_shape", "filter_shape"),
    ("manual_notch_freq", "manual_notch_freq"),
    ("manual_notch_width", "manual_notch_width"),
    ("digisel_shift", "digisel_shift"),
    ("tone_freq", "tone_freq"),
    ("tsql_freq", "tsql_freq"),
)
_LEGACY_RECEIVER_TOGGLE_FIELDS: tuple[tuple[str, str], ...] = (
    ("nb", "nb"),
    ("nr", "nr"),
    ("digisel", "digisel"),
    ("manual_notch", "manual_notch"),
    ("auto_notch", "auto_notch"),
    ("twin_peak_filter", "twin_peak_filter"),
    ("af_mute", "af_mute"),
    ("ipplus", "ipplus"),
    # ``s_meter_sql_open`` was promoted to the neutral ``dcd`` receiver toggle
    # (MOR-466); the StateStore observation + projection alias are now the single
    # source, so the legacy RadioState bridge no longer mirrors it.
    ("apf_on", "apf_on"),
    ("narrow", "narrow"),
    ("repeater_tone", "repeater_tone"),
    ("repeater_tsql", "repeater_tsql"),
)
_LEGACY_RECEIVER_SLOW_STATE_FIELDS: tuple[tuple[str, str], ...] = (
    ("contour", "contour"),
)
_LEGACY_GLOBAL_TX_FIELDS: tuple[tuple[str, str], ...] = (
    ("ptt", "ptt"),
    ("power_on", "power_on"),
    ("split", "split"),
    ("dual_watch", "dual_watch"),
    ("rit_on", "rit_on"),
    ("rit_tx", "rit_tx"),
    ("monitor_on", "monitor_on"),
    ("vox_on", "vox_on"),
    ("compressor_on", "compressor_on"),
    ("main_sub_tracking", "main_sub_tracking"),
    ("dial_lock", "dial_lock"),
)
_LEGACY_GLOBAL_CONTROL_FIELDS: tuple[tuple[str, str], ...] = (
    ("power_level", "power_level"),
    ("tuner_status", "tuner_status"),
    ("rit_freq", "rit_freq"),
    ("cw_pitch", "cw_pitch"),
    ("mic_gain", "mic_gain"),
    ("key_speed", "key_speed"),
    ("notch_filter", "notch_filter"),
    ("compressor_level", "compressor_level"),
    ("break_in_delay", "break_in_delay"),
    ("break_in", "break_in"),
    ("drive_gain", "drive_gain"),
    ("monitor_gain", "monitor_gain"),
    ("vox_gain", "vox_gain"),
    ("anti_vox_gain", "anti_vox_gain"),
    ("vox_delay", "vox_delay"),
    ("ssb_tx_bandwidth", "ssb_tx_bandwidth"),
    ("ref_adjust", "ref_adjust"),
    ("dash_ratio", "dash_ratio"),
    ("nb_depth", "nb_depth"),
    ("nb_width", "nb_width"),
    ("tx_antenna", "tx_antenna"),
)
_LEGACY_GLOBAL_METER_FIELDS: tuple[tuple[str, str, float | None], ...] = (
    ("alc_meter", "alc", 0.5),
    ("power_meter", "power", 0.5),
    ("swr_meter", "swr", 0.5),
    ("comp_meter", "comp", 0.5),
    ("vd_meter", "vd", 0.5),
    ("id_meter", "id", 0.5),
)
_LEGACY_GLOBAL_SLOW_STATE_FIELDS: tuple[tuple[str, str], ...] = (
    ("active", "active"),
    ("scanning", "scanning"),
    ("scan_type", "scan_type"),
    ("scan_resume_mode", "scan_resume_mode"),
    ("tuning_step", "tuning_step"),
    ("overflow", "overflow"),
    ("cw_spot", "cw_spot"),
    ("vfo_select", "vfo_select"),
    ("rx_antenna_1", "rx_antenna_1"),
    ("rx_antenna_2", "rx_antenna_2"),
    ("tx_band_edges", "tx_band_edges"),
    ("scope_controls", "scope_controls"),
    ("yaesu", "yaesu"),
    # Per-DATA-group MOD-input sources (IC-7610 0x1A 05 00 0x91-0x94, MOR-615).
    ("data_off_mod_input", "data_off_mod_input"),
    ("data1_mod_input", "data1_mod_input"),
    ("data2_mod_input", "data2_mod_input"),
    ("data3_mod_input", "data3_mod_input"),
)

_CivTransactionExpect = Literal["none", "ack", "data"]
_MISSING_BATCH_STEP_ID = object()


class _HttpBatchValidationError(ValueError):
    def __init__(self, error: str, message: str) -> None:
        super().__init__(message)
        self.error = error


@dataclass(frozen=True, slots=True)
class _HttpBatchStep:
    index: int
    name: str
    command: Any
    result: dict[str, Any]
    command_id: str | None = None
    source: CommandSource | None = None
    command_service: CommandService | None = None


@dataclass(frozen=True, slots=True)
class _HttpBatchTransactionStep:
    index: int
    step_id: Any
    command: int
    sub: int | None
    data: bytes
    expect: _CivTransactionExpect
    timeout: float


class _HttpCommandCollector:
    def __init__(self) -> None:
        self.commands: list[Any] = []
        self.entries: list[CommandQueueEntry] = []

    def put(
        self,
        command: Any,
        *,
        command_id: str | None = None,
        source: CommandSource | None = None,
        session_id: str | None = None,
        command_service: CommandService | None = None,
    ) -> None:
        self.commands.append(command)
        self.entries.append(
            CommandQueueEntry(
                command,
                command_id=command_id,
                source=source,
                session_id=session_id,
                command_service=command_service,
            )
        )

    def put_ordered(
        self,
        command: Any,
        *,
        future: asyncio.Future[None] | None = None,
        command_id: str | None = None,
        source: CommandSource | None = None,
        session_id: str | None = None,
        command_service: CommandService | None = None,
    ) -> None:
        del future
        self.put(
            command,
            command_id=command_id,
            source=source,
            session_id=session_id,
            command_service=command_service,
        )


def _command_error_code(exc: BaseException) -> str:
    if (
        isinstance(exc, TxInterlockRefusal)
        and exc.reason_code == RECEIVE_ONLY_REASON_CODE
    ):
        # A receive-only refusal already names its stable reason; the batch
        # execute path reports it, not the generic failure code. Every other
        # interlock refusal keeps the answer it had before (command_failed).
        return str(exc.reason_code)
    if isinstance(
        exc,
        (
            MemoryStoreRejectedError,
            MemoryWriteUnverifiedError,
            ReceiverNotSelectedError,
            VfoNotRestoredError,
        ),
    ):
        return str(exc.reason_code)
    if isinstance(exc, CommandUnsupportedError):
        return "unsupported_command"
    if isinstance(exc, CommandRejectedError):
        return "radio_nak"
    if isinstance(exc, (RigplaneTimeoutError, TimeoutError)):
        return "command_timeout"
    return "command_failed"


def _sanitize_error_message(exc: BaseException) -> str:
    """Return a plain-text failure reason with credentials/tokens redacted.

    File paths are shown as-is: this text goes to the user's own clients,
    so a path is not a leak.
    """
    text = str(exc).strip()
    if not text:
        return type(exc).__name__
    text = redact_tokens(redact_credentials(text))
    return text or type(exc).__name__


def _raw_civ_transaction_frame(params: Mapping[str, Any]) -> bytes | None:
    """Build the exact frame a ``raw_civ_transaction`` intent would send.

    Raise-free: anything that does not build — a missing key, a
    non-numeric part, an out-of-range byte — returns None, so the
    caller keeps today's capture behavior and the existing error
    surfaces downstream.
    """

    try:
        sub = params.get("sub")
        # Annotated local: under the web-scoped mypy run the runtime
        # import resolves to Any, and a bare return would trip
        # no-any-return while the value is real bytes-or-None.
        frame: bytes | None = send_civ_frame(
            int(params["command"]),
            None if sub is None else int(sub),
            bytes(params["data"]),
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return frame


@dataclass(slots=True)
class _HttpCommandExecutor:
    server: "WebServer"

    def _observed_rf_state(self) -> RfState:
        """Resolve RF state from the server's state store snapshot.

        Mirrors ``ControlHandler._observed_rf_state``: no usable store
        reads as UNKNOWN, and a TX-family raw frame that is not an exact
        de-key then refuses.
        """

        state_store = getattr(self.server, "command_state_store", None)
        if isinstance(state_store, StateStore):
            return resolve_rf_state(state_store.snapshot())
        return RfState.UNKNOWN

    async def execute(self, intent: CommandIntent) -> CommandExecutionResult:
        radio = self.server._radio
        if radio is None:
            raise RuntimeError("No radio configured")
        controller = getattr(self.server, "_controller", None)
        if isinstance(controller, ControllerAuthority):
            # A raw transaction whose frame ends a transmission never
            # takes a controller seat: the raw PTT off and voice TX
            # memory stop unkey like the typed PTT-off, which never
            # captures either.  Anything that does not build to
            # exactly such a frame captures as before.
            raw_frame = (
                _raw_civ_transaction_frame(intent.params)
                if intent.name == "raw_civ_transaction"
                else None
            )
            if raw_frame is None or not is_exact_raw_transmission_end_frame(raw_frame):
                ticket = controller.capture()
                if ticket.remote:
                    raise ControllerError("controller_tx_unsupported")
        params = intent.params
        if intent.name == "raw_civ_transaction":
            if not isinstance(radio, CivTransactionCapable):
                raise RuntimeError(
                    "active backend does not support raw CI-V transactions"
                )
            # The TX-family verdict is computed on the exact frame the
            # transaction below would send — addresses play no part in it.
            frame = build_civ_frame(
                0x00,
                0x00,
                int(params["command"]),
                sub=None if params.get("sub") is None else int(params["sub"]),
                data=bytes(params["data"]),
            )
            tx_family_verdict = classify_raw_civ_frame_tx_family(frame)
            authority = self.server._managed_tx_authority()
            if authority is not None:
                # Managed mode refuses a TX-family raw transaction by
                # payload alone — regardless of the observed RF state.
                # An exact raw de-key is refused with it: in managed mode
                # PTT moves only through the authority. On a receive-only
                # radio the answer carries the admission refusal instead,
                # decided from the same authority code — never a second
                # profile check.
                if tx_family_verdict is not False:
                    reason_code = "managed_tx_refused"
                    if (
                        isinstance(authority, ManagedTxAuthority)
                        and authority.radio_tx_refusal_nowait()
                        == RECEIVE_ONLY_REASON_CODE
                    ):
                        reason_code = RECEIVE_ONLY_REASON_CODE
                    raise TxInterlockRefusal(
                        "raw CI-V TX-family transactions are refused while the "
                        "radio is under managed TX authority",
                        reason_code=reason_code,
                    )
            elif tx_family_verdict is not False and not is_exact_raw_dekey_frame(frame):
                # Unmanaged seat: a TX-family frame, or one that cannot
                # be parsed as a single whole CI-V frame, is refused
                # unless the observed PTT resolves to fresh-known RX;
                # any other non-TX frame passes regardless of the
                # observed RF state.  An exact de-key frame is exempt
                # from that refusal.
                rf_state = self._observed_rf_state()
                if rf_state is not RfState.RX:
                    raise TxInterlockRefusal(
                        "raw CI-V TX-family transactions require a "
                        "fresh-known RX observation",
                        reason_code=(
                            "radio_transmitting"
                            if rf_state is RfState.TX
                            else "rf_state_unknown"
                        ),
                    )
            result = await radio.send_civ_transaction(
                int(params["command"]),
                sub=params.get("sub"),
                data=params["data"],
                expect=params["expect"],
                timeout=params.get("timeout"),
            )
            return CommandExecutionResult(details={"transaction_result": result})
        if intent.name == "set_powerstat":
            await radio.set_powerstat(bool(params["power_on"]))  # type: ignore[attr-defined]
            return CommandExecutionResult()
        raise ValueError(f"unsupported HTTP command intent: {intent.name!r}")


@dataclass(slots=True)
class _SharedControlCommandExecutor:
    server: "WebServer"

    async def execute(self, intent: CommandIntent) -> CommandExecutionResult:
        params = dict(intent.params)
        control_server = params.pop("_control_server", None)
        return await self.server._control_handler_for(  # noqa: SLF001
            server=control_server,
        )._execute_intent(intent)


async def _read_capped_body(
    reader: asyncio.StreamReader,
    content_length: int,
) -> bytes | None:
    """Read up to *content_length* bytes, rejecting oversize requests.

    Returns the raw bytes on success, or ``None`` when *content_length*
    exceeds :data:`_MAX_POST_BODY` (caller must send HTTP 413).
    """
    if content_length > _MAX_POST_BODY:
        return None
    return await asyncio.wait_for(
        reader.readexactly(content_length),
        timeout=5.0,
    )


def _notification_payload(
    level: str,
    message: str,
    category: str,
    *,
    code: str | None,
    params: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build the wire-schema notification dict shared by broadcast and
    targeted (single-session) sends. See WebServer.broadcast_notification
    for the field contract."""
    notification: dict[str, Any] = {
        "type": "notification",
        "level": level,
        "message": message,
        "category": category,
    }
    if code is not None:
        notification["code"] = code
    if params:
        notification["params"] = dict(params)
    return notification


def _redact_token_in_path(path: str) -> str:
    """Return `path` with any `token=` query value replaced by `***`.

    Retained for log redaction of legacy query values (see issue #948).
    """
    if "token=" not in path:
        return path
    base, _, query = path.partition("?")
    if not query:
        return path
    parts = []
    for pair in query.split("&"):
        key, eq, _value = pair.partition("=")
        if key == "token" and eq:
            parts.append("token=***")
        else:
            parts.append(pair)
    return f"{base}?{'&'.join(parts)}"


# Mode/filter lists moved to RadioProfile (profiles.py)


def _load_band_plan_config_sync(path: pathlib.Path) -> dict[str, Any]:
    """Synchronous helper for :meth:`WebServer._handle_band_plan_config`.

    Reads a TOML file from disk via :func:`tomllib.load`. Runs in a
    worker thread so the event loop is not blocked.
    """
    import tomllib

    with open(path, "rb") as f:
        return tomllib.load(f)


def _format_band_plan_config(new_region: str, existing: dict[str, Any]) -> str:
    """Render the band-plan ``_config.toml`` body as a single string.

    Pure function — no I/O — so it is cheap to run on the event loop.
    Output is byte-identical to the previous inline ``f.write()``
    sequence in :meth:`WebServer._handle_band_plan_config`.
    """
    lines = [
        "# Band plan configuration\n\n",
        "[settings]\n",
        f'region = "{new_region}"\n',
    ]
    if "layers" in existing:
        lines.append("\n[layers]\n")
        for k, v in existing["layers"].items():
            lines.append(f"{k} = {'true' if v else 'false'}\n")
    return "".join(lines)


def _serialize_cw_text(profile: "RadioProfile", radio: object) -> dict[str, object]:
    """``cwText`` (MOR-3678): whether ``send_cw_text`` works on this radio.

    Separate from the ``cw`` tag / ``hasCw``, which keep driving the CW
    decoder, console and keyer controls. ``supported`` also needs a backend
    that can run ``send_cw_text`` (``cw_text_sender``, the check the send
    path uses); the limits stay the profile's. With no radio attached yet
    the profile's answer stands (a send then fails as not connected).
    """
    from ..profiles import cw_text_sender

    spec = profile.cw_text
    runs = radio is None or cw_text_sender(radio) is not None
    return {
        "supported": spec.supported and runs,
        "maxLength": spec.max_length,
        "memoryChannel": spec.memory_channel,
    }


def _serialize_vfo_readback(profile: "RadioProfile", radio: object) -> str:
    effective: str = profile.vfo_readback_for_transport(control_transport_of(radio))
    # Keep the existing presentation for absolute frequency-only links.
    if effective == "unlabeled" or (
        effective == "absolute" and profile.vfo_readback == "none"
    ):
        return "none"
    return effective


def _serialize_front_panel_vfo_change(
    profile: "RadioProfile", radio: object
) -> FrontPanelVfoChangeCapability:
    """Publish the profile's VFO-change fact for the live link (MOR-4565).

    ``frontPanelVfoChangeUnreported`` is present, and ``True``, only when
    ``[vfo].front_panel_vfo_change_by_transport`` says ``"unreported"`` for
    the control transport of the radio in use, never from the model name
    or ``has_lan``. A link with no entry gets no key.
    """
    if not profile.front_panel_vfo_change_unreported(control_transport_of(radio)):
        return {}
    return {"frontPanelVfoChangeUnreported": True}


def _serialize_filter_config(profile: "RadioProfile") -> dict[str, dict[str, object]]:
    config = profile.filter_config or {}
    result: dict[str, dict[str, object]] = {}
    for mode, rule in config.items():
        result[mode] = {
            "defaults": list(rule.defaults),
            "fixed": rule.fixed,
            **({"stepHz": rule.step_hz} if rule.step_hz is not None else {}),
            **({"pbtStepHz": rule.pbt_step_hz} if rule.pbt_step_hz is not None else {}),
            **({"minHz": rule.min_hz} if rule.min_hz is not None else {}),
            **({"maxHz": rule.max_hz} if rule.max_hz is not None else {}),
            **(
                {
                    "segments": [
                        {
                            "hzMin": segment.hz_min,
                            "hzMax": segment.hz_max,
                            "stepHz": segment.step_hz,
                            "indexMin": segment.index_min,
                        }
                        for segment in rule.segments
                    ]
                }
                if rule.segments
                else {}
            ),
            **({"table": list(rule.table)} if rule.table else {}),
            # MOR-4434: the narrow-state variant of the table, published only
            # for rules that declare it. Every other radio's serialized
            # output stays byte-identical to before.
            **({"narrowTable": list(rule.narrow_table)} if rule.narrow_table else {}),
        }
    return result


def _serialize_agc_readback(profile: "RadioProfile") -> dict[str, object] | None:
    if (
        profile.agc_readback_modes is None
        or profile.agc_auto_mode is None
        or profile.agc_auto_speed_labels is None
    ):
        return None
    return {
        "modes": list(profile.agc_readback_modes),
        "autoMode": profile.agc_auto_mode,
        "autoSpeedLabels": profile.agc_auto_speed_labels,
    }


def _serialize_agc_s_meter_stop(profile: "RadioProfile") -> dict[str, int]:
    """The AGC mode that can stop the S-meter, only for radios that declare it."""
    mode = profile.agc_s_meter_stops_mode
    return {} if mode is None else {"agcSMeterStopsMode": mode}


def _serialize_computer_voice(
    profile: "RadioProfile", transport: RadioTransport
) -> dict[str, bool]:
    """Said only for a link that carries the computer's voice with DATA on.

    The page then keys after its TX sound has started, so the key is known to
    carry it and DATA is switched on before the key (MOR-4822).
    """
    needed = profile.computer_voice_needs_data_on(transport)
    return {"computerVoiceNeedsData": True} if needed else {}


def _serialize_scan_domains(profile: "RadioProfile") -> dict[str, object]:
    payload: dict[str, object] = {
        "scanTypeValues": list(profile.scan_type_values or ()),
        "scanResumeValues": list(profile.scan_resume_values or ()),
    }
    if profile.scan_type_labels is not None:
        payload["scanTypeLabels"] = profile.scan_type_labels
    if profile.scan_resume_labels is not None:
        payload["scanResumeLabels"] = profile.scan_resume_labels
    return payload


def _serialize_scope_ref_range(profile: "RadioProfile") -> dict[str, object]:
    """MOR-3694: publish the profile's declared scope REF adjustable range.

    Field names are the profile's own (``[scope]`` ``ref_min_db``/
    ``ref_max_db``/``ref_step_db``, see ``rigs/_schema.md``). ``{}`` when
    the profile declares no range — clients must fail closed (disable the
    REF steppers), never fall back to a hard-coded range.
    """
    if profile.scope_ref_min_db is None or profile.scope_ref_max_db is None:
        return {}
    payload: dict[str, object] = {
        "ref_min_db": profile.scope_ref_min_db,
        "ref_max_db": profile.scope_ref_max_db,
    }
    if profile.scope_ref_step_db is not None:
        payload["ref_step_db"] = profile.scope_ref_step_db
    return payload


def _serialize_memory(profile: "RadioProfile") -> dict[str, object]:
    """``memory`` (MOR-5860): the profile's ``[memory]`` section for clients.

    The channel bounds and the ``recall`` fact come from the profile, the
    one place that knows them. ``{}`` when the profile declares no
    ``[memory]`` section — clients must then refuse to step memory
    channels, never fall back to a hard-coded range.
    """
    memory = profile.memory
    if memory is None:
        return {}
    capability: MemoryCapability = {
        "addressing": memory.addressing,
        "firstGroup": memory.first_group,
        "lastGroup": memory.last_group,
        "firstChannel": memory.first_channel,
        "lastChannel": memory.last_channel,
        "recall": memory.recall,
    }
    return {"memory": capability}


def _serialize_mod_inputs(
    profile: RadioProfile, transport: RadioTransport
) -> list[dict[str, object]]:
    """Publish the profile's MOD inputs, ``[]`` on a link that refuses them.

    A link refuses them when the profile lists ``mod_input_routing`` under
    ``[capabilities.transport_gaps]`` for it (the G7250 over USB): a choice
    there could never be read or set.
    """
    if CAP_MOD_INPUT_ROUTING in profile.transport_capability_gaps.for_transport(
        transport
    ):
        return []
    return [
        {"value": value, "label": label}
        for value, label in (profile.data_mode_inputs or ())
    ]


def _serialize_choices(
    values: tuple[int, ...] | None,
    labels: dict[str, str] | None,
) -> list[dict[str, object]]:
    """Publish a profile's manual-notch-width (MOR-1685) or break-in
    (MOR-2729) domain.

    Returns ``[{"value": <int>, "label": <str>}, ...]`` in declared value
    order, ``[]`` when the profile declares no domain. The loader
    (``rig_loader.py: load_rig``) rejects a declared value with no label in
    either section, pinned by ``TestNotchWidthLabelsComplete`` and
    ``TestBreakInLabelsComplete``, so every declared value resolves a label
    here.
    """
    if not values or not labels:
        return []
    return [{"value": value, "label": labels[str(value)]} for value in values]


def _serialize_pre_band_groups(profile: "RadioProfile") -> list[PreampBandGroup]:
    """Publish the preamp's band groups (MOR-6247), in declared order.

    Returns one entry per ``[[preamp.band_groups]]`` row — the wire digit,
    the ``[minHz, maxHz)`` tuning range it serves and its own steps and
    labels — and ``[]`` for every profile whose preamp command carries no
    band digit. The web UI picks the entry holding the tuned frequency, so
    ``preValues``/``preLabels`` beside it stay the radio-wide domain that
    served before any frequency is known.
    """
    return [
        {
            "group": band_group.group,
            "minHz": band_group.min_hz,
            "maxHz": band_group.max_hz,
            "values": list(band_group.values),
            "labels": dict(band_group.labels or {}),
        }
        for band_group in profile.pre_band_groups
    ]


def _serialize_tx_bands(profile: "RadioProfile") -> list[dict[str, object]] | None:
    """Publish the profile's transmit-permitted bands as ``txBands``.

    MOR-3632: receive-only band rows (``rx_only``) never grant transmit
    permission, so they stay out. MOR-3634: a band row that declares a rated
    maximum carries it as ``maxPowerW`` (watts); the power slider's range
    or watts label follows it. A row without one carries no key, and the flat top-level
    ``maxPowerW`` applies. ``None`` when no band qualifies.
    """
    return [
        {
            "name": b.name,
            "start": b.start,
            "end": b.end,
            **({"maxPowerW": b.max_power_w} if b.max_power_w is not None else {}),
        }
        for fr in profile.freq_ranges
        for b in fr.bands
        if not b.rx_only
    ] or None


def _serialize_max_power(profile: "RadioProfile", radio: object) -> dict[str, object]:
    """Publish the flat rated maximum and the power-level scale (MOR-3634).

    ``maxPowerW`` is the base the per-band ``txBands[].maxPowerW`` rows are
    compared with; absent when the profile declares no ``[power].max_watts``.
    ``powerUnit`` is the attached radio's own ``native_power_unit`` -- the
    value the power-level resolution already uses (``resolve_power_level_target``)
    -- so a client can tell a level that is a percentage of the CURRENT band's
    rated maximum (``raw_255``, Icom) from one that is a fraction of the flat
    maximum (``watts``, Yaesu CAT). Absent when the radio does not declare it:
    nothing is guessed.

    MOR-6177: a radio whose state is provider-owned (an external rigctld)
    never states a ``powerUnit``. Hamlib reports RFPOWER only as a fraction
    0..1 and does not say what 1.0 is in watts on a band, so a watts label
    would be a guess; the configured model only lends its catalogs to the
    document, and ``powerUnit`` is not a catalog. ``maxPowerW`` stays.
    """
    if profile.max_watts is None:
        return {}
    payload: dict[str, object] = {"maxPowerW": profile.max_watts}
    if isinstance(radio, ProviderOwnedStateCapable):
        return payload
    unit = getattr(radio, "native_power_unit", None)
    if unit in ("raw_255", "watts"):
        payload["powerUnit"] = unit
    return payload


def _provider_owned_capability_facts(
    radio: object, caps: Collection[str]
) -> dict[str, object]:
    """The contract-required facts a provider-owned backend states itself.

    MOR-5718. ``WebServer._get_profile_unless_provider_owned`` answered
    ``None``, so every ``_serialize_*`` above is off the table: there is no
    profile to serialize. What is served is still the published capabilities
    contract, and the client enforces it on every document -- it rejected the
    profile-less body outright (no ``vfoScheme``, no catalogs), and a client
    that rejects the capabilities commits no radio state at all. An external
    rigctld therefore showed no radio surface while ``/api/v1/state`` did
    carry its frequency and mode.

    Nothing here is fabricated from another radio's profile. The provider
    states the VFO shape of the state it reports
    (``ProviderOwnedStateCapable.provider_vfo_scheme``) and the modes its
    radio accepts when it names them (``provider_mode_catalog``, MOR-6175:
    the external rigctld client asks its daemon ``M ?``). The other catalogs
    are EMPTY because the provider declares none: "no band table", never
    an invented one. A reading the state carries (the mode the
    daemon answered) is shown regardless of the catalog; a catalog only says
    what can be chosen.
    """
    modes = provider_mode_catalog(radio)
    preamp = provider_preamp_values(radio)
    attenuator = attenuator_steps(radio)
    return {
        **_provider_owned_topology(radio, caps),
        "freqRanges": [],
        "modes": [] if modes is None else list(modes),
        "modeFamilies": {},
        "filters": [],
        "txBands": None,
        # MOR-6232: the RigPlane preamp levels the daemon lists: level 0
        # (off) is always valid, levels 1..N select its N values in order.
        # Unknown (not a provider-owned radio) claims nothing.
        "preValues": [] if preamp is None else [0, *range(1, len(preamp) + 1)],
        # MOR-3879: the dB values the daemon lists, behind 0 (off). Left out,
        # the panel offers a ladder of its own that the radio may refuse.
        "attValues": [] if attenuator is None else list(attenuator),
    }


def _provider_owned_topology(radio: object, caps: Collection[str]) -> dict[str, object]:
    """The receiver/VFO shape of the state a provider-owned backend reports.

    MOR-5718. Whoever owns the STATE owns its SHAPE. A provider-owned backend
    serves the readings it took itself whatever model the operator configured,
    so ``receivers`` and ``vfoScheme`` describe THAT state and nothing else:
    the receiver count follows the provider's own ``dual_rx`` admission and
    the scheme is ``ProviderOwnedStateCapable.provider_vfo_scheme``. The two
    are paired the way the client's contract pairs them (``single`` and ``ab``
    take one receiver, the other schemes two).

    This also holds when the configured model resolves to a RigPlane profile
    (``--model FT-991A`` on an external rigctld). The profile then lends its
    catalogs to the document, but its topology describes the state a RigPlane
    backend would have read through the radio's own protocol -- per-slot A/B
    leaves an external daemon never supplies -- and the client would look for
    those leaves and blank the readings that ARE there. The same rule retires
    the profile's ``vfoReadback``: it names the slot identity of a slotted
    state, which this state does not have.
    """
    # A radio that states no scheme is not asked for one
    # (:func:`provider_state_vfo_scheme`): nothing overrides the profile's
    # topology, and a profile-less document carries no shape keys at all
    # rather than an invented one.
    scheme = provider_state_vfo_scheme(radio)
    if scheme is None:
        return {}
    return {
        "receivers": 2 if "dual_rx" in caps else 1,
        "vfoScheme": scheme,
    }


def _startup_busy_session_payload(
    busy: bool, retry_in_seconds: float | None, operator_stop: OperatorStop | None
) -> ConnectionSessionRecord:
    """The served ``connection.session`` object (MOR-3391 part 2).

    Always present: ``busy`` false and ``retryInSeconds`` null outside a
    start-up busy hold, ``operatorStop`` null without an operator stop.
    """
    return {
        "busy": busy,
        "retryInSeconds": retry_in_seconds,
        "operatorStop": operator_stop,
    }


class PublicStateDeliveryKey(NamedTuple):
    """What decides whether the public state is re-delivered (MOR-4244).

    ``liveness`` holds the evidence that only proves the radio still answers:
    ``StateSnapshot.observation_seq`` and the radio's
    latest reply stamp. The ``FieldSnapshot`` attributes that
    describe only the latest read (``last_observed_monotonic``, ``max_age``,
    the ``SourceMetadata`` fields other than ``source`` and ``provider``) are
    in no part of the key: they move together with ``observation_seq``.
    ``content`` and ``field_metadata`` (each field's observation kind,
    provider, quality and clock domain) hold everything else; a change there
    is delivered at once.
    """

    content: tuple[object, ...]
    field_metadata: tuple[object, ...]
    liveness: tuple[object, ...]

    def same_content(self, other: PublicStateDeliveryKey) -> bool:
        return (
            self.content == other.content
            and self.field_metadata == other.field_metadata
        )


def _stable_record_key(record: Mapping[str, object] | None) -> str:
    """A hashable, order-stable key component for one fact record (MOR-4279).

    The public-state delivery key compares whole records; hex-encoded JSON
    with sorted keys is stable across builds, distinguishes every value
    change, and contains no characters an HTTP entity-tag forbids (the
    same key feeds ``_public_state_etag``).
    """
    if record is None:
        return "null"
    raw = json.dumps(
        record, sort_keys=True, separators=(",", ":"), default=str
    ).encode()
    return binascii.hexlify(raw).decode()


def _serialize_keyboard_config(profile: "RadioProfile") -> dict[str, object] | None:
    keyboard = profile.keyboard
    if keyboard is None:
        return None
    return {
        "leaderKey": keyboard.leader_key,
        "leaderTimeoutMs": keyboard.leader_timeout_ms,
        "altHints": keyboard.alt_hints,
        "helpTitle": keyboard.help_title,
        "bindings": [
            {
                "id": binding.id,
                "action": binding.action,
                "sequence": list(binding.sequence),
                "section": binding.section,
                **({"label": binding.label} if binding.label else {}),
                **({"description": binding.description} if binding.description else {}),
                **({"modifiers": list(binding.modifiers)} if binding.modifiers else {}),
                **({"repeatable": True} if binding.repeatable else {}),
                **({"params": binding.params} if binding.params else {}),
            }
            for binding in keyboard.bindings
        ],
    }


def _runtime_capabilities(radio: "Radio | None") -> set[str]:
    """Backward-compatible alias to shared runtime_capabilities helper."""
    return _runtime_capabilities_impl(radio)


def _supports_scope(radio: "Radio | None") -> bool:
    return "scope" in runtime_capabilities(radio)


def _supports_audio(radio: "Radio | None") -> bool:
    return "audio" in runtime_capabilities(radio)


def _audio_session_event_json(
    event: AudioSessionEvent, *, rx_silent: bool = False
) -> dict[str, Any]:
    """JSON shape shared by the runtime payload and the WS event (MOR-581)."""
    return {
        "state": event.state.value,
        "reason": event.reason,
        "leg": event.leg,
        "timestamp": event.timestamp,
        "rxSilent": rx_silent,
    }


@dataclass
class WebConfig:
    """Configuration for :class:`WebServer`.

    Attributes:
        host: Bind address (default: 0.0.0.0).
        port: HTTP/WS port (default: 8080).
        static_dir: Directory to serve static files from.
        radio_model: Radio model string for the hello/info response.
        max_clients: Maximum concurrent WebSocket clients.
        keepalive_interval: Seconds between WebSocket keepalive pings.
            Set to a very large value (e.g. 9999) to disable during tests.
        max_controller_sessions_per_ip: Live controller sessions per peer IP;
            a new session beyond it is refused (429 ``controller_session_limit``).
    """

    host: str = "0.0.0.0"
    port: int = 8080
    static_dir: pathlib.Path = field(default_factory=lambda: _DEFAULT_STATIC_DIR)
    radio_model: str = _RADIO_MODEL_UNSPECIFIED
    max_clients: int = 100
    keepalive_interval: float = WS_KEEPALIVE_INTERVAL
    # Live controller sessions one peer IP may hold (MOR-3557). Default fits a
    # gateway fronting several devices with a few tabs each.
    max_controller_sessions_per_ip: int = 32
    dx_cluster_host: str = ""
    dx_cluster_port: int = 0
    dx_callsign: str = ""
    auth_token: str = ""  # deprecated: only the empty compatibility value is accepted
    tls_cert: str = ""  # path to cert PEM (empty = auto self-signed)
    tls_key: str = ""  # path to key PEM (empty = auto self-signed)
    tls: bool = False  # enable TLS (HTTPS with auto self-signed cert)
    discovery: bool = True  # enable UDP discovery responder
    discovery_port: int = 8470  # UDP port for discovery
    read_only: bool = False  # reject PTT and other transmit commands
    emit_startup_event: bool = False  # emit JSON runtime startup event to stdout
    # Hold the listener closed (see web_startup._await_initial_state_acquisition).
    # The CLI sets it; embedders and tests that drive start() without a
    # backend filling the store leave it off.
    await_initial_state: bool = False
    webrtc_enabled: bool = False  # enable the gated WebRTC transport entrypoint
    webrtc_include_vpn: bool = (
        False  # admit VPN/tunnel interfaces as ICE host candidates
    )
    state_diagnostics: bool = False  # enable behavior-neutral state diagnostics
    # Adaptive per-client egress codec controller (MOR-588, ADR §3.6):
    # PCM16↔Opus switching on detected slow/lossy links. Off (default) =
    # static MOR-584 per-connection codecs, never switched mid-stream.
    audio_adaptive_egress: bool = False
    listening_pipeline_factory: ListeningPipelineFactory | None = None
    # Extra Host-header names admitted by the Host allowlist (MOR-2880).
    # Repeatable via the CLI's --allowed-host flag.
    allowed_hosts: tuple[str, ...] = ()
    # Explicitly trusted serialized http(s) origins (MOR-3108 b11): the
    # operator's own public HTTPS origin in front of this HTTP/internal
    # upstream (a reverse proxy). A matching Origin is admitted past the
    # same-origin rule only when the raw Host still passes the allowlist
    # above; it never bypasses any other guard. Repeatable via the CLI's
    # --trusted-origin flag; invalid entries fail construction.
    trusted_origins: tuple[str, ...] = ()
    scope_source: str = "auto"
    sdr_config: SdrConfig | None = None
    iq_source: IqSourceSpec | None = None
    sdr_source_factory: Callable[[SdrConfig], IqSource] | None = None
    # Band plan data directory (also holds the persisted ``_config.toml``);
    # None = the bundled ``band-plans/`` (``bundled_band_plans_dir``). Tests inject a copy.
    band_plans_dir: pathlib.Path | None = None
    # Voice demodulator factory (FreeDV receive, MOR-3139). ``None`` means
    # the station cannot decode: Core then offers no digital voice. Wired
    # exactly like ``listening_pipeline_factory``. Kept last so adding it
    # never shifts the position of an earlier field.
    voice_demodulator_factory: VoiceDemodulatorFactory | None = None

    def __post_init__(self) -> None:
        if isinstance(self.iq_source, SoapySourceSpec) and self.sdr_config is None:
            self.sdr_config = self.iq_source.config
        if self.sdr_config is not None:
            if self.iq_source is None:
                self.iq_source = SoapySourceSpec(self.sdr_config)
            elif (
                isinstance(self.iq_source, SoapySourceSpec)
                and self.iq_source.config != self.sdr_config
            ):
                raise ValueError("iq_source config must match sdr_config")
        if self.auth_token:
            raise ValueError(
                "Application authentication was removed; auth_token must be empty."
            )
        validate_trusted_origins(self.trusted_origins)
        if self.max_controller_sessions_per_ip < 1:
            raise ValueError("max_controller_sessions_per_ip must be >= 1")
        if self.scope_source not in ("auto", "hardware", "sdr", "audio_fft"):
            raise ValueError(
                f"scope_source must be auto/hardware/sdr/audio_fft, "
                f"got {self.scope_source!r}"
            )
        if self.scope_source == "sdr" and self.iq_source is None:
            raise ValueError(
                "scope_source='sdr' requires an IQ source "
                "(pass --iq-source or --sdr-device)"
            )


class ConnectionManager:
    """Track WebSocket connections per client per channel; evict excess and reap zombies.

    The client scope is the controller session's TX owner when the channel
    joined a session, else the peer IP (MOR-3534): behind a gateway every
    client shares one IP. Channels owned by the current TX holder (a session,
    or a sessionless socket that keyed PTT) are never evicted.
    """

    # Per client scope (session or IP) per channel path, despite the name.
    MAX_PER_IP_PER_CHANNEL: int = 9  # Three tabs across control, scope and audio.

    def __init__(self) -> None:
        self._connections: dict[tuple[str, str], list[Connection]] = {}
        self._owners: dict[Connection, str] = {}

    def register(
        self,
        scope: str,
        channel: str,
        ws: Connection,
        *,
        owner: str | None = None,
        holder: str | None = None,
    ) -> list[Connection]:
        """Register ws for (scope, channel) and return any evicted excess connections.

        ``owner`` is the channel's TX owner, ``holder`` the current TX holder.
        """
        key = (scope, channel)
        conns = self._connections.setdefault(key, [])
        conns.append(ws)
        if owner is not None:
            self._owners[ws] = owner
        evicted: list[Connection] = []
        while len(conns) > self.MAX_PER_IP_PER_CHANNEL:
            victim = next(
                (
                    conn
                    for conn in conns
                    if holder is None or self._owners.get(conn) != holder
                ),
                None,
            )
            if victim is None:
                break
            conns.remove(victim)
            self._owners.pop(victim, None)
            evicted.append(victim)
        # Debug: log current connection count per channel
        if evicted:
            logger.debug(
                "conn_manager: %s from %s now has %d connections (evicted %d)",
                channel,
                scope,
                len(conns),
                len(evicted),
            )
        return evicted

    def unregister(self, scope: str, channel: str, ws: Connection) -> None:
        """Remove ws from (scope, channel) tracking."""
        key = (scope, channel)
        conns = self._connections.get(key, [])
        self._owners.pop(ws, None)
        try:
            conns.remove(ws)
        except ValueError:
            pass
        if not conns:
            self._connections.pop(key, None)

    def reap_dead(self) -> list[Connection]:
        """Remove and return all tracked connections where ws.is_alive() == False."""
        dead: list[Connection] = []
        for key in list(self._connections):
            conns = self._connections[key]
            alive = [ws for ws in conns if ws.is_alive()]
            dead_here = [ws for ws in conns if not ws.is_alive()]
            dead.extend(dead_here)
            for ws in dead_here:
                self._owners.pop(ws, None)
            if alive:
                self._connections[key] = alive
            else:
                self._connections.pop(key, None)
        return dead


# Channel kind (``serve_client_channel``) to WebSocket path: the connection
# manager tracks channels by their WebSocket path, so the shared serve
# translates back to it for registration, eviction and logging.
_ATTACH_PATH_FOR_KIND: dict[str, str] = {
    "control": "/api/v1/ws",
    "scope": "/api/v1/scope",
    "audio": "/api/v1/audio",
    "rigctl": "/api/v1/rigctl",
    # The api channel has no WebSocket path; this label only scopes its
    # connection-bucket registration, eviction, and logging.
    "api": "/api/v1/api",
}

# WebSocket path to channel kind for the upgrade adapter; anything else
# keeps the historical "unknown channel" close after the handshake.
_WS_KIND_FOR_PATH: dict[str, str] = {
    "/api/v1/ws": "control",
    "/api/v1/scope": "scope",
    "/api/v1/audio": "audio",
    "/api/v1/rigctl": "rigctl",
}


def _log_late_managed_tx_rebind(task: "asyncio.Task[Any]") -> None:
    """Report a rebind that failed after recovery stopped waiting on it.

    Attached only once the wait has timed out, so it never double-reports a
    failure the awaiting side already logged; without it the outcome is never
    retrieved and asyncio reports it as an unhandled task exception instead.
    """
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.warning("reconnect: managed TX rebind failed late", exc_info=error)


def _is_state_update(event: dict[str, Any]) -> bool:
    return event.get("type") == "state_update"


def _is_managed_tx_invalidation(event: dict[str, Any]) -> bool:
    return (
        event.get("type") == "event" and event.get("name") == "managed_transmit_changed"
    )


# MOR-3317: macOS has no /proc/self/statm and resource.getrusage reports only
# the peak RSS; the current resident size comes from libproc's proc_pidinfo
# with PROC_PIDTASKINFO, in-process (no subprocess on the request path).
_PROC_PIDTASKINFO = 4


class _ProcTaskinfo(ctypes.Structure):
    """Layout of libproc's ``proc_taskinfo`` (96 bytes)."""

    _fields_ = [
        ("pti_virtual_size", ctypes.c_uint64),
        ("pti_resident_size", ctypes.c_uint64),
        ("pti_total_user", ctypes.c_uint64),
        ("pti_total_system", ctypes.c_uint64),
        ("pti_threads_user", ctypes.c_uint64),
        ("pti_threads_system", ctypes.c_uint64),
        ("pti_policy", ctypes.c_int32),
        ("pti_faults", ctypes.c_int32),
        ("pti_pageins", ctypes.c_int32),
        ("pti_cow_faults", ctypes.c_int32),
        ("pti_messages_sent", ctypes.c_int32),
        ("pti_messages_received", ctypes.c_int32),
        ("pti_syscalls_mach", ctypes.c_int32),
        ("pti_syscalls_unix", ctypes.c_int32),
        ("pti_csw", ctypes.c_int32),
        ("pti_threadnum", ctypes.c_int32),
        ("pti_numrunning", ctypes.c_int32),
        ("pti_priority", ctypes.c_int32),
    ]


_PidInfoFn = Callable[[int, int, int, Any, int], int]


@functools.lru_cache(maxsize=1)
def _libproc_pidinfo() -> _PidInfoFn | None:
    """libproc's ``proc_pidinfo``, loaded once lazily; ``None`` if unavailable."""
    try:
        lib_path = ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib"
        pidinfo: _PidInfoFn = ctypes.CDLL(lib_path).proc_pidinfo
    except (OSError, AttributeError):
        return None
    return pidinfo


def _macos_rss_bytes(pidinfo: _PidInfoFn | None) -> int | None:
    """Current resident set size of this process via ``proc_pidinfo``.

    ``proc_pidinfo`` returns the number of bytes written; the result is
    accepted only when the whole ``proc_taskinfo`` struct came back. Any
    failure — no library, a short count, ``OSError`` — yields ``None``;
    the reader never raises into the endpoint.
    """
    if pidinfo is None:
        return None
    info = _ProcTaskinfo()
    try:
        written = pidinfo(
            os.getpid(), _PROC_PIDTASKINFO, 0, ctypes.byref(info), ctypes.sizeof(info)
        )
    except OSError:
        return None
    if written != ctypes.sizeof(info):
        return None
    return int(info.pti_resident_size)


class _ClientTasks(dict[asyncio.Task[None], str | None]):
    """Map accepted client tasks to their managed WebSocket TX owner, if any."""

    def add(self, task: asyncio.Task[None]) -> None:
        self.setdefault(task, None)

    def __sub__(self, other: set[asyncio.Task[None]]) -> set[asyncio.Task[None]]:
        return self.keys() - other


def _is_accepted(submission: asyncio.Task[Any]) -> bool:
    return (
        submission.done()
        and not submission.cancelled()
        and submission.exception() is None
        and submission.result().outcome is ManagedTxOutcome.ACCEPTED
    )


class WebServer:
    """Asyncio HTTP + WebSocket server for the rigplane Web UI.

    Args:
        radio: Connected Radio protocol instance (optional; needed for live data).
        config: Server configuration (defaults to WebConfig()).
    """

    def __init__(
        self,
        radio: "Radio | None" = None,
        config: WebConfig | None = None,
    ) -> None:
        self._radio = radio
        self._config = config or WebConfig()
        raw_radio_state = getattr(radio, "radio_state", None)
        self._radio_state: RadioState = (
            raw_radio_state if isinstance(raw_radio_state, RadioState) else RadioState()
        )
        self._state_diagnostics = self._radio_state.diagnostics
        self._state_diagnostics.enabled = self._config.state_diagnostics
        raw_state_store = (
            radio.state_store
            if radio is not None and isinstance(radio, StateStoreCapable)
            else None
        )
        self.command_state_store = (
            raw_state_store if isinstance(raw_state_store, StateStore) else StateStore()
        )
        self._managed_tx_keyed = False
        self._managed_tx_hint_authority: object | None = None
        self._state_freshness_service = StateFreshnessService(
            store=self.command_state_store,
            on_delta=self._on_state_freshness_delta,
            tx_active_hint=self.tx_active_hint,
        )
        self._bootstrap_state_acquisition()
        self._publish_single_receiver_topology()
        self.command_service = CommandService(
            executor=_SharedControlCommandExecutor(self),
            state_store=self.command_state_store,
        )
        self._unsubscribe_tx_meter_log = (
            self.command_state_store.subscribe_observations(TxMeterLog().on_observation)
        )
        self._unsubscribe_provider_generation = (
            self.command_state_store.subscribe_provider_generation(
                self._on_provider_generation
            )
        )
        # MOR-1445: a websocket-queued command can be acknowledged at enqueue
        # and only fail later, once RadioPoller actually executes it against
        # the radio (e.g. a validation error the poller surfaces post-ack).
        # CommandService already carries NAK semantics for that via
        # fail_command()/lifecycle "failed"/"timed_out" — nothing previously
        # subscribed to it, so the operator got no signal. Client-side
        # refusals already toast via MOR-1422; this covers the execution-time
        # gap. Only self.command_service (the websocket-queued path) is
        # subscribed — self._http_command_service below executes synchronously
        # and its caller already sees the exception directly.
        self.command_service.subscribe_lifecycle(self._on_command_lifecycle_event)
        self._http_command_service = CommandService(
            executor=_HttpCommandExecutor(self),
            state_store=self.command_state_store,
        )
        self._server: asyncio.Server | None = None
        self._stopping = False
        self._on_tx_release: _TxReleaseHook | None = None
        self._runtime_started_at = time.monotonic()
        # MOR-2880: throttled refusal-log state — one WARNING per window.
        self._refusal_log_monotonic = -math.inf
        self._suppressed_refusals = 0
        self._runtime_log_path: str | None = None
        self._runtime_rigctld_addr: str | None = None
        # MOR-3536: RigctldServer.open_channel, attached by the composition root.
        self._rigctl_channel: OpenRigctlChannel | None = None
        self._runtime_last_error: str | None = None
        self._client_tasks = _ClientTasks()
        self._scope_handlers: set["ScopeHandler"] = set()
        self._scope_hub: ScopeHub | None = None
        self._radio_scope_source: RadioScopeSource | None = None
        # Confirmed hardware-session state only.  A queued command is not proof.
        self._radio_scope_session: ScopeSession | None = None
        if radio is not None:
            try:
                setattr(radio, "_state_diagnostics", self._state_diagnostics)
            except Exception:
                logger.debug(
                    "state diagnostics: failed to attach to radio", exc_info=True
                )
        self._audio_broadcaster = AudioBroadcaster(
            radio,
            state_store=self.command_state_store,
            on_client_count_change=self._broadcast_ws_client_state_update,
            on_rx_start_status_change=self._on_rx_start_status_change,
            adaptive_egress=self._config.audio_adaptive_egress,
            listening_pipeline_factory=self._config.listening_pipeline_factory,
            voice_demodulator_factory=self._config.voice_demodulator_factory,
            on_digital_voice_change=self._on_digital_voice_change,
            on_digital_voice_notice=self._on_digital_voice_notice,
        )
        # FreeDV receive state (MOR-3139): whether the station decoder is
        # switched on, for which receiver, and whether that receiver's USB
        # mode has been observed since the switch (a stale pre-change mode
        # reading must not switch it back off). Confirmation comes only
        # from a StateStore USB observation newer than the queued mode
        # change and in the current provider generation — the queued
        # command itself, and the poller's mode_changed event for it, only
        # say the write was sent.
        self._digital_voice_enabled = False
        self._digital_voice_receiver = 0
        self._digital_voice_confirmed = False
        # The USB request a confirmation is still waited for: when it was
        # queued (``time.monotonic``) and in which provider generation.
        # ``None`` while nothing is outstanding (confirmed at once, or off).
        self._digital_voice_request_at: float | None = None
        self._digital_voice_generation: int | None = None
        self._hardware_scope_available = _supports_scope(radio)
        # Gated WebRTC transport session manager (A2.3 / MOR-307). Lazily
        # constructed on first use so the import stays out of the no-extra path.
        self._production_managed_tx_port: ManagedTxCompositionPort | None = None
        self._webrtc_sessions: WebRtcSessionManager | None = None
        self._audio_scope_source: AudioFftSource | None = None
        self._audio_scope_tap: WebScopePcmTap | None = None
        pcm_tap_source = self._audio_broadcaster.rx_pcm_tap_source
        if pcm_tap_source is not None:
            tap = WebScopePcmTap(self, sample_rate=pcm_tap_source.sample_rate)
            self._audio_scope_tap = tap
            # MOR-4604: 4096 points (11.7 Hz bins at 48 kHz) give a 2.4 kHz
            # SSB passband about 205 native bins, enough for the Audio Scope
            # trapezoid to read a distinct bin in at least every other column.
            self._audio_scope_source = AudioFftSource(
                tap, tap.facts, fft_size=4096, sample_rate=pcm_tap_source.sample_rate
            )
        self._iq_scope_source: IqFftSource | None = None
        self._sdr_measurements: (
            tuple[IqFftSource, float | None, IqSourceStatsSnapshot] | None
        ) = None
        self._iq_scope_construction_error: str | None = None
        self._iq_scope_construction_reason: IqFailureReason | None = None
        self._has_audio = (
            CAP_AUDIO in radio.capabilities if radio is not None else False
        )
        # Audio analyzer: lightweight SNR estimator, tapped from PCM stream.
        self._audio_analyzer: AudioAnalyzer | None = None
        if radio is not None and self._has_audio:
            self._audio_analyzer = AudioAnalyzer()
            self._audio_broadcaster.set_passive_pcm_tap(self._audio_analyzer.feed_audio)
        self._command_queue: CommandQueue = CommandQueue()
        self._controller = ControllerAuthority(
            ready=self._controller_ready,
            cleanup=self._controller_cleanup,
            tx_ready=self._controller_native_ready,
            release_session=self._controller_release_session,
            max_sessions_per_client=self._config.max_controller_sessions_per_ip,
        )
        self._command_queue.bind_controller(self._controller)
        #: Done when the channel's handler has ended. Not the connection's task:
        #: closing the socket of a vanished peer can take minutes (MOR-6200).
        self._controller_handler_tasks: dict[
            ControllerTicket, asyncio.Future[None]
        ] = {}
        self._controller_audio_cleanup: set[asyncio.Future[Any]] = set()
        self._controller_enforcement_ready = False
        self._controller_installed = False
        if radio is not None and getattr(radio, "_controller_authority", None) is None:
            try:
                setattr(radio, "_controller_authority", self._controller)
                self._controller_installed = True
            except (AttributeError, TypeError):
                pass
        self._radio_poller: RadioPoller | None = None
        self._state_poller: Any | None = None  # StatePoller (lazy, optional)
        self._state_store_freshness_task: asyncio.Task[None] | None = None
        # Control handler event queues
        self._control_event_queues: set[BoundedQueue[dict[str, Any]]] = set()
        # session_id -> that session's event queue, for targeted (non-broadcast)
        # sends — e.g. a post-ack command-failure notification belongs only to
        # the session that issued the command (MOR-1445/MOR-1422 doctrine).
        self._session_queues: dict[str, BoundedQueue[dict[str, Any]]] = {}
        # State broadcast throttle
        self._last_state_broadcast: float = 0.0
        self._pending_state_broadcast_task: asyncio.Task[None] | None = None
        # Delta encoder for efficient state broadcasting
        self._delta_encoder: DeltaEncoder = DeltaEncoder(full_state_interval=100)
        # Control queues whose client asked for leaf deltas (MOR-4206); every
        # other queue gets the same diff rendered as a top-level delta.
        self._leaf_delta_queues: set[BoundedQueue[dict[str, Any]]] = set()
        # This is an encoder baseline only, derived from Store snapshots.  Web
        # never owns or advances the provider generation itself.
        self._last_delta_encoder_generation: int | None = None
        self._last_broadcast_state_key: PublicStateDeliveryKey | None = None
        # MOR-4244: liveness-only deliveries are spaced from the last delivery.
        self._last_state_delivery: float = 0.0
        self._pending_liveness_delivery_task: asyncio.Task[None] | None = None
        self._liveness_unthrottled_until: float = 0.0
        # Last observed-PTT value announced to managed-transmit clients. The
        # managed-transmit document carries `txObservation.observedPtt`, which
        # is projected from the separate `global.tx_state.observed_ptt` store
        # path (not the public `ptt` leaf), so its changes are announced here
        # with the existing invalidation event. `None` means no snapshot has
        # been seen yet: the first snapshot seeds the baseline without
        # emitting, because the page fetches the document on connect anyway.
        self._last_announced_observed_ptt: ObservedPtt | None = None
        # MOR-4279: monotonic counter of managed-TX change notifications;
        # a document builder finishing behind a newer notification drops
        # its (stale) document instead of queueing it.
        self._managed_tx_document_seq: int = 0
        self._cached_public_state_key: tuple[object, ...] | None = None
        self._cached_public_state_payload: dict[str, Any] | None = None
        self._public_state_seq: int = 0
        self._last_public_state_seq_key: tuple[object, ...] | None = None
        self._health_revision: int = 0
        # MOR-2583: monitor MUTE is server process state, not radio state, so a
        # reconnect (which clears the StateStore) does not drop the saved levels.
        self.monitor_mute: MonitorMuteState = MonitorMuteState()
        self._health_signature: tuple[object, ...] | None = None
        # MOR-5664: the newest reopen attempt number already carried by a
        # revision; a new one bumps the revision without touching the age.
        self._health_attempt_seen = 0
        # MOR-5847: a recorded reopen pushes the state itself, whichever
        # backend recorded it; no poller tick is waited for. A radio without
        # a reopen record (LAN, rigctld, a test double) offers nothing.
        self._unsubscribe_reconnect_attempts: Callable[[], None] | None = (
            radio.on_reconnect_attempt(self._on_reconnect_attempt)
            if isinstance(radio, ReconnectAttemptsCapable)
            else None
        )
        # The link keeps the record before it writes what the open returned,
        # so the push waits for that synchronous section to end; records kept
        # in one section share it.
        self._reconnect_attempt_push_pending: bool = False
        self._health_since_monotonic: float = time.monotonic()
        # MOR-2841: set once the startup gate released for a completely
        # silent link; ``_build_radio_health`` combines it with the gate's
        # own no-radio-observation predicate on every publish, so the
        # served-silent verdict clears at the radio's first answer.
        self._served_with_silent_link: bool = False
        # MOR-2876: set once startup served while the radio's serial port
        # could not be opened; ``_build_radio_health`` combines it with the
        # same no-radio-observation predicate.
        self._served_without_port: bool = False
        # MOR-3391 part 2: set once the startup gate released for a
        # start-up busy hold. Unlike the silent-link mark above it never
        # feeds health: a held session is a busy radio, not a silent one.
        self._served_with_startup_busy_hold: bool = False
        # MOR-3452: set by an operator-initiated radio disconnect (HTTP
        # route or WS message) and cleared on operator connect or when
        # the radio reports connected again. No lifecycle or radio
        # record of intent exists, so the web seat keeps this one mark.
        self._operator_disconnected: bool = False
        # MOR-6437: the same disconnect as the pages show it, kept through
        # the operator's next connect until the radio reads connected.
        self._operator_stop: OperatorStop | None = None
        # Audio bridge (virtual device integration)
        self._audio_bridge: "AudioBridge | None" = None
        # MOR-3078: bridge kwargs armed by ``defer_audio_bridge_start``
        # while the identity gate held the connect; consumed once by
        # ``start()`` so no task exists before the application does.
        self._deferred_bridge_start: dict[str, Any] | None = None
        # AudioSession whose liveness events are forwarded to WS (MOR-581)
        self._watched_audio_session: AudioSession | None = None
        # Latest reconnect status forwarded from the radio (MOR-594)
        self._connection_status: dict[str, Any] | None = None
        # Count of ``reconnecting`` edges seen by ``_on_reconnect_status``
        self._reconnects_total: int = 0
        # Scope health monitor
        self._scope_health_task: asyncio.Task[None] | None = None
        self._scope_health_interval: float = (
            10.0  # seconds of missing/blank frames before the hidden verdict
        )
        # prevent GC of fire-and-forget tasks
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        # Serialises the managed TX rebind; see _service_managed_tx_release.
        self._managed_tx_rebind_lock: asyncio.Lock = asyncio.Lock()
        # Unsubscribes the managed TX authority invalidation listener on stop.
        self._managed_tx_change_unsubscribe: Callable[[], None] | None = None
        self._managed_tx_publication_unsubscribe: Callable[[], None] | None = None
        self._scope_hidden_published: bool | None = None
        # MOR-5640: the published cause behind the hidden verdict (None =
        # never published or published-clear, both reading "no cause leaf").
        self._scope_hidden_cause_published: str | None = None
        self._scope_flag_readback: tuple[bool, bool] | None = None
        from .band_plan import DEFAULT_BAND_PLANS_DIR, BandPlanRegistry  # noqa: TID251

        self._band_plan = BandPlanRegistry(
            self._config.band_plans_dir or DEFAULT_BAND_PLANS_DIR
        )
        # EiBi broadcast database
        from .eibi import EiBiProvider  # noqa: TID251

        self._eibi = EiBiProvider()
        # DX cluster
        self._spot_buffer: SpotBuffer = SpotBuffer()
        self._dx_client: DXClusterClient | None = None
        self._dx_client_task: asyncio.Task[None] | None = None
        # Connection manager and zombie reaper
        self._conn_manager: ConnectionManager = ConnectionManager()
        self._zombie_reaper_task: asyncio.Task[None] | None = None
        # UDP discovery responder
        self._discovery: DiscoveryResponder | None = None
        self._server_was_running: bool = False
        # Diagnostic upload session manager (preview/send/save/delete).
        # Sweeper task is started lazily on the first preview request and
        # explicitly stopped during web shutdown.
        self._diagnostics: DiagnosticsHandler = DiagnosticsHandler()

    def __del__(self) -> None:
        """Emit WARN if instance is collected while server is still running (forgotten teardown)."""
        try:
            # Cancel zombie reaper to avoid RuntimeWarning on pending coroutine
            task = getattr(self, "_zombie_reaper_task", None)
            if task is not None:
                task.cancel()
            still_running = getattr(self, "_server", None) is not None or getattr(
                self, "_server_was_running", False
            )
            if still_running:
                logger.warning(
                    "WebServer collected while still running; "
                    "ensure stop() or async context manager is used."
                )
        except Exception:
            pass  # avoid raising in destructor

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """Create a background task and prevent GC from collecting it."""
        task = asyncio.get_running_loop().create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._background_task_done)
        return task

    def _background_task_done(self, task: asyncio.Task[Any]) -> None:
        self._bg_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.log(
                logging.DEBUG if isinstance(error, ControllerError) else logging.ERROR,
                "web: background task failed",
                exc_info=(type(error), error, error.__traceback__),
            )

    # ------------------------------------------------------------------
    # Helpers for scope callback operations
    # ------------------------------------------------------------------

    def _resolve_profile_if_identified(self) -> "RadioProfile | None":
        """Return the radio's profile, or None if nothing identifies it.

        "No radio attached and no model configured" is a normal state (the
        server hasn't connected to a radio yet) rather than a caller error,
        so it never reaches ``resolve_radio_profile`` at all here -- unlike
        an identification *attempt* that fails (a named ``radio.model`` or
        configured ``radio_model`` that resolve_radio_profile can't find),
        which still goes through the usual resolve-or-refuse path below.
        """
        from ..profiles import RadioProfile, resolve_radio_profile

        raw_profile = getattr(self._radio, "profile", None) if self._radio else None
        if isinstance(raw_profile, RadioProfile):
            return raw_profile
        # Try the radio's own model name first, then the configured one.
        radio_model = getattr(self._radio, "model", None) if self._radio else None
        candidates = [
            m
            for m in (radio_model, self._config.radio_model)
            if isinstance(m, str) and m.strip() and m != _RADIO_MODEL_UNSPECIFIED
        ]
        if not candidates:
            return None
        for candidate in candidates:
            try:
                return resolve_radio_profile(model=candidate)
            except KeyError:
                continue
        # Every named candidate failed to resolve: resolve_radio_profile()
        # itself now refuses rather than guessing a default profile (plan
        # §8.1 Q5) — propagate that refusal instead of impersonating some
        # other rig.
        return resolve_radio_profile()

    def _get_profile(self) -> "RadioProfile":
        """Resolve the RadioProfile for the connected radio.

        Raises if nothing identifies the radio -- callers that must
        tolerate "no radio attached yet" (e.g. ``_serve_info``) use
        :meth:`_resolve_profile_if_identified` instead.
        """
        profile = self._resolve_profile_if_identified()
        if profile is None:
            from ..profiles import resolve_radio_profile

            return resolve_radio_profile()  # raises: nothing identifies the radio
        return profile

    def _get_profile_unless_provider_owned(self) -> "RadioProfile | None":
        """Resolve the profile, or None on a provider-owned backend.

        Decision (b) of 2026-09-28 (MOR-2901): a backend that declares
        provider-owned state (the external rigctld client) reports its
        capabilities and every observed value itself, so the web layer
        serves it profile-less instead of refusing -- every profile-derived
        field becomes unavailable, nothing is fabricated. Backends without
        the marker keep the MOR-2012 resolve-or-refuse behavior: the
        ``ValueError`` propagates and an unidentified radio refuses aloud.
        """
        try:
            return self._get_profile()
        except ValueError:
            if isinstance(self._radio, ProviderOwnedStateCapable):
                logger.debug(
                    "profile unresolved; provider-owned backend serves with no profile"
                )
                return None
            raise

    def _projected_runtime_capabilities(self) -> set[str]:
        caps = projected_runtime_capabilities(self._radio, self._config.radio_model)
        # Digital voice (MOR-3139): offered only when the station has a
        # working decoder (a factory is configured) and the radio's RX
        # audio is PCM — Opus-native radios have no PCM to decode.
        if (
            self._config.voice_demodulator_factory is not None
            and self._audio_broadcaster.rx_pcm_tap_source is not None
        ):
            caps.add(CAP_DIGITAL_VOICE)
        return caps

    def _bootstrap_state_acquisition(self) -> None:
        """Attach shared StateStore-backed acquisition services when profiled."""
        radio = self._radio
        if radio is None:
            return
        if isinstance(radio, ProviderAcquisitionProfileCapable):
            acquisition_profile = radio.provider_acquisition_profile()
        else:
            try:
                profile = self._get_profile()
            except Exception:
                logger.debug(
                    "state acquisition: failed to resolve profile", exc_info=True
                )
                return
            # MOR-5463: the declaration for this connection's transport.
            acquisition_profile = (
                acquisition_profile_for_transport(profile, control_transport_of(radio))
                if isinstance(profile, RadioProfile)
                else getattr(profile, "state_acquisition", None)
            )
        if acquisition_profile is None:
            return
        scheduler = AcquisitionScheduler(
            profile=acquisition_profile,
            transport_budget_hz=civ_transport_budget_hz(radio),
        )
        service = RadioStateModelService(
            store=self.command_state_store,
            scheduler=scheduler,
        )
        freshness_service = StateFreshnessService(
            store=self.command_state_store,
            scheduler=scheduler,
            on_delta=self._on_state_freshness_delta,
            radio=radio,
            tx_active_hint=self.tx_active_hint,
        )
        coalescer = MeterObservationCoalescer()
        self._state_freshness_service = freshness_service
        try:
            setattr(radio, "state_model_service", service)
            setattr(radio, "_state_freshness_service", freshness_service)
            setattr(radio, "_acquisition_scheduler", scheduler)
            setattr(radio, "_meter_observation_coalescer", coalescer)
            setattr(radio, "_state_store", self.command_state_store)
        except Exception:
            logger.debug("state acquisition: failed to attach services", exc_info=True)

    def _publish_single_receiver_topology(self) -> None:
        """Publish MAIN when the declared topology has exactly one receiver.

        This is a provider-neutral structural fact.  It carries no A/B or TX
        meaning and has no freshness deadline because topology cannot decay
        within a provider connection epoch.
        """

        if self._radio is None:
            return
        try:
            profile = self._get_profile()
        except Exception:
            logger.debug("topology: failed to resolve radio profile", exc_info=True)
            return
        if profile.receiver_count != 1:
            return
        self.command_state_store.apply_current(
            Observation(
                path=FieldPath.global_("slow_state", "active"),
                value="MAIN",
                source=SourceMetadata(
                    source="local_reconcile",
                    provider="radio_topology",
                    native_id="single_receiver_main",
                ),
                timestamp_monotonic=time.monotonic(),
            )
        )

    def _radio_ready(self) -> bool:
        """Backend view of radio readiness (CI-V healthy)."""
        return bool(radio_ready(self._radio))

    def _managed_tx_publication_pending(self) -> bool:
        port = self._production_managed_tx_port
        return (
            isinstance(port, ManagedTxPublicationObservable)
            and port.provider_publication_pending is True
        )

    def attach_rigctl_channel(self, open_channel: OpenRigctlChannel) -> None:
        """Serve ``/api/v1/rigctl`` through the bundled rigctld server (MOR-3536)."""
        self._rigctl_channel = open_channel

    def note_operator_disconnect(self) -> None:
        """Record an intentional operator radio disconnect (MOR-3452)."""

        self._operator_disconnected = True
        self._set_operator_stop("stopped")

    def note_operator_connect(self) -> None:
        """Clear the operator-disconnect mark on operator connect (MOR-3452)."""

        self._operator_disconnected = False
        if self._operator_stop_state() is not None:
            self._set_operator_stop("connecting")

    def _set_operator_stop(self, stop: OperatorStop | None) -> None:
        self._operator_stop = stop
        asyncio.get_running_loop().call_soon(self._broadcast_state_update)

    def _operator_stop_state(self) -> OperatorStop | None:
        """The served ``operatorStop``; a radio that reads connected ends it."""

        if self._operator_stop is not None and self._radio_connected_or_ready():
            self._operator_stop = None
        return self._operator_stop

    async def _operator_connect(self, radio: Radio) -> None:
        """Connect on the operator's request; a failure leaves a stop in force."""

        stopped = self._operator_stop_state() is not None
        self.note_operator_connect()
        try:
            await radio.connect()
        except RadioSessionHeldError:
            if stopped:
                # Not a lost network: the radio answered, and it is the
                # operator's stop that keeps Core from logging in again.
                self._operator_disconnected = True
                self._set_operator_stop("still_busy")
            raise
        except BaseException:
            if stopped:
                self._set_operator_stop("stopped")
            raise
        if stopped:
            self._set_operator_stop(None)

    def _operator_disconnect_active(self) -> bool:
        """Whether the radio is down after an operator disconnect (MOR-3452).

        Reads only the radio's public ``connected`` / readiness surface,
        never private lifecycle state. The mark heals on the next
        evaluation while connected, so a backend-side reconnect needs no
        explicit clearing.
        """

        if not self._operator_disconnected:
            return False
        if self._radio_connected_or_ready():
            self._operator_disconnected = False
            return False
        return True

    def _radio_connected_or_ready(self) -> bool:
        return getattr(self._radio, "connected", False) is True or self._radio_ready()

    def _startup_busy_hold(self) -> tuple[bool, float | None]:
        """Whether the first connect waits out a busy reject (MOR-3391).

        Read through the radio's public busy surface only; a radio
        without it is never busy. The retry number is the live cooldown
        remainder while one runs, else the hold's cooldown between two
        busy passes. A hold without a number is a radio that has not
        answered discovery yet (MOR-6463): nothing said "in use", so it is
        not reported as busy.
        """
        event = getattr(self._radio, "startup_busy_hold_event", None)
        if not isinstance(event, asyncio.Event) or not event.is_set():
            return False, None
        retry = getattr(self._radio, "startup_busy_hold_retry_in_seconds", None)
        if isinstance(retry, bool) or not isinstance(retry, (int, float)):
            return False, None
        return True, float(retry)

    def _connection_identity_payload(self) -> ConnectionIdentityRecord | None:
        """The served ``connection.identity`` object (MOR-3071).

        ``None`` when the radio has no identity yet — no connect attempt
        opened its link (port missing, busy or denied), or the backend
        publishes no identity at all. Read through the radio's
        ``connection_identity`` (the typed record from
        ``core/radio_protocol.py``); camelCase like the rest of
        ``connection``.

        The ONE producer of this record: ``GET /api/v1/info`` and the
        control-WS state payload (MOR-4279) serialize it alike. A verified
        or pending identity is published as ``no_response`` during a known
        serial outage, retaining any answer fields (MOR-5916).

        Only a real ``RadioIdentity`` is serialised. Anything else the
        attribute may hold (including the ``Mock`` a test double returns
        for it) is served as ``null`` rather than raising on ``.status``.
        """
        identity = (
            getattr(self._radio, "connection_identity", None)
            if self._radio is not None
            else None
        )
        if not isinstance(identity, RadioIdentity):
            return None
        status = identity.status
        if (
            status in (RadioIdentityStatus.VERIFIED, RadioIdentityStatus.CHECKING)
            and getattr(self._radio, "serial_link_responding", None) is False
        ):
            status = RadioIdentityStatus.NO_RESPONSE
        return {
            "status": status.value,
            "expectedModel": identity.expected_model,
            "answeredModel": identity.answered_model,
            "answeredId": identity.answered_id,
        }

    def _connection_session_payload(self) -> ConnectionSessionRecord:
        """The served ``connection.session`` object (MOR-3391 part 2).

        The ONE producer of this record: ``GET /api/v1/info`` and the
        control-WS state payload (MOR-4279) serialize it alike.
        """
        return _startup_busy_session_payload(
            *self._startup_busy_hold(), self._operator_stop_state()
        )

    def _set_scope_data_callback(self, callback: Any) -> None:
        """Set the scope data callback on the radio if it supports it."""
        if self._radio is not None and self._hardware_scope_available:
            self._radio.on_scope_data(callback)  # type: ignore[attr-defined]

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @property
    def scope_hub(self) -> ScopeHub:
        if self._scope_hub is None:
            hub = ScopeHub(encoder=encode_scope_frame_v2)
            profile = (
                self._resolve_profile_if_identified()
                if self._hardware_scope_available
                else None
            )
            if (
                self._hardware_scope_available
                and self._radio is not None
                and profile is not None
                and profile.scope_span_presets_hz
            ):
                self._radio_scope_session = cast(
                    ScopeSessionProvider, self._radio
                ).scope_session()
                self._radio_scope_session.tx_probe = self._scope_tx_known
                self._radio_scope_source = RadioScopeSource(
                    profile,
                    self._radio_scope_session,
                    on_mode_change=self._on_scope_mode_change,
                    on_fresh_frame=self._scope_clear_check,
                )
                self._set_scope_data_callback(self._radio_scope_source.feed_frame)
                hub.register(
                    "radio",
                    self._radio_scope_source,
                    on_demand=self._radio_scope_session.set_demand,
                )
            if self._audio_scope_source is not None:
                hub.register("audio_fft", self._audio_scope_source)
            self._scope_hub = hub
            try:
                self._register_iq_scope_source(hub)
            except Exception:
                logger.warning("optional IQ scope construction failed", exc_info=True)
        return self._scope_hub

    def _on_scope_mode_change(self, receiver: int, _mode: int) -> None:
        """A streamed frame reported a new scope mode: re-read the passband
        geometry so the client's passband re-proof is not left to the slow
        ordinary poll of the PBT leaves."""
        if isinstance(self._radio_poller, RadioPoller):
            self._radio_poller.request_scope_mode_geometry_readback(receiver)

    def _register_iq_scope_source(self, hub: ScopeHub) -> None:
        config = self._config.sdr_config
        iq_source = self._config.iq_source
        if iq_source is None or self._iq_scope_source is not None:
            return
        factory = self._config.sdr_source_factory
        display_config: SdrConfig | IqDisplayConfig = (
            config if config is not None else IqDisplayConfig()
        )
        try:
            provider = (
                factory(config)
                if factory is not None and config is not None
                else build_source(iq_source)
            )
        except Exception as exc:
            self._iq_scope_construction_error = str(exc)
            self._iq_scope_construction_reason = (
                exc.reason
                if isinstance(exc, IqSourceError)
                else "binding_missing"
                if isinstance(exc, ImportError)
                else "unknown"
            )
            raise
        loop = asyncio.get_running_loop()

        def controller_factory(iq: IqSource, sink: IqTxSink) -> SdrScopeController:
            return SdrScopeController(iq, sink, display_config, clock=loop.time)

        stream_hub = IqStreamHub(
            provider,
            controller_factory=controller_factory,
            station_access=self._primary_vfo_freq_and_tx,
        )
        source = IqFftSource(
            stream_hub=stream_hub,
            invert_spectrum=display_config.invert_spectrum,
            on_placement_status_change=self._broadcast_state_update,
            loop=loop,
        )
        hub.register("iq_fft", source)
        self._iq_scope_source = source
        self._iq_scope_construction_error = None
        self._iq_scope_construction_reason = None

    def register_scope_handler(self, handler: "ScopeHandler") -> None:
        self._scope_handlers.add(handler)
        self._broadcast_ws_client_state_update()

    def unregister_scope_handler(self, handler: "ScopeHandler") -> None:
        self._scope_handlers.discard(handler)
        self._broadcast_ws_client_state_update()

    @staticmethod
    def _active_primary_freq_mode_value(
        snapshot: StateSnapshot, name: str
    ) -> Any | None:
        """Read a primary-receiver freq/mode field, scheme-agnostic.

        Snapshots key the primary receiver under ``"0"`` (legacy Icom poller)
        or ``"main"`` (Yaesu CAT / rigctld). Try each canonical primary id in
        order and return the first present value; return ``None`` if no
        candidate id carries the field.
        """
        for receiver_id in primary_receiver_snapshot_ids():
            try:
                return snapshot.field(
                    FieldPath.active(receiver_id, "freq_mode", name)
                ).value
            except KeyError:
                continue
        return None

    def _sdr_scope_active(self) -> bool:
        return self._iq_scope_source is not None and self._iq_scope_source.active

    def _sdr_status_payload(self) -> dict[str, Any]:
        config = self._config.sdr_config
        iq_source = self._config.iq_source
        source = self._iq_scope_source
        last_error = (
            source.last_error
            if source is not None
            else self._iq_scope_construction_error
        )
        reason = (
            source.failure_reason
            if source is not None
            else self._iq_scope_construction_reason
        )
        state = (
            "error"
            if last_error is not None or reason == "invalid_setting"
            else "disabled"
        )
        if (
            reason != "invalid_setting"
            and source is not None
            and source.active
            and source.started_at is not None
        ):
            activated_at = source.stream_activated_at
            last_frame = source.last_live_frame_at
            current_frame = (
                activated_at is not None
                and last_frame is not None
                and last_frame >= activated_at
            )
            # The first-frame grace counts from stream activation when the device
            # opened inside the start window, so a slow open does not eat it. An
            # activation after the window already lapsed does not restart it.
            last = last_frame if last_frame is not None else source.started_at
            if (
                last_frame is None
                and activated_at is not None
                and 0 <= activated_at - source.started_at <= source.start_grace_s
            ):
                last = activated_at
            grace = FRAME_STALE_S if current_frame else source.start_grace_s
            if last_frame is not None and not current_frame:
                state = "reconnecting"
            elif last is not None and asyncio.get_running_loop().time() - last > grace:
                state = "reconnecting"
            else:
                state = "streaming" if current_frame else "starting"
        status: dict[str, Any] = {
            "state": state,
            "device": config.device_args
            if config is not None
            else iq_source.kind
            if iq_source is not None
            else "",
            "sampleRateHz": config.sample_rate_hz
            if config is not None
            else source.sample_rate_hz
            if source is not None
            else 0,
            "spanHz": (config.span_hz or 0) if config else 0,
            "txFrozen": self._iq_scope_source.tx_frozen
            if self._iq_scope_source
            else False,
            "overflowCount": source.overflow_count if source is not None else 0,
            "overflowPerMin": source.overflow_per_min if source is not None else 0,
            "frequencyInRange": source is None or source.frequency_in_range,
            "retuneStatus": source.retune_status if source is not None else None,
            "engineDegraded": source.producer.degraded
            if source is not None and source.active
            else None,
            "reasonCode": reason,
            "lastError": last_error,
        }
        measurements = self._sdr_measurements
        if source is not None and source.active and measurements is not None:
            measured_source, activated_at, stats = measurements
            if measured_source is source and activated_at == source.stream_activated_at:
                if stats.usable_bandwidth_hz is not None:
                    status["usableBandwidthHz"] = stats.usable_bandwidth_hz
                if stats.levels is not None:
                    status["levels"] = {
                        "gains": stats.levels.gains,
                        "clipPct": stats.levels.clip_pct,
                        "rmsDbfs": stats.levels.rms_dbfs,
                    }
        return status

    def _sdr_status_key(self) -> tuple[object, ...]:
        return tuple(self._sdr_status_payload().values())

    async def _refresh_sdr_measurements(self) -> None:
        source = self._iq_scope_source
        if source is None or not source.active:
            self._sdr_measurements = None
            return
        activated_at = source.stream_activated_at
        # The pipeline snapshot also takes the spectrum worker's lock.
        pipeline = await asyncio.to_thread(source.pipeline_stats)
        stats = pipeline.source
        self._sdr_measurements = (
            (source, activated_at, stats)
            if isinstance(stats, IqSourceStatsSnapshot)
            else None
        )

    async def _sdr_status_monitor(self) -> None:
        last_key: tuple[object, ...] | None = None
        while True:
            await asyncio.sleep(1.0)
            await self._refresh_sdr_measurements()
            key = self._sdr_status_key()
            if key != last_key:
                self._broadcast_state_update()
                last_key = key

    def _primary_vfo_freq_and_tx(self) -> IqStationState:
        snapshot = self.command_state_store.snapshot()
        frequency = self._active_primary_freq_mode_value(snapshot, "freq_hz")
        freq_hz = frequency if isinstance(frequency, int) and frequency > 0 else None
        observed_ptt = project_observed_ptt(snapshot)
        tx_active = self.tx_active_hint() or observed_ptt is ObservedPtt.ON
        rx_until_s: float | None = None
        if not tx_active and observed_ptt is ObservedPtt.OFF:
            field = snapshot.field(OBSERVED_PTT_PATH)
            if field.max_age is not None:
                rx_until_s = field.last_observed_monotonic + field.max_age
        return IqStationState(freq_hz, tx_active, rx_until_s)

    def _update_iq_radio_state(self) -> None:
        source = self._iq_scope_source
        if not self._stopping and source is not None:
            source.stream_hub.update_station(self._primary_vfo_freq_and_tx())

    # ------------------------------------------------------------------
    # RadioPoller integration
    # ------------------------------------------------------------------

    @property
    def command_queue(self) -> CommandQueue:
        """Command queue consumed by RadioPoller."""
        return self._command_queue

    async def enqueue_managed_positive_tx(
        self,
        *,
        ready: asyncio.Future[None],
        submission: asyncio.Task[Any],
        source: CommandSource,
        session_id: str | None,
        expires_at_monotonic: float,
        connection_generation: object,
    ) -> Any:
        """Join one pre-registered positive transition to the shared queue."""
        loop = asyncio.get_running_loop()
        completion: asyncio.Future[None] = loop.create_future()
        self._command_queue.put_ordered(
            None,
            future=completion,
            source=source,
            session_id=session_id,
            expires_at_monotonic=expires_at_monotonic,
            provider_generation=self.command_state_store.provider_generation,
            connection_generation=connection_generation,
            positive_tx_ready=ready,
            positive_tx_submission=submission,
        )
        try:
            await asyncio.wait(
                (completion,), timeout=max(0.0, expires_at_monotonic - loop.time())
            )
            if not (completion.done() or _is_accepted(submission)):
                raise TimeoutError
            # The deadline is for admission. An admitted key answers with what
            # the radio did, which the authority's attempt timeout bounds.
            await completion
        except BaseException:
            completion.cancel()
            if not submission.done():
                submission.cancel()
            await asyncio.gather(submission, return_exceptions=True)
            raise
        return submission.result()

    @property
    def state_diagnostics(self) -> StateDiagnosticsRecorder:
        """Behavior-neutral state-pipeline diagnostics recorder."""
        return self._state_diagnostics

    def register_control_event_queue(
        self,
        q: BoundedQueue[dict[str, Any]],
        *,
        session_id: str | None = None,
        leaf_deltas: bool = False,
    ) -> StateUpdateFrame:
        """Register a client and return its shared-encoder full baseline."""
        existing_queues = set(self._control_event_queues)
        self._control_event_queues.add(q)
        if leaf_deltas:
            self._leaf_delta_queues.add(q)
        if session_id is not None:
            self._session_queues[session_id] = q
        try:
            return self._publish_control_state_baseline(q, peers=existing_queues)
        except BaseException:
            # Registration is transactional: an unbased queue must never
            # survive a failed/cancelled baseline encode.
            self._control_event_queues.discard(q)
            self._leaf_delta_queues.discard(q)
            if session_id is not None:
                self._session_queues.pop(session_id, None)
            raise

    def unregister_control_event_queue(
        self,
        q: BoundedQueue[dict[str, Any]],
        *,
        session_id: str | None = None,
    ) -> None:
        """Unregister a ControlHandler event queue."""
        was_registered = q in self._control_event_queues
        self._control_event_queues.discard(q)
        self._leaf_delta_queues.discard(q)
        if session_id is not None and self._session_queues.get(session_id) is q:
            self._session_queues.pop(session_id, None)
        if was_registered:
            self._broadcast_ws_client_state_update()

    def broadcast_event(self, name: str, data: dict[str, Any]) -> None:
        """Push an event to all ControlHandler event queues."""
        event = {"type": "event", "name": name, "data": data}
        for q in list(self._control_event_queues):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                logger.debug("broadcast_event: queue full, dropping event=%s", name)

    def tx_active_hint(self) -> bool:
        """Whether managed transmit is keyed, from the last change notification.

        Synchronous and cheap: the authority exposes state only through async
        ``snapshot()``, so the bool is cached and refreshed from
        ``_on_managed_tx_changed``. No authority means not keyed.
        """

        return self._managed_tx_keyed

    def _bind_managed_tx_hint(self, authority: object) -> None:
        """Register the change listener that keeps ``tx_active_hint`` current."""

        subscribe = getattr(authority, "subscribe_changes", None)
        if not callable(subscribe):
            return
        self._managed_tx_hint_authority = authority
        unsubscribe = subscribe(self._on_managed_tx_changed)
        self._managed_tx_change_unsubscribe = unsubscribe

    def _refresh_managed_tx_keyed(self) -> None:
        authority = self._managed_tx_hint_authority
        if authority is None:
            authority = self._managed_tx_authority()
        if authority is None:
            self._managed_tx_keyed = False
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._spawn(self._read_managed_tx_keyed(authority))

    async def reread_managed_tx_keyed(self) -> None:
        """Take ``tx_active_hint`` from the authority now.

        For the end of :meth:`stop`, which detaches the change listener before
        the last release: without this the hint keeps the old key (MOR-7062).
        """
        authority = self._managed_tx_authority()
        if authority is None:
            self._managed_tx_keyed = False
            return
        await self._read_managed_tx_keyed(authority)

    async def _read_managed_tx_keyed(self, authority: object) -> None:
        try:
            projection = await authority.snapshot()  # type: ignore[attr-defined]
        except Exception:
            logger.debug("managed TX hint snapshot failed", exc_info=True)
            return
        self._managed_tx_keyed = (
            projection.state.intent.kind is not ManagedTxIntentKind.RX
        )
        self._update_iq_radio_state()

    def _on_managed_tx_changed(self) -> None:
        """Queue one coalesced managed-transmit document per control client.

        The document is the same record ``GET /api/v1/managed-transmit``
        serves (MOR-4279). It is built in a spawned task because the
        change listener runs synchronously while the authority holds its
        asyncio lock — awaiting ``authority.snapshot()`` here would
        deadlock — and because the HTTP document build is async anyway.
        """
        self._refresh_managed_tx_keyed()
        if self._stopping:
            return
        self._update_iq_radio_state()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # No loop (a synchronous caller): nothing can be spawned or
            # delivered; the next change re-announces.
            return
        self._managed_tx_document_seq += 1
        self._spawn(self._publish_managed_tx_document(self._managed_tx_document_seq))

    async def _publish_managed_tx_document(self, seq: int) -> None:
        try:
            document = await self._managed_tx_document()
        except Exception:
            logger.debug("managed TX document push failed", exc_info=True)
            return
        if seq != self._managed_tx_document_seq:
            # A newer change notification already built a fresher document;
            # never queue an older record behind it.
            return
        # The page now shows this reading: the next broadcast compares with it.
        self._last_announced_observed_ptt = ObservedPtt(
            document["txObservation"]["observedPtt"]
        )
        event = {"type": "event", "name": "managed_transmit_changed", "data": document}
        for q in list(self._control_event_queues):
            if (
                not q.full()
                or q.has(_is_managed_tx_invalidation)
                or not q.has(_is_state_update)
            ):
                q.replace_matching_with_front(event, _is_managed_tx_invalidation)
                continue
            # The notice would push out the oldest entry, a state delta nobody
            # would miss. One full state goes in place of the queued updates
            # (MOR-6805).
            baseline: list[dict[str, Any]] = []
            with contextlib.suppress(RuntimeError):
                full = self._publish_control_state_baseline(
                    q, peers=self._control_event_queues - {q}
                )
                baseline = [{"type": "state_update", "data": full}]
            q.replace_matching_with_front(
                event,
                _is_state_update if baseline else _is_managed_tx_invalidation,
                then=baseline,
            )

    def _broadcast_ws_client_state_update(
        self,
        *,
        queues: Collection[BoundedQueue[dict[str, Any]]] | None = None,
    ) -> None:
        """Deliver a public-state update for live WS client count changes."""
        if self._stopping:
            return
        target_queues = self._control_event_queues if queues is None else queues
        if not target_queues:
            return
        self._broadcast_state_update(force=True, queues=target_queues)

    def _on_rx_start_status_change(self) -> None:
        """Deliver a public-state update when the RX-start record changed.

        MOR-4279: the retained ``audioReceive`` failure is set on a relay
        start failure and dropped on a later success even when no audio
        client came or went (tap-only relays), so the client-count hook
        alone would miss the change. Routed through the normal (non-forced)
        delivery so the delivery key decides: a retry producing the SAME
        failure record stays silent, a changed record delivers once.
        """
        if self._stopping:
            return
        if not self._control_event_queues:
            return
        self._last_state_broadcast = 0.0
        self._broadcast_state_update()

    def set_digital_voice(
        self, *, enabled: bool, receiver: int, queue: Any
    ) -> dict[str, Any]:
        """Run the ``set_digital_voice`` command (MOR-3139).

        Server-owned: the flag and the demodulator live on the web server,
        not in the radio. Enabling first creates the station demodulator
        (a missing or broken provider fails the command before the radio
        is touched) and then queues the existing ``set_mode`` path
        whenever a fresh USB is not known for the receiver — a missing or
        stale mode reading also queues, it never counts as USB. The
        switch is confirmed only by a StateStore USB observation newer
        than the queued change in the current provider generation; the
        confirmation wait is bounded (a timeout switches FreeDV back off
        and tells the operator why). Enabling without a factory or on an
        Opus-native radio is refused with a clear command error.
        """
        if enabled:
            if self._config.voice_demodulator_factory is None:
                raise ValueError(
                    "set_digital_voice is not available: "
                    "this station has no voice demodulator"
                )
            if self._audio_broadcaster.rx_pcm_tap_source is None:
                raise ValueError(
                    "set_digital_voice is not available: "
                    "this radio's RX audio is Opus, not PCM"
                )
            self._audio_broadcaster.set_digital_voice(True, receiver)
            self._digital_voice_enabled = True
            self._digital_voice_receiver = receiver
            self._ensure_digital_voice_usb(receiver, queue)
        else:
            self._audio_broadcaster.set_digital_voice(False, receiver)
            self._digital_voice_enabled = False
            self._digital_voice_confirmed = False
            self._digital_voice_request_at = None
            self._digital_voice_generation = None
        if not self._stopping and self._control_event_queues:
            self._last_state_broadcast = 0.0
            self._broadcast_state_update()
        return {"enabled": enabled, "receiver": receiver}

    def _ensure_digital_voice_usb(self, receiver: int, queue: Any) -> None:
        """Queue the USB mode change unless fresh USB is known (MOR-3139).

        A fresh USB observation for the receiver in the current provider
        generation confirms at once with no queue; anything else — a
        non-USB mode, a missing reading, a stale one — queues a
        ``SetMode`` to USB and arms the bounded confirmation wait.
        """
        observed = self._digital_voice_observed_mode(receiver)
        current_generation = self.command_state_store.provider_generation
        if (
            observed is not None
            and observed[0] == "USB"
            and observed[2] == current_generation
        ):
            self._digital_voice_confirmed = True
            self._digital_voice_request_at = None
            self._digital_voice_generation = None
            return
        queue.put(SetMode("USB", receiver=receiver))
        self._digital_voice_confirmed = False
        self._digital_voice_request_at = time.monotonic()
        self._digital_voice_generation = current_generation

    def _digital_voice_observed_mode(
        self, receiver: int
    ) -> tuple[str, float, int] | None:
        """The fresh observed mode for *receiver*: value, when, generation."""
        snapshot = self.command_state_store.snapshot()
        receiver_ids = (
            primary_receiver_snapshot_ids() if receiver == 0 else ("1", "sub")
        )
        for receiver_id in receiver_ids:
            try:
                field = snapshot.field(
                    FieldPath.active(receiver_id, "freq_mode", "mode")
                )
            except KeyError:
                continue
            if (
                field.freshness is FreshnessState.FRESH
                and isinstance(field.value, str)
                and field.value
            ):
                return (
                    field.value,
                    field.last_observed_monotonic,
                    field.provider_generation,
                )
        return None

    def _confirm_digital_voice_from_store(self, receiver: int) -> None:
        """Confirm a pending switch from the store's USB observation."""
        observed = self._digital_voice_observed_mode(receiver)
        if observed is None or observed[0] != "USB":
            return
        if observed[2] != self.command_state_store.provider_generation:
            return
        request_at = self._digital_voice_request_at
        if request_at is None or observed[1] <= request_at:
            # Not newer than the queued change: the write has not landed
            # yet (or the reading predates the request).
            return
        self._digital_voice_confirmed = True
        self._digital_voice_request_at = None
        self._digital_voice_generation = None

    def _reconcile_digital_voice(self, receiver: int, mode: str | None) -> None:
        """Reconcile FreeDV with an executed mode write (MOR-3139).

        Fed by the poller's ``mode_changed`` event, which fires when a
        mode write executes — it says the command was sent, never what
        the radio now reads. A USB execution therefore never confirms:
        confirmation waits for the store observation. A non-USB
        execution while the switch is still unconfirmed means a newer
        mode change replaced our queued USB one (the queue coalesces by
        type), so FreeDV switches off and the operator is told why.
        After confirmation a non-USB execution only switches it off —
        the radio left USB — with no toast: the state carries the news.
        """
        if not self._digital_voice_enabled or receiver != self._digital_voice_receiver:
            return
        if mode == "USB":
            if not self._digital_voice_confirmed:
                self._confirm_digital_voice_from_store(receiver)
            return
        if mode is None:
            return
        if not self._digital_voice_confirmed:
            self._switch_digital_voice_off_with_notice(
                "superseded",
                "FreeDV switched off: a newer mode change replaced "
                "the queued switch to USB",
            )
            return
        self._switch_digital_voice_off()

    def _reconcile_digital_voice_from_snapshot(self) -> None:
        """Snapshot path (MOR-3139): re-read the receiver mode from the store.

        Front-panel turns arrive here, as does the USB readback that
        confirms a pending switch — and the bounded wait for it. A
        provider generation change re-arms the USB request instead of
        confirming from a previous epoch's readings.
        """
        if not self._digital_voice_enabled:
            return
        receiver = self._digital_voice_receiver
        current_generation = self.command_state_store.provider_generation
        if (
            self._digital_voice_request_at is not None
            and self._digital_voice_generation != current_generation
        ):
            self._digital_voice_confirmed = False
            self._ensure_digital_voice_usb(receiver, self._command_queue)
            return
        observed = self._digital_voice_observed_mode(receiver)
        if self._digital_voice_confirmed:
            if observed is not None and observed[0] != "USB":
                self._switch_digital_voice_off()
            return
        if observed is not None and observed[0] == "USB":
            self._confirm_digital_voice_from_store(receiver)
            return
        request_at = self._digital_voice_request_at
        if (
            request_at is not None
            and time.monotonic() - request_at > DIGITAL_VOICE_USB_CONFIRM_TIMEOUT_S
        ):
            self._switch_digital_voice_off_with_notice(
                "timeout",
                "FreeDV switched off: the radio did not confirm USB "
                "in time, so the decoder never started",
            )

    def _switch_digital_voice_off(self) -> None:
        """Drop FreeDV routing without publishing (callers publish)."""
        self._digital_voice_enabled = False
        self._digital_voice_confirmed = False
        self._digital_voice_request_at = None
        self._digital_voice_generation = None
        self._audio_broadcaster.set_digital_voice(False, self._digital_voice_receiver)

    def _switch_digital_voice_off_with_notice(self, reason: str, message: str) -> None:
        """Switch FreeDV off and tell the operator why (MOR-3139)."""
        self._switch_digital_voice_off()
        self.broadcast_notification(
            "warning",
            message,
            "system",
            code="digitalVoiceSwitchedOff",
            params={"reason": reason},
        )

    def _on_digital_voice_change(self) -> None:
        """Deliver a public-state update when ``digitalVoice`` changed.

        Mirrors :meth:`_on_rx_start_status_change`: demodulator status
        polls (at most twice a second) and provider-failure switch-offs
        reach control clients through the normal delivery key, so an
        unchanged record stays silent.
        """
        if not self._audio_broadcaster.digital_voice_enabled:
            self._digital_voice_enabled = False
            self._digital_voice_confirmed = False
            self._digital_voice_request_at = None
            self._digital_voice_generation = None
        if self._stopping:
            return
        if not self._control_event_queues:
            return
        self._last_state_broadcast = 0.0
        self._broadcast_state_update()

    _DIGITAL_VOICE_NOTICES = {
        "provider_error": (
            "FreeDV switched off: the voice decoder failed, the radio sound continues"
        ),
        "receiver_not_in_stream": (
            "FreeDV has no audio to decode: the requested receiver "
            "is not in the current RX stream, the radio sound continues"
        ),
    }

    def _on_digital_voice_notice(self, key: str) -> None:
        """Toast a demodulator episode the state alone cannot carry (MOR-3139)."""
        message = self._DIGITAL_VOICE_NOTICES.get(key)
        if message is None:
            return
        self.broadcast_notification(
            "warning",
            message,
            "system",
            code="digitalVoiceSwitchedOff",
            params={"reason": key},
        )

    def _digital_voice_available(self) -> bool:
        """Whether the station offers digital voice at all (MOR-3139).

        Only when a demodulator factory is configured: without one the
        state documents carry no ``digitalVoice`` leaf at all, so pages
        built before the feature keep validating — a missing leaf reads
        as off. Callers guard both the payload and its delivery-key
        share with this, the way optional domains stay invisible.
        """
        return self._config.voice_demodulator_factory is not None

    def _digital_voice_payload(
        self, status: VoiceDemodStatus | None = None
    ) -> dict[str, Any]:
        """The ``digitalVoice`` state object (MOR-3139).

        ``enabled``/``receiver`` say whether the station decoder is
        switched on and for which receiver; the rest is the demodulator
        status (the off-state record while switched off). Pass the
        status fetched for this publication so one payload never reads
        the demodulator twice. While switched off the off-state record
        is used without touching the demodulator at all. Only called
        when :meth:`_digital_voice_available` holds.
        """
        enabled = bool(
            self._digital_voice_enabled
            and self._audio_broadcaster.digital_voice_enabled
        )
        if not enabled or status is None:
            status = self._audio_broadcaster.digital_voice_status()
        return {
            "enabled": enabled,
            "receiver": self._digital_voice_receiver,
            "sync": status["sync"],
            "snr_db": status["snr_db"],
            "tune_hint": status["tune_hint"],
            "overloaded": status["overloaded"],
        }

    def _broadcast_state_update(
        self,
        *,
        force: bool = False,
        queues: Collection[BoundedQueue[dict[str, Any]]] | None = None,
    ) -> None:
        """Broadcast current state to all control WS clients (throttled).

        Uses delta encoding to reduce payload size for subsequent updates.
        Sends full state on initial connection, then only changed fields.
        """
        # Final scope restoration can still receive CI-V callbacks after
        # shutdown has cancelled and joined the background tasks.
        if self._stopping:
            return
        # Front-panel path (MOR-3139): a mode turned at the radio arrives
        # as a polled store observation, so reconcile before building —
        # the delivery key below then carries a switch-off at once, even
        # with no control client subscribed.
        self._reconcile_digital_voice_from_snapshot()
        self._update_iq_radio_state()
        now = time.monotonic()
        pending = self._pending_state_broadcast_task
        me: asyncio.Task[Any] | None = None
        if (
            not force
            and now - self._last_state_broadcast < STATE_BROADCAST_MIN_INTERVAL_S
        ):
            try:
                me = asyncio.current_task()
            except RuntimeError:
                return
            # MOR-5847: the held-back push itself has done its waiting; woken
            # a rounding error short of its window it sends all the same (it
            # used to find itself still pending, re-arm nothing and end with
            # nothing sent). The bypass is that push's own: a caller that is
            # no task at all (``loop.call_soon``, the SDR placement notifier)
            # has ``me`` None, which must not read as "another push is
            # pending" when nothing is.
            if pending is None or pending is not me:
                if pending is None or pending.done():
                    delay = max(
                        0.0,
                        STATE_BROADCAST_MIN_INTERVAL_S
                        - (now - self._last_state_broadcast),
                    )
                    self._pending_state_broadcast_task = self._spawn(
                        self._delayed_state_broadcast(delay)
                    )
                return
        self._last_state_broadcast = now
        if pending is not None and pending is not me:
            pending.cancel()
        self._pending_state_broadcast_task = None

        try:
            snapshot = self._snapshot_for_delivery()
        except RuntimeError:
            logger.warning("state broadcast skipped: provider generation churned")
            return
        # The managed-transmit document carries `txObservation.observedPtt`,
        # projected from the store path `global.tx_state.observed_ptt` — not
        # from the public `ptt` leaf, which can diverge from it (unqualified
        # or aged readings project to unknown while `ptt` keeps its value).
        # Announce projection changes with the existing invalidation event so
        # the page refetches the document it actually displays.
        observed_ptt = project_observed_ptt(snapshot)
        if self._last_announced_observed_ptt is None:
            self._last_announced_observed_ptt = observed_ptt
        elif observed_ptt != self._last_announced_observed_ptt:
            self._last_announced_observed_ptt = observed_ptt
            self._on_managed_tx_changed()
        # Skip the public-state build/delta/fan-out when no control client is
        # subscribed (a connecting client gets initial state on connect via force=True).
        if not force and not self._control_event_queues:
            return
        voice_status = (
            self._audio_broadcaster.digital_voice_status()
            if self._digital_voice_available()
            else None
        )
        body = self._build_public_state_from_snapshot(
            snapshot, digital_voice_status=voice_status
        )
        if self.command_state_store.provider_generation != snapshot.provider_generation:
            logger.warning("state broadcast skipped: provider generation changed")
            return
        state_key = self._public_state_delivery_key(
            snapshot,
            health_revision=int(body.get("healthRevision", 0)),
            digital_voice_status=voice_status,
        )
        last_key = self._last_broadcast_state_key
        if not force and state_key == last_key:
            return
        if (
            not force
            and last_key is not None
            and state_key.same_content(last_key)
            and now >= self._liveness_unthrottled_until
            and now - self._last_state_delivery < LIVENESS_DELIVERY_INTERVAL_S
        ):
            self._defer_liveness_delivery(
                LIVENESS_DELIVERY_INTERVAL_S - (now - self._last_state_delivery)
            )
            return

        delta = self._encode_state_update(snapshot, body)
        self._mark_state_delivered(state_key, now)
        self._state_diagnostics.record(
            "web_delivery_trigger",
            "web.ws_state",
            revision=body.get("revision"),
            state_revision=body.get("stateRevision"),
            freshness_revision=body.get("freshnessRevision"),
            observation_seq=body.get("observationSeq"),
            health_revision=body.get("healthRevision"),
            delta_type=delta.get("type"),
            clients=len(self._control_event_queues),
        )

        target_queues = self._control_event_queues if queues is None else queues
        self._fanout_state_update(target_queues, delta, body)

    def enqueue_control_state_baseline(self, q: BoundedQueue[dict[str, Any]]) -> None:
        """Queue a full baseline for one already-running control client."""
        self._publish_control_state_baseline(
            q, peers=self._control_event_queues - {q}, queue_baseline=True
        )

    def _publish_control_state_baseline(
        self,
        q: BoundedQueue[dict[str, Any]],
        *,
        peers: Collection[BoundedQueue[dict[str, Any]]],
        queue_baseline: bool = False,
    ) -> StateUpdateFrame:
        """Encode once, fan out normally, and derive one client's full base."""
        voice_status = (
            self._audio_broadcaster.digital_voice_status()
            if self._digital_voice_available()
            else None
        )
        snapshot, body = self._build_public_state_for_delivery(
            digital_voice_status=voice_status
        )
        if self.command_state_store.provider_generation != snapshot.provider_generation:
            raise RuntimeError("provider generation changed before state encoding")
        encoded = self._encode_state_update(snapshot, body)
        self._mark_state_delivered(
            self._public_state_delivery_key(
                snapshot,
                health_revision=int(body.get("healthRevision", 0)),
                digital_voice_status=voice_status,
            ),
            time.monotonic(),
        )
        self._fanout_state_update(peers, encoded, body)
        baseline = self._derive_full_state_update(encoded, body)
        if queue_baseline:
            q.replace_matching_with_front(
                {"type": "state_update", "data": baseline},
                _is_state_update,
                keep=_is_managed_tx_invalidation,
            )
        return baseline

    def _fanout_state_update(
        self,
        queues: Collection[BoundedQueue[dict[str, Any]]],
        encoded: StateUpdateFrame,
        body: dict[str, Any],
    ) -> None:
        """Deliver one shared state encode, recovering only overflowed queues.

        A queue outside ``_leaf_delta_queues`` gets a delta rendered top-level.
        """
        event: dict[str, Any] = {"type": "state_update", "data": encoded}
        top_level_event: dict[str, Any] | None = None
        for q in list(queues):
            queued = event
            if q not in self._leaf_delta_queues:
                if top_level_event is None:
                    top_level_event = {
                        "type": "state_update",
                        "data": top_level_delta(encoded, body),
                    }
                queued = top_level_event
            try:
                q.put_nowait(queued)
            except asyncio.QueueFull:
                q.replace_matching_with_front(
                    {
                        "type": "state_update",
                        "data": self._derive_full_state_update(encoded, body),
                    },
                    _is_state_update,
                    keep=_is_managed_tx_invalidation,
                )

    @staticmethod
    def _derive_full_state_update(
        encoded: StateUpdateFrame, body: dict[str, Any]
    ) -> StateUpdateFrame:
        """Convert one shared encode into a same-sequence full envelope."""
        full = copy.deepcopy(encoded)
        full["type"] = "full"
        full.pop("changed", None)
        full.pop("removed", None)
        full.pop("deltaVersion", None)
        full.pop("set", None)
        full.pop("unset", None)
        full["data"] = body
        return full

    def _mark_state_delivered(self, key: PublicStateDeliveryKey, now: float) -> None:
        """Record one delivered state; it carries any deferred liveness too."""
        self._last_broadcast_state_key = key
        self._last_state_delivery = now
        pending = self._pending_liveness_delivery_task
        self._pending_liveness_delivery_task = None
        if pending is None:
            return
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if pending is not current:
            pending.cancel()

    def _defer_liveness_delivery(self, delay: float) -> None:
        """Flush a held-back liveness-only change once its interval ends."""
        if (
            self._pending_liveness_delivery_task is not None
            and not self._pending_liveness_delivery_task.done()
        ):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._pending_liveness_delivery_task = self._spawn(
            self._delayed_state_broadcast(delay)
        )

    async def _delayed_state_broadcast(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            self._broadcast_state_update()
        except asyncio.CancelledError:
            pass

    def publish_monitor_mute(self) -> None:
        """Tell connected clients the server-owned monitor MUTE changed.

        The saved levels live outside the StateStore, so a store change never
        announces them. Called only after the AF writes have landed.
        """
        self._cached_public_state_key = None
        self._cached_public_state_payload = None
        self._broadcast_state_update(force=True)

    def build_public_state(self, *, updated_at: str | None = None) -> dict[str, Any]:
        """Return the canonical public state payload for web consumers."""
        snapshot, payload = self._build_public_state_for_delivery(updated_at=updated_at)
        if self.command_state_store.provider_generation != snapshot.provider_generation:
            raise RuntimeError("provider generation changed during public delivery")
        return payload

    def _public_state_delivery_key(
        self,
        snapshot: StateSnapshot,
        *,
        health_revision: int,
        digital_voice_status: VoiceDemodStatus | None = None,
    ) -> PublicStateDeliveryKey:
        liveness = connection_liveness_payload(self._radio)
        frame_stamp = connection_reply_stamp(self._radio)
        liveness_declaration = (
            (frame_stamp is not None, liveness["staleAfterMs"], liveness["source"])
            if liveness is not None
            else None
        )
        field_metadata = tuple(
            (
                field.path,
                field.source.source,
                field.source.provider,
                field.quality,
                field.clock_domain,
            )
            for field in snapshot.fields
        )
        # MOR-4279: the server-injected fact records ride in the delivery
        # key so a change in any of them alone re-delivers the state payload
        # (and only then — unchanged records never push).
        identity = self._connection_identity_payload()
        session = self._connection_session_payload()
        audio_receive = self._audio_broadcaster.rx_start_status()
        digital_voice = (
            self._digital_voice_payload(digital_voice_status)
            if self._digital_voice_available()
            else None
        )
        return PublicStateDeliveryKey(
            content=(
                self.monitor_mute.on,
                tuple(sorted(self.monitor_mute.saved_af.items())),
                _stable_record_key(identity),
                _stable_record_key(session),
                _stable_record_key(audio_receive),
                _stable_record_key(digital_voice),
                snapshot.state_revision,
                snapshot.freshness_revision,
                snapshot.provider_generation,
                health_revision,
                tuple(
                    sorted(
                        (str(path), message)
                        for path, message in self._declared_read_refusals().items()
                    )
                ),
                liveness_declaration,
                len(self._scope_handlers),
                len(self._control_event_queues),
                len(self._audio_broadcaster._clients),
                self._sdr_status_key(),
            ),
            field_metadata=field_metadata,
            liveness=(snapshot.observation_seq, frame_stamp),
        )

    def _public_state_etag(
        self,
        snapshot: StateSnapshot,
        *,
        health_revision: int,
        public_state_seq: int,
        liveness: Mapping[str, object] | None,
    ) -> str:
        # The validator is a strong hash of every delivery-key component:
        # opaque, stable, and well-formed regardless of what a component's
        # repr carries (quotes, spaces, non-ASCII error text).
        key = self._public_state_delivery_key(
            snapshot,
            health_revision=health_revision,
        )
        # A field-metadata change also advances ``observation_seq`` (in
        # ``key.liveness``), so ``key.field_metadata`` need not be hashed.
        components = (
            key.content
            + key.liveness
            + (
                public_state_seq,
                liveness.get("lastFrameAgeMs") if liveness else None,
                liveness.get("staleAfterMs") if liveness else None,
                liveness.get("source") if liveness else None,
            )
        )
        digest_source = "\x1f".join(repr(value) for value in components)
        digest = hashlib.sha256(digest_source.encode()).hexdigest()[:32]
        return f'"{digest}"'

    def _public_state_seq_for_key(self, key: tuple[object, ...]) -> int:
        if key != self._last_public_state_seq_key:
            self._public_state_seq += 1
            self._last_public_state_seq_key = key
        return self._public_state_seq

    def _build_public_state_from_snapshot(
        self,
        snapshot: StateSnapshot,
        *,
        updated_at: str | None = None,
        digital_voice_status: VoiceDemodStatus | None = None,
    ) -> dict[str, Any]:
        health = self._build_radio_health()
        # One demodulator status read per publication: the delivery key
        # and the body below share it, so the demodulator is never read
        # twice for one payload (MOR-3139).
        voice_status: VoiceDemodStatus | None = digital_voice_status
        if voice_status is None and self._digital_voice_available():
            voice_status = self._audio_broadcaster.digital_voice_status()
        cache_key = self._public_state_delivery_key(
            snapshot,
            health_revision=self._health_revision,
            digital_voice_status=voice_status,
        )
        liveness = connection_liveness_payload(self._radio)
        public_state_seq = self._public_state_seq_for_key(
            cache_key
            + (
                liveness.get("lastFrameAgeMs") if liveness else None,
                liveness.get("staleAfterMs") if liveness else None,
                liveness.get("source") if liveness else None,
            )
        )
        if (
            updated_at is None
            and cache_key == self._cached_public_state_key
            and self._cached_public_state_payload is not None
        ):
            payload = copy_state_tree(self._cached_public_state_payload)
            # MOR-3845: the liveness frame age is wall-clock dependent — a
            # cache hit must still serve the age at response time, not the
            # value frozen when the payload was built.
            payload["connection"]["liveness"] = liveness
            payload["publicStateSeq"] = public_state_seq
            return payload
        profile = self._get_profile_unless_provider_owned()
        # A profile with no ``[state_acquisition]`` block (``rigs/tx500.toml``)
        # passes neither, and every unobserved entry stays ``missing``. A
        # provider-owned backend (external rigctld, MOR-2901) has no profile
        # at all: same effect — only what the backend itself reported is
        # served, and the receiver topology comes from its own ``dual_rx``
        # admission (the ``_serve_info`` ``maxReceivers`` formula).
        acquisition = profile.state_acquisition if profile is not None else None
        receiver_count = (
            profile.receiver_count
            if profile is not None
            else (2 if "dual_rx" in self._projected_runtime_capabilities() else 1)
        )
        availability: Mapping[FieldPath, bool | None] | None = None
        declared: Collection[FieldPath] | None = None
        mode_blocked_fields: dict[FieldPath, str | None] = {}
        unavailable_reasons: dict[FieldPath, UnavailableReason] = {}
        if acquisition is not None:
            availability, declared = snapshot_field_status_inputs(
                acquisition,
                snapshot,
                mode_blocked_fields=mode_blocked_fields,
                unavailable_reasons=unavailable_reasons,
            )
        payload = _build_public_state_payload_from_snapshot_impl(
            snapshot,
            radio=self._radio,
            receiver_count=receiver_count,
            availability=availability,
            declared=declared,
            read_refusals=self._declared_read_refusals(),
            mode_blocked_fields=mode_blocked_fields,
            unavailable_reasons=unavailable_reasons,
            updated_at=updated_at,
            scope_clients=len(self._scope_handlers),
            control_clients=len(self._control_event_queues),
            audio_clients=len(self._audio_broadcaster._clients),
            radio_health=health,
            health_revision=self._health_revision,
            monitor_mute=self.monitor_mute.public(receiver_count),
        )
        payload["publicStateSeq"] = public_state_seq
        tap = self._audio_scope_tap
        if tap is not None and tap.uses_default_width(snapshot):
            width_status = payload["fieldStatus"]["main.filterWidth"]
            width_status["quality"] = [*width_status.get("quality", ()), "default"]
        payload["connection"]["liveness"] = liveness
        payload["stateContractVersion"] = 1
        payload["providerGeneration"] = snapshot.provider_generation
        # Live SDR status (MOR-3201); the delivery key carries it (cache hit = no-op).
        payload["sdr"] = self._sdr_status_payload()
        # MOR-4279: the connection identity/session and audioReceive fact
        # records — the same records ``GET /api/v1/info`` serves, from the
        # same producers — ride in the state payload so control clients get
        # them in the connect baseline and in change-driven deltas. The
        # delivery key carries them, so a cache hit implies they are
        # unchanged inside the cached payload.
        payload["connection"]["identity"] = self._connection_identity_payload()
        payload["connection"]["session"] = self._connection_session_payload()
        payload["audioReceive"] = self._audio_broadcaster.rx_start_status()
        if self._digital_voice_available():
            payload["digitalVoice"] = self._digital_voice_payload(voice_status)
        if updated_at is None:
            self._cached_public_state_key = cache_key
            self._cached_public_state_payload = copy_state_tree(payload)
        return payload

    def build_state_update_envelope(
        self, *, force_full: bool = False
    ) -> StateUpdateFrame:
        """Return a WS state-update envelope from the canonical StateStore view.

        A delta comes in the top-level rendering a default client receives.
        """
        snapshot, body = self._build_public_state_for_delivery()
        if self.command_state_store.provider_generation != snapshot.provider_generation:
            raise RuntimeError("provider generation changed before state encoding")
        return top_level_delta(
            self._encode_state_update(snapshot, body, force_full=force_full), body
        )

    def _build_public_state_for_delivery(
        self,
        *,
        updated_at: str | None = None,
        digital_voice_status: VoiceDemodStatus | None = None,
    ) -> tuple[StateSnapshot, dict[str, Any]]:
        """Build a public body only from a still-current Store generation."""
        for _attempt in range(_DELIVERY_EPOCH_ATTEMPTS):
            snapshot = self._snapshot_for_delivery()
            body = self._build_public_state_from_snapshot(
                snapshot,
                updated_at=updated_at,
                digital_voice_status=digital_voice_status,
            )
            if (
                self.command_state_store.provider_generation
                == snapshot.provider_generation
            ):
                return snapshot, body
        raise RuntimeError("provider generation changed during public-state build")

    def _encode_state_update(
        self,
        snapshot: StateSnapshot,
        body: dict[str, Any],
        *,
        force_full: bool = False,
    ) -> StateUpdateFrame:
        """Encode one Store snapshot with its non-optional wire epoch."""
        generation_changed = (
            self._last_delta_encoder_generation != snapshot.provider_generation
        )
        result = self._delta_encoder.encode(
            body,
            force_full=force_full or generation_changed,
            state_revision=snapshot.state_revision,
            freshness_revision=snapshot.freshness_revision,
            observation_seq=snapshot.observation_seq,
        )
        self._last_delta_encoder_generation = snapshot.provider_generation
        result["stateContractVersion"] = 1
        result["providerGeneration"] = snapshot.provider_generation
        return result

    def _snapshot_for_delivery(self) -> StateSnapshot:
        """Synchronously ensure Web lifecycle facts before a public snapshot."""
        for _attempt in range(_DELIVERY_EPOCH_ATTEMPTS):
            snapshot = self.command_state_store.snapshot()
            generation = snapshot.provider_generation
            radio = self._radio
            raw_connected = (
                getattr(radio, "connected", False) if radio is not None else False
            )
            connected = raw_connected if isinstance(raw_connected, bool) else False
            raw_control_connected = (
                getattr(radio, "control_connected", False)
                if radio is not None
                else False
            )
            control_connected = (
                raw_control_connected
                if isinstance(raw_control_connected, bool)
                else False
            )
            conn_state = (
                getattr(radio, "conn_state", None) if radio is not None else None
            )
            raw_status = getattr(conn_state, "value", None)
            status = (
                raw_status
                if isinstance(raw_status, str)
                else "connected"
                if connected
                else "disconnected"
            )
            health = self._build_radio_health()
            source = SourceMetadata(
                source="local_reconcile",
                provider="web_lifecycle",
                transport="web",
            )
            values = (
                (FieldPath.parse("connection.connection.connected"), connected),
                (
                    FieldPath.parse("connection.connection.radio_ready"),
                    radio_ready(radio) and not self._managed_tx_publication_pending(),
                ),
                (
                    FieldPath.parse("connection.connection.control_connected"),
                    control_connected,
                ),
                (FieldPath.parse("connection.connection.status"), status),
                (
                    FieldPath.parse("health.health.server_reachable"),
                    health["serverReachable"],
                ),
                (FieldPath.parse("health.health.radio_link"), health["radioLink"]),
                (FieldPath.parse("health.health.readiness"), health["readiness"]),
                (
                    FieldPath.parse("health.health.likely_cause"),
                    health["likelyCause"],
                ),
                (FieldPath.parse("health.health.last_error"), health["lastError"]),
            )
            existing = {field.path: field for field in snapshot.fields}
            complete = all(
                (field := existing.get(path)) is not None
                and field.value == value
                and field.provider_generation == generation
                and field.source == source
                and field.quality == ("confirmed",)
                for path, value in values
            )
            if not complete:
                timestamp = time.monotonic()
                for path, value in values:
                    self.command_state_store.apply(
                        Observation(
                            path=path,
                            value=value,
                            source=source,
                            timestamp_monotonic=timestamp,
                            provider_generation=generation,
                        )
                    )
            result = self.command_state_store.snapshot()
            result_fields = {field.path: field for field in result.fields}
            if result.provider_generation == generation and all(
                (field := result_fields.get(path)) is not None
                and field.value == value
                and field.provider_generation == generation
                and field.source == source
                and field.quality == ("confirmed",)
                for path, value in values
            ):
                return result
        raise RuntimeError("provider generation changed during lifecycle ensure")

    def sync_state_store_from_radio_state(
        self,
        state: RadioState,
        *,
        changed_legacy_keys: set[str] | None = None,
    ) -> None:
        """Feed compatibility poller snapshots into the canonical StateStore."""
        timestamp = time.monotonic()
        baseline = RadioState()
        state_dict = state.to_dict()
        baseline_dict = baseline.to_dict()
        observed_values = {
            field.path: field.value
            for field in self.command_state_store.snapshot().fields
        }
        provider = getattr(self._radio, "backend_id", None)
        source = SourceMetadata(
            source="state_poller",
            provider=provider if isinstance(provider, str) else "web_state_poller",
            transport="backend",
            native_id="state_poller",
        )
        observations: list[Observation] = []

        def append_if_changed(
            *,
            path: FieldPath,
            value: Any,
            default: Any,
            legacy_key: str,
            max_age: float | None = None,
        ) -> None:
            if (
                changed_legacy_keys is not None
                and legacy_key not in changed_legacy_keys
            ):
                return
            if value == default and path not in observed_values:
                return
            if path in observed_values and observed_values[path] == value:
                return
            observations.append(
                Observation(
                    path=path,
                    value=value,
                    source=source,
                    timestamp_monotonic=timestamp,
                    max_age=max_age,
                )
            )

        def append_receiver_snapshot(
            receiver_id: str,
            receiver_key: str,
            receiver: Any,
            default_receiver: Any,
        ) -> None:
            for attr, name in _LEGACY_RECEIVER_FREQ_MODE_FIELDS:
                append_if_changed(
                    path=FieldPath.active(receiver_id, "freq_mode", name),
                    value=getattr(receiver, attr),
                    default=getattr(default_receiver, attr),
                    legacy_key=f"{receiver_key}.{attr}",
                )
            if receiver.active_slot is None:
                for attr, name in _LEGACY_VFO_SLOT_FIELDS:
                    append_if_changed(
                        path=FieldPath.unselected(receiver_id, "freq_mode", name),
                        value=getattr(receiver.unselected_vfo, attr),
                        default=getattr(default_receiver.unselected_vfo, attr),
                        legacy_key=f"{receiver_key}.unselected_vfo.{attr}",
                    )
            else:
                for slot_name, slot, default_slot in (
                    ("A", receiver.vfo_a, default_receiver.vfo_a),
                    ("B", receiver.vfo_b, default_receiver.vfo_b),
                ):
                    slot_key = f"{receiver_key}.vfo_{slot_name.lower()}"
                    for attr, name in _LEGACY_VFO_SLOT_FIELDS:
                        append_if_changed(
                            path=FieldPath.vfo_slot(
                                receiver_id,
                                slot_name,
                                "freq_mode",
                                name,
                            ),
                            value=getattr(slot, attr),
                            default=getattr(default_slot, attr),
                            legacy_key=f"{slot_key}.{attr}",
                        )
                append_if_changed(
                    path=FieldPath.active_slot(receiver_id),
                    value=receiver.active_slot,
                    default=default_receiver.active_slot,
                    legacy_key=f"{receiver_key}.active_slot",
                )
            for attr, name, max_age in _LEGACY_RECEIVER_METER_FIELDS:
                append_if_changed(
                    path=FieldPath.receiver(receiver_id, "meters", name),
                    value=getattr(receiver, attr),
                    default=getattr(default_receiver, attr),
                    legacy_key=f"{receiver_key}.{attr}",
                    max_age=max_age,
                )
            for attr, name in _LEGACY_RECEIVER_CONTROL_FIELDS:
                append_if_changed(
                    path=FieldPath.receiver(receiver_id, "operator_controls", name),
                    value=getattr(receiver, attr),
                    default=getattr(default_receiver, attr),
                    legacy_key=f"{receiver_key}.{attr}",
                )
            for attr, name in _LEGACY_RECEIVER_TOGGLE_FIELDS:
                append_if_changed(
                    path=FieldPath.receiver(receiver_id, "operator_toggles", name),
                    value=getattr(receiver, attr),
                    default=getattr(default_receiver, attr),
                    legacy_key=f"{receiver_key}.{attr}",
                )
            for attr, name in _LEGACY_RECEIVER_SLOW_STATE_FIELDS:
                append_if_changed(
                    path=FieldPath.receiver(receiver_id, "slow_state", name),
                    value=getattr(receiver, attr),
                    default=getattr(default_receiver, attr),
                    legacy_key=f"{receiver_key}.{attr}",
                )

        append_receiver_snapshot("0", "main", state.main, baseline.main)
        for attr, name in _LEGACY_GLOBAL_TX_FIELDS:
            append_if_changed(
                path=FieldPath.global_("tx_state", name),
                value=getattr(state, attr),
                default=getattr(baseline, attr),
                legacy_key=attr,
            )
        for attr, name in _LEGACY_GLOBAL_CONTROL_FIELDS:
            append_if_changed(
                path=FieldPath.global_("operator_controls", name),
                value=getattr(state, attr),
                default=getattr(baseline, attr),
                legacy_key=attr,
            )
        for attr, name, max_age in _LEGACY_GLOBAL_METER_FIELDS:
            append_if_changed(
                path=FieldPath.global_("meters", name),
                value=getattr(state, attr),
                default=getattr(baseline, attr),
                legacy_key=attr,
                max_age=max_age,
            )
        for attr, name in _LEGACY_GLOBAL_SLOW_STATE_FIELDS:
            append_if_changed(
                path=FieldPath.global_("slow_state", name),
                value=state_dict[attr],
                default=baseline_dict[attr],
                legacy_key=attr,
            )
        # A provider-owned backend (external rigctld, MOR-2901) resolves to
        # no profile: treat it as the single receiver its ``dual_rx``-less
        # capabilities describe rather than raising.
        profile = self._get_profile_unless_provider_owned()
        if profile is not None and profile.receiver_count > 1:
            append_receiver_snapshot("1", "sub", state.sub, baseline.sub)
        for observation in observations:
            self.command_state_store.apply(observation)

    def _on_state_freshness_delta(self, _delta: object) -> None:
        """React to StateStore freshness changes produced by the shared service."""
        self._broadcast_state_update()

    def _on_provider_generation(self, _generation: int) -> None:
        """Fail active Web work at the canonical provider invalidation edge."""
        controller = getattr(self, "_controller", None)
        # MOR-6111: a retry ending a generation the radio never answered ends
        # nothing a client could have relied on; everything below still runs.
        # Outside a notification the property is True, so a direct call
        # revokes as before.
        had_facts = self.command_state_store.ended_generation_had_radio_facts
        if isinstance(controller, ControllerAuthority) and had_facts:
            controller.revoke()
        broadcaster = getattr(self, "_audio_broadcaster", None)
        if isinstance(broadcaster, AudioBroadcaster):
            broadcaster.invalidate_rx_start_status()
        self.command_service.terminate_active_commands(
            "provider generation invalidated",
            source="websocket",
            details={"outcome": COMMAND_OUTCOME_INVALIDATED},
        )
        # The advance cleared every entry, this structural fact included.
        self._publish_single_receiver_topology()
        # ... and the scope-visibility verdict too: forget it was published,
        # so the monitor's next verdict (even an unchanged one) republishes
        # instead of being deduplicated against a cleared store (MOR-4014).
        self._scope_hidden_published = None
        self._scope_hidden_cause_published = None
        self._scope_flag_readback = None

    def _build_radio_health(self) -> dict[str, Any]:
        """Build radio health and advance the health revision on transitions."""
        now = time.monotonic()
        observed = store_has_radio_observation(self.command_state_store)
        busy, _retry = self._startup_busy_hold()
        operator = self._operator_disconnect_active()
        health = _classify_radio_health_impl(
            self._radio,
            server_reachable=True,
            now_monotonic=now,
            served_with_silent_link=self._served_with_silent_link and not observed,
            served_without_port=self._served_without_port and not observed,
            operator_disconnected=operator and not busy,
        )
        if busy:
            # MOR-3450: the radio is present and busy-rejecting, retrying in
            # the background — not missing and not on a dead network. The
            # held session is a bounded wait, so the verdict is the
            # ``recovering`` readiness literal, never ``stalled``.
            health["likelyCause"] = "radio_session_busy"
            health["readiness"] = "recovering"
        elif health["readiness"] == "ready" and self._managed_tx_publication_pending():
            health["readiness"] = "recovering"
        signature = (
            health.get("serverReachable"),
            health.get("radioLink"),
            health.get("readiness"),
            health.get("likelyCause"),
            health.get("lastError"),
            health.get("osError"),
        )
        if self._health_signature != signature:
            self._health_signature = signature
            self._health_revision += 1
            self._health_since_monotonic = now
        # MOR-5664: a newly recorded reopen reaches stream consumers on the
        # revision alone. It is not a classified health fact, so the age of
        # the current verdict (``sinceMs``) keeps running across retries
        # that changed nothing else.
        attempts = self._reconnect_attempt_rows()
        if attempts:
            health["reconnectAttempts"] = attempts
            newest = attempts[-1]["attempt"]
            if newest != self._health_attempt_seen:
                self._health_attempt_seen = newest
                self._health_revision += 1
        if self._scope_flag_readback is not None:
            scope_on, output_on = self._scope_flag_readback
            health["scopeFlagReadback"] = {"scopeOn": scope_on, "outputOn": output_on}
        health["sinceMs"] = int(max(0.0, now - self._health_since_monotonic) * 1000)
        return health

    def _reconnect_attempt_rows(self) -> list[ReconnectAttemptRow]:
        """The radio's serial reopen records as their typed wire rows."""
        radio = self._radio
        if radio is None or not isinstance(radio, ReconnectAttemptsCapable):
            return []
        return [record.wire_row() for record in radio.reconnect_attempts()]

    def _on_reconnect_attempt(self, _attempt: ReconnectAttempt) -> None:
        """A reopen was recorded: the state that carries it goes out now.

        Both serial links keep the record inside the open, before their
        handler writes what the open returned (``serial_open_error``,
        ``serial_open_os_error``). Pushed from here, the first frame of a
        failed open carried the attempt next to the health facts of the
        previous one. The push is therefore made on the loop's next turn,
        after that write; records kept in one synchronous section share it.
        """
        if self._reconnect_attempt_push_pending:
            return
        self._reconnect_attempt_push_pending = True
        asyncio.get_running_loop().call_soon(self._push_reconnect_attempts)

    def _push_reconnect_attempts(self) -> None:
        self._reconnect_attempt_push_pending = False
        self._broadcast_state_update()

    def broadcast_notification(
        self,
        level: str,
        message: str,
        category: str = "system",
        *,
        code: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> None:
        """Broadcast a notification to all connected WebSocket clients.

        Args:
            level: Severity level — "info", "warning", "error", or "success".
            message: Legacy human-readable notification text. Kept as a stable
                English fallback for out-of-tree consumers that have not yet
                migrated to ``code``-based resolution. The in-repo Svelte
                frontend ignores this when ``code`` is set, and resolves the
                localized string from ``core.toast.<code>`` via
                ``messageFromReasonCode`` (RP-ML-005). New callers should pass
                ``code`` plus an English-stable ``message`` for log/wire
                correlation.
            category: Logical category — "connection", "dx_cluster", "bridge",
                "system".
            code: Optional stable reason code (lowerCamelCase ASCII) the
                frontend resolves into a localized message. When omitted, the
                ``message`` field is the only display source (legacy path).
            params: Optional named-placeholder substitutions for the localized
                message. Values must already be canonical English (frequencies,
                radio names, protocol values); the i18n layer never reformats
                interpolated values (strategy glossary §4.3).

        Wire schema (additive, backward compatible):
            ``{type: "notification", level, message, category[, code, params]}``

        Existing clients that only read ``message`` continue to work unchanged.
        """
        notification = _notification_payload(
            level, message, category, code=code, params=params
        )
        for q in list(self._control_event_queues):
            try:
                q.put_nowait(notification)
            except asyncio.QueueFull:
                logger.debug(
                    "broadcast_notification: queue full, dropping notification"
                )

    def send_notification_to_session(
        self,
        session_id: str,
        level: str,
        message: str,
        category: str = "system",
        *,
        code: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> bool:
        """Send a notification to exactly one session's WS connection.

        Same wire schema as :meth:`broadcast_notification`, but delivered
        only to the session that registered under *session_id* (see
        :meth:`register_control_event_queue`). Used for feedback that
        belongs to whoever acted, not to every connected client — e.g. a
        post-ack command-failure notification (MOR-1445), matching the
        MOR-1422 refusal-toast doctrine. Returns ``False`` (no-op) if the
        session is not currently registered (already disconnected) or its
        queue is full.
        """
        q = self._session_queues.get(session_id)
        if q is None:
            return False
        notification = _notification_payload(
            level, message, category, code=code, params=params
        )
        try:
            q.put_nowait(notification)
        except asyncio.QueueFull:
            logger.debug(
                "send_notification_to_session: queue full, dropping notification "
                "(session=%s)",
                session_id,
            )
            return False
        return True

    def _on_command_lifecycle_event(self, event: CommandLifecycleEvent) -> None:
        """Surface a post-ack command execution failure to its issuing
        session only (MOR-1445) — never a broadcast.

        A synchronous enqueue-time rejection (e.g. an unsupported command)
        fails before ever reaching "acknowledged" and is already returned to
        the requesting client as a WS response, and refused-before-enqueue
        commands already toast client-side (MOR-1422) — neither needs
        anything sent here. The gap this closes is the queued command that
        WAS acknowledged and only failed later, once RadioPoller actually
        executed it against the radio (fail_command()/"failed"/"timed_out"),
        which previously reached no one.

        Unified with the MOR-1422 refusal-toast doctrine: error feedback
        belongs to whoever acted. Other connected clients saw no state
        change from this command and would get pure noise from a broadcast,
        so this targets exactly the session recorded on the intent
        (threaded through as "session_id" in lifecycle event details by
        command_intent_from_request / fail_command) via
        send_notification_to_session — never broadcast_notification.

        Stateless by design: "was this command ever acknowledged" is derived
        from CommandService's own recorded history on demand, not tracked in
        a WebServer-owned dict. A command whose target has no FieldPath (e.g.
        "set_tuner") never reaches a "reconciled" state, and a scoped
        overlay can expire silently with no lifecycle event at all — either
        would leak a hand-maintained "currently acknowledged" set forever.
        Recomputing from history has no such failure mode: nothing to leak.
        """
        self._liveness_unthrottled_until = time.monotonic() + COMMAND_FOLLOWUP_WINDOW_S
        if not self._send_lifecycle(event, check=True):
            return
        if event.state not in ("failed", "timed_out"):
            self._send_lifecycle(event)
            return
        was_acknowledged = any(
            e.command_id == event.command_id and e.state == "acknowledged"
            for e in self.command_service.lifecycle_events()
        )
        if not was_acknowledged:
            return
        session_id = event.details.get("session_id") if event.details else None
        if not isinstance(session_id, str):
            # No identifiable issuing session (e.g. a non-websocket source) —
            # the issuer-only doctrine means there is no one left to notify.
            return
        reason = event.message or "unknown error"
        # MOR-2847: classify by the structured fencing outcome the failure
        # was recorded with (command_service.py: COMMAND_OUTCOME_INVALIDATED),
        # never by matching the free-text reason. Every other post-ack
        # failure keeps the generic commandExecutionFailed code.
        outcome = event.details.get("outcome") if event.details else None
        code = (
            "commandLinkLost"
            if outcome == COMMAND_OUTCOME_INVALIDATED
            else "commandExecutionFailed"
        )
        params = {"reason": reason}
        refusal = FrequencyRefusal.from_details(event.details)
        if refusal is not None:
            # MOR-6250: no ``reason`` here -- the toast would append its
            # English text to the translated line.
            code = "frequencyRefused"
            params = {
                "requested": f"{refusal.requested_hz / 1e6:.6f}",
                "kept": f"{refusal.kept_hz / 1e6:.6f}",
            }
        self.send_notification_to_session(
            session_id,
            "error",
            f"Command failed: {reason}",
            "command",
            code=code,
            params=params,
        )
        self._send_lifecycle(event)

    def _send_lifecycle(
        self, event: CommandLifecycleEvent, check: bool = False
    ) -> bool:
        """Validate and optionally deliver additive issuer-only lifecycle truth."""
        details = event.details
        timestamp = event.timestamp_monotonic
        if (
            event.state
            not in ("queued", "superseded", "timed_out", "failed", "reconciled")
            or event.source != "websocket"
            or not isinstance(event.command_id, str)
            or not event.command_id.strip()
            or isinstance(timestamp, bool)
            or not isinstance(timestamp, (int, float))
            or not math.isfinite(timestamp)
            or (event.target is not None and not isinstance(event.target, FieldPath))
            or (event.message is not None and not isinstance(event.message, str))
            or not isinstance(details, dict)
        ):
            return False
        session_id = details.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            return False
        public_details: dict[str, Any] = {}
        if event.state == "queued":
            expires_at = details.get("expiresAt")
            if (
                set(details) != {"session_id", "heldBy", "reason", "expiresAt"}
                or details.get("heldBy") != "tx_interlock"
                or details.get("reason") != "tx_active"
                or isinstance(expires_at, bool)
                or not isinstance(expires_at, (int, float))
                or not math.isfinite(expires_at)
            ):
                return False
            public_details = {
                "heldBy": "tx_interlock",
                "reason": "tx_active",
                "expiresAt": expires_at,
            }
        elif event.state == "reconciled":
            revision = details.get("revision")
            observation_seq = details.get("observationSeq")
            if (
                set(details) != {"session_id", "revision", "observationSeq"}
                or type(revision) is not int
                or revision < 0
                or type(observation_seq) is not int
                or observation_seq < 0
                or event.target is None
                or event.message != "confirmed by matching observation"
                or not any(
                    prior is event for prior in self.command_service.lifecycle_events()
                )
            ):
                return False
            public_details = {
                "revision": revision,
                "observationSeq": observation_seq,
            }
        elif event.state == "failed" and set(details) == {
            "session_id",
            "blockedBy",
            "reason",
        }:
            # MOR-1879: a TX-interlock refusal reaches its issuer machine-
            # readably; the reason codes map onto the existing i18n keys
            # (core.rxTx.blocked.rfStateUnknown / radioTransmitting).
            # Rebuilt from literals, never passed through: the membership test
            # is ``__eq__``-based, so an object merely EQUAL to a known code
            # would otherwise ride onto the wire — the same doctrine as the
            # ``type(x) is int`` checks in the sibling branches above.
            reason = details.get("reason")
            if details.get("blockedBy") != "tx_interlock" or type(reason) is not str:
                return False
            if reason == "rf_state_unknown":
                public_details = {
                    "blockedBy": "tx_interlock",
                    "reason": "rf_state_unknown",
                }
            elif reason == "radio_transmitting":
                public_details = {
                    "blockedBy": "tx_interlock",
                    "reason": "radio_transmitting",
                }
            elif reason == RECEIVE_ONLY_REASON_CODE:
                public_details = {
                    "blockedBy": "tx_interlock",
                    "reason": RECEIVE_ONLY_REASON_CODE,
                }
            else:
                return False
        elif event.state == "failed" and set(details) == {"session_id", "reason"}:
            # MOR-3591: a queued command refused because its receiver is not
            # the selected one. Rebuilt from the literal, never passed through.
            if details.get("reason") != "receiver_not_selected":
                return False
            public_details = {"reason": "receiver_not_selected"}
        elif event.state == "failed" and set(details) == {
            "session_id",
            "outcome",
        }:
            # MOR-2847: a fencing invalidation recorded by command_service
            # (COMMAND_OUTCOME_INVALIDATED). Rebuilt from the literal, never
            # passed through — same doctrine as the interlock branch above.
            if details.get("outcome") != COMMAND_OUTCOME_INVALIDATED:
                return False
            public_details = {"outcome": COMMAND_OUTCOME_INVALIDATED}
        elif event.state == "failed" and set(details) == {
            "session_id",
            "outcome",
            "requestedHz",
            "keptHz",
        }:
            # MOR-6250: the frequencies ride on the notification; the
            # lifecycle frame only names the outcome.
            if FrequencyRefusal.from_details(details) is None:
                return False
            public_details = {"outcome": FrequencyRefusal.OUTCOME}
        elif set(details) != {"session_id"}:
            return False
        acknowledged = any(
            prior.command_id == event.command_id
            and prior.source == event.source
            and prior.state == "acknowledged"
            and (prior.details or {}).get("session_id") == session_id
            for prior in self.command_service.lifecycle_events()
        )
        if not acknowledged:
            return False
        if check:
            return True
        q = self._session_queues.get(session_id)
        if q is None:
            logger.debug("command lifecycle issuer is disconnected: %s", session_id)
            return False
        payload = {"type": "command_lifecycle", **event.to_dict()}
        payload["details"] = public_details
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            logger.debug("command lifecycle issuer queue is full: %s", session_id)
            return False
        return True

    def _broadcast_dx_spot(self, spot: Any) -> None:
        """Add DX spot to buffer and push dx_spot message to all control clients."""
        self._spot_buffer.add(spot)
        msg = {
            "type": "dx_spot",
            "spot": {
                "spotter": spot.spotter,
                "freq": spot.freq,
                "call": spot.call,
                "comment": spot.comment,
                "time_utc": spot.time_utc,
                "timestamp": spot.timestamp,
            },
        }
        for q in list(self._control_event_queues):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                pass

    # ------------------------------------------------------------------
    # Meter handler registration (no poller — RadioPoller broadcasts)
    # ------------------------------------------------------------------

    def _on_radio_state_change(self, name: str, data: dict[str, Any]) -> None:
        """Callback from CI-V RX stream (_update_state_cache_from_frame).

        This is the PRIMARY update path.  Called whenever the radio sends
        a CI-V frame (solicited response or unsolicited change).
        """
        if (
            name == "connection_state"
            and not data.get("connected")
            and isinstance(self._radio_poller, RadioPoller)
        ):
            self._radio_poller.reset_vfo_session()
        elif name == "state_store_changed" and isinstance(
            self._radio_poller, RadioPoller
        ):
            self._radio_poller.refresh_relative_tx_target(data.get("paths", []))
        self.broadcast_event(name, data)
        self._broadcast_state_update()
        if name == "connection_state":
            if data.get("connected"):
                self.broadcast_notification(
                    "success",
                    "Radio connected",
                    "connection",
                    code="radioConnected",
                )
            else:
                self.broadcast_notification(
                    "warning",
                    "Radio disconnected",
                    "connection",
                    code="radioDisconnected",
                )

    async def _service_managed_tx_release(self) -> None:
        """Service a pending managed durable OFF; must precede recovered work.

        ``soft_reconnect`` advances the CI-V generation, which poisons the bound
        managed TX port, so a release armed before the drop is re-armed against
        a fresh causal boundary only once the provider is rebound.  Awaiting the
        rebind here is what puts the OFF in front of ordinary recovered work:
        the re-arm services the re-armed release before it returns, so the write
        has reached the radio by the time the refetch, the poller readiness
        signal and the scope re-enable start.

        The rebind goes through the radio's own ``rearm_managed_tx`` rather than
        ``replace_provider`` on the supervisor (MOR-1016).  Both would rebind,
        but only the radio's knows whether the provider is *already* bound to
        the port the reconnect just repaired — and a second ``replace_provider``
        over a live binding retires that port, advancing the CI-V generation and
        disconnecting the transport.  ``soft_reconnect`` re-arms on its own way
        past, so this pass is very often the second caller.

        Unmanaged radios publish no supervisor and keep today's behaviour
        exactly — Yaesu, the rigctld client and the serial backends assemble no
        managed runtime.
        """
        # Resolving the supervisor is backend code, not an attribute lookup.
        # ``getattr_static`` settles absence without running the accessor, so
        # the one explicit read below is the only thing here that can fail, and
        # it fails outward.  ``getattr(..., None)`` could not tell "publishes no
        # supervisor" from an ``AttributeError`` raised *inside* the property —
        # a typo on a nested attribute will do — and answered "unmanaged",
        # leaving a keyed rig's armed OFF unattempted (MOR-1193, MOR-1196).
        radio: Any = self._radio
        if getattr_static(radio, "managed_tx", None) is None:
            return  # no such member, or a backend that publishes none
        supervisor = radio.managed_tx
        if supervisor is None:
            return
        rebind = getattr(radio, "rearm_managed_tx", None)
        if rebind is None:
            # A backend that publishes a supervisor but re-arms it somewhere
            # this hook cannot reach — ``ManagedTxSupervisor`` declares
            # ``request_on``/``release_owner`` only, so a facade satisfying
            # exactly that protocol over a radio without the re-arm lands here.
            # Returning through the unmanaged branch would leave a keyed rig
            # keyed with nothing logged; "unmanaged" is a positive
            # determination, never a fallback from a failure to look.
            logger.warning(
                "reconnect: managed TX radio %s over supervisor %s exposes no "
                "rearm_managed_tx; an armed durable OFF cannot be re-armed and "
                "the rig may stay keyed",
                type(radio).__name__,
                type(supervisor).__name__,
            )
            return
        # The rebind runs as its own task and is awaited through a shield
        # because it is not cancellable: ``ManagedRadioRuntime._await_retirement``
        # re-awaits a shielded retirement in a loop that absorbs cancellation,
        # so a plain ``wait_for`` would itself hang where the bound is needed.
        # Timing out therefore abandons the wait, not the rebind, which is what
        # lets the refetch and the readiness signal below it proceed.
        # Serialised, because two overlapping reconnects otherwise let the
        # second advance the provider generation while the first is still
        # servicing its transition: the first pass's OFF is superseded and its
        # refetch reaches a rig that is still keyed.  The lock is taken here,
        # below the unmanaged guard and around the rebind alone, rather than
        # around the recovery pass — a pass also refetches, unbounded, and a
        # lock held across that would queue every later pass behind a stall
        # the ``finally`` below has not reached yet, leaving the scope gate
        # shut for good.  Here the only await it covers is bounded, and no
        # unmanaged radio ever reaches it.
        async with self._managed_tx_rebind_lock:
            rebind_task: asyncio.Task[Any] | None = None
            try:
                # Starting the rebind is inside the guard because it is backend
                # code: resolving the coroutine and handing it to ``create_task``
                # can each fail, and this helper runs above the ``finally`` that
                # signals readiness, so an escape here shuts the scope gate.
                rebind_task = self._spawn(rebind())
                await asyncio.wait_for(
                    asyncio.shield(rebind_task), _MANAGED_TX_REBIND_TIMEOUT
                )
            except TimeoutError:
                if rebind_task is not None:  # a sync ``OSError`` from ``rebind``
                    rebind_task.add_done_callback(_log_late_managed_tx_rebind)
                logger.warning(
                    "reconnect: managed TX rebind still running after %.1fs; "
                    "continuing recovery with the release still pending",
                    _MANAGED_TX_REBIND_TIMEOUT,
                )
            except Exception:
                # A release that cannot be serviced stays pending in the
                # supervisor and is re-armed by the next reconnect; blocking
                # recovery on it would only keep the link that has to carry
                # the OFF down.
                logger.warning("reconnect: managed TX release failed", exc_info=True)

    def _begin_reconnect_reacquire(self) -> None:
        """Reset epoch facts and reopen the readiness gate for a refetch."""
        # A/B identity and relative samples are connection-epoch facts.  Clear
        # them before any new-epoch read can arrive; the topology-derived MAIN
        # fact is independently valid and is reasserted without touching TX.
        if isinstance(self._radio_poller, RadioPoller):
            self._radio_poller.reset_vfo_session(connection_recovery=True)
            self._radio_poller.retry_connect_selection_after_silence()
        self._publish_single_receiver_topology()
        # Clear poller readiness so scope waits for refetch to complete
        if self._radio_poller is not None:
            self._radio_poller._initial_fetch_done.clear()

    def _on_radio_reconnect(self) -> None:
        """Called after soft_reconnect — reacquire web-epoch facts, re-enable scope."""
        self._begin_reconnect_reacquire()
        self._spawn(self._refetch_and_reenable())

    async def finish_startup_busy_hold(self) -> None:
        """Complete web start-up after a start-up busy hold is granted.

        Runs the late-connect completion: the shared
        ``_refetch_and_reenable`` (VFO-A select, scan seeding and scope
        re-enable — the same body a late ``connect()`` gets through
        ``_on_radio_reconnect``; the initial-state fetch itself is owned
        by the radio layer) plus the poller's one-time start-up fetches,
        which ran against the disconnected radio while the hold was
        pending. Awaited (not spawned) so the caller knows when the
        station is ready.
        """
        self._begin_reconnect_reacquire()
        await self._refetch_and_reenable()
        self._served_with_startup_busy_hold = False
        if isinstance(self._radio_poller, RadioPoller):
            # The poller's one-time fetches from ``RadioPoller._run``
            # already ran at server start, against the disconnected
            # radio; run them once now that the grant landed.
            try:
                await self._radio_poller._fetch_nb_controls()
            except Exception:
                logger.debug(
                    "radio-poller: NB controls late fetch failed", exc_info=True
                )
            try:
                await self._radio_poller._fetch_mod_inputs()
            except Exception:
                logger.debug("radio-poller: MOD-input late fetch failed", exc_info=True)

    async def _refetch_and_reenable(self) -> None:
        """Release TX first, then replay the web-epoch reacquire and signal.

        The initial-state fetch is owned by the radio layer (``_complete_connect``
        for a fresh or late connect, ``_after_reconnect_parts`` for a soft
        recovery), so this replays only the web-epoch facts — VFO-A select,
        scan seeding and scope re-enable — and never fetches. Fetching here
        as well ran the initial fetch twice after a late first CI-V answer
        (MOR-4382 double fetch).
        """
        if self._radio_scope_session is not None:
            await self._radio_scope_session.invalidate(
                connection_epoch=self.command_state_store.provider_generation
            )
        try:
            # Inside the guard, not above it (MOR-1187's shape, MOR-1196):
            # servicing the release resolves the supervisor, which is
            # backend code and free to raise anything.  Above the
            # ``finally`` it escapes with the gate still clear, and since
            # this method is the only thing in ``src/`` that ever re-sets
            # the gate, readiness would remain closed for good.
            # The failure still propagates — the point is that
            # cleanup runs first, not that anything is swallowed.
            await self._service_managed_tx_release()
            try:
                if isinstance(self._radio_poller, RadioPoller):
                    await self._radio_poller.select_vfo_a_on_connect(
                        read_only=self._config.read_only
                    )
            except Exception:
                logger.warning("reconnect: refetch failed", exc_info=True)
        finally:
            # The readiness gate MUST reopen unconditionally for any
            # attached poller-like object (MOR-1187/1196 invariant —
            # ``_refetch_and_reenable`` is the only thing in ``src/``
            # that ever re-sets it; ``test_web_recovery_durable_off``
            # pins this with a non-RadioPoller stub).
            if self._radio_poller is not None:
                self._radio_poller._initial_fetch_done.set()
            if isinstance(self._radio_poller, RadioPoller):
                # MOR-1495 review R2: RadioPoller._run()'s one-time
                # startup section never re-fires after a soft-reconnect,
                # so re-seed scanning/scan_resume_mode here too — otherwise
                # a reconnect after any scan command would leave the web
                # trusting a possibly-stale pre-reconnect value forever.
                # This is a pure local seed and never writes to the radio.
                try:
                    self._radio_poller._seed_scan_facts_at_connect()
                except Exception:
                    logger.warning(
                        "reconnect: scan facts seed failed",
                        exc_info=True,
                    )
        if self._radio_scope_session is not None:
            await self._radio_scope_session.set_ready(True)

    def _scope_tx_known(self) -> bool:
        """Whether a transmit is known from managed intent or observed PTT."""
        try:
            if self.tx_active_hint():
                return True
            return (
                project_observed_ptt(self.command_state_store.snapshot())
                is ObservedPtt.ON
            )
        except Exception:
            logger.debug("scope TX probe: unexpected failure", exc_info=True)
            return False

    _SCOPE_HIDDEN_PATH = FieldPath.parse("health.health.scope_hidden")
    _SCOPE_HIDDEN_CAUSE_PATH = FieldPath.parse("health.health.scope_hidden_cause")

    def _scope_health_source(self) -> SourceMetadata:
        """Source qualifier for the scope-health state facts (MOR-3690)."""
        return SourceMetadata(
            source="local_reconcile",
            provider="scope_health",
            transport="web",
        )

    def _civ_link_flowing(self, now: float) -> bool:
        """Whether the radio answered within one monitor window.

        Reads the Radio contract's public decode-point liveness stamp
        (:attr:`rigplane.core.radio_protocol.Radio.last_valid_frame_monotonic`)
        so this stays radio-agnostic with no per-model branch. A missing or non-numeric
        stamp (a producer that never answered on this connection
        generation) means "cannot tell" and counts as not flowing.
        """
        radio = self._radio
        last = (
            getattr(radio, "last_valid_frame_monotonic", None)
            if radio is not None
            else None
        )
        if not isinstance(last, (int, float)) or isinstance(last, bool):
            return False
        return now - float(last) <= self._scope_health_interval

    def _publish_scope_hidden(
        self,
        hidden: bool,
        *,
        now: float,
        cause: ScopeHiddenCause | None = None,
        diagnostics: ScopeHiddenDiagnostics | None = None,
        flag_readback: tuple[bool, bool] | None = None,
        detail: str = "",
    ) -> None:
        """Publish a change in the typed scope visibility facts.

        MOR-5640: alongside the MOR-4014 bool the CAUSE is a fact of its
        own (``radioHealth.scopeHiddenCause``). A flip to hidden logs the
        flag readbacks, frame age and blank-frame verdict and leaves a breadcrumb.
        """
        cause = cause if hidden else None
        flipped_to_hidden = hidden and self._scope_hidden_published is not True
        readback_changed = flag_readback != self._scope_flag_readback
        if readback_changed:
            self._scope_flag_readback = flag_readback
            self._health_revision += 1
        changed = False
        if self._scope_hidden_published is not hidden:
            self._scope_hidden_published = hidden
            self.command_state_store.apply_current(
                Observation(
                    path=self._SCOPE_HIDDEN_PATH,
                    value=hidden,
                    source=self._scope_health_source(),
                    timestamp_monotonic=now,
                )
            )
            changed = True
        if cause != self._scope_hidden_cause_published:
            self._scope_hidden_cause_published = cause
            self.command_state_store.apply_current(
                Observation(
                    path=self._SCOPE_HIDDEN_CAUSE_PATH,
                    value=cause,
                    source=self._scope_health_source(),
                    timestamp_monotonic=now,
                )
            )
            changed = True
        # Announce the fact to connected clients now: nothing else would, on a
        # radio whose polled values are not changing (MOR-4014).
        if changed or readback_changed:
            self._broadcast_state_update()
        if not changed:
            return
        if hidden and diagnostics is not None:
            elapsed = diagnostics.seconds_since_frame
            evidence = (
                f"0x27 0x10={diagnostics.scope_on} "
                f"0x27 0x11={diagnostics.output_on}"
                f", last frame "
                f"{'never seen' if elapsed is None else f'{elapsed:.1f}s ago'}"
                f", all-zero={diagnostics.last_frames_all_zero}"
            )
            detail = f"{detail}, {evidence}" if detail else evidence
        if not hidden:
            message = "scope frames present"
        elif cause == "scope_paused":
            message = "paused on the radio"
        elif cause == "scope_off":
            message = "off on the radio (0x27 0x10 reads off)"
        elif cause == "output_off":
            message = "waveform output off on the radio (0x27 0x11 reads off)"
        else:
            message = "hidden on the radio (menu), not re-enabling"
        logger.info(
            "scope-health: scope %s%s",
            message,
            f" ({detail})" if detail else "",
        )
        if flipped_to_hidden:
            add_breadcrumb(
                category="scope.health",
                message=f"scope {message}",
                level="info",
                data={
                    "cause": cause,
                    "scope_on_readback": (
                        diagnostics.scope_on if diagnostics is not None else None
                    ),
                    "output_on_readback": (
                        diagnostics.output_on if diagnostics is not None else None
                    ),
                    "seconds_since_frame": (
                        diagnostics.seconds_since_frame
                        if diagnostics is not None
                        else None
                    ),
                    "last_frames_all_zero": (
                        diagnostics.last_frames_all_zero
                        if diagnostics is not None
                        else None
                    ),
                },
            )

    def _scope_clear_check(self) -> None:
        # The radio records the frame in the session before calling feed_frame.
        session = self._radio_scope_session
        if self._scope_hidden_published is not True or session is None:
            return
        try:
            now = asyncio.get_running_loop().time()
            fact = session.health(
                civ_flowing=self._civ_link_flowing(now),
                silence_seconds=self._scope_health_interval,
                link_ready=self._radio_ready(),
                defer_silent_guard=True,
            )
            if fact.hidden is False:
                self._publish_scope_hidden(False, now=now)
        except Exception:
            logger.warning("scope clear check failed", exc_info=True)

    async def _scope_health_monitor(self) -> None:
        """Publish typed session visibility facts."""
        clock = asyncio.get_running_loop().time
        interval = self._scope_health_interval
        tick = min(_SCOPE_HEALTH_TICK, interval)
        pause_silence = min(_SCOPE_PAUSE_SILENCE, interval)
        next_heavy = clock() + interval

        def link_flowing() -> bool:
            return self._radio_ready() and self._civ_link_flowing(clock())

        try:
            while True:
                await asyncio.sleep(min(tick, max(0.0, next_heavy - clock())))
                heavy = clock() >= next_heavy
                if heavy:
                    next_heavy = clock() + interval
                session = self._radio_scope_session
                if session is None or self._radio is None:
                    continue
                try:
                    readback_received = await session.refresh_hidden_flags(
                        link_flowing=link_flowing,
                        silence_seconds=pause_silence,
                        # Bring the first probe forward and keep the retry spacing.
                        backoff_seconds=interval,
                    )
                    if (
                        not heavy
                        and readback_received
                        and session is self._radio_scope_session
                        and link_flowing()
                        and (paused := session.paused_fact(civ_flowing=True))
                        is not None
                    ):
                        now = clock()
                        self._publish_scope_hidden(
                            True,
                            now=now,
                            cause="scope_paused",
                            diagnostics=session.hidden_diagnostics(now=now),
                            flag_readback=paused.flag_readback,
                        )
                except Exception:
                    logger.warning("scope health flag probe failed", exc_info=True)
                if not heavy or session is not self._radio_scope_session:
                    continue
                now = clock()
                fact = session.health(
                    civ_flowing=self._civ_link_flowing(now),
                    silence_seconds=self._scope_health_interval,
                    link_ready=self._radio_ready(),
                    defer_silent_guard=True,
                )
                if fact.cause != "scope_paused" and not session.menu_guard_active():
                    try:
                        await session.reconcile()
                    except Exception:
                        logger.warning(
                            "scope reconciliation remains pending", exc_info=True
                        )
                    now = clock()
                    fact = session.health(
                        civ_flowing=self._civ_link_flowing(now),
                        silence_seconds=self._scope_health_interval,
                        link_ready=self._radio_ready(),
                        after_reconcile=True,
                    )
                if session is not self._radio_scope_session:
                    continue
                if fact.hidden is not None:
                    self._publish_scope_hidden(
                        fact.hidden,
                        now=now,
                        cause=fact.cause,
                        diagnostics=session.hidden_diagnostics(now=now),
                        flag_readback=fact.flag_readback,
                    )
        except asyncio.CancelledError:
            pass

    async def _zombie_reaper(self, interval: float = 30.0) -> None:
        """Periodically reap dead WebSocket connections from scope/audio handlers."""
        try:
            while True:
                await asyncio.sleep(interval)
                dead_ws = self._conn_manager.reap_dead()
                for ws in dead_ws:
                    # MOR-1429: reap_dead() above only drops this server's
                    # per-IP bookkeeping. The connection's owning task (a
                    # control/scope/audio(-scope) handler, tracked in
                    # _client_tasks) stays blocked in recv() forever on a
                    # half-open peer unless the transport itself is closed.
                    # ws.close() now does real teardown (MOR-1429), so the
                    # blocked reader unblocks, the handler's own
                    # finally/teardown path runs normally, and the owning
                    # task then completes and self-discards from
                    # _client_tasks via the existing done_callback
                    # (see _accept_client).
                    #
                    # ws.close() awaits a drain() that can wedge for as
                    # long as TCP RTO (~15 min) against a peer that has
                    # stopped reading with a saturated write buffer — that
                    # would stall this whole reaper loop, per-connection,
                    # serially (review on PR #2378). Bound it and fall
                    # back to a hard abort() (never blocks) so one stuck
                    # peer can never wedge the reaper.
                    try:
                        async with asyncio.timeout(1.0):
                            await ws.close(1001, "reaped: stale connection")
                    except Exception:
                        ws.abort()
                        logger.warning("zombie-reaper: forced abort on stale ws")

                # Reap dead scope handlers
                dead_scope = [
                    h for h in list(self._scope_handlers) if not h._ws.is_alive()
                ]
                before = len(self._scope_handlers)
                for h in dead_scope:
                    self.unregister_scope_handler(h)
                after = len(self._scope_handlers)
                if dead_scope:
                    logger.info(
                        "zombie-reaper: reaped %d scope handlers (%d→%d active)",
                        len(dead_scope),
                        before,
                        after,
                    )

                # Reap dead audio clients
                reaped_audio = await self._audio_broadcaster.reap_dead_clients()
                if reaped_audio:
                    logger.info(
                        "zombie-reaper: reaped %d dead audio clients", reaped_audio
                    )

                if dead_ws or dead_scope or reaped_audio:
                    logger.info(
                        "zombie-reaper: found %d dead ws, %d dead scope, %d dead audio",
                        len(dead_ws),
                        len(dead_scope),
                        reaped_audio,
                    )
                else:
                    logger.debug("zombie-reaper: no dead connections found")
        except asyncio.CancelledError:
            pass

    def _on_poller_state_event(self, name: str, data: dict[str, Any]) -> None:
        """Callback from RadioPoller — forward event and push fresh state."""
        if name == "mode_changed":
            receiver = data.get("receiver", 0)
            mode = data.get("mode")
            if isinstance(receiver, int) and isinstance(mode, str):
                self._reconcile_digital_voice(receiver, mode)
        self.broadcast_event(name, data)
        self._broadcast_state_update()

    def _attach_audio_session_listener(self) -> None:
        """Forward AudioSession liveness events to control WS clients
        (MOR-581) via the radio-owned singleton ``radio.audio_session``
        (MOR-579). Local-only — the existing WS surface, no telemetry."""
        radio = self._radio
        session = getattr(radio, "audio_session", None) if radio is not None else None
        if not isinstance(session, AudioSession):
            return
        if self._watched_audio_session is session:
            return
        self._detach_audio_session_listener()
        session.add_listener(self._on_audio_session_event)
        self._watched_audio_session = session

    def _detach_audio_session_listener(self) -> None:
        if self._watched_audio_session is not None:
            self._watched_audio_session.remove_listener(self._on_audio_session_event)
            self._watched_audio_session = None

    def _on_audio_session_event(self, event: "AudioSessionEvent") -> None:
        session = self._watched_audio_session
        rx_silent = bool(getattr(session, "rx_silent", False)) if session else False
        self.broadcast_event(
            "audio_session", _audio_session_event_json(event, rx_silent=rx_silent)
        )
        self._on_rx_start_status_change()

    def _attach_reconnect_status_listener(self) -> None:
        """Forward radio reconnect-status updates to control WS clients and
        the runtime payload (MOR-594). Local-only — the existing WS surface,
        no telemetry."""
        radio = self._radio
        setter = (
            getattr(radio, "set_reconnect_status_callback", None)
            if radio is not None
            else None
        )
        if callable(setter):
            setter(self._on_reconnect_status)

    def _detach_reconnect_status_listener(self) -> None:
        radio = self._radio
        setter = (
            getattr(radio, "set_reconnect_status_callback", None)
            if radio is not None
            else None
        )
        if callable(setter):
            setter(None)

    def _on_reconnect_status(self, status: dict[str, Any]) -> None:
        previous = self._connection_status
        if status.get("state") == "reconnecting" and (
            previous is None or previous.get("state") != "reconnecting"
        ):
            self._reconnects_total += 1
        self._connection_status = dict(status)
        self._snapshot_for_delivery()
        self.broadcast_event("connection_status", dict(status))
        self._broadcast_state_update()

    async def start(self) -> None:
        """Start the HTTP/WS listener and RadioPoller (if radio is connected)."""
        from .web_startup import start_web_server  # noqa: TID251

        await asyncio.to_thread(webrtc_available)
        self._stopping = False
        self.scope_hub
        self._attach_audio_session_listener()
        self._attach_reconnect_status_listener()
        try:
            await start_web_server(self)
        except asyncio.CancelledError:
            self._detach_audio_session_listener()
            self._detach_reconnect_status_listener()
            raise
        if self._stopping:
            self._detach_audio_session_listener()
            self._detach_reconnect_status_listener()
            return
        port = self._production_managed_tx_port
        if isinstance(port, ManagedTxPublicationObservable):
            self._managed_tx_publication_unsubscribe = (
                port.subscribe_provider_publication(self._broadcast_state_update)
            )
            if self._control_event_queues:
                self._broadcast_state_update()
        if self._config.iq_source is not None:
            self._spawn(self._sdr_status_monitor())
        deferred_bridge = self._deferred_bridge_start
        if deferred_bridge is not None:
            # MOR-3078: the CLI armed a deferred auto-start while the
            # radio could not serve audio yet — not connected (MOR-2922)
            # or the identity gate held the connect (MOR-3081); the
            # running application — not the CLI — now owns the one
            # attempt. If startup never reaches this point, nothing was
            # ever spawned.
            self._deferred_bridge_start = None
            self._spawn(self._run_deferred_audio_bridge_start(**deferred_bridge))

    # ------------------------------------------------------------------
    # Audio Bridge (virtual device integration)
    # ------------------------------------------------------------------

    async def _bridge_tx_gate_open(self) -> bool:
        """Whether the bridge may push captured audio to the radio.

        Thin delegate to :func:`rigplane.runtime.tx_gate.tx_gate_open`
        (MOR-3821 P0b): the fail-closed rule lives there, shared by the
        bridge, the web TX handler, the WebRTC audio channel and the
        controller audio gate below. Kept so existing references
        (``AudioBridge(tx_gate=...)``, the WebRTC session) keep working.
        """
        # Annotated local: under the web-scoped mypy run the runtime import
        # resolves to Any (follow_imports = "skip"), and a bare return would
        # trip no-any-return while the value is a real bool.
        gate_open: bool = await tx_gate_open(
            self._managed_tx_authority(),
            self.command_state_store,
            getattr(self, "_controller", None),
        )
        return gate_open

    def _warm_usb_audio_tree(self) -> None:
        radio = self._radio
        if isinstance(radio, UsbAudioTreeWarmupCapable) and radio_audio_ready(radio):
            radio.warm_usb_audio_tree()

    async def start_audio_bridge(
        self,
        device_name: str | None = None,
        tx_device_name: str | None = None,
        tx_enabled: bool = True,
        label: str | None = None,
        max_retries: int = 5,
        retry_base_delay: float = 1.0,
        *,
        input_gain_db: float = 0.0,
        output_gain_db: float = 0.0,
    ) -> "BridgeDirection":
        """Start the audio bridge to a virtual audio device and return its direction.

        Args:
            device_name: Device name for RX (e.g. "RigPlane Virtual Cable Output"). Auto-detects if None.
            tx_device_name: Separate device for TX (e.g. "RigPlane Virtual Cable Input").
                            Required for bidirectional audio to avoid feedback.
            tx_enabled: Whether to bridge TX (device → radio).
            input_gain_db: Gain applied to device-to-radio PCM.
            output_gain_db: Gain applied to radio-to-device PCM.
            label: Descriptive label for log messages. If ``None``, derived from radio model.
        """
        from rigplane.audio.bridge import AudioBridge, derive_bridge_label

        if self._audio_bridge is not None and self._audio_bridge.running:
            logger.warning("audio-bridge: already running")
            return self._audio_bridge.direction
        if self._radio is None:
            raise RuntimeError("No radio connected")
        if not _supports_audio(self._radio):
            raise RuntimeError(
                "Audio bridge is unavailable: active radio does not support audio streaming."
            )

        self._warm_usb_audio_tree()
        label = derive_bridge_label(self._radio, label)

        bridge = AudioBridge(
            self._radio,  # type: ignore[arg-type]
            device_name=device_name,
            tx_device_name=tx_device_name,
            input_gain_db=input_gain_db,
            output_gain_db=output_gain_db,
            tx_enabled=tx_enabled,
            label=label,
            max_retries=max_retries,
            retry_base_delay=retry_base_delay,
            tx_gate=self._bridge_tx_gate_open,
        )
        self._audio_bridge = bridge
        if bridge.tx_refused:
            logger.warning("%s: TX was not enabled for this RX-only provider", label)
        await bridge.start()
        if bridge.tx_refused:
            self.broadcast_notification(
                "warning",
                "Audio bridge started (RX only). TX was not enabled.",
                "bridge",
            )
        else:
            self.broadcast_notification(
                "success",
                "Audio bridge started",
                "bridge",
                code="audioBridgeStarted",
            )
        return bridge.direction

    async def stop_audio_bridge(self) -> None:
        """Stop the audio bridge."""
        if self._audio_bridge is not None:
            await self._audio_bridge.stop()
            self._audio_bridge = None
            self.broadcast_notification(
                "info",
                "Audio bridge stopped",
                "bridge",
                code="audioBridgeStopped",
            )

    def defer_audio_bridge_start(
        self,
        device_name: str | None = None,
        tx_device_name: str | None = None,
        tx_enabled: bool = True,
        label: str | None = None,
        max_retries: int = 5,
        retry_base_delay: float = 1.0,
        *,
        input_gain_db: float = 0.0,
        output_gain_db: float = 0.0,
    ) -> None:
        """Arm ONE deferred auto-start of the audio bridge (MOR-3078).

        The CLI's default ``--bridge=auto`` defers while the radio cannot
        serve audio yet — the serial port never opened (MOR-2922) or the
        identity gate holds the connect (MOR-3081); this arms the
        follow-up. The attempt is spawned by :meth:`start` — so a server
        that never starts never spawns it — as a ``_spawn`` task that
        ``stop`` cancels with every other background task. Re-arming
        after the server has begun stopping is ignored.
        """
        if self._stopping:
            return
        self._deferred_bridge_start = {
            "device_name": device_name,
            "tx_device_name": tx_device_name,
            "tx_enabled": tx_enabled,
            "input_gain_db": input_gain_db,
            "output_gain_db": output_gain_db,
            "label": label,
            "max_retries": max_retries,
            "retry_base_delay": retry_base_delay,
        }

    async def _run_deferred_audio_bridge_start(
        self,
        *,
        device_name: str | None,
        tx_device_name: str | None,
        tx_enabled: bool,
        input_gain_db: float,
        output_gain_db: float,
        label: str | None,
        max_retries: int,
        retry_base_delay: float,
    ) -> None:
        """Wait until the radio can serve audio, then start the bridge.

        The wait condition is the same shared predicate the CLI's arming
        used (``core.radio_protocol: radio_audio_ready``, MOR-2922): a
        disconnected radio and one whose identity read is pending both
        refuse the bridge's radio-RX start.
        """
        while not self._stopping:
            if radio_audio_ready(self._radio):
                break
            await asyncio.sleep(_BRIDGE_DEFER_POLL_S)
        if self._stopping:
            return
        try:
            await self.start_audio_bridge(
                device_name=device_name,
                tx_device_name=tx_device_name,
                tx_enabled=tx_enabled,
                input_gain_db=input_gain_db,
                output_gain_db=output_gain_db,
                label=label,
                max_retries=max_retries,
                retry_base_delay=retry_base_delay,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Warning-only, like the eager auto-start's fallback: the web
            # UI keeps serving without the bridge.
            logger.warning("audio bridge deferred auto-start failed: %s", exc)

    @property
    def audio_bridge_stats(self) -> dict[str, Any] | None:
        """Audio bridge stats, or None if not running."""
        if self._audio_bridge is not None:
            stats = self._audio_bridge.stats
            return stats if isinstance(stats, dict) else None
        return None

    async def stop(self) -> None:
        """Close the listener, stop RadioPoller, disconnect radio, cancel tasks."""
        from .web_startup import stop_web_server  # noqa: TID251

        self._stopping = True
        if self._radio_scope_session is not None:
            self._radio_scope_session.suspend()
        self._controller.revoke()
        unsubscribe = self._managed_tx_change_unsubscribe
        self._managed_tx_change_unsubscribe = None
        self._managed_tx_hint_authority = None
        if unsubscribe is not None:
            unsubscribe()
        unsubscribe = self._managed_tx_publication_unsubscribe
        self._managed_tx_publication_unsubscribe = None
        if unsubscribe is not None:
            unsubscribe()
        unsubscribe = self._unsubscribe_reconnect_attempts
        self._unsubscribe_reconnect_attempts = None
        if unsubscribe is not None:
            unsubscribe()
        self._unsubscribe_provider_generation()
        self._unsubscribe_tx_meter_log()
        self._detach_audio_session_listener()
        self._detach_reconnect_status_listener()
        await stop_web_server(self)

    async def serve_forever(
        self,
        *,
        on_started: Callable[[], None] | None = None,
        on_shutdown_signal: Callable[[], None] | None = None,
        on_tx_release: _TxReleaseHook | None = None,
        before_cancel_all: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Start and block until cancelled.  Handles SIGTERM/SIGINT gracefully.

        ``on_started`` runs once :meth:`start` has returned — i.e. after the
        listener is bound. The CLI prints its startup banner from there so
        the ``Web UI:`` line never advertises a URL that is not accepting
        yet (pinned by
        ``test_web_ui_banner_prints_only_after_the_server_reports_started``).
        ``on_shutdown_signal`` runs once, on the first SIGTERM/SIGINT.
        ``on_tx_release`` receives the shutdown's PTT drain task, its name and
        its bound in seconds. ``before_cancel_all`` lets protected releases
        finish within their bounds before the second signal cancels tasks.
        """
        self._on_tx_release = on_tx_release
        await self.start()
        if self._stopping and self._server is None:
            return
        assert self._server is not None
        if on_started is not None:
            on_started()
        if self._config.emit_startup_event:
            self.emit_startup_event()

        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()
        _signal_count = 0

        async def _deferred_cancel_all() -> None:
            try:
                assert before_cancel_all is not None
                await before_cancel_all()
            finally:
                me = asyncio.current_task()
                for task in asyncio.all_tasks(loop):
                    if task is not me:
                        task.cancel()

        def _on_signal() -> None:
            nonlocal _signal_count
            _signal_count += 1
            if _signal_count == 1:
                logger.info("received shutdown signal")
                stop_event.set()
                if on_shutdown_signal is not None:
                    on_shutdown_signal()
            elif _signal_count == 2:
                logger.info("second signal — cancelling all tasks")
                if before_cancel_all is None:
                    for task in asyncio.all_tasks(loop):
                        task.cancel()
                else:
                    loop.create_task(_deferred_cancel_all(), name="shutdown-cancel-all")
            else:
                logger.info("forced exit")
                import os

                os._exit(1)

        _install_shutdown_signal_handlers(loop, _on_signal)

        try:
            await stop_event.wait()
            # MOR-6249: a release owed at shutdown needs the radio link, and
            # stop() ends the pollers that bring a lost link back. Let the
            # releases finish first, within their own bounds.
            if before_cancel_all is not None:
                await before_cancel_all()
        finally:
            # Shield stop() from CancelledError so server.close() always runs
            try:
                await asyncio.shield(self.stop())
            except (asyncio.CancelledError, Exception):
                # Last resort: close TCP listener directly
                if self._server is not None:
                    self._server.close()
                    self._server = None

    async def __aenter__(self) -> WebServer:
        await self.start()
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.stop()

    @property
    def port(self) -> int:
        """Actual bound port (useful when config.port == 0)."""
        if self._server is None:
            return self._config.port
        return int(self._server.sockets[0].getsockname()[1])

    # ------------------------------------------------------------------
    # Connection acceptance
    # ------------------------------------------------------------------

    def _accept_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        if len(self._client_tasks) >= self._config.max_clients:
            logger.warning(
                "max_clients reached (%d), rejecting connection",
                self._config.max_clients,
            )
            writer.close()
            return
        loop = asyncio.get_running_loop()
        task = loop.create_task(self._handle_connection(reader, writer))
        self._client_tasks.add(task)
        task.add_done_callback(self._client_tasks.pop)

    # ------------------------------------------------------------------
    # HTTP request parsing
    # ------------------------------------------------------------------

    async def _read_request(
        self, reader: asyncio.StreamReader
    ) -> tuple[str, str, dict[str, str], dict[str, list[str]]] | None:
        """Read and parse an HTTP request line + headers.

        Returns:
            Tuple of (method, path, headers_dict, query_params) or None on EOF/error.
        """
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=10.0)
        except asyncio.TimeoutError:
            return None
        if not request_line:
            return None

        parts = request_line.decode("ascii", errors="replace").strip().split(" ", 2)
        if len(parts) < 2:
            return None
        method, raw_path = parts[0], parts[1]

        # Decode path (preserve query string separately)
        parsed = urllib.parse.urlparse(raw_path)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(
            parsed.query, keep_blank_values=path == SCOPE_SUMMARY_PATH
        )

        headers: dict[str, str] = {}
        while True:
            try:
                line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            except asyncio.TimeoutError:
                break
            stripped = line.strip()
            if not stripped:
                break
            if b":" in stripped:
                key, _, value = stripped.partition(b":")
                name = key.decode("ascii", errors="replace").strip().lower()
                text = value.decode("ascii", errors="replace").strip()
                if (
                    name in ("x-rigplane-controller", "sec-websocket-protocol")
                    and name in headers
                ):
                    text = headers[name] + "," + text
                headers[name] = text

        return method, path, headers, query

    # ------------------------------------------------------------------
    # Main connection handler
    # ------------------------------------------------------------------

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer = writer.get_extra_info("peername", ("?", 0))
        try:
            result = await self._read_request(reader)
            if result is None:
                return
            method, path, headers, query = result

            logger.debug(
                "request: %s %s from %s:%s",
                method,
                _redact_token_in_path(path),
                peer[0],
                peer[1],
            )

            # WebSocket upgrade?
            if (
                headers.get("upgrade", "").lower() == "websocket"
                and headers.get("connection", "").lower().find("upgrade") >= 0
            ):
                await self._handle_websocket(reader, writer, path, headers, query)
            else:
                await self._handle_http(writer, method, path, headers, reader, query)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("connection error from %s:%s: %s", peer[0], peer[1], exc)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except OSError:
                pass

    # ------------------------------------------------------------------
    # HTTP handlers
    # ------------------------------------------------------------------

    def _log_refused_request(
        self, kind: str, path: str, headers: Mapping[str, str]
    ) -> None:
        """One throttled WARNING per Host/Origin refusal (MOR-2880).

        Names the path, Origin and Host. Refusals inside the window are
        counted, not logged, so a page hammering the port cannot flood
        the log; the count surfaces with the next logged warning.
        """
        now = time.monotonic()
        if now - self._refusal_log_monotonic < _REFUSAL_LOG_WINDOW_SECONDS:
            self._suppressed_refusals += 1
            return
        suppressed = self._suppressed_refusals
        self._refusal_log_monotonic = now
        self._suppressed_refusals = 0
        logger.warning(
            "web: refused %s on %s Origin=%r Host=%r%s",
            kind,
            _redact_token_in_path(path),
            headers.get("origin"),
            headers.get("host"),
            f" (suppressed {suppressed} earlier refusals)" if suppressed else "",
        )

    async def _handle_http(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
        reader: asyncio.StreamReader | None = None,
        query: dict[str, list[str]] | None = None,
    ) -> None:
        from .web_routing import dispatch_http_request  # noqa: TID251

        await dispatch_http_request(self, writer, method, path, headers, reader, query)

    async def _serve_info(
        self, writer: asyncio.StreamWriter, headers: dict[str, str] | None = None
    ) -> None:
        raw_model = (
            getattr(self._radio, "model", None) if self._radio is not None else None
        )
        model = raw_model if isinstance(raw_model, str) else self._config.radio_model
        caps = self._projected_runtime_capabilities()
        has_dual_rx = "dual_rx" in caps
        # No radio attached and no model configured is a normal "not
        # connected yet" state, not an unidentified radio to refuse (plan
        # §8.1 Q5 covers resolve_radio_profile and radio construction, not
        # this): this endpoint must keep serving with neutral defaults for
        # every profile-derived field instead of calling the resolver.
        # A backend that names itself with a model no profile matches (the
        # external rigctld client's default "External rigctld") reaches the
        # resolver's refusal: the profile is then simply a field that
        # backend cannot supply, reported as unavailable (MOR-2899).
        try:
            profile = self._resolve_profile_if_identified()
        except ValueError:
            logger.debug(
                "info: radio model resolves to no profile; serving neutral defaults",
                exc_info=True,
            )
            profile = None
        raw_connected = (
            getattr(self._radio, "connected", False) if self._radio else False
        )
        connected = raw_connected if isinstance(raw_connected, bool) else False
        raw_control_connected = (
            getattr(self._radio, "control_connected", False) if self._radio else False
        )
        control_connected = (
            raw_control_connected if isinstance(raw_control_connected, bool) else False
        )
        capabilities: dict[str, object] = {
            "hasSpectrum": "scope" in caps,
            "hasAudio": "audio" in caps,
            "hasTx": "tx" in caps,
            "hasDualReceiver": has_dual_rx,
            "hasTuner": "tuner" in caps,
            "hasCw": "cw" in caps,
            "hasWebrtc": webrtc_available() and "audio" in caps,
            "maxReceivers": (
                profile.receiver_count
                if profile is not None
                else (2 if has_dual_rx else 1)
            ),
            "tags": sorted(caps),
        }
        if profile is not None:
            capabilities.update(
                {
                    "cwText": _serialize_cw_text(profile, self._radio),
                    **_serialize_memory(profile),
                    "modes": list(profile.modes),
                    "modeFamilies": {
                        name: list(members)
                        for name, members in profile.mode_families.items()
                    },
                    "filters": list(profile.filters),
                    "filterWidthMin": profile.filter_width_min,
                    "filterWidthMax": profile.filter_width_max,
                    "filterConfig": _serialize_filter_config(profile),
                    "vfoScheme": profile.vfo_scheme,
                    "vfoReadback": _serialize_vfo_readback(profile, self._radio),
                    **_serialize_front_panel_vfo_change(profile, self._radio),
                    "hasLan": profile.has_lan,
                    "attValues": (
                        list(profile.att_values) if profile.att_values else None
                    ),
                    "attLabels": profile.att_labels,
                    "preValues": (
                        list(profile.pre_values) if profile.pre_values else None
                    ),
                    "preLabels": profile.pre_labels,
                    **(
                        {"preBandGroups": _serialize_pre_band_groups(profile)}
                        if profile.pre_band_groups
                        else {}
                    ),
                    "agcModes": (
                        list(profile.agc_modes) if profile.agc_modes else None
                    ),
                    "agcLabels": profile.agc_labels,
                    "agcReadback": _serialize_agc_readback(profile),
                    **_serialize_agc_s_meter_stop(profile),
                    **_serialize_scan_domains(profile),
                    "notchWidthChoices": _serialize_choices(
                        profile.notch_width_values, profile.notch_width_labels
                    ),
                    "breakInChoices": _serialize_choices(
                        profile.break_in_modes, profile.break_in_labels
                    ),
                    "rfSqlControlModel": profile.rf_sql_control_model,
                    "antennas": profile.antenna_tx_count,
                    "hasRxAntenna": profile.antenna_has_rx_ant,
                    "dataModeCount": profile.data_mode_count,
                    "dataModeLabels": profile.data_mode_labels,
                    "dataModeInputs": _serialize_mod_inputs(
                        profile, control_transport_of(self._radio)
                    ),
                    "keyboard": _serialize_keyboard_config(profile),
                    **_serialize_scope_ref_range(profile),
                    **({"controls": profile.controls} if profile.controls else {}),
                    "txBands": _serialize_tx_bands(profile),
                    **_serialize_max_power(profile, self._radio),
                }
            )
            # MOR-6232 review: for this provider the advertised steps are
            # exactly what the backend accepts. A recognized model whose
            # daemon gives no preamp list must not advertise the
            # profile's steps while the backend refuses every level
            # above 0.
            preamp = provider_preamp_values(self._radio)
            if preamp is not None:
                capabilities["preValues"] = [0, *range(1, len(preamp) + 1)]
            # MOR-5718: the sibling of the ``/api/v1/capabilities`` rule. A
            # configured model that resolved to this profile lends its
            # catalogs here too, never the shape of a provider-owned state.
            topology = _provider_owned_topology(self._radio, caps)
            if topology:
                capabilities["maxReceivers"] = topology["receivers"]
                capabilities["vfoScheme"] = topology["vfoScheme"]
                capabilities.pop("vfoReadback", None)
        else:
            # MOR-6175: no profile resolved, so the provider's own mode
            # list is the catalog -- the same lookup ``/api/v1/capabilities``
            # serves through ``_provider_owned_capability_facts``. A provider
            # that names none keeps this document as it was: no ``modes``.
            modes = provider_mode_catalog(self._radio)
            if modes:
                capabilities["modes"] = list(modes)
            # MOR-6232: the same for the preamp choices -- the levels the
            # daemon lists, with level 0 (off) always valid.
            preamp = provider_preamp_values(self._radio)
            if preamp is not None:
                capabilities["preValues"] = [0, *range(1, len(preamp) + 1)]
        if isinstance(self._radio, ProviderOwnedStateCapable):
            attenuator = attenuator_steps(self._radio)
            if attenuator is not None:
                capabilities["attValues"] = list(attenuator)
        # Digital voice (MOR-3139): the leaf exists only when the station
        # offers it — a missing ``digitalVoice`` reads as off.
        digital_voice: dict[str, Any] = {}
        if self._digital_voice_available():
            digital_voice["digitalVoice"] = self._digital_voice_payload()
        body = json.dumps(
            {
                # Backward-compatible legacy fields
                "server": "rigplane",
                "version": __version__,
                "proto": WEB_API_CONTRACT_VERSION,
                "radio": model,
                # New structured fields
                "model": model,
                "audioReceive": self._audio_broadcaster.rx_start_status(),
                **digital_voice,
                "audioRoute": (
                    asdict(resolve_audio_route(self._radio))
                    if self._radio is not None
                    else None
                ),
                "capabilities": capabilities,
                "connection": {
                    "rigConnected": connected,
                    "radioReady": self._radio_ready(),
                    "controlConnected": control_connected,
                    "identity": self._connection_identity_payload(),
                    "session": self._connection_session_payload(),
                    "wsClients": len(self._client_tasks),
                    # MOR-3845: additive; computed at request time.
                    "liveness": connection_liveness_payload(self._radio),
                },
            },
            separators=(",", ":"),
        ).encode()
        await _send_json(writer, body, headers)

    async def _serve_health(
        self, writer: asyncio.StreamWriter, headers: dict[str, str] | None = None
    ) -> None:
        body = json.dumps(
            {
                "status": "ok",
                "pid": os.getpid(),
                "version": __version__,
            },
            separators=(",", ":"),
        ).encode()
        await _send_json(writer, body, headers)

    async def _serve_ready(
        self, writer: asyncio.StreamWriter, headers: dict[str, str] | None = None
    ) -> None:
        ready = self._radio_ready()
        _busy, retry = self._startup_busy_hold()
        if retry is not None and not ready:
            # MOR-3391 part 2: the first connect is waiting out a busy
            # reject while HTTP already serves. Every other not-ready body
            # stays exactly {"status": "not_ready", "radioReady": false}.
            body = json.dumps(
                {
                    "status": "not_ready",
                    "radioReady": False,
                    "reason": "session_busy",
                    "retryInSeconds": retry,
                },
                separators=(",", ":"),
            ).encode()
            await _send_response(
                writer,
                503,
                "Service Unavailable",
                body,
                {"Content-Type": "application/json"},
            )
            return
        body = json.dumps(
            {
                "status": "ready" if ready else "not_ready",
                "radioReady": ready,
            },
            separators=(",", ":"),
        ).encode()
        if ready:
            await _send_json(writer, body, headers)
        else:
            await _send_response(
                writer,
                503,
                "Service Unavailable",
                body,
                {"Content-Type": "application/json"},
            )

    def _runtime_bind_payload(self) -> dict[str, Any]:
        if self._server is not None and self._server.sockets:
            host, port = self._server.sockets[0].getsockname()[:2]
            return {"host": str(host), "port": int(port)}
        return {"host": self._config.host, "port": int(self._config.port)}

    def _runtime_base_url(self) -> str:
        bind = self._runtime_bind_payload()
        scheme = "https" if self._config.tls else "http"
        return f"{scheme}://{bind['host']}:{bind['port']}"

    def _radio_runtime_payload(self) -> dict[str, Any]:
        radio = self._radio
        raw_connected = (
            getattr(radio, "connected", False) if radio is not None else False
        )
        connected = raw_connected if isinstance(raw_connected, bool) else False
        raw_control_connected = (
            getattr(radio, "control_connected", False) if radio is not None else False
        )
        control_connected = (
            raw_control_connected if isinstance(raw_control_connected, bool) else False
        )
        return {
            "model": getattr(radio, "model", self._config.radio_model)
            if radio is not None
            else self._config.radio_model,
            "connected": connected,
            "controlConnected": control_connected,
            "radioReady": self._radio_ready(),
        }

    def _station_readiness_payload(self) -> dict[str, Any]:
        radio = self._radio
        backend = getattr(radio, "backend_id", None) if radio is not None else None
        radio_payload = self._radio_runtime_payload()
        health = self._build_radio_health()
        _busy, retry = self._startup_busy_hold()
        if retry is not None:
            readiness = "radio_session_busy"
            message = (
                "The radio may still be closing the previous session; "
                f"reconnecting in {retry:.0f} s."
            )
        elif self._operator_disconnect_active():
            readiness = "operator_disconnected"
            message = "Disconnected by the operator."
        elif radio_payload["radioReady"]:
            readiness = "ready_with_radio"
            message = "Station server is ready with an attached radio."
        elif radio is None:
            readiness = "requires_configuration_or_auth"
            message = "Start the station server with a configured radio target."
        elif (
            backend in {"icom_serial", "yaesu_cat"}
            and health.get("likelyCause") == "radio_powered_off_likely"
        ):
            readiness = "radio_powered_off_or_unreachable"
            message = "The radio looks switched off. Switch it on."
        elif backend in {"icom_serial", "yaesu_cat"}:
            readiness = "no_usb_radio_connected"
            message = "Connect the radio by USB and confirm serial permissions."
        elif backend == "rigplane":
            likely = health.get("likelyCause")
            readiness = (
                "radio_powered_off_or_unreachable"
                if likely in {"radio_powered_off_likely", "radio_not_responding"}
                else "lan_radio_unsupported_or_not_found"
            )
            message = "Power on the radio and confirm it is reachable on the LAN."
        else:
            readiness = "requires_configuration_or_auth"
            message = "Configure a supported radio target before using this station."
        return {
            "readiness": readiness,
            "radioAvailable": bool(radio_payload["radioReady"]),
            "backend": backend,
            "health": health,
            "authRequired": False,
            "message": message,
        }

    def _station_status_payload(self) -> dict[str, Any]:
        base_url = self._runtime_base_url()
        radio_payload = self._radio_runtime_payload()
        display_name = (
            radio_payload["model"]
            if radio_payload["model"]
            else self._config.radio_model
        )
        return {
            "schema": "rigplane.station.status.v1",
            "service": "rigplane",
            "kind": "station_server",
            "version": __version__,
            "displayName": display_name,
            "instanceId": None,
            "baseUrl": base_url,
            "healthUrl": f"{base_url}/healthz",
            "readinessUrl": f"{base_url}/readyz",
            "runtimeUrl": f"{base_url}/api/v1/runtime",
            "stationUrl": f"{base_url}/api/v1/station",
            "station": self._station_readiness_payload(),
            "radio": radio_payload,
        }

    def startup_event_payload(self) -> dict[str, Any]:
        base_url = self._runtime_base_url()
        return {
            "type": "rigplane.runtime.started",
            "pid": os.getpid(),
            "baseUrl": base_url,
            "healthUrl": f"{base_url}/healthz",
            "runtimeUrl": f"{base_url}/api/v1/runtime",
            "logPath": self._runtime_log_path,
        }

    def emit_startup_event(self, stream: TextIO | None = None) -> None:
        target = stream if stream is not None else sys.stdout
        print(
            json.dumps(self.startup_event_payload(), separators=(",", ":")),
            file=target,
            flush=True,
        )

    def _runtime_bridge_payload(self) -> dict[str, Any]:
        bridge = self._audio_bridge
        if bridge is None:
            return {"enabled": False, "running": False}
        stats = getattr(bridge, "stats", None)
        if callable(stats):
            stats = stats()
        if not isinstance(stats, dict):
            stats = {}
        return {
            "enabled": True,
            "running": bool(getattr(bridge, "running", False)),
            "stats": stats,
        }

    def _runtime_audio_bus_payload(self) -> dict[str, Any]:
        # Read the private slot (not the lazy ``audio_bus`` property) so a
        # runtime poll never instantiates the bus as a side effect (MOR-564).
        radio = self._radio
        bus = getattr(radio, "_audio_bus", None) if radio is not None else None
        if bus is None:
            return {"enabled": False}
        stats = getattr(bus, "stats", None)
        if not isinstance(stats, dict):
            stats = {}
        return {
            "enabled": True,
            "lastRxFrameMonotonic": getattr(bus, "last_rx_frame_monotonic", None),
            "stats": stats,
        }

    def _runtime_audio_session_payload(self) -> dict[str, Any]:
        # Read the private slot (not the lazy ``audio_session`` property) so
        # a runtime poll never instantiates the session as a side effect
        # (the MOR-564 pattern, applied to MOR-581).
        radio = self._radio
        session = getattr(radio, "_audio_session", None) if radio is not None else None
        if not isinstance(session, AudioSession):
            return {"enabled": False}
        event = session.last_event
        rx_silent = bool(getattr(session, "rx_silent", False))
        return {
            "enabled": True,
            "state": session.reported_state.value,
            "lastEvent": (
                None
                if event is None
                else _audio_session_event_json(event, rx_silent=rx_silent)
            ),
            "rxSilent": rx_silent,
        }

    def current_audio_session_event_json(self) -> dict[str, Any] | None:
        """Connect-time audio-session snapshot in the edge event shape (MOR-2792).

        A page that opens the control channel after the silence edge must still
        see the live ``rxSilent`` value. Same JSON as the ``audio_session`` edge
        (``_audio_session_event_json``); ``None`` when no session is attached.
        """
        radio = self._radio
        session = getattr(radio, "_audio_session", None) if radio is not None else None
        if not isinstance(session, AudioSession):
            return None
        rx_silent = bool(getattr(session, "rx_silent", False))
        event = session.last_event
        if event is None:
            # No edge yet — synthesize so ``rxSilent`` still reaches the client.
            event = AudioSessionEvent(
                state=session.reported_state,
                reason="snapshot",
                leg="rx",
                timestamp=time.monotonic(),
            )
        payload = _audio_session_event_json(event, rx_silent=rx_silent)
        # MOR-6056: the snapshot answers for NOW — the session's REPORTED
        # state of this moment with the reason of the last event, never a
        # state frozen inside an old edge (a re-arm that settled stays
        # "recovering" until the first new frame; a session that left
        # RECOVERING must not replay the stale line).
        payload["state"] = session.reported_state.value
        return payload

    def _runtime_connection_payload(self) -> dict[str, Any]:
        """Connection/reconnect status block for the runtime payload (MOR-594).

        MOR-4821: supported live ``conn_state`` values take precedence over
        cached reconnect callbacks. In particular, serial CONNECTING and
        RECONNECTING agree with the health verdict. Other phases and backends
        can still have different connection and health projections. The cached
        callback payload is used only when its state still matches live; its
        ``attempt`` /
        ``next_retry_seconds`` detail is dropped the moment it goes stale
        rather than masking the live state.
        """
        live = _conn_state_value(self._radio)
        if live == "connecting":
            # Same mapping health applies: a held or opening link reads
            # as reconnecting on both surfaces.
            live = "reconnecting"
        status = self._connection_status
        if status is not None and (live is None or status.get("state") == live):
            return dict(status)
        if live in ("connected", "reconnecting", "disconnected"):
            return {"state": live, "attempt": 0, "next_retry_seconds": None}
        radio = self._radio
        connected = (
            bool(getattr(radio, "connected", False)) if radio is not None else False
        )
        return {
            "state": "connected" if connected else "disconnected",
            "attempt": 0,
            "next_retry_seconds": None,
        }

    def _declared_read_refusals(self) -> dict[FieldPath, str]:
        scheduler = getattr(self._radio, "_acquisition_scheduler", None)
        return (
            scheduler.declared_read_refusals()
            if isinstance(scheduler, AcquisitionScheduler)
            else {}
        )

    def _state_acquisition_diagnostics_payload(self) -> dict[str, Any]:
        radio = self._radio
        scheduler = (
            getattr(radio, "_acquisition_scheduler", None)
            if radio is not None
            else None
        )
        coalescer = (
            getattr(radio, "_meter_observation_coalescer", None)
            if radio is not None
            else None
        )
        return {
            "enabled": isinstance(scheduler, AcquisitionScheduler),
            "scheduler": scheduler.diagnostics()
            if isinstance(scheduler, AcquisitionScheduler)
            else None,
            "meterCoalescing": coalescer.diagnostics()
            if isinstance(coalescer, MeterObservationCoalescer)
            else None,
            "events": self._state_diagnostics.snapshot(),
        }

    def _runtime_audio_playback_payload(self) -> dict[str, Any]:
        broadcaster = getattr(self, "_audio_broadcaster", None)
        if isinstance(broadcaster, AudioBroadcaster):
            return broadcaster.playback_diagnostics()
        return {
            "schemaVersion": 1,
            "rxSilentWhileFed": False,
            "state": "unavailable",
            "activeClients": None,
            "reportedClients": None,
            "omittedClients": None,
            "clients": [],
        }

    def _runtime_audio_capture_payload(self) -> dict[str, Any]:
        broadcaster = getattr(self, "_audio_broadcaster", None)
        if isinstance(broadcaster, AudioBroadcaster):
            return broadcaster.capture_diagnostics()
        return {"schemaVersion": 1, "lastFailureCategory": None}

    def _runtime_civ_ingress_payload(self) -> CivIngressPayload | None:
        """Inbound CI-V sequence-order counters of a LAN radio (MOR-4205).

        ``None`` when the radio has no LAN CI-V transport (serial radios, no
        radio, or not connected yet).
        """
        transport = getattr(self._radio, "_civ_transport", None)
        if not isinstance(transport, IcomTransport):
            return None
        stats = transport.rx_order_stats
        return CivIngressPayload(
            ordered=transport.ordered_ingress,
            reordered=stats.reordered,
            duplicate=stats.duplicate,
            lost=stats.lost,
            late=stats.late,
            reanchored=stats.reanchored,
        )

    def _runtime_process_payload(self) -> dict[str, Any]:
        """Process metrics; a value this platform cannot report is ``None``."""
        rss_bytes: int | None = None
        try:
            with open("/proc/self/statm", encoding="ascii") as statm:
                rss_bytes = int(statm.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            pass
        if rss_bytes is None and sys.platform == "darwin":
            rss_bytes = _macos_rss_bytes(_libproc_pidinfo())
        open_fds: int | None = None
        for fd_dir in ("/proc/self/fd", "/dev/fd"):
            try:
                names = os.listdir(fd_dir)
            except OSError:
                continue
            # The listing can name its own, already closed, directory
            # descriptor; ``fstat`` fails on it, so it is not counted.
            open_fds = 0
            for name in names:
                try:
                    os.fstat(int(name))
                except (OSError, ValueError):
                    continue
                open_fds += 1
            break
        radio = self._radio
        # Reconnect status is emitted only by the LAN watchdog/reconnect
        # loops (``runtime/radio_reconnect.py``), started solely by
        # ``ControlPhase._start_watchdog`` — recorded in ``_watchdog_task``.
        # Serial CI-V and Yaesu CAT radios count their own link-loss
        # episodes instead (``serial_reconnects_total``); a radio with
        # neither source reports null ("not counted").
        watchdog_task = (
            getattr(radio, "_watchdog_task", None) if radio is not None else None
        )
        reconnects_observable = watchdog_task is not None
        serial_reconnects = (
            getattr(radio, "serial_reconnects_total", None)
            if radio is not None
            else None
        )
        if reconnects_observable:
            reconnects_total: int | None = self._reconnects_total
        elif type(serial_reconnects) is int:
            reconnects_total = serial_reconnects
        else:
            reconnects_total = None
        return {
            "rssBytes": rss_bytes,
            "openFds": open_fds,
            "threads": threading.active_count(),
            "asyncioTasks": len(asyncio.all_tasks()),
            "reconnectsTotal": reconnects_total,
        }

    async def _serve_runtime(
        self, writer: asyncio.StreamWriter, headers: dict[str, str] | None = None
    ) -> None:
        from .runtime_contract import encode_runtime_measurements  # noqa: TID251

        radio = self._radio
        body = json.dumps(
            {
                "pid": os.getpid(),
                "uptimeSeconds": round(time.monotonic() - self._runtime_started_at, 1),
                "version": __version__,
                "bind": self._runtime_bind_payload(),
                "logPath": self._runtime_log_path,
                "authRequired": False,
                "backend": getattr(radio, "backend_id", None)
                if radio is not None
                else None,
                "radio": self._radio_runtime_payload(),
                "station": self._station_readiness_payload(),
                "rigctld": {
                    "enabled": self._runtime_rigctld_addr is not None,
                    "address": self._runtime_rigctld_addr,
                },
                "bridge": self._runtime_bridge_payload(),
                "audioBus": self._runtime_audio_bus_payload(),
                "audioSession": self._runtime_audio_session_payload(),
                "audioPlayback": self._runtime_audio_playback_payload(),
                "audioCapture": self._runtime_audio_capture_payload(),
                "connection": self._runtime_connection_payload(),
                "civIngress": self._runtime_civ_ingress_payload(),
                "stateAcquisition": self._state_acquisition_diagnostics_payload(),
                **encode_runtime_measurements(
                    self._iq_scope_source.pipeline_stats()
                    if self._iq_scope_source is not None
                    else None
                ),
                # Additive TX safety evidence (MOR-1015): owner, phase, lease,
                # watchdog, durable OFF obligation and uncertain shutdown, read
                # from the supervisor rather than re-derived from the poller's
                # PTT mirror — which knows nothing about leases or obligations.
                "txSafety": build_tx_safety_payload(radio),
                "process": self._runtime_process_payload(),
                "lastError": self._runtime_last_error,
            },
            separators=(",", ":"),
        ).encode()
        await _send_json(writer, body, headers)

    async def _serve_station_status(
        self, writer: asyncio.StreamWriter, headers: dict[str, str] | None = None
    ) -> None:
        body = json.dumps(
            self._station_status_payload(),
            separators=(",", ":"),
        ).encode()
        await _send_json(writer, body, headers)

    async def _serve_state(
        self, writer: asyncio.StreamWriter, headers: dict[str, str] | None = None
    ) -> None:
        try:
            snapshot, body_dict = self._build_public_state_for_delivery()
        except RuntimeError:
            body = b'{"error":"provider_generation_churn"}'
            await _send_response(
                writer,
                503,
                "Service Unavailable",
                body,
                {"Content-Type": "application/json"},
            )
            return
        revision = int(body_dict.get("stateRevision", body_dict.get("revision", 0)))
        freshness_revision = int(body_dict.get("freshnessRevision", 0))
        health_revision = int(body_dict.get("healthRevision", 0))
        public_state_seq = int(body_dict.get("publicStateSeq", 0))
        self._state_diagnostics.record(
            "web_delivery_trigger",
            "web.http_state",
            revision=revision,
            freshness_revision=freshness_revision,
            health_revision=health_revision,
        )
        body = json.dumps(body_dict, separators=(",", ":")).encode()
        await _send_json(
            writer,
            body,
            headers,
            etag=self._public_state_etag(
                snapshot,
                health_revision=health_revision,
                public_state_seq=public_state_seq,
                liveness=body_dict["connection"]["liveness"],
            ),
        )

    async def _serve_scope_summary(
        self,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None,
        reader: asyncio.StreamReader | None,
        query: dict[str, list[str]],
    ) -> None:
        try:
            params = ScopeSummaryQuery.parse(query)
        except ValueError as exc:
            await _send_diag_error(writer, 400, "invalid_parameters", str(exc))
            return

        hub = self.scope_hub
        available: tuple[str, ...] = hub.source_ids()
        source_id = self._default_scope_source(available)
        if source_id is None or source_id not in available or self._stopping:
            await _send_diag_error(writer, 404, "scope_unavailable", "No scope source")
            return

        receivers: tuple[int | None, ...] = hub.capabilities(source_id).receivers
        receiver = receivers[0] if params.receiver is None else params.receiver
        if receiver not in receivers:
            await _send_diag_error(
                writer,
                400,
                "invalid_parameters",
                "Receiver is not supported by this source",
            )
            return

        target = ScopeTarget(source_id, receiver)
        try:
            # The api data channel supplies a synthetic reader already at EOF.
            if reader is not None and isinstance(writer, asyncio.StreamWriter):
                payload = await scope_summary_or_disconnect(hub, target, params, reader)
            else:
                payload = await collect_scope_summary(hub, target, params)
        except TimeoutError:
            await _send_diag_error(
                writer, 504, "scope_timeout", "No fresh scope frame received"
            )
            return
        if payload is not None:
            await _send_json(
                writer, json.dumps(payload, separators=(",", ":")).encode(), headers
            )

    async def _serve_audio_analysis(
        self, writer: asyncio.StreamWriter, headers: dict[str, str] | None = None
    ) -> None:
        """GET /api/v1/audio/analysis -- return current audio analysis snapshot."""
        if self._audio_analyzer is None:
            body = json.dumps(
                {"error": "unavailable", "message": "Audio analyzer not active"},
                separators=(",", ":"),
            ).encode()
            await _send_response(
                writer, 404, "Not Found", body, {"Content-Type": "application/json"}
            )
            return
        body = json.dumps(
            self._audio_analyzer.to_dict(), separators=(",", ":")
        ).encode()
        await _send_json(writer, body, headers)

    async def _serve_audio_candidates(
        self, writer: asyncio.StreamWriter, headers: dict[str, str] | None = None
    ) -> None:
        """GET /api/v1/audio/candidates -- on-demand radio audio candidates."""
        try:
            record = await self._audio_broadcaster.audio_candidates()
        except Exception:
            logger.warning("audio-candidates: listing failed", exc_info=True)
            body = json.dumps(
                {
                    "error": "unavailable",
                    "message": "Audio device enumeration failed",
                },
                separators=(",", ":"),
            ).encode()
            await _send_response(
                writer,
                503,
                "Service Unavailable",
                body,
                {"Content-Type": "application/json"},
            )
            return
        if record is None:
            body = json.dumps(
                {
                    "error": "unavailable",
                    "message": "No USB audio driver for the active radio",
                },
                separators=(",", ":"),
            ).encode()
            await _send_response(
                writer, 404, "Not Found", body, {"Content-Type": "application/json"}
            )
            return
        body = json.dumps(record, separators=(",", ":")).encode()
        await _send_json(writer, body, headers)

    def _get_meter_cal_payload(self) -> dict[str, Any]:
        """Extract meter calibration from radio backend or profile."""
        result: dict[str, Any] = {}
        # Try radio._config (Yaesu CAT backend)
        # Guard: getattr on MagicMock returns MagicMock, not None — use isinstance checks
        radio_config = getattr(self._radio, "_config", None) if self._radio else None
        if radio_config is not None:
            mc = getattr(radio_config, "meter_calibrations", None)
            mr = getattr(radio_config, "meter_redlines", None)
            if isinstance(mc, dict):
                result["meterCalibrations"] = mc
            if isinstance(mr, dict):
                result["meterRedlines"] = mr
            if result:
                return result
        # MOR-6177: a provider-owned backend may publish its protocol's
        # scale geometry through the typed contract (MOR-6232's preamp
        # twin); anything else falls through to the profile below.
        provider_mc = provider_meter_calibrations(self._radio) if self._radio else None
        if provider_mc:
            result["meterCalibrations"] = provider_mc
            return result
        # Fallback to profile. A provider-owned backend (external rigctld,
        # MOR-2901) has none: no calibration keys are fabricated.
        profile = self._get_profile_unless_provider_owned()
        if profile is None:
            return result
        mc = getattr(profile, "meter_calibrations", None)
        if mc:
            result["meterCalibrations"] = mc
        mr = getattr(profile, "meter_redlines", None)
        if mr:
            result["meterRedlines"] = mr
        return result

    def _scope_source_capabilities(
        self, profile: "RadioProfile | None"
    ) -> ScopeSourceCapabilities:
        sources: dict[str, SourceCapabilities] = {}
        facts = ScopeSourceCapabilities(
            scopeSources=[],
            scopeDefaultSourceId=None,
            span_choices_hz=[],
            scopeFeatures=list(SCOPE_FEATURES),
            scopeSourceCaps={},
        )
        available = facts["scopeSources"]
        if (
            self._hardware_scope_available
            and profile is not None
            and profile.scope_span_presets_hz
        ):
            available.append("radio")
            sources["radio"] = radio_scope_capabilities(profile)
            # MOR-4385: real VIEW widths (twice a ±half-width Icom
            # preset), the same conversion the scope source publishes.
            facts["span_choices_hz"] = list(profile.scope_span_view_widths_hz)
        if self._audio_scope_source is not None:
            available.append("audio_fft")
            sources["audio_fft"] = self._audio_scope_source.capabilities()
        if self._config.iq_source is not None:
            available.append("iq_fft")
            sources["iq_fft"] = (
                self._iq_scope_source.capabilities()
                if self._iq_scope_source is not None
                else iq_scope_capabilities()
            )
        facts["scopeSourceCaps"] = scope_source_caps(
            self._scope_hub if self._scope_hub is not None else sources
        )
        facts["scopeDefaultSourceId"] = self._default_scope_source(available)
        return facts

    def _default_scope_source(self, available: Collection[str]) -> SourceKind | None:
        if self._config.scope_source == "hardware":
            return "radio"
        if self._config.scope_source == "audio_fft":
            return "audio_fft"
        if self._config.scope_source == "sdr":
            return "iq_fft"
        priority: tuple[SourceKind, ...] = ("iq_fft", "radio", "audio_fft")
        return next(
            (source_id for source_id in priority if source_id in available), None
        )

    async def _serve_capabilities(
        self,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None = None,
        *,
        _delivery_attempt: int = 0,
    ) -> None:
        try:
            snapshot = self._snapshot_for_delivery()
        except RuntimeError:
            body = b'{"error":"provider_generation_churn"}'
            await _send_response(
                writer,
                503,
                "Service Unavailable",
                body,
                {"Content-Type": "application/json"},
            )
            return
        caps = self._projected_runtime_capabilities()
        tx_audio = browser_tx_audio_facts(self._radio)
        _raw_model = (
            getattr(self._radio, "model", None) if self._radio is not None else None
        )
        model: str = (
            _raw_model if isinstance(_raw_model, str) else self._config.radio_model
        )
        # A provider-owned backend (external rigctld, MOR-2901) resolves to
        # no profile: the payload keeps what the backend itself reports, and
        # every profile-derived key is absent — never fabricated and never
        # borrowed from another rig's profile. The keys the published
        # contract requires of every document are not profile-derived: the
        # provider states them itself (MOR-5718).
        profile = self._get_profile_unless_provider_owned()

        payload: dict[str, Any] = {
            "stateContractVersion": 1,
            "providerGeneration": snapshot.provider_generation,
            "model": model,
            "scope": "scope" in caps,
            "audio": "audio" in caps,
            "tx": "tx" in caps,
            "audioTx": tx_audio.available,
            "audioTxRoute": tx_audio.route,
            "audioTxRequiredModInputSource": tx_audio.required_mod_input_source,
            "capabilities": sorted(caps),
            "receivers": (
                profile.receiver_count
                if profile is not None
                else (2 if "dual_rx" in caps else 1)
            ),
            "scopeSource": None,
            **self._scope_source_capabilities(profile),
            "sdrAvailable": self._config.iq_source is not None,
            "audioFftAvailable": self._audio_scope_source is not None,
            "scopeConfig": {
                "centerMode": True,
                "amplitudeMax": 160,
                "defaultSpan": 500000,
            },
            "audioConfig": {
                "sampleRate": 48000,
                "channels": 1,
                "codecs": ["opus"],
                "jitterFloorMs": get_audio_rx_jitter_floor_ms(),
                "jitterCeilingMs": get_audio_rx_jitter_ceiling_ms(),
            },
            # MOR-5865: the profile's documented default RTTY tones, when it
            # declares them; the Audio Scope's mark/space markers follow them.
            **(
                {
                    "rttyTones": {
                        "markHz": profile.rtty_tones[0],
                        "shiftHz": profile.rtty_tones[1],
                        "dial": profile.rtty_tones[2],
                    }
                }
                if profile is not None and profile.rtty_tones is not None
                else {}
            ),
        }
        if profile is not None:
            unapplied_writes = (
                profile.transport_capability_gaps.unapplied_writes_for_transport(
                    control_transport_of(self._radio)
                )
            )
            if unapplied_writes:
                write_capability: UnappliedWritesCapability = {
                    "unappliedWrites": dict(unapplied_writes)
                }
                payload.update(write_capability)
            freq_ranges = [
                {
                    "start": r.start,
                    "end": r.end,
                    "label": r.label,
                    **({"repeater": True} if r.repeater else {}),
                    "bands": [
                        {
                            "name": b.name,
                            "start": b.start,
                            "end": b.end,
                            "default": b.default,
                            **(
                                {"bsrCode": b.bsr_code}
                                if b.bsr_code is not None
                                else {}
                            ),
                        }
                        for b in r.bands
                    ],
                }
                for r in profile.freq_ranges
            ]
            payload.update(
                {
                    # MOR-2841: whether the profile binds a CI-V power-on command
                    # (``power_on`` in ``rigs/*.toml``) — the fact that gates the
                    # power-off overlay's Power ON action. ``power_control`` alone
                    # does not: X6100/X6200 declare it for the RF-power level while
                    # leaving ``power_on`` undeclared (a level-only profile, see
                    # ``RadioProfile.infers_power_on_from_liveness``).
                    "powerOnCommand": profile.supports_command("power_on"),
                    # MOR-5021: ``[power].power_on_by_command``: whether the
                    # power-on command turns the radio back on, for the active
                    # connection's transport and per transport. Unlike
                    # ``powerOnCommand`` (the command exists) this says it
                    # works. Receivers treat unknown values as unsupported.
                    "powerOnByCommand": profile.power_on_by_command.for_transport(
                        control_transport_of(self._radio)
                    ),
                    "powerOnByCommandByTransport": {
                        "serial": profile.power_on_by_command.serial,
                        "lan": profile.power_on_by_command.lan,
                    },
                    "cwText": _serialize_cw_text(profile, self._radio),
                    **_serialize_memory(profile),
                    "vfoScheme": profile.vfo_scheme,
                    "vfoReadback": _serialize_vfo_readback(profile, self._radio),
                    **_serialize_front_panel_vfo_change(profile, self._radio),
                    "freqRanges": freq_ranges,
                    **(
                        {"ctcssTones": list(profile.ctcss_tones_centihz)}
                        if profile.ctcss_tones_centihz
                        else {}
                    ),
                    "modes": list(profile.modes),
                    "modeFamilies": {
                        name: list(members)
                        for name, members in profile.mode_families.items()
                    },
                    "filters": list(profile.filters),
                    "filterWidthMin": profile.filter_width_min,
                    "filterWidthMax": profile.filter_width_max,
                    "filterConfig": _serialize_filter_config(profile),
                    "attValues": (
                        list(profile.att_values) if profile.att_values else [0]
                    ),
                    "attLabels": profile.att_labels if profile.att_labels else {},
                    "preValues": (
                        list(profile.pre_values) if profile.pre_values else [0]
                    ),
                    "preLabels": profile.pre_labels if profile.pre_labels else {},
                    **(
                        {"preBandGroups": _serialize_pre_band_groups(profile)}
                        if profile.pre_band_groups
                        else {}
                    ),
                    "agcModes": (list(profile.agc_modes) if profile.agc_modes else []),
                    "agcLabels": profile.agc_labels if profile.agc_labels else {},
                    "agcReadback": _serialize_agc_readback(profile),
                    **_serialize_agc_s_meter_stop(profile),
                    **_serialize_scan_domains(profile),
                    "notchWidthChoices": _serialize_choices(
                        profile.notch_width_values, profile.notch_width_labels
                    ),
                    "breakInChoices": _serialize_choices(
                        profile.break_in_modes, profile.break_in_labels
                    ),
                    "rfSqlControlModel": profile.rf_sql_control_model,
                    "dataModeCount": profile.data_mode_count,
                    "dataModeLabels": (
                        profile.data_mode_labels if profile.data_mode_labels else {}
                    ),
                    "dataModeInputs": _serialize_mod_inputs(
                        profile, control_transport_of(self._radio)
                    ),
                    **_serialize_computer_voice(
                        profile, control_transport_of(self._radio)
                    ),
                    "keyboard": _serialize_keyboard_config(profile),
                    "antennas": profile.antenna_tx_count,
                    "hasRxAntenna": profile.antenna_has_rx_ant,
                }
            )
            # MOR-7061: a receive-only profile refuses every write -- the
            # page offers no choice or tuning control for it. The key is
            # present only then, so any other radio's payload is unchanged.
            if (
                isinstance(self._radio, ReceiveOnlyCapable)
                and self._radio.is_receive_only
            ):
                payload["receiveOnly"] = True
            payload.update(_serialize_scope_ref_range(profile))
            if profile.controls:
                payload["controls"] = profile.controls
            payload["txBands"] = _serialize_tx_bands(profile)
            payload.update(_serialize_max_power(profile, self._radio))
            # MOR-6232 review: for this provider the advertised steps are
            # exactly what the backend accepts -- the same override as the
            # state payload above.
            preamp = provider_preamp_values(self._radio)
            if preamp is not None:
                payload["preValues"] = [0, *range(1, len(preamp) + 1)]
            if isinstance(self._radio, ProviderOwnedStateCapable):
                attenuator = attenuator_steps(self._radio)
                if attenuator is not None:
                    payload["attValues"] = list(attenuator)
        else:
            payload.update(_provider_owned_capability_facts(self._radio, caps))
        topology = _provider_owned_topology(self._radio, caps)
        if profile is not None and topology:
            # MOR-5718: the model resolved to a profile, so its catalogs are
            # served above -- but the provider owns the state, and the shape
            # of the state is not a catalog. Its topology wins.
            payload.update(topology)
            payload.pop("vfoReadback", None)
        available = webrtc_available()
        payload["webrtc"] = WebRtcTransportStatus(
            available=available,
            enabled=self._config.webrtc_enabled,
            rigctl_versions=RIGCTL_VERSIONS
            if available and self._rigctl_webrtc_ready()
            else (),
        ).to_json()
        payload.update(self._get_meter_cal_payload())
        factory = self._config.listening_pipeline_factory
        if factory is not None and "audio" in caps:
            tags = caps | {"rx_noise_suppression"}
            if listening_settings_factory(factory) is not None:
                tags.add("rx_noise_suppression_settings")
            payload["capabilities"] = sorted(tags)
            families = payload["modeFamilies"]
            voice = [
                mode
                for mode in payload["modes"]
                if mode in LISTENING_VOICE_MODES
                and not any(mode in modes for modes in families.values())
            ]
            if voice:
                families["voice"] = voice
        if self.command_state_store.provider_generation != snapshot.provider_generation:
            if _delivery_attempt + 1 < _DELIVERY_EPOCH_ATTEMPTS:
                await self._serve_capabilities(
                    writer,
                    headers,
                    _delivery_attempt=_delivery_attempt + 1,
                )
                return
            body = b'{"error":"provider_generation_churn"}'
            await _send_response(
                writer,
                503,
                "Service Unavailable",
                body,
                {"Content-Type": "application/json"},
            )
            return
        body = json.dumps(payload, separators=(",", ":")).encode()
        await _send_json(writer, body, headers)

    async def _serve_dx_spots(self, writer: asyncio.StreamWriter) -> None:
        spots = self._spot_buffer.get_spots()
        body = json.dumps({"spots": spots}, separators=(",", ":")).encode()
        await _send_response(
            writer, 200, "OK", body, {"Content-Type": "application/json"}
        )

    async def _serve_band_plan_segments(
        self,
        writer: asyncio.StreamWriter,
        query: dict[str, list[str]],
    ) -> None:
        """GET /api/v1/band-plan/segments?start=<hz>&end=<hz>[&layers=ham,broadcast]"""
        try:
            start = int(query.get("start", ["0"])[0])
            end = int(query.get("end", ["60000000"])[0])
        except (ValueError, IndexError):
            start, end = 0, 60_000_000

        layer_list = query.get("layers", [])
        layer_str = layer_list[0] if layer_list else None
        layers = layer_str.split(",") if layer_str else None

        segments = self._band_plan.get_segments(start, end, layers)

        # EiBi on-air overlay segments (optional)
        if self._eibi.loaded and (layers is None or "broadcast-eibi" in layers):
            try:
                segments.extend(self._eibi.get_segments(start, end, on_air_only=True))
            except Exception:
                logger.exception("eibi: failed to generate overlay segments")

        # Sort by start freq (stable for overlay rendering)
        segments.sort(key=lambda s: s.get("start", 0))

        # ``plansLoaded`` tells the overlay whether an empty list is the
        # authoritative answer for this window (plans loaded, nothing in it)
        # or just "no plan data on this install" (it then uses its own copy).
        body = json.dumps(
            {"segments": segments, "plansLoaded": self._band_plan.segment_count > 0},
            separators=(",", ":"),
        ).encode()
        await _send_response(
            writer, 200, "OK", body, {"Content-Type": "application/json"}
        )

    async def _serve_memories(
        self,
        writer: asyncio.StreamWriter,
        query: dict[str, list[str]],
    ) -> None:
        """GET /api/v1/memories?group=<n>&start=<n>&count=<n> (read-only, MOR-3627).

        Reads stored memory channels from the radio without selecting them.
        """
        from rigplane.core.radio_protocol import MemoryReadCapable

        from ..commands._memory_layout import layout_decode_available
        from .memory_api import page_payload, parse_memory_query  # noqa: TID251

        radio = self._radio
        if radio is None:
            await self._send_json(
                writer,
                503,
                "Service Unavailable",
                {"error": "no_radio", "message": "No radio configured"},
            )
            return
        caps = self._projected_runtime_capabilities()
        memory = None
        if "memory_read" in caps and isinstance(radio, MemoryReadCapable):
            memory = getattr(self._resolve_profile_if_identified(), "memory", None)
        elif isinstance(radio, MemoryReadCapable):
            # MOR-6205 single-channel probe: a profile with the data to
            # decode one channel answers ``count=1`` without the
            # ``memory_read`` capability (no list sweep, no number-grid
            # change). An unidentified radio stays unsupported, not a 500.
            try:
                profile = self._resolve_profile_if_identified()
            except ValueError:
                profile = None
            memory = getattr(profile, "memory", None)
        if memory is None:
            await self._send_json(
                writer,
                404,
                "Not Found",
                {"error": "unsupported", "message": "Radio has no memory listing"},
            )
            return
        try:
            group, channels = parse_memory_query(query, memory)
        except ValueError as exc:
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {"error": "bad_request", "message": str(exc)},
            )
            return
        if "memory_read" not in caps and (
            len(channels) != 1 or not layout_decode_available(memory)
        ):
            # No list without the capability: only the single-channel
            # probe a decodable profile answers. A radio with no way to
            # read (no [memory] section, no layout) stays 404 here.
            await self._send_json(
                writer,
                404,
                "Not Found",
                {"error": "unsupported", "message": "Radio has no memory listing"},
            )
            return
        try:
            entries = await radio.read_memory_entries(group, channels)
        except (OSError, RadioConnectionError) as exc:
            await self._send_json(
                writer,
                503,
                "Service Unavailable",
                {"error": "not_connected", "message": str(exc)},
            )
            return
        except (CommandError, RigplaneTimeoutError) as exc:
            await self._send_json(
                writer,
                502,
                "Bad Gateway",
                {"error": "memory_read_failed", "message": str(exc)},
            )
            return
        await self._send_json(writer, 200, "OK", page_payload(memory, group, entries))

    async def _serve_band_plan_layers(self, writer: asyncio.StreamWriter) -> None:
        """GET /api/v1/band-plan/layers"""
        layers = self._band_plan.get_layers()

        # Add pseudo-layer for EiBi overlay (even if not loaded yet)
        layers.append(
            {
                "name": "EiBi (live)",
                "layer": "broadcast-eibi",
                "priority": 5,
                "file": "sked-*.csv",
                "source": "http://www.eibispace.de/dx/",
                "region": "",
                "updated": self._eibi.last_updated or "",
            }
        )

        # Sort by priority desc
        layers = sorted(layers, key=lambda layer: -layer.get("priority", 0))

        body = json.dumps({"layers": layers}, separators=(",", ":")).encode()
        await _send_response(
            writer, 200, "OK", body, {"Content-Type": "application/json"}
        )

    async def _serve_band_plan_config(self, writer: asyncio.StreamWriter) -> None:
        """GET /api/v1/band-plan/config"""
        body = json.dumps(
            {
                "region": self._band_plan.region,
                "requestedRegion": self._band_plan.requested_region,
                "fallbackReason": self._band_plan.region_fallback_reason,
                "availableRegions": ["US", "IARU-R1", "IARU-R2", "IARU-R3"],
            },
            separators=(",", ":"),
        ).encode()
        await _send_response(
            writer, 200, "OK", body, {"Content-Type": "application/json"}
        )

    async def _handle_band_plan_config(
        self,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None = None,
        reader: asyncio.StreamReader | None = None,
    ) -> None:
        """POST /api/v1/band-plan/config — update region, reload band plans."""
        try:
            body_bytes = b""
            if reader is not None:
                cl = int((headers or {}).get("content-length", "0"))
                if cl > 0:
                    read_result = await _read_capped_body(reader, cl)
                    if read_result is None:
                        err = json.dumps(
                            {"error": "request_too_large"},
                            separators=(",", ":"),
                        ).encode()
                        await _send_response(
                            writer,
                            413,
                            "Content Too Large",
                            err,
                            {"Content-Type": "application/json"},
                        )
                        writer.close()
                        return
                    body_bytes = read_result
            if not body_bytes:
                err = json.dumps(
                    {"error": "missing_body"},
                    separators=(",", ":"),
                ).encode()
                await _send_response(
                    writer,
                    400,
                    "Bad Request",
                    err,
                    {"Content-Type": "application/json"},
                )
                return

            payload = json.loads(body_bytes)
            new_region = payload.get("region", "")
            valid_regions = {"US", "IARU-R1", "IARU-R2", "IARU-R3"}
            if new_region not in valid_regions:
                err = json.dumps(
                    {"error": "invalid_region", "valid": sorted(valid_regions)},
                    separators=(",", ":"),
                ).encode()
                await _send_response(
                    writer,
                    400,
                    "Bad Request",
                    err,
                    {"Content-Type": "application/json"},
                )
                return

            # Write config and reload (the registry's own directory: the one
            # production startup loaded from, so the two cannot disagree).
            project_bp = self._band_plan.directory
            if project_bp is None:
                raise RuntimeError("band-plan directory is not configured")
            config_path = project_bp / "_config.toml"
            existing: dict[str, Any] = {}
            if config_path.is_file():
                existing = await asyncio.to_thread(
                    _load_band_plan_config_sync, config_path
                )

            # Write back (simple format — tomli-w not required)
            content = _format_band_plan_config(new_region, existing)
            await asyncio.to_thread(config_path.write_text, content)

            # Reload band plans
            self._band_plan.load(project_bp)
            logger.info("band-plan: region changed to %s, reloaded", new_region)

            body = json.dumps(
                {
                    "status": "ok",
                    "region": self._band_plan.region,
                    "segments": self._band_plan.segment_count,
                },
                separators=(",", ":"),
            ).encode()
            await _send_response(
                writer,
                200,
                "OK",
                body,
                {"Content-Type": "application/json"},
            )
        except Exception as exc:
            logger.exception("band-plan config update failed")
            err = json.dumps(
                {"error": str(exc)},
                separators=(",", ":"),
            ).encode()
            await _send_response(
                writer,
                500,
                "Internal Server Error",
                err,
                {"Content-Type": "application/json"},
            )

    async def _handle_eibi_fetch(
        self,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None = None,
        reader: asyncio.StreamReader | None = None,
    ) -> None:
        """POST /api/v1/eibi/fetch — download and parse EiBi database."""
        try:
            force = False
            if reader is not None:
                cl = int((headers or {}).get("content-length", "0"))
                if cl > 0:
                    read_result = await _read_capped_body(reader, cl)
                    if read_result is None:
                        err = json.dumps(
                            {"error": "request_too_large"},
                            separators=(",", ":"),
                        ).encode()
                        await _send_response(
                            writer,
                            413,
                            "Content Too Large",
                            err,
                            {"Content-Type": "application/json"},
                        )
                        writer.close()
                        return
                    payload = json.loads(read_result)
                    force = payload.get("force", False)

            result = await self._eibi.fetch(force=force)
            body = json.dumps(result, separators=(",", ":")).encode()
            status = 200 if result.get("status") == "ok" else 502
            await _send_response(
                writer,
                status,
                "OK" if status == 200 else "Bad Gateway",
                body,
                {"Content-Type": "application/json"},
            )
        except Exception:
            logger.exception("eibi fetch failed")
            err = json.dumps(
                {"error": "eibi_fetch_failed"},
                separators=(",", ":"),
            ).encode()
            await _send_response(
                writer,
                500,
                "Internal Server Error",
                err,
                {"Content-Type": "application/json"},
            )

    async def _serve_eibi_stations(
        self,
        writer: asyncio.StreamWriter,
        query: dict[str, list[str]],
    ) -> None:
        """GET /api/v1/eibi/stations — paginated station list with filters."""
        if not self._eibi.loaded:
            err = json.dumps(
                {
                    "error": "not_loaded",
                    "message": "EiBi data not loaded. POST /api/v1/eibi/fetch first.",
                },
                separators=(",", ":"),
            ).encode()
            await _send_response(
                writer,
                404,
                "Not Found",
                err,
                {"Content-Type": "application/json"},
            )
            return

        on_air = query.get("on_air", [""])[0].lower() in ("true", "1", "yes")
        band = query.get("band", [None])[0]
        language = query.get("lang", [None])[0] or query.get("language", [None])[0]
        country = query.get("country", [None])[0]
        q = query.get("q", [None])[0] or query.get("query", [None])[0]
        sort = query.get("sort", ["freq"])[0]
        page = int(query.get("page", ["1"])[0])
        limit = min(int(query.get("limit", ["100"])[0]), 500)

        result = self._eibi.get_stations(
            on_air=on_air,
            band=band,
            language=language,
            country=country,
            query=q,
            sort=sort,
            page=page,
            limit=limit,
        )
        body = json.dumps(result, separators=(",", ":")).encode()
        await _send_response(
            writer,
            200,
            "OK",
            body,
            {"Content-Type": "application/json"},
        )

    async def _serve_eibi_segments(
        self,
        writer: asyncio.StreamWriter,
        query: dict[str, list[str]],
    ) -> None:
        """GET /api/v1/eibi/segments — on-air stations as overlay segments."""
        if not self._eibi.loaded:
            body = json.dumps(
                {"segments": []},
                separators=(",", ":"),
            ).encode()
            await _send_response(
                writer,
                200,
                "OK",
                body,
                {"Content-Type": "application/json"},
            )
            return

        start_hz = int(query.get("start", ["0"])[0])
        end_hz = int(query.get("end", ["30000000"])[0])
        on_air = query.get("on_air", ["true"])[0].lower() != "false"

        segments = self._eibi.get_segments(start_hz, end_hz, on_air_only=on_air)
        body = json.dumps(
            {"segments": segments},
            separators=(",", ":"),
        ).encode()
        await _send_response(
            writer,
            200,
            "OK",
            body,
            {"Content-Type": "application/json"},
        )

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        payload: Mapping[str, object],
    ) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode()
        await _send_response(
            writer,
            status,
            reason,
            body,
            {"Content-Type": "application/json"},
        )

    async def _send_controller_error(
        self,
        writer: asyncio.StreamWriter,
        exc: ControllerError,
        *,
        include_ok: bool = False,
    ) -> None:
        """Send a ControllerError refusal using its own HTTP status and code."""
        try:
            reason = HTTPStatus(exc.status).phrase
        except ValueError:
            reason = "Error"
        body: dict[str, Any] = {"error": exc.code, "message": str(exc) or exc.code}
        if include_ok:
            body = {"ok": False, **body}
        await self._send_json(
            writer,
            exc.status,
            reason,
            body,
        )

    async def _read_json_object(
        self,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None,
        reader: asyncio.StreamReader | None,
    ) -> dict[str, Any] | None:
        try:
            content_length = int((headers or {}).get("content-length", "0"))
        except ValueError:
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {
                    "error": "invalid_content_length",
                    "message": "Content-Length must be an integer",
                },
            )
            return None
        if reader is None or content_length <= 0:
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {"error": "missing_body", "message": "JSON request body required"},
            )
            return None
        read_result = await _read_capped_body(reader, content_length)
        if read_result is None:
            await self._send_json(
                writer,
                413,
                "Content Too Large",
                {"error": "request_too_large"},
            )
            writer.close()
            return None
        try:
            payload = json.loads(read_result)
        except json.JSONDecodeError as exc:
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {"error": "invalid_json", "message": str(exc)},
            )
            return None
        if not isinstance(payload, dict):
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {
                    "error": "invalid_request",
                    "message": "JSON body must be an object",
                },
            )
            return None
        return payload

    def _managed_tx_authority(self) -> Any | None:
        port = self._production_managed_tx_port
        authority = None if port is None else getattr(port, "authority", None)
        controller = getattr(self, "_controller", None)
        if isinstance(authority, ManagedTxAuthority) and isinstance(
            controller, ControllerAuthority
        ):
            authority.bind_controller(controller)
        return authority

    def _controller_native_ready(self) -> bool:
        return bool(
            bounded_portaudio_pool.inflight == 0
            and not bounded_portaudio_pool._opens
            and not bounded_portaudio_pool._stops
            and not bounded_portaudio_pool._cleanup_streams
            and not self._controller_audio_cleanup
        )

    def _controller_ready(self) -> bool:
        enforcement_ready = self._controller_enforcement_ready
        if self._radio is not None:
            from .web_startup import _validate_managed_tx  # noqa: TID251

            try:
                port = _validate_managed_tx(self)
            except (AttributeError, RuntimeError, TypeError):
                return False
            enforcement_ready = (
                port is not None
                and getattr(self._radio, "_controller_authority", None)
                is self._controller
            )
        if not enforcement_ready:
            return False
        try:
            authority = self._managed_tx_authority()
        except RuntimeError:
            return False
        return bool(
            self._controller_installed
            and not self._config.read_only
            and not self._stopping
            and self._audio_bridge is None
            and self._controller_native_ready()
            and isinstance(authority, ManagedTxAuthority)
            and authority.controller_quiescent()
            and project_observed_ptt(self.command_state_store.snapshot())
            is ObservedPtt.OFF
            and not any(
                not task.done() for task in self._controller_handler_tasks.values()
            )
        )

    async def _controller_cleanup(self) -> None:
        if self._audio_bridge is not None:
            self._audio_bridge._drop_queued_tx()
        authority = self._managed_tx_authority()
        if authority is None:
            raise ControllerError("controller_not_ready", 503)
        await authority.release_ours()
        tasks = tuple(self._controller_handler_tasks.values())
        if tasks:
            await asyncio.gather(
                *(asyncio.shield(task) for task in tasks), return_exceptions=True
            )

    async def _controller_release_session(self, owner: str) -> None:
        """Release the TX an ended multi-client session holds (MOR-3534)."""
        authority = self._managed_tx_authority()
        if authority is not None:
            await authority.owner_disconnect(owner)

    async def _controller_audio_gate(
        self, ticket: ControllerTicket, source: object
    ) -> bool:
        try:
            self._controller.validate(ticket)
            if not ticket.remote:
                # MOR-3534: while a session holds TX only that session's own
                # audio channel transmits. A sessionless channel is not pinned
                # to its owner, but never feeds a session's transmission.
                held = self._managed_tx_authority()
                if isinstance(held, ManagedTxAuthority) and (
                    held.held_by_other(ticket.tx_owner)
                    if ticket.tx_owner is not None
                    else self._controller.is_session_owner(held.tx_holder_nowait())
                ):
                    return False
                # Annotated local: under the web-scoped mypy run the runtime
                # import resolves to Any (follow_imports = "skip"), and a bare
                # return would trip no-any-return while the value is a real bool.
                gate_open: bool = await tx_gate_open(
                    self._managed_tx_authority(),
                    self.command_state_store,
                    self._controller,
                )
                return gate_open
            authority = self._managed_tx_authority()
            if authority is None:
                return False
            intent = (await authority.snapshot()).state.intent
            return bool(
                intent.kind is ManagedTxIntentKind.PTT
                and intent.owner_token
                and self._controller.audio_matches(ticket, source, intent.owner_token)
            )
        except ControllerError:
            return False

    async def _controller_audio_loss(
        self, ticket: ControllerTicket, source: object
    ) -> None:
        if ticket.remote and self._controller.fence_audio(ticket, source):
            authority = self._managed_tx_authority()
            if authority is not None:
                await authority.release_ours()

    def _controller_track_audio_stop(self, stop: Awaitable[Any]) -> asyncio.Future[Any]:
        """Retain cleanup currency through timeout; a refused close stays blocked."""
        task = asyncio.ensure_future(stop)
        self._controller_audio_cleanup.add(task)

        def settled(done: asyncio.Future[Any]) -> None:
            if (
                not done.cancelled()
                and done.exception() is None
                and (done.result() is None or done.result() is True)
            ):
                self._controller_audio_cleanup.discard(done)
            else:
                self._controller.revoke()

        task.add_done_callback(settled)
        return task

    async def _handle_http_controller(
        self,
        method: str,
        path: str,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None,
        reader: asyncio.StreamReader | None,
    ) -> None:
        allowed = ("POST",) if path.endswith("/mode") else ("GET", "POST", "DELETE")
        if method not in allowed:
            await self._send_json(
                writer, 405, "Method Not Allowed", {"error": "method_not_allowed"}
            )
            return
        # The synthetic WebRTC writer supplies server-owned ingress metadata.
        momentary_only = writer.get_extra_info("rigplane_api_channel") is True
        result: Mapping[str, object]
        try:
            if path.endswith("/mode"):
                peer = writer.get_extra_info("peername")
                if not peer or not ipaddress.ip_address(peer[0]).is_loopback:
                    raise ControllerError("controller_local_required")
            if method == "GET":
                # MOR-5837: a read that presents a key answers for that key. The
                # generation the status reports is no proof of it (the counter
                # starts over after a restart), so a page asking whether the grant
                # it stored is still held gets the refusal for an unknown or ended
                # key here, before it sends that key on an upgrade. The status
                # read shares the liveness check every channel runs.
                key = (headers or {}).get("x-rigplane-controller")
                result = self._controller.status(momentary_only=momentary_only, key=key)
                status = 200
            elif method == "DELETE":
                await self._controller.release(
                    (headers or {}).get("x-rigplane-controller")
                )
                result = self._controller.status(momentary_only=momentary_only)
                status = 200
            else:
                payload = await self._read_json_object(writer, headers, reader)
                if payload is None:
                    return
                field = "mode" if path.endswith("/mode") else "kind"
                if set(payload) != {field} or type(payload[field]) is not str:
                    raise ControllerError("invalid_request", 400)
                if field == "mode":
                    if self._audio_bridge is not None:
                        self._audio_bridge._drop_queued_tx()
                    await self._controller.set_mode(payload[field])
                    result = self._controller.status(momentary_only=momentary_only)
                    status = 200
                else:
                    peer = writer.get_extra_info("peername")
                    result = self._controller.acquire(
                        payload[field], str(peer[0]) if peer else None
                    )
                    status = 201
            await self._send_json(
                writer, status, "Created" if status == 201 else "OK", result
            )
        except (ControllerError, ValueError) as exc:
            status = exc.status if isinstance(exc, ControllerError) else 403
            await self._send_json(
                writer,
                status,
                "Refused",
                {
                    "error": str(exc)
                    if isinstance(exc, ControllerError)
                    else "controller_local_required"
                },
            )

    async def _managed_tx_document(self) -> ManagedTransmitDocument:
        authority = self._managed_tx_authority()
        projection = None if authority is None else await authority.snapshot()
        observed_ptt = project_observed_ptt(self.command_state_store.snapshot())
        return build_managed_tx_view(
            projection,
            observed_ptt,
            sampled_at=datetime.now(UTC),
            tx_readback_supported=(
                "tx_readback" in self._projected_runtime_capabilities()
            ),
        )

    async def current_managed_tx_document(self) -> ManagedTransmitDocument:
        """Connect-time managed-transmit document in the event shape (MOR-4279).

        The same record the ``managed_transmit_changed`` event carries and
        ``GET /api/v1/managed-transmit`` serves; ``ControlHandler`` sends it
        once next to the connect-time state baseline so a fresh client
        needs no initial HTTP fetch. The delivered ``observedPtt`` also
        seeds the change-announcement baseline, so the first physical
        transition after a late connect is announced instead of silently
        swallowed by the first broadcast's seeding.
        """
        document = await self._managed_tx_document()
        if self._last_announced_observed_ptt is None:
            self._last_announced_observed_ptt = ObservedPtt(
                document["txObservation"]["observedPtt"]
            )
        return document

    async def _managed_tx_unavailable(self, writer: asyncio.StreamWriter) -> None:
        await self._send_json(
            writer,
            503,
            "Service Unavailable",
            {
                "error": "managed_tx_unavailable",
                "message": "Managed transmit authority unavailable",
                "code": ManagedTxRefusalReason.AUTHORITY_UNAVAILABLE,
            },
        )

    async def _handle_http_managed_tx(
        self,
        path: str,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None = None,
        reader: asyncio.StreamReader | None = None,
    ) -> None:
        if path == "/api/v1/managed-transmit":
            await self._send_json(writer, 200, "OK", await self._managed_tx_document())
            return

        authority = self._managed_tx_authority()
        if authority is None:
            await self._managed_tx_unavailable(writer)
            return
        payload = await self._read_json_object(writer, headers, reader)
        if payload is None:
            return

        if path == "/api/v1/managed-transmit/command":
            operation = payload.get("operation")
            if (
                set(payload) != {"operation"}
                or type(operation) is not str
                or operation not in {"transmit_on", "force_off"}
            ):
                await self._send_json(
                    writer,
                    400,
                    "Bad Request",
                    {
                        "error": "invalid_request",
                        "message": "operation must be transmit_on or force_off",
                    },
                )
                return
            if operation == "transmit_on" and self._controller.mode == "remote":
                await self._send_json(
                    writer,
                    403,
                    "Forbidden",
                    {
                        "error": "controller_tx_unsupported",
                        "code": ManagedTxRefusalReason.CONTROLLER_REFUSED,
                    },
                )
                return
            if operation == "transmit_on" and self._config.read_only:
                await self._send_json(
                    writer,
                    403,
                    "Forbidden",
                    {
                        "error": "read_only",
                        "message": "Server is in read-only mode",
                        "code": ManagedTxRefusalReason.READ_ONLY,
                    },
                )
                return
            pending_submission: asyncio.Task[Any] | None = None
            refusal_reason = ManagedTxRefusalReason.OTHER
            try:
                if operation == "transmit_on":
                    loop = asyncio.get_running_loop()
                    ready: asyncio.Future[None] = loop.create_future()
                    expires_at = loop.time() + 10.0
                    connection_generation = (
                        self._command_queue.capture_connection_generation()
                    )
                    pending_submission = authority.start_transmit_on_submission(
                        ready=ready,
                        expires_at_monotonic=expires_at,
                    )
                    submission = await self.enqueue_managed_positive_tx(
                        ready=ready,
                        submission=pending_submission,
                        source="http",
                        session_id=None,
                        expires_at_monotonic=expires_at,
                        connection_generation=connection_generation,
                    )
                else:
                    submission = await authority.submit_force_off()
            except RuntimeError:
                await self._managed_tx_unavailable(writer)
                return
            except ControllerError as exc:
                # Controller currency failed after routing (MOR-3534): e.g. ended.
                await self._send_json(
                    writer,
                    exc.status,
                    "Forbidden",
                    {
                        "error": exc.code,
                        "code": ManagedTxRefusalReason.CONTROLLER_REFUSED
                        if exc.code.startswith("controller_")
                        else ManagedTxRefusalReason.OTHER,
                    },
                )
                return
            except CommandError as exc:
                # The queue reports a refused or no-longer-current transmit_on
                # (another owner holds TX, MOR-3534) as a command error.
                submission = None
                if isinstance(exc, ManagedTxActuationRefused):
                    refusal_reason = exc.reason
                if (
                    type(exc) is CommandError
                    and str(exc) == POSITIVE_TX_ADMISSION_REJECTED
                    and pending_submission is not None
                    and pending_submission.done()
                    and not pending_submission.cancelled()
                    and pending_submission.exception() is None
                ):
                    refusal_reason = submission_refusal_reason(
                        pending_submission.result()
                    )
            accepted = submission is not None and submission.outcome.value == "accepted"
            if not accepted and submission is not None:
                refusal_reason = submission_refusal_reason(submission)
            # An offline release is retained for provider rearm, not settled.
            pending = (
                accepted
                and operation == "force_off"
                and getattr(submission, "pending_release", False)
            )
            reply: ManagedTransmitCommandReply = {
                "ok": accepted,
                "operation": "transmit_on"
                if operation == "transmit_on"
                else "force_off",
                "result": "pending"
                if pending
                else "accepted"
                if accepted
                else "rejected",
            }
            if not accepted:
                reply["code"] = refusal_reason
            await self._send_json(
                writer,
                202 if accepted else 409,
                "Accepted" if accepted else "Conflict",
                reply,
            )
            return

        if set(payload) != {"configuredSeconds"}:
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {
                    "error": "invalid_request",
                    "message": "configuredSeconds is required",
                },
            )
            return
        try:
            await authority.set_tot_seconds(payload["configuredSeconds"])
        except ValueError as exc:
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {"error": "invalid_request", "message": str(exc)},
            )
            return
        except OSError:
            await self._send_json(
                writer,
                500,
                "Internal Server Error",
                {
                    "error": "managed_tx_config_error",
                    "message": "Managed transmit TOT configuration could not be saved",
                },
            )
            return
        except RuntimeError:
            await self._managed_tx_unavailable(writer)
            return
        await self._send_json(writer, 200, "OK", await self._managed_tx_document())

    def _control_handler_for(self, *, server: Any | None = None) -> ControlHandler:
        return ControlHandler(
            None,  # type: ignore[arg-type]
            self._radio,
            __version__,
            self._config.radio_model,
            server=server if server is not None else self,
            read_only=self._config.read_only,
            managed_tx_authority=self._managed_tx_authority(),
        )

    def note_received_work(self, key: object) -> ReceivedWork:
        """Judge a request that arrives now from the controller session ``key``."""
        authority = self._managed_tx_authority()
        controller = getattr(self, "_controller", None)
        in_doubt = False
        if key is not None and isinstance(controller, ControllerAuthority):
            # A key that names no session is refused by the controller gate.
            with contextlib.suppress(ControllerError):
                in_doubt = controller.link_in_doubt(controller.credential(key))
        return ReceivedWork(
            authority.receive_work()
            if isinstance(authority, ManagedTxAuthority)
            else None,
            in_doubt,
        )

    async def _handle_http_commands(
        self,
        path: str,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None = None,
        reader: asyncio.StreamReader | None = None,
    ) -> None:
        """Handle POST /api/v1/commands and /api/v1/commands/batch."""
        if self._radio is None and path != "/api/v1/commands/batch":
            await self._send_json(
                writer,
                503,
                "Service Unavailable",
                {"error": "no_radio", "message": "No radio configured"},
            )
            return

        payload = await self._read_json_object(writer, headers, reader)
        if payload is None:
            return

        if path == "/api/v1/commands":
            await self._handle_http_single_command(writer, payload)
            return
        if path == "/api/v1/commands/batch":
            if self._radio is None:
                raw_steps = payload.get("steps")
                is_transaction_only_batch = (
                    isinstance(raw_steps, list)
                    and bool(raw_steps)
                    and all(
                        self._is_http_batch_transaction_step(step) for step in raw_steps
                    )
                )
                if not is_transaction_only_batch:
                    await self._send_json(
                        writer,
                        503,
                        "Service Unavailable",
                        {"error": "no_radio", "message": "No radio configured"},
                    )
                    return
            await self._handle_http_command_batch(writer, payload)
            return

        await _send_response(writer, 404, "Not Found", b"", {})

    @staticmethod
    def _parse_civ_byte(value: Any, name: str, *, required: bool = True) -> int | None:
        if value is None:
            if required:
                raise ValueError(f"missing required '{name}' parameter")
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} must be an integer byte")
        parsed = int(value)
        if not 0 <= parsed <= 0xFF:
            raise ValueError(f"{name} must be 0-255, got {parsed}")
        return parsed

    @staticmethod
    def _parse_civ_hex_data(value: Any) -> bytes:
        if value is None:
            return b""
        if not isinstance(value, str):
            raise ValueError("data must be a hex string")
        if len(value) % 2 != 0:
            raise ValueError("data must be an even-length hex string")
        if any(ch not in "0123456789abcdefABCDEF" for ch in value):
            raise ValueError("data must be a compact hex string")
        return bytes.fromhex(value)

    @staticmethod
    def _parse_civ_transaction_timeout(value: Any) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError("timeout_ms must be a positive finite number")
        timeout_ms = float(value)
        if not math.isfinite(timeout_ms):
            raise ValueError("timeout_ms must be a positive finite number")
        if timeout_ms <= 0:
            raise ValueError("timeout_ms must be positive")
        return timeout_ms / 1000.0

    @staticmethod
    def _serialize_civ_transaction_result(result: Any) -> dict[str, Any]:
        frame = getattr(result, "frame", None)
        frame_bytes = getattr(result, "frame_bytes", None)
        if frame is None:
            return {
                "frame": None,
                "command": None,
                "sub": None,
                "data": None,
            }
        return {
            "frame": frame_bytes.hex().upper() if frame_bytes is not None else None,
            "command": frame.command,
            "sub": frame.sub,
            "data": frame.data.hex().upper(),
        }

    async def _handle_http_civ_transaction(
        self,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None = None,
        reader: asyncio.StreamReader | None = None,
    ) -> None:
        """Handle POST /api/v1/civ/transaction."""
        if self._radio is None:
            await self._send_json(
                writer,
                503,
                "Service Unavailable",
                {"error": "no_radio", "message": "No radio configured"},
            )
            return

        payload = await self._read_json_object(writer, headers, reader)
        if payload is None:
            return

        if self._config.read_only:
            await self._send_json(
                writer,
                403,
                "Forbidden",
                {
                    "error": "read_only",
                    "message": "raw CI-V transactions are disabled in read-only mode",
                },
            )
            return

        if not isinstance(self._radio, CivTransactionCapable):
            await self._send_json(
                writer,
                409,
                "Conflict",
                {
                    "error": "unsupported_command",
                    "message": "active backend does not support raw CI-V transactions",
                },
            )
            return

        try:
            command = self._parse_civ_byte(payload.get("command"), "command")
            sub = self._parse_civ_byte(payload.get("sub"), "sub", required=False)
            data = self._parse_civ_hex_data(payload.get("data", ""))
            raw_expect = payload.get("expect", "data")
            if raw_expect not in ("none", "ack", "data"):
                raise ValueError("expect must be one of: none, ack, data")
            timeout = self._parse_civ_transaction_timeout(payload.get("timeout_ms"))
        except ValueError as exc:
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {"error": "invalid_request", "message": str(exc)},
            )
            return

        try:
            assert command is not None
            service_result = await self._http_command_service.execute(
                command_intent_from_request(
                    "raw_civ_transaction",
                    {
                        "command": command,
                        "sub": sub,
                        "data": data,
                        "expect": raw_expect,
                        "timeout": timeout,
                    },
                    source="http",
                    command_id=None
                    if payload.get("id") is None
                    else str(payload["id"]),
                )
            )
            details = service_result.executor_result.details or {}
            result = details["transaction_result"]
        except TxInterlockRefusal as exc:
            await self._send_json(
                writer,
                403,
                "Forbidden",
                {"error": exc.reason_code, "message": str(exc)},
            )
            return
        except (RigplaneTimeoutError, TimeoutError):
            await self._send_json(
                writer,
                504,
                "Gateway Timeout",
                {
                    "error": "transaction_timeout",
                    "message": "raw CI-V transaction timed out",
                },
            )
            return
        except RuntimeError as exc:
            message = str(exc)
            if "already owned" in message:
                await self._send_json(
                    writer,
                    409,
                    "Conflict",
                    {"error": "civ_owner_conflict", "message": message},
                )
                return
            await self._send_json(
                writer,
                500,
                "Internal Server Error",
                {"error": "transaction_failed", "message": message},
            )
            return
        except ValueError as exc:
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {"error": "invalid_request", "message": str(exc)},
            )
            return

        status = getattr(result, "status", "response")
        response: dict[str, Any] = {
            "ok": status != "nak",
            "status": status,
            "result": self._serialize_civ_transaction_result(result),
        }
        if status == "nak":
            response["error"] = "radio_nak"
        if "id" in payload:
            response["id"] = payload["id"]
        await self._send_json(writer, 200, "OK", response)

    async def _handle_http_single_command(
        self,
        writer: asyncio.StreamWriter,
        payload: dict[str, Any],
    ) -> None:
        raw_name = payload.get("name")
        if not isinstance(raw_name, str) or not raw_name:
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {"error": "invalid_request", "message": "name must be a string"},
            )
            return
        if raw_name not in ControlHandler._COMMANDS:  # noqa: SLF001
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {
                    "error": "unknown_command",
                    "message": f"unknown command: {raw_name!r}",
                },
            )
            return
        raw_params = payload.get("params", {})
        if not isinstance(raw_params, dict):
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {"error": "invalid_request", "message": "params must be an object"},
            )
            return
        try:
            if (
                raw_name in ControlHandler._READ_ONLY_HANDLERS  # noqa: SLF001
                or raw_name == "set_vfo_freq"
            ):
                # Queue-bypass commands (get_*, send_cw_text, ...) execute
                # inline through _enqueue_command and already report their
                # outcome; the batch rejects them, so they keep this path.
                # set_vfo_freq already awaits its own completion (write plus
                # readback under the bound connection generation) inside
                # _enqueue_command, so it keeps this path too — the batch
                # proxy collector cannot supply capture_connection_generation.
                # It is the only such command: managed PTT awaits submission
                # but refuses non-websocket sources, and every other queued
                # command completes on the poller-settled ordered future.
                params = _consume_normalized_level_unit(raw_name, raw_params)
                result = await self._control_handler_for()._enqueue_command(  # noqa: SLF001
                    raw_name,
                    params,
                    command_id=None
                    if payload.get("id") is None
                    else str(payload["id"]),
                    source="http",
                )
            else:
                # Every other command runs the batch step path — prepare,
                # then execute to completion — so the reply reports the
                # poller outcome (409 radio_nak, 504 timeout), not the
                # enqueue ack.
                raw_step: dict[str, Any] = {
                    "name": raw_name,
                    "params": raw_params,
                }
                if "id" in payload:
                    raw_step["id"] = payload["id"]
                step = await self._prepare_http_batch_step(0, raw_step)
                result = await self._execute_http_prepared_step(
                    step, use_executor_details=True
                )
        except TxInterlockRefusal as exc:
            await self._send_json(
                writer,
                403,
                "Forbidden",
                {"error": exc.reason_code, "message": str(exc)},
            )
            return
        except ControllerError as exc:
            await self._send_controller_error(writer, exc, include_ok=True)
            return
        except PermissionError as exc:
            await self._send_json(
                writer,
                403,
                "Forbidden",
                {"error": "read_only", "message": str(exc)},
            )
            return
        except (
            CommandUnsupportedError,
            CommandRejectedError,
            RigplaneTimeoutError,
            TimeoutError,
            CommandError,
        ) as exc:
            code = _command_error_code(exc)
            if code == "command_timeout":
                status, reason = 504, "Gateway Timeout"
            elif isinstance(exc, MemoryStoreRejectedError) or code in {
                "unsupported_command",
                "radio_nak",
                "memory_write_unverified",
                "receiver_not_selected",
            }:
                status, reason = 409, "Conflict"
            else:
                status, reason = 500, "Internal Server Error"
            await self._send_json(
                writer,
                status,
                reason,
                {
                    "ok": False,
                    "error": code,
                    "message": str(exc) or type(exc).__name__,
                },
            )
            return
        except (ValueError, KeyError, TypeError) as exc:
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {"error": "invalid_request", "message": str(exc)},
            )
            return
        except RuntimeError as exc:
            from ..profiles import CwTextSendCancelledError

            message = str(exc)
            if isinstance(exc, CwTextSendCancelledError):
                # MOR-3700: a CW stop or a transmit abort ended the send.
                status, reason, code = (409, "Conflict", "command_cancelled")
            elif command_descriptor(raw_name) is None and "does not support" in message:
                status, reason, code = (409, "Conflict", "unsupported_command")
            else:
                status, reason, code = (500, "Internal Server Error", "command_failed")
            await self._send_json(
                writer,
                status,
                reason,
                {"ok": False, "error": code, "message": message},
            )
            return
        except Exception as exc:
            # The batch's catch-all: a poller failure that is neither a
            # CommandError nor a timeout (e.g. a lost radio link during an
            # identity hold) still answers with the error envelope, never
            # the routing layer's generic 500.
            await self._send_json(
                writer,
                500,
                "Internal Server Error",
                {
                    "ok": False,
                    "error": "command_failed",
                    "message": str(exc) or type(exc).__name__,
                },
            )
            return

        response: dict[str, Any] = {
            "ok": True,
            "name": raw_name,
            "result": result,
        }
        if "id" in payload:
            response["id"] = payload["id"]
        await self._send_json(writer, 200, "OK", response)

    async def _prepare_http_batch_step(
        self,
        index: int,
        raw_step: Any,
    ) -> _HttpBatchStep:
        if not isinstance(raw_step, dict):
            raise _HttpBatchValidationError(
                "invalid_step",
                f"step {index} must be an object",
            )
        raw_name = raw_step.get("name")
        if not isinstance(raw_name, str) or not raw_name:
            raise _HttpBatchValidationError(
                "invalid_step",
                f"step {index} name must be a string",
            )
        raw_params = raw_step.get("params", {})
        if not isinstance(raw_params, dict):
            raise _HttpBatchValidationError(
                "invalid_step",
                f"step {index} params must be an object",
            )
        if raw_name not in ControlHandler._COMMANDS:  # noqa: SLF001
            raise _HttpBatchValidationError(
                "unknown_command",
                f"unknown command: {raw_name!r}",
            )
        if raw_name in ControlHandler._READ_ONLY_HANDLERS:  # noqa: SLF001
            raise _HttpBatchValidationError(
                "unsupported_in_batch",
                f"command {raw_name!r} bypasses the command queue",
            )

        params = _consume_normalized_level_unit(raw_name, raw_params)
        descriptor = command_descriptor(raw_name)
        if descriptor is not None:
            assert self._radio is not None
            intent = prepare_command_intent(
                self._radio,
                raw_name,
                params,
                source="http",
                command_id=(
                    None if raw_step.get("id") is None else str(raw_step["id"])
                ),
            )
            return _HttpBatchStep(
                index=index,
                name=raw_name,
                command=intent,
                result=descriptor.result(intent),
                command_id=intent.id,
                source=intent.source,
                command_service=self.command_service,
            )

        collector = _HttpCommandCollector()
        proxy_server = type(
            "_HttpBatchProxy",
            (),
            {
                "command_queue": collector,
                "command_state_store": self.command_state_store,
                "command_service": self.command_service,
            },
        )()
        result = await self._control_handler_for(server=proxy_server)._enqueue_command(  # noqa: SLF001
            raw_name,
            params,
            source="http",
        )
        if len(collector.commands) != 1:
            raise _HttpBatchValidationError(
                "unsupported_in_batch",
                f"command {raw_name!r} did not produce exactly one queued command",
            )
        entry = collector.entries[0]
        return _HttpBatchStep(
            index=index,
            name=raw_name,
            command=entry.command,
            result=result,
            command_id=entry.command_id,
            source=entry.source,
            command_service=entry.command_service,
        )

    async def _execute_http_prepared_step(
        self,
        step: _HttpBatchStep,
        *,
        use_executor_details: bool = False,
    ) -> dict[str, Any]:
        """Run one prepared HTTP step to completion, batch and single alike.

        Intent steps execute through the shared command service (which waits
        for poller completion itself); queued steps wait on the poller-settled
        ordered future under ``_COMMAND_BATCH_STEP_TIMEOUT``, failing the
        lifecycle on timeout. Returns the step's acknowledgement result —
        or, when *use_executor_details* is set (the single-command path), the
        executor's details, which is the body ``_enqueue_command`` returns
        (the ``admitted_level`` enrichment included).
        """
        if isinstance(step.command, CommandIntent):
            service_result = await self.command_service.execute(step.command)
            if use_executor_details:
                return dict(service_result.executor_result.details or {})
            return step.result
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._command_queue.put_ordered(
            step.command,
            future=future,
            command_id=step.command_id,
            source=step.source,
            command_service=step.command_service,
        )
        try:
            await asyncio.wait_for(future, timeout=_COMMAND_BATCH_STEP_TIMEOUT)
        except (RigplaneTimeoutError, TimeoutError) as exc:
            if step.command_service is not None and step.command_id is not None:
                step.command_service.fail_command(
                    step.command_id,
                    message=str(exc) or type(exc).__name__,
                    timed_out=True,
                    source=step.source,
                )
            raise
        return step.result

    def _prepare_http_batch_transaction_step(
        self,
        index: int,
        raw_step: Any,
    ) -> _HttpBatchTransactionStep:
        if not isinstance(raw_step, dict):
            raise _HttpBatchValidationError(
                "invalid_step",
                f"step {index} must be an object",
            )
        extra_keys = set(raw_step) - _CIV_TRANSACTION_BATCH_STEP_KEYS
        if extra_keys:
            extra = ", ".join(sorted(extra_keys))
            raise _HttpBatchValidationError(
                "invalid_step",
                f"step {index} has unsupported raw CI-V transaction field(s): {extra}",
            )
        try:
            if raw_step.get("type") != _CIV_TRANSACTION_BATCH_STEP_TYPE:
                raise ValueError("type must be raw_civ_transaction")
            command = self._parse_civ_byte(raw_step.get("command"), "command")
            sub = self._parse_civ_byte(raw_step.get("sub"), "sub", required=False)
            data = self._parse_civ_hex_data(raw_step.get("data", ""))
            raw_expect = raw_step.get("expect")
            if raw_expect not in ("none", "ack", "data"):
                raise ValueError("expect must be one of: none, ack, data")
            timeout = self._parse_civ_transaction_timeout(raw_step.get("timeout_ms"))
        except ValueError as exc:
            raise _HttpBatchValidationError("invalid_request", str(exc)) from exc
        assert command is not None
        return _HttpBatchTransactionStep(
            index=index,
            step_id=raw_step.get("id", _MISSING_BATCH_STEP_ID),
            command=command,
            sub=sub,
            data=data,
            expect=raw_expect,
            timeout=timeout if timeout is not None else _COMMAND_BATCH_STEP_TIMEOUT,
        )

    @staticmethod
    def _is_http_batch_transaction_step(raw_step: Any) -> bool:
        return (
            isinstance(raw_step, dict)
            and raw_step.get("type") == _CIV_TRANSACTION_BATCH_STEP_TYPE
        )

    @staticmethod
    def _is_http_batch_typed_step(raw_step: Any) -> bool:
        return (
            isinstance(raw_step, dict) and "type" in raw_step and "name" not in raw_step
        )

    def _failed_transaction_batch_result(
        self,
        step: _HttpBatchTransactionStep,
        *,
        status: str,
        error: str,
        message: str,
        result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        response: dict[str, Any] = {
            "index": step.index,
            "type": _CIV_TRANSACTION_BATCH_STEP_TYPE,
            "ok": False,
            "status": status,
            "error": error,
            "message": message,
        }
        if step.step_id is not _MISSING_BATCH_STEP_ID:
            response["id"] = step.step_id
        if result is not None:
            response["result"] = result
        return response

    async def _execute_http_batch_transaction_step(
        self,
        step: _HttpBatchTransactionStep,
    ) -> dict[str, Any]:
        if self._config.read_only:
            return self._failed_transaction_batch_result(
                step,
                status="read_only",
                error="read_only",
                message="raw CI-V transactions are disabled in read-only mode",
            )
        if self._radio is None:
            return self._failed_transaction_batch_result(
                step,
                status="no_radio",
                error="no_radio",
                message="No radio configured",
            )
        if not isinstance(self._radio, CivTransactionCapable):
            return self._failed_transaction_batch_result(
                step,
                status="unsupported",
                error="unsupported_command",
                message="active backend does not support raw CI-V transactions",
            )

        try:
            service_result = await self._http_command_service.execute(
                command_intent_from_request(
                    "raw_civ_transaction",
                    {
                        "command": step.command,
                        "sub": step.sub,
                        "data": step.data,
                        "expect": step.expect,
                        "timeout": step.timeout,
                    },
                    source="http",
                    command_id=None
                    if step.step_id is _MISSING_BATCH_STEP_ID
                    else str(step.step_id),
                )
            )
            details = service_result.executor_result.details or {}
            result = details["transaction_result"]
        except TxInterlockRefusal as exc:
            return self._failed_transaction_batch_result(
                step,
                status="refused",
                error=exc.reason_code,
                message=str(exc),
            )
        except (RigplaneTimeoutError, TimeoutError):
            return self._failed_transaction_batch_result(
                step,
                status="timed_out",
                error="transaction_timeout",
                message="raw CI-V transaction timed out",
            )
        except RuntimeError as exc:
            message = str(exc)
            if "already owned" in message:
                return self._failed_transaction_batch_result(
                    step,
                    status="owner_conflict",
                    error="civ_owner_conflict",
                    message=message,
                )
            return self._failed_transaction_batch_result(
                step,
                status="failed_execution",
                error="transaction_failed",
                message=message,
            )
        except ValueError as exc:
            return self._failed_transaction_batch_result(
                step,
                status="failed_validation",
                error="invalid_request",
                message=str(exc),
            )

        status = getattr(result, "status", "response")
        response: dict[str, Any] = {
            "index": step.index,
            "type": _CIV_TRANSACTION_BATCH_STEP_TYPE,
            "ok": status != "nak",
            "status": status,
        }
        if step.step_id is not _MISSING_BATCH_STEP_ID:
            response["id"] = step.step_id
        serialized = self._serialize_civ_transaction_result(result)
        if status == "nak":
            response.update(
                {
                    "error": "radio_nak",
                    "message": "radio returned CI-V NAK",
                    "result": serialized,
                }
            )
        else:
            response["result"] = serialized
        return response

    @staticmethod
    def _skipped_batch_result(index: int, name: str | None = None) -> dict[str, Any]:
        result: dict[str, Any] = {
            "index": index,
            "ok": False,
            "status": "skipped",
            "error": "skipped_after_failure",
            "message": "skipped after earlier batch failure",
        }
        if name is not None:
            result["name"] = name
        return result

    @classmethod
    def _skipped_batch_result_for_raw_step(
        cls,
        index: int,
        raw_step: Any,
    ) -> dict[str, Any]:
        if (
            isinstance(raw_step, dict)
            and raw_step.get("type") == _CIV_TRANSACTION_BATCH_STEP_TYPE
        ):
            result = cls._skipped_batch_result(index)
            result["type"] = _CIV_TRANSACTION_BATCH_STEP_TYPE
            if "id" in raw_step:
                result["id"] = raw_step["id"]
            return result
        name = raw_step.get("name") if isinstance(raw_step, dict) else None
        return cls._skipped_batch_result(index, name)

    async def _handle_http_command_batch(
        self,
        writer: asyncio.StreamWriter,
        payload: dict[str, Any],
    ) -> None:
        raw_steps = payload.get("steps")
        if not isinstance(raw_steps, list):
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {"error": "invalid_request", "message": "steps must be a list"},
            )
            return
        if not raw_steps:
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {"error": "invalid_request", "message": "steps must not be empty"},
            )
            return
        if len(raw_steps) > _MAX_COMMAND_BATCH_STEPS:
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {
                    "error": "batch_too_large",
                    "message": f"max {_MAX_COMMAND_BATCH_STEPS} steps supported",
                },
            )
            return

        raw_continue_on_error = payload.get("continue_on_error", False)
        if not isinstance(raw_continue_on_error, bool):
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {
                    "error": "invalid_request",
                    "message": "continue_on_error must be a boolean",
                },
            )
            return
        continue_on_error = raw_continue_on_error
        results: list[dict[str, Any]] = []

        for index, raw_step in enumerate(raw_steps):
            if self._is_http_batch_transaction_step(raw_step):
                try:
                    transaction_step = self._prepare_http_batch_transaction_step(
                        index,
                        raw_step,
                    )
                    transaction_result = (
                        await self._execute_http_batch_transaction_step(
                            transaction_step
                        )
                    )
                except _HttpBatchValidationError as exc:
                    transaction_result = {
                        "index": index,
                        "type": _CIV_TRANSACTION_BATCH_STEP_TYPE,
                        "ok": False,
                        "status": "failed_validation",
                        "error": exc.error,
                        "message": str(exc),
                    }
                    if isinstance(raw_step, dict) and "id" in raw_step:
                        transaction_result["id"] = raw_step["id"]

                results.append(transaction_result)
                if transaction_result.get("ok") is True or continue_on_error:
                    continue
                for skip_index in range(index + 1, len(raw_steps)):
                    results.append(
                        self._skipped_batch_result_for_raw_step(
                            skip_index,
                            raw_steps[skip_index],
                        )
                    )
                await self._send_batch_response(writer, payload, results)
                return

            if self._is_http_batch_typed_step(raw_step):
                raw_type = raw_step.get("type")
                results.append(
                    {
                        "index": index,
                        "ok": False,
                        "status": "failed_validation",
                        "error": "unknown_step_type",
                        "message": f"unknown step type: {raw_type!r}",
                    }
                )
                if continue_on_error:
                    continue
                for skip_index in range(index + 1, len(raw_steps)):
                    results.append(
                        self._skipped_batch_result_for_raw_step(
                            skip_index,
                            raw_steps[skip_index],
                        )
                    )
                await self._send_batch_response(writer, payload, results)
                return

            name = raw_step.get("name") if isinstance(raw_step, dict) else None
            if self._radio is None:
                results.append(
                    {
                        "index": index,
                        "name": name,
                        "ok": False,
                        "status": "no_radio",
                        "error": "no_radio",
                        "message": "No radio configured",
                    }
                )
                if continue_on_error:
                    continue
                for skip_index in range(index + 1, len(raw_steps)):
                    results.append(
                        self._skipped_batch_result_for_raw_step(
                            skip_index,
                            raw_steps[skip_index],
                        )
                    )
                await self._send_batch_response(writer, payload, results)
                return
            try:
                step = await self._prepare_http_batch_step(index, raw_step)
            except TxInterlockRefusal as exc:
                results.append(
                    {
                        "index": index,
                        "name": name,
                        "ok": False,
                        "status": "refused",
                        "error": exc.reason_code,
                        "message": str(exc),
                    }
                )
                step = None
            except MemoryWriteUnverifiedError as exc:
                # MOR-3644: the memory write admission gate fired at prepare.
                results.append(
                    {
                        "index": index,
                        "name": name,
                        "ok": False,
                        "status": "refused",
                        "error": exc.reason_code,
                        "message": str(exc),
                    }
                )
                step = None
            except PermissionError as exc:
                receive_only = (
                    isinstance(exc, ControllerError)
                    and exc.code == RECEIVE_ONLY_REASON_CODE
                )
                results.append(
                    {
                        "index": index,
                        "name": name,
                        "ok": False,
                        "status": "refused" if receive_only else "failed_validation",
                        "error": (
                            RECEIVE_ONLY_REASON_CODE if receive_only else "read_only"
                        ),
                        "message": str(exc),
                    }
                )
                step = None
            except CommandUnsupportedError as exc:
                results.append(
                    {
                        "index": index,
                        "name": name,
                        "ok": False,
                        "status": "failed_validation",
                        "error": "unsupported_command",
                        "message": str(exc),
                    }
                )
                step = None
            except _HttpBatchValidationError as exc:
                results.append(
                    {
                        "index": index,
                        "name": name,
                        "ok": False,
                        "status": "failed_validation",
                        "error": exc.error,
                        "message": str(exc),
                    }
                )
                step = None
            except (ValueError, RuntimeError, KeyError, TypeError) as exc:
                message = str(exc)
                error = (
                    "unsupported_command"
                    if isinstance(name, str)
                    and command_descriptor(name) is None
                    and ("does not support" in message or "not supported" in message)
                    else "invalid_request"
                )
                results.append(
                    {
                        "index": index,
                        "name": name,
                        "ok": False,
                        "status": "failed_validation",
                        "error": error,
                        "message": message,
                    }
                )
                step = None

            if step is None:
                if continue_on_error:
                    continue
                for skip_index in range(index + 1, len(raw_steps)):
                    results.append(
                        self._skipped_batch_result_for_raw_step(
                            skip_index,
                            raw_steps[skip_index],
                        )
                    )
                await self._send_batch_response(writer, payload, results)
                return

            try:
                step_result = await self._execute_http_prepared_step(step)
            except (RigplaneTimeoutError, TimeoutError) as exc:
                results.append(
                    {
                        "index": step.index,
                        "name": step.name,
                        "ok": False,
                        "status": "timed_out",
                        "error": "command_timeout",
                        "message": str(exc) or type(exc).__name__,
                    }
                )
                if not continue_on_error:
                    for skip_index in range(step.index + 1, len(raw_steps)):
                        results.append(
                            self._skipped_batch_result_for_raw_step(
                                skip_index,
                                raw_steps[skip_index],
                            )
                        )
                    await self._send_batch_response(writer, payload, results)
                    return
            except CommandError as exc:
                results.append(
                    {
                        "index": step.index,
                        "name": step.name,
                        "ok": False,
                        "status": "failed_execution",
                        "error": _command_error_code(exc),
                        "message": str(exc) or type(exc).__name__,
                    }
                )
                if not continue_on_error:
                    for skip_index in range(step.index + 1, len(raw_steps)):
                        results.append(
                            self._skipped_batch_result_for_raw_step(
                                skip_index, raw_steps[skip_index]
                            )
                        )
                    await self._send_batch_response(writer, payload, results)
                    return
            except Exception as exc:
                results.append(
                    {
                        "index": step.index,
                        "name": step.name,
                        "ok": False,
                        "status": "failed_execution",
                        "error": "command_failed",
                        "message": str(exc) or type(exc).__name__,
                    }
                )
                if not continue_on_error:
                    for skip_index in range(step.index + 1, len(raw_steps)):
                        results.append(
                            self._skipped_batch_result_for_raw_step(
                                skip_index,
                                raw_steps[skip_index],
                            )
                        )
                    await self._send_batch_response(writer, payload, results)
                    return
            else:
                results.append(
                    {
                        "index": step.index,
                        "name": step.name,
                        "ok": True,
                        "status": "executed",
                        "result": step_result,
                    }
                )

        await self._send_batch_response(writer, payload, results)

    async def _send_batch_response(
        self,
        writer: asyncio.StreamWriter,
        payload: dict[str, Any],
        results: list[dict[str, Any]],
    ) -> None:
        response: dict[str, Any] = {
            "ok": all(result.get("ok") is True for result in results),
            "results": results,
        }
        if "id" in payload:
            response["id"] = payload["id"]
        await self._send_json(writer, 200, "OK", response)

    async def _handle_radio_control(
        self,
        path: str,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None = None,
        reader: asyncio.StreamReader | None = None,
    ) -> None:
        """Handle POST /api/v1/radio/{disconnect,connect,power,cw/send,cw/stop}."""
        radio = self._radio

        async def refuse_while_recovering() -> None:
            # MOR-2876: refuse a power-on while the port has never opened. The
            # recovery loop is retrying it; a failed ``connect()`` would rest
            # the radio DISCONNECTED, which the watchdog never retries.
            await self._send_json(
                writer,
                409,
                "Conflict",
                {
                    "error": "backend_recovering",
                    "message": "backend is already managing radio recovery",
                },
            )

        if radio is None:
            body = json.dumps(
                {"error": "no_radio", "message": "No radio configured"},
                separators=(",", ":"),
            ).encode()
            await _send_response(
                writer,
                503,
                "Service Unavailable",
                body,
                {"Content-Type": "application/json"},
            )
            return

        try:
            if path == "/api/v1/radio/disconnect":
                await radio.disconnect()
                # MOR-2615: a clean operator disconnect ends the provider
                # epoch on the shared store — the same invalidation the
                # fallback-store teardown performs — so TTL-less SETTING
                # and MENU fields cannot stay FRESH past the disconnect.
                self.command_state_store.begin_provider_generation()
                # MOR-3452: mark the intentional disconnect for the runtime.
                self.note_operator_disconnect()
                resp = {"status": "disconnected"}
            elif path == "/api/v1/radio/connect":
                # MOR-3452: the operator asked back in — clear the
                # disconnect mark when the connect starts, not after it
                # returns, so an in-flight or failed connect never reads
                # as an operator disconnect. A later operator disconnect
                # sets the mark again, so the last action still wins.
                wake_recovery = getattr(radio, "wake_recovery", None)
                woken = callable(wake_recovery) and wake_recovery() is True
                if woken or self._control_handler_for()._backend_recovering():  # noqa: SLF001
                    # MOR-6378: the backend is already reconnecting. Never a
                    # refusal and never a second ``connect()`` beside it.
                    self.note_operator_connect()
                    resp = {"status": "reconnecting"}
                else:
                    poller = self._radio_poller
                    generation = (
                        poller._vfo_connection_generation()
                        if isinstance(poller, RadioPoller)
                        else None
                    )
                    await self._operator_connect(radio)
                    if self._served_with_startup_busy_hold:
                        # The stop ended the start-up connect whose late
                        # completion would have run this (MOR-6437).
                        self._spawn(self.finish_startup_busy_hold())
                    elif (
                        isinstance(poller, RadioPoller)
                        and generation != poller._vfo_connection_generation()
                    ):
                        self._on_radio_reconnect()
                    resp = {"status": "connecting"}
            elif path == "/api/v1/radio/power":
                # Read JSON body for power state
                body_bytes = b""
                if reader is not None:
                    cl = int((headers or {}).get("content-length", "0"))
                    if cl > 0:
                        read_result = await _read_capped_body(reader, cl)
                        if read_result is None:
                            err = json.dumps(
                                {"error": "request_too_large"},
                                separators=(",", ":"),
                            ).encode()
                            await _send_response(
                                writer,
                                413,
                                "Content Too Large",
                                err,
                                {"Content-Type": "application/json"},
                            )
                            writer.close()
                            return
                        body_bytes = read_result
                if not body_bytes:
                    err = json.dumps(
                        {
                            "error": "missing_body",
                            "message": "JSON body with 'state' required",
                        },
                        separators=(",", ":"),
                    ).encode()
                    await _send_response(
                        writer,
                        400,
                        "Bad Request",
                        err,
                        {"Content-Type": "application/json"},
                    )
                    return
                payload = json.loads(body_bytes)
                power_state = payload.get("state")
                if power_state not in ("on", "off"):
                    err = json.dumps(
                        {
                            "error": "invalid_state",
                            "message": "state must be 'on' or 'off'",
                        },
                        separators=(",", ":"),
                    ).encode()
                    await _send_response(
                        writer,
                        400,
                        "Bad Request",
                        err,
                        {"Content-Type": "application/json"},
                    )
                    return
                if power_state == "on" and not getattr(
                    radio, "control_connected", False
                ):
                    from .web_startup import _serial_port_unopened  # noqa: TID251

                    # Only while the port has never opened: MOR-2841's silent
                    # radio has opened it, and keeps this reconnect.
                    if _serial_port_unopened(self) and not getattr(
                        radio, "_has_connected_once", False
                    ):
                        await refuse_while_recovering()
                        return
                    # Radio is off → reconnect transport first, then send power-on CI-V
                    logger.info("power-on: radio disconnected, reconnecting first")
                    # MOR-3452: a power-on is an operator connect — clear the
                    # disconnect mark when it starts, as above, so an
                    # in-flight or failed reconnect never reads as operator.
                    try:
                        await self._operator_connect(radio)
                        # Give transport a moment to establish
                        await asyncio.sleep(1.0)
                    except Exception as conn_err:
                        logger.warning("power-on: reconnect failed: %s", conn_err)
                        # Try anyway — some radios accept CI-V on stale transport
                is_on = power_state == "on"
                await self._http_command_service.execute(
                    command_intent_from_request(
                        "set_powerstat",
                        {"on": is_on},
                        source="http",
                        command_id=f"http-power-{time.monotonic_ns()}",
                    )
                )
                resp = {"status": "ok", "power": power_state}
            elif path == "/api/v1/radio/cw/send":
                body_bytes = b""
                if reader is not None:
                    cl = int((headers or {}).get("content-length", "0"))
                    if cl > 0:
                        read_result = await _read_capped_body(reader, cl)
                        if read_result is None:
                            err = json.dumps(
                                {"error": "request_too_large"},
                                separators=(",", ":"),
                            ).encode()
                            await _send_response(
                                writer,
                                413,
                                "Content Too Large",
                                err,
                                {"Content-Type": "application/json"},
                            )
                            writer.close()
                            return
                        body_bytes = read_result
                if not body_bytes:
                    err = json.dumps(
                        {
                            "error": "missing_body",
                            "message": "JSON body with 'text' required",
                        },
                        separators=(",", ":"),
                    ).encode()
                    await _send_response(
                        writer,
                        400,
                        "Bad Request",
                        err,
                        {"Content-Type": "application/json"},
                    )
                    return
                payload = json.loads(body_bytes)
                text = payload.get("text") if isinstance(payload, dict) else None
                if not isinstance(text, str):
                    err = json.dumps(
                        {
                            "error": "invalid_text",
                            "message": "text must be a string",
                        },
                        separators=(",", ":"),
                    ).encode()
                    await _send_response(
                        writer,
                        400,
                        "Bad Request",
                        err,
                        {"Content-Type": "application/json"},
                    )
                    return
                handler = ControlHandler(
                    None,  # type: ignore[arg-type]
                    radio,
                    __version__,
                    self._config.radio_model,
                    server=self,
                    read_only=self._config.read_only,
                    managed_tx_authority=self._managed_tx_authority(),
                    cw_send_ingress=(
                        "api"
                        if writer.get_extra_info("rigplane_api_channel") is True
                        else "http"
                    ),
                )
                resp = await handler._enqueue_command(  # noqa: SLF001
                    "send_cw_text",
                    {"text": text},
                )
            elif path == "/api/v1/radio/cw/stop":
                handler = ControlHandler(
                    None,  # type: ignore[arg-type]
                    radio,
                    __version__,
                    self._config.radio_model,
                    server=self,
                    read_only=self._config.read_only,
                    managed_tx_authority=self._managed_tx_authority(),
                )
                resp = await handler._enqueue_command(  # noqa: SLF001
                    "stop_cw_text",
                    {},
                )
            else:
                await _send_response(writer, 404, "Not Found", b"", {})
                return
        except ControllerError as exc:
            await self._send_controller_error(writer, exc)
            return
        except TxInterlockRefusal as exc:
            # Like the neighbouring command handlers: an interlock
            # refusal (a CW send on a receive-only profile) is a 403
            # with the stable reason, never a 500 command_failed.
            await self._send_json(
                writer,
                403,
                "Forbidden",
                {"error": exc.reason_code, "message": str(exc)},
            )
            return
        except RadioSessionHeldError as exc:
            logger.warning("web: radio control %s refused: %s", path, exc)
            await self._send_json(
                writer,
                409,
                "Conflict",
                {"error": "radio_session_busy", "message": str(exc)},
            )
            return
        except PermissionError as exc:
            await self._send_json(
                writer,
                403,
                "Forbidden",
                {"error": "read_only", "message": str(exc)},
            )
            return
        except ValueError as exc:
            await self._send_json(
                writer,
                400,
                "Bad Request",
                {"error": "invalid_request", "message": str(exc)},
            )
            return
        except RadioSessionBusyError as exc:
            await self._send_json(
                writer,
                409,
                "Conflict",
                {"error": "radio_session_busy", "message": str(exc)},
            )
            return
        except RuntimeError as exc:
            from ..profiles import CwTextSendCancelledError

            message = str(exc)
            if isinstance(exc, CwTextSendCancelledError):
                # MOR-3700: a CW stop or a transmit abort ended the send.
                status, reason, code = (409, "Conflict", "command_cancelled")
            elif "does not support" in message:
                status, reason, code = (409, "Conflict", "unsupported_command")
            else:
                logger.exception("web: radio control %s failed", path)
                status, reason, code = (500, "Internal Server Error", "command_failed")
                message = _sanitize_error_message(exc)
            await self._send_json(
                writer,
                status,
                reason,
                {"error": code, "message": message},
            )
            return
        except Exception as exc:
            logger.exception("web: radio control %s failed", path)
            await self._send_json(
                writer,
                500,
                "Internal Server Error",
                {
                    "error": "command_failed",
                    "message": _sanitize_error_message(exc),
                },
            )
            return

        body = json.dumps(resp, separators=(",", ":")).encode()
        await _send_response(
            writer,
            200,
            "OK",
            body,
            {"Content-Type": "application/json"},
        )

    # ------------------------------------------------------------------
    # Gated WebRTC transport entrypoint (A2.3 / MOR-307)
    # ------------------------------------------------------------------

    def _webrtc_session_manager(self) -> "WebRtcSessionManager":
        """Return the lazily-built WebRTC session manager for this server."""
        if self._webrtc_sessions is None:
            from .transport.webrtc_session import WebRtcSessionManager  # noqa: TID251
            from .transport.ice_gathering import (  # noqa: TID251
                IceGatheringPolicy,
            )

            raw_model = (
                getattr(self._radio, "model", None) if self._radio is not None else None
            )
            model = (
                raw_model if isinstance(raw_model, str) else self._config.radio_model
            )
            self._webrtc_sessions = WebRtcSessionManager(
                self._radio,
                self,
                model,
                gather_policy=IceGatheringPolicy(
                    include_vpn=self._config.webrtc_include_vpn
                ),
            )
        return self._webrtc_sessions

    async def _webrtc_error(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        error: WebRtcRequestError,
    ) -> None:
        """Send one answerer error envelope (the K6 contract)."""
        body = json.dumps(error.to_json(), separators=(",", ":")).encode()
        await _send_response(
            writer, status, reason, body, {"Content-Type": "application/json"}
        )

    async def _webrtc_unavailable(
        self, writer: asyncio.StreamWriter, reason: str
    ) -> None:
        """Send a clean 'unavailable' response without crashing."""
        await self._webrtc_error(
            writer,
            503,
            "Service Unavailable",
            WebRtcRequestError("webrtc_unavailable", reason),
        )

    async def _handle_webrtc_offer(
        self,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None,
        reader: asyncio.StreamReader | None,
    ) -> None:
        """Handle POST /api/v1/transport/webrtc/offer — stateless SDP exchange.

        Gated behind ``WebConfig.webrtc_enabled`` AND the ``[webrtc]`` extra.
        Negotiates a full session: wraps the offerer's control/scope/audio
        DataChannels into the unchanged handlers and returns the answer SDP.
        The body is parsed by :class:`WebRtcOffer` (the public contract).
        """
        if not self._config.webrtc_enabled:
            await self._webrtc_unavailable(
                writer, "WebRTC transport disabled (set webrtc_enabled)."
            )
            return
        if not webrtc_available():
            await self._webrtc_unavailable(
                writer, "WebRTC backend unavailable; install rigplane[webrtc]."
            )
            return

        payload = await self._read_json_body(writer, headers, reader)
        if payload is None:
            return
        try:
            offer = WebRtcOffer.from_json(payload)
        except WebRtcRequestError as exc:
            await self._webrtc_error(writer, 400, "Bad Request", exc)
            return

        from .transport.webrtc_session import WebRtcSessionError  # noqa: TID251

        try:
            # The session outlives this request: negotiate without its ticket
            # and what was judged on its arrival, so no session task ever
            # starts with them.
            with (
                without_controller_ticket(),
                running_received_work(ReceivedWork(None, False)),
            ):
                result = await self._webrtc_session_manager().negotiate(
                    offer.sdp,
                    offer.type,
                    offer.ice_servers,
                    correlation_id=offer.correlation_id,
                )
        except WebRtcSessionError as exc:
            await self._webrtc_error(
                writer, 400, "Bad Request", WebRtcRequestError("sdp_error", str(exc))
            )
            return

        resp_body = json.dumps(result, separators=(",", ":")).encode()
        await _send_response(
            writer, 200, "OK", resp_body, {"Content-Type": "application/json"}
        )

    async def _handle_webrtc_ice(
        self,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None,
        reader: asyncio.StreamReader | None,
    ) -> None:
        """Handle POST /api/v1/transport/webrtc/ice-candidate — ICE trickle.

        Body: ``{"sessionId": <id>, "candidate": {...}}``, parsed by
        :class:`WebRtcIceCandidate`. The candidate dict mirrors the browser
        ``RTCIceCandidateInit`` (``candidate`` string plus ``sdpMid`` /
        ``sdpMLineIndex``). An empty candidate ends gathering.
        """
        if not self._config.webrtc_enabled:
            await self._webrtc_unavailable(
                writer, "WebRTC transport disabled (set webrtc_enabled)."
            )
            return
        if not webrtc_available():
            await self._webrtc_unavailable(
                writer, "WebRTC backend unavailable; install rigplane[webrtc]."
            )
            return

        payload = await self._read_json_body(writer, headers, reader)
        if payload is None:
            return
        try:
            trickle = WebRtcIceCandidate.from_json(payload)
        except WebRtcRequestError as exc:
            await self._webrtc_error(writer, 400, "Bad Request", exc)
            return

        from .transport.webrtc_session import WebRtcSessionError  # noqa: TID251

        try:
            await self._webrtc_session_manager().add_ice_candidate(
                trickle.session_id, trickle.candidate
            )
        except WebRtcSessionError as exc:
            await self._webrtc_error(
                writer, 404, "Not Found", WebRtcRequestError("ice_error", str(exc))
            )
            return

        resp_body = json.dumps({"status": "ok"}, separators=(",", ":")).encode()
        await _send_response(
            writer, 200, "OK", resp_body, {"Content-Type": "application/json"}
        )

    async def _handle_webrtc_close(
        self,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None,
        reader: asyncio.StreamReader | None,
    ) -> None:
        """Handle POST /api/v1/transport/webrtc/close — end live sessions.

        The stop button for already-connected peers (Pro's remote-access
        switch-off): ``{"sessionId": id}`` ends that peer, an absent or
        ``null`` ``sessionId`` ends every live session — both through the
        manager's existing teardown path. Closing when nothing is live is
        a success that closed nothing, and the manager stays usable, so a
        later offer is still answered.
        """
        if not self._config.webrtc_enabled:
            await self._webrtc_unavailable(
                writer, "WebRTC transport disabled (set webrtc_enabled)."
            )
            return
        if not webrtc_available():
            await self._webrtc_unavailable(
                writer, "WebRTC backend unavailable; install rigplane[webrtc]."
            )
            return

        payload = await self._read_json_body(writer, headers, reader)
        if payload is None:
            return
        try:
            close = WebRtcClose.from_json(payload)
        except WebRtcRequestError as exc:
            await self._webrtc_error(writer, 400, "Bad Request", exc)
            return

        from .transport.webrtc_session import WebRtcSessionError  # noqa: TID251

        manager = self._webrtc_session_manager()
        if close.session_id is None:
            closed = await manager.close_all()
        else:
            try:
                await manager.close_session(close.session_id)
            except WebRtcSessionError as exc:
                await self._webrtc_error(
                    writer,
                    404,
                    "Not Found",
                    WebRtcRequestError("close_error", str(exc)),
                )
                return
            closed = [close.session_id]

        resp_body = json.dumps(
            WebRtcCloseResult(closed=tuple(closed)).to_json(),
            separators=(",", ":"),
        ).encode()
        await _send_response(
            writer, 200, "OK", resp_body, {"Content-Type": "application/json"}
        )

    # ------------------------------------------------------------------
    # Diagnostic upload endpoints (issue #1396)
    # ------------------------------------------------------------------

    def _resolve_diagnostic_dirs(self) -> tuple[pathlib.Path, pathlib.Path]:
        """Resolve config_dir / log_dir for diagnostic bundle generation.

        Uses ``platformdirs`` so the layout matches the always-on
        diagnostic logging (``_logging.py``) and config contributors.
        """
        import platformdirs

        # Defense in depth — already runs at package init via
        # ``configure_diagnostic_logging()``. Idempotent here.
        from rigplane._platformdirs_migration import migrate_legacy_platformdirs

        migrate_legacy_platformdirs()

        config_dir = pathlib.Path(platformdirs.user_config_path("rigplane"))
        from rigplane.diagnostics._log_paths import resolve_core_log_dir

        log_dir = resolve_core_log_dir()
        return config_dir, log_dir

    async def _handle_diagnose_preview(
        self,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None,
        reader: asyncio.StreamReader | None,
    ) -> None:
        """POST /api/v1/diagnose/preview — build a bundle, mint preview/CSRF."""
        from .handlers.diagnostics import _ClientError  # noqa: TID251

        body_dict = await self._read_json_body(writer, headers, reader)
        if body_dict is None:
            return  # response already sent

        config_dir, log_dir = self._resolve_diagnostic_dirs()
        # MOR-5829: the browser input of the last no-frame transmission,
        # read here on the event loop before the bundle builds on a thread.
        broadcaster = getattr(self, "_audio_broadcaster", None)
        browser_tx_input = (
            broadcaster.tx_no_frames_input()
            if isinstance(broadcaster, AudioBroadcaster)
            else None
        )
        # MOR-5849: how the last transmission went, read the same way.
        last_tx_stream = (
            broadcaster.last_tx_stream()
            if isinstance(broadcaster, AudioBroadcaster)
            else None
        )
        try:
            result = await self._diagnostics.handle_preview(
                body_dict,
                self._radio,
                config_dir,
                log_dir,
                scope_pipeline=self._iq_scope_source.pipeline_stats()
                if self._iq_scope_source is not None
                else None,
                browser_tx_input=browser_tx_input,
                last_tx_stream=last_tx_stream,
            )
        except _ClientError as exc:
            await _send_diag_error(writer, exc.status, exc.code, exc.message)
            return
        except Exception as exc:  # noqa: BLE001 — bubble up as 500
            logger.exception("diagnose/preview failed")
            await _send_diag_error(writer, 500, "preview_failed", str(exc))
            return

        body = json.dumps(result, separators=(",", ":")).encode()
        await _send_response(
            writer, 200, "OK", body, {"Content-Type": "application/json"}
        )

    async def _handle_diagnose_send(
        self,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None,
        reader: asyncio.StreamReader | None,
    ) -> None:
        """POST /api/v1/diagnose/send — upload a previewed bundle."""
        from .handlers.diagnostics import _ClientError  # noqa: TID251
        from rigplane.diagnostics import (
            BundleTooLarge,
            DiagnosticUploadError,
            ForbiddenContent,
            MetadataInvalid,
            NetworkError,
            RateLimited,
            UploadFailed,
        )

        csrf = (headers or {}).get("x-diagnostic-csrf", "")

        body_dict = await self._read_json_body(writer, headers, reader)
        if body_dict is None:
            return

        try:
            result = await self._diagnostics.handle_send(body_dict, csrf)
        except _ClientError as exc:
            await _send_diag_error(writer, exc.status, exc.code, exc.message)
            return
        except RateLimited as exc:
            await _send_diag_error(
                writer,
                429,
                "rate_limited",
                str(exc),
                extra={"retry_after_seconds": exc.retry_after_seconds},
            )
            return
        except BundleTooLarge as exc:
            await _send_diag_error(writer, 413, "bundle_too_large", str(exc))
            return
        except ForbiddenContent as exc:
            await _send_diag_error(
                writer,
                422,
                "forbidden_content",
                str(exc),
                extra={"pattern": exc.pattern} if exc.pattern else None,
            )
            return
        except MetadataInvalid as exc:
            await _send_diag_error(
                writer,
                400,
                "metadata_invalid",
                str(exc),
                extra={"field": exc.field} if exc.field else None,
            )
            return
        except NetworkError as exc:
            await _send_diag_error(writer, 502, "network_error", str(exc))
            return
        except UploadFailed as exc:
            await _send_diag_error(
                writer,
                502,
                "upload_failed",
                str(exc),
                extra={"upstream_status": exc.status},
            )
            return
        except DiagnosticUploadError as exc:
            await _send_diag_error(writer, 502, "upload_failed", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("diagnose/send failed")
            await _send_diag_error(writer, 500, "send_failed", str(exc))
            return

        body = json.dumps(result, separators=(",", ":")).encode()
        await _send_response(
            writer, 200, "OK", body, {"Content-Type": "application/json"}
        )

    async def _handle_diagnose_save(
        self,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None,
        reader: asyncio.StreamReader | None,
    ) -> None:
        """POST /api/v1/diagnose/save — return the bundle as a download."""
        from .handlers.diagnostics import _ClientError  # noqa: TID251

        csrf = (headers or {}).get("x-diagnostic-csrf", "")

        body_dict = await self._read_json_body(writer, headers, reader)
        if body_dict is None:
            return

        try:
            zip_bytes, filename = await self._diagnostics.handle_save(body_dict, csrf)
        except _ClientError as exc:
            await _send_diag_error(writer, exc.status, exc.code, exc.message)
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("diagnose/save failed")
            await _send_diag_error(writer, 500, "save_failed", str(exc))
            return

        await _send_response(
            writer,
            200,
            "OK",
            zip_bytes,
            {
                "Content-Type": "application/zip",
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )

    async def _handle_diagnose_delete(
        self,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None,
        preview_id: str,
    ) -> None:
        """DELETE /api/v1/diagnose/preview/<preview_id>."""
        from .handlers.diagnostics import _ClientError  # noqa: TID251

        csrf = (headers or {}).get("x-diagnostic-csrf", "")
        if not preview_id:
            await _send_diag_error(
                writer, 400, "preview_missing", "preview_id required"
            )
            return

        try:
            await self._diagnostics.handle_delete(preview_id, csrf)
        except _ClientError as exc:
            await _send_diag_error(writer, exc.status, exc.code, exc.message)
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("diagnose/delete failed")
            await _send_diag_error(writer, 500, "delete_failed", str(exc))
            return
        await _send_response(writer, 204, "No Content", b"", {})

    async def _read_json_body(
        self,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None,
        reader: asyncio.StreamReader | None,
    ) -> dict[str, Any] | None:
        """Read a JSON object body; send an error response and return ``None`` on failure."""
        cl_str = (headers or {}).get("content-length", "0")
        try:
            cl = int(cl_str)
        except ValueError:
            cl = 0
        body_bytes = b""
        if reader is not None and cl > 0:
            read_result = await _read_capped_body(reader, cl)
            if read_result is None:
                await _send_diag_error(
                    writer, 413, "request_too_large", "request body too large"
                )
                writer.close()
                return None
            body_bytes = read_result
        if not body_bytes:
            return {}
        try:
            payload = json.loads(body_bytes)
        except (json.JSONDecodeError, ValueError) as exc:
            await _send_diag_error(writer, 400, "invalid_json", str(exc))
            return None
        if not isinstance(payload, dict):
            await _send_diag_error(writer, 400, "invalid_body", "JSON object required")
            return None
        return payload

    async def _handle_bridge(
        self,
        method: str,
        writer: asyncio.StreamWriter,
        headers: dict[str, str] | None = None,
        reader: asyncio.StreamReader | None = None,
    ) -> None:
        """Handle bridge status, lifecycle, and dynamic gain updates."""
        if method == "GET":
            stats = self.audio_bridge_stats
            bridge = self._audio_bridge
            body = json.dumps(
                {
                    "running": stats is not None and stats.get("running", False),
                    "inputGainDb": bridge.input_gain_db if bridge is not None else 0.0,
                    "outputGainDb": (
                        bridge.output_gain_db if bridge is not None else 0.0
                    ),
                    "direction": bridge.direction if bridge is not None else None,
                    **(stats or {}),
                },
                separators=(",", ":"),
            ).encode()
            await _send_response(
                writer,
                200,
                "OK",
                body,
                {"Content-Type": "application/json"},
            )
        elif method == "POST":
            try:
                direction = await self.start_audio_bridge()
                body = json.dumps(
                    {"status": "started", "direction": direction},
                    separators=(",", ":"),
                ).encode()
                await _send_response(
                    writer,
                    200,
                    "OK",
                    body,
                    {"Content-Type": "application/json"},
                )
            except Exception as exc:
                body = json.dumps(
                    {"error": str(exc)},
                    separators=(",", ":"),
                ).encode()
                await _send_response(
                    writer,
                    500,
                    "Error",
                    body,
                    {"Content-Type": "application/json"},
                )
        elif method == "PATCH":
            bridge = self._audio_bridge
            if bridge is None or not bridge.running:
                await _send_diag_error(
                    writer,
                    409,
                    "bridge_not_running",
                    "audio bridge must be running to adjust gain",
                )
                return
            payload = await self._read_json_body(writer, headers, reader)
            if payload is None:
                return
            allowed = {"inputGainDb", "outputGainDb"}
            if not payload or set(payload) - allowed:
                await _send_diag_error(
                    writer,
                    400,
                    "invalid_bridge_gain",
                    "inputGainDb or outputGainDb is required",
                )
                return

            gains: dict[str, float] = {}
            for key in allowed & set(payload):
                value = payload[key]
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or abs(value) > sys.float_info.max
                    or not math.isfinite(value)
                ):
                    await _send_diag_error(
                        writer,
                        400,
                        "invalid_bridge_gain",
                        f"{key} must be a finite number",
                    )
                    return
                gains[key] = float(value)

            try:
                self._controller.capture()
            except ControllerError as exc:
                await self._send_json(
                    writer, exc.status, "Forbidden", {"error": exc.code}
                )
                return
            if self._audio_bridge is not bridge or not bridge.running:
                await _send_diag_error(
                    writer,
                    409,
                    "bridge_not_running",
                    "audio bridge must be running to adjust gain",
                )
                return
            bridge.set_gains(
                input_gain_db=gains.get("inputGainDb"),
                output_gain_db=gains.get("outputGainDb"),
            )
            body = json.dumps(
                {
                    "inputGainDb": bridge.input_gain_db,
                    "outputGainDb": bridge.output_gain_db,
                },
                separators=(",", ":"),
            ).encode()
            await _send_response(
                writer,
                200,
                "OK",
                body,
                {"Content-Type": "application/json"},
            )
        elif method == "DELETE":
            await self.stop_audio_bridge()
            body = json.dumps({"status": "stopped"}, separators=(",", ":")).encode()
            await _send_response(
                writer,
                200,
                "OK",
                body,
                {"Content-Type": "application/json"},
            )
        else:
            await _send_response(writer, 405, "Method Not Allowed", b"", {})

    async def _serve_static(self, writer: asyncio.StreamWriter, filename: str) -> None:
        # Prevent path traversal
        static_dir = self._config.static_dir.resolve()
        target = (static_dir / filename).resolve()
        if not target.is_relative_to(static_dir):
            await _send_response(writer, 403, "Forbidden", b"Forbidden", {})
            return

        if not target.exists() or not target.is_file():
            await _send_response(writer, 404, "Not Found", b"Not Found", {})
            return

        try:
            body = target.read_bytes()
        except OSError:
            await _send_response(
                writer, 500, "Internal Server Error", b"Read error", {}
            )
            return

        mime, _ = mimetypes.guess_type(str(target))
        ct = mime or "application/octet-stream"
        # Vite emits content-hashed filenames under assets/, so those are
        # safe to cache forever; everything else (index.html, favicon)
        # keeps non-hashed names and must be revalidated on every load.
        rel = target.relative_to(static_dir)
        if rel.parts and rel.parts[0] == "assets":
            cache = "public, max-age=31536000, immutable"
        else:
            cache = "no-cache, no-store, must-revalidate"
        await _send_response(
            writer,
            200,
            "OK",
            body,
            {
                "Content-Type": ct,
                "Cache-Control": cache,
            },
        )

    # ------------------------------------------------------------------
    # One client-channel attach path (WebSocket + data channels)
    # ------------------------------------------------------------------

    def _resolve_client_ticket(
        self, params: ClientChannelParams, kind: str
    ) -> ControllerTicket | None:
        """Capture or attach the controller ticket for a channel.

        Shared by the WebSocket upgrade (before the 101 response, so a
        refusal stays a JSON error) and the data-channel adapter (a
        refusal closes the channel). Local mode with no key captures the
        ambient sessionless ticket; anywhere else the key attaches
        exactly as the historical upgrade did. The rigctl restriction is
        applied here after both capture and keyed attachment, so every
        transport answers today's pre-upgrade JSON 403 for a sessionless
        rigctl channel. Raises :class:`ControllerError` on refusal.

        The ``api`` channel is the exception: a keyless attach is
        admitted in every mode (it returns ``None`` — the channel holds
        no ticket and every request runs the shared HTTP controller gate
        with its own key), because it is how a browser acquires its
        first key. A keyed ``api`` attach mints one distinct
        non-primary channel ticket per channel with ``channel_ticket``
        — liveness only, no primary/auxiliary side effects — so two
        channels on one key stay independent while session end and peer
        loss fence each like the other channels.
        """
        if kind == "api":
            if params.controller_key is None:
                return None
            return self._controller.channel_ticket(params.controller_key)
        if params.controller_key is None:
            if self._controller.mode != "local":
                raise ControllerError("controller_invalid")
            ticket = self._controller.capture()
        else:
            ticket = self._controller.attach(
                params.controller_key,
                params.controller_role if kind == "control" else "auxiliary",
                f"controller-{time.monotonic_ns()}",
            )
        if kind == "rigctl" and ticket.tx_owner is None:
            # MOR-3536: rigctl lines key as the session the channel
            # joined, so a channel without a multi-client session is
            # refused — whether it captured the ambient sessionless ticket
            # or attached with a key that carries no session. A sessionless
            # rigctld client has the TCP port; this channel exists to tie
            # a remote client's keying to its own session's audio.
            self._controller.detach(ticket)
            raise ControllerError("controller_session_required")
        return ticket

    def _rigctl_webrtc_ready(self) -> bool:
        return (
            self._config.webrtc_enabled
            and not self._config.read_only
            and self._rigctl_channel is not None
            and isinstance(self._managed_tx_authority(), ManagedTxAuthority)
        )

    async def attach_client_channel(
        self,
        conn: Connection,
        kind: ChannelKind,
        params: ClientChannelParams,
        peer: tuple[str, int],
        *,
        transport: TransportKind,
        track_owners: set[str] | None = None,
        on_audio_start: AudioStartHook | None = None,
    ) -> None:
        """Attach one client channel through the single shared mechanism.

        Resolves the controller ticket from ``params``, then serves the
        channel (handler construction, registration, caps, keepalive,
        cleanup) via :meth:`serve_client_channel`. The data-channel
        adapter calls this directly with ``transport="datachannel"``;
        the WebSocket upgrade calls :meth:`_resolve_client_ticket` and
        :meth:`serve_client_channel` with ``transport="ws"`` around the
        101 handshake, which must stay between the refusal decision and
        the first handler byte. A scope/audio data-channel attach is
        acknowledged there with one ``ChannelAttachedAck`` text frame (it
        rides the reliable ``*-text`` companion, so it is never lost);
        control/api and the WebSocket lane never send one. When
        ``track_owners`` is given, the attached session owner is recorded
        in it for the channel's lifetime, so a transport-loss signal can
        fence that session
        through the existing session-loss path. A keyless ``api`` attach
        resolves to no ticket (``None``): nothing is tracked and the
        channel holds no session.
        """
        if (
            kind == "rigctl"
            and transport == "datachannel"
            and not self._rigctl_webrtc_ready()
        ):
            raise ControllerError("rigctl_unavailable")
        ticket = self._resolve_client_ticket(params, kind)
        if (
            track_owners is not None
            and ticket is not None
            and ticket.tx_owner is not None
        ):
            track_owners.add(ticket.tx_owner)
        if transport == "datachannel" and kind in ATTACH_ACK_KINDS and kind != "rigctl":
            # The ack, before the first handler byte (a dead send must
            # not kill the attach).
            try:
                await conn.send_text(ChannelAttachedAck(kind).encode())
            except Exception:
                logger.debug("attach ack send failed on %r", kind, exc_info=True)

        try:
            await self.serve_client_channel(
                conn,
                kind,
                ticket,
                params,
                peer,
                transport=transport,
                on_audio_start=on_audio_start,
            )
        finally:
            if (
                track_owners is not None
                and ticket is not None
                and ticket.tx_owner is not None
            ):
                track_owners.discard(ticket.tx_owner)

    async def serve_client_channel(
        self,
        conn: Connection,
        kind: str,
        ticket: ControllerTicket | None,
        params: ClientChannelParams,
        peer: tuple[str, int],
        *,
        transport: TransportKind,
        on_audio_start: AudioStartHook | None = None,
    ) -> None:
        """Serve one attached channel: handlers, caps, keepalive, cleanup.

        The one mechanism every transport shares. ``kind`` is
        ``control`` / ``scope`` / ``audio`` / ``api`` / ``rigctl``.
        ``ticket`` is ``None`` only for a
        keyless ``api`` attach: that channel holds no session, so it
        skips ticket validation, session abort registration, and the
        ambient bind (every request carries and validates its own key
        through the shared HTTP controller gate instead). ``peer`` is
        the ``(host, port)`` pair the WebSocket lane passes to
        connection tracking; a data-channel peer passes its WebRTC
        session id so each peer scopes its own connection bucket.
        ``transport`` is the adapter-declared ``"ws"`` /
        ``"datachannel"`` tag used for logging and keepalive selection;
        the shared path never branches on the connection's concrete
        type.
        """
        raw_model = (
            getattr(self._radio, "model", None) if self._radio is not None else None
        )
        model = (
            raw_model
            if isinstance(raw_model, str) and raw_model.strip()
            else self._config.radio_model
        )

        handler: Any
        if ticket is None:
            # Only a keyless api attach resolves to no ticket.
            assert kind == "api"
            handler = ApiChannelHandler(conn, self, peer)
        elif kind == "control":
            if ticket.remote:
                self._controller.register_control(ticket)
            handler = ControlHandler(
                conn,
                self._radio,
                __version__,
                model,
                server=self,
                read_only=self._config.read_only,
                managed_tx_authority=self._managed_tx_authority(),
                session_id=ticket.session_id,
                tx_owner=ticket.tx_owner,
                leaf_state_deltas=params.state_delta == 2,
            )
        elif kind == "api":
            handler = ApiChannelHandler(conn, self, peer)
        elif kind == "scope":
            handler = ScopeHandler(conn, server=self)
        elif kind == "audio":
            self._warm_usb_audio_tree()
            audio_source = object()
            handler = AudioHandler(
                conn,
                self._radio,
                self._audio_broadcaster,
                tx_gate=lambda: self._controller_audio_gate(ticket, audio_source),
                controller=self._controller,
                controller_ticket=ticket,
                controller_audio_source=audio_source,
                controller_audio_loss=self._controller_audio_loss,
                controller_track_stop=self._controller_track_audio_stop,
                managed_tx_authority=self._managed_tx_authority(),
                server=self,
                on_audio_start=on_audio_start,
            )
        elif kind == "rigctl":
            owner = ticket.tx_owner
            assert owner is not None  # refused before the upgrade otherwise
            if self._rigctl_channel is None:
                self._controller.detach(ticket)
                await conn.close(1008, "rigctl channel not available")
                return
            handler = RigctlChannelHandler(
                conn,
                self._rigctl_channel,
                owner,
                peer,
                datachannel=transport == "datachannel",
            )
        else:
            self._controller.detach(ticket)
            await conn.close(1008, "unknown channel")
            return

        ip = str(peer[0])
        transport_tag = transport

        # Register with connection manager; evict oldest excess connections.
        # MOR-3534: a session-attached channel counts against its session, not
        # the shared IP. The holder session's channels, and the control channel
        # of a sessionless socket that keyed PTT, are never evicted.
        # A keyless api channel holds no session: it counts against its peer.
        scope = ip if ticket is None or ticket.tx_owner is None else ticket.tx_owner
        managed = self._managed_tx_authority()
        evicted = self._conn_manager.register(
            scope,
            _ATTACH_PATH_FOR_KIND[kind],
            conn,
            owner=(ticket.tx_owner if ticket is not None else None)
            or getattr(handler, "_tx_owner", None),
            holder=managed.tx_holder_nowait()
            if isinstance(managed, ManagedTxAuthority)
            else None,
        )
        for old_conn in evicted:
            logger.info(
                "%s: evicting old connection from %s on %s (per-client limit)",
                transport_tag,
                ip,
                _ATTACH_PATH_FOR_KIND[kind],
            )
            try:
                await old_conn.close(1001, "replaced by newer connection")
            except Exception:
                pass

        logger.info(
            "%s connect: %s %s:%s (active=%d)",
            transport_tag,
            _ATTACH_PATH_FOR_KIND[kind],
            peer[0],
            peer[1],
            len(self._client_tasks),
        )
        if ticket is not None:
            try:
                self._controller.validate(ticket)
            except ControllerError:
                self._controller.detach(ticket)
                self._conn_manager.unregister(scope, _ATTACH_PATH_FOR_KIND[kind], conn)
                conn.abort()
                return
        # WebSocket channels keep their historical ping/pong; data channels
        # have no keepalive task — the controller session watchdog is the
        # one expiry mechanism (it aborts the registered channel).
        keepalive: asyncio.Task[Any] | None = None
        ended: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        if transport == "ws":
            keepalive = asyncio.create_task(
                cast(Any, conn).keepalive_loop(self._config.keepalive_interval)
            )
        if ticket is not None:
            if ticket.tx_owner is not None:
                self._controller.add_channel(ticket, conn.abort)
            if ticket.remote:
                self._controller.add_channel(ticket, conn.abort)
                self._controller_handler_tasks[ticket] = ended
        try:
            if ticket is None or kind == "api":
                # No ambient session on the api channel — keyless or keyed:
                # every request carries and validates its own key through
                # the shared HTTP gate (the session itself holds no
                # ticket: ``negotiate`` drops the offer ticket).
                await handler.run()
            else:
                with self._controller.bind(ticket):
                    await handler.run()
        except Exception as exc:
            logger.debug(
                "%s handler error on %s: %s",
                transport_tag,
                _redact_token_in_path(_ATTACH_PATH_FOR_KIND[kind]),
                exc,
            )
        finally:
            ended.set_result(None)
            if ticket is not None:
                self._controller.detach(ticket)
                self._controller_handler_tasks.pop(ticket, None)
            if keepalive is not None:
                keepalive.cancel()
                try:
                    await keepalive
                except asyncio.CancelledError:
                    pass
            self._conn_manager.unregister(scope, _ATTACH_PATH_FOR_KIND[kind], conn)
            logger.info(
                "%s disconnect: %s %s:%s (active=%d)",
                transport_tag,
                _ATTACH_PATH_FOR_KIND[kind],
                peer[0],
                peer[1],
                len(self._client_tasks) - 1,
            )

    # ------------------------------------------------------------------
    # WebSocket upgrade + routing
    # ------------------------------------------------------------------

    async def _handle_websocket(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        path: str,
        headers: dict[str, str],
        query: dict[str, list[str]] | None = None,
    ) -> None:
        # MOR-2880: refuse foreign Hosts (421) and foreign Origins (403)
        # BEFORE the upgrade handshake — never a loopback exception.
        # The policy lives in rigplane.core.host_guard (shared with the
        # TCI server); the check itself runs in rigplane.ws.
        from ..ws import UpgradeAccept as _UpgradeAccept
        from ..ws import UpgradeDecline as _UpgradeDecline
        from ..ws import check_upgrade_headers as _check_upgrade_headers
        from ..ws import make_upgrade_response as _make_upgrade_response

        def _allow_upgrade(
            request_headers: Mapping[str, str],
        ) -> _UpgradeDecline | None:
            raw_host = request_headers.get("host")
            if not host_header_allowed(raw_host, self._config.allowed_hosts):
                self._log_refused_request("websocket host", path, request_headers)
                return _UpgradeDecline(421, "Misdirected Request", MISDIRECTED_BODY)
            origin = request_headers.get("origin")
            if origin is not None:
                scheme = "https" if self._config.tls else "http"
                if not same_origin_allowed(
                    origin,
                    raw_host,
                    scheme,
                    self._config.allowed_hosts,
                    self._config.trusted_origins,
                ):
                    self._log_refused_request("websocket origin", path, request_headers)
                    return _UpgradeDecline(403, "Forbidden", ORIGIN_FORBIDDEN_BODY)
            return None

        decline = _check_upgrade_headers(headers, allow=_allow_upgrade)
        if decline is not None:
            await _send_response(
                writer,
                decline.status,
                decline.reason,
                decline.body,
                {"Content-Type": "application/json"},
            )
            return

        protocols = [
            part.strip()
            for part in headers.get("sec-websocket-protocol", "").split(",")
            if part.strip().startswith("rigplane-controller-v1.")
        ]
        # Thin adapter: parse the transport framing into ClientChannelParams
        # (exactly the historical rules), then resolve the ticket through
        # the one shared resolver before the 101 response, so a refusal is
        # still a JSON error, never an upgrade. An absent key is
        # represented in the params; the resolver captures the ambient
        # sessionless ticket in local mode and refuses it anywhere else,
        # exactly as the historical upgrade did.
        kind = _WS_KIND_FOR_PATH.get(path, "unknown")
        try:
            params = ClientChannelParams.from_ws(query, protocols, path)
            ticket = self._resolve_client_ticket(params, kind)
        except ControllerError as exc:
            # MOR-5728: a refused upgrade is invisible to the page script (a
            # browser WebSocket reports only an anonymous 1006 close), so the
            # station log — which the support report bundles — is the one
            # place the refusal and its closed code survive.
            self._log_refused_request(f"websocket upgrade ({exc.code})", path, headers)
            await self._send_json(writer, exc.status, "Forbidden", {"error": exc.code})
            return
        selected_protocol = protocols[0] if protocols else ""
        # Key check, accept header and 101 response bytes come from the
        # shared lowest-layer implementation (rigplane.ws).
        upgrade = _make_upgrade_response(headers, protocol=selected_protocol)
        if not isinstance(upgrade, _UpgradeAccept):
            self._controller.detach(ticket)
            await _send_response(
                writer, upgrade.status, upgrade.reason, upgrade.body, {}
            )
            return

        if ticket is not None and ticket.tx_owner is not None:
            task = asyncio.current_task()
            assert task is not None
            if task in self._client_tasks:
                self._client_tasks[task] = ticket.tx_owner
        try:
            writer.write(upgrade.response)
            await writer.drain()
        except BaseException:
            self._controller.detach(ticket)
            raise

        ws = WebSocketConnection(reader, writer, deflate=upgrade.deflate)
        peer = writer.get_extra_info("peername", ("?", 0))
        await self.serve_client_channel(ws, kind, ticket, params, peer, transport="ws")


# ------------------------------------------------------------------
# HTTP response helper
# ------------------------------------------------------------------


async def _send_json(
    writer: asyncio.StreamWriter,
    body: bytes,
    headers: dict[str, str] | None = None,
    *,
    etag: str | None = None,
) -> None:
    """Send a JSON response with optional gzip and ETag support."""
    extra: dict[str, str] = {"Content-Type": "application/json"}
    if etag:
        if_none_match = (headers or {}).get("if-none-match", "")
        if if_none_match == etag:
            await _send_response(writer, 304, "Not Modified", b"", {"ETag": etag})
            return
        extra["ETag"] = etag
    if len(body) > 1024 and "gzip" in (headers or {}).get("accept-encoding", ""):
        body = _gzip.compress(body, compresslevel=1)
        extra["Content-Encoding"] = "gzip"
        extra["Vary"] = "Accept-Encoding"
    await _send_response(writer, 200, "OK", body, extra)


async def _send_diag_error(
    writer: asyncio.StreamWriter,
    status: int,
    code: str,
    message: str,
    *,
    extra: dict[str, Any] | None = None,
) -> None:
    """Send a structured ``{error, message, ...}`` response for diagnostic endpoints."""
    payload: dict[str, Any] = {"error": code, "message": message}
    if extra:
        for k, v in extra.items():
            if v is not None:
                payload[k] = v
    body = json.dumps(payload, separators=(",", ":")).encode()
    reason_map = {
        400: "Bad Request",
        403: "Forbidden",
        404: "Not Found",
        413: "Content Too Large",
        422: "Unprocessable Entity",
        429: "Too Many Requests",
        500: "Internal Server Error",
        502: "Bad Gateway",
        504: "Gateway Timeout",
    }
    reason = reason_map.get(status, "Error")
    await _send_response(
        writer, status, reason, body, {"Content-Type": "application/json"}
    )


_SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        # MOR-2242: the stale-service-worker cleanup runs from the bundle
        # (frontend/src/lib/unregister-stale-service-workers.ts), so
        # script-src needs no inline allowance — a hash pinned against the
        # source cannot match the served page, because the browser hashes
        # the exact bytes between the <script> tags. media-src data: allows
        # the MobileRadioLayout no-sleep data:video/mp4. Both are pinned by
        # tests/test_security_headers.py.
        "default-src 'self' ws: wss:; img-src 'self' data:; "
        "script-src 'self'; "
        "media-src 'self' data:; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com https://cdn.jsdelivr.net"
    ),
}


async def _send_response(
    writer: asyncio.StreamWriter,
    status: int,
    reason: str,
    body: bytes,
    extra_headers: dict[str, str],
) -> None:
    headers = {
        "Content-Length": str(len(body)),
        **_SECURITY_HEADERS,
        **extra_headers,
        # The server closes the socket after every response (see
        # WebServer._handle_connection), so every response must say so;
        # placed last so no caller can override it. MOR-2680.
        "Connection": "close",
    }
    header_lines = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    response = (f"HTTP/1.1 {status} {reason}\r\n{header_lines}\r\n").encode(
        "ascii"
    ) + body
    writer.write(response)
    await writer.drain()


# ------------------------------------------------------------------
# Convenience entry point
# ------------------------------------------------------------------


async def run_web_server(radio: "Radio | None" = None, **kwargs: Any) -> None:
    """Create a :class:`WebServer` from *kwargs* and run it forever.

    Keyword arguments are forwarded to :class:`WebConfig`.

    Example::

        await run_web_server(radio, host="0.0.0.0", port=8080)
    """
    config = WebConfig(**kwargs)
    server = WebServer(radio, config)
    await server.serve_forever()
