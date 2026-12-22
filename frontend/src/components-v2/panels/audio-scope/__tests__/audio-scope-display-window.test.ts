/**
 * MOR-5865 R7 — the Audio Scope displays audio 0..4 kHz of the whole-range
 * frame on one side of the dial (AM/FM keep the whole PCM range). The data is
 * never cropped: the server still sends the whole audio range at 800 columns
 * (30 Hz each), and the canvas reads its columns out of that frame. Over
 * 24 kHz the documented RTTY pair (2125/2295 Hz, 170 Hz apart) is 1.3 px apart
 * on a 184-px sidebar and drew as two adjacent columns with no valley; over
 * 4 kHz it is 7.8 px, and an operator can tune RTTY by eye.
 */
import { describe, expect, it } from 'vitest';
import { parseCurrentScopeFrame } from '$lib/runtime/scope-frame';
import { AUDIO_FFT_MIN_COLUMNS } from '$lib/runtime/scope-view';
import {
  audioScopeDisplayWindow, audioScopePassbandView, audioScopeProjection, audioScopeWindow,
} from '$lib/runtime/adapters/scope-adapter';
import { loadAudioPassbandReplay } from '$lib/runtime/__tests__/scope-wire-fixture';
import type { Capabilities } from '$lib/types/capabilities';
import { recordCanvasLayers } from '$lib/renderers/__tests__/canvas-layers-fixture';
import { FTX1_CAPABILITIES, FTX1_STATE } from '$lib/runtime/adapters/__tests__/fixtures/ftx1-profile';
import { AudioSpectrumRendererState, audioAxisTraceSample, renderAudioSpectrum, type SpectrumState } from '../audio-spectrum-renderer';
import { IC7300_AUDIO_CAPS as IC7300_CAPABILITIES, IC7300_AUDIO_STATE as IC7300_STATE, AXIS_H, audioState, geometryOver, grantedFrame, TRACE_STYLE, windowMidRfHz, type Stroke } from './audio-scope-fixture';

/** The IC-7300 and IC-7610 `[rtty]` row: mark 2125, shift 170, the dial on mark. */
const RTTY_CAPS: Capabilities = { ...IC7300_CAPABILITIES, rttyTones: { markHz: 2125, shiftHz: 170, dial: 'mark' } };
const SIDEBAR_PX = 184;
const TRAP_BOTTOM = AXIS_H - 16, TRAP_TOP = 18;

