// BEGIN GENERATED — do not edit by hand (scripts/gen_state_types.py)
// This block is generated from the pydantic schema in
// src/rigplane/web/state_schema.py (the public state-payload contract,
// MOR-881). Regenerate with `python scripts/gen_state_types.py`; the CI
// state-types-gate fails on drift. Edit the pydantic model, not this block.

/**
 * The full public radio-state payload (server-sent portion).
 *
 * Excludes the client-only ``meterSource`` (never server-sent) and the
 * frontend-only ``UiState`` / ``PendingCommand`` types (MOR-881).
 * Leaves with a ``fieldStatus`` entry publish ``null`` while unobserved
 * and keep their value when stale; ``txTarget`` excepted — it encodes
 * absence in-band (an unknown-status object), not as null (MOR-2513;
 * pinned by ``tests/web/test_state_schema_conformance.py::
 * test_snapshot_path_unobserved_null_leaves_conform``).
 */
export interface ServerStatePublic {
  revision: number;
  stateRevision: number;
  freshnessRevision: number;
  observationSeq: number;
  healthRevision?: number;
  updatedAt: string;
  stateContractVersion?: 1;
  providerGeneration?: number;
  radioOwnedModes?: RadioOwnedModePublic[];
  active: ("MAIN" | "SUB") | null;
  powerOn?: boolean | null;
  ptt: boolean | null;
  powerLevel?: number | null;
  split: boolean | null;
  dualWatch: boolean | null;
  scanning?: boolean | null;
  scanType?: number | null;
  scanResumeMode?: number | null;
  tuningStep?: number | null;
  overflow?: boolean | null;
  tunerStatus: number | null;
  ritFreq?: number | null;
  ritOn?: boolean | null;
  ritTx?: boolean | null;
  compMeter?: number | null;
  vdMeter?: number | null;
  idMeter?: number | null;
  powerMeter?: number | null;
  swrMeter?: number | null;
  alcMeter?: number | null;
  cwPitch?: number | null;
  micGain?: number | null;
  keySpeed?: number | null;
  mainSubTracking?: boolean | null;
  compressorOn?: boolean | null;
  compressorLevel?: number | null;
  monitorOn?: boolean | null;
  breakInDelay?: number | null;
  cwSpot?: boolean | null;
  breakIn?: number | null;
  dialLock?: boolean | null;
  driveGain?: number | null;
  monitorGain?: number | null;
  vfoSelect?: number | null;
  tuningSource?: string | null;
  memoryChannel?: number | null;
  memoryChannelName?: string | null;
  lastCommandedSource?: string | null;
  lastRecalledGroup?: number | null;
  lastRecalledChannel?: number | null;
  yaesu?: {
    [k: string]: number | null;
  } | null;
  voxOn?: boolean | null;
  voxGain?: number | null;
  antiVoxGain?: number | null;
  voxDelay?: number | null;
  ssbTxBandwidth?: number | null;
  refAdjust?: number | null;
  dashRatio?: number | null;
  nbDepth?: number | null;
  nbWidth?: number | null;
  txAntenna?: number | null;
  rxAntenna1?: boolean | null;
  rxAntenna2?: boolean | null;
  dataOffModInput?: number | null;
  data1ModInput?: number | null;
  data2ModInput?: number | null;
  data3ModInput?: number | null;
  txBandEdges?:
    | {
        [k: string]: number;
      }[]
    | null;
  scopeControls?: ScopeControlsPublic;
  txTarget: KnownTxTargetPublic | UnknownTxTargetPublic;
  main: ReceiverStatePublic;
  sub?: ReceiverStatePublic | null;
  connection: ConnectionPublic;
  radioDetail?: RadioDetailPublic;
  radioHealth?: RadioHealthPublic;
  wsClients?: WsClientsPublic;
  monitorMute?: MonitorMutePublic | null;
  sdr?: SdrStatusPublic | null;
  audioReceive?: AudioReceivePublic | null;
  digitalVoice?: DigitalVoicePublic | null;
  fieldStatus?: {
    [k: string]: FieldStatusPublic;
  };
  publicStateSeq?: number;
}
export interface RadioOwnedModePublic {
  id: string;
  label: string;
  scope: string;
  activity: string;
  certainty: string | null;
  restrictions: OperatingModeRestrictionPublic[];
  enterCapability: string;
  leaveCapability: string;
  enterInstruction: string;
  enterProvenance: string;
  leaveInstruction: string;
  leaveProvenance: string;
  evidenceRefs: string[];
  evidence: OperatingModeEvidencePublic[];
  message: string | null;
  translationKey: string;
  observation: OperatingModeObservationPublic | null;
  [k: string]: unknown;
}
export interface OperatingModeRestrictionPublic {
  operation: string;
  receiver: string;
  certainty: string;
  [k: string]: unknown;
}
export interface OperatingModeEvidencePublic {
  kind: string;
  commandId: string;
  target: string;
  commandSource: string | null;
  sessionId: string | null;
  observedAtMonotonic: number | null;
  providerGeneration: number | null;
  [k: string]: unknown;
}
export interface OperatingModeObservationPublic {
  source: {
    [k: string]: unknown;
  };
  observedAtMonotonic: number;
  maxAge: number | null;
  quality: string[];
  providerGeneration: number;
  [k: string]: unknown;
}
/**
 * Spectrum-scope control state.
 */
