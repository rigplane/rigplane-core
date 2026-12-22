import { FTX1_CAPABILITIES, FTX1_STATE } from '$lib/runtime/adapters/__tests__/fixtures/ftx1-profile';
import { webglFixture } from '$lib/renderers/__tests__/webgl-fixture';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { audioScopeGoldenNames, loadAudioScopeGolden } from '$lib/runtime/__tests__/scope-wire-fixture';
import { audioScopePassband, audioScopeWindow, ingressScopeFrame } from '$lib/runtime/adapters/scope-adapter';
import { IC7300_AUDIO_CAPS as IC7300_CAPABILITIES, IC7300_AUDIO_STATE as IC7300_STATE, audioState } from './audio-scope-fixture';
import { renderAudioSpectrum as rawRenderAudioSpectrum, AudioSpectrumRendererState, type SpectrumState } from '../audio-spectrum-renderer';
import { recordCanvasLayers } from '$lib/renderers/__tests__/canvas-layers-fixture';
function renderAudioSpectrum(ctx: CanvasRenderingContext2D, width: number, height: number, state: SpectrumState, rs = new AudioSpectrumRendererState()) {
  recordCanvasLayers(ctx); return rawRenderAudioSpectrum(ctx, width, height, state, rs);
}
import { renderSpectrum as rawRenderSpectrum, SpectrumRenderer as RawSpectrumRenderer, defaultSpectrumOptions } from '$lib/renderers/spectrum-renderer';
import { WaterfallRenderer, defaultWaterfallOptions } from '$lib/renderers/waterfall-renderer';
afterEach(() => { vi.restoreAllMocks(); });

function context() {
  let style = '', path: number[][] = [];
  const strokes: { style: string; points: number[][] }[] = [];
  const fills: number[][][] = [];
  const texts: { text: string; x: number }[] = [];
  const ctx = new Proxy({
    canvas: { width: 480, height: 160 },
    beginPath() { path = []; }, moveTo(x: number, y: number) { path.push([x, y]); },
    lineTo(x: number, y: number) { path.push([x, y]); },
    stroke() { strokes.push({ style, points: [...path] }); },
    fill() { fills.push([...path]); },
    fillText(text: string, x: number) { texts.push({ text: String(text), x }); },
    createLinearGradient: () => ({ addColorStop() {} }),
    createImageData: (width: number) => ({ width, height: 1, data: new Uint8ClampedArray(width * 4) }),
    putImageData: vi.fn(),
    set strokeStyle(value: string) { style = value; },
  }, { get: (target, key) => key in target ? Reflect.get(target, key) : () => {} }) as unknown as CanvasRenderingContext2D;
  return { ctx, strokes, fills, texts };
}

