import { describe, it, expect, vi } from 'vitest';
import { scopeWire } from '$lib/runtime/__tests__/scope-wire-fixture';
import { parseCurrentScopeFrame } from '$lib/runtime/scope-frame';
import {
  renderAudioSpectrum as rawRenderAudioSpectrum,
  AudioSpectrumRendererState,
  sampleAudioAxis,
  audioTrapezoidGeometry,
  type SpectrumState,
} from '../audio-spectrum-renderer';
import { recordCanvasLayers } from '$lib/renderers/__tests__/canvas-layers-fixture';
function renderAudioSpectrum(ctx: CanvasRenderingContext2D, width: number, height: number, state: SpectrumState, rs = new AudioSpectrumRendererState()) {
  recordCanvasLayers(ctx); return rawRenderAudioSpectrum(ctx, width, height, state, rs);
}
import type { PbtRange } from '$lib/radio/filter-controls';
import { toAudioSpectrumProps } from '$lib/runtime/props/panel-props';
import {
  FTX1_CAPABILITIES,
  FTX1_STATE,
} from '$lib/runtime/adapters/__tests__/fixtures/ftx1-profile';

/** The range every PBT-publishing profile declares (ic705/ic7300/ic7610/
 *  ic9700: raw_center 128, display ±1200). The renderer consumes it only as
 *  the gate that a usable range is published; the Hz conversion itself is
 *  the measured lattice (MOR-2497), pinned in `filter-controls.test.ts`. */
const IC7610_PBT_RANGE: PbtRange = { rawCenter: 128, displayMin: -1200, displayMax: 1200 };

describe('sampleAudioAxis', () => {
  it('interpolates an 800-column 100 Hz wire frame monotonically when enlarged', () => {
    const pixels = Uint8Array.from({ length: 800 }, (_, i) => Math.floor(i / 5));
    const wire = scopeWire({ source: 'audio_fft', sourceId: 'audio_fft', receiver: null,
      viewStartHz: 7_100_000, viewEndHz: 7_100_100, pixels });
    const parsed = parseCurrentScopeFrame(wire, { source: 'audio_fft', sourceId: 'audio_fft', epoch: 1 });
    expect(parsed.ok).toBe(true);
    if (!parsed.ok || !parsed.frame.pixels) throw new Error('audio fixture was not parsed');
    const samples = Array.from({ length: 1600 }, (_, x) => sampleAudioAxis(parsed.frame.pixels!, x / 1600, (x + 1) / 1600));
    expect(samples.every((value, i) => i === 0 || value >= samples[i - 1])).toBe(true);
    expect(samples.some(value => !Number.isInteger(value))).toBe(true);
  });
  it('interpolates monotonically when enlarging and respects reversed axes', () => {
    const pixels = Uint8Array.from([0, 40, 80, 120]);
    const values = Array.from({ length: 16 }, (_, x) => sampleAudioAxis(pixels, x / 16, (x + 1) / 16));
    expect(values.every((value, i) => i === 0 || value >= values[i - 1])).toBe(true);
    expect(values[5]).toBeGreaterThan(values[4]);
    expect(sampleAudioAxis(pixels, 6 / 16, 5 / 16)).toBe(values[5]);
  });

  it('retains a narrow peak when shrinking a dense frame', () => {
    const pixels = new Uint8Array(800);
    pixels[401] = 160;
    expect(sampleAudioAxis(pixels, 0.5, 0.51)).toBe(160);
  });
});

// ── renderAudioSpectrum ──────────────────────────────────────────────────────