describe('audioScopeDisplayWindow (MOR-5865 R7)', () => {
  it.each([
    ['IC-7300 USB', IC7300_STATE, IC7300_CAPABILITIES, 'USB', 2400, { fromHz: 0, toHz: 4000 }],
    ['IC-7300 LSB', IC7300_STATE, IC7300_CAPABILITIES, 'LSB', 2400, { fromHz: 4000, toHz: 0 }],
    ['IC-7300 DATA-U', IC7300_STATE, IC7300_CAPABILITIES, 'DATA-U', 1800, { fromHz: 0, toHz: 4000 }],
    ['IC-7300 RTTY', IC7300_STATE, RTTY_CAPS, 'RTTY', 250, { fromHz: 0, toHz: 4000 }],
    ['FTX-1 RTTY-L', FTX1_STATE, RTTY_CAPS, 'RTTY-L', 500, { fromHz: 0, toHz: 4000 }],
    ['IC-7300 RTTY without documented tones', IC7300_STATE, IC7300_CAPABILITIES, 'RTTY', 500, { fromHz: 0, toHz: 4000 }],
    ['IC-7300 CW, pitch unread (the whole range)', IC7300_STATE, IC7300_CAPABILITIES, 'CW', 500, { fromHz: 0, toHz: 4000 }],
    ['FTX-1 USB, width unread', FTX1_STATE, FTX1_CAPABILITIES, 'USB', null, { fromHz: 0, toHz: 4000 }],
  ] as const)('%s: audio 0..4 kHz is the display; the data stays the whole range', (_name, base, caps, mode, filterWidth, shown) => {
    const state = audioState(base, { mode, filterWidth });
    expect(audioScopeDisplayWindow(state, caps)).toEqual(shown);
    // R2/R4: the request is unchanged — the whole audio range, never a window around the pair.
    const window = audioScopeWindow(state, caps)!;
    expect(window.spanHz).toBe(24000);
    expect(audioScopePassbandView(state, caps)).toEqual({ follow: 'vfo', spanHz: 24000 });
  });

  it.each(['USB', 'LSB', 'RTTY', 'DATA-U'] as const)('%s keeps the whole audio frame with or without an outline', (mode) => {
    const state = audioState(IC7300_STATE, { mode, filterWidth: 2400 });
    const caps = mode === 'DATA-U' ? FTX1_CAPABILITIES : IC7300_CAPABILITIES;
    const radio = mode === 'DATA-U' ? audioState(FTX1_STATE, { mode, filterWidth: 2400 }) : state;
    expect(audioScopeWindow(radio, caps)?.outline?.position).toBe(mode === 'RTTY' ? undefined : 'convention');
    expect(audioScopeDisplayWindow(state, IC7300_CAPABILITIES)).toEqual(mode === 'LSB' ? { fromHz: 4000, toHz: 0 } : { fromHz: 0, toHz: 4000 });
  });

  it.each(['AM', 'FM', 'WFM', 'DV'] as const)('%s keeps the whole PCM range: no display window', (mode) => {
    expect(audioScopeDisplayWindow(audioState(FTX1_STATE, { mode, filterWidth: 6000 }), FTX1_CAPABILITIES)).toBeNull();
  });

  it.each([
    ['IC-7300 CW', IC7300_STATE, IC7300_CAPABILITIES, 'CW', false],
    ['FTX-1 CW-L', FTX1_STATE, FTX1_CAPABILITIES, 'CW-L', true],
  ] as const)('%s at its pitch: the server cropped the frame to the passband, and that window is shown as it came', (_name, base, caps, mode, lower) => {
    const state = audioState(base, { mode, filterWidth: 500, cwPitch: 600 });
    // The frame is audio 287.5..912.5 Hz (600 ± 312.5): nothing outside it exists to draw.
    expect([audioScopeWindow(state, caps)!.fromHz, audioScopeWindow(state, caps)!.toHz]).toEqual([287.5, 912.5]);
    // A named lower side keeps its frame direction: right to left.
    expect(audioScopeDisplayWindow(state, caps)).toEqual(lower ? { fromHz: 912.5, toHz: 287.5 } : { fromHz: 287.5, toHz: 912.5 });
  });

  it.each([['CW', IC7300_STATE, IC7300_CAPABILITIES, false], ['CW-L', FTX1_STATE, FTX1_CAPABILITIES, true]] as const)(
    '%s whose passband reaches above 4 kHz: the window widens to its upper edge plus the margin', (mode, base, caps, lower) => {
      // Pitch 3800, 500 Hz filter: the passband is 3550..4050 Hz, above 4 kHz.
      const state = audioState(base, { mode, filterWidth: 500, cwPitch: 3800 });
      const window = audioScopeWindow(state, caps)!;
      const shown = audioScopeDisplayWindow(state, caps)!;
      // 4050 + 500/8 = 4112.5, the frame's own upper edge: the outline is whole on the canvas.
      expect(window.outline).toEqual({ lowHz: 3550, highHz: 4050, position: 'observed' });
      expect(shown).toEqual(lower ? { fromHz: 4112.5, toHz: 3487.5 } : { fromHz: 3487.5, toHz: 4112.5 });
      expect(Math.max(shown.fromHz, shown.toHz)).toBeGreaterThan(4000);
    });

  it('is unknown while the window is', () => {
    expect(audioScopeDisplayWindow(null, RTTY_CAPS)).toBeNull();
    expect(audioScopeDisplayWindow(audioState(FTX1_STATE, { mode: 'CW-L', filterWidth: 500, cwPitch: null }), FTX1_CAPABILITIES)).toBeNull();
  });
});

// ── the real chain: server frame → browser decoder → canvas sampler at 184 px ──

const { replay, frame } = loadAudioPassbandReplay('rtty-pair');

/** The browser's decoder on the frame the real server sent (`tests/test_audio_scope_passband_replay.py`). */
function decode(buffer: ArrayBuffer) {
  const header = new DataView(buffer);
  const sourceId = new TextDecoder().decode(new Uint8Array(buffer, 56, header.getUint8(3)));
  const parsed = parseCurrentScopeFrame(buffer, { source: 'audio_fft', sourceId, epoch: header.getUint32(8, true) });
  if (!parsed.ok) throw new Error(parsed.reason);
  return parsed.frame;
}

