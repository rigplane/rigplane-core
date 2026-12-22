import { Buffer } from 'node:buffer';
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import {
  renderSpectrum as rawRenderSpectrum, SpectrumRenderer as RawSpectrumRenderer, defaultSpectrumOptions, spectrumDisplayAmplitude,
  defaultSpectrumColorRoles, resolveSpectrumColorRoles, spectrumColorRolesToOptions,
  type SpectrumColorRoles, type SpectrumOptions,
} from '../spectrum-renderer';
import { ADAPTIVE_LEVELS, trackLevels } from '../noise-floor';
import captures from './fixtures/ic705-levels.json';

import { recordCanvasLayers } from './canvas-layers-fixture';
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });
function renderSpectrum(...args: Parameters<typeof rawRenderSpectrum>) {
  recordCanvasLayers(args[0]); return rawRenderSpectrum(...args);
}
class SpectrumRenderer extends RawSpectrumRenderer {
  override render(...args: Parameters<RawSpectrumRenderer['render']>) {
    recordCanvasLayers(args[0]); super.render(...args);
  }
}

function createMockCtx() {
  const log = {
    fillRect: [] as number[][], fillText: [] as [string, number, number][],
    moveTo: [] as number[][], lineTo: [] as number[][],
    setLineDash: [] as number[][], strokes: 0, fills: 0,
  };
  const noop = () => {};
  const ctx = {
    clearRect: noop, closePath: noop, stroke: () => { log.strokes++; },
    fill: () => { log.fills++; }, beginPath: noop,
    fillRect: (x: number, y: number, w: number, h: number) => log.fillRect.push([x, y, w, h]),
    fillText: (t: string, x: number, y: number) => log.fillText.push([t, x, y]),
    moveTo: (x: number, y: number) => log.moveTo.push([x, y]),
    lineTo: (x: number, y: number) => log.lineTo.push([x, y]),
    setLineDash: (d: number[]) => log.setLineDash.push(d),
    createLinearGradient: () => ({ addColorStop: noop }),
    set fillStyle(_: any) {}, set strokeStyle(_: any) {},
    set lineWidth(_: any) {}, set font(_: any) {}, set textAlign(_: any) {},
  } as unknown as CanvasRenderingContext2D;
  return { ctx, log };
}

const opts = (o: Partial<SpectrumOptions> = {}): SpectrumOptions => ({ ...defaultSpectrumOptions, ...o });
const data50 = () => new Uint8Array(50).fill(30);

describe('renderSpectrum', () => {
  it.each([
    ['empty data', new Uint8Array(0), 800, 400],
    ['zero width', new Uint8Array(100), 0, 400],
    ['zero height', new Uint8Array(100), 800, 0],
  ])('early return for %s', (_, d, w, h) => {
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, d, w, h, opts());
    expect(log.strokes).toBe(0);
  });

  it('draws grid: 6 horizontal + 11 vertical lines', () => {
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, data50(), 800, 400, opts());
    expect(log.strokes).toBeGreaterThanOrEqual(17);
    expect(log.lineTo.filter(([x]) => x === 800).length).toBeGreaterThanOrEqual(6);
    expect(log.lineTo.filter(([, y]) => y === 400).length).toBeGreaterThanOrEqual(11);
  });

  it('renders 11 frequency labels when span/center set', () => {
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, data50(), 800, 400, opts({ spanHz: 1e6, centerHz: 14_500_000 }));
    expect(log.fillText.length).toBe(11);
    expect(log.fillText[0][0]).toBe('14.000');
    expect(log.fillText[10][0]).toBe('15.000');
  });

  it.each([
    ['spanHz=0', { spanHz: 0, centerHz: 14e6 }],
    ['centerHz=0', { spanHz: 1e6, centerHz: 0 }],
  ])('skips labels when %s', (_, o) => {
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, data50(), 800, 400, opts(o));
    expect(log.fillText.length).toBe(0);
  });

  it('suppresses RF labels and carrier overlays without changing the audio trace geometry', () => {
    const { ctx, log } = createMockCtx();
    const reference = createMockCtx();
    const pixels = new Uint8Array([0, 20, 80, 40, 0]);
    renderSpectrum(ctx, pixels, 80, 40, opts({
      spanHz: 12000, centerHz: 6000, showRfOverlays: false,
      tuneHz: 6000, passband: { lowHz: 300, highHz: 2700 },
    }));
    renderSpectrum(reference.ctx, pixels, 80, 40, opts());
    expect(log.fillText).toEqual([]);
    expect(log.fillRect).toEqual(reference.log.fillRect);
    expect(log.lineTo).toEqual(reference.log.lineTo);
    expect(log.strokes).toBe(reference.log.strokes);
  });

  it('clamps label x within [20, width-20]', () => {
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, data50(), 800, 400, opts({ spanHz: 1e6, centerHz: 14_500_000 }));
    for (const [, x] of log.fillText) expect(x).toBeGreaterThanOrEqual(20);
    for (const [, x] of log.fillText) expect(x).toBeLessThanOrEqual(780);
  });

  it('maps amplitude 0→bottom, 80→top', () => {
    const { ctx: c0, log: l0 } = createMockCtx();
    renderSpectrum(c0, new Uint8Array(10).fill(0), 10, 200, opts());
    expect(l0.lineTo.some(([, y]) => y === 200)).toBe(true);
    const { ctx: c80, log: l80 } = createMockCtx();
    renderSpectrum(c80, new Uint8Array(10).fill(80), 10, 200, opts());
    expect(l80.lineTo.some(([, y]) => y === 0)).toBe(true);
  });

  it('refLevel shifts amplitude mapping', () => {
    const d = new Uint8Array(10).fill(40);
    const { ctx: c1, log: l1 } = createMockCtx();
    const { ctx: c2, log: l2 } = createMockCtx();
    renderSpectrum(c1, d, 10, 200, opts({ refLevel: 0 }));
    renderSpectrum(c2, d, 10, 200, opts({ refLevel: 30 }));
    expect(l1.lineTo).not.toEqual(l2.lineTo);
  });

  it('draws passband overlay with dashed edges', () => {
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, data50(), 800, 400, opts({
      spanHz: 1e6, centerHz: 14_074_000, tuneHz: 14_074_000,
      passband: { lowHz: 0, highHz: 3000 }, scopeMode: 0,
    }));
    expect(log.fillRect.length).toBeGreaterThanOrEqual(1);
    expect(log.setLineDash.length).toBe(2); // set dash + reset
  });

  it('requires explicit edges to draw a passband', () => {
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, data50(), 800, 400, opts({
      spanHz: 1e6, centerHz: 14_074_000, passbandHz: 2400, mode: 'USB',
    }));
    expect(log.setLineDash.length).toBe(0);
  });

  it('CTR mode: tune indicator at midpoint', () => {
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, data50(), 800, 400, opts({
      spanHz: 1e6, centerHz: 14_074_000, tuneHz: 14_074_000, scopeMode: 0,
    }));
    expect(log.moveTo.some(([x]) => x === 400)).toBe(true);
  });

  it('FIX mode: tune indicator at frequency position', () => {
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, data50(), 800, 400, opts({
      spanHz: 1e6, centerHz: 14_500_000, tuneHz: 14_250_000, scopeMode: 1,
    }));
    // tunePx = ((14_250_000 - 14_000_000) / 1_000_000) * 800 = 200
    expect(log.moveTo.some(([x]) => x === 200)).toBe(true);
  });

  it('fills bg only when bgColor is not transparent', () => {
    const hasBg = (o: Partial<SpectrumOptions>) => {
      const { ctx, log } = createMockCtx();
      renderSpectrum(ctx, new Uint8Array(10).fill(30), 100, 50, opts(o));
      return log.fillRect.some(([x, y, w, h]) => x === 0 && y === 0 && w === 100 && h === 50);
    };
    expect(hasBg({ bgColor: '#000' })).toBe(true);
    expect(hasBg({})).toBe(false);
  });
});

