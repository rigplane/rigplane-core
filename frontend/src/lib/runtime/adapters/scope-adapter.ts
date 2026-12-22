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
import { modeHasTwinPbt, resolveFilterModeConfig } from '$lib/runtime/props/panel-props';
import { measuredPbtRawToHz, pbtRangeFromCaps } from '$lib/radio/filter-controls';
import { getPassbandEdgesHz, type PassbandEdges, type PassbandShift } from '$lib/radio/passband';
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

// ── MOR-5865: the Audio Scope window — the twin of `rigplane/web/scope_sources.py` ──
// One function computes the window from observed facts; the follow view, the
// RF projection, the outline and the tone markers all read it, so the canvas
// can never shift or clip by a control the server's crop ignored.
const AUDIO_MODE_ALIASES: Readonly<Record<string, string>> = {
  'DATA-U': 'USB', 'DATA-L': 'LSB', 'AM-N': 'AM', 'FM-N': 'FM', 'DATA-FM': 'FM', 'DATA-FM-N': 'FM',
};
/** `CW-U`/`CW-L` name their side; the plain `CW`/`CW-R` pair does not. */
const SIDED_CW_MODES: ReadonlySet<string> = new Set(['CW-U', 'CW-L']);
const CW_MODES: ReadonlySet<string> = new Set(['CW', 'CW-R', 'CW-U', 'CW-L']);
/** MOR-5865 R4: RTTY tones come from the profile's `rttyTones` or not at all. */
const RTTY_MODES: ReadonlySet<string> = new Set(['RTTY', 'RTTY-R', 'RTTY-L', 'RTTY-U']);
/** MOR-5865 R5: an IF filter width is never the displayed audio range. */
const DOUBLE_SIDEBAND_MODES: ReadonlySet<string> = new Set([
  'AM', 'FM', 'WFM', 'DV', 'AM-N', 'FM-N', 'DATA-FM', 'DATA-FM-N',
]);
/** The widest follow view: the whole PCM range of a 48 kHz stream, both sides of the dial. */
const FULL_BAND_SPAN_HZ = 48000;

export interface AudioPassband extends PassbandEdges {
  readonly position: 'observed' | 'convention';
  readonly contourReference?: PassbandEdges;
  readonly notchLegs?: readonly PassbandEdges[];
}

/** The audio frame window and the independently derived filter outline. */
export interface AudioScopeWindow {
  /** Audio Hz at the left and the right end of the axis. */
  readonly fromHz: number;
  readonly toHz: number;
  /**
   * The follow span the browser asks for: the window's audio width. The server
   * centres the view on the window, so a span wider than it would spend granted
   * columns on RF that carries no audio.
   */
  readonly spanHz: number;
  readonly outline: AudioPassband | null;
  /** The producer crops CW frames to the observed pitch and width. */
  readonly cropped: boolean;
  /** Dial-relative RF offset of audio 0 Hz; a `lower` axis runs towards lower RF. */
  readonly carrierOffsetHz: number;
  readonly lower: boolean;
}

/** The profile's documented RTTY demodulator tones, or null while any of the three facts is missing. */
function observedRttyTones(caps: Capabilities | null): { readonly markHz: number; readonly shiftHz: number; readonly dial: 'mark' | 'centre' } | null {
  const tones = caps?.rttyTones;
  if (!tones || !positiveInteger(tones.markHz) || !positiveInteger(tones.shiftHz)
    || (tones.dial !== 'mark' && tones.dial !== 'centre')) return null;
  return { markHz: tones.markHz, shiftHz: tones.shiftHz, dial: tones.dial };
}

function observedAudioShift(
  state: ServerState, caps: Capabilities | null, mode: string, width: number | null, nativeShift: number | null,
): PassbandShift | null {
  if (!caps?.capabilities) return null;
  if (caps.capabilities.includes('if_shift')) {
    return finiteNumber(nativeShift) ? { kind: 'if-shift', hz: nativeShift } : null;
  }
  if (!caps.capabilities.includes('pbt')) return { kind: 'none' };
  const scale = pbtRangeFromCaps(caps);
  if (!scale || scale.rawCenter <= 0 || scale.displayMax <= 0 || scale.displayMin >= scale.displayMax) return null;
  const dataMode = strictlySeen(state, 'main.dataMode') ? state.main.dataMode : null;
  if (caps.capabilities.includes('data_mode') && !nonnegativeInteger(dataMode)) return null;
  const config = resolveFilterModeConfig(caps, mode, dataMode ?? undefined);
  if (!modeHasTwinPbt(caps, config)) return { kind: 'none' };
  const step = config?.pbtStepHz;
  const { pbtInner, pbtOuter } = state.main;
  if (width === null || step === undefined || !strictlySeen(state, 'main.pbtInner')
    || !strictlySeen(state, 'main.pbtOuter') || !finiteNumber(pbtInner) || !finiteNumber(pbtOuter)) return null;
  const innerHz = measuredPbtRawToHz(pbtInner, width, step);
  const outerHz = measuredPbtRawToHz(pbtOuter, width, step);
  return innerHz === null || outerHz === null ? null : { kind: 'twin-pbt', innerHz, outerHz };
}

