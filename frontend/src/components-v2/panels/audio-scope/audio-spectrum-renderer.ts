/**
 * Audio spectrum renderer — draws FFT data INSIDE a filter trapezoid.
 *
 * The trapezoid represents the filter passband. Spectrum line + gradient fill
 * are clipped to the trapezoid shape. Outside the passband nothing is shown.
 *
 * MOR-5865: while the frame's audio projection is known the axis is drawn to
 * scale — the canvas is the granted view, every column reads the bin at its
 * own position in the frame, and the outline sits at the passband's real
 * audio edges, so a tone peaks under its own frequency label. Without a
 * projection (the carrier facts are unobserved) the schematic geometry
 * remains: the outline spans audio 0..filterHz from the carrier.
 */

// ── Types ────────────────────────────────────────────────────────────────────

import {
  measuredPbtRawToHz,
  type ControlDisplayDomain, type PbtRange,
} from '$lib/radio/filter-controls';

import type { ScopeAudioProjection } from '$lib/runtime/scope-frame';
import type { AudioToneMarker } from '$lib/runtime/adapters/scope-adapter';

export interface SpectrumState {
  projection?: ScopeAudioProjection | null;
  edgesLabel?: string | null;
  /** FFT bin amplitudes (0-160 range) */
  pixels: Uint8Array | null;
  /** Effective bandwidth of the FFT data in Hz */
  bandwidth: number;
  /** Filter passband width in Hz */
  filterWidth: number;
  /** Max filter width in Hz (for normalization) */
  filterWidthMax: number;
  /** Native IF-shift in Hz, or non-finite while unread */
  ifShift: number;
  /** PBT inner raw value (0-255, center=128) */
  pbtInner: number;
  /** PBT outer raw value (0-255, center=128) */
  pbtOuter: number;
  /** Published PBT raw↔Hz range (`controls.pbt_inner`); the PBT shift and
   *  twin trapezoids are drawn only when present — absent, not null, when
   *  the radio publishes no usable range, and the renderer never falls back
   *  to the capabilities store behind `pbtRawToHz`. */
  pbtRange?: PbtRange;
  /** The current mode's twin-PBT lattice step in Hz (`pbtStepHz` from the
   *  props layer — 50 in SSB/CW/RTTY, 200 in AM). Absent means the mode has
   *  no twin PBT (FM) or the payload predates the field: there is then no
   *  honest raw→Hz conversion, and the shift reads 0 exactly as a width that
   *  forms no lattice already behaved. Never assumed to be 50. */
  pbtStepHz?: number;
  /** Manual notch active */
  manualNotch: boolean;
  /** Manual notch frequency (0-255 raw, or display units when `notchFreqDomain` is present) */
  notchFreq: number;
  /** Published manual-notch display domain; its presence means `notchFreq`
   *  is in display units placed over the drawn passband, not a 0-255 raw code */
  notchFreqDomain?: ControlDisplayDomain;
  /** Contour level (0=off, >0=active) */
  contour: number;
  /** Contour center frequency offset (0-255 raw) */
  contourFreq: number;
  /** MOR-5865: the passband as audio frequencies (`audioScopePassband`; 0 Hz
   *  is the carrier of `projection`). Read only with a projection, where it
   *  places the outline; absent, the outline spans audio 0..filterHz from
   *  the carrier as before. */
  passband?: { readonly lowHz: number; readonly highHz: number } | null;
  /** MOR-5865: the tones to mark on the axis (`audioScopeToneMarkers`) —
   *  the CW pitch, RTTY mark and space — or null when the mode has none.
   *  Drawn only on a scaled axis, at each tone's own audio frequency. */
  tones?: readonly AudioToneMarker[] | null;
  /** MOR-5865 (R7): the audio the canvas shows (`audioScopeDisplayWindow`) —
   *  audio Hz at the canvas's left and right edge, read only with a
   *  projection. Absent or null, the canvas is the whole frame. */
  display?: { readonly fromHz: number; readonly toHz: number } | null;
}

export type AudioTrapezoid = readonly [number, number, number, number];

/** Bottom-left, top-left, top-right and bottom-right x coordinates. */
export function audioTrapezoidGeometry(
  xOf: (hz: number) => number, passband: { readonly lowHz: number; readonly highHz: number },
  slopeCap: number, shifts: readonly number[] = [0],
): AudioTrapezoid[] {
  return shifts.map((shift) => {
    const a = xOf(passband.lowHz + shift), b = xOf(passband.highHz + shift);
    const left = Math.min(a, b), right = Math.max(a, b);
    const slope = Math.min(slopeCap, Math.max(0, (right - left) / 2 - 2));
    return [left, left + slope, right - slope, right];
  });
}

/** Append a trapezoid path; sequential clips intersect multiple PBT outlines. */
export function audioTrapezoidPath(ctx: CanvasRenderingContext2D, polygon: AudioTrapezoid, top: number, bottom: number): void {
  ctx.beginPath();
  ctx.moveTo(polygon[0], bottom);
  ctx.lineTo(polygon[1], top);
  ctx.lineTo(polygon[2], top);
  ctx.lineTo(polygon[3], bottom);
  ctx.closePath();
}

// ── Constants ────────────────────────────────────────────────────────────────

const MAX_AMPLITUDE = 160;
const TOP_LABEL_H = 18;    // "Filter: XXXX Hz" at top
const BOTTOM_LABEL_H = 16; // frequency ticks at bottom

