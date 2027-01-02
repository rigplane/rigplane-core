"""Stable Web API surface for managed supervisors and Pro clients."""

from __future__ import annotations

from typing import Any, Final, Literal, NotRequired, TypeAlias, TypedDict

from rigplane.core.types import MemoryAddressing
from rigplane.runtime.managed_tx_state import ManagedTxRefusalReason
from rigplane.scope.models import NativeViewMode

SCOPE_SUMMARY_PATH: Final = "/api/v1/scope/summary"

WEB_API_CONTRACT_VERSION: Final[int] = 1

AudioRetryRefusalReason = Literal["unsupported", "not_applicable"]


class UnappliedWritesCapability(TypedDict, total=False):
    """Optional transport-specific write failures in the capabilities body.

    Keys are command names and values explain why their writes do not apply.
    Omission does not establish that other writes work.
    """

    unappliedWrites: dict[str, str]


class FrontPanelVfoChangeCapability(TypedDict, total=False):
    """Optional VFO-link fact in the capabilities body (MOR-4565).

    ``frontPanelVfoChangeUnreported`` is ``True`` only when the profile
    declares ``[vfo].front_panel_vfo_change_by_transport`` ``"unreported"``
    for the live link's control transport: a VFO change made on the radio
    does not reach Core over that link. Omitted when the profile claims
    nothing for the link, which does not mean the radio reports it.
    """

    frontPanelVfoChangeUnreported: bool


class PreampBandGroup(TypedDict):
    """A preamp domain for the half-open frequency range [minHz, maxHz)."""

    group: int
    minHz: int
    maxHz: int
    values: list[int]
    labels: dict[str, str]


class PreampBandGroupsCapability(TypedDict, total=False):
    preBandGroups: list[PreampBandGroup]


class MemoryCapability(TypedDict):
    """``memory`` in the capabilities body: the profile's ``[memory]`` section.

    How the radio's stored memory channels are addressed and where the
    numbered list ends, so a client never assumes a range. ``addressing``
    is ``channel`` (one numbered list), ``group_channel`` (a group and a
    channel) or ``band_channel`` (a band code and a channel).
    ``firstGroup``/``lastGroup`` and ``firstChannel``/``lastChannel`` are
    inclusive. ``recall`` says ``set_memory_mode`` with ``{channel, group}``
    (``group`` within ``firstGroup``..``lastGroup``, the first group on a
    ``channel`` list) recalls that channel; ``{channel}`` alone is the
    older form and is not a recall on every radio. Absent when no profile is resolved or the
    profile declares no ``[memory]`` section.
    """

    addressing: MemoryAddressing
    firstGroup: int
    lastGroup: int
    firstChannel: int
    lastChannel: int
    recall: bool


class AudioRetryResult(TypedDict):
    """Result of the structured ``audio_retry`` command."""

    accepted: bool
    reason: NotRequired[AudioRetryRefusalReason]


AudioTxSource = Literal["microphone"]
"""Marker of ``audio_start direction=tx``: the page's microphone stream.

Absent or any other value keeps the legacy stream, which serves whatever
transmission is keyed while armed."""


def parse_audio_tx_source(msg: dict[str, Any]) -> AudioTxSource | None:
    """Read the ``source`` marker, or ``None`` for the legacy stream."""
    if msg.get("source") == "microphone":
        return "microphone"
    return None


class ScopePeakPayload(TypedDict):
    freq_hz: float
    level_db_over_floor: float
    width_hz: float


class ScopeSummaryPayload(TypedDict):
    source_id: str
    receiver: int | None
    start_hz: float
    end_hz: float
    center_hz: float
    span_hz: float
    mode: NativeViewMode
    frames: int
    age_ms: int
    level_unit: Literal["relative"]
    noise_floor: float | None
    signals_over_6db: int
    signals_over_12db: int
    peaks: list[ScopePeakPayload]
    out_of_range: bool
    marker: int


class HttpEndpoint(TypedDict):
    method: str
    path: str
    purpose: str
    auth: str


class WebSocketRoute(TypedDict):
    path: str
    purpose: str
    auth: str
    availability: str


class ResponseFieldContract(TypedDict):
    required: tuple[str, ...]
    result_values: NotRequired[tuple[str, ...]]
    # Optional-but-stable fields: present only when the active profile
    # declares them (MOR-3694's scope REF range). Listed so the stable
    # surface documents them without demanding them from every radio.
    optional: NotRequired[tuple[str, ...]]


