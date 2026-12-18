/**
 * Runtime-owned ingress for binary scope frames (MOR-4270). This file is the
 * declared `scope_metadata` owner: every read of receiver/mode/span metadata
 * from a `ScopeFrame` lives here, downstream consumers receive the qualified
 * `ScopeGeometry` facts and the slot key instead.
 */

import type {
  CurrentScopeContext,
  ScopeFrame,
  ScopeFreshness,
  ScopeGeometry,
  ScopeParseError,
} from '$lib/runtime/scope-frame';
import { parseCurrentScopeFrame } from '$lib/runtime/scope-frame';
export { parseCurrentScopeFrame, parseScopeGranted } from '$lib/runtime/scope-frame';

export type {
  CurrentScopeContext, ScopeFrame, ScopeFreshness, ScopeGeometry,
  ScopeParseError, ScopeParseResult,
} from '$lib/runtime/scope-frame';

import type { ScopeGranted, ScopeSubscription, ScopeViewRequest } from '../scope-view';

export function scopeGrantedGeometry(grant: ScopeGranted, context: CurrentScopeContext): ScopeGeometry {
  return { source: context.source, sourceId: grant.sourceId, receiver: grant.receiver,
    mode: context.mode ?? 0, width: grant.width, view: grant.view,
    coverage: grant.coverage ?? { startHz: grant.view.startHz, endHz: grant.view.startHz },
    outOfRange: false, hasPixels: false, freshness: 'stale' };
}

/** The stream accepts pixels and grants only from its selected subscription identity. */
export function scopeMatchesSubscription(
  facts: { readonly sourceId: string; readonly receiver: number | null }, subscription: ScopeSubscription | null,
): boolean {
  return subscription === null || (facts.sourceId === subscription.sourceId && facts.receiver === subscription.receiver);
}

/** The one LCD/SDR silence boundary. A frame is stale at this exact age. */
export const SCOPE_FRAME_SILENCE_MS = 500;

export function scopeSlotKey(sourceId: string, receiver: number | null): string {
  return receiver === null ? `${sourceId}:*` : `${sourceId}:${receiver}`;
}

/** Producer identity used for continuity diagnostics; local session identity is separate. */
export function scopeFrameTraceIdentity(frame: ScopeFrame) {
  return { sourceId: frame.sourceId, receiver: frame.receiver, sourceEpoch: frame.epoch };
}

/** Display metadata derived by the ingress owner; pixel payload stays on the frame sink. */
export function scopeFrameDisplayFacts(frame: ScopeFrame): Pick<ScopeGeometry, 'view' | 'width' | 'hasPixels' | 'outOfRange'> {
  return {
    view: { startHz: frame.viewStartHz, endHz: frame.viewEndHz },
    width: frame.width, hasPixels: frame.pixels !== null, outOfRange: frame.outOfRange,
  };
}

/** One ingress pass: the typed frame, its qualified geometry and the slot key it belongs to. */
export type ScopeIngressResult =
  | { readonly ok: true; readonly frame: ScopeFrame; readonly geometry: ScopeGeometry; readonly slotKey: string }
  | { readonly ok: false; readonly reason: ScopeParseError };

export function ingressScopeFrame(buffer: ArrayBuffer, context: CurrentScopeContext): ScopeIngressResult {
  const parsed = parseCurrentScopeFrame(buffer, context);
  if (!parsed.ok) return parsed;
  const frame = parsed.frame;
  return {
    ok: true,
    frame,
    geometry: {
      source: frame.source, sourceId: frame.sourceId, receiver: frame.receiver,
      ...scopeFrameDisplayFacts(frame),
      mode: context.mode ?? 0,
      coverage: { startHz: frame.coverageStartHz, endHz: frame.coverageEndHz },
      freshness: 'fresh',
    },
    slotKey: scopeSlotKey(frame.sourceId, frame.receiver),
  };
}