const SPECTRUM_STROKE = 'rgba(0, 220, 220, 0.9)';
const TRAPEZOID_STROKE = 'rgba(240, 240, 240, 0.8)';
const TRAPEZOID_FILL = 'rgba(40, 100, 140, 0.08)';
const NOTCH_COLOR = 'rgba(255, 80, 40, 0.5)';
const CONTOUR_COLOR = 'rgba(180, 140, 255, 0.4)';
const GRID_LINE_COLOR = 'rgba(255, 255, 255, 0.06)';
const GRID_LABEL_COLOR = 'rgba(255, 255, 255, 0.35)';
const FILTER_LABEL_COLOR = 'rgba(180, 220, 255, 0.7)';
const TONE_MARKER_COLOR = 'rgba(255, 196, 60, 0.85)';

// MOR-5865: the trace's ONLY smoothing — a per-column exponential average
// over frames, in this one place. Light on purpose: 0.5 blends half of the
// new frame into the running mean (a ~2-frame, ~100 ms time constant at the
// source's 20 fps), so a steady tone's peak holds still while modulation
// detail (a syllable, a keying edge) still shows. Nothing is averaged
// across columns: each column reads its own bin alone. It replaces the
// asymmetric attack 0.55 / decay 0.25, whose ~550 ms release tail kept
// peaks on screen long after the audio had moved off them.
const TRACE_TEMPORAL_SMOOTHING = 0.5;

/** Per-instance renderer state (avoids module-level singleton sharing). */
export class AudioSpectrumRendererState {
  smoothed: Float32Array | null = null;
  animFilterWidth = 0;
  points = new Float32Array(0);
  readonly background = document.createElement('canvas');
  readonly overlay = document.createElement('canvas');
  cached: SpectrumState | null = null;
  width = 0; height = 0; backingW = 0; backingH = 0;
  cachedFilterWidth = 0;
  gradient: CanvasGradient | null = null;

  reset(): void {
    this.smoothed = null;
    this.animFilterWidth = 0;
  }
}

// ── Frequency label helpers ──────────────────────────────────────────────────

function formatHz(hz: number): string {
  const abs = Math.abs(hz);
  const sign = hz < 0 ? '−' : '+';
  if (abs >= 1000) {
    const k = abs / 1000;
    return `${sign}${k % 1 === 0 ? k.toFixed(0) : k.toFixed(1)}k`;
  }
  return `${sign}${abs}`;
}

/** Unsigned audio-Hz tick text for the passband axis ('0', '500', '1k', '1.5k'). */
function formatAudioHz(hz: number): string {
  if (hz >= 1000) {
    const k = hz / 1000;
    return `${k % 1 === 0 ? k.toFixed(0) : k.toFixed(1)}k`;
  }
  return `${hz}`;
}

/** The source bin one trace screen column reads, and whether it fell outside the frame. */
export interface TraceSample {
  readonly index: number;
  readonly outOfFrame: boolean;
  /**
   * MOR-5865 (R7): every frame column the canvas column covers, inclusive.
   * `index` alone where the column covers one bin; equal to `index` unless
   * `coordinateOf` is given.
   */
  readonly first: number;
  readonly last: number;
}

/**
 * The one trace bin mapping: column `i` of `columns` across the drawn region
 * reads audio 0..filterHz from the carrier through the RF projection when the
 * frame geometry is known, else the positive half of a symmetric frame.
 */
export function audioSpectrumTraceSample(
  i: number,
  columns: number,
  pixelCount: number,
  filterHz: number,
  halfBw: number,
  projection: ScopeAudioProjection | null | undefined,
  filterOverlay: boolean,
): TraceSample {
  const barFrac = i / columns;
  const dcIdx = Math.floor(pixelCount / 2);
  const passbandFrac = filterOverlay && Number.isFinite(halfBw) && halfBw > 0
    ? Math.min(1, filterHz / halfBw) : 1;
  const coordinate = projection
    ? projection.zero + barFrac * (filterOverlay ? filterHz : halfBw) * projection.perHz
    : null;
  const index = coordinate === null
    ? (filterOverlay ? dcIdx + Math.floor(barFrac * passbandFrac * (pixelCount - dcIdx)) : Math.floor(barFrac * pixelCount))
    : Math.floor(coordinate * pixelCount);
  return {
    index: Math.max(0, Math.min(pixelCount - 1, index)),
    outOfFrame: coordinate !== null && (coordinate < 0 || coordinate > 1),
    first: Math.max(0, Math.min(pixelCount - 1, index)), last: Math.max(0, Math.min(pixelCount - 1, index)),
  };
}

/**
 * MOR-5865: the source bin canvas column `x` reads on an axis drawn to
 * scale. The canvas is then exactly the granted view, so the column reads
 * the bin at its own position in the frame and no bin is skipped.
 *
 * MOR-5865 (R7): with `coordinateOf` — the frame coordinate (0..1 across
 * the frame) of a canvas position — the canvas shows a display window
 * inside the frame (`audioScopeDisplayWindow`), and a column may cover
 * several frame columns: it then reports all of them (`first..last`) so the
 * caller holds the maximum. A frame finer than the canvas never loses a
 * tone between two columns that way.
 */