function audioPassband(
  mode: string, width: number | null, shift: PassbandShift | null, pitch: number | null, dialTone: number | null,
): AudioPassband | null {
  if (!shift) return null;
  const cw = CW_MODES.has(mode);
  const rtty = RTTY_MODES.has(mode);
  const family = cw ? 'CW' : rtty ? 'RTTY' : DOUBLE_SIDEBAND_MODES.has(mode) ? 'AM'
    : mode === 'USB' || mode === 'LSB' ? 'USB' : null;
  const tone = cw ? pitch : rtty ? dialTone : 0;
  if (family === null || tone === null) return null;
  // The source's signed shift is in audio Hz. Using the upper or symmetric
  // family here undoes the RF reflection for lower-sideband modes.
  const band = getPassbandEdgesHz(family, width, shift);
  if (!band) return null;
  const atTone = ({ lowHz, highHz }: PassbandEdges): PassbandEdges => ({
    lowHz: cw ? Math.max(0, tone + lowHz) : tone + lowHz, highHz: tone + highHz,
  });
  const edges = atTone(band);
  const position = cw ? 'observed' : band.position;
  if (cw && band.legs && shift.kind === 'twin-pbt' && (shift.innerHz !== 0 || shift.outerHz !== 0)) {
    // CW contour is relative to the unshifted filter. The frequency-domain
    // notch can sit anywhere in either PBT leg, even outside the overlap.
    const nominal = getPassbandEdgesHz(family, width, { kind: 'none' })!;
    return { ...edges, position, contourReference: atTone(nominal), notchLegs: band.legs.map(atTone) };
  }
  return { ...edges, position };
}

/** This projection is the wire contract in web/scope_sources.py. */
function cwFrameWindow(pitch: number, width: number, nativeShift: number, lower: boolean) {
  const centre = pitch + nativeShift;
  return {
    fromHz: Math.max(0, centre - width * 0.625), toHz: centre + width * 0.625, spanHz: width * 1.25,
    carrierOffsetHz: lower ? centre : -centre, lower, cropped: true,
  };
}

/** The primary receiver is the server's FFT tap even when SUB is active. */
export function audioScopeWindow(state: ServerState | null, caps: Capabilities | null): AudioScopeWindow | null {
  if (state === null) return null;
  const read = <T>(path: string, value: T | undefined): T | null => strictlySeen(state, path) ? value ?? null : null;
  const frequency = read('main.freqHz', state.main?.freqHz);
  const rawMode = read('main.mode', state.main?.mode)?.toUpperCase().replace(/_/g, '-');
  if (!finiteNumber(frequency) || frequency <= 0 || !rawMode) return null;
  const mode = AUDIO_MODE_ALIASES[rawMode] ?? rawMode;
  const sampleRate = positiveInteger(caps?.audioConfig?.sampleRate) ? caps.audioConfig.sampleRate : FULL_BAND_SPAN_HZ;
  const nyquist = sampleRate / 2;
  const isCw = CW_MODES.has(mode);
  const pitchReading = isCw ? read('cwPitch', state.cwPitch) : null;
  const pitch = finiteNumber(pitchReading) && pitchReading > 0 ? pitchReading : null;
  if (pitch === null && SIDED_CW_MODES.has(mode)) return null;

  const widthReading = read('main.filterWidth', state.main?.filterWidth);
  const width = finiteNumber(widthReading) && widthReading > 0 ? widthReading : null;
  const nativeShift = caps?.capabilities?.includes('if_shift') ? read('main.ifShift', state.main?.ifShift) : null;
  const tones = RTTY_MODES.has(mode) ? observedRttyTones(caps) : null;
  const dialTone = tones === null ? null : tones.dial === 'mark' ? tones.markHz : tones.markHz + tones.shiftHz / 2;
  const shift = observedAudioShift(state, caps, rawMode, width, nativeShift);
  const outline = audioPassband(mode, width, shift, pitch, dialTone);

  // The existing carrier and crop use only native IF shift, including the
  // server's zero fallback while that shift is unread. PBT moves the outline.
  const frameShift = finiteNumber(nativeShift) ? nativeShift : 0;
  const lower = mode === 'CW-L' || mode === 'LSB';
  if (pitch !== null && width !== null) return { ...cwFrameWindow(pitch, width, frameShift, lower), outline };
  if (DOUBLE_SIDEBAND_MODES.has(mode)) {
    return { fromHz: -nyquist, toHz: nyquist, spanHz: sampleRate, outline, carrierOffsetHz: 0, lower: false, cropped: false };
  }
  return {
    fromHz: lower ? nyquist : 0, toHz: lower ? 0 : nyquist, spanHz: nyquist, outline,
    carrierOffsetHz: dialTone === null ? 0 : -(dialTone + frameShift), lower, cropped: false,
  };
}