import type { Capabilities, FilterModeConfig, FilterSegmentConfig } from '$lib/types/capabilities';
import { isFieldFreshlyObserved } from '$lib/state/field-status';
import type { ServerState } from '$lib/types/state';
import type { FilterWidthDisplay, ScopeControlsViewModel } from '../../../semantic/radio-view-model';
import { resolveFilterModeConfig } from '$lib/runtime/props/panel-props';
import { toRadioViewModel } from './radio-view-model-adapter';

/** Configured selection is distinct from source availability, including failed optional providers. */
export function resolveScopeSourceId(caps: Pick<Capabilities, 'scopeDefaultSourceId' | 'scopeSources' | 'scopeSource'> | null): ScopeFrame['source'] | null {
  if (caps?.scopeDefaultSourceId != null) return caps.scopeDefaultSourceId;
  if (caps?.scopeSources) return caps.scopeSources.includes('radio') ? 'radio'
    : caps.scopeSources.includes('iq_fft') ? 'iq_fft' : caps.scopeSources.includes('audio_fft') ? 'audio_fft' : null;
  return caps?.scopeSource === 'sdr' ? 'iq_fft' : caps?.scopeSource === 'hardware' ? 'radio'
    : caps?.scopeSource === 'audio_fft' ? 'audio_fft' : null;
}

type DeepReadonly<T> = T extends readonly (infer U)[] ? readonly DeepReadonly<U>[]
  : T extends object ? { readonly [K in keyof T]: DeepReadonly<T[K]> } : T;

export type SpectrumFilterRule =
  | Readonly<{ kind: 'table'; minHz: number; maxHz: number; values: readonly number[] }>
  | Readonly<{
    kind: 'segments'; minHz: number; maxHz: number;
    segments: readonly Readonly<FilterSegmentConfig>[];
  }>
  | Readonly<{ kind: 'step'; minHz: number; maxHz: number; stepHz: number }>;

export interface SpectrumAuthority {
  readonly providerGeneration: number;
  readonly receiver: 0 | 1;
  readonly frequencyHz: number | null;
  readonly mode: string | null;
  readonly filter: string | null;
  readonly filterWidthHz: number | null;
  /** MOR-3677: the modeFilter group's composed width display (the spectrum
   *  chip's source), or null when the model carries no modeFilter group.
   *  Deliberately NOT part of `digest` beyond its state kind — a held-stale
   *  known reading must not churn the digest every freshness tick. */
  readonly filterWidthDisplay: FilterWidthDisplay | null;
  readonly filterShape: number | null;
  readonly ifShiftHz: number | null;
  readonly pbtInnerHz: number | null;
  readonly pbtOuterHz: number | null;
  readonly dataMode: number | null;
  readonly rule: SpectrumFilterRule | null;
  readonly scopeControls: DeepReadonly<ScopeControlsViewModel> | null;
  readonly digest: string;
}

const positiveInteger = (value: unknown): value is number =>
  Number.isSafeInteger(value) && (value as number) > 0;
const nonnegativeInteger = (value: unknown): value is number =>
  Number.isSafeInteger(value) && (value as number) >= 0;
const finiteNumber = (value: unknown): value is number =>
  typeof value === 'number' && Number.isFinite(value);
const strictlySeen = (state: ServerState, path: string): boolean => {
  const status = state.fieldStatus?.[path];
  return status?.observed === true
    && (status.freshness === 'fresh' || status.freshness === 'stale')
    && (status.availability === 'available' || status.availability === 'stale');
};