describe('frequency label thinning (MOR-3011)', () => {
  // 9px monospace advances ~0.6em per glyph; the mock reports the same
  // widths the renderer measures, so the box math matches production.
  const MONO_ADVANCE_PX = 9 * 0.6;
  function createLabelCtx() {
    const { ctx, log } = createMockCtx();
    (ctx as unknown as { measureText: (t: string) => { width: number } }).measureText =
      (t: string) => ({ width: t.length * MONO_ADVANCE_PX });
    return { ctx, log };
  }
  const phoneOpts = (): SpectrumOptions => opts({ spanHz: 100_000, centerHz: 14_210_000 });
  const boxes = (log: { fillText: [string, number, number][] }) =>
    log.fillText.map(([text, x]) => {
      const w = text.length * MONO_ADVANCE_PX;
      return { text, left: x - w / 2, right: x + w / 2 };
    });
  const expectNoOverlap = (bs: ReturnType<typeof boxes>) => {
    for (let a = 0; a < bs.length; a++) {
      for (let b = a + 1; b < bs.length; b++) {
        const clear = bs[a].right <= bs[b].left || bs[b].right <= bs[a].left;
        expect(clear).toBe(true);
      }
    }
  };

  it.each([320, 360, 375, 390, 430])('draws non-overlapping labels at phone width %i', (width) => {
    const { ctx, log } = createLabelCtx();
    renderSpectrum(ctx, data50(), width, 200, phoneOpts());
    const bs = boxes(log);
    // Edge labels stay readable: the first and last grid frequencies are kept.
    expect(bs.length).toBeGreaterThan(2);
    expect(bs[0].text).toBe('14.160');
    expect(bs[bs.length - 1].text).toBe('14.260');
    expectNoOverlap(bs);
  });

  const edgeCases: [number, number][] = [320, 375, 430].flatMap((w) =>
    [25_000, 50_000, 100_000, 200_000, 500_000, 1_000_000].map((s) => [w, s] as [number, number]),
  );
  it.each(edgeCases)('keeps edge labels clear at width %i span %i', (width, spanHz) => {
    const centerHz = 14_295_000;
    const { ctx, log } = createLabelCtx();
    renderSpectrum(ctx, data50(), width, 200, opts({ spanHz, centerHz }));
    const bs = boxes(log);
    expect(bs.length).toBeGreaterThanOrEqual(2);
    expect(bs[0].text).toBe(((centerHz - spanHz / 2) / 1e6).toFixed(3));
    expect(bs[bs.length - 1].text).toBe(((centerHz + spanHz / 2) / 1e6).toFixed(3));
    expectNoOverlap(bs);
  });

  it('keeps all eleven labels exactly as today at desktop width 1440', () => {
    const { ctx, log } = createLabelCtx();
    renderSpectrum(ctx, data50(), 1440, 400, phoneOpts());
    expect(log.fillText.map(([t]) => t)).toEqual([
      '14.160', '14.170', '14.180', '14.190', '14.200', '14.210',
      '14.220', '14.230', '14.240', '14.250', '14.260',
    ]);
    expect(log.fillText.map(([, x]) => x)).toEqual(
      Array.from({ length: 11 }, (_, i) => Math.min(Math.max((i / 10) * 1440, 20), 1420)),
    );
  });
});

describe('SpectrumRenderer', () => {
  let renderer: SpectrumRenderer;
  beforeEach(() => { renderer = new SpectrumRenderer(); });

  it('renders without errors', () => {
    const { ctx } = createMockCtx();
    expect(() => renderer.render(ctx, data50(), 800, 400, opts())).not.toThrow();
  });

  it('averaging: smooths output across frames', () => {
    // Build history with high values
    for (let i = 0; i < 10; i++) {
      const { ctx } = createMockCtx();
      renderer.render(ctx, new Uint8Array(10).fill(60), 10, 100, opts());
    }
    const { ctx: c1, log: l1 } = createMockCtx();
    renderer.render(c1, new Uint8Array(10).fill(10), 10, 100, opts());
    // Fresh renderer with same low input — no history
    const fresh = new SpectrumRenderer();
    const { ctx: c2, log: l2 } = createMockCtx();
    fresh.render(c2, new Uint8Array(10).fill(10), 10, 100, opts());
    expect(l1.lineTo).not.toEqual(l2.lineTo);
  });

  it('setAvgEnabled(false) clears history', () => {
    renderer.setPeakHoldEnabled(false);
    for (let i = 0; i < 5; i++) {
      const { ctx } = createMockCtx();
      renderer.render(ctx, new Uint8Array(10).fill(60), 10, 100, opts());
    }
    renderer.setAvgEnabled(false);
    const { ctx: c1, log: l1 } = createMockCtx();
    renderer.render(c1, new Uint8Array(10).fill(10), 10, 100, opts());

    const fresh = new SpectrumRenderer();
    fresh.setAvgEnabled(false);
    fresh.setPeakHoldEnabled(false);
    const { ctx: c2, log: l2 } = createMockCtx();
    fresh.render(c2, new Uint8Array(10).fill(10), 10, 100, opts());
    expect(l1.lineTo).toEqual(l2.lineTo);
  });

  it('peak hold draws extra fill overlay by default', () => {
    const { ctx, log } = createMockCtx();
    renderer.render(ctx, new Uint8Array(10).fill(50), 10, 100, opts());
    expect(log.fills).toBeGreaterThanOrEqual(2);
  });

  it('setPeakHoldEnabled(false) suppresses peak overlay', () => {
    renderer.setPeakHoldEnabled(false);
    const { ctx, log } = createMockCtx();
    renderer.render(ctx, new Uint8Array(10).fill(50), 10, 100, opts());
    expect(log.fills).toBe(1);
  });

  it('peak hold retains peaks from prior high-amplitude frames', () => {
    vi.spyOn(performance, 'now').mockReturnValue(0);
    const { ctx: c1 } = createMockCtx();
    renderer.render(c1, new Uint8Array(10).fill(70), 10, 100, opts());
    const { ctx: c2, log: l2 } = createMockCtx();
    renderer.render(c2, new Uint8Array(10).fill(10), 10, 100, opts());
    expect(l2.fills).toBeGreaterThanOrEqual(2);
  });
});