class CivIngressPayload(TypedDict):
    """``GET /api/v1/runtime`` ``civIngress``: inbound CI-V order counters of
    a LAN radio's CI-V transport (MOR-4205), ``null`` without one.

    ``ordered`` is the transport's ``ordered_ingress``; the counters are its
    ``rx_order_stats`` (``rigplane.core.transport.RxOrderStats``).
    """

    ordered: bool
    reordered: int
    duplicate: int
    lost: int
    late: int
    reanchored: int


class ScopeSourceStatsPayload(TypedDict):
    samples_per_second: float | None
    read_gap_max_s: float | None
    overflow_events: int
    time_to_first_sample_s: float | None


class ScopeEnginePlanPayload(TypedDict):
    path: str
    fft_size: int


class ScopeEngineStatsPayload(TypedDict):
    ring_fill: int
    ring_capacity: int
    dropped_blocks: int
    tick_p50_s: float | None
    tick_p95_s: float | None
    tick_max_s: float | None
    late_ticks: int
    frames_rendered: int
    active_plans: list[ScopeEnginePlanPayload]


class ScopePipelinePayload(TypedDict):
    source: ScopeSourceStatsPayload | None
    engine: ScopeEngineStatsPayload | None
    event_loop_lag_max_s: float | None


class RuntimeMeasurementsPayload(TypedDict):
    scopePipeline: NotRequired[ScopePipelinePayload | None]


class ConnectionIdentityRecord(TypedDict):
    """The wire ``connection.identity`` object of ``GET /api/v1/info`` and
    the public state payload (MOR-3071, pushed on the control WS by
    MOR-4279).

    Serialized from the typed :class:`rigplane.core.radio_protocol.
    RadioIdentity` record by ``WebServer._connection_identity_payload`` —
    the one producer both surfaces share. ``expectedModel`` /
    ``answeredModel`` / ``answeredId`` are ``None`` while unknown.
    ``no_response`` also describes loss of replies after verification. In
    that case the answer fields describe the last verified identity and
    ``radioHealth.sinceMs`` in public state gives the age of the health verdict.
    """

    status: Literal[
        "checking", "verified", "identity_mismatch", "no_response", "unverified"
    ]
    expectedModel: str | None
    answeredModel: str | None
    answeredId: str | None


#: The operator's stop of the radio connection (MOR-6437): ``stopped`` — Core
#: does not connect by itself; ``connecting`` — the operator asked again and
#: that one connect is running; ``still_busy`` — the radio refused it as busy
#: and Core is stopped again.
OperatorStop: TypeAlias = Literal["stopped", "connecting", "still_busy"]


class ConnectionSessionRecord(TypedDict):
    """The wire ``connection.session`` object of ``GET /api/v1/info`` and
    the public state payload (MOR-3391 part 2, pushed by MOR-4279).

    Always present: ``busy`` false and ``retryInSeconds`` null outside a
    start-up busy hold. Produced by ``_startup_busy_session_payload`` from
    ``WebServer._startup_busy_hold``. ``operatorStop`` is null while no
    operator stop is in force.
    """

    busy: bool
    retryInSeconds: float | None
    operatorStop: OperatorStop | None


class AudioDeviceCandidateRecord(TypedDict):
    """One offered audio device: of an ``audioReceive`` RX-start failure or
    of the on-demand ``GET /api/v1/audio/candidates`` list (MOR-3883).
    """

    stableId: str
    displayName: str
    direction: str
    hostApi: str
    portAudioIndex: int
    nearRadio: bool


class AudioCandidatesRecord(TypedDict):
    """The wire body of ``GET /api/v1/audio/candidates`` (schema version 1).

    The same candidate records an ``audioReceive`` failure offers
    (MOR-4119), listed at any time for the configured radio. ``source``
    records which path produced the list: ``"usb_topology"`` ranked the
    serial radio's codec endpoints first (``nearRadio``); the English name
    fallback produced ``"name_heuristic"`` (topology missing or late, every
    candidate far).
    """

    schemaVersion: int
    source: Literal["usb_topology", "name_heuristic"]
    candidates: list[AudioDeviceCandidateRecord]