export interface ScopeControlsPublic {
  receiver: number | null;
  dual: boolean | null;
  mode: number | null;
  span: number | null;
  edge: number | null;
  hold: boolean | null;
  refDb: number | null;
  speed: number | null;
  duringTx: boolean | null;
  centerType: number | null;
  vbwNarrow: boolean | null;
  rbw: number | null;
  fixedEdge: FixedEdgePublic | null;
}
/**
 * Scope fixed-edge sub-object.
 */
export interface FixedEdgePublic {
  rangeIndex: number;
  edge: number;
  startHz: number;
  endHz: number;
}
/**
 * Fresh backend-neutral transmit-target identity.
 */
export interface KnownTxTargetPublic {
  status: "known";
  receiver: "MAIN" | "SUB";
  slot: ("A" | "B") | null;
  frequencyHz: number | null;
}
/**
 * Fail-closed transmit target when current identity is unavailable.
 */
export interface UnknownTxTargetPublic {
  status: "unknown";
  reason: "not-observed" | "stale" | "unsupported" | "contradiction";
}
/**
 * Per-receiver (``main`` / ``sub``) public state.
 *
 * Carries BOTH the slot view (``vfoA`` / ``vfoB`` / ``activeSlot``) and the
 * legacy active-slot scalars (``freqHz`` / ``mode`` / ``filter`` /
 * ``dataMode``). The redundancy is intentional back-compat (radio_state.py
 * ``_receiver_to_dict``); the slot view is the canonical source-of-truth and
 * the scalars are derived from ``activeSlot``.
 */