describe('SpectrumRenderer AVG and PEAK through render (MOR-5844)', () => {
  const yOf = (sample: number) => 100 * (1 - spectrumDisplayAmplitude(sample, 0));
  const reaches = (log: { lineTo: number[][] }, sample: number) => log.lineTo.some(([, y]) => Math.abs(y - yOf(sample)) < 0.5);
  const paint = (renderer: SpectrumRenderer, level: number, sweep = 1, sentAtMs = (sweep - 1) * 100) => {
    const { ctx, log } = createMockCtx();
    renderer.render(ctx, new Uint8Array(10).fill(level), 10, 100, opts(), sweep, sentAtMs);
    return log;
  };
  const stepLevel = (elapsedMs: number) => 60 - 50 * Math.exp(-elapsedMs / 400);

  it('uses fast attack and half-distance decay for the centre audio trace', () => {
    const renderer = new SpectrumRenderer();
    renderer.setPeakHoldEnabled(false);
    const audioPaint = (level: number, sweep: number) => {
      const { ctx, log } = createMockCtx();
      renderer.render(ctx, new Uint8Array(10).fill(level), 10, 100,
        { ...opts(), audioTrace: true }, sweep, sweep * 33);
      return log;
    };
    audioPaint(0, 1);
    expect(reaches(audioPaint(80, 2), 80)).toBe(true);
    expect(reaches(audioPaint(0, 3), 40)).toBe(true);
    expect(reaches(audioPaint(0, 4), 20)).toBe(true);
  });

  it('follows the same step at 10 and 30 fps and reaches 63% at 400 ms', () => {
    const trajectory = (fps: number) => {
      const renderer = new SpectrumRenderer();
      renderer.setPeakHoldEnabled(false);
      paint(renderer, 10, 1, 0);
      const path: number[] = [];
      for (let i = 1; i <= fps; i++) {
        const log = paint(renderer, 60, i + 1, i * 1000 / fps);
        if (i % (fps / 10) === 0) path.push(log.lineTo.at(-1)![1]);
      }
      return path;
    };
    const slow = trajectory(10);
    trajectory(30).forEach((y, i) => {
      expect(y).toBeCloseTo(slow[i], 4);
      expect(y).toBeCloseTo(yOf(stepLevel((i + 1) * 100)), 4);
    });
    const levelAtTau = 80 * (1 - slow[3] / 100) ** 2;
    expect((levelAtTau - 10) / 50).toBeCloseTo(1 - 1 / Math.E, 6);
  });

  it('a repaint of the same sweep shows the stored average and does not feed it again', () => {
    const renderer = new SpectrumRenderer();
    renderer.setPeakHoldEnabled(false);
    paint(renderer, 10, 1);
    paint(renderer, 60, 2);
    const repaint = paint(renderer, 60, 2, 180);
    expect(reaches(repaint, stepLevel(100))).toBe(true);
    expect(reaches(repaint, 60)).toBe(false);
    const next = paint(renderer, 60, 3);
    expect(reaches(next, stepLevel(200))).toBe(true);
  });

  it('turning AVG off shows the raw sweep at once, even for the same sweep', () => {
    const renderer = new SpectrumRenderer();
    renderer.setPeakHoldEnabled(false);
    paint(renderer, 10, 1);
    paint(renderer, 60, 2);
    renderer.setAvgEnabled(false);
    expect(reaches(paint(renderer, 60, 2), 60)).toBe(true);
  });

  it('toggling PEAK does not change the averaged trace', () => {
    const renderer = new SpectrumRenderer();
    paint(renderer, 10, 1);
    paint(renderer, 60, 2);
    renderer.setPeakHoldEnabled(false);
    const off = paint(renderer, 60, 2);
    expect(reaches(off, stepLevel(100))).toBe(true);
    expect(reaches(off, 60)).toBe(false);
    renderer.setPeakHoldEnabled(true);
    expect(reaches(paint(renderer, 60, 2), stepLevel(100))).toBe(true);
  });

  it('toggling AVG does not refresh the held peak', () => {
    let now = 0;
    vi.spyOn(performance, 'now').mockImplementation(() => now);
    const renderer = new SpectrumRenderer();
    renderer.setAvgEnabled(true);
    now = 0; paint(renderer, 60, 1);
    now = 100; renderer.setAvgEnabled(false);
    expect(reaches(paint(renderer, 60, 1), 60)).toBe(true);
    now = 200;
    expect(reaches(paint(renderer, 10, 2), 60)).toBe(false);
  });

  it('a repaint of the same sweep lets an expired held peak go', () => {
    let now = 0;
    vi.spyOn(performance, 'now').mockImplementation(() => now);
    const renderer = new SpectrumRenderer();
    renderer.setAvgEnabled(false);
    now = 0; paint(renderer, 60, 1);
    now = 40; paint(renderer, 10, 2);
    now = 100;
    expect(reaches(paint(renderer, 10, 2), 60)).toBe(true);
    now = 200;
    expect(reaches(paint(renderer, 10, 2), 60)).toBe(false);
  });

  it('forget() (a 3D round trip) shows the raw sweep again', () => {
    const renderer = new SpectrumRenderer();
    renderer.setPeakHoldEnabled(false);
    paint(renderer, 10, 1);
    paint(renderer, 60, 2);
    renderer.forget();
    expect(reaches(paint(renderer, 60, 2), 60)).toBe(true);
  });

  it('PEAK keeps the held level for 150 ms after the last time it was observed', () => {
    let now = 0;
    vi.spyOn(performance, 'now').mockImplementation(() => now);
    const renderer = new SpectrumRenderer();
    renderer.setAvgEnabled(false);
    const peakAt = (t: number, level: number, sweep: number) => { now = t; return reaches(paint(renderer, level, sweep), 60); };
    expect(peakAt(0, 60, 1)).toBe(true);
    expect(peakAt(140, 60, 2)).toBe(true);
    // 11 ms after the sweep that still read 60, the held line is still there.
    expect(peakAt(151, 10, 3)).toBe(true);
    // 151 ms after the last sweep that read 60 it is gone.
    expect(peakAt(292, 10, 4)).toBe(false);
  });
});

describe('spectrumDisplayAmplitude', () => {
  it('preserves the established zero, mid-scale, and clamp transfer', () => {
    expect(spectrumDisplayAmplitude(0, 0)).toBe(0);
    expect(spectrumDisplayAmplitude(40, 0)).toBeCloseTo(Math.sqrt(0.5), 8);
    expect(spectrumDisplayAmplitude(80, 0)).toBe(1);
    expect(spectrumDisplayAmplitude(255, 0)).toBe(1);
  });

  it('keeps the existing reference adjustment in the shared transfer', () => {
    expect(spectrumDisplayAmplitude(40, 30)).toBeCloseTo(Math.sqrt(0.75), 8);
    expect(spectrumDisplayAmplitude(40, -30)).toBe(0.5);
  });
});

function traceY(log: ReturnType<typeof createMockCtx>['log'], width: number): number[] {
  return [log.moveTo.at(-1)![1], ...log.lineTo.slice(1 - width).map(([, y]) => y)];
}

