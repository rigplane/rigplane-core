/** MOR-2475: passband placement depends only on the explicit capabilities. */
import { afterEach, describe, expect, it } from 'vitest';

import type { Capabilities } from '$lib/types/capabilities';
import {
  renderAudioSpectrum as rawRenderAudioSpectrum,
  AudioSpectrumRendererState,
  type SpectrumState,
} from '../audio-spectrum-renderer';
import { recordCanvasLayers } from '$lib/renderers/__tests__/canvas-layers-fixture';
function renderAudioSpectrum(ctx: CanvasRenderingContext2D, width: number, height: number, state: SpectrumState, rs = new AudioSpectrumRendererState()) {
  recordCanvasLayers(ctx); return rawRenderAudioSpectrum(ctx, width, height, state, rs);
}
import { audioScopePassband } from '$lib/runtime/adapters/scope-adapter';
import { audioState, IC7300_AUDIO_CAPS, IC7300_AUDIO_STATE } from './audio-scope-fixture';
import { setCapabilities } from '$lib/stores/capabilities.svelte';

function caps(overrides: Partial<Capabilities> = {}): Capabilities {
  return {
    model: 'fixture', scope: true, audio: true, tx: true,
    capabilities: ['scope', 'audio', 'tx', 'pbt'],
    receivers: 1, vfoScheme: 'single', freqRanges: [], modes: [], filters: [],
    audioConfig: { sampleRate: 48000, channels: 1, codecs: ['pcm16'] },
    webrtc: { available: false, enabled: false },
    txBands: [], scopeSource: 'hardware', audioFftAvailable: false,
    stateContractVersion: 1, providerGeneration: 0, ...overrides,
  } as Capabilities;
}

const STORE_CAPS = caps({
  controls: {
    pbt_inner: { raw_min: 0, raw_max: 255, raw_center: 100, display_min: -900, display_max: 900 },
  } as Capabilities['controls'],
});

const NEUTRAL_STORE_CAPS = caps();
afterEach(() => setCapabilities(NEUTRAL_STORE_CAPS));

const PLAIN_STROKE = 'rgba(240, 240, 240, 0.8)';

type Stroke = { style: string; points: [number, number][] };

function mockCtxWithStrokes() {
  const noop = () => {};
  const strokes: Stroke[] = [];
  let current: [number, number][] = [];
  let style = '';
  const ctx = {
    clearRect: noop,
    fillRect: noop,
    fillText: noop,
    beginPath: () => { current = []; },
    moveTo: (x: number, y: number) => { current.push([x, y]); },
    lineTo: (x: number, y: number) => { current.push([x, y]); },
    closePath: noop,
    stroke: () => { strokes.push({ style, points: current }); },
    fill: noop,
    clip: noop,
    save: noop,
    restore: noop,
    quadraticCurveTo: noop,
    createLinearGradient: () => ({ addColorStop: noop }),
    set fillStyle(_: unknown) {},
    set strokeStyle(v: string) { style = v; },
    set lineWidth(_: unknown) {},
    set font(_: unknown) {},
    set textAlign(_: unknown) {},
  } as unknown as CanvasRenderingContext2D;
  return { ctx, strokes };
}

function baseState(overrides: Partial<SpectrumState> = {}): SpectrumState {
  return {
    pixels: null,
    bandwidth: 3600,
    filterWidth: 2400,
    filterWidthMax: 3600,
    ifShift: 0,
    pbtInner: 128,
    pbtOuter: 128,
    manualNotch: false,
    notchFreq: 128,
    contour: 0,
    contourFreq: 128,
    ...overrides,
  };
}

describe('audio passband never reads PBT metadata from the capabilities store (MOR-2475)', () => {
  const state = audioState(IC7300_AUDIO_STATE, { mode: 'USB', filterWidth: 2400, pbtInner: 200, pbtOuter: 56 });
  const projection = { zero: 0, perHz: 1 / 4000, spanHz: 4000 };

  it('draws the measured overlap regardless of the store’s PBT scale', () => {
    setCapabilities(STORE_CAPS);
    const { ctx, strokes } = mockCtxWithStrokes();
    const passband = audioScopePassband(state, IC7300_AUDIO_CAPS);
    renderAudioSpectrum(ctx, 400, 160, baseState({ projection, passband }));
    const outlines = strokes.filter((stroke) => stroke.style === PLAIN_STROKE);
    expect(outlines).toHaveLength(1);
    // PBT shifts the 300..2700 Hz window by +700 and -700 Hz, leaving 1000..2000 Hz in both legs.
    expect(outlines[0].points[1][0]).toBeCloseTo(100);
    expect(outlines[0].points[4][0]).toBeCloseTo(200);
  });

  it('draws no outline when the explicit capabilities omit the range even if the store has it', () => {
    setCapabilities(STORE_CAPS);
    const { ctx, strokes } = mockCtxWithStrokes();
    const passband = audioScopePassband(state, { ...IC7300_AUDIO_CAPS, controls: undefined });
    expect(passband).toBeNull();
    renderAudioSpectrum(ctx, 400, 160, baseState({ projection, passband }));
    expect(strokes.some((stroke) => stroke.style === PLAIN_STROKE)).toBe(false);
  });
});