class AudioCandidateSummaryRecord(TypedDict):
    """One device the OS lists for the radio, as an ``audioReceive`` failure
    ``detail`` describes it (MOR-5389).

    Deliberately no stable id, device name or path: those identify a
    machine. ``direction`` is ``capture`` (RX) or ``render`` (TX);
    ``nameClass`` is the class the radio-name heuristic gives the device
    name, from a closed vocabulary.
    """

    direction: str
    hostApi: str
    nearRadio: bool
    nameClass: str


class AudioBusyEndpointRecord(TypedDict):
    """The PortAudio endpoint an in-use refusal opened (MOR-5628): its device
    name and index, as PortAudio lists them."""

    name: str
    portAudioIndex: int


class AudioBusyModeRecord(TypedDict):
    """The capture mode an in-use refusal was asked for and the mode of the
    open that was refused last: ``exclusive-preferred`` tries exclusive first,
    then shared (MOR-5628)."""

    requested: Literal["shared", "exclusive-preferred"]
    failed: Literal["shared", "exclusive"]


class AudioBusyOsErrorRecord(TypedDict):
    """The raw error of the refused open, as PortAudio gave it (MOR-5628):
    a PaErrorCode or the host API's own code (a WASAPI HRESULT) with its
    fixed English text. Absent entirely when no code said "in use": Core
    never invents one."""

    code: int
    text: NotRequired[str]


class AudioBusyHolderRecord(TypedDict):
    """Who holds the endpoint (MOR-5628).

    ``holderClass`` is one of ``self`` (this Core process), ``rigplane``
    (another RigPlane process: a stale Core or a second Pro), ``other``
    (another program) and ``unknown`` (lookup failed, not Windows, or no
    active session found — never guessed); receivers keep a value they do
    not know. ``exe`` is the holder's executable file name and ``pid`` its
    process id, present only when a session was resolved: never a path, never
    a user name. ``pid`` is for local use only: Pro does not forward it to
    Sentry (adviser decision on MOR-5628).
    """

    holderClass: Literal["self", "rigplane", "other", "unknown"]
    exe: NotRequired[str]
    pid: NotRequired[int]


class AudioBusyFactsRecord(TypedDict):
    """What a ``device_in_use`` detail carries about the refusal (MOR-5628);
    these keys are merged into ``AudioStartFailureDetailRecord``."""

    endpoint: AudioBusyEndpointRecord
    mode: AudioBusyModeRecord
    osError: NotRequired[AudioBusyOsErrorRecord]
    holderInfo: AudioBusyHolderRecord


class AudioStartFailureDetailRecord(TypedDict):
    """Why an RX-start failure happened behind its category (MOR-5389).

    ``reason`` is the internal reason: the shared USB pairing rule's own
    refusal, the device selection or stream open behind it, or
    ``unclassified``. Receivers keep a value they do not know.
    ``candidates`` is what the OS lists for the radio, or ``None`` when no
    list was taken. ``pairingCheck`` is an optional machine-readable cause
    for a pairing refusal. ``missingDirection`` (MOR-6241) is the direction
    whose device is missing, ``rx`` or ``tx``, when the refusal is one
    direction's own; absent for every other refusal.

    On ``device_in_use`` only, the keys of :class:`AudioBusyFactsRecord` are
    also present (MOR-5628): ``endpoint``, ``mode``, ``holderInfo`` and, when
    the refusal carried a code, ``osError``. Unlike the rest of the detail,
    this local API (Core to the Pro app) carries the endpoint's name and
    index, and ``osError.text`` quotes PortAudio's error message: the Pro app
    shows the endpoint name to the user, and support needs the raw refusal
    and the holder's class to tell a foreign program from a stale RigPlane
    process (Sentry RIGPLANE-PRO-A2/C1/8Q/AV). ``endpoint.name`` is the label
    PortAudio supplies and can contain operator-entered text; ``osError.text``
    is the error text as reported. Pro forwards the endpoint name, the mode,
    the raw error code, the holder class and the holder's executable name to
    Sentry (adviser decision on MOR-5628). ``holderInfo.pid`` is diagnostic:
    Core exposes it through the status API and the public state stream under
    the listener's existing access rules; Pro never forwards it to Sentry.
    ``candidates`` stays name-free as before.
    """

    reason: str
    candidates: list[AudioCandidateSummaryRecord] | None
    pairingCheck: NotRequired[str]
    missingDirection: NotRequired[Literal["rx", "tx"]]
    treeReadCause: NotRequired[
        Literal["native_pending", "powershell_fallback", "pool_saturated"]
    ]
    treeReadDurationMs: NotRequired[int]
    treeSource: NotRequired[Literal["last_good"]]
    treeAgeMs: NotRequired[int]
    endpoint: NotRequired[AudioBusyEndpointRecord]
    mode: NotRequired[AudioBusyModeRecord]
    osError: NotRequired[AudioBusyOsErrorRecord]
    holderInfo: NotRequired[AudioBusyHolderRecord]