describe('adaptive 2D spectrum range', () => {
  it('places the noise near the bottom and white at the top without widening a three-bin carrier', () => {
    const renderer = new SpectrumRenderer();
    renderer.setPeakHoldEnabled(false);
    const noise = new Uint8Array(50).fill(40);
    const carrier = noise.slice().fill(140, 23, 26);
    const options = opts({ adaptiveLevels: true, sampleAmplitudeMax: 160 });
    renderer.render(createMockCtx().ctx, noise, 50, 100, options, 1, 0);
    const { ctx, log } = createMockCtx();
    renderer.render(ctx, carrier, 50, 100, options, 2, 100);
    const averaged = traceY(log, 50);
    expect(averaged[0]).toBeGreaterThanOrEqual(100 * (1 - ADAPTIVE_LEVELS.traceFloorHeight) - 1);
    expect(averaged[0]).toBeLessThan(100);
    expect(averaged[24]).toBeLessThan(70);
    expect(averaged.flatMap((y, i) => y < averaged[0] ? [i] : [])).toEqual([23, 24, 25]);

    const raw = createMockCtx();
    const fresh = new SpectrumRenderer();
    fresh.setPeakHoldEnabled(false);
    fresh.render(raw.ctx, carrier, 50, 100, options, 2, 100);
    expect(traceY(raw.log, 50)[24]).toBe(0);
  });

  it('restarts the average from the current sweep when the adaptive range snaps down', () => {
    const renderer = new SpectrumRenderer();
    renderer.setPeakHoldEnabled(false);
    const before = new Uint8Array(50).fill(60).fill(75, 23, 26);
    const after = new Uint8Array(50).fill(10).fill(40, 23, 26);
    const options = opts({ adaptiveLevels: true });
    renderer.render(createMockCtx().ctx, before, 50, 100, options, 1, 0);
    const { ctx, log } = createMockCtx();
    renderer.render(ctx, after, 50, 100, options, 2, 100);
    const y = traceY(log, 50);
    // The background is near the bottom at once, not blended with the old level, and the carrier stays above it.
    expect(y[0]).toBeGreaterThanOrEqual(100 * (1 - ADAPTIVE_LEVELS.traceFloorHeight) - 1);
    expect(y[24]).toBeLessThan(y[0] - 20);
  });

  it('clamps samples above the declared scale before they enter the average', () => {
    const quiet = new Uint8Array(50).fill(20);
    const options = opts({ adaptiveLevels: true, sampleAmplitudeMax: 80 });
    const after = (carrier: number) => {
      const renderer = new SpectrumRenderer();
      renderer.setPeakHoldEnabled(false);
      // Five carrier bins keep the 99th percentile on the carrier, so white sits at full scale.
      renderer.render(createMockCtx().ctx, new Uint8Array(50).fill(20).fill(carrier, 22, 27), 50, 100, options, 1, 0);
      const { ctx, log } = createMockCtx();
      renderer.render(ctx, quiet, 50, 100, options, 2, 100);
      return traceY(log, 50);
    };
    // A byte of 160 on a scale of 80 reads as full scale: an unclamped 160 would still average to about 129 after 100 ms.
    expect(after(160)).toEqual(after(80));
    // The decaying carrier is still on its way down, not pinned at the top.
    expect(after(160)[24]).toBeGreaterThan(5);
  });

  it('keeps the bytes above the declared scale in the fixed transfer', () => {
    const renderer = new SpectrumRenderer();
    renderer.setPeakHoldEnabled(false);
    renderer.setAvgEnabled(false);
    const loud = new Uint8Array(50).fill(20).fill(100, 24, 25);
    const { ctx, log } = createMockCtx();
    renderer.render(ctx, loud, 50, 100, opts({ adaptiveLevels: false, sampleAmplitudeMax: 80, refLevel: -30 }), 1, 0);
    // The reference shift is applied to the byte as sent, as before the adaptive range existed.
    expect(traceY(log, 50)[24]).toBeCloseTo(100 * (1 - spectrumDisplayAmplitude(100, -30)), 5);
  });

  it('restarts the held peak from the current sweep when the adaptive range snaps down', () => {
    let now = 0;
    vi.spyOn(performance, 'now').mockImplementation(() => now);
    const renderer = new SpectrumRenderer();
    const options = opts({ adaptiveLevels: true });
    const sweep = (background: number, carrier: number) => new Uint8Array(50).fill(background).fill(carrier, 23, 26);
    renderer.render(createMockCtx().ctx, sweep(60, 75), 50, 100, options, 1, 0);
    now = 100;
    const snapped = createMockCtx();
    renderer.render(snapped.ctx, sweep(10, 40), 50, 100, options, 2, 100);
    // Held peaks from before the snap would sit above the new white point everywhere; the overlay now follows the new sweep.
    const overlay = snapped.log.lineTo.slice(-50).map(([, y]) => y);
    expect(Math.max(...overlay)).toBeGreaterThanOrEqual(100 * (1 - ADAPTIVE_LEVELS.traceFloorHeight) - 1);
    // An ordinary sweep that is not a snap keeps the held peak for the hold time.
    now = 130;
    const ordinary = createMockCtx();
    renderer.render(ordinary.ctx, sweep(10, 10), 50, 100, options, 3, 130);
    const held = ordinary.log.lineTo.slice(-50).map(([, y]) => y);
    expect(Math.min(...held)).toBeLessThan(100 * (1 - ADAPTIVE_LEVELS.traceFloorHeight) - 20);
  });

  it('returns exactly to the fixed transfer with AUTO off and keeps AVG off raw', () => {
    const renderer = new SpectrumRenderer();
    renderer.setAvgEnabled(false);
    renderer.setPeakHoldEnabled(false);
    const options = opts({ adaptiveLevels: true, refLevel: 3, sampleAmplitudeMax: 160 });
    const raw = Uint8Array.of(0, 41, 90, 160);
    renderer.render(createMockCtx().ctx, raw, 4, 100, options, 1, 0);
    const actual = createMockCtx();
    renderer.render(actual.ctx, raw, 4, 100, { ...options, adaptiveLevels: false }, 1, 0);
    const fixed = createMockCtx();
    renderSpectrum(fixed.ctx, raw, 4, 100, opts({ refLevel: 3, sampleAmplitudeMax: 160 }));
    expect(actual.log).toEqual(fixed.log);
  });

  it('uses the same range and REF nudge for the trace and peak overlay', () => {
    const raw = new Uint8Array(50).fill(20).fill(70, 22, 27);
    const { ctx, log } = createMockCtx();
    new SpectrumRenderer().render(ctx, raw, 50, 100, opts({ adaptiveLevels: true, refLevel: 3 }), 1, 0);
    // Black = 20, white = 70, REF +3 dB = 2 steps. The trace and peak overlay both reach this level.
    const floor = ADAPTIVE_LEVELS.traceFloorHeight;
    const noiseY = 100 * (1 - (floor + 2 / 50 * (1 - floor)));
    const atNoiseY = ([x, y]: number[]) => x === 1 && Math.abs(y - noiseY) < 1e-5;
    expect(log.lineTo.slice(0, -raw.length).some(atNoiseY)).toBe(true);
    expect(log.lineTo.slice(-raw.length).some(atNoiseY)).toBe(true);
  });
});

function median(values: number[]): number {
  values.sort((a, b) => a - b);
  const mid = (values.length - 1) / 2;
  return (values[Math.floor(mid)] + values[Math.ceil(mid)]) / 2;
}