const rtty = (filterWidth: number = replay.case.filterWidthHz) => {
  const state = audioState(IC7300_STATE, { mode: replay.case.mode, filterWidth });
  const decoded = decode(frame);
  const grant = replay.messages.filter((message) => message['type'] === 'granted').pop()!;
  const view = grant['view'] as { startHz: number; endHz: number };
  return {
    state, pixels: decoded.pixels!, width: decoded.width,
    projection: audioScopeProjection(geometryOver(view), state, RTTY_CAPS, decoded)!,
    display: audioScopeDisplayWindow(state, RTTY_CAPS)!,
  };
};

/** The trace drawn to convergence (30 frames through one renderer state): amplitude 0..1 per canvas column. */
function traceAt(pixels: Uint8Array, projection: SpectrumState['projection'], display: SpectrumState['display'], width = SIDEBAR_PX): number[] {
  const rs = new AudioSpectrumRendererState();
  let points: [number, number][] = [];
  for (let frame = 0; frame < 30; frame += 1) {
    let style = '', path: [number, number][] = [];
    const strokes: Stroke[] = [];
    const ctx = new Proxy({
      canvas: { width, height: AXIS_H },
      beginPath() { path = []; }, moveTo(x: number, y: number) { path.push([x, y]); },
      lineTo(x: number, y: number) { path.push([x, y]); }, closePath() {}, fill() {},
      stroke() { strokes.push({ style, points: [...path] }); },
      fillText() {}, createLinearGradient: () => ({ addColorStop() {} }),
      set strokeStyle(value: string) { style = value; },
    }, { get: (target, key) => key in target ? Reflect.get(target, key) : () => {} }) as unknown as CanvasRenderingContext2D;
    recordCanvasLayers(ctx);
    renderAudioSpectrum(ctx, width, AXIS_H, {
      pixels, bandwidth: 24000, projection, display, filterWidth: 250, filterWidthMax: 3600, ifShift: 0,
      pbtInner: 128, pbtOuter: 128, manualNotch: false, notchFreq: 128, contour: 0, contourFreq: 128,
    }, rs);
    points = strokes.find((stroke) => stroke.style === TRACE_STYLE)!.points;
  }
  return points.map(([, y]) => (TRAP_BOTTOM - y) / (TRAP_BOTTOM - TRAP_TOP));
};

/** The centres of the separate runs where the trace is at least `level`. */
function runsAt(trace: number[], level: number): number[] {
  const runs: [number, number][] = [];
  trace.forEach((amplitude, x) => {
    if (amplitude < level) return;
    if (runs.length && x - runs[runs.length - 1][1] <= 1) runs[runs.length - 1][1] = x;
    else runs.push([x, x]);
  });
  return runs.map(([first, last]) => (first + last) / 2);
};

/** Peaks and the floor of a trace, and the centres of the separate peak runs. */
function peaksOf(trace: number[]): { peaks: number[]; valley: (a: number, b: number) => number } {
  const top = Math.max(...trace), floor = Math.min(...trace);
  const peaks = runsAt(trace, top - 0.1 * (top - floor));
  return { peaks, valley: (a, b) => (Math.min(...trace.slice(Math.ceil(a), Math.floor(b) + 1)) - floor) / (top - floor) };
};