describe('renderAudioSpectrum', () => {
  function mockCtx(): CanvasRenderingContext2D {
    const noop = () => {};
    return {
      clearRect: noop,
      fillRect: noop,
      fillText: noop,
      beginPath: noop,
      moveTo: noop,
      lineTo: noop,
      closePath: noop,
      stroke: noop,
      fill: noop,
      clip: noop,
      save: noop,
      restore: noop,
      quadraticCurveTo: noop,
      createLinearGradient: () => ({ addColorStop: noop }),
      set fillStyle(_: any) {},
      set strokeStyle(_: any) {},
      set lineWidth(_: any) {},
      set font(_: any) {},
      set textAlign(_: any) {},
    } as unknown as CanvasRenderingContext2D;
  }

  const baseState: SpectrumState = {
    pixels: new Uint8Array(100).fill(40),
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
  };

  it('places the translated unknown-edge label below a colliding filter label', () => {
    const label = 'Радио не сообщает границы фильтра';
    const ctx = mockCtx();
    const calls: Array<{ text: string; x: number; y: number; align: string; font: string }> = [];
    let align = '';
    let font = '';
    Object.defineProperty(ctx, 'textAlign', { set: (value: string) => { align = value; } });
    Object.defineProperty(ctx, 'font', { set: (value: string) => { font = value; } });
    Object.defineProperty(ctx, 'measureText', { value: (text: string) => ({ width: text.length * (font.startsWith('9px') ? (/[А-Яа-я]/.test(text) ? 6 : 5) : 7) }) });
    Object.defineProperty(ctx, 'fillText', { value: (text: string, x: number, y: number) => calls.push({ text, x, y, align, font }) });
    renderAudioSpectrum(ctx, 200, 100, { ...baseState, edgesLabel: label });
    expect(calls).toContainEqual({ text: 'Filter: 2400 Hz', x: 100, y: 13, align: 'center', font: '11px system-ui, sans-serif' });
    const lines = calls.filter(call => call.y === 25 || call.y === 37);
    expect(lines.map(call => call.text).join(' ')).toBe(label);
    expect(lines).toHaveLength(2);
    expect(lines.every(call => call.x === 100 && call.align === 'center' &&
      call.font.startsWith('9px') && call.text.length * 6 <= 188)).toBe(true);
    calls.length = 0;
    renderAudioSpectrum(ctx, 1400, 100, { ...baseState, edgesLabel: label });
    expect(calls).toContainEqual({ text: label, x: 1394, y: 13, align: 'right', font: '11px system-ui, sans-serif' });
    calls.length = 0;
    const english = 'Radio does not report filter edges';
    renderAudioSpectrum(ctx, 200, 100, { ...baseState, edgesLabel: english });
    const englishLines = calls.filter(call => call.text === english);
    expect(englishLines).toHaveLength(1);
    expect(englishLines[0]).toMatchObject({ x: 100, y: 25, align: 'center', font: '9px system-ui, sans-serif' });
    expect(english.length * 5).toBeLessThanOrEqual(188);
    calls.length = 0;
    renderAudioSpectrum(ctx, 200, 100, { ...baseState, edgesLabel: null, passband: { lowHz: 350, highHz: 850 } });
    expect(calls.some(call => call.text === label)).toBe(false);
  });

  it.each([
    ['無線機はフィルターの境界を報告しません', 200],
    ['無線機はフィルターの境界を報告しません', 120],
    ['AReallyLongUnbrokenWordThatNeedsMoreThanTwoLinesAtThisWidth', 120],
  ])('wraps unbroken label %s within width %i', (label, width) => {
    const ctx = mockCtx();
    const calls: Array<{ text: string; y: number; font: string }> = [];
    let font = '';
    Object.defineProperty(ctx, 'font', { set: (value: string) => { font = value; } });
    Object.defineProperty(ctx, 'measureText', { value: (text: string) => ({ width: Array.from(text).length * (font.startsWith('9px') ? 9 : 11) }) });
    Object.defineProperty(ctx, 'fillText', { value: (text: string, _x: number, y: number) => calls.push({ text, y, font }) });
    renderAudioSpectrum(ctx, width, 100, { ...baseState, edgesLabel: label });
    const lines = calls.filter(call => call.font.startsWith('9px') && call.y >= 25 && call.y < 97);
    expect(lines.map(call => call.text).join('')).toBe(label);
    expect(lines.every(call => Array.from(call.text).length * 9 <= width - 12)).toBe(true);
  });

  it('draws both scaled PBT outlines and clips the trace to their intersection while retaining notch and contour', () => {
    const wire = scopeWire({ source: 'audio_fft', sourceId: 'audio_fft', receiver: null,
      viewStartHz: 7_100_000, viewEndHz: 7_104_000, pixels: new Uint8Array(100).fill(40) });
    const parsed = parseCurrentScopeFrame(wire, { source: 'audio_fft', sourceId: 'audio_fft', epoch: 1 });
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) throw new Error('audio fixture was not parsed');
    const ctx = mockCtx();
    let style = '';
    const strokes: string[] = [];
    const clips = vi.fn();
    let path: [number, number][] = [];
    const clippedPaths: [number, number][][] = [];
    const contour = vi.fn();
    const fills: string[] = [];
    Object.defineProperty(ctx, 'strokeStyle', { set: (value: string) => { style = value; } });
    Object.defineProperty(ctx, 'stroke', { value: () => strokes.push(style) });
    Object.defineProperty(ctx, 'beginPath', { value: () => { path = []; } });
    Object.defineProperty(ctx, 'moveTo', { value: (x: number, y: number) => path.push([x, y]) });
    Object.defineProperty(ctx, 'lineTo', { value: (x: number, y: number) => path.push([x, y]) });
    Object.defineProperty(ctx, 'clip', { value: () => { clips(); clippedPaths.push([...path]); } });
    Object.defineProperty(ctx, 'quadraticCurveTo', { value: contour });
    Object.defineProperty(ctx, 'fillStyle', { set: (value: string) => fills.push(value) });
    renderAudioSpectrum(ctx, 400, 160, { ...baseState, pixels: parsed.frame.pixels, projection: { zero: 0, perHz: 1 / 4000, spanHz: 4000 },
      passband: { lowHz: 500, highHz: 2900 }, pbtRange: IC7610_PBT_RANGE, pbtStepHz: 50,
      pbtInner: 200, pbtOuter: 56, manualNotch: true, contour: 128 });
    expect(strokes).toContain('rgba(80, 180, 255, 0.7)');
    expect(strokes).toContain('rgba(255, 160, 60, 0.7)');
    expect(clips).toHaveBeenCalledTimes(2);
    expect(clippedPaths[0]).not.toEqual(clippedPaths[1]);
    expect(clippedPaths.every((polygon) => polygon.length === 4)).toBe(true);
    expect(contour).toHaveBeenCalled();
    expect(fills).toContain('rgba(255, 80, 40, 0.5)');
  });

  it('keeps the contour at its filter frequency when PBT is shifted', () => {
    const ctx = mockCtx();
    const curve = vi.fn();
    Object.defineProperty(ctx, 'quadraticCurveTo', { value: curve });
    renderAudioSpectrum(ctx, 400, 160, { ...baseState, pixels: null,
      projection: { zero: 0, perHz: 1 / 4000, spanHz: 4000 },
      passband: { lowHz: 500, highHz: 2900 }, pbtRange: IC7610_PBT_RANGE,
      pbtStepHz: 50, pbtInner: 200, pbtOuter: 56, contour: 128, contourFreq: 0 });
    // The unshifted filter top starts at 500 Hz plus the 44.1 px slope.
    const frequencyHz = 500 + (160 - 18 - 16) * 0.35 * 10;
    expect(curve).toHaveBeenCalledTimes(1);
    expect(curve.mock.calls[0][0]).toBeCloseTo(400 * frequencyHz / 4000, 9);
  });

  it('does not crop an unknown-edge scaled wire frame even when a filter width is reported', () => {
    const wire = scopeWire({ source: 'audio_fft', sourceId: 'audio_fft', receiver: null,
      viewStartHz: 7_100_000, viewEndHz: 7_124_000, pixels: new Uint8Array(800).fill(80) });
    const parsed = parseCurrentScopeFrame(wire, { source: 'audio_fft', sourceId: 'audio_fft', epoch: 1 });
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) throw new Error('audio fixture was not parsed');
    const ctx = mockCtx();
    const clip = vi.fn();
    Object.defineProperty(ctx, 'clip', { value: clip });
    renderAudioSpectrum(ctx, 400, 160, { ...baseState, pixels: parsed.frame.pixels,
      filterWidth: 2700, passband: null, projection: { zero: 0, perHz: 1 / 24000, spanHz: 24000 } });
    expect(clip).not.toHaveBeenCalled();
  });

  it('exports shifted polygons with mirrored axis polarity', () => {
    const polygons = audioTrapezoidGeometry((hz) => 400 - hz / 10, { lowHz: 500, highHz: 1500 }, 20, [-100, 100]);
    expect(polygons).toEqual([[260, 280, 340, 360], [240, 260, 320, 340]]);
  });

  it('draws every frame while filter width is unknown and after it becomes known', () => {
    const ctx = mockCtx();
    let style = '';
    const strokes: string[] = [];
    Object.defineProperty(ctx, 'strokeStyle', { set: (value: string) => { style = value; } });
    Object.defineProperty(ctx, 'stroke', { value: () => strokes.push(style) });
    const labels = vi.fn();
    Object.defineProperty(ctx, 'fillText', { value: labels });
    const rs = new AudioSpectrumRendererState();
    for (const filterWidth of [NaN, NaN, NaN, 2400]) {
      strokes.length = 0;
      renderAudioSpectrum(ctx, 400, 160, { ...baseState, filterWidth }, rs);
      expect(strokes).toContain('rgba(0, 220, 220, 0.9)');
    }
    expect(labels).toHaveBeenCalledWith('Filter: 2400 Hz', 200, 13);
    // MOR-4271: rendering never resets renderer state — the smoothed buffer
    // the frames converged on is the same instance the last render used.
    expect(rs.smoothed).not.toBeNull();
    expect(rs.smoothed!.some((value) => value > 0)).toBe(true);
  });

  it('maps both halves of an unknown-width FFT and hides stale overlays', () => {
    const ctx = mockCtx();
    const points: [number, number][] = [];
    const labels = vi.fn();
    Object.defineProperty(ctx, 'fillText', { value: labels });
    Object.defineProperty(ctx, 'lineTo', { value: (x: number, y: number) => points.push([x, y]) });
    const rs = new AudioSpectrumRendererState();
    renderAudioSpectrum(ctx, 400, 160, baseState, rs);
    labels.mockClear();
    points.length = 0;
    const pixels = new Uint8Array(100);
    pixels[25] = 160;
    pixels[75] = 160;
    renderAudioSpectrum(ctx, 400, 160, { ...baseState, pixels, filterWidth: NaN }, rs);
    expect(labels.mock.calls.some(([label]) => String(label).startsWith('Filter:'))).toBe(false);
    // A rising column reaches its full bin on the first frame (MOR-5985).
    expect(points.some(([x, y]) => x === 100 && y < 19)).toBe(true);
    expect(points.some(([x, y]) => x === 300 && y < 19)).toBe(true);
  });

  it('attacks in one frame and halves the remaining distance on decay', () => {
    const rs = new AudioSpectrumRendererState();
    const ctx = mockCtx();
    const paint = (value: number) => renderAudioSpectrum(ctx, 400, 160,
      { ...baseState, pixels: new Uint8Array(100).fill(value), filterWidth: NaN }, rs);
    paint(0);
    paint(160);
    expect(rs.smoothed![100]).toBe(1);
    paint(0);
    expect(rs.smoothed![100]).toBe(0.5);
    paint(0);
    expect(rs.smoothed![100]).toBe(0.25);
  });

  it('does not poison smoothing when bandwidth is unknown', () => {
    const rs = new AudioSpectrumRendererState();
    renderAudioSpectrum(mockCtx(), 400, 160, { ...baseState, bandwidth: NaN }, rs);
    expect(rs.smoothed?.every(Number.isFinite)).toBe(true);
  });

  it('renders without throwing for valid state', () => {
    expect(() => renderAudioSpectrum(mockCtx(), 400, 160, baseState)).not.toThrow();
  });

  it('renders without throwing for null pixels', () => {
    const state = { ...baseState, pixels: null };
    expect(() => renderAudioSpectrum(mockCtx(), 400, 160, state)).not.toThrow();
  });

  it('renders without throwing for empty pixels', () => {
    const state = { ...baseState, pixels: new Uint8Array(0) };
    expect(() => renderAudioSpectrum(mockCtx(), 400, 160, state)).not.toThrow();
  });

  it('renders with PBT active', () => {
    const state = { ...baseState, pbtInner: 200, pbtOuter: 56, pbtRange: IC7610_PBT_RANGE };
    expect(() => renderAudioSpectrum(mockCtx(), 400, 160, state)).not.toThrow();
  });

  it('renders with manual notch', () => {
    const state = { ...baseState, manualNotch: true, notchFreq: 100 };
    expect(() => renderAudioSpectrum(mockCtx(), 400, 160, state)).not.toThrow();
  });

  it('renders with contour active', () => {
    const state = { ...baseState, contour: 128, contourFreq: 100 };
    expect(() => renderAudioSpectrum(mockCtx(), 400, 160, state)).not.toThrow();
  });

  it('handles very small canvas', () => {
    expect(() => renderAudioSpectrum(mockCtx(), 10, 10, baseState)).not.toThrow();
  });

  it('handles max amplitude pixels', () => {
    const state = { ...baseState, pixels: new Uint8Array(100).fill(160) };
    expect(() => renderAudioSpectrum(mockCtx(), 400, 160, state)).not.toThrow();
  });

  it('handles narrow filter', () => {
    const state = { ...baseState, filterWidth: 200, filterWidthMax: 3600 };
    expect(() => renderAudioSpectrum(mockCtx(), 400, 160, state)).not.toThrow();
  });

  it('handles wide bandwidth', () => {
    const state = { ...baseState, bandwidth: 48000 };
    expect(() => renderAudioSpectrum(mockCtx(), 400, 160, state)).not.toThrow();
  });

  /**
   * A12 (MOR-1409, Core #2317, coordinator adjudication comment
   * 5246487510) — a connected receiver that has never reported
   * `filterWidth` (optional field) reaches this renderer as `NaN`
   * (panel-props.ts's `toAudioSpectrumProps` no longer fabricates
   * `?? 2400`). Unguarded, the Filter label draw call renders the literal
   * "Filter: NaN Hz" on the desktop AUDIO SCOPE canvas (verifier-executed
   * probe on the unguarded candidate, `audio-spectrum-renderer.ts:152`).
   * The guard must suppress/placeholder the label instead.
   */
  describe('Filter label — no "NaN" leak for a non-finite filterWidth (MOR-1409 A12)', () => {
    function mockCtxWithFillTextSpy() {
      const ctx = mockCtx();
      const fillText = vi.fn();
      Object.defineProperty(ctx, 'fillText', { value: fillText, writable: true });
      return { ctx, fillText };
    }

    // `pixels: null` here is deliberate, not incidental — it isolates
    // this describe block's original (label-only) finding from the
    // separate, more severe crash the second describe block below
    // documents and fixes.
    //
    // MOR-1409 A12 follow-up (coordinator adjudication addendum, comment
    // 5246612628): the guard scope EXPANDED from "placeholder the label"
    // to "skip the entire filter-overlay geometry" — so a non-finite
    // filterWidth now draws NO Filter-prefixed label at all (not even a
    // placeholder), superseding this describe block's original two
    // "does not draw a NaN substring" / "draws the placeholder" tests
    // (the former is now vacuous — there is no label call to inspect —
    // and is replaced by this single "no label at all" pin).
    it('draws no Filter-prefixed label at all for a non-finite filterWidth (guard scope expanded, comment 5246612628)', () => {
      const rs = new AudioSpectrumRendererState();
      const { ctx, fillText } = mockCtxWithFillTextSpy();
      const state = { ...baseState, filterWidth: Number.NaN, pixels: null };
      renderAudioSpectrum(ctx, 400, 160, state, rs);
      const filterLabelCall = fillText.mock.calls.find((call) =>
        String(call[0]).startsWith('Filter:'),
      );
      expect(filterLabelCall).toBeUndefined();
    });

    /**
     * A12 follow-up (MOR-1409, Core #2317, coordinator adjudication
     * addendum comment 5246612628, extending 5246487510). The prior
     * pin here documented that populated `pixels` + a non-finite
     * `filterWidth` threw `RangeError: Invalid array length` — that was
     * a real, more severe defect (not just a label glitch) newly
     * reachable through A12's honest sentinel, out of the original
     * label-only grant. The grant was expanded: the guard now skips the
     * filter-overlay geometry when the width is unknown. The spectrum
     * now draws unclipped in that case, without throwing.
     */
    it('renders without throwing for populated pixels + a non-finite filterWidth (was: RangeError)', () => {
      const rs = new AudioSpectrumRendererState();
      const { ctx } = mockCtxWithFillTextSpy();
      const state = { ...baseState, filterWidth: Number.NaN };
      expect(() => renderAudioSpectrum(ctx, 400, 160, state, rs)).not.toThrow();
    });

    it('draws no Filter-overlay label for populated pixels + a non-finite filterWidth', () => {
      const rs = new AudioSpectrumRendererState();
      const { ctx, fillText } = mockCtxWithFillTextSpy();
      const state = { ...baseState, filterWidth: Number.NaN };
      renderAudioSpectrum(ctx, 400, 160, state, rs);
      const filterLabelCall = fillText.mock.calls.find((call) =>
        String(call[0]).startsWith('Filter:'),
      );
      expect(filterLabelCall).toBeUndefined();
    });

    it('still draws the frequency-grid "0" center label for populated pixels + a non-finite filterWidth (the rest of the spectrum renders normally)', () => {
      const rs = new AudioSpectrumRendererState();
      const { ctx, fillText } = mockCtxWithFillTextSpy();
      const state = { ...baseState, filterWidth: Number.NaN };
      renderAudioSpectrum(ctx, 400, 160, state, rs);
      const zeroLabelCall = fillText.mock.calls.find((call) => call[0] === '0');
      expect(zeroLabelCall).not.toBeUndefined();
    });

    it('finite-value regression pin: the overlay is still drawn (Filter label present) for a finite filterWidth', () => {      const rs = new AudioSpectrumRendererState();
      const { ctx, fillText } = mockCtxWithFillTextSpy();
      const state = { ...baseState, filterWidth: 2400 };
      renderAudioSpectrum(ctx, 400, 160, state, rs);
      const filterLabelCall = fillText.mock.calls.find((call) =>
        String(call[0]).startsWith('Filter:'),
      );
      expect(filterLabelCall?.[0]).toBe('Filter: 2400 Hz');
    });

    it('still draws the real formatted width for a finite filterWidth', () => {
      const rs = new AudioSpectrumRendererState();
      const { ctx, fillText } = mockCtxWithFillTextSpy();
      const state = { ...baseState, filterWidth: 2400 };
      renderAudioSpectrum(ctx, 400, 160, state, rs);
      const filterLabelCall = fillText.mock.calls.find((call) =>
        String(call[0]).startsWith('Filter:'),
      );
      expect(filterLabelCall?.[0]).toBe('Filter: 2400 Hz');
    });
  });

  /**
   * MOR-2475 PR-3 — with a published `notchFreqDomain` the marker is placed
   * by the decoded frequency over the drawn passband (0..filterHz across
   * the trapezoid top tl..tr), clamped to the edge outside the span; with
   * no domain the raw 0-255 placement is byte-for-byte today's. Geometry
   * constants below mirror the renderer's own expressions for width=400,
   * height=160, filterWidth=2400, filterWidthMax=3600, centered PBT.
   */
  describe('manual-notch marker placement (MOR-2475 PR-3)', () => {
    const FTX1_NOTCH_DISPLAY_DOMAIN = { min: 10, max: 3200, step: 10, origin: 10 };

    const TRAP_TOP = 18;
    const TRAP_H = 160 - 18 - 16;
    const FILTER_RATIO = Math.min(1, 2400 / 3600) * 0.75;
    const TOP_HALF_W = (400 * 0.45 - TRAP_H * 0.35) * FILTER_RATIO;
    const TL = 200 - TOP_HALF_W;
    const TR = 200 + TOP_HALF_W;
    const APEX_Y = TRAP_TOP + TRAP_H * 0.55;

    function mockCtxWithPaths() {
      const ctx = mockCtx();
      const paths: [number, number][][] = [];
      let current: [number, number][] = [];
      Object.defineProperty(ctx, 'beginPath', {
        value: () => { current = []; paths.push(current); },
      });
      Object.defineProperty(ctx, 'moveTo', {
        value: (x: number, y: number) => { current.push([x, y]); },
      });
      Object.defineProperty(ctx, 'lineTo', {
        value: (x: number, y: number) => { current.push([x, y]); },
      });
      return { ctx, paths };
    }

    function notchApexX(state: SpectrumState): number {
      const rs = new AudioSpectrumRendererState();
      const { ctx, paths } = mockCtxWithPaths();
      renderAudioSpectrum(ctx, 400, 160, state, rs);
      // The notch triangle is the only path with a point at the apex depth.
      const notch = paths.find((p) => p.some(([, y]) => Math.abs(y - APEX_Y) < 1e-9));
      expect(notch).toBeDefined();
      return notch![1][0];
    }

    const unknownEdges = {
      ...baseState, pixels: null, passband: null,
      projection: { zero: 0, perHz: 1 / 4000, spanHz: 4000 },
    };

    it('draws a frequency-domain notch on the scaled axis when USB edges are unknown', () => {
      const x = notchApexX({ ...unknownEdges, manualNotch: true,
        notchFreq: 1200, notchFreqDomain: FTX1_NOTCH_DISPLAY_DOMAIN });
      expect(x).toBeCloseTo(120, 9);
    });

    it('does not draw a raw notch when scaled filter edges are unknown', () => {
      const { ctx, paths } = mockCtxWithPaths();
      renderAudioSpectrum(ctx, 400, 160, { ...unknownEdges, manualNotch: true, notchFreq: 100 });
      expect(paths.some((p) => p.some(([, y]) => Math.abs(y - APEX_Y) < 1e-9))).toBe(false);
    });

    it('does not draw contour when scaled filter edges are unknown', () => {
      const ctx = mockCtx();
      const curve = vi.fn();
      Object.defineProperty(ctx, 'quadraticCurveTo', { value: curve });
      renderAudioSpectrum(ctx, 400, 160, { ...unknownEdges, contour: 128 });
      expect(curve).not.toHaveBeenCalled();
    });

    it('places a domain-published notch by decoded frequency over the drawn passband', () => {
      const x = notchApexX({
        ...baseState, pixels: null, manualNotch: true,
        notchFreq: 1600, notchFreqDomain: FTX1_NOTCH_DISPLAY_DOMAIN,
      });
      expect(x).toBeCloseTo(TL + (1600 / 2400) * (TR - TL), 9);
    });

    it('keeps the raw 0-255 placement when no domain is published', () => {
      const x = notchApexX({
        ...baseState, pixels: null, manualNotch: true, notchFreq: 100,
      });
      expect(x).toBeCloseTo(TL + (100 / 255) * (TR - TL), 9);
    });

    it('clamps a notch frequency beyond the drawn passband to the trapezoid edge', () => {
      const x = notchApexX({
        ...baseState, pixels: null, manualNotch: true,
        notchFreq: 3200, notchFreqDomain: FTX1_NOTCH_DISPLAY_DOMAIN,
      });
      expect(x).toBeCloseTo(TR, 9);
    });

    it('places a domain notch inside one shifted PBT outline at its frequency', () => {
      const x = notchApexX({ ...baseState, pixels: null, manualNotch: true,
        notchFreq: 1000, notchFreqDomain: FTX1_NOTCH_DISPLAY_DOMAIN,
        projection: { zero: 0, perHz: 1 / 4000, spanHz: 4000 },
        passband: { lowHz: 500, highHz: 2900 }, pbtRange: IC7610_PBT_RANGE,
        pbtStepHz: 50, pbtInner: 200, pbtOuter: 56 });
      expect(x).toBeCloseTo(400 * 1000 / 4000, 9);
    });
  });

  /**
   * MOR-2475 PR-4 — the PBT overlay converts raw→Hz through the range handed
   * in `SpectrumState.pbtRange`, and only then. MOR-2497 (post-#3519): the
   * lattice step is likewise handed in as `SpectrumState.pbtStepHz` for the
   * current mode. Geometry mirrors the
   * renderer's own expressions for width=400, filterWidth=2400,
   * filterWidthMax=3600 (shiftRef = 2400, totalHalfW = 180): a passed-range
   * inner displacement of +675 Hz centers the inner trapezoid at
   * 200 + (675/2400)·180·0.6 = 230.375, the outer (−675 Hz) at 169.625.
   */
  describe('PBT overlay placement from the passed range (MOR-2475 PR-4)', () => {
    const TRAP_TOP = 18;
    const INNER_PBT_STROKE = 'rgba(80, 180, 255, 0.7)';
    const OUTER_PBT_STROKE = 'rgba(255, 160, 60, 0.7)';
    const PLAIN_STROKE = 'rgba(240, 240, 240, 0.8)';

    type Stroke = { style: string; points: [number, number][] };

    function mockCtxWithStrokes() {
      const ctx = mockCtx();
      const strokes: Stroke[] = [];
      let current: [number, number][] = [];
      let style = '';
      Object.defineProperty(ctx, 'beginPath', {
        value: () => { current = []; },
      });
      Object.defineProperty(ctx, 'moveTo', {
        value: (x: number, y: number) => { current.push([x, y]); },
      });
      Object.defineProperty(ctx, 'lineTo', {
        value: (x: number, y: number) => { current.push([x, y]); },
      });
      Object.defineProperty(ctx, 'stroke', {
        value: () => { strokes.push({ style, points: current }); },
      });
      Object.defineProperty(ctx, 'strokeStyle', {
        set: (v: string) => { style = v; },
      });
      return { ctx, strokes };
    }

    /** Center x of a trapezoid stroke: the midpoint of its top edge. */
    function centerXOf(strokes: Stroke[], color: string): number | undefined {
      const stroke = strokes.find((s) => s.style === color);
      if (!stroke) return undefined;
      const top = stroke.points.filter(([, y]) => y === TRAP_TOP);
      return (top[0][0] + top[top.length - 1][0]) / 2;
    }

    it('places the twin trapezoids by the passed range', () => {
      const { ctx, strokes } = mockCtxWithStrokes();
      renderAudioSpectrum(ctx, 400, 160, {
        ...baseState, pixels: null, pbtInner: 200, pbtOuter: 56,
        pbtRange: IC7610_PBT_RANGE, pbtStepHz: 50,
      }, new AudioSpectrumRendererState());
      // MOR-2497 step 2: placed off the MEASURED lattice at the 2400 Hz filter
      // this fixture declares, which has 2400/50 + 1 = 49 positions. Raw 200 is
      // nearest position 38 (+700 Hz) and raw 56 nearest position 10 (-700 Hz);
      // the centres are then 200 +/- (700/2400)*180*0.6 = 200 +/- 31.5. The
      // retired conversion read these raws as +/-675 Hz -- off the lattice, so
      // not offsets the radio can actually be at.
      expect(centerXOf(strokes, INNER_PBT_STROKE)).toBeCloseTo(231.5, 9);
      expect(centerXOf(strokes, OUTER_PBT_STROKE)).toBeCloseTo(168.5, 9);
    });

    it('draws no PBT overlay and no passband shift when no range is published', () => {
      const { ctx, strokes } = mockCtxWithStrokes();
      renderAudioSpectrum(ctx, 400, 160, {
        ...baseState, pixels: null, pbtInner: 200, pbtOuter: 56,
      }, new AudioSpectrumRendererState());
      expect(strokes.some((s) => s.style === INNER_PBT_STROKE)).toBe(false);
      expect(strokes.some((s) => s.style === OUTER_PBT_STROKE)).toBe(false);
      expect(centerXOf(strokes, PLAIN_STROKE)).toBeCloseTo(200, 9);
    });

    // MOR-2497 (post-#3519): the lattice step is per MODE and handed in as
    // `pbtStepHz` — 200 Hz in AM, 50 Hz in SSB/CW/RTTY. Width 2400, raw 200:
    // +800 Hz at the AM step (+700 at 50 Hz), centres 200 ± Hz·0.045.
    it('places the trapezoids by the passed per-mode step (AM 200 Hz differs from the 50 Hz SSB step)', () => {
      const { ctx, strokes } = mockCtxWithStrokes();
      renderAudioSpectrum(ctx, 400, 160, {
        ...baseState, pixels: null, pbtInner: 200, pbtOuter: 56,
        pbtRange: IC7610_PBT_RANGE, pbtStepHz: 200,
      }, new AudioSpectrumRendererState());
      expect(centerXOf(strokes, INNER_PBT_STROKE)).toBeCloseTo(236, 9);
      expect(centerXOf(strokes, OUTER_PBT_STROKE)).toBeCloseTo(164, 9);
    });

    // A mode without twin PBT (FM) declares no step: the props layer passes
    // none and the renderer has no honest raw→Hz conversion — the trapezoids
    // sit unshifted, exactly as a width that forms no lattice already behaves.
    it('draws the twin trapezoids unshifted when the range is passed without a step', () => {
      const { ctx, strokes } = mockCtxWithStrokes();
      renderAudioSpectrum(ctx, 400, 160, {
        ...baseState, pixels: null, pbtInner: 200, pbtOuter: 56,
        pbtRange: IC7610_PBT_RANGE,
      }, new AudioSpectrumRendererState());
      expect(centerXOf(strokes, INNER_PBT_STROKE)).toBeCloseTo(200, 9);
      expect(centerXOf(strokes, OUTER_PBT_STROKE)).toBeCloseTo(200, 9);
    });

    describe('FTX-1 native IF-shift passband placement (MOR-2534)', () => {
      function ftx1Props(filterWidth: number | null, ifShift: number | null) {
        return toAudioSpectrumProps({
          ...FTX1_STATE,
          main: { ...FTX1_STATE.main, filterWidth, ifShift },
        }, FTX1_CAPABILITIES);
      }

      function plainTop(filterWidth: number | null, ifShift: number | null) {
        const props = ftx1Props(filterWidth, ifShift);
        const { ctx, strokes } = mockCtxWithStrokes();
        renderAudioSpectrum(ctx, 400, 160, {
          ...baseState,
          ...props,
          pixels: null,
          bandwidth: 48_000,
        }, new AudioSpectrumRendererState());
        return strokes.find((stroke) => stroke.style === PLAIN_STROKE)
          ?.points.filter(([, y]) => y === TRAP_TOP).map(([x]) => x);
      }

      it('places width 3000 edges around the live +200 Hz IF-shift centre', () => {
        const top = plainTop(3000, 200);
        expect(top?.[0]).toBeCloseTo(130.75625, 9);
        expect(top?.[1]).toBeCloseTo(283.64375, 9);
        expect((top![0] + top![1]) / 2).toBeCloseTo(207.2, 9);
      });

      it('centres the same passband when the live IF shift is zero', () => {
        const top = plainTop(3000, 0);
        expect(top?.[0]).toBeCloseTo(123.55625, 9);
        expect(top?.[1]).toBeCloseTo(276.44375, 9);
        expect((top![0] + top![1]) / 2).toBeCloseTo(200, 9);
      });

      it('draws no passband overlay when the live width is unknown', () => {
        expect(plainTop(null, 200)).toBeUndefined();
      });
    });
  });
});