export interface ReceiverStatePublic {
  vfoA?: VfoSlotPublic;
  vfoB?: VfoSlotPublic;
  activeSlot?: string | null;
  unselectedVfo?: VfoSlotPublic | null;
  freqHz: number | null;
  mode: string | null;
  filter: number | null;
  dataMode: number | null;
  filterWidth?: number | null;
  filterWidthRadioDefault?: boolean | null;
  att: number | null;
  preamp: number | null;
  nb: boolean | null;
  nr: boolean | null;
  digisel?: boolean | null;
  ipplus?: boolean | null;
  sMeterSqlOpen?: boolean | null;
  agc?: number | null;
  audioPeakFilter?: number | null;
  autoNotch?: boolean | null;
  manualNotch?: boolean | null;
  twinPeakFilter?: boolean | null;
  filterShape?: number | null;
  agcTimeConstant?: number | null;
  afLevel: number | null;
  rfGain: number | null;
  squelch: number | null;
  sMeter: number | null;
  apfTypeLevel?: number | null;
  apfOn?: boolean | null;
  apfFreq?: number | null;
  nrLevel?: number | null;
  pbtInner?: number | null;
  pbtOuter?: number | null;
  nbLevel?: number | null;
  digiselShift?: number | null;
  afMute?: boolean | null;
  contour?: number | null;
  ifShift?: number | null;
  narrow?: boolean | null;
  manualNotchFreq?: number | null;
  manualNotchWidth?: number | null;
  notchFilter?: number | null;
  repeaterTone?: boolean | null;
  repeaterTsql?: boolean | null;
  toneFreq?: number | null;
  tsqlFreq?: number | null;
  repeaterShift?: number | null;
  repeaterOffsetHz?: number | null;
  toneSquelchType?:
    | (
        | "off"
        | "tone"
        | "tsql"
        | "dtcs"
        | "dtcs_t"
        | "tone_t_dtcs_r"
        | "dtcs_t_tsql_r"
        | "tone_t_tsql_r"
        | "pr_freq"
        | "rev_tone"
      )
    | null;
  dcd?: boolean | null;
}
/**
 * One VFO slot (A or B) within a receiver.
 */
export interface VfoSlotPublic {
  freqHz: number | null;
  mode: string | null;
  filterNum: number | null;
  dataMode: number | null;
}
/**
 * Synthetic connection object injected from the backend connection scalars.
 */
export interface ConnectionPublic {
  rigConnected: boolean;
  radioReady: boolean;
  controlConnected: boolean;
  liveness?: ConnectionLivenessPublic | null;
  identity?: ConnectionIdentityPublic | null;
  session?: ConnectionSessionPublic | null;
}
/**
 * MOR-3845: decode-point radio liveness (additive).
 *
 * ``lastFrameAgeMs`` is computed server-side at payload-build time from
 * the backend's ``last_valid_frame_monotonic`` stamp; ``None`` when the
 * radio has never answered on this connection generation.
 */
export interface ConnectionLivenessPublic {
  lastFrameAgeMs: number | null;
  staleAfterMs: number;
  source: "radio" | "daemon" | "simulator";
}
/**
 * Connect-time radio identity (MOR-3071), served by ``GET
 * /api/v1/info`` and pushed on the control WS inside the state payload's
 * ``connection`` object (MOR-4279).
 *
 * Serialized from ``core/radio_protocol.py: RadioIdentity`` by the one
 * producer ``WebServer._connection_identity_payload``. Optional here:
 * only the web server injects it.
 */
export interface ConnectionIdentityPublic {
  status: "checking" | "verified" | "identity_mismatch" | "no_response" | "unverified";
  expectedModel: string | null;
  answeredModel: string | null;
  answeredId: string | null;
}
/**
 * Start-up busy-session hold state (MOR-3391 part 2), served by
 * ``GET /api/v1/info`` and pushed on the control WS inside the state
 * payload's ``connection`` object (MOR-4279).
 *
 * ``busy`` is false and ``retryInSeconds`` null outside a hold;
 * ``operatorStop`` is null while no operator stop is in force (MOR-6437,
 * ``api_contract.OperatorStop``). Produced by the one producer
 * ``_startup_busy_session_payload``. Optional here: only the web server
 * injects it.
 */
export interface ConnectionSessionPublic {
  busy: boolean;
  retryInSeconds: number | null;
  operatorStop: ("stopped" | "connecting" | "still_busy") | null;
}
/**
 * Radio connection detail. Carries ONLY ``status`` in the state payload.
 *
 * MOR-881 contract correction: the old TS declared a required
 * ``uptimeSeconds`` here, but that field belongs to ``/api/v1/runtime`` and
 * ``/api/v1/radio`` — it is NEVER in the state payload.
 */