// CW modes whose passband sits the CW pitch from the dial. `CW-U`/`CW-L` name
// their side and cannot be mapped without the observed pitch; the plain
// `CW`/`CW-R` pair (MOR-5865) uses an observed pitch the same way and keeps
// the source's dial-centred crop without one, so a radio that cannot report
// its pitch never loses its scope. The twin of `rigplane/web/scope_sources.py`.
const SIDED_CW_MODES: ReadonlySet<string> = new Set(['CW-U', 'CW-L']);
const PLAIN_CW_MODES: ReadonlySet<string> = new Set(['CW', 'CW-R']);
const REVERSE_CW_MODES: ReadonlySet<string> = new Set(['CW-L', 'CW-R']);
/** MOR-5865: RTTY modes whose two tones the profile documents (`rttyTones`, the twin of the server's `_RTTY_MODES`); a reverse side (RTTY-R, RTTY-U) mirrors them. */
const RTTY_MODES: ReadonlySet<string> = new Set(['RTTY', 'RTTY-R', 'RTTY-L', 'RTTY-U']);
const REVERSE_RTTY_MODES: ReadonlySet<string> = new Set(['RTTY-R', 'RTTY-U']);
/** Double-sideband modes, the server's `_SYMMETRIC_AUDIO_MODES`: the passband is ±BW/2 around the dial. */
const SYMMETRIC_AUDIO_MODES: ReadonlySet<string> = new Set([
  'AM', 'FM', 'WFM', 'AM-N', 'FM-N', 'DATA-FM', 'DATA-FM-N', 'DV',
  // RTTY only while its tones are unknown (the legacy dial-centred crop).
  'RTTY', 'RTTY-R',
]);

/** The observed RF carrier and sideband polarity the audio FFT is mapped from. */
export function audioScopeCarrier(
  state: ServerState | null,
  caps: Capabilities | null,
): { readonly carrierHz: number; readonly lower: boolean } | null {
  if (state === null) return null;
  const read = <T>(path: string, value: T | undefined): T | null => strictlySeen(state, path) ? value ?? null : null;
  const frequency = read('main.freqHz', state.main?.freqHz);
  const mode = read('main.mode', state.main?.mode)?.toUpperCase();
  if (!finiteNumber(frequency) || frequency <= 0 || !mode) return null;
  const cwMode = SIDED_CW_MODES.has(mode) || PLAIN_CW_MODES.has(mode);
  const pitch = cwMode ? read('cwPitch', state.cwPitch) : null;
  const atPitch = finiteNumber(pitch) && pitch > 0;
  if (cwMode && !atPitch && SIDED_CW_MODES.has(mode)) return null;
  // The dial is the pitch below the passband on a normal side and above it
  // on a reverse side. RTTY sits the same way on its tones (MOR-5865): the
  // dial is mark − shift/2 below the two-tone passband, when the profile
  // documents them. DV keeps the source's symmetric mapping: its carrier
  // facts are MOR-4288, never inferred.
  const tones = RTTY_MODES.has(mode) ? caps?.rttyTones ?? null : null;
  if (tones && positiveInteger(tones.markHz) && positiveInteger(tones.shiftHz)) {
    const centreHz = tones.markHz - tones.shiftHz / 2;
    const lower = REVERSE_RTTY_MODES.has(mode);
    return { carrierHz: frequency + (lower ? centreHz : -centreHz), lower };
  }
  const lower = mode === 'LSB' || mode === 'DATA-L' || (atPitch && REVERSE_CW_MODES.has(mode));
  return { carrierHz: frequency + (atPitch ? (lower ? pitch : -pitch) : 0), lower };
}

/** The receiver passband as audio frequencies; 0 Hz is the carrier `audioScopeCarrier` reports. */
export interface AudioScopePassband {
  readonly lowHz: number;
  readonly highHz: number;
}

/**
 * MOR-5865: the passband the receiver actually passes, in audio Hz — the
 * audio twin of the server's `AudioPassband`, which the follow window is
 * anchored on: CW is the pitch ± BW/2, SSB 0..BW (the same numbers on a
 * mirrored sideband, the axis alone runs the other way), double-sideband
 * modes ±BW/2. A CW filter wider than twice the pitch is clipped at the
 * carrier, where the audio starts. Null until the filter width or the
 * carrier is observed.
 */