class AudioReceiveFailureRecord(TypedDict):
    """A retained RX-start or RX-restoration failure (schema version 1).

    Every RX-start failure carries ``detail`` (MOR-5389). A failure without
    one omits the key: the producer never sends ``detail: null``, so the
    field is optional, not nullable.
    """

    stage: str
    code: str
    reason: str
    message: NotRequired[str]
    holder: NotRequired[str]
    candidates: NotRequired[list[AudioDeviceCandidateRecord]]
    detail: NotRequired[AudioStartFailureDetailRecord]


class AudioReceiveRecord(TypedDict):
    """The wire ``audioReceive`` object of ``GET /api/v1/info`` and the
    public state payload (pushed on the control WS by MOR-4279).

    Produced by ``AudioBroadcaster.rx_start_status`` — the one producer
    both surfaces share. ``failure`` is ``None`` when no RX-start or
    restoration failure is retained. Exhausted LAN repair uses
    ``stage=rx_recovery``, ``code=core_rx_restore_failed``, and
    ``reason=retries_exhausted`` until fresh RX frames resume.
    """

    schemaVersion: int
    failure: AudioReceiveFailureRecord | None


class DigitalVoiceRecord(TypedDict):
    """The wire ``digitalVoice`` object of ``GET /api/v1/info`` and the
    public state payload (MOR-3139).

    Produced from the one station demodulator: ``enabled``/``receiver``
    say whether the station decoder is switched on and for which
    receiver, the rest is its status (the off-state record — no sync,
    no SNR, no hint, not overloaded — while switched off).
    """

    enabled: bool
    receiver: int
    sync: bool
    snr_db: int | None
    tune_hint: int
    overloaded: bool


class ManagedTxIntentRecord(TypedDict):
    """The ``managedTransmit.intent`` object of the managed-transmit
    document. ``owner`` is present only for a PTT intent."""

    kind: Literal["rx", "transmit", "ptt"]
    owner: NotRequired[str]


class ManagedTxActuationRecord(TypedDict):
    """The ``managedTransmit.lastActuation`` object."""

    operation: str
    result: str
    attemptId: str


class ManagedTxAbortErrorRecord(TypedDict):
    """One ``managedTransmit.abortErrors`` entry."""

    operation: str
    error: str


class ManagedTxTotRecord(TypedDict):
    """The ``managedTransmit.tot`` object."""

    configuredSeconds: float | None
    active: bool
    remainingMs: int | None
    expiresAt: str | None


class ManagedTransmitBlockRecord(TypedDict):
    """The ``managedTransmit`` block of the managed-transmit document.

    ``status`` is ``"unavailable"`` with a ``reason`` when no authority is
    composed; every other key belongs to the ``"available"`` shape.
    """

    status: Literal["available", "unavailable"]
    reason: NotRequired[Literal["authority_not_composed"]]
    intent: NotRequired[ManagedTxIntentRecord]
    releaseRequired: NotRequired[bool]
    lastError: NotRequired[str | None]
    # Notice-only codes, never a failed state: ``radio_not_transmitting``
    # (MOR-5433), ``tx_state_unknown`` (MOR-5433 round 2),
    # ``release_unconfirmed`` (MOR-6189) and
    # ``computer_sound_needs_data_on`` (MOR-4822: the DATA switch for a key
    # carrying the computer's sound failed). A notice survives the release
    # that follows and the next accepted key clears it; receivers tolerate
    # unknown codes as before.
    notice: NotRequired[str | None]
    txReadback: NotRequired[Literal["supported", "unsupported"]]
    lastActuation: NotRequired[ManagedTxActuationRecord | None]
    abortErrors: NotRequired[list[ManagedTxAbortErrorRecord]]
    tot: NotRequired[ManagedTxTotRecord]