/** The edge notice is suppressed for SSB even before its filter facts arrive. */
export function audioScopeIsSsb(state: ServerState | null): boolean {
  const mode = state?.main?.mode?.trim().toUpperCase().replace(/_/g, '-');
  return mode === 'USB' || mode === 'LSB' || mode === 'DATA-U' || mode === 'DATA-L';
}

/** MOR-5865 (R7): the audio the canvas shows by default on one side of the dial. */
export const AUDIO_SCOPE_WINDOW_HZ = 4000;
/** MOR-5865: the window shows at least this multiple of an observed filter width. */
const AUDIO_SCOPE_FILTER_WIDTH_DISPLAY = 1.5;

/**
 * MOR-5865 (R7): the audio the canvas DISPLAYS — audio Hz at its left and
 * right edge — inside the frame `audioScopeWindow` asks for. The data is
 * never cropped to it: the server still sends the whole audio range, and
 * the canvas reads its columns out of that frame.
 *
 * AM/FM keep the whole PCM range (null: the frame is the display). Every
 * other mode shows audio 0..4 kHz, where the receiver's tones are: on a
 * 184-px sidebar the documented RTTY pair (2125/2295 Hz) is 1.3 px apart
 * over 24 kHz and 7.8 px here, so a valley can be drawn between the two.
 * A producer-cropped CW window is shown as it came. On other single-sided
 * frames the display covers at least 1.5 times the observed filter width,
 * capped by the frame. An outline by convention does not set this range.
 */
export function audioScopeDisplayWindow(
  state: ServerState | null,
  caps: Capabilities | null,
): { readonly fromHz: number; readonly toHz: number } | null {
  const window = audioScopeWindow(state, caps);
  if (window === null) return null;
  const low = Math.max(0, Math.min(window.fromHz, window.toHz));
  const high = Math.max(window.fromHz, window.toHz);
  // Both sides of the dial (AM/FM/WFM/DV): the whole range is the display.
  if (Math.min(window.fromHz, window.toHz) < 0) return null;
  const rawWidth = strictlySeen(state!, 'main.filterWidth') ? state!.main?.filterWidth : null;
  const width = finiteNumber(rawWidth) && rawWidth > 0 ? rawWidth : null;
  const top = Math.min(high, Math.max(
    AUDIO_SCOPE_WINDOW_HZ,
    window.cropped ? high : 0,
    width === null ? 0 : width * AUDIO_SCOPE_FILTER_WIDTH_DISPLAY,
  ));
  // A `lower` axis runs right to left, as the frame's own projection does.
  return window.lower ? { fromHz: top, toHz: low } : { fromHz: low, toHz: top };
}

/** The observed RF carrier and sideband polarity of `audioScopeWindow`. */
export function audioScopeCarrier(
  state: ServerState | null,
  caps: Capabilities | null,
): { readonly carrierHz: number; readonly lower: boolean } | null {
  const window = audioScopeWindow(state, caps);
  return window === null ? null : { carrierHz: state!.main!.freqHz! + window.carrierOffsetHz, lower: window.lower };
}

/** The primary receiver's audio outline, or null while its inputs are unavailable. */
export function audioScopePassband(state: ServerState | null, caps: Capabilities | null): AudioScopeWindow['outline'] {
  return audioScopeWindow(state, caps)?.outline ?? null;
}

/** MOR-5865: a tone the Audio Scope marks on its axis — the CW pitch, or RTTY mark and space. */
export interface AudioToneMarker {
  readonly id: 'cw' | 'rtty-mark' | 'rtty-space';
  /** The tone's audio frequency in Hz, on the axis `audioScopeWindow` places. */
  readonly hz: number;
  readonly label: string;
}