export function audioScopePassband(state: ServerState | null, caps: Capabilities | null): AudioScopePassband | null {
  const carrier = audioScopeCarrier(state, caps);
  const width = state !== null && strictlySeen(state, 'main.filterWidth') ? state.main?.filterWidth : null;
  if (state === null || carrier === null || !finiteNumber(width) || width <= 0) return null;
  const mode = state.main?.mode?.toUpperCase() ?? '';
  const dial = state.main!.freqHz!;
  const carrierOffsetHz = carrier.carrierHz - dial;
  // A dial-centred (symmetric) passband only while the carrier sits on the dial.
  const symmetric = carrierOffsetHz === 0 && (SYMMETRIC_AUDIO_MODES.has(mode) || PLAIN_CW_MODES.has(mode));
  const [lowOffsetHz, highOffsetHz] = symmetric || carrierOffsetHz !== 0 ? [-width / 2, width / 2]
    : carrier.lower ? [-width, 0] : [0, width];
  const edges = [lowOffsetHz, highOffsetHz]
    .map((offsetHz) => carrier.lower ? carrierOffsetHz - offsetHz : offsetHz - carrierOffsetHz)
    .sort((a, b) => a - b);
  return { lowHz: symmetric ? edges[0] : Math.max(0, edges[0]), highHz: edges[1] };
}

/** MOR-5865: a tone the Audio Scope marks on its axis — the CW pitch, or RTTY mark and space. */
export interface AudioToneMarker {
  readonly id: 'cw' | 'rtty-mark' | 'rtty-space';
  /** The tone's audio frequency in Hz, on the axis `audioScopePassband` uses. */
  readonly hz: number;
  readonly label: string;
}

/**
 * MOR-5865: the tones the operator tunes a station onto by eye. CW: the
 * observed pitch (`cwPitch`), on every CW side — a reverse side mirrors
 * the axis, the marker follows it. RTTY: the profile's documented
 * `rttyTones`; space is mark − shift (normal keying polarity, mark the
 * higher tone). Null when the mode has no such tone or the fact is
 * unobserved or undeclared — never an invented constant.
 */
export function audioScopeToneMarkers(state: ServerState | null, caps: Capabilities | null): AudioToneMarker[] | null {
  if (state === null) return null;
  const mode = strictlySeen(state, 'main.mode') ? state.main?.mode?.toUpperCase() : null;
  if (!mode) return null;
  if (SIDED_CW_MODES.has(mode) || PLAIN_CW_MODES.has(mode)) {
    const pitch = strictlySeen(state, 'cwPitch') ? state.cwPitch : null;
    return finiteNumber(pitch) && pitch > 0 ? [{ id: 'cw', hz: pitch, label: `CW ${pitch}` }] : null;
  }
  if (RTTY_MODES.has(mode)) {
    const tones = caps?.rttyTones;
    if (!tones || !positiveInteger(tones.markHz) || !positiveInteger(tones.shiftHz)) return null;
    const spaceHz = tones.markHz - tones.shiftHz;
    return [
      { id: 'rtty-mark', hz: tones.markHz, label: `M ${tones.markHz}` },
      { id: 'rtty-space', hz: spaceHz, label: `S ${spaceHz}` },
    ];
  }
  return null;
}

/** Map observed audio carrier/polarity into the qualified RF frame without copying bins. */
export function audioScopeProjection(geometry: ScopeGeometry | null, state: ServerState | null, caps: Capabilities | null): import('../scope-frame').ScopeAudioProjection | null {
  if (geometry?.source !== 'audio_fft') return null;
  const carrier = audioScopeCarrier(state, caps);
  if (carrier === null) return null;
  const span = geometry.view.endHz - geometry.view.startHz;
  const sign = carrier.lower ? -1 : 1;
  const spanHz = carrier.lower ? carrier.carrierHz - geometry.view.startHz : geometry.view.endHz - carrier.carrierHz;
  return span > 0 && spanHz > 0
    ? { zero: (carrier.carrierHz - geometry.view.startHz) / span, perHz: sign / span, spanHz }
    : null;
}