it.each(captures.captures)('reduces displayed noise jitter on $name at REF $refDb', ({ name, refDb, frames }) => {
  const sampleAmplitudeMax = captures.levelMax;
  const sweeps = frames.map(({ pixels }) => Buffer.from(pixels, 'base64'));
  const width = sweeps[0].length;
  const estimates = sweeps.map(raw => trackLevels(null, raw, 0, { amplitudeMax: sampleAmplitudeMax }));
  const noiseLimit = median(estimates.map(levels => levels.floor)) + median(estimates.map(levels => levels.spread));
  const noiseColumns = Array.from({ length: width }, (_, i) => i).filter(i =>
    median(sweeps.map(raw => raw[i] * 80 / sampleAmplitudeMax)) <= noiseLimit);
  expect(noiseColumns.length).toBeGreaterThan(0);

  const legacy = createMockCtx(), adaptive = createMockCtx();
  const renderer = new SpectrumRenderer();
  renderer.setPeakHoldEnabled(false);
  let previousRaw: Uint8Array | undefined;
  let previousBefore: number[] = [], previousAfter: number[] = [];
  let before = 0, after = 0;
  for (const [i, raw] of sweeps.entries()) {
    const steps = Uint8Array.from(raw, value => Math.round(value * 80 / sampleAmplitudeMax));
    const oldAverage = steps.map((value, bin) => previousRaw ? Math.round((4 * value + previousRaw[bin]) / 5) : value);
    renderSpectrum(legacy.ctx, oldAverage, width, 100, opts());
    renderer.render(adaptive.ctx, raw, width, 100, opts({ adaptiveLevels: true, sampleAmplitudeMax }), i, Math.round(frames[i].t * 1000));
    const beforeY = traceY(legacy.log, width), afterY = traceY(adaptive.log, width);
    if (i > 0) {
      for (const bin of noiseColumns) {
        before += Math.abs(beforeY[bin] - previousBefore[bin]);
        after += Math.abs(afterY[bin] - previousAfter[bin]);
      }
    }
    previousRaw = steps;
    previousBefore = beforeY;
    previousAfter = afterY;
    legacy.log.lineTo.length = legacy.log.moveTo.length = 0;
    adaptive.log.lineTo.length = adaptive.log.moveTo.length = 0;
  }
  const observations = (sweeps.length - 1) * noiseColumns.length;
  const beforeMean = before / observations, afterMean = after / observations;
  console.log(JSON.stringify({ name, refDb, noiseColumns: noiseColumns.length,
    beforeMean, afterMean, ratio: afterMean / beforeMean, units: '% of plot height per sweep' }));
  expect(beforeMean).toBeGreaterThan(0);
  expect(afterMean).toBeLessThanOrEqual(0.6 * beforeMean);
});

// ── Colour roles ────────────────────────────────────────────────────────────
//
// PREVIOUS_LITERALS is transcribed from
// `git show 8ff079b1c:frontend/src/lib/renderers/spectrum-renderer.ts`
// (lines 28-31, 140, 180, 184, 198) — the strings this module painted with
// before colour roles existed. It is deliberately a duplicate of the
// production defaults so that changing a default without changing this
// record turns the first test below red.
const PREVIOUS_LITERALS = {
  line: 'rgba(210,220,230,0.85)',
  fillTop: 'rgba(30,58,138,0.30)',
  fillBottom: 'rgba(30,58,138,0.02)',
  grid: 'rgba(255,255,255,0.15)',
  text: 'rgba(180,200,220,0.6)',
  tuneLine: 'rgba(239,68,68,0.75)',
  passbandFill: 'rgba(59,130,246,0.15)',
  passbandEdge: 'rgba(59,130,246,0.4)',
} as const;

/** Records every paint-affecting assignment in the order the renderer makes it. */
function createPaintCtx() {
  const paint = {
    fillStyle: [] as string[],
    strokeStyle: [] as string[],
    gradientStops: [] as [number, string][],
  };
  const noop = () => {};
  const gradient = { addColorStop: (o: number, c: string) => paint.gradientStops.push([o, c]) };
  const ctx = {
    clearRect: noop, closePath: noop, stroke: noop, fill: noop, beginPath: noop,
    fillRect: noop, fillText: noop, moveTo: noop, lineTo: noop, setLineDash: noop,
    createLinearGradient: () => gradient,
    set fillStyle(v: unknown) { if (typeof v === 'string') paint.fillStyle.push(v); },
    set strokeStyle(v: unknown) { if (typeof v === 'string') paint.strokeStyle.push(v); },
    set lineWidth(_: unknown) {}, set font(_: unknown) {}, set textAlign(_: unknown) {},
  } as unknown as CanvasRenderingContext2D;
  return { ctx, paint };
}

const overlayOpts = (o: Partial<SpectrumOptions> = {}): SpectrumOptions => opts({
  spanHz: 1e6, centerHz: 14_500_000, tuneHz: 14_500_000,
  passband: { lowHz: 300, highHz: 2700 }, ...o,
});