export interface RadioDetailPublic {
  status: string;
}
/**
 * Classified server/radio health (``classify_radio_health``).
 */
export interface RadioHealthPublic {
  serverReachable: boolean;
  radioLink: "connected" | "reconnecting" | "disconnected" | "unknown";
  readiness: "ready" | "delayed" | "stalled" | "recovering" | "idle";
  likelyCause:
    | "server_unreachable"
    | "radio_network_lost"
    | "radio_remote_control_unreachable"
    | "radio_not_responding"
    | "radio_powered_off_likely"
    | "radio_not_connected"
    | "radio_session_busy"
    | "operator_disconnected"
    | "unknown";
  sinceMs: number;
  lastError: string | null;
  osError?: SerialOpenOsError | null;
  scopeHidden?: boolean | null;
  scopeHiddenCause?: ("scope_off" | "output_off" | "silent" | "scope_paused") | null;
  scopeFlagReadback?: ScopeFlagReadbackPublic | null;
  reconnectAttempts?: ReconnectAttemptPublic[] | null;
}
export interface SerialOpenOsError {
  kind: "posix" | "win32";
  code: number;
  name: string | null;
}
export interface ScopeFlagReadbackPublic {
  scopeOn: boolean;
  outputOn: boolean;
}
/**
 * One recorded reopen of a serial link (MOR-5664).
 *
 * ``open`` is ``"opened"`` or the closed class token of a failed open
 * (``serial_not_found`` and siblings from ``core.serial_open``); it stays
 * a plain string so receivers tolerate classes a newer Core adds.
 * ``osError`` is present only on a failed open that raised an OS error.
 */
export interface ReconnectAttemptPublic {
  attempt: number;
  atMs: number;
  device: string | null;
  open: string;
  osError?: SerialOpenOsError | null;
}
/**
 * WebSocket client counts per channel.
 */
export interface WsClientsPublic {
  scope: number;
  control: number;
  audio: number;
}
/**
 * Server-owned monitor MUTE (MOR-2583).
 *
 * Process state, not a radio observation: it survives a page reload and a
 * radio reconnect. ``savedAf`` holds the levels unmute restores.
 */
export interface MonitorMutePublic {
  on: boolean;
  savedAf: MonitorMuteSavedAfPublic;
}
/**
 * AF levels monitor MUTE saved, one per receiver the radio has.
 *
 * ``sub`` is absent when the radio has one receiver, matching the
 * top-level ``sub`` rule (MOR-2583).
 */
export interface MonitorMuteSavedAfPublic {
  main?: number | null;
  sub?: number | null;
}
/**
 * Live SDR panadapter status (MOR-3201), injected by the web server
 * into every public state payload; absent on server-less payloads, so
 * the field on :class:`ServerStatePublic` is optional.
 */
export interface SdrStatusPublic {
  state: "disabled" | "starting" | "streaming" | "reconnecting" | "error";
  device: string;
  sampleRateHz: number;
  spanHz: number;
  txFrozen: boolean;
  frequencyInRange?: boolean;
  retuneStatus?: ("retuning" | "timeout") | null;
  overflowCount: number;
  overflowPerMin?: number;
  engineDegraded?: "cpu" | null;
  reasonCode?:
    | "binding_missing"
    | "native_loader_failed"
    | "module_missing"
    | "vendor_api_missing"
    | "vendor_api_unavailable"
    | "remote_connection_refused"
    | "no_device"
    | "device_busy"
    | "invalid_setting"
    | "stream_stalled"
    | "unknown"
    | string
    | null;
  lastError: string | null;
  usableBandwidthHz?: number | null;
  levels?: SdrLevelsPublic | null;
}
export interface SdrLevelsPublic {
  gains: {
    [k: string]: number;
  };
  clipPct: number;
  rmsDbfs: number;
}
/**
 * Structured RX-audio failure facts, served by ``GET
 * /api/v1/info`` and pushed on the control WS as a state-payload leaf.
 *
 * Produced by the one producer ``AudioBroadcaster.rx_start_status``;
 * ``failure`` is ``None`` when no start or restoration failure is retained.
 * Optional on :class:`ServerStatePublic`: only the web server injects it.
 */