class TxObservationRecord(TypedDict):
    """The ``txObservation`` block: the canonical observed-PTT evidence,
    independent of the managed authority (``core.tx_observation``).

    This block keeps exactly its pre-MOR-5433 shape: clients from before
    a server upgrade validate it with an exact key set. The profile-declared
    TX-readback capability (``tx_readback`` tag, derived in
    ``profiles.rig_loader`` from ``[state_acquisition]``) therefore travels
    as ``txReadback`` inside ``managedTransmit`` instead — a radio without
    it reads ``observedPtt: "unknown"`` forever, and every TX surface must
    render its key as unconfirmed rather than "TX".
    """

    observedPtt: Literal["on", "off", "unknown"]


class ManagedTransmitDocument(TypedDict):
    """The wire document of ``GET /api/v1/managed-transmit`` and of the
    control-WS ``managed_transmit_changed`` event (MOR-4279).

    Serialized from the one producer ``WebServer._managed_tx_document``
    (``web/managed_tx_view.py: build_managed_tx_view``); the HTTP endpoint
    and the WS event carry the same record. Timestamps are UTC
    millisecond ISO-8601 strings ending in ``Z``.
    """

    schemaVersion: int
    sampledAt: str
    managedTransmit: ManagedTransmitBlockRecord
    txObservation: TxObservationRecord


class ManagedTransmitCommandReply(TypedDict):
    """Managed command admission body; rejected replies add ``code``.

    The producer vocabulary is ``ManagedTxRefusalReason``. Receivers must
    tolerate unknown codes, display a generic refusal, and retain the raw
    code for support diagnostics. Existing ``result`` values are unchanged.
    """

    ok: bool
    operation: Literal["transmit_on", "force_off"]
    result: Literal["accepted", "pending", "rejected"]
    code: NotRequired[ManagedTxRefusalReason]


STABLE_HTTP_ENDPOINTS: Final[tuple[HttpEndpoint, ...]] = (
    {
        "method": "GET",
        "path": "/healthz",
        "purpose": "process liveness",
        "auth": "none",
    },
    {
        "method": "GET",
        "path": "/readyz",
        "purpose": "station readiness",
        "auth": "none",
    },
    {
        "method": "GET",
        "path": "/api/v1/runtime",
        "purpose": "managed runtime status",
        "auth": "none",
    },
    {
        "method": "GET",
        "path": "/api/v1/station",
        "purpose": "friendly station-server status",
        "auth": "none",
    },
    {
        "method": "GET",
        "path": "/api/v1/info",
        "purpose": "runtime model and capability summary",
        "auth": "none",
    },
    {
        "method": "GET",
        "path": "/api/v1/state",
        "purpose": "canonical station state snapshot",
        "auth": "none",
    },
    {
        "method": "GET",
        "path": "/api/v1/capabilities",
        "purpose": "profile-backed capability matrix",
        "auth": "none",
    },
    {
        "method": "GET",
        "path": SCOPE_SUMMARY_PATH,
        "purpose": "compact numeric summary of fresh native scope frames",
        "auth": "none",
    },
    {
        "method": "GET",
        "path": "/api/v1/audio/analysis",
        "purpose": "audio analyzer snapshot when active",
        "auth": "none",
    },
    {
        "method": "GET",
        "path": "/api/v1/audio/candidates",
        "purpose": "on-demand USB audio device candidates for the configured radio",
        "auth": "none",
    },
    {
        "method": "GET",
        "path": "/api/v1/managed-transmit",
        "purpose": "managed transmit authority snapshot",
        "auth": "none",
    },
    {
        "method": "POST",
        "path": "/api/v1/managed-transmit/command",
        "purpose": "submit latched transmit or force-off intent",
        "auth": "none",
    },
    {
        "method": "PUT",
        "path": "/api/v1/managed-transmit/tot",
        "purpose": "update managed transmit time-out",
        "auth": "none",
    },
    {
        "method": "GET",
        "path": "/api/v1/bridge",
        "purpose": "audio bridge status",
        "auth": "none",
    },
    {
        "method": "POST",
        "path": "/api/v1/bridge",
        "purpose": "start audio bridge",
        "auth": "none",
    },
    {
        "method": "PATCH",
        "path": "/api/v1/bridge",
        "purpose": "adjust running audio bridge gains",
        "auth": "none",
    },
    {
        "method": "DELETE",
        "path": "/api/v1/bridge",
        "purpose": "stop audio bridge",
        "auth": "none",
    },
    {
        "method": "POST",
        "path": "/api/v1/commands",
        "purpose": "enqueue one structured radio command",
        "auth": "none",
    },
    {
        "method": "POST",
        "path": "/api/v1/commands/batch",
        "purpose": "apply ordered stateless radio command batch",
        "auth": "none",
    },
)