/** The full-band follow view an audio_fft surface requests until the passband is observed. */
const AUDIO_FFT_FULL_BAND_VIEW: ScopeViewRequest = { follow: 'vfo', spanHz: 48000 };

/**
 * MOR-4604: THE view every audio_fft surface requests (Audio Scope, the
 * SpectrumPanel in audio mode, the LCD AF scopes). The source only has bins
 * inside the receiver passband, and the hub grants at most the source's
 * native bin count across the WHOLE view (no upsampling), so a 48 kHz view
 * left the passband a handful of stretched columns. The request is a follow
 * view as wide as the drawn passband (audio 0..filterWidth, Nyquist-bounded)
 * plus a 1/8 margin on each side; the audio source anchors a follow window on
 * the passband itself (`AudioFftSource.resolve_view`), so the server moves it
 * with every retune, mode or shift and the request changes only when the
 * filter width does: tuning sends no new subscription. All surfaces share one
 * wire subscription per source (ScopeStream keeps the widest surface's
 * request), so they must agree on the view: one helper, no per-panel views.
 * While the width is unobserved the full-band follow view stays.
 */
export function audioScopePassbandView(state: ServerState | null, caps: Capabilities | null): ScopeViewRequest {
  const width = state !== null && strictlySeen(state, 'main.filterWidth') ? state.main?.filterWidth : null;
  if (!finiteNumber(width) || width <= 0) return AUDIO_FFT_FULL_BAND_VIEW;
  const sampleRate = caps?.audioConfig?.sampleRate;
  const drawn = Math.min(width, positiveInteger(sampleRate) ? sampleRate / 2 : 24000);
  return { follow: 'vfo', spanHz: Math.ceil(drawn * 1.25) };
}

/** A retry token for observed primary audio-mapping facts, independent of UI VFO qualification. */
export function audioScopeFactsRevision(state: ServerState | null, caps: Capabilities | null): string {
  const seen = <T>(path: string, value: T | undefined): T | null =>
    state != null && strictlySeen(state, path) ? value ?? null : null;
  const primary = state?.main;
  const activeSlot = seen('main.activeSlot', primary?.activeSlot);
  const slot = activeSlot === 'A' ? primary?.vfoA : activeSlot === 'B' ? primary?.vfoB : undefined;
  const slotPath = activeSlot === 'A' ? 'main.vfoA' : 'main.vfoB';
  return JSON.stringify({
    providerGeneration: state?.providerGeneration ?? null,
    capsGeneration: caps?.providerGeneration ?? null,
    sources: caps?.scopeSources ?? null,
    activeSlot,
    frequencyHz: seen('main.freqHz', primary?.freqHz),
    mode: seen('main.mode', primary?.mode),
    widthHz: seen('main.filterWidth', primary?.filterWidth),
    dataMode: seen('main.dataMode', primary?.dataMode),
    pitchHz: seen('cwPitch', state?.cwPitch),
    active: slot === undefined ? null : {
      slot: activeSlot,
      frequencyHz: seen(`${slotPath}.freqHz`, slot.freqHz),
      mode: seen(`${slotPath}.mode`, slot.mode),
      dataMode: seen(`${slotPath}.dataMode`, slot.dataMode),
    },
  });
}

function immutableClone<T>(value: T): DeepReadonly<T> {
  if (Array.isArray(value)) return Object.freeze(value.map(immutableClone)) as DeepReadonly<T>;
  if (value !== null && typeof value === 'object') {
    const clone = Object.fromEntries(Object.entries(value).map(([key, item]) => [key, immutableClone(item)]));
    return Object.freeze(clone) as DeepReadonly<T>;
  }
  return value as DeepReadonly<T>;
}