/**
 * MOR-5865 (R3, R4): the tones the operator tunes a station onto by eye.
 * CW: the observed pitch. RTTY: the profile's documented mark and space
 * (space is the shift above mark) — only with mark, shift AND the dial
 * reference; a radio without them gets no marker, never an invented pair.
 * They are the manual's defaults, so each label says so. Audio frequencies
 * are audio frequencies: no side mirrors a marker.
 */
export function audioScopeToneMarkers(state: ServerState | null, caps: Capabilities | null): AudioToneMarker[] | null {
  const window = audioScopeWindow(state, caps);
  if (state === null || window === null) return null;
  const rawMode = strictlySeen(state, 'main.mode') ? state.main?.mode?.toUpperCase().replace(/_/g, '-') : null;
  const mode = typeof rawMode === 'string' ? AUDIO_MODE_ALIASES[rawMode] ?? rawMode : null;
  if (mode !== null && CW_MODES.has(mode)) {
    // The observed pitch is a marker with or without a reported width: over
    // the whole audio range it is still where the station sits.
    const pitch = strictlySeen(state, 'cwPitch') ? state.cwPitch : null;
    return finiteNumber(pitch) && pitch > 0
      ? [{ id: 'cw', hz: pitch, label: `CW ${pitch}` }] : null;
  }
  if (mode !== null && RTTY_MODES.has(mode)) {
    const tones = observedRttyTones(caps);
    if (tones === null) return null;
    return [
      { id: 'rtty-mark', hz: tones.markHz, label: `M ${tones.markHz} (default)` },
      { id: 'rtty-space', hz: tones.markHz + tones.shiftHz, label: `S ${tones.markHz + tones.shiftHz} (default)` },
    ];
  }
  return null;
}

/** Map the observed window into the qualified RF frame without copying bins.
 *
 * MOR-5865: the result belongs to the frame that produced the bins. Call it
 * when a frame arrives and keep what it returned with that frame. The frame
 * carries its own axis (TLV 0x02: the carrier and its polarity as they were
 * when its bins were made), so a frame produced before a retune and delivered
 * after the control update keeps 600 Hz where 600 Hz was. Only a frame
 * without the TLV (a sender that states no axis) falls back to the control
 * state at arrival.
 */
export function audioScopeProjection(
  geometry: ScopeGeometry | null,
  state: ServerState | null,
  caps: Capabilities | null,
  frame?: Pick<ScopeFrame, 'audioAxis'> | null,
): import('../scope-frame').ScopeAudioProjection | null {
  if (geometry?.source !== 'audio_fft') return null;
  const span = geometry.view.endHz - geometry.view.startHz;
  const axis = frame?.audioAxis;
  if (axis !== undefined && axis !== null) {
    const spanHz = axis.lower ? axis.carrierHz - geometry.view.startHz : geometry.view.endHz - axis.carrierHz;
    return span > 0 && spanHz > 0
      ? { zero: (axis.carrierHz - geometry.view.startHz) / span, perHz: (axis.lower ? -1 : 1) / span, spanHz }
      : null;
  }
  const window = audioScopeWindow(state, caps);
  if (window === null) return null;
  const dial = state!.main!.freqHz!;
  const carrierHz = dial + window.carrierOffsetHz;
  const sign = window.lower ? -1 : 1;
  const spanHz = window.lower ? carrierHz - geometry.view.startHz : geometry.view.endHz - carrierHz;
  return span > 0 && spanHz > 0
    ? { zero: (carrierHz - geometry.view.startHz) / span, perHz: sign / span, spanHz }
    : null;
}

/**
 * MOR-4604/MOR-5865: THE view every audio_fft surface requests (Audio Scope,
 * the SpectrumPanel in audio mode, the LCD AF scopes). All surfaces share one
 * wire subscription per source (ScopeStream keeps the widest surface's
 * request), so they must agree: one helper. The server crops the FFT to the
 * observed window and anchors a follow view on it, so the request is only the
 * window's audio width: tuning, a mode or a pitch change moves the window on
 * the server and sends no new subscription. Without an observed window (SSB,
 * AM/FM, a missing pitch or tone table) the whole audio range is requested:
 * 24 kHz on one side of the dial, 48 kHz across both.
 */
export function audioScopePassbandView(state: ServerState | null, caps: Capabilities | null): ScopeViewRequest {
  const spanHz = audioScopeWindow(state, caps)?.spanHz ?? FULL_BAND_SPAN_HZ;
  return spanHz >= FULL_BAND_SPAN_HZ
    ? { follow: 'vfo', spanHz: FULL_BAND_SPAN_HZ }
    : { follow: 'vfo', spanHz: Math.ceil(spanHz) };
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