export interface AudioReceivePublic {
  schemaVersion: number;
  failure: AudioReceiveFailurePublic | null;
}
/**
 * Retained RX-start or RX-restoration failure (schema version 1).
 *
 * Exhausted LAN repair uses ``stage=rx_recovery``,
 * ``code=core_rx_restore_failed``, ``reason=retries_exhausted``.
 * Every RX-start failure carries ``detail`` (MOR-5389); a failure without
 * one omits the key, and it is never ``null``.
 */
export interface AudioReceiveFailurePublic {
  stage: string;
  code: string;
  reason: string;
  message?: string | null;
  holder?: string | null;
  candidates?: AudioDeviceCandidatePublic[];
  detail?: AudioStartFailureDetailPublic;
}
/**
 * One offered audio device of an RX-start failure record.
 */
export interface AudioDeviceCandidatePublic {
  stableId: string;
  displayName: string;
  direction: string;
  hostApi: string;
  portAudioIndex: number;
  nearRadio: boolean;
}
/**
 * Why an RX-start failure happened behind its category (MOR-5389):
 * the internal reason, and what the OS lists (``None`` when no list was
 * taken). ``pairingCheck`` can give a more specific cause for a pairing
 * refusal. On ``device_in_use`` only, MOR-5628 adds the endpoint that was
 * opened (with its PortAudio device name), the modes, the raw error and
 * who holds it; see ``api_contract.AudioStartFailureDetailRecord``.
 * ``missingDirection`` (MOR-6241) is the direction whose device is
 * missing when the refusal is one direction's own.
 */
export interface AudioStartFailureDetailPublic {
  reason: string;
  candidates: AudioCandidateSummaryPublic[] | null;
  pairingCheck?: string;
  missingDirection?: "rx" | "tx";
  treeReadCause?: "native_pending" | "powershell_fallback" | "pool_saturated";
  treeReadDurationMs?: number;
  treeSource?: "last_good";
  treeAgeMs?: number;
  endpoint?: AudioBusyEndpointPublic;
  mode?: AudioBusyModePublic;
  osError?: AudioBusyOsErrorPublic;
  holderInfo?: AudioBusyHolderPublic;
}
/**
 * One device the OS lists for the radio, without its id, name or path
 * (MOR-5389): what an RX-start failure ``detail`` may describe.
 */
export interface AudioCandidateSummaryPublic {
  direction: string;
  hostApi: string;
  nearRadio: boolean;
  nameClass: string;
}
/**
 * The PortAudio endpoint an in-use refusal opened (MOR-5628): its
 * device name and index, as PortAudio lists them.
 */
export interface AudioBusyEndpointPublic {
  name: string;
  portAudioIndex: number;
}
/**
 * The capture mode an in-use refusal was asked for and the mode of the
 * open refused last (MOR-5628). Receivers keep a value they do not know.
 */
export interface AudioBusyModePublic {
  requested: string;
  failed: string;
}
/**
 * The raw error of the refused open as PortAudio gave it (MOR-5628).
 */
export interface AudioBusyOsErrorPublic {
  code: number;
  text?: string;
}
/**
 * Who holds the endpoint (MOR-5628): ``holderClass`` is ``self``,
 * ``rigplane``, ``other`` or ``unknown``, and receivers keep a value they
 * do not know. ``exe`` is a file name only, never a path or a user name.
 */