function validSegments(segments: readonly FilterSegmentConfig[], minHz: number, maxHz: number): boolean {
  if (segments.length === 0 || segments[0].hzMin !== minHz
    || segments[segments.length - 1].hzMax !== maxHz) return false;
  let priorHzMax = 0;
  let priorIndexMax = -1;
  for (const segment of segments) {
    if (!positiveInteger(segment.hzMin) || !positiveInteger(segment.hzMax)
      || !positiveInteger(segment.stepHz) || !nonnegativeInteger(segment.indexMin)
      || segment.hzMin > segment.hzMax
      || (segment.hzMax - segment.hzMin) % segment.stepHz !== 0
      || segment.hzMin <= priorHzMax || segment.indexMin <= priorIndexMax) return false;
    priorHzMax = segment.hzMax;
    priorIndexMax = segment.indexMin + ((segment.hzMax - segment.hzMin) / segment.stepHz);
    if (!Number.isSafeInteger(priorIndexMax)) return false;
  }
  return true;
}

function normalizeFilterRule(config: FilterModeConfig | null): SpectrumFilterRule | null {
  if (!config || config.fixed || (config.table !== undefined && config.segments !== undefined)) return null;
  if (config.table !== undefined) {
    const values = config.table;
    if (values.length === 0 || values.some((value, index) =>
      !positiveInteger(value) || (index > 0 && value <= values[index - 1]))) return null;
    const minHz = values[0];
    const maxHz = values[values.length - 1];
    if ((config.minHz !== undefined && config.minHz !== minHz)
      || (config.maxHz !== undefined && config.maxHz !== maxHz)) return null;
    return { kind: 'table', minHz, maxHz, values: [...values] };
  }
  if (config.segments !== undefined) {
    if (!positiveInteger(config.minHz) || !positiveInteger(config.maxHz)
      || config.minHz > config.maxHz || !validSegments(config.segments, config.minHz, config.maxHz)) return null;
    return { kind: 'segments', minHz: config.minHz, maxHz: config.maxHz,
      segments: config.segments.map((segment) => ({ ...segment })) };
  }
  if (!positiveInteger(config.minHz) || !positiveInteger(config.maxHz)
    || !positiveInteger(config.stepHz) || config.minHz > config.maxHz
    || (config.maxHz - config.minHz) % config.stepHz !== 0) return null;
  return { kind: 'step', minHz: config.minHz, maxHz: config.maxHz, stepHz: config.stepHz };
}

function knownReading<T>(
  state: ServerState,
  path: string,
  field: { readonly reading: { readonly status: 'known'; readonly value: T } | { readonly status: 'unknown' } }
    | undefined,
): T | null {
  return strictlySeen(state, path) && field?.reading.status === 'known' ? field.reading.value : null;
}

function knownSemanticReading<T>(
  field: { readonly reading: { readonly status: 'known'; readonly value: T } | { readonly status: 'unknown' } }
    | undefined,
): T | null {
  return field?.reading.status === 'known' ? field.reading.value : null;
}

function activeVfoPath(receiver: 'MAIN' | 'SUB', slot: { readonly kind: string; readonly id?: string }): string {
  const key = receiver === 'SUB' ? 'sub' : 'main';
  return slot.kind === 'slotted' && (slot.id === 'A' || slot.id === 'B')
    ? `${key}.${slot.id === 'A' ? 'vfoA' : 'vfoB'}.` : `${key}.`;
}

