/**
 * MOR-5865 — the Audio Scope marks the tones an operator tunes onto by eye:
 * the CW pitch on every CW side, RTTY mark and space on every RTTY side.
 * The facts come from one place each (the observed `cwPitch`, the profile's
 * documented `rttyTones` with its dial reference); a radio without them draws
 * no marker and invents none, and the trace's one temporal smoothing keeps a
 * steady tone's peak still.
 */
import { describe, expect, it } from 'vitest';
import {
  audioScopeCarrier,
  audioScopePassband,
  audioScopePassbandView,
  audioScopeToneMarkers,
  audioScopeWindow,
} from '$lib/runtime/adapters/scope-adapter';
import type { Capabilities } from '$lib/types/capabilities';
import {
  IC7300_STATE,
  IC7300_CAPABILITIES,
} from '$lib/runtime/adapters/__tests__/fixtures/ic7300-profile';
import {
  FTX1_STATE,
  FTX1_CAPABILITIES,
} from '$lib/runtime/adapters/__tests__/fixtures/ftx1-profile';
import { G7250_CAPABILITIES, G7250_STATE } from '$lib/runtime/adapters/__tests__/fixtures/g7250-profile';
import { AudioSpectrumRendererState, type SpectrumState } from '../audio-spectrum-renderer';
import {
  AXIS_H, AXIS_W, audioState, grantedFrame, renderOnce, TRACE_STYLE, windowMidRfHz, type Stroke, type Text,
} from './audio-scope-fixture';

/** What the server publishes for the IC-7300's `[rtty]` row (MOR-5865): the
 *  documented factory pair 2125 / 2295 Hz (space is the shift above mark) and
 *  the dial showing the mark tone. */
const DOCUMENTED_TONES = { markHz: 2125, shiftHz: 170, dial: 'mark' } as const;
/** The same pair without its dial reference: an older server's shape — no marker. */
const TONES_WITHOUT_DIAL = { markHz: 2125, shiftHz: 170 } as const;
const IC7300_RTTY_CAPS: Capabilities = { ...IC7300_CAPABILITIES, rttyTones: DOCUMENTED_TONES };
const FTX1_RTTY_CAPS: Capabilities = { ...FTX1_CAPABILITIES, rttyTones: DOCUMENTED_TONES };
const MARKER_STYLE = 'rgba(255, 196, 60, 0.85)';
const TRAP_BOTTOM = AXIS_H - 16;
const TRAP_TOP = 18;

const markersOf = (strokes: Stroke[]) => strokes
  .filter((stroke) => stroke.style === MARKER_STYLE)
  .map((stroke) => stroke.points[0][0]);

/** The view is centred on the window the server crops to, wherever it sits from the dial. */
function drawnState(
  state: ReturnType<typeof audioState>, caps: Capabilities,
  toneHz: number | readonly number[] | null,
): { spanHz: number; tonesHz: number[]; state: SpectrumState } {
  const frame = grantedFrame(state, caps, windowMidRfHz(state, caps), toneHz);
  const markers = audioScopeToneMarkers(state, caps)!;
  return {
    spanHz: frame.spanHz,
    tonesHz: markers.map((marker) => marker.hz),
    state: {
      pixels: frame.pixels, bandwidth: frame.spanHz, projection: frame.projection,
      filterWidth: 500, filterWidthMax: 3600, ifShift: 0, pbtInner: 128, pbtOuter: 128,
      manualNotch: false, notchFreq: 128, contour: 0, contourFreq: 128,
      passband: audioScopePassband(state, caps), tones: markers,
    },
  };
}

/** Columns strictly higher than every other column within `radius` px on both sides. */
function localPeaks(strokes: Stroke[], radius = 12): number[] {
  const trace = strokes.find((stroke) => stroke.style === TRACE_STYLE)!.points;
  return trace
    .filter(([x, y]) => trace.every(([otherX, otherY]) => otherX === x || Math.abs(otherX - x) > radius || otherY > y))
    .map(([x]) => x);
}

/** The centres of the separate runs where the trace sits at its highest (`style`). */
function plateauCentres(strokes: Stroke[], style: string): number[] {
  const trace = strokes.find((stroke) => stroke.style === style)!.points;
  const top = Math.min(...trace.map(([, y]) => y));
  const runs: [number, number][] = [];
  for (const [x, y] of trace) {
    if (y !== top) continue;
    if (runs.length && x - runs[runs.length - 1][1] <= 1) runs[runs.length - 1][1] = x;
    else runs.push([x, x]);
  }
  return runs.map(([first, last]) => (first + last) / 2);
}