export interface AudioBusyHolderPublic {
  holderClass: string;
  exe?: string;
  pid?: number;
}
/**
 * FreeDV receive state, served by ``GET /api/v1/info`` and pushed on
 * the control WS as a state-payload leaf (MOR-3139).
 *
 * Produced from the one station demodulator: ``enabled``/``receiver``
 * say whether the station decoder is switched on and for which
 * receiver, the rest is its status (the off-state record while off).
 * Optional on :class:`ServerStatePublic`: only the web server injects it.
 */
export interface DigitalVoicePublic {
  enabled: boolean;
  receiver: number;
  sync: boolean;
  snr_db: number | null;
  tune_hint: number;
  overloaded: boolean;
}
/**
 * Per-field freshness / availability entry (snapshot path only).
 *
 * Observed entries can add ``lastObservedMonotonic``, ``maxAge``,
 * ``source`` and ``quality``. A declared read failure adds a
 * ``message`` to its unobserved entry. ``unavailableMode`` carries the mode
 * that contradicts a profile availability condition.
 * ``unavailableReason`` carries the profile's own wording for an
 * ``available_when`` gap (MOR-5710).
 *
 * ``available`` and ``stale`` come from an observed entry's freshness
 * (``runtime_helpers._freshness_availability``). ``missing``,
 * ``unavailable`` and ``undeclared`` are what
 * ``runtime_helpers._absence_availability`` makes of a path with no
 * observation: ``undeclared`` when the caller's declared set does not
 * carry it, ``unavailable`` when the caller's resolved availability map
 * reads its ``available_when`` clauses as ``False`` or ``None``
 * (``acquisition_scheduler.resolve_available_when``), ``missing``
 * otherwise. ``runtime_helpers.build_public_state_payload_from_snapshot``
 * also projects an active declared read refusal as ``unavailable``.
 */
export interface FieldStatusPublic {
  storePath: string;
  observed: boolean;
  freshness: "unknown" | "fresh" | "stale";
  availability: "missing" | "available" | "stale" | "unavailable" | "undeclared";
  message?: string | null;
  unavailableMode?: string | null;
  unavailableReason?: UnavailableReasonPublic | null;
  lastObservedMonotonic?: number | null;
  maxAge?: number | null;
  source?: {
    [k: string]: unknown;
  } | null;
  quality?: string[];
}
/**
 * Profile-declared reason an ``available_when`` condition excludes the
 * field (MOR-5710).
 *
 * ``code`` is a catalog token the frontend resolves under
 * ``core.disabledReason.*``; ``limitHz`` is its optional numeric parameter
 * (e.g. the 60000000 of an FTX-1 ATT ceiling, rendered "60 MHz"). Served
 * only while the profile's clauses read false and the failing ones are the
 * numeric-bound clauses the reason vocabulary describes
 * (``acquisition_scheduler.resolve_available_when``).
 */
export interface UnavailableReasonPublic {
  code: string;
  limitHz: number | null;
}
/**
 * WS ``state_update`` delta/full envelope (``_delta_encoder.py``).
 *
 * The full frame carries ``data`` (a complete :class:`ServerStatePublic`).
 * A delta frame comes in one of two renderings of the same diff:
 *
 * - top-level (no ``deltaVersion``): ``changed`` holds each changed
 *   top-level value whole and ``removed`` the dropped top-level keys;
 * - leaf (``deltaVersion: 2``, sent to a ``/api/v1/ws?state_delta=2``
 *   client): ``set`` holds ``[path, value]`` pairs and ``unset`` paths,
 *   a path being the object keys from the state root.
 *
 * Envelope-only sequence fields (``transportSeq`` etc.) live here, not
 * inside the state object.
 */
export interface StateUpdateEnvelope {
  type: "full" | "delta";
  revision: number;
  transportSeq: number;
  stateContractVersion?: 1;
  providerGeneration?: number;
  data?: ServerStatePublic | null;
  changed?: {
    [k: string]: unknown;
  } | null;
  removed?: string[] | null;
  deltaVersion?: 2 | null;
  set?: [string[], unknown][] | null;
  unset?: string[][] | null;
  stateRevision?: number | null;
  freshnessRevision?: number | null;
  observationSeq?: number | null;
}
// END GENERATED

