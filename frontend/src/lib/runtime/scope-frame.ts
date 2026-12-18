import type { ScopeGranted, ScopeRequestState, View } from './scope-view';

/**
 * The level scale a frame states for its bytes (extension TLV 0x01, design
 * 3.7). `levelMax` is the byte value at the top of the scale; the dB pair is
 * the measured scale behind it, kept for a later dB grid.
 */
export interface ScopeLevels {
  readonly levelMax: number;
  readonly dbFloor: number;
  readonly dbPerStep: number;
}

/**
 * MOR-5865: an `audio_fft` frame's own audio axis (extension TLV 0x02).
 * `carrierHz` is the RF of audio 0 Hz and `lower` says the audio axis runs
 * towards lower RF, both as they were when the frame's bins were produced.
 */
export interface ScopeAudioAxis {
  readonly carrierHz: number;
  readonly lower: boolean;
}

export interface ScopeFrame {
  readonly source: 'radio' | 'audio_fft' | 'iq_fft';
  readonly sourceId: string;
  readonly receiver: number | null;
  readonly viewStartHz: number;
  readonly viewEndHz: number;
  readonly coverageStartHz: number;
  readonly coverageEndHz: number;
  readonly width: number;
  readonly pixels: Uint8Array | null;
  readonly outOfRange: boolean;
  readonly epoch: number;
  readonly seq: number;
  readonly sentAtMs: number | null;
  /** MOR-5509 S1: the device-id block (flag 0x04); absent when the frame carries none. */
  readonly deviceId?: string;
  /** MOR-5509 S1: the levels TLV (flag 0x08); absent when the frame states no scale. */
  readonly levels?: ScopeLevels;
  /** MOR-5865: the audio-axis TLV (flag 0x08); absent when the frame carries none. */
  readonly audioAxis?: ScopeAudioAxis;
}

export interface CurrentScopeContext {
  readonly source: ScopeFrame['source'];
  readonly sourceId: string;
  readonly epoch: number;
  readonly mode?: number;
}
export type ScopeParseError = 'short header' | 'message type' | 'pixel length' | 'frequency range' | 'source' | 'flags' | 'source id' | 'sent time'
  | 'device id' | 'extension';
export type ScopeParseResult = { readonly ok: true; readonly frame: ScopeFrame }
  | { readonly ok: false; readonly reason: ScopeParseError };

