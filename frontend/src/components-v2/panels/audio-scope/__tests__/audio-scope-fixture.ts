/**
 * Shared helpers for the Audio Scope tests: a receiver state with the leaves
 * a case observes, the frame the server sends for it, and a canvas capture
 * that reads the renderer's output back.
 */
import { expect } from 'vitest';
import {
  renderAudioSpectrum,
  AudioSpectrumRendererState,
  type SpectrumState,
} from '../audio-spectrum-renderer';
import { recordCanvasLayers } from '$lib/renderers/__tests__/canvas-layers-fixture';
import type { ScopeAudioProjection, ScopeGeometry } from '$lib/runtime/scope-frame';
import { audioScopePassbandView, audioScopeProjection, audioScopeWindow } from '$lib/runtime/adapters/scope-adapter';
import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';

import { IC7300_CAPABILITIES, IC7300_STATE } from '$lib/runtime/adapters/__tests__/fixtures/ic7300-profile';

export const IC7300_AUDIO_CAPS: Capabilities = {
  ...IC7300_CAPABILITIES,
  filterConfig: Object.fromEntries(Object.entries(IC7300_CAPABILITIES.filterConfig ?? {}).map(([mode, config]) => [
    mode, mode === 'FM' ? config : { ...config, pbtStepHz: mode === 'AM' ? 200 : 50 },
  ])),
};

export const IC7300_AUDIO_STATE = audioState(IC7300_STATE, { pbtInner: 128, pbtOuter: 128 });

type FieldStatus = NonNullable<ServerState['fieldStatus']>[string];

function mark(state: ServerState, path: string, observed: boolean): void {
  state.fieldStatus![path] = {
    ...state.fieldStatus!['main.freqHz']!,
    observed,
    freshness: observed ? 'fresh' : 'unknown',
    availability: observed ? 'available' : 'missing',
  } as FieldStatus;
}

export interface AudioStatePatch {
  freqHz?: number;
  mode?: string;
  /** `null` leaves the width unread (the IC-7300 capture's shape). */
  filterWidth?: number | null;
  /** `null` leaves the pitch unread. */
  cwPitch?: number | null;
  pbtInner?: number | null;
  pbtOuter?: number | null;
  ifShift?: number | null;
}

/** A copy of a captured state with the patched leaves freshly observed. */
export function audioState(base: ServerState, patch: AudioStatePatch): ServerState {
  const state = structuredClone(base);
  if (patch.freqHz !== undefined) { state.main.freqHz = patch.freqHz; mark(state, 'main.freqHz', true); }
  if (patch.mode !== undefined) { state.main.mode = patch.mode; mark(state, 'main.mode', true); }
  if (patch.filterWidth !== undefined) {
    state.main.filterWidth = patch.filterWidth; mark(state, 'main.filterWidth', patch.filterWidth !== null);
  }
  if (patch.cwPitch !== undefined) {
    state.cwPitch = patch.cwPitch; mark(state, 'cwPitch', patch.cwPitch !== null);
  }
  for (const field of ['pbtInner', 'pbtOuter', 'ifShift'] as const) {
    const value = patch[field];
    if (value !== undefined) {
      state.main[field] = value;
      mark(state, `main.${field}`, value !== null);
    }
  }
  return state;
}

export function audioScopeOutline(state: ServerState | null, caps: Capabilities | null) {
  return audioScopeWindow(state, caps)?.outline ?? null;
}

export function geometryOver(view: { startHz: number; endHz: number }): ScopeGeometry {
  return {
    source: 'audio_fft', sourceId: 'audio_fft', receiver: null, mode: 0, width: 200,
    view, coverage: view, outOfRange: false, hasPixels: true, freshness: 'fresh',
  };
}

const BINS = 400;

/**
 * The frame the server sends for the browser's follow request
 * (`AudioFftSource.resolve_view`): the requested span centred `rfMidHz` from
 * the dial — the RF midpoint of its `AudioPassband` — with one bin per FFT
 * line across it and `toneHz` as the only signal.
 */