export function toSpectrumAuthority(
  state: ServerState | null,
  caps: Capabilities | null,
): SpectrumAuthority | null {
  const generation = state?.providerGeneration;
  const capsGeneration = caps?.providerGeneration;
  if (!state || !caps || state.stateContractVersion !== 1 || caps.stateContractVersion !== 1
    || !nonnegativeInteger(generation) || !nonnegativeInteger(capsGeneration)
    || generation !== capsGeneration) return null;
  const expectedReceivers = caps.vfoScheme === 'single' || caps.vfoScheme === 'ab' ? 1
    : caps.vfoScheme === 'ab_shared' || caps.vfoScheme === 'main_sub' ? 2 : 0;
  if (expectedReceivers === 0 || caps.receivers !== expectedReceivers) return null;
  const model = toRadioViewModel(state, caps);
  if (!model || model.activeReceiver.status !== 'known'
    || model.activeReceiver.receiver !== state.active) return null;
  const receiverName = model.activeReceiver.receiver;
  if (receiverName === 'SUB'
    && (caps.receivers !== 2 || !caps.capabilities.includes('dual_rx') || !state.sub)) return null;
  const activeVfos = model.vfos.filter((vfo) => vfo.isActive);
  if (activeVfos.length !== 1 || activeVfos[0].receiver !== receiverName) return null;
  const activeVfo = activeVfos[0];
  const receiver: 0 | 1 = receiverName === 'SUB' ? 1 : 0;
  const key = receiver === 1 ? 'sub' : 'main';
  const base = activeVfoPath(receiverName, activeVfo.slot);
  const frequencyHz = strictlySeen(state, `${base}freqHz`) && finiteNumber(activeVfo.frequencyHz)
    ? activeVfo.frequencyHz : null;
  const mode = strictlySeen(state, `${base}mode`) && typeof activeVfo.mode === 'string'
    && activeVfo.mode.length > 0 ? activeVfo.mode : null;
  const filter = strictlySeen(state, `${base}${activeVfo.slot.kind === 'slotted' ? 'filterNum' : 'filter'}`)
    && typeof activeVfo.filter === 'string' ? activeVfo.filter : null;
  const modeFilter = model.modeFilter;
  const passband = model.filterPassband;
  const modeFact = knownReading(state, `${key}.mode`, modeFilter?.currentMode);
  const widthFact = knownReading(state, `${key}.filterWidth`, modeFilter?.filterWidth);
  const dataFact = knownReading(state, `${key}.dataMode`, passband?.dataMode);
  // MOR-4434: the spectrum rule follows the freshly observed narrow state,
  // like every other `table` consumer — unobserved or stale narrow keeps
  // the wide table. Read straight from the receiver's observed state, NOT
  // through `passband.narrow`: that fact is structural to the interactive
  // `narrow` control (absent without the capability tag), but a profile can
  // publish narrow tables and poll `get_narrow` without exposing the
  // control — spectrum snapping and the commit path must then still agree.
  const narrowReading = (key === 'sub' ? state.sub : state.main)?.narrow ?? null;
  const narrowFact = isFieldFreshlyObserved(state, `${key}.narrow`) ? narrowReading : null;
  const filterWidthHz = positiveInteger(widthFact) ? widthFact : null;
  // MOR-3677: the composed display verdict rides beside the Hz — the
  // spectrum chip reads it, geometry still gates on `filterWidthHz`.
  const filterWidthDisplay = modeFilter?.filterWidthDisplay ?? null;
  const dataMode = nonnegativeInteger(dataFact) ? dataFact : null;
  // Native IF shift remains an independently observed raw fact. PBT-only
  // radios instead expose a semantic shift derived from their two
  // `strictlySeen` PBT facts (fresh or held stale; R40 overturns the
  // stale half of MOR-1649); no raw
  // IF-shift observation exists for that radio shape.
  const ifShiftFact = caps.capabilities.includes('if_shift')
    ? knownReading(state, `${key}.ifShift`, passband?.ifShift)
    : strictlySeen(state, `${key}.pbtInner`) && strictlySeen(state, `${key}.pbtOuter`)
      ? knownSemanticReading(passband?.ifShift)
      : null;
  const supportsData = caps.capabilities.includes('data_mode');
  // MOR-5172: the width RULE is read-side data (the observed width's lattice
  // and bounds), so it follows the loader-derived readback tag — a radio
  // that reports its width without accepting a write (G7250/X6200) still
  // resolves it. `filter_width` stays the write-side tag.
  const rule = mode !== null && modeFact === mode && filterWidthHz !== null
    && (!supportsData || dataMode !== null) && caps.capabilities.includes('filter_width_readback')
    ? normalizeFilterRule(resolveFilterModeConfig(caps, mode, supportsData ? dataMode! : 0, narrowFact)) : null;
  const core = {
    providerGeneration: generation,
    receiver,
    frequencyHz,
    mode,
    filter,
    filterWidthHz,
    // Only the display's state KIND belongs to the digest identity: the
    // stale flag flips on every freshness tick (MOR-3677).
    filterWidthState: filterWidthDisplay === null ? null : filterWidthDisplay.state,
    filterShape: finiteNumber(knownReading(state, `${key}.filterShape`, passband?.filterShape))
      ? knownReading(state, `${key}.filterShape`, passband?.filterShape) as number : null,
    ifShiftHz: finiteNumber(ifShiftFact) ? ifShiftFact : null,
    pbtInnerHz: finiteNumber(knownReading(state, `${key}.pbtInner`, passband?.pbtInner))
      ? knownReading(state, `${key}.pbtInner`, passband?.pbtInner) as number : null,
    pbtOuterHz: finiteNumber(knownReading(state, `${key}.pbtOuter`, passband?.pbtOuter))
      ? knownReading(state, `${key}.pbtOuter`, passband?.pbtOuter) as number : null,
    dataMode,
    rule,
    scopeControls: model.scopeControls ? immutableClone(model.scopeControls) : null,
  };
  return immutableClone({ ...core, filterWidthDisplay, digest: JSON.stringify(core) });
}