/** Stringified into the page by the journey witness (operator-journey.spec.ts); must not reference module scope. */
export function parseCurrentScopeFrame(buffer: ArrayBuffer, context: CurrentScopeContext): ScopeParseResult {
  /** Source kinds in header byte 1 order. */
  const SCOPE_SOURCES = ['radio', 'audio_fft', 'iq_fft'] as const;
  /** Header `<BBBBHHIIqdddd`: type, source, flags, source-id length, receiver, width, epoch, seq, sent-at, view, coverage. */
  const SCOPE_HEADER_BYTES = 56;
  /**
   * MOR-5509 S1 (design 3.7) flag bits: 0x01 out of range, 0x02 pixels, 0x04
   * device-id block, 0x08 extension area. A bit outside this mask, like a
   * source kind outside `SCOPE_SOURCES`, is a newer sender's: the frame is
   * refused (`flags` / `source`) and the stream drops it without clearing the
   * live trace. Future per-frame facts are TLVs, never new bits.
   */
  const SCOPE_KNOWN_FLAGS = 0x0F;
  /** Extension TLV type 0x01: u8 level_max, f32 LE db_floor, f32 LE db_per_step. */
  const SCOPE_TLV_LEVELS = 0x01;
  const SCOPE_LEVELS_BYTES = 9;
  /** Extension TLV type 0x02: u8 lower, f64 LE carrier Hz. */
  const SCOPE_TLV_AXIS = 0x02;
  const SCOPE_AXIS_BYTES = 9;

  function validScopeLevels(levels: ScopeLevels): boolean {
    return Number.isInteger(levels.levelMax) && levels.levelMax >= 0 && levels.levelMax <= 255
      && Number.isFinite(levels.dbFloor) && Number.isFinite(levels.dbPerStep) && levels.dbPerStep > 0;
  }

  /** The identity alphabet both decoders accept: printable ASCII, non-empty. */
  function scopeIdentity(bytes: Uint8Array): string | null {
    return bytes.length === 0 || bytes.some(byte => byte < 33 || byte > 126)
      ? null : String.fromCharCode(...bytes);
  }

  /**
   * The extension area: u16 LE total length, then `u8 type, u8 len, value[len]`
   * records. An unknown type is skipped by its length; a known type with the
   * wrong length, or a record running past the area, is a malformed frame.
   */
  function parseScopeExtension(wire: DataView, start: number): { ok: true; levels?: ScopeLevels; audioAxis?: ScopeAudioAxis; end: number } | { ok: false } {
    const malformed = { ok: false as const };
    if (start + 2 > wire.byteLength) return malformed;
    const end = start + 2 + wire.getUint16(start, true);
    if (end > wire.byteLength) return malformed;
    let levels: ScopeLevels | undefined;
    let audioAxis: ScopeAudioAxis | undefined;
    let offset = start + 2;
    while (offset < end) {
      if (offset + 2 > end) return malformed;
      const type = wire.getUint8(offset);
      const length = wire.getUint8(offset + 1);
      offset += 2;
      if (offset + length > end) return malformed;
      if (type === SCOPE_TLV_LEVELS) {
        if (length !== SCOPE_LEVELS_BYTES || levels !== undefined) return malformed;
        const levelMax = wire.getUint8(offset);
        const dbFloor = wire.getFloat32(offset + 1, true);
        const dbPerStep = wire.getFloat32(offset + 5, true);
        if (!validScopeLevels({ levelMax, dbFloor, dbPerStep })) return malformed;
        levels = Object.freeze({ levelMax, dbFloor, dbPerStep });
      } else if (type === SCOPE_TLV_AXIS) {
        if (length !== SCOPE_AXIS_BYTES || audioAxis !== undefined) return malformed;
        const lower = wire.getUint8(offset);
        const carrierHz = wire.getFloat64(offset + 1, true);
        if (lower > 1 || !Number.isFinite(carrierHz) || carrierHz < 0) return malformed;
        audioAxis = Object.freeze({ carrierHz, lower: lower === 1 });
      }
      offset += length;
    }
    return { ok: true, levels, audioAxis, end };
  }

  if (buffer.byteLength < SCOPE_HEADER_BYTES) return { ok: false, reason: 'short header' };
  const wire = new DataView(buffer);
  if (wire.getUint8(0) !== 2) return { ok: false, reason: 'message type' };
  const source = SCOPE_SOURCES[wire.getUint8(1)];
  if (source === undefined) return { ok: false, reason: 'source' };
  const flags = wire.getUint8(2);
  if ((flags & ~SCOPE_KNOWN_FLAGS) !== 0) return { ok: false, reason: 'flags' };
  const identityLength = wire.getUint8(3);
  const width = wire.getUint16(6, true);
  const hasPixels = (flags & 2) !== 0;
  // The payload follows the source id, then the device-id block, then the extension area.
  const identityFits = identityLength > 0 && SCOPE_HEADER_BYTES + identityLength <= buffer.byteLength;
  let offset = SCOPE_HEADER_BYTES + identityLength;
  let deviceId: string | undefined;
  if ((flags & 4) !== 0) {
    // `u8 len` + printable ASCII: a missing length byte, an empty id, an unprintable
    // byte or an id running past the frame is a malformed block.
    if (offset >= buffer.byteLength) return { ok: false, reason: 'device id' };
    const deviceLength = wire.getUint8(offset);
    offset += 1;
    if (offset + deviceLength > buffer.byteLength) return { ok: false, reason: 'device id' };
    deviceId = scopeIdentity(new Uint8Array(buffer, offset, deviceLength)) ?? undefined;
    if (deviceId === undefined) return { ok: false, reason: 'device id' };
    offset += deviceLength;
  }
  let levels: ScopeLevels | undefined;
  let audioAxis: ScopeAudioAxis | undefined;
  if ((flags & 8) !== 0) {
    const extension = parseScopeExtension(wire, offset);
    if (!extension.ok) return { ok: false, reason: 'extension' };
    levels = extension.levels;
    audioAxis = extension.audioAxis;
    offset = extension.end;
  }
  if (width === 0 || !identityFits || buffer.byteLength !== offset + (hasPixels ? width : 0)) {
    return { ok: false, reason: 'pixel length' };
  }
  const sourceId = scopeIdentity(new Uint8Array(buffer, SCOPE_HEADER_BYTES, identityLength));
  if (sourceId === null) return { ok: false, reason: 'source id' };
  const sentTime = wire.getBigInt64(16, true);
  if (sentTime < -1n || sentTime > BigInt(Number.MAX_SAFE_INTEGER)) return { ok: false, reason: 'sent time' };
  const startHz = wire.getFloat64(24, true);
  const endHz = wire.getFloat64(32, true);
  const coverageStartHz = wire.getFloat64(40, true);
  const coverageEndHz = wire.getFloat64(48, true);
  if (![startHz, endHz, coverageStartHz, coverageEndHz].every(Number.isFinite)
    || startHz < 0 || endHz <= startHz
    || coverageStartHz < startHz || coverageEndHz < coverageStartHz || coverageEndHz > endHz) {
    return { ok: false, reason: 'frequency range' };
  }
  const receiver = wire.getUint16(4, true);
  return { ok: true, frame: Object.freeze({
    source, sourceId, epoch: wire.getUint32(8, true),
    receiver: receiver === 65535 ? null : receiver, seq: wire.getUint32(12, true),
    sentAtMs: sentTime === -1n ? null : Number(sentTime),
    viewStartHz: startHz, viewEndHz: endHz, coverageStartHz, coverageEndHz,
    width, pixels: hasPixels ? new Uint8Array(buffer, offset, width) : null,
    outOfRange: (flags & 1) !== 0,
    ...(deviceId === undefined ? {} : { deviceId }),
    ...(levels === undefined ? {} : { levels }),
    ...(audioAxis === undefined ? {} : { audioAxis }),
  }) };
}