/** The frame rendered to convergence (30 frames through one renderer state); `static` is the first frame's layer. */
function converged(state: SpectrumState, width = AXIS_W) {
  const rs = new AudioSpectrumRendererState();
  let out = { strokes: [] as Stroke[], texts: [] as Text[] };
  let first = out;
  for (let frame = 0; frame < 30; frame += 1) {
    out = renderOnce(width, AXIS_H, state, rs);
    if (frame === 0) first = out;
  }
  return { ...out, static: first };
}

describe('audioScopeToneMarkers (MOR-5865)', () => {
  it.each([250, 500])('IC-7300 RTTY, %i Hz filter: the documented mark and space are the markers, and the window holds them', (filterWidth) => {
    const state = audioState(IC7300_STATE, { mode: 'RTTY', filterWidth });
    expect(audioScopeToneMarkers(state, IC7300_RTTY_CAPS)).toEqual([
      { id: 'rtty-mark', hz: 2125, label: 'M 2125 (default)' },
      { id: 'rtty-space', hz: 2295, label: 'S 2295 (default)' },
    ]);
    // The dial shows the mark tone (`dial`), and no side is assumed for an
    // RTTY name: nothing is mirrored.
    expect(audioScopeCarrier(state, IC7300_RTTY_CAPS)).toEqual({ carrierHz: state.main!.freqHz! - 2125, lower: false });
    // R1/R4: no outline is invented, and the documented pair is a default,
    // never a zoom: the window is the whole audio range whatever the filter
    // width, so an operator's other mark tone stays in the data.
    expect(audioScopePassband(state, IC7300_RTTY_CAPS)).toBeNull();
    const window = audioScopeWindow(state, IC7300_RTTY_CAPS)!;
    expect([window.fromHz, window.toHz]).toEqual([0, 24000]);
    expect(audioScopePassbandView(state, IC7300_RTTY_CAPS)).toEqual({ follow: 'vfo', spanHz: 24000 });
    for (const marker of audioScopeToneMarkers(state, IC7300_RTTY_CAPS)!) {
      expect(marker.hz).toBeGreaterThan(0);
      expect(marker.hz).toBeLessThan(24000);
    }
  });

  it('FTX-1 RTTY-L and RTTY-U: the same markers; no RTTY name mirrors or moves them', () => {
    for (const mode of ['RTTY-L', 'RTTY-U', 'RTTY-R'] as const) {
      const state = audioState(FTX1_STATE, { mode, filterWidth: 500 });
      // Audio frequencies are audio frequencies (R4).
      expect(audioScopeToneMarkers(state, FTX1_RTTY_CAPS)?.map((marker) => marker.hz), mode).toEqual([2125, 2295]);
      expect(audioScopeCarrier(state, FTX1_RTTY_CAPS), mode).toEqual({
        carrierHz: state.main!.freqHz! - 2125, lower: false,
      });
      expect(audioScopePassband(state, FTX1_RTTY_CAPS), mode).toBeNull();
    }
  });

  it('draws NO RTTY marker for a radio that declares no tones, and crops nothing', () => {
    for (const [base, caps, mode] of [
      [IC7300_STATE, IC7300_CAPABILITIES, 'RTTY'],
      [FTX1_STATE, FTX1_CAPABILITIES, 'RTTY-L'],
      [FTX1_STATE, G7250_CAPABILITIES, 'RTTY'],
      // Mark and shift without the dial reference do not place a tone (R4) —
      // what an older server publishes.
      [IC7300_STATE, { ...IC7300_CAPABILITIES, rttyTones: TONES_WITHOUT_DIAL as Capabilities['rttyTones'] }, 'RTTY'],
    ] as const) {
      const state = audioState(base, { mode, filterWidth: 500 });
      expect(audioScopeToneMarkers(state, caps), `${mode}`).toBeNull();
    }
    const legacy = audioState(IC7300_STATE, { mode: 'RTTY', filterWidth: 500 });
    // R1: no guessed dial-centred crop either — the whole audio range, no outline.
    expect(audioScopePassband(legacy, IC7300_CAPABILITIES)).toBeNull();
    expect(audioScopePassbandView(legacy, IC7300_CAPABILITIES)).toEqual({ follow: 'vfo', spanHz: 24000 });
    expect(audioScopeToneMarkers(legacy, null)).toBeNull();
  });

  it('CW: the observed pitch is the marker on every CW side; unread, none', () => {
    for (const [base, caps, mode, pitch] of [
      [IC7300_STATE, IC7300_CAPABILITIES, 'CW', 600],
      [IC7300_STATE, IC7300_CAPABILITIES, 'CW-R', 600],
      [FTX1_STATE, FTX1_CAPABILITIES, 'CW-U', 700],
      [FTX1_STATE, FTX1_CAPABILITIES, 'CW-L', 700],
      [G7250_STATE, G7250_CAPABILITIES, 'CW', 650],
    ] as const) {
      expect(audioScopeToneMarkers(audioState(base, { mode, filterWidth: 500, cwPitch: pitch }), caps), mode)
        .toEqual([{ id: 'cw', hz: pitch, label: `CW ${pitch}` }]);
    }
    expect(audioScopeToneMarkers(audioState(IC7300_STATE, { mode: 'CW', filterWidth: 500, cwPitch: null }), IC7300_CAPABILITIES)).toBeNull();
    expect(audioScopeToneMarkers(audioState(IC7300_STATE, { mode: 'USB', filterWidth: 2400 }), IC7300_RTTY_CAPS)).toBeNull();
    expect(audioScopeToneMarkers(null, IC7300_RTTY_CAPS)).toBeNull();
  });
});