// ── Panorama viewport shift (MOR-2464) ───────────────────────────────────────
//
// Viewport center arrives as `centerHz` (labels, hit tests); the
// sample-to-viewport offset as `panoramaShiftHz`. Uncovered edges stay blank.
describe('panorama viewport shift (MOR-2464)', () => {
  const WIDTH = 100;
  const HEIGHT = 250;
  const baseOpts = (o: Partial<SpectrumOptions> = {}): SpectrumOptions => opts({
    spanHz: 100, centerHz: 50, scopeMode: 0, ...o,
  });
  const peakData = (peakIndex: number, peakValue = 80): Uint8Array => {
    const data = new Uint8Array(100).fill(10);
    data[peakIndex] = peakValue;
    return data;
  };
  // Trace/fill sample points only (vertical grid ends at y === HEIGHT,
  // horizontal grid at x === WIDTH).
  const tracePoints = (log: { lineTo: number[][] }) =>
    log.lineTo.filter(([x, y]) => x !== WIDTH && y < HEIGHT);
  const yAt = (log: { lineTo: number[][] }, x: number) =>
    log.lineTo.filter(([px]) => px === x).map(([, y]) => y);

  it('shifts trace samples left by the viewport shift and blanks the uncovered right edge', () => {
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, peakData(50), WIDTH, HEIGHT, baseOpts({ panoramaShiftHz: 10 }));
    expect(tracePoints(log).some(([x, y]) => x === 40 && y === 0)).toBe(true);
    expect(Math.max(...tracePoints(log).map(([x]) => x))).toBe(89);
    expect(tracePoints(log).some(([x]) => x === 90)).toBe(false);
  });

  it('shifts trace samples right for a negative shift and blanks the uncovered left edge', () => {
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, peakData(50), WIDTH, HEIGHT, baseOpts({ panoramaShiftHz: -10 }));
    expect(tracePoints(log).some(([x, y]) => x === 60 && y === 0)).toBe(true);
    expect(log.moveTo.some(([x, y]) => x === 10 && y < HEIGHT)).toBe(true);
    expect(Math.min(...tracePoints(log).map(([x]) => x))).toBeGreaterThanOrEqual(10);
    expect(tracePoints(log).some(([x]) => x === 9)).toBe(false);
  });

  it('interpolates adjacent samples for sub-pixel shifts', () => {
    const data = peakData(50, 30);
    data[51] = 80;
    const shifted = createMockCtx();
    renderSpectrum(shifted.ctx, data, WIDTH, HEIGHT, baseOpts({ panoramaShiftHz: 0.5 }));
    const expectedY = HEIGHT * (1 - Math.sqrt(55 / 80));
    expect(tracePoints(shifted.log).some(([x, y]) => x === 50 && Math.abs(y - expectedY) < 0.01))
      .toBe(true);
    const unshifted = createMockCtx();
    renderSpectrum(unshifted.ctx, data, WIDTH, HEIGHT, baseOpts());
    const unshiftedY = HEIGHT * (1 - Math.sqrt(30 / 80));
    expect(tracePoints(unshifted.log)
      .some(([x, y]) => x === 50 && Math.abs(y - unshiftedY) < 0.01)).toBe(true);
    expect(Math.abs(expectedY - unshiftedY)).toBeGreaterThan(1);
  });

  it('keeps the CTR carrier marker at width/2 while the panorama is shifted', () => {
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, peakData(50), WIDTH, HEIGHT, baseOpts({
      tuneHz: 55, panoramaShiftHz: 10,
    }));
    // WIDTH/2 is also a grid position: grid one moveTo, marker the second.
    expect(log.moveTo.filter(([x]) => x === WIDTH / 2)).toHaveLength(2);
  });

  it('renders the resting profile with bin-centre interpolation (MOR-4383)', () => {
    // width 40 over 20 samples: every column samples the bin-space position
    // of its centre, (x + 0.5) * n / W - 0.5, and linearly interpolates the
    // adjacent bins. The impulse at bin 10 becomes a symmetric tent (columns
    // 19-22 sample 20/60/60/20) instead of two hard columns.
    const data = new Uint8Array(20).fill(0);
    data[10] = 80;
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, data, 40, 200, opts({ spanHz: 40, centerHz: 20, scopeMode: 0 }));
    const tent = (amplitude: number) => 200 * (1 - Math.sqrt(amplitude / 80));
    expect(yAt(log, 18)).toContain(200);
    expect(yAt(log, 19).some((y) => Math.abs(y - tent(20)) < 1e-6)).toBe(true);
    expect(yAt(log, 20).some((y) => Math.abs(y - tent(60)) < 1e-6)).toBe(true);
    expect(yAt(log, 21).some((y) => Math.abs(y - tent(60)) < 1e-6)).toBe(true);
    expect(yAt(log, 22).some((y) => Math.abs(y - tent(20)) < 1e-6)).toBe(true);
    expect(yAt(log, 23)).toContain(200);
    // Full-run fill closes at the pre-MOR-2464 right-bottom corner.
    expect(log.lineTo).toContainEqual([40, 200]);
  });

  it('interpolates adjacent bins in bin space for stretched views (MOR-4383)', () => {
    // width 100 over 50 samples, resting: pos = (x + 0.5) * 50 / 100 - 0.5
    // = x/2 - 0.25, so the fractional part alternates 0.25/0.75 and the
    // impulse at bin 25 ramps 20/60/60/20 around its centre x = 50.5.
    const data = new Uint8Array(50).fill(0);
    data[25] = 80;
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, data, 100, 200, opts({ spanHz: 100, centerHz: 50, scopeMode: 0 }));
    const amp = (y: number) => 80 * (1 - y / 200) ** 2;
    for (const [x, expected] of [[49, 20], [50, 60], [51, 60], [52, 20]] as const) {
      expect(yAt(log, x).some((y) => Math.abs(amp(y) - expected) < 1e-6)).toBe(true);
    }
  });

  it('keeps the FIX carrier marker proportional and unaffected by shift semantics', () => {
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, peakData(50), WIDTH, HEIGHT, baseOpts({
      tuneHz: 25, scopeMode: 1, panoramaShiftHz: 0,
    }));
    expect(log.moveTo.some(([x]) => x === 25)).toBe(true);
    expect(log.moveTo.filter(([x]) => x === WIDTH / 2)).toHaveLength(1);
  });

  it('labels frequencies through the shifted viewport center', () => {
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, peakData(50), WIDTH, HEIGHT, baseOpts({
      spanHz: 100_000, centerHz: 14_501_000,
    }));
    expect(log.fillText[0][0]).toBe('14.451');
    expect(log.fillText[10][0]).toBe('14.551');
  });

  it('shifts the peak-hold line with the same viewport', () => {
    vi.spyOn(performance, 'now').mockReturnValue(0);
    const renderer = new SpectrumRenderer();
    renderer.setPeakHoldEnabled(true);
    const first = createMockCtx();
    renderer.render(first.ctx, peakData(50), WIDTH, HEIGHT, baseOpts());
    const second = createMockCtx();
    renderer.render(second.ctx, new Uint8Array(100).fill(10), WIDTH, HEIGHT,
      baseOpts({ panoramaShiftHz: 10 }));
    expect(tracePoints(second.log).some(([x, y]) => x === 40 && y === 0)).toBe(true);
  });
});

// ── One bin-centre rule for trace, zoom and peak hold (MOR-4496) ─────────────
//
// A single-bin carrier must be drawn at the same x by the trace (amplitude
// centroid of its interpolated tent) and by the held peak, and that x is the
// bin centre (i + 0.5) / n pushed through zoom, shift and sample window.
describe('bin-centre rule shared by trace and peak hold (MOR-4496)', () => {
  const H = 100;
  const carrierCase = (
    name: string, n: number, width: number, bin: number, expectedX: number,
    o: Partial<SpectrumOptions> = {},
  ) => it(name, () => {
    vi.spyOn(performance, 'now').mockReturnValue(0);
    const carrier = new Uint8Array(n); carrier[bin] = 80;
    const base = opts({ spanHz: 100, centerHz: 50, scopeMode: 0, showRfOverlays: false, ...o });
    // Trace measured on its own, with peak hold off.
    const first = createMockCtx();
    const traceOnly = new SpectrumRenderer();
    traceOnly.setPeakHoldEnabled(false);
    traceOnly.render(first.ctx, carrier, width, H, base);
    // Trace x = amplitude-weighted centre of the carrier's tent (column x is drawn at x).
    const columns = new Map<number, number>();
    for (const [x, y] of first.log.lineTo) if (x !== width && y < H) columns.set(x, 80 * (1 - y / H) ** 2);
    let weight = 0, moment = 0;
    for (const [x, a] of columns) { weight += a; moment += a * x; }
    const traceX = moment / weight;
    expect(weight).toBeGreaterThan(0);
    const renderer = new SpectrumRenderer();
    renderer.setPeakHoldEnabled(true);
    renderer.render(createMockCtx().ctx, carrier, width, H, base, 1, 0);
    // Second frame is silent, 5 s later (the time-based average has forgotten the carrier): the held carrier peak is the only point at full height.
    const second = createMockCtx();
    renderer.render(second.ctx, new Uint8Array(n), width, H, base, 2, 5000);
    const peaks = second.log.lineTo.filter(([x, y]) => x !== width && y === 0);
    expect(peaks).toHaveLength(1);
    expect(traceX).toBeCloseTo(expectedX, 6);
    expect(peaks[0][0]).toBeCloseTo(expectedX, 6);
  });

  carrierCase('resting view, bins == columns', 100, 100, 40, 40);
  carrierCase('stretched 475 bins over 1900 columns (bin 137 centres at 549.5)', 475, 1900, 137, 549.5,
    { spanHz: 1900, centerHz: 950 });
  carrierCase('zoomed in 2x', 100, 100, 60, 70.5, { sampleSpanHz: 200 });
  carrierCase('zoomed in 2x over a stretched plane', 50, 100, 25, 51.5, { sampleSpanHz: 200 });
  carrierCase('panorama shift', 100, 100, 40, 30, { panoramaShiftHz: 10 });
  // Carrier in bin 0 of a plane narrower than the view: its centre (24.75) is
  // inside the plane although floor(24.75) is an uncovered column; the held
  // peak must survive (the truncated trace has no symmetric tent to measure).
  it('keeps a held carrier at the left plane boundary', () => {
    vi.spyOn(performance, 'now').mockReturnValue(0);
    const carrier = new Uint8Array(100); carrier[0] = 80;
    const base = opts({ spanHz: 200, centerHz: 100, sampleSpanHz: 100, scopeMode: 0, showRfOverlays: false });
    const renderer = new SpectrumRenderer();
    renderer.setPeakHoldEnabled(true);
    renderer.render(createMockCtx().ctx, carrier, 100, H, base);
    const second = createMockCtx();
    renderer.render(second.ctx, new Uint8Array(100), 100, H, base);
    const peaks = second.log.lineTo.filter(([x, y]) => x !== 100 && y === 0);
    expect(peaks).toHaveLength(1);
    expect(peaks[0][0]).toBeCloseTo(24.75, 6);
  });
  carrierCase('reversed sample window', 100, 100, 40, 59, { sampleWindow: { start: 1, end: 0 } });
});