// Tie prefers the LOWER grid point. MOR-1518: tie-break must stay aligned
// with `$lib/radio/filter-controls`'s `snapWithinSegment` /
// `quantizeFilterWidthToRule` — the slider/preset command-emission path —
// so a width value equidistant from two legal Hz values snaps the same way
// regardless of whether the operator dragged the spectrum passband edge
// (this file) or the Filter Width slider (the other file).
function snapStep(raw: number, minHz: number, maxHz: number, stepHz: number): number {
  const bounded = Math.max(minHz, Math.min(maxHz, raw));
  const lower = minHz + Math.floor((bounded - minHz) / stepHz) * stepHz;
  const upper = Math.min(maxHz, lower + stepHz);
  return bounded - lower <= upper - bounded ? lower : upper;
}

export function snapSpectrumFilterWidth(
  raw: number,
  rule: SpectrumFilterRule | null,
): number | null {
  if (!finiteNumber(raw) || !rule || !positiveInteger(rule.minHz) || !positiveInteger(rule.maxHz)
    || rule.minHz > rule.maxHz) return null;
  if (rule.kind === 'table') {
    if (rule.values.length === 0 || rule.values[0] !== rule.minHz
      || rule.values[rule.values.length - 1] !== rule.maxHz
      || rule.values.some((value, index) =>
        !positiveInteger(value) || (index > 0 && value <= rule.values[index - 1]))) return null;
    return rule.values.reduce((best, value) =>
      Math.abs(raw - value) < Math.abs(raw - best) ? value : best);
  }
  if (rule.kind === 'segments') {
    if (!validSegments(rule.segments, rule.minHz, rule.maxHz)) return null;
    return rule.segments.map((segment) => snapStep(raw, segment.hzMin, segment.hzMax, segment.stepHz))
      .reduce((best, value) => Math.abs(raw - value) < Math.abs(raw - best)
        || (Math.abs(raw - value) === Math.abs(raw - best) && value < best) ? value : best);
  }
  if (!positiveInteger(rule.stepHz) || (rule.maxHz - rule.minHz) % rule.stepHz !== 0) return null;
  return snapStep(raw, rule.minHz, rule.maxHz, rule.stepHz);
}