describe('the Audio Scope draws the tone markers (MOR-5865)', () => {
  it.each([
    ['IC-7300 RTTY', IC7300_STATE, IC7300_RTTY_CAPS, 'RTTY'],
    ['FTX-1 RTTY-U', FTX1_STATE, FTX1_RTTY_CAPS, 'RTTY-U'],
  ] as const)('%s: two tones at mark and space peak under their markers', (_name, base, caps, mode) => {
    const { state, tonesHz } = drawnState(audioState(base, { mode, filterWidth: 500 }), caps, [2125, 2295]);
    // The documented pair is a default, never a zoom: the view is the whole
    // audio range. This canvas is wide enough to tell 170 Hz apart (6 Hz a
    // column); a narrower one shows the markers closer than their labels.
    const width = 4000;
    const { strokes, texts, static: layer } = converged(state, width);
    const markerX = markersOf(layer.strokes);
    expect(markerX).toHaveLength(2);
    const { zero, perHz } = state.projection!;
    expect(markerX).toEqual(tonesHz.map((hz) => width * (zero + hz * perHz)));
    const peaks = plateauCentres(strokes, TRACE_STYLE);
    expect(peaks).toHaveLength(2);
    // Peaks are read left to right; the markers are listed mark, space. One
    // fixture bin (400 across the view) is `width / 400` columns wide.
    const leftToRight = [...markerX].sort((a, b) => a - b);
    peaks.forEach((peak, index) => expect(Math.abs(peak - leftToRight[index])).toBeLessThanOrEqual(width / 400));
    expect(layer.texts.map((entry) => entry.text)).toEqual(expect.arrayContaining(['M 2125 (default)', 'S 2295 (default)', 'RTTY tones: profile default']));
  });

  it.each([
    ['IC-7300 CW', IC7300_STATE, IC7300_CAPABILITIES, 'CW', 600],
    ['IC-7300 CW-R (a plain reverse name: not mirrored, the normal side is unobserved)', IC7300_STATE, IC7300_CAPABILITIES, 'CW-R', 600],
    ['FTX-1 CW-L', FTX1_STATE, FTX1_CAPABILITIES, 'CW-L', 700],
  ] as const)('%s: a tone on the pitch peaks on the pitch marker', (_name, base, caps, mode, pitch) => {
    const { state, tonesHz } = drawnState(audioState(base, { mode, filterWidth: 500, cwPitch: pitch }), caps, pitch);
    const { strokes, static: layer } = converged(state);
    const [markerX] = markersOf(layer.strokes);
    const { zero, perHz } = state.projection!;
    expect(markerX).toBeCloseTo(AXIS_W * (zero + tonesHz[0] * perHz), 6);
    expect(Math.abs(tracePeak(strokes) - markerX)).toBeLessThanOrEqual(1);
    expect(layer.texts.find((entry) => entry.text === `CW ${pitch}`)!.x).toBeCloseTo(markerX, 6);
    expect(layer.texts.some((entry) => entry.text.startsWith('RTTY'))).toBe(false);
  });

  it('draws no marker outside the frame or without a scaled axis', () => {
    const { state } = drawnState(audioState(IC7300_STATE, { mode: 'RTTY', filterWidth: 500 }), IC7300_RTTY_CAPS, null);
    expect(markersOf(renderOnce(AXIS_W, AXIS_H, { ...state, projection: null, tones: state.tones }).strokes)).toEqual([]);
    expect(markersOf(renderOnce(AXIS_W, AXIS_H, { ...state, tones: null }).strokes)).toEqual([]);
    // A marker whose tone lies outside the drawn window is left out, not clamped to an edge.
    expect(markersOf(renderOnce(AXIS_W, AXIS_H, { ...state, tones: [{ id: 'cw', hz: -5000, label: 'off' }] }).strokes)).toEqual([]);
  });
});