describe('the sidebar Audio Scope tunes RTTY: server frame → decoder → canvas sampler at 184 px (MOR-5865 R7)', () => {
  it('the frame is the whole audio range at the sidebar columns: 30 Hz per column over the displayed window', () => {
    const { pixels, width, projection, display } = rtty();
    // MOR-5865 R4: nothing crops the data to what the canvas shows.
    expect(width).toBe(AUDIO_FFT_MIN_COLUMNS);
    expect([pixels.length]).toEqual([width]);
    // The wire request is the browser's own (`audioScopePassbandView`), and its
    // columns keep 30 Hz each across the whole range, so across the window too.
    expect(audioScopePassbandView(audioState(IC7300_STATE, { mode: 'RTTY', filterWidth: 250 }), RTTY_CAPS))
      .toEqual(replay.case.subscribe['view']);
    const frameSpanHz = projection.spanHz;
    expect(frameSpanHz).toBe(24000);
    expect(frameSpanHz / width).toBeLessThanOrEqual(30);
    // ...and the window is a part of that frame: its own columns are at most 30 Hz apart.
    const shownSpan = Math.abs(display.toHz - display.fromHz);
    expect(shownSpan).toBe(4000);
    expect(shownSpan / Math.floor(width * shownSpan / frameSpanHz)).toBeLessThanOrEqual(30.1);
  });

  it('the factory pair 2125/2295 Hz draws as two peaks with a valley between them', () => {
    const { pixels, projection, display } = rtty();
    const { peaks, valley } = peaksOf(traceAt(pixels, projection, display));
    expect(peaks).toHaveLength(2);
    // Each tone peaks at its own audio frequency on the 0..4 kHz axis.
    for (const [peak, tone] of peaks.map((peak, index) => [peak, [2125, 2295][index]] as const)) {
      expect(Math.abs(peak - tone * SIDEBAR_PX / 4000)).toBeLessThanOrEqual(1.5);
    }
    // 170 Hz is 7.8 px here: a valley lies between the two peaks.
    expect(peaks[1] - peaks[0]).toBeGreaterThanOrEqual(5);
    expect(valley(peaks[0], peaks[1])).toBeLessThanOrEqual(0.6);
    // ...which the whole-range canvas at the same width could not draw: there
    // the pair is 1.3 px apart, inside two neighbouring columns.
    expect(170 * SIDEBAR_PX / 24000).toBeLessThan(2);
  });

  it('the sampler holds the tallest frame column a canvas column covers, so a finer frame loses no tone', () => {
    const { projection, display } = rtty();
    const frameAt = (x: number) => projection.zero + (display.fromHz + (x / SIDEBAR_PX) * (display.toHz - display.fromHz)) * projection.perHz;
    expect(frameAt(0)).toBeCloseTo(0, 9);
    expect(frameAt(SIDEBAR_PX) * 24000).toBeCloseTo(4000, 6);
    // Canvas column 96 (audio 2087..2109 Hz) covers frame columns 69 and 70;
    // its centre (2098 Hz) reads column 69, the floor. Column 70 (2100..2130
    // Hz) is the one the 2125 Hz tone is on: the sampler reports it, so the
    // tone is never skipped between two canvas columns.
    expect(audioAxisTraceSample(96, SIDEBAR_PX, 800, frameAt)).toEqual({ index: 69, first: 69, last: 70, outOfFrame: false });
    // Column 98 (2130..2152 Hz) lies past the tone's column: 71 alone.
    expect(audioAxisTraceSample(98, SIDEBAR_PX, 800, frameAt)).toEqual({ index: 71, first: 71, last: 71, outOfFrame: false });
    expect(audioAxisTraceSample(97, SIDEBAR_PX, 800, frameAt).first).toBe(70);
  });

  it('another mark tone, 1275/1445 Hz, stays inside the window and apart', () => {
    // MOR-5865 R4: an operator's 1275 Hz mark is not the documented pair; the
    // default window is not built around the pair, so it holds these too.
    const { pixels, projection, display } = rtty();
    expect(display).toEqual({ fromHz: 0, toHz: 4000 });
    for (const tone of [1275, 1445]) {
      expect(tone).toBeGreaterThan(display.fromHz);
      expect(tone).toBeLessThan(display.toHz);
    }
    // The same wire shape as the real frame (800 columns over the whole range),
    // the two tones where their audio frequencies are.
    const moved = new Uint8Array(pixels.length).fill(8);
    for (const tone of [1275, 1445]) moved[Math.floor((projection.zero + tone * projection.perHz) * pixels.length)] = 160;
    const { peaks, valley } = peaksOf(traceAt(moved, projection, display));
    expect(peaks).toHaveLength(2);
    expect(peaks[1] - peaks[0]).toBeGreaterThanOrEqual(5);
    expect(valley(peaks[0], peaks[1])).toBeLessThanOrEqual(0.1);
    for (const [peak, tone] of peaks.map((peak, index) => [peak, [1275, 1445][index]] as const)) {
      expect(Math.abs(peak - tone * SIDEBAR_PX / 4000)).toBeLessThanOrEqual(1.5);
    }
  });

  // MOR-5865: the window is at least 1.5× the observed filter width, so an
  // SSB filter an IF shift moved up does not lose its top tones above 4 kHz.
  it.each([2400, 3000, 4000] as const)('the pair keeps its valley behind a %i Hz filter', (filterWidth) => {
    const { pixels, projection, display } = rtty(filterWidth);
    const span = display.toHz - display.fromHz;
    expect(span).toBe(Math.max(4000, filterWidth * 1.5));
    const { peaks, valley } = peaksOf(traceAt(pixels, projection, display));
    expect(peaks).toHaveLength(2);
    for (const [peak, tone] of peaks.map((peak, index) => [peak, [2125, 2295][index]] as const)) {
      expect(Math.abs(peak - tone * SIDEBAR_PX / span)).toBeLessThanOrEqual(1.5);
    }
    expect(peaks[1] - peaks[0]).toBeGreaterThanOrEqual(5);
    expect(valley(peaks[0], peaks[1])).toBeLessThanOrEqual(0.6);
  });
});