STABLE_WEBSOCKET_ROUTES: Final[tuple[WebSocketRoute, ...]] = (
    {
        "path": "/api/v1/ws",
        "purpose": "control events and commands",
        "auth": "none",
        "availability": "always",
    },
    {
        "path": "/api/v1/scope",
        "purpose": "hardware or audio FFT spectrum stream",
        "auth": "none",
        "availability": "when scope or audio FFT is available",
    },
    {
        "path": "/api/v1/audio",
        "purpose": "audio control and media frames",
        "auth": "none",
        "availability": "when radio/audio backend supports audio",
    },
)

RESPONSE_FIELD_CONTRACTS: Final[dict[str, ResponseFieldContract]] = {
    SCOPE_SUMMARY_PATH: {"required": tuple(ScopeSummaryPayload.__annotations__)},
    "/healthz": {"required": ("status", "pid", "version")},
    "/readyz": {"required": ("status", "radioReady")},
    "/api/v1/runtime": {
        "required": (
            "pid",
            "uptimeSeconds",
            "version",
            "bind",
            "logPath",
            "authRequired",
            "backend",
            "radio",
            "station",
            "rigctld",
            "bridge",
            "process",
            "lastError",
            # MOR-4205: ``CivIngressPayload`` or null.
            "civIngress",
        ),
        "optional": ("scopePipeline",),
    },
    "/api/v1/station": {
        "required": (
            "schema",
            "service",
            "kind",
            "version",
            "displayName",
            "baseUrl",
            "healthUrl",
            "readinessUrl",
            "runtimeUrl",
            "station",
            "radio",
        )
    },
    "/api/v1/info": {
        "required": (
            "server",
            "version",
            "proto",
            "radio",
            "model",
            "capabilities",
            "connection",
        )
    },
    "/api/v1/state": {"required": ("revision", "updatedAt")},
    "/api/v1/capabilities": {
        "required": (
            "model",
            "capabilities",
            "receivers",
            "modes",
            "modeFamilies",
            "filters",
            "audioConfig",
            "webrtc",
            "cwText",
        ),
        # MOR-3694: the profile's declared `[scope]` REF range, snake_case
        # as in the profile. Present only when the active profile declares
        # it; clients fail closed (disable REF stepping) without it.
        # MOR-5860: the profile's `[memory]` section, present only when the
        # profile declares it; clients fail closed (no channel stepping)
        # without it.
        "optional": (
            "ref_min_db",
            "ref_max_db",
            "ref_step_db",
            "unappliedWrites",
            "rttyTones",
            "preBandGroups",
            "memory",
            # MOR-4565: present only when the profile declares that the live
            # link does not report a VFO change made on the radio.
            "frontPanelVfoChangeUnreported",
            # MOR-7261: whether the radio can be told to use VFO A or VFO B.
            # Absent when no profile is resolved and no provider answers.
            "vfoSelect",
        ),
    },
    "/api/v1/managed-transmit": {
        "required": (
            "schemaVersion",
            "sampledAt",
            "managedTransmit",
            "txObservation",
        )
    },
    "/api/v1/managed-transmit/command": {
        "required": ("ok", "operation", "result"),
        # HTTP 202 pending retains force_off debt until a provider rearms.
        "result_values": ("accepted", "pending", "rejected"),
        "optional": ("code",),
    },
    "/api/v1/managed-transmit/tot": {
        "required": (
            "schemaVersion",
            "sampledAt",
            "managedTransmit",
            "txObservation",
        )
    },
    "/api/v1/commands": {"required": ("ok", "name", "result")},
    "/api/v1/commands/batch": {"required": ("ok", "results")},
}