function tracePeak(strokes: Stroke[]): number {
  const trace = strokes.find((stroke) => stroke.style === TRACE_STYLE)!.points;
  return trace.reduce((best, point) => (point[1] < best[1] ? point : best))[0];
}

describe('the trace smoothing (MOR-5865): detail and steadiness', () => {
  const cw = () => audioState(IC7300_STATE, { mode: 'CW', filterWidth: 500, cwPitch: 600 });
  const withTone = drawnState(cw(), IC7300_CAPABILITIES, 600).state;
  const silent = drawnState(cw(), IC7300_CAPABILITIES, null).state;

  it('a steady tone gives a steady drawn peak', () => {
    const rs = new AudioSpectrumRendererState();
    const frames = Array.from({ length: 40 }, () => renderOnce(AXIS_W, AXIS_H, withTone, rs).strokes.find((stroke) => stroke.style === TRACE_STYLE)!.points);
    // From frame 20 the residual of the exponential average is below 1e-6 of
    // the tone: the peak column is the same and its height moves < 0.01 px.
    const settled = frames.slice(20);
    const apexOf = (points: [number, number][]) => points.reduce((best, point) => (point[1] < best[1] ? point : best));
    const apex = apexOf(settled[0]);
    for (const points of settled) {
      expect(apexOf(points)[0]).toBe(apex[0]);
      expect(Math.abs(apexOf(points)[1] - apex[1])).toBeLessThan(0.01);
    }
    // ...and the peak is the tone's full height, not a smoothed-down fraction of it.
    expect((TRAP_BOTTOM - apex[1]) / (TRAP_BOTTOM - TRAP_TOP)).toBeGreaterThan(0.95);
  });

  it('smooths only lightly: a tone that ends is gone within a few frames (no long release tail)', () => {
    // One renderer state throughout: 30 frames of the tone, then silence.
    const rs = new AudioSpectrumRendererState();
    const traceOf = (strokes: Stroke[]) => strokes.find((stroke) => stroke.style === TRACE_STYLE)!.points;
    const heightAt = (points: [number, number][], x: number) => {
      const y = points.reduce((best, point) => (Math.abs(point[0] - x) < 2 && point[1] < best[1] ? point : best))[1];
      return (TRAP_BOTTOM - y) / (TRAP_BOTTOM - TRAP_TOP);
    };
    let strokes = [] as Stroke[];
    for (let frame = 0; frame < 30; frame += 1) strokes = renderOnce(AXIS_W, AXIS_H, withTone, rs).strokes;
    const peakX = tracePeak(strokes);
    const tone = heightAt(traceOf(strokes), peakX);
    // A silent frame leaves its own floor at that column (frame value 8 of 160).
    const floor = heightAt(traceOf(converged(silent).strokes), peakX);
    // The tone's share still drawn at the peak column, over that floor.
    const share = () => {
      const height = heightAt(traceOf(renderOnce(AXIS_W, AXIS_H, silent, rs).strokes), peakX);
      return (height - floor) / (tone - floor);
    };
    // Half of what is left goes each frame: still a visible tail for 4 frames
    // (no flicker), under 5% of the tone on the 5th — 250 ms at the source's
    // 20 fps. A decay of 0.25 would still show 24% there.
    expect(share()).toBeGreaterThan(0.2);
    expect(share()).toBeGreaterThan(0.1);
    expect(share()).toBeGreaterThan(0.05);
    expect(share()).toBeGreaterThan(0.05);
    expect(share()).toBeLessThan(0.05);
  });

  it('does not blur across columns: a column shows its own bin only', () => {
    // One hot bin between cold ones: the trace is at the floor one bin away
    // from the peak, on both sides, once converged.
    const { spanHz } = drawnState(cw(), IC7300_CAPABILITIES, 600);
    const trace = converged(withTone).strokes.find((stroke) => stroke.style === TRACE_STYLE)!.points;
    const peak = tracePeak(converged(withTone).strokes);
    const binPx = AXIS_W / 400;
    const columnAt = (offset: number) => trace[Math.round(peak + offset * binPx) - Math.round(trace[0][0])][1];
    const floorY = columnAt(40);
    expect(columnAt(2)).toBeGreaterThanOrEqual(floorY - 1e-6);
    expect(columnAt(-2)).toBeGreaterThanOrEqual(floorY - 1e-6);
    expect(spanHz).toBeGreaterThan(0);
  });
});