// ---------------------------------------------------------------------------
// Hand-written UI section (MOR-881)
//
// Everything ABOVE the `// END GENERATED` marker is generated from the pydantic
// contract in `src/rigplane/web/state_schema.py` and reflects the REAL public
// wire payload. Everything below is hand-written: stable public aliases that
// keep existing consumers compiling, the client-only fields the server never
// sends, and the frontend-only UI types.
// ---------------------------------------------------------------------------

// Stable public aliases over the generated `*Public` contract interfaces.
// Consumers import these names; the generated interfaces are the source of
// truth for their shape.
export type ReceiverState = ReceiverStatePublic;
export type ScopeControls = ScopeControlsPublic;
export type FieldStatus = FieldStatusPublic;
export type FieldFreshness = FieldStatusPublic['freshness'];
export type FieldAvailability = FieldStatusPublic['availability'];

/**
 * The state object the frontend holds.
 *
 * Extends the generated, server-sent `ServerStatePublic` contract with the
 * envelope field that is NOT part of the wire payload but lives on the
 * merged client-side state:
 *
 * - `transportSeq`: a WS envelope-only sequence field that `ws-client.ts`
 *   hoists onto the accumulated state object for ordering. Not server-sent
 *   inside `data`/`changed`.
 */
export interface ServerState extends ServerStatePublic {
  transportSeq?: number;
  // Client-side invariant: the merged state always carries a `sub` receiver
  // (the single-receiver wire payload omits it, but consumers — e.g.
  // `activeRx` — treat it as present). Narrowed here rather than in the
  // generated wire contract, which honestly marks `sub` optional.
  sub: ReceiverState;
}

/**
 * MOR-5759: the memory-channel tag the main VFO block draws while the radio
 * tunes a memory. `MEM` is the label radios print; the number and the name
 * are the radio's own data and are not translated (owner, 2026-12-17).
 *
 * Declared here, not beside its derivation
 * (`lib/runtime/props/panel-props.ts::memoryChannelTag`): the semantic
 * view-model contract (`semantic/radio-view-model.ts`) types the tag too, it
 * may import nothing from `$lib/runtime/`, and `lib/runtime` may import
 * nothing from `semantic/`. `$lib/types` is the layer both may read.
 */
export interface MemoryChannelTag {
  /** `null`: RigPlane selected the memory mode without naming a channel. */
  channel: number | null;
  /** The radio's channel name, or `null` when it sent none. */
  name: string | null;
  /** The longest label (MOR-5853): `MEM 25 · Cape Coral`, or `MEM 25`
   *  without a name. The same value as `forms[0]`. */
  text: string;
  /** Every label the tag can take, longest first, each shorter one the form
   *  for a narrower box: `MEM 25 · Cape Coral`, `MEM 25`, `M25` — without a
   *  name `MEM 25`, `M25`. Built by the one derivation
   *  (`lib/runtime/props/panel-props.ts::memoryChannelTag`); the shared
   *  `MemoryTag` unit draws the longest one that fits. Never empty. */
  forms: readonly [string, ...string[]];
  /** MOR-5861: set when the radio does not report its memory mode and the
   *  tag shows what RigPlane selected. Absent for the radio's own report. */
  selectedByRigPlane?: true;
}

export interface UiState {
  layout: 'desktop' | 'mobile';
  activePanel: 'main' | 'audio' | 'memories' | 'settings';
  spectrumFullscreen: boolean;
  freqEntryOpen: boolean;
  theme: 'dark' | 'light';
  gestures: {
    tuning: boolean;
    draggingSpectrum: boolean;
  };
}

export interface PendingCommand {
  id: string;
  type: string;
  payload: unknown;
  createdAt: number;
  status: 'pending' | 'acked' | 'failed';
  timeoutMs: number;
}