export function audioAxisTraceSample(
  x: number, width: number, pixelCount: number,
  coordinateOf?: (x: number) => number,
): TraceSample {
  if (coordinateOf === undefined) {
    const coordinate = (x + 0.5) / width;
    const column = Math.max(0, Math.min(pixelCount - 1, Math.floor(coordinate * pixelCount)));
    return { index: column, outOfFrame: coordinate < 0 || coordinate > 1, first: column, last: column };
  }
  const from = coordinateOf(x), to = coordinateOf(x + 1);
  const lo = Math.min(from, to), hi = Math.max(from, to);
  if (hi <= 0 || lo >= 1) return { index: 0, outOfFrame: true, first: 0, last: -1 };
  const clamp = (column: number) => Math.max(0, Math.min(pixelCount - 1, column));
  const first = clamp(Math.floor(lo * pixelCount));
  const last = clamp(Math.ceil(hi * pixelCount) - 1);
  const index = clamp(Math.floor(((lo + hi) / 2) * pixelCount));
  return { index, outOfFrame: false, first, last };
}

/** Sample a screen column from uniform frame columns, interpolating on
 * enlargement and preserving peaks when multiple columns fit in a pixel. */
export function sampleAudioAxis(pixels: Uint8Array, from: number, to: number): number {
  if (!pixels.length || Math.max(from, to) <= 0 || Math.min(from, to) >= 1) return 0;
  const lo = Math.max(0, Math.min(from, to));
  const hi = Math.min(1, Math.max(from, to));
  if ((hi - lo) * pixels.length > 1) {
    let peak = 0;
    for (let i = Math.floor(lo * pixels.length); i < Math.min(pixels.length, Math.ceil(hi * pixels.length)); i++) {
      peak = Math.max(peak, pixels[i]);
    }
    return peak;
  }
  const position = Math.max(0, Math.min(pixels.length - 1, (from + to) * 0.5 * pixels.length - 0.5));
  const first = Math.floor(position);
  const fraction = position - first;
  let value = pixels[first] * (1 - fraction) + pixels[Math.min(first + 1, pixels.length - 1)] * fraction;
  // Preserve a real local peak in every screen column intersecting its bin.
  for (let i = Math.floor(lo * pixels.length); i < Math.min(pixels.length, Math.ceil(hi * pixels.length)); i++) {
    const left = pixels[Math.max(0, i - 1)], right = pixels[Math.min(pixels.length - 1, i + 1)];
    if (pixels[i] >= left && pixels[i] >= right && (pixels[i] > left || pixels[i] > right)) value = Math.max(value, pixels[i]);
  }
  return value;
}

// ── Audio axis ticks ────────────────────────────────────────────────────────

/** Widest estimate of a 9 px system-ui tick label: 6 px per glyph. */
function tickLabelWidth(label: string): number {
  return label.length * 6;
}

/** Gap between neighbouring tick centres that keeps their labels apart. */
const MIN_TICK_PX = 40;

/** The smallest 1/2/5×10ⁿ step whose ticks lie at least `MIN_TICK_PX` apart
 *  across an axis `pxSpan` wide that covers `hzSpan`. */
export function chooseAxisStep(hzSpan: number, pxSpan: number): number {
  if (!(hzSpan > 0) || !(pxSpan > 0)) return 1;
  const minimum = hzSpan * (MIN_TICK_PX / pxSpan);
  const decade = 10 ** Math.floor(Math.log10(minimum));
  return [1, 2, 5, 10].map((multiple) => multiple * decade).find((step) => step >= minimum) ?? decade;
}

export interface AxisTick {
  readonly hz: number;
  readonly x: number;
  readonly label: string;
}

/**
 * MOR-5865: the round-frequency ticks of an audio axis. `xOf` places a
 * frequency on the canvas (it decreases to the right on a mirrored,
 * lower-sideband axis); `hzFrom`/`hzTo` are the frequencies at the axis ends.
 * The step follows the span and the pixel width, so no two labels overlap,
 * and a label a canvas edge would cut off is left out.
 */
export function audioAxisTicks(
  xOf: (hz: number) => number, hzFrom: number, hzTo: number, width: number,
): AxisTick[] {
  const low = Math.min(hzFrom, hzTo);
  const high = Math.max(hzFrom, hzTo);
  const step = chooseAxisStep(high - low, Math.abs(xOf(high) - xOf(low)));
  const ticks: AxisTick[] = [];
  for (let index = Math.ceil(low / step); index * step <= high + step * 1e-9; index += 1) {
    const hz = index * step;
    const label = hz < 0 ? `−${formatAudioHz(-hz)}` : formatAudioHz(hz);
    const x = xOf(hz);
    const half = tickLabelWidth(label) / 2;
    if (x - half >= 0 && x + half <= width) ticks.push({ hz, x, label });
  }
  return ticks;
}

// ── Main render ──────────────────────────────────────────────────────────────