/** Qualify the server's negotiation facts before they enter stream geometry. */
export function parseScopeGranted(message: unknown): ScopeGranted | null {
  if (message === null || typeof message !== 'object') return null;
  const value = message as Record<string, unknown>;
  const view = (input: unknown): input is ScopeGranted['view'] => {
    if (input === null || typeof input !== 'object') return false;
    const candidate = input as Record<string, unknown>;
    return typeof candidate.startHz === 'number' && Number.isFinite(candidate.startHz) && candidate.startHz >= 0
      && typeof candidate.endHz === 'number' && Number.isFinite(candidate.endHz) && candidate.endHz > candidate.startHz;
  };
  // MOR-4392 gate round 1: the grant's coverage is the truthful native
  // coverage and MAY exceed the cropped follow view — only the binary
  // frame (parseCurrentScopeFrame) requires in-view coverage.
  if (value.type !== 'granted' || typeof value.sourceId !== 'string' || !/^[!-~]{1,255}$/.test(value.sourceId)
    || !(value.receiver === null || (Number.isInteger(value.receiver) && (value.receiver as number) >= 0 && (value.receiver as number) < 65535))
    || !view(value.view) || !(value.coverage === null || view(value.coverage))
    || !Number.isInteger(value.width) || (value.width as number) < 1 || (value.width as number) > 65535
    || typeof value.fps !== 'number' || !Number.isFinite(value.fps) || value.fps < 0) return null;
  // MOR-4532: requestSeq and requestState are optional and travel together.
  const tagged = 'requestSeq' in value || 'requestState' in value;
  if (tagged && (!Number.isSafeInteger(value.requestSeq) || (value.requestSeq as number) < 0
    || (value.requestState !== 'pending' && value.requestState !== 'settled'))) return null;
  const granted = { type: 'granted', sourceId: value.sourceId, receiver: value.receiver as number | null,
    view: { ...value.view }, coverage: value.coverage === null ? null : { ...value.coverage }, width: value.width as number, fps: value.fps } as const;
  return tagged
    ? { ...granted, requestSeq: value.requestSeq as number, requestState: value.requestState as ScopeRequestState }
    : granted;
}