describe.each(audioScopeGoldenNames)('actual PCM → hub RF frame %s', name => {
  const { buffer, expected } = loadAudioScopeGolden(name);
  const result = ingressScopeFrame(buffer, { source: 'audio_fft', sourceId: 'audio_fft', epoch: 1 });
  if (!result.ok) throw new Error(result.reason);
  const { frame, geometry } = result;
  const carrier = expected.audioPassband.tunedHz + expected.audioPassband.carrierOffsetHz;
  const sign = expected.audioPassband.sideband === 'lower' ? -1 : 1;
  const rfSpan = geometry.view.endHz - geometry.view.startHz;
  const projection = { zero: (carrier - geometry.view.startHz) / rfSpan, perHz: sign / rfSpan,
    spanHz: sign === 1 ? geometry.view.endHz - carrier : carrier - geometry.view.startHz };
  // MOR-5865: the server's recorded mapping facts of this frame.
  const facts = expected.audioPassband;
  // MOR-5865 (R6): the outline comes from the one shared window function, from
  // the radio state the frame was recorded for — the twin of the server mapping.
  const sidedCw = expected.input.mode === 'CW-U' || expected.input.mode === 'CW-L';
  const caps = sidedCw ? FTX1_CAPABILITIES : IC7300_CAPABILITIES;
  const radio = audioState(sidedCw ? FTX1_STATE : IC7300_STATE, {
    mode: expected.input.mode, filterWidth: expected.input.filterWidthHz, cwPitch: expected.input.cwPitchHz,
  });
  const window = audioScopeWindow(radio, caps)!;
  const passband = audioScopePassband(radio, caps);
  const rfOf = (hz: number) => facts.carrierOffsetHz + sign * hz;
  const rendererState: SpectrumState = {
    pixels: frame.pixels, bandwidth: rfSpan, projection, filterWidth: expected.input.filterWidthHz,
    filterWidthMax: expected.input.filterWidthHz, ifShift: 0,
    pbtInner: 128, pbtOuter: 128, manualNotch: false, notchFreq: 128, contour: 0, contourFreq: 128, passband,
  };

  it('is the window the shared function derives from the radio state (the server mapping is its twin)', () => {
    // R1: the frame is the observed window — the passband plus its margin, or
    // the whole audio range where no edge is observed — and nothing narrower.
    expect([rfOf(window.fromHz), rfOf(window.toHz)].sort((a, b) => a - b))
      .toEqual([facts.lowOffsetHz, facts.highOffsetHz].sort((a, b) => a - b));
  });
  /** Columns one FFT bin is wide on the 480-px canvas. */
  const binPx = 480 / frame.pixels!.length;
  const TRACE_STYLE = 'rgba(0, 220, 220, 0.9)';
  const OUTLINE_STYLE = 'rgba(240, 240, 240, 0.8)';
  /** Centre of the trace's top: the PCM tone saturates, so its peak is a plateau. */
  function peakX(strokes: { style: string; points: number[][] }[]): number {
    const trace = strokes.find(stroke => stroke.style === TRACE_STYLE)!;
    const top = Math.min(...trace.points.map(([, y]) => y));
    const plateau = trace.points.filter(([, y]) => y <= top + 1e-6).map(([x]) => x);
    return plateau.reduce((sum, x) => sum + x, 0) / plateau.length;
  }

  if (expected.input.mode === 'LSB' || expected.input.mode === 'CW-L') {
    it('returns right to left along the retained lower-sideband peak envelope', () => {
      vi.spyOn(performance, 'now').mockReturnValue(0);
      const renderer = new SpectrumRenderer();
      renderer.setAvgEnabled(false);
      const options = { ...defaultSpectrumOptions, showRfOverlays: false,
        spanHz: projection.spanHz, centerHz: projection.spanHz / 2,
        sampleWindow: { start: projection.zero, end: projection.zero + projection.perHz * projection.spanHz },
        sampleAmplitudeMax: 160 };
      renderer.render(context().ctx, frame.pixels!, 480, 160, options);
      const { ctx, fills } = context();
      renderer.render(ctx, new Uint8Array(frame.pixels!.length), 480, 160, options);
      const polygon = fills.at(-1)!;
      const peakStart = polygon.findIndex(([, y]) => y < 159);
      expect(peakStart).toBeGreaterThan(0);
      const envelope = polygon.slice(peakStart);
      expect(envelope.length).toBeGreaterThan(50);
      expect(envelope.every(([x], i) => i === 0 || x <= envelope[i - 1][0])).toBe(true);
      // The return path starts at the right end of the canvas, where the
      // retained trace first rises above the baseline. A whole-sideband frame
      // (MOR-5865: nothing cropped) is silent in its top 2 kHz of audio, which
      // may still sit on the baseline.
      expect(polygon[peakStart][0]).toBeGreaterThan(480 * (1 - 2000 * Math.abs(projection.perHz)));
      const peak = envelope.reduce((best, point) => point[1] < best[1] ? point : best);
      expect(peak[0] / 480 * projection.spanHz).toBeCloseTo(expected.input.toneHz, -2);
      expect(frame.pixels?.buffer).toBe(buffer);
    });
  }

  it('places the real tone in the native AF trace at its own audio frequency, without a transformed pixel buffer', () => {
    const { ctx, strokes } = context();
    renderAudioSpectrum(ctx, 480, 160, rendererState, new AudioSpectrumRendererState());
    // MOR-5865: the canvas is the frame, so the tone peaks where its label stands.
    const toneX = 480 * (projection.zero + expected.input.toneHz * projection.perHz);
    expect(Math.abs(peakX(strokes) - toneX)).toBeLessThan(binPx + 1);
    expect(frame.pixels?.buffer).toBe(buffer);
  });

  const pitchHz = expected.input.cwPitchHz;
  if (pitchHz !== null && pitchHz === expected.input.toneHz) {
    it('puts a station on the pitch in the middle of the drawn passband (MOR-5865)', () => {
      const { ctx, strokes, texts } = context();
      renderAudioSpectrum(ctx, 480, 160, rendererState, new AudioSpectrumRendererState());
      const pitchX = 480 * (projection.zero + pitchHz * projection.perHz);
      const outline = strokes.find(stroke => stroke.style === OUTLINE_STYLE)!.points;
      const centre = (outline[1][0] + outline[4][0]) / 2;
      // This golden's filter is twice the pitch: the outline (the passband) is centred on it.
      expect((passband!.lowHz + passband!.highHz) / 2).toBe(pitchHz);
      expect(Math.abs(centre - pitchX)).toBeLessThan(1);
      expect(Math.abs(peakX(strokes) - pitchX)).toBeLessThan(binPx + 1);
      expect(Math.abs(texts.find(entry => entry.text === '600')!.x - pitchX)).toBeLessThan(1);
      expect(frame.pixels?.buffer).toBe(buffer);
    });
  }

  it('maps the same RF pixels through the main spectrum and waterfall at the AF tone position', () => {
    const { ctx, strokes } = context();
    const sampleWindow = { start: projection.zero, end: projection.zero + projection.perHz * projection.spanHz };
    renderSpectrum(ctx, frame.pixels!, 480, 160, { ...defaultSpectrumOptions, showRfOverlays: false,
      spanHz: projection.spanHz, centerHz: projection.spanHz / 2, sampleWindow, sampleAmplitudeMax: 160 });
    const trace = strokes.find(stroke => stroke.points.length >= 480)!;
    const peak = trace.points.reduce((best, point) => point[1] < best[1] ? point : best);
    expect(peak[0] / 480 * projection.spanHz).toBeCloseTo(expected.input.toneHz, -2);
    const f = webglFixture(480, 160);
    const waterfall = new WaterfallRenderer(f.canvas,
      { ...defaultWaterfallOptions, spanHz: projection.spanHz, centerHz: projection.spanHz / 2,
        colorScheme: 'grayscale', sampleWindow, sampleAmplitudeMax: 160 });
    waterfall.pushRow(frame.pixels!);
    const upload = f.named('texSubImage2D').at(-1)!;
    const bins = frame.pixels!;
    expect((upload.args[8] as Uint8Array).subarray(0, bins.length)).toEqual(bins);
    const mapping = f.named('bufferSubData').at(-1)!.args[2] as Float32Array;
    const bin = (expected.input.toneHz - projection.spanHz / 2 - mapping[0] - mapping[1]) / mapping[2];
    const peakBin = frame.pixels!.indexOf(Math.max(...frame.pixels!)) / frame.width;
    expect(bin).toBeCloseTo(peakBin, 1);
    waterfall.destroy();
  });
});

function renderSpectrum(...args: Parameters<typeof rawRenderSpectrum>) { recordCanvasLayers(args[0]); return rawRenderSpectrum(...args); }
class SpectrumRenderer extends RawSpectrumRenderer {
  override render(...args: Parameters<RawSpectrumRenderer['render']>) { recordCanvasLayers(args[0]); super.render(...args); }
}