// ── Source-geometry reset (MOR-2464) ─────────────────────────────────────────
//
// Averaging history and peak hold reset when the SOURCE window changes
// (geometryKey) and survive viewport animation.
describe('SpectrumRenderer source-geometry reset (MOR-2464)', () => {
  it('keeps averaging across viewport-only changes, resets on geometry change', () => {
    const renderer = new SpectrumRenderer();
    for (let i = 0; i < 5; i++) {
      renderer.render(createMockCtx().ctx, new Uint8Array(10).fill(60), 10, 100, opts({ geometryKey: 'window-a' }));
    }
    const animated = createMockCtx();
    renderer.render(animated.ctx, new Uint8Array(10).fill(10), 10, 100,
      opts({ geometryKey: 'window-a', centerHz: 14_051_000, panoramaShiftHz: 1_000 }));
    const freshA = createMockCtx();
    new SpectrumRenderer().render(freshA.ctx, new Uint8Array(10).fill(10), 10, 100, opts({ geometryKey: 'window-a' }));
    expect(animated.log.lineTo).not.toEqual(freshA.log.lineTo);
    const moved = createMockCtx();
    renderer.render(moved.ctx, new Uint8Array(10).fill(10), 10, 100, opts({ geometryKey: 'window-b' }));
    const freshB = createMockCtx();
    new SpectrumRenderer().render(freshB.ctx, new Uint8Array(10).fill(10), 10, 100, opts({ geometryKey: 'window-b' }));
    expect(moved.log.lineTo).toEqual(freshB.log.lineTo);
  });

  it('keeps peak hold across viewport-only changes, drops it on geometry change', () => {
    vi.spyOn(performance, 'now').mockReturnValue(0);
    const peakY = 100 * (1 - Math.sqrt(70 / 80));
    const renderer = new SpectrumRenderer();
    renderer.render(createMockCtx().ctx, new Uint8Array(10).fill(70), 10, 100, opts({ geometryKey: 'window-a' }));
    const animated = createMockCtx();
    renderer.render(animated.ctx, new Uint8Array(10).fill(10), 10, 100,
      opts({ geometryKey: 'window-a', panoramaShiftHz: 500 }));
    expect(animated.log.lineTo.some(([, y]) => Math.abs(y - peakY) < 0.5)).toBe(true);
    const moved = createMockCtx();
    renderer.render(moved.ctx, new Uint8Array(10).fill(10), 10, 100, opts({ geometryKey: 'window-b' }));
    expect(moved.log.lineTo.some(([, y]) => Math.abs(y - peakY) < 0.5)).toBe(false);
  });
});

describe('spectrum colour roles', () => {
  it('resolves to the literals this renderer painted with before roles existed', () => {
    expect(resolveSpectrumColorRoles()).toEqual({
      trace: PREVIOUS_LITERALS.line,
      traceFill: { top: PREVIOUS_LITERALS.fillTop, bottom: PREVIOUS_LITERALS.fillBottom },
      grid: PREVIOUS_LITERALS.grid,
      axisText: PREVIOUS_LITERALS.text,
      tuneLine: PREVIOUS_LITERALS.tuneLine,
      passbandFill: PREVIOUS_LITERALS.passbandFill,
      passbandEdge: PREVIOUS_LITERALS.passbandEdge,
    });
    expect(resolveSpectrumColorRoles()).toEqual(defaultSpectrumColorRoles);
  });

  it('resolves an undefined-valued override to the default, nested fill included', () => {
    // `Partial<SpectrumColorRoles>` admits an explicit `undefined` for every
    // top-level role; the nested cast stands for a host record that carries
    // one under `traceFill` too.
    const overrides: Partial<SpectrumColorRoles> = {
      tuneLine: undefined,
      traceFill: { top: undefined, bottom: undefined } as unknown as SpectrumColorRoles['traceFill'],
    };
    expect(resolveSpectrumColorRoles(overrides)).toEqual(defaultSpectrumColorRoles);
    expect(spectrumColorRolesToOptions(resolveSpectrumColorRoles(overrides))).toMatchObject({
      tuneLineColor: PREVIOUS_LITERALS.tuneLine,
      fillColor: PREVIOUS_LITERALS.fillTop,
      fillColorBottom: PREVIOUS_LITERALS.fillBottom,
    });
  });

  it('carries the resolved roles into the option fields of the same names', () => {
    const roles = resolveSpectrumColorRoles({ trace: '#111111', traceFill: { top: '#222222', bottom: '#333333' } });
    expect(spectrumColorRolesToOptions(roles)).toEqual({
      lineColor: '#111111',
      fillColor: '#222222',
      fillColorBottom: '#333333',
      gridColor: PREVIOUS_LITERALS.grid,
      textColor: PREVIOUS_LITERALS.text,
      tuneLineColor: PREVIOUS_LITERALS.tuneLine,
      passbandFillColor: PREVIOUS_LITERALS.passbandFill,
      passbandEdgeColor: PREVIOUS_LITERALS.passbandEdge,
    });
  });

  it('keeps the default option colours equal to the previous literals', () => {
    expect(defaultSpectrumOptions).toMatchObject({
      lineColor: PREVIOUS_LITERALS.line,
      fillColor: PREVIOUS_LITERALS.fillTop,
      fillColorBottom: PREVIOUS_LITERALS.fillBottom,
      gridColor: PREVIOUS_LITERALS.grid,
      textColor: PREVIOUS_LITERALS.text,
      tuneLineColor: PREVIOUS_LITERALS.tuneLine,
      passbandFillColor: PREVIOUS_LITERALS.passbandFill,
      passbandEdgeColor: PREVIOUS_LITERALS.passbandEdge,
    });
  });

  it('paints the default overlay pass with the previous tune-line and passband literals', () => {
    const { ctx, paint } = createPaintCtx();
    renderSpectrum(ctx, data50(), 800, 400, overlayOpts());
    expect(paint.gradientStops).toEqual([[0, PREVIOUS_LITERALS.fillTop], [1, PREVIOUS_LITERALS.fillBottom]]);
    expect(paint.fillStyle).toEqual([PREVIOUS_LITERALS.text, PREVIOUS_LITERALS.passbandFill]);
    expect(paint.strokeStyle).toEqual([
      PREVIOUS_LITERALS.grid,
      PREVIOUS_LITERALS.passbandEdge,
      PREVIOUS_LITERALS.tuneLine,
      PREVIOUS_LITERALS.line,
    ]);
  });

  it('paints the overlay pass with the supplied colours instead of the previous literals', () => {
    const { ctx, paint } = createPaintCtx();
    renderSpectrum(ctx, data50(), 800, 400, overlayOpts({
      ...spectrumColorRolesToOptions(resolveSpectrumColorRoles({
        trace: '#010101', traceFill: { top: '#020202', bottom: '#030303' }, grid: '#040404',
        axisText: '#050505', tuneLine: '#060606', passbandFill: '#070707', passbandEdge: '#080808',
      })),
    }));
    expect(paint.gradientStops).toEqual([[0, '#020202'], [1, '#030303']]);
    expect(paint.fillStyle).toEqual(['#050505', '#070707']);
    expect(paint.strokeStyle).toEqual(['#040404', '#080808', '#060606', '#010101']);
    for (const literal of Object.values(PREVIOUS_LITERALS)) {
      expect([...paint.fillStyle, ...paint.strokeStyle]).not.toContain(literal);
    }
  });

  it('rebuilds the cached gradient when only the bottom stop changes', () => {
    const cache = { current: null } as Parameters<typeof renderSpectrum>[5];
    const first = createPaintCtx();
    renderSpectrum(first.ctx, data50(), 800, 400, opts(), cache);
    const second = createPaintCtx();
    renderSpectrum(second.ctx, data50(), 800, 400, opts({ fillColorBottom: '#090909' }), cache);
    expect(second.paint.gradientStops).toEqual([[0, PREVIOUS_LITERALS.fillTop], [1, '#090909']]);
  });
});