export function renderAudioSpectrum(
  ctx: CanvasRenderingContext2D,
  width: number,
  height: number,
  state: SpectrumState,
  rs: AudioSpectrumRendererState,
): void {
  const { pixels, bandwidth, filterWidth, filterWidthMax, ifShift, pbtInner, pbtOuter,
          pbtRange, pbtStepHz, manualNotch, notchFreq, notchFreqDomain, contour, contourFreq } = state;

  const trapTop = TOP_LABEL_H;
  const trapBottom = height - BOTTOM_LABEL_H;
  const trapH = trapBottom - trapTop;
  if (trapH < 10) return;

  // ── Animate filter width ──
  if (Number.isFinite(filterWidth) && filterWidth > 0) {
    if (rs.animFilterWidth === 0) rs.animFilterWidth = filterWidth;
    const fwDiff = filterWidth - rs.animFilterWidth;
    rs.animFilterWidth += fwDiff * (Math.abs(fwDiff) > 200 ? 0.5 : 0.15);
    if (Math.abs(fwDiff) <= 1) rs.animFilterWidth = filterWidth;
  }

  // Zero means no width has been reported. Draw an unclipped trace whenever
  // the current readout is unknown, retaining animation state for its return.
  // ── Trapezoid geometry ──
  const totalHalfW = width * 0.45;
  const whiskerLeft = width / 2 - totalHalfW;
  const whiskerRight = width / 2 + totalHalfW;

  // MOR-2497 step 2: PBT raw -> Hz on the measured lattice, whose span is the
  // CURRENT filter width and whose spacing is the current mode's passed
  // `pbtStepHz`. No published range, no declared step, or a width that forms
  // no lattice ⇒ no honest Hz conversion and the shift stays 0, exactly as an
  // absent range already left it. `filterWidth` is the observed width, not the
  // animated `rs.animFilterWidth` the geometry below tweens through: a value
  // mid-tween is not a width the radio is in, and the lattice is only defined
  // at widths it is.
  // Averaged in Hz rather than in raw. Raw steps are unevenly spaced on the
  // lattice (alternating 3 and 4 raw units at a 3600 Hz filter), so the mean of
  // two raws can land on a position neither edge occupies, while Hz positions
  // are exactly one step apart. This is also how `deriveIfShift` combines the
  // two edges for the passband display, which the scope compares against.
  const innerPbtHz = pbtRange && pbtStepHz !== undefined ? measuredPbtRawToHz(pbtInner, filterWidth, pbtStepHz) : null;
  const outerPbtHz = pbtRange && pbtStepHz !== undefined ? measuredPbtRawToHz(pbtOuter, filterWidth, pbtStepHz) : null;
  const avgPbtHz = innerPbtHz !== null && outerPbtHz !== null
    ? (innerPbtHz + outerPbtHz) / 2
    : 0;
  // PBT profiles keep their existing measured-lattice centre. A profile
  // without PBT supplies the radio's signed native IF-shift instead; zero
  // keeps the established baseband-centred geometry.
  const centerOffsetHz = pbtRange ? avgPbtHz : ifShift;
  const showFilterOverlay = Number.isFinite(filterWidth) && filterWidth > 0 && rs.animFilterWidth > 0
    && Number.isFinite(centerOffsetHz) && Number.isFinite(filterWidthMax);
  const shiftRef = Math.max(rs.animFilterWidth, filterWidthMax * 0.5);
  const halfBw = state.projection?.spanHz ?? bandwidth / 2;
  // The legacy trace spans audio 0..filterHz from the carrier; the same value
  // drives the legacy bin mapping below and the raw notch overlay.
  const filterHz = Math.round(rs.animFilterWidth);
  // MOR-5865: with the frame's projection the axis is drawn to scale — the
  // canvas is the granted view. `xOf` places an audio frequency on it (to
  // the left on a mirrored, lower-sideband axis) and the outline sits at the
  // passband's real edges, `state.passband` moved by the shift above.
  const projection = state.projection ?? null;
  // MOR-5865 (R7): with a display window the canvas shows that slice of
  // audio (0..4 kHz by default) out of the whole-range frame: `xOf`/`hzAt`
  // place a frequency on the canvas, and `frameAt` a canvas position in the
  // frame. Without one the canvas is the frame itself.
  const shown = state.display ?? null;
  const shownSpan = shown === null ? 0 : shown.toHz - shown.fromHz;
  const windowed = projection !== null && shown !== null && shownSpan !== 0;
  const axis = projection && projection.perHz !== 0 && Number.isFinite(projection.zero) ? {
    xOf: (hz: number) => windowed ? width * (hz - shown!.fromHz) / shownSpan
      : width * (projection.zero + hz * projection.perHz),
    hzAt: (x: number) => windowed ? shown!.fromHz + (x / width) * shownSpan
      : (x / width - projection.zero) / projection.perHz,
    pxPerHz: windowed ? width / Math.abs(shownSpan) : width * projection.perHz,
  } : null;
  /** The frame coordinate (0..1) of a canvas position on a windowed axis. */
  const frameAt = windowed
    ? (x: number) => projection!.zero + (shown!.fromHz + (x / width) * shownSpan) * projection!.perHz
    : undefined;
  const slopeCap = trapH * 0.35;
  let slopeExtra = slopeCap;
  let topHalfW: number;
  let cx: number;
  // MOR-5865 (R6): on a scaled axis the outline is the observed passband
  // (`audioScopeWindow`) at its own audio edges — never moved by an IF shift
  // when no PBT displacement is available — and without one no trapezoid is
  // drawn: the frame is already the window, so the whole canvas is trace.
  // It is the framed receiver's (MAIN's) own fact: it is drawn whether or
  // not the ACTIVE receiver reports a width (SUB selected with none).
  const drawOutline = axis && state.passband != null ? true : showFilterOverlay && !axis && state.passband !== null;
  const scaledPbt = !!(axis && state.passband && pbtRange && innerPbtHz !== null && outerPbtHz !== null
    && (pbtInner !== 128 || pbtOuter !== 128));
  const scaledPolygons = axis && state.passband
    ? audioTrapezoidGeometry(axis.xOf, state.passband, slopeCap, scaledPbt ? [innerPbtHz!, outerPbtHz!] : [0]) : [];
  if (axis && state.passband) {
    const lo = Math.max(...scaledPolygons.map((p) => p[0]));
    const hi = Math.min(...scaledPolygons.map((p) => p[3]));
    cx = (lo + hi) / 2;
    slopeExtra = Math.min(slopeCap, Math.max(0, (hi - lo) / 2 - 2));
    topHalfW = Math.max(0, (hi - lo) / 2 - slopeExtra);
  } else if (axis) {
    cx = width / 2;
    slopeExtra = 0;
    topHalfW = width / 2;
  } else {
    const filterRatio = Math.max(0.05, Math.min(1, rs.animFilterWidth / Math.max(1, filterWidthMax))) * 0.75;
    topHalfW = Math.max(trapH * 0.08, (totalHalfW - slopeCap) * filterRatio);
    cx = showFilterOverlay ? width / 2 + (centerOffsetHz / shiftRef) * totalHalfW * 0.6 : width / 2;
  }
  const tl = cx - topHalfW;
  const tr = cx + topHalfW;
  const bl = cx - topHalfW - slopeExtra;
  const br = cx + topHalfW + slopeExtra;
  const target = ctx;
  const redraw = audioStaticChanged(rs, ctx, width, height, state);
  if (redraw) {
    rs.gradient = null;
    rs.background.width = ctx.canvas.width; rs.background.height = ctx.canvas.height;
    rs.overlay.width = ctx.canvas.width; rs.overlay.height = ctx.canvas.height;
    ctx = rs.background.getContext('2d')!;
    ctx.setTransform(rs.background.width / width, 0, 0, rs.background.height / height, 0, 0);
    ctx.fillStyle = 'rgba(8, 12, 18, 0.95)'; ctx.fillRect(0, 0, width, height);
  // ── Filter label (top) ──
  // Skipped entirely when non-finite — see `showFilterOverlay` above.
  const filterLabel = showFilterOverlay ? `Filter: ${Math.round(rs.animFilterWidth)} Hz` : null;
  if (filterLabel) {
    ctx.font = '11px system-ui, sans-serif';
    ctx.textAlign = 'center';
    ctx.fillStyle = FILTER_LABEL_COLOR;
    ctx.fillText(filterLabel, width / 2, TOP_LABEL_H - 5);
  }

  if (state.edgesLabel) {
    ctx.font = '11px system-ui, sans-serif';
    const labelWidth = ctx.measureText(state.edgesLabel).width;
    const overlaps = labelWidth > width - 12 || (filterLabel !== null &&
      width - 6 - labelWidth <= width / 2 + ctx.measureText(filterLabel).width / 2);
    ctx.textAlign = overlaps ? 'center' : 'right';
    ctx.fillStyle = FILTER_LABEL_COLOR;
    if (overlaps && labelWidth > width - 12) {
      ctx.font = '9px system-ui, sans-serif';
    }
    if (overlaps && ctx.measureText(state.edgesLabel).width > width - 12) {
      const maxWidth = width - 12;
      let remaining = state.edgesLabel;
      let line = 0;
      while (remaining) {
        if (ctx.measureText(remaining).width <= maxWidth) {
          ctx.fillText(remaining, width / 2, TOP_LABEL_H + 7 + line * 12);
          break;
        }
        // Prefer the most balanced word split when both halves fit.
        let split = -1;
        let bestWidth = Infinity;
        for (const match of remaining.matchAll(/ /g)) {
          const index = match.index!;
          if (index === 0 || index === remaining.length - 1) continue;
          const wider = Math.max(ctx.measureText(remaining.slice(0, index)).width,
            ctx.measureText(remaining.slice(index + 1)).width);
          if (wider <= maxWidth && wider < bestWidth) { split = index; bestWidth = wider; }
        }
        if (split >= 0) {
          ctx.fillText(remaining.slice(0, split), width / 2, TOP_LABEL_H + 7 + line++ * 12);
          remaining = remaining.slice(split + 1);
          continue;
        }
        // No two word-boundary lines fit: break at a measured character boundary.
        let end = 0;
        for (const char of remaining) {
          const next = end + char.length;
          if (ctx.measureText(remaining.slice(0, next)).width <= maxWidth) end = next;
        }
        if (end === 0) break; // A single glyph cannot fit in the available width.
        ctx.fillText(remaining.slice(0, end), width / 2, TOP_LABEL_H + 7 + line++ * 12);
        remaining = remaining.slice(end);
      }
    } else {
      ctx.fillText(state.edgesLabel, overlaps ? width / 2 : width - 6, TOP_LABEL_H - 5 + (overlaps ? 12 : 0));
    }
  }

  // ── Frequency grid labels (bottom) ──
  ctx.font = '9px system-ui, sans-serif';
  ctx.textAlign = 'center';
  ctx.fillStyle = GRID_LABEL_COLOR;
  ctx.strokeStyle = GRID_LINE_COLOR;
  ctx.lineWidth = 1;

  // MOR-5865: the axis labels the frequencies the trace is drawn at, so a
  // tone sits under its own label — the frame's own audio range across the
  // canvas on a scaled axis; audio 0..filterHz across the legacy outline's
  // bottom edge [bl, br] (MOR-4604).
  const passbandTicks = axis ? audioAxisTicks(axis.xOf, axis.hzAt(0), axis.hzAt(width), width)
    : showFilterOverlay && filterHz > 0
      ? audioAxisTicks((hz) => bl + (hz / filterHz) * (br - bl), 0, filterHz, width) : null;
  if (passbandTicks) {
    for (const { hz, x, label } of passbandTicks) {
      ctx.fillText(label, x, height - 3);
      if (hz === 0) continue;
      ctx.beginPath();
      ctx.moveTo(x, trapTop);
      ctx.lineTo(x, trapBottom);
      ctx.stroke();
    }
  } else {
    const step = chooseAxisStep(2 * halfBw, width);

    // Center label
    ctx.fillText('0', width / 2, height - 3);
    ctx.beginPath();
    ctx.moveTo(cx, trapTop);
    ctx.lineTo(cx, trapBottom);
    ctx.stroke();

    for (let hz = step; hz <= halfBw; hz += step) {
      const frac = hz / halfBw;
      const xPlus = width / 2 + frac * (width / 2);
      const xMinus = width / 2 - frac * (width / 2);
      const plus = formatHz(hz);
      const minus = formatHz(-hz);
      if (xPlus + tickLabelWidth(plus) / 2 <= width) ctx.fillText(plus, xPlus, height - 3);
      if (xMinus - tickLabelWidth(minus) / 2 >= 0) ctx.fillText(minus, xMinus, height - 3);
      // Grid lines (subtle)
      ctx.beginPath();
      ctx.moveTo(xPlus, trapTop);
      ctx.lineTo(xPlus, trapBottom);
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(xMinus, trapTop);
      ctx.lineTo(xMinus, trapBottom);
      ctx.stroke();
    }
  }

  // ── Draw trapezoid outline + whiskers ──
  // Skipped entirely when non-finite — see `showFilterOverlay` above, and on
  // a scaled axis without an observed passband — see `drawOutline`.
  const pbtActive = pbtInner !== 128 || pbtOuter !== 128;

  if (drawOutline) {
    if (scaledPbt) {
      scaledPolygons.forEach((polygon, index) => {
        ctx.strokeStyle = index === 0 ? 'rgba(80, 180, 255, 0.7)' : 'rgba(255, 160, 60, 0.7)';
        ctx.lineWidth = 1.5;
        audioTrapezoidPath(ctx, polygon, trapTop, trapBottom);
        ctx.stroke();
      });
    } else if (pbtActive && pbtRange && !axis) {
      // Twin PBT: draw two separate trapezoids with distinct colors
      const innerHz = innerPbtHz ?? 0;
      const outerHz = outerPbtHz ?? 0;
      // Each edge's own displacement from the shifted passband centre — the
      // established schematic offset; a scaled axis never gets here.
      const centreAt = (hz: number): number => width / 2 + (hz / shiftRef) * totalHalfW * 0.6;

      // Inner PBT trapezoid (cyan/blue)
      const innerCx = centreAt(innerHz);
      const iTl = innerCx - topHalfW;
      const iTr = innerCx + topHalfW;
      const iBl = innerCx - topHalfW - slopeExtra;
      const iBr = innerCx + topHalfW + slopeExtra;

      ctx.strokeStyle = 'rgba(80, 180, 255, 0.7)';
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(whiskerLeft, trapBottom);
      ctx.lineTo(iBl, trapBottom);
      ctx.lineTo(iTl, trapTop);
      ctx.lineTo(iTr, trapTop);
      ctx.lineTo(iBr, trapBottom);
      ctx.lineTo(whiskerRight, trapBottom);
      ctx.stroke();

      // Outer PBT trapezoid (orange)
      const outerCx = centreAt(outerHz);
      const oTl = outerCx - topHalfW;
      const oTr = outerCx + topHalfW;
      const oBl = outerCx - topHalfW - slopeExtra;
      const oBr = outerCx + topHalfW + slopeExtra;

      ctx.strokeStyle = 'rgba(255, 160, 60, 0.7)';
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(oBl, trapBottom);
      ctx.lineTo(oTl, trapTop);
      ctx.lineTo(oTr, trapTop);
      ctx.lineTo(oBr, trapBottom);
      ctx.stroke();
    } else {
      // No PBT: single white trapezoid
      ctx.strokeStyle = TRAPEZOID_STROKE;
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(whiskerLeft, trapBottom);
      ctx.lineTo(bl, trapBottom);
      ctx.lineTo(tl, trapTop);
      ctx.lineTo(tr, trapTop);
      ctx.lineTo(br, trapBottom);
      ctx.lineTo(whiskerRight, trapBottom);
      ctx.stroke();
    }

    // Light fill inside trapezoid
    ctx.fillStyle = TRAPEZOID_FILL;
    ctx.beginPath();
    ctx.moveTo(bl, trapBottom);
    ctx.lineTo(tl, trapTop);
    ctx.lineTo(tr, trapTop);
    ctx.lineTo(br, trapBottom);
    ctx.closePath();
    ctx.fill();
  }

  }
  ctx = target;
  ctx.clearRect(0, 0, width, height);
  ctx.drawImage(rs.background, 0, 0, width, height);

  // ── Spectrum: gradient fill + line, clipped to trapezoid ──
  if (pixels && pixels.length > 0) {
    const botLeft = drawOutline ? Math.max(0, Math.floor(axis ? Math.max(...scaledPolygons.map((p) => p[0])) : bl)) : 0;
    const botRight = drawOutline ? Math.min(width, Math.ceil(axis ? Math.min(...scaledPolygons.map((p) => p[3])) : br)) : width;
    const numPoints = botRight - botLeft;
    if (numPoints > 0) {
    if (!rs.smoothed || rs.smoothed.length < width) {
      const smoothed = new Float32Array(width);
      if (rs.smoothed) smoothed.set(rs.smoothed);
      rs.smoothed = smoothed;
    }
    if (rs.points.length < width) rs.points = new Float32Array(width);
    const points = rs.points;

    for (let i = 0; i < numPoints; i++) {
      const x = botLeft + i;

      // Map x position to its audio frequency's bin: the column's own place
      // in the frame on a scaled axis (MOR-5865), the legacy mapping otherwise.
      const sample = axis
        ? audioAxisTraceSample(x, width, pixels.length, frameAt)
        : audioSpectrumTraceSample(i, numPoints, pixels.length, filterHz, halfBw,
          state.projection, drawOutline);
      // MOR-5865 (R7): a canvas column that covers several frame columns
      // shows the tallest of them, as the hub's own resampling does.
      const raw = axis
        ? Math.min(MAX_AMPLITUDE, sampleAudioAxis(pixels, frameAt ? frameAt(x) : x / width,
          frameAt ? frameAt(x + 1) : (x + 1) / width))
        : sample.outOfFrame ? 0 : Math.min(pixels[sample.index], MAX_AMPLITUDE);
      const rawAmp = raw / MAX_AMPLITUDE;

      // The one temporal smoothing (see TRACE_TEMPORAL_SMOOTHING).
      const prev = rs.smoothed[i];
      rs.smoothed[i] = prev + (rawAmp - prev) * TRACE_TEMPORAL_SMOOTHING;

      // Clip to trapezoid height at this x
      const distFromCenter = Math.abs(x - cx);
      let maxFrac: number;
      if (axis || !drawOutline || distFromCenter <= topHalfW) {
        maxFrac = 1;
      } else if (distFromCenter <= topHalfW + slopeExtra) {
        maxFrac = 1 - (distFromCenter - topHalfW) / slopeExtra;
      } else {
        maxFrac = 0;
      }

      const amp = Math.min(rs.smoothed[i], maxFrac);
      points[i] = trapBottom - amp * trapH;
    }

    // Clip rendering to trapezoid shape
    ctx.save();
    if (drawOutline) {
      const polygons: AudioTrapezoid[] = axis ? scaledPolygons : [[bl, tl, tr, br]];
      for (const polygon of polygons) {
        audioTrapezoidPath(ctx, polygon, trapTop, trapBottom);
        ctx.clip();
      }
    }

    // Gradient fill under spectrum line
    ctx.beginPath();
    ctx.moveTo(botLeft, trapBottom);
    for (let i = 0; i < numPoints; i++) {
      ctx.lineTo(botLeft + i, points[i]);
    }
    ctx.lineTo(botRight, trapBottom);
    ctx.closePath();

    if (!rs.gradient || redraw) {
      const grad = ctx.createLinearGradient(0, trapTop, 0, trapBottom);
      grad.addColorStop(0, 'rgba(0, 220, 180, 0.45)');
      grad.addColorStop(0.4, 'rgba(0, 180, 220, 0.25)');
      grad.addColorStop(1, 'rgba(0, 120, 200, 0.05)');
      rs.gradient = grad;
    }
    ctx.fillStyle = rs.gradient;
    ctx.fill();

    // Spectrum line on top
    ctx.beginPath();
    ctx.moveTo(botLeft, points[0]);
    for (let i = 1; i < numPoints; i++) {
      ctx.lineTo(botLeft + i, points[i]);
    }
    ctx.strokeStyle = SPECTRUM_STROKE;
    ctx.lineWidth = 1.5;
    ctx.stroke();

    ctx.restore(); // remove clip
    }
  }

  if (redraw) {
    ctx = rs.overlay.getContext('2d')!;
    ctx.setTransform(rs.overlay.width / width, 0, 0, rs.overlay.height / height, 0, 0);
  // ── Contour (inside trapezoid) ──
  // Without an outline its frequency is only a placeholder, so do not draw it.
  // Skipped entirely when non-finite (positioned relative to the
  // trapezoid's tl/tr, both NaN-tainted) — see `showFilterOverlay` above.
  if (drawOutline && contour > 0) {
    const contourEdges = scaledPbt && axis && state.passband
      ? audioTrapezoidGeometry(axis.xOf, state.passband, slopeCap)[0] : null;
    const contourLeft = contourEdges ? contourEdges[1] : tl;
    const contourRight = contourEdges ? contourEdges[2] : tr;
    const contourX = contourLeft + (contourFreq / 255) * (contourRight - contourLeft);
    const depth = (contour / 255) * trapH * 0.4;
    const cWidth = (tr - tl) * 0.25;

    ctx.strokeStyle = CONTOUR_COLOR;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(contourX - cWidth, trapTop);
    ctx.quadraticCurveTo(contourX, trapTop + depth * 2, contourX + cWidth, trapTop);
    ctx.stroke();
  }

  // ── Manual notch (inside trapezoid) ──
  // Skipped entirely when non-finite (positioned relative to the
  // trapezoid's tl/tr, both NaN-tainted) — see `showFilterOverlay` above.
  if (drawOutline && manualNotch) {
    // With a published domain `notchFreq` is a display-units frequency
    // placed at its own audio frequency on a scaled axis (MOR-5865), else
    // over the drawn passband (0..filterHz across tl..tr); either way it is
    // clamped to the trapezoid edge when it falls outside. Without a domain
    // it stays the raw 0-255 code, placed exactly as before.
    const notchFrac = notchFreqDomain
      ? Math.max(0, Math.min(1, filterHz > 0 ? notchFreq / filterHz : 0))
      : notchFreq / 255;
    const notchLeft = scaledPbt ? Math.min(...scaledPolygons.map((p) => p[1])) : tl;
    const notchRight = scaledPbt ? Math.max(...scaledPolygons.map((p) => p[2])) : tr;
    const notchX = notchFreqDomain && axis
      ? Math.max(notchLeft, Math.min(notchRight, axis.xOf(notchFreq)))
      : tl + notchFrac * (tr - tl);
    const depth = trapH * 0.55;
    const nHalfW = (tr - tl) * 0.06;

    ctx.fillStyle = NOTCH_COLOR;
    ctx.beginPath();
    ctx.moveTo(notchX - nHalfW, trapTop);
    ctx.lineTo(notchX, trapTop + depth);
    ctx.lineTo(notchX + nHalfW, trapTop);
    ctx.closePath();
    ctx.fill();
  } else if (!drawOutline && axis && manualNotch && notchFreqDomain) {
    const notchX = axis.xOf(notchFreq);
    if (Number.isFinite(notchX) && notchX >= 0 && notchX <= width) {
      const depth = trapH * 0.55;
      const nHalfW = width * 0.06;
      ctx.fillStyle = NOTCH_COLOR;
      ctx.beginPath();
      ctx.moveTo(notchX - nHalfW, trapTop);
      ctx.lineTo(notchX, trapTop + depth);
      ctx.lineTo(notchX + nHalfW, trapTop);
      ctx.closePath();
      ctx.fill();
    }
  }

  // ── Tone markers: the CW pitch, RTTY mark and space (MOR-5865) ──
  // Each at its own audio frequency on the scaled axis, so a station tuned
  // onto the tone peaks under its marker. RTTY tones are the profile's
  // documented default, and the caption says so.
  if (axis && state.tones) {
    ctx.font = '9px system-ui, sans-serif';
    ctx.textAlign = 'center';
    for (const marker of state.tones) {
      const x = axis.xOf(marker.hz);
      if (x < 0 || x > width) continue;
      ctx.strokeStyle = TONE_MARKER_COLOR;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(x, trapTop);
      ctx.lineTo(x, trapBottom);
      ctx.stroke();
      ctx.fillStyle = TONE_MARKER_COLOR;
      ctx.fillText(marker.label, x, trapTop + 9);
    }
    if (state.tones.some((marker) => marker.id === 'rtty-mark')) {
      ctx.textAlign = 'right';
      ctx.fillStyle = GRID_LABEL_COLOR;
      ctx.fillText('RTTY tones: profile default', width - 4, TOP_LABEL_H - 5);
    }
  }
    rs.cached = { ...state, pixels: null };
    rs.width = width; rs.height = height; rs.backingW = target.canvas.width; rs.backingH = target.canvas.height;
    rs.cachedFilterWidth = rs.animFilterWidth;
  }
  target.drawImage(rs.overlay, 0, 0, width, height);
}