describe('the window follows the observed filter width (MOR-5865)', () => {
  it('a 3 kHz filter shows 4.5 kHz and a 4 kHz filter 6 kHz: 1.5× the observed width, either direction', () => {
    expect(audioScopeDisplayWindow(audioState(FTX1_STATE, { mode: 'USB', filterWidth: 3000 }), FTX1_CAPABILITIES)).toEqual({ fromHz: 0, toHz: 4500 });
    expect(audioScopeDisplayWindow(audioState(FTX1_STATE, { mode: 'USB', filterWidth: 4000 }), FTX1_CAPABILITIES)).toEqual({ fromHz: 0, toHz: 6000 });
    expect(audioScopeDisplayWindow(audioState(FTX1_STATE, { mode: 'LSB', filterWidth: 4000 }), FTX1_CAPABILITIES)).toEqual({ fromHz: 6000, toHz: 0 });
  });

  it('a cropped frame is shown as it came: the width never widens the window past the frame', () => {
    // A 3.6 kHz filter at a 600 Hz pitch: the frame is audio 0..2850 Hz, and
    // 1.5× the width (5400 Hz) lies outside it.
    const state = audioState(IC7300_STATE, { mode: 'CW', filterWidth: 3600, cwPitch: 600 });
    expect([audioScopeWindow(state, IC7300_CAPABILITIES)!.fromHz, audioScopeWindow(state, IC7300_CAPABILITIES)!.toHz]).toEqual([0, 2850]);
    expect(audioScopeDisplayWindow(state, IC7300_CAPABILITIES)).toEqual({ fromHz: 0, toHz: 2850 });
  });

  it('FTX-1 USB, 4 kHz filter, 1.2 kHz IF shift: the 4.5 kHz tone the filter passes is inside the window, at its own frequency', () => {
    const state = audioState(FTX1_STATE, { mode: 'USB', filterWidth: 4000, ifShift: 1200 });
    expect(audioScopeWindow(state, FTX1_CAPABILITIES)?.outline).toEqual({
      lowHz: 1200, highHz: 5200, position: 'convention',
    });
    const display = audioScopeDisplayWindow(state, FTX1_CAPABILITIES)!;
    expect([display.fromHz, display.toHz]).toEqual([0, 6000]);
    const { projection, pixels } = grantedFrame(state, FTX1_CAPABILITIES, windowMidRfHz(state, FTX1_CAPABILITIES), 4500);
    const trace = traceAt(pixels, projection, display);
    expect(Math.max(...trace)).toBeGreaterThan(0.9);
    // ...and it peaks under its own frequency on the 0..6 kHz axis.
    expect(Math.abs(trace.indexOf(Math.max(...trace)) - 4500 * SIDEBAR_PX / 6000)).toBeLessThanOrEqual(1.5);
    // With the width unread the window is 0..4 kHz: the same frame holds the tone, and no canvas column reads it.
    const narrow = audioScopeDisplayWindow(audioState(FTX1_STATE, { mode: 'USB', filterWidth: null }), FTX1_CAPABILITIES)!;
    expect([narrow.fromHz, narrow.toHz]).toEqual([0, 4000]);
    expect(Math.max(...traceAt(pixels, projection, narrow))).toBeLessThan(0.1);
  });
});

describe('convention edges do not crop by width', () => {
  it.each(['USB', 'LSB', 'RTTY', 'AM'] as const)('%s keeps the full frame at any width', (mode) => {
    for (const filterWidth of [null, 2400, 4000]) {
      const state = audioState(FTX1_STATE, { mode, filterWidth });
      const window = audioScopeWindow(state, FTX1_CAPABILITIES)!;
      expect(window.outline?.position).toBe(filterWidth === null || mode === 'RTTY' ? undefined : 'convention');
      expect(window.cropped).toBe(false);
      const top = Math.max(4000, (filterWidth ?? 0) * 1.5);
      expect(audioScopeDisplayWindow(state, FTX1_CAPABILITIES)).toEqual(
        mode === 'AM' ? null : mode === 'LSB' ? { fromHz: top, toHz: 0 } : { fromHz: 0, toHz: top },
      );
    }
  });
});