describe('requested View coordinates (MOR-4270)', () => {
  it('places a narrower sample plane inside the requested view without stretching', () => {
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, new Uint8Array([80, 80, 80, 80]), 100, 40, opts({
      spanHz: 200_000, sampleSpanHz: 100_000, centerHz: 14_050_000,
      showRfOverlays: false,
    }));
    const tracePoints = log.lineTo.slice(17).filter(([, y]) => y === 0);
    expect(log.moveTo).toContainEqual([25, 0]);
    expect(Math.min(...tracePoints.map(([x]) => x))).toBeGreaterThanOrEqual(25);
    expect(Math.max(...tracePoints.map(([x]) => x))).toBe(74);
  });
});

describe('central audio sample interpretation (MOR-4270)', () => {
  it('crops and scales inside the renderer exactly like the former pre-sink conversion', () => {
    const actual = createMockCtx(); const expected = createMockCtx();
    renderSpectrum(actual.ctx, new Uint8Array([255, 255, 40, 160]), 100, 40,
      opts({ sampleOffset: 2, sampleAmplitudeMax: 160 }));
    renderSpectrum(expected.ctx, new Uint8Array([20, 80]), 100, 40, opts());
    expect(actual.log).toEqual(expected.log);
  });
});

it('preserves audio clamp/rounding order through averaging and peak hold', () => {
  const actual = createMockCtx(); const expected = createMockCtx();
  const a = new SpectrumRenderer(); const b = new SpectrumRenderer();
  for (const [i, raw] of [Uint8Array.of(5, 6, 41, 160), Uint8Array.of(5, 6, 255, 0)].entries()) {
    a.render(actual.ctx, raw, 100, 40, opts({ sampleOffset: 2, sampleAmplitudeMax: 160 }), i, i * 100);
    b.render(expected.ctx, raw.slice(2).map(value => Math.round(Math.min(value, 160) / 2)), 100, 40, opts(), i, i * 100);
  }
  expect(actual.log).toEqual(expected.log);
});

it('can hide only the carrier marker while retaining RF geometry and labels', () => {
  const shown = createMockCtx(); const hidden = createMockCtx();
  const options = opts({ spanHz: 100_000, centerHz: 14_050_000, tuneHz: 14_050_000 });
  renderSpectrum(shown.ctx, data50(), 200, 100, options);
  renderSpectrum(hidden.ctx, data50(), 200, 100, { ...options, showTuneIndicator: false });
  expect(hidden.log.fillText).toEqual(shown.log.fillText);
  expect(hidden.log.strokes).toBe(shown.log.strokes - 1);
});

// ── Single hatch decision (MOR-4451) ────────────────────────────────────────
//
// The canvas fill is drawn only for the panel's hatchRanges — never from
// coverage on its own. Uncovered columns without a range stay plain
// background (the trace gap leaves them blank, never hatched).
describe('canvas hatch ranges (MOR-4451)', () => {
  const hatchOpts = (o: Partial<SpectrumOptions> = {}): SpectrumOptions => opts({
    spanHz: 100_000, centerHz: 14_250_000, scopeMode: 0, passbandHz: 0, ...o,
  });
  // The overlay fill paints one full-canvas fillRect through the clip; the
  // background never paints one (bgColor stays transparent) and the trace
  // fill goes through fill(path), never fillRect.
  const fullFills = (log: { fillRect: number[][] }) =>
    log.fillRect.filter(([x, y, w, h]) => x === 0 && y === 0 && w === 800 && h === 400);
  // Hatch diagonals start left of the canvas (x steps from -height at y 0);
  // grid and marker strokes never moveTo a negative x at y 0.
  const hatchDiagonals = (log: { moveTo: number[][] }) =>
    log.moveTo.filter(([x, y]) => y === 0 && x < 0);

  it('draws no fill without hatch ranges even when coverage is narrower than the view', () => {
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, data50(), 800, 400, hatchOpts({
      coverage: { startHz: 14_200_000, endHz: 14_290_000 },
      hatchRanges: null,
    }));
    expect(fullFills(log)).toEqual([]);
    expect(hatchDiagonals(log)).toEqual([]);
  });

  it('draws the fill only for the given hatch ranges', () => {
    const { ctx, log } = createMockCtx();
    renderSpectrum(ctx, data50(), 800, 400, hatchOpts({
      coverage: { startHz: 14_200_000, endHz: 14_290_000 },
      hatchRanges: [{ start: 0.9, end: 1 }],
    }));
    expect(fullFills(log)).toHaveLength(1);
    expect(hatchDiagonals(log).length).toBeGreaterThan(0);
  });
});