const STATIC_AUDIO_KEYS: readonly (keyof SpectrumState)[] = ['bandwidth', 'filterWidth', 'filterWidthMax', 'ifShift',
  'edgesLabel', 'pbtInner', 'pbtOuter', 'pbtStepHz', 'manualNotch', 'notchFreq', 'contour', 'contourFreq'];
function audioStaticChanged(rs: AudioSpectrumRendererState, ctx: CanvasRenderingContext2D, width: number, height: number, state: SpectrumState): boolean {
  const old = rs.cached;
  if (!old || width !== rs.width || height !== rs.height || ctx.canvas.width !== rs.backingW || ctx.canvas.height !== rs.backingH
    || rs.animFilterWidth !== rs.cachedFilterWidth) return true;
  for (const key of STATIC_AUDIO_KEYS) if (!Object.is(old[key], state[key])) return true;
  // `passband` is derived per state delivery: compare it by value.
  if (old.passband?.lowHz !== state.passband?.lowHz || old.passband?.highHz !== state.passband?.highHz) return true;
  return old.projection?.zero !== state.projection?.zero || old.projection?.perHz !== state.projection?.perHz
    || old.projection?.spanHz !== state.projection?.spanHz || old.pbtRange !== state.pbtRange || old.notchFreqDomain !== state.notchFreqDomain
    || JSON.stringify(old.tones ?? null) !== JSON.stringify(state.tones ?? null)
    || old.display?.fromHz !== state.display?.fromHz || old.display?.toHz !== state.display?.toHz;
}