export function grantedFrame(
  state: ServerState, caps: Capabilities | null, rfMidHz: number, toneHz: number | readonly number[] | null,
): { spanHz: number; projection: ScopeAudioProjection; pixels: Uint8Array } {
  const { spanHz } = audioScopePassbandView(state, caps) as { spanHz: number };
  const dial = state.main!.freqHz!;
  const view = { startHz: dial + rfMidHz - spanHz / 2, endHz: dial + rfMidHz + spanHz / 2 };
  const projection = audioScopeProjection(geometryOver(view), state, caps) as ScopeAudioProjection;
  const pixels = new Uint8Array(BINS).fill(8);
  for (const hz of toneHz === null ? [] : typeof toneHz === 'number' ? [toneHz] : toneHz) {
    pixels[Math.floor((projection.zero + hz * projection.perHz) * BINS)] = 160;
  }
  return { spanHz, projection, pixels };
}

/**
 * MOR-5865 (R6): the RF offset from the dial of the window's midpoint — the
 * anchor `AudioFftSource.resolve_view` centres the follow view on, the twin of
 * `audioScopeWindow`: the carrier plus the middle of the audio range, mirrored
 * on a `lower` axis.
 */
export function windowMidRfHz(state: ServerState, caps: Capabilities | null): number {
  const window = audioScopeWindow(state, caps)!;
  return window.carrierOffsetHz + (window.lower ? -1 : 1) * (window.fromHz + window.toHz) / 2;
}

// ── canvas capture ──

type Point = [number, number];
export type Stroke = { style: string; points: Point[] };
export type Text = { text: string; x: number; y: number };

export const TRACE_STYLE = 'rgba(0, 220, 220, 0.9)';
const TRAPEZOID_STYLE = 'rgba(240, 240, 240, 0.8)';

/** Whether the renderer drew a filter outline (MOR-5865: only from observed audio edges). */
export function hasOutline(strokes: Stroke[]): boolean {
  return strokes.some((stroke) => stroke.style === TRAPEZOID_STYLE);
}

/** The default box: the 400×160 the notch and PBT placement tests pin. */
export const AXIS_W = 400, AXIS_H = 160;

export function renderOnce(
  width: number, height: number, state: SpectrumState, rs = new AudioSpectrumRendererState(),
): { strokes: Stroke[]; texts: Text[] } {
  let style = '';
  let path: Point[] = [];
  const strokes: Stroke[] = [];
  const texts: Text[] = [];
  const ctx = new Proxy({
    canvas: { width, height },
    beginPath() { path = []; },
    moveTo(x: number, y: number) { path.push([x, y]); },
    lineTo(x: number, y: number) { path.push([x, y]); },
    closePath() {},
    stroke() { strokes.push({ style, points: [...path] }); },
    fill() {},
    fillText(text: string, x: number, y: number) { texts.push({ text: String(text), x, y }); },
    createLinearGradient: () => ({ addColorStop() {} }),
    set strokeStyle(value: string) { style = value; },
  }, { get: (target, key) => key in target ? Reflect.get(target, key) : () => {} }) as unknown as CanvasRenderingContext2D;
  recordCanvasLayers(ctx);
  renderAudioSpectrum(ctx, width, height, state, rs);
  return { strokes, texts };
}

/** The plain filter outline's bottom edge: whisker, bl, tl, tr, br, whisker. */
export function passbandEdge(strokes: Stroke[]): { bl: number; br: number } {
  const outline = strokes.find((stroke) => stroke.style === TRAPEZOID_STYLE);
  expect(outline).toBeDefined();
  const [, bl, , , br] = outline!.points;
  return { bl: bl[0], br: br[0] };
}

export function tracePeakX(strokes: Stroke[]): number {
  const trace = strokes.find((stroke) => stroke.style === TRACE_STYLE);
  expect(trace).toBeDefined();
  return trace!.points.reduce((best, point) => (point[1] < best[1] ? point : best))[0];
}

/** The frequency ticks along the bottom edge, left to right. */
export function ticks(texts: Text[], height: number): Text[] {
  return texts.filter((entry) => entry.y === height - 3).sort((a, b) => a.x - b.x);
}

/** `'−1.5k'` → −1500, `'600'` → 600. */
export function labelHz(label: string): number {
  const sign = label.startsWith('−') ? -1 : 1;
  const body = sign < 0 ? label.slice(1) : label;
  return sign * (body.endsWith('k') ? parseFloat(body) * 1000 : Number(body));
}