/** Freshness is host supplied; each accepted message marks its geometry fresh. */
export type ScopeFreshness = 'fresh' | 'stale';
export interface ScopeGeometry {
  readonly source: ScopeFrame['source'];
  readonly sourceId: string;
  readonly receiver: ScopeFrame['receiver'];
  /** Control-plane scope mode, or presentation fallback zero while unobserved. */
  readonly mode: number;
  readonly width: number;
  readonly view: View;
  readonly coverage: View;
  readonly outOfRange: boolean;
  readonly hasPixels: boolean;
  readonly freshness: ScopeFreshness;
}
/** Affine RF-bin coordinates for an AF axis; the original pixel plane is retained. */
export interface ScopeAudioProjection {
  readonly zero: number;
  readonly perHz: number;
  readonly spanHz: number;
}

export type ScopeHatchReason = 'outOfRange' | 'view wider than coverage' | 'no pixels';

/**
 * MOR-4451: hatch means "this radio cannot deliver this part of the view".
 * An uncovered column is a transient lag — plain background, no hatch, the
 * same treatment the waterfall gives uncovered columns (MOR-4383 fills them
 * with the empty-history background while the row keeps its truthful
 * coverage in the metadata) — when the radio's NATIVE coverage (the
 * truthful native coverage `ScopeGranted.coverage` carries) is as wide as
 * the requested view or wider and only offset: the wire frame is the smaller
 * intersection while the radio catches up. Only a native coverage truly
 * NARROWER than the requested view is a real gap worth hatching. Unknown
 * native (null) keeps today's hatch: without the grant facts a gap cannot
 * be proven transient.
 */
export function shouldHatchCoverageGap(native: View | null, requested: View): boolean {
  if (native === null) return true;
  const nativeSpan = native.endHz - native.startHz;
  const requestedSpan = requested.endHz - requested.startHz;
  if (!(nativeSpan > 0) || !(requestedSpan > 0)) return true;
  // 1 Hz epsilon: wire/view reconstruction can rebuild a window off the
  // requested width (the follow-grant match in SpectrumPanel uses the same
  // tolerance); real shrink adoptions are thousands of times larger.
  return nativeSpan < requestedSpan - 1;
}
export interface ScopeCoverageProjection {
  /** Normalized output columns, with sample coordinates relative to the granted frame view. */
  readonly covered: readonly { readonly start: number; readonly end: number; readonly sampleStart: number; readonly sampleEnd: number }[];
  readonly hatched: readonly { readonly start: number; readonly end: number; readonly reason: ScopeHatchReason }[];
}

export function projectScopeCoverage(
  geometry: ScopeGeometry,
  requested: View,
  native: View | null = null,
): ScopeCoverageProjection {
  const hatch = (reason: ScopeHatchReason): ScopeCoverageProjection => ({ covered: [], hatched: [{ start: 0, end: 1, reason }] });
  // IqFftScope._tx_frame retains pixels while setting the out-of-range flag.
  if (geometry.outOfRange && !geometry.hasPixels) return hatch('outOfRange');
  if (!geometry.hasPixels) return hatch('no pixels');
  const startHz = Math.max(requested.startHz, geometry.view.startHz, geometry.coverage.startHz);
  const endHz = Math.min(requested.endHz, geometry.view.endHz, geometry.coverage.endHz);
  // MOR-4451: a gap against a native coverage as wide as the view (or
  // wider) is the radio lagging behind the follow view — plain background,
  // never a hatch block sliding with each step.
  if (endHz <= startHz) {
    return shouldHatchCoverageGap(native, requested)
      ? hatch('view wider than coverage')
      : { covered: [], hatched: [] };
  }
  const span = requested.endHz - requested.startHz;
  const sampleSpan = geometry.view.endHz - geometry.view.startHz;
  const start = (startHz - requested.startHz) / span;
  const end = (endHz - requested.startHz) / span;
  const hatched: { start: number; end: number; reason: ScopeHatchReason }[] = [];
  if (start > 0) hatched.push({ start: 0, end: start, reason: 'view wider than coverage' });
  if (end < 1) hatched.push({ start: end, end: 1, reason: 'view wider than coverage' });
  return { covered: [{ start, end,
    sampleStart: (startHz - geometry.view.startHz) / sampleSpan,
    sampleEnd: (endHz - geometry.view.startHz) / sampleSpan,
  }], hatched: shouldHatchCoverageGap(native, requested) ? hatched : [] };
}
