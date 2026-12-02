import { describe, expect, it } from 'vitest';
import { createContext, runInContext } from 'node:vm';
import ts from 'typescript';
import {
  installPanoramaWorkProbe, staticAxisRedraws, type PanoramaEvent, type PanoramaWork, type PassbandTuple,
} from '../../../../tests/e2e/journey/panorama-ready';
import { tuningBurstProblems } from '../../../../tests/e2e/journey/tuning-burst';
import type { ScopePassbandDiagnostics } from '../adapters/scope-passband-display';

const AXIS = ['14.200', '14.210', '14.220', '14.230', '14.240', '14.250', '14.260', '14.270', '14.280', '14.290', '14.300'];
/** One label paint inside animation frame `t` (the spectrum renderer only paints inside one). */
const paint = (t: number, index: number): PanoramaEvent => ({ kind: 'paint', t, text: AXIS[index]!, frame: t });
/** One axis redraw: 11 label paints inside one animation frame. */
const redraw = (t: number): PanoramaEvent[] => AXIS.map((_, index) => paint(t, index));
const CURRENT: PassbandTuple = { tupleState: 'current', tupleReason: null };
const SILENT: PassbandTuple = { tupleState: 'unknown', tupleReason: 'frame-unavailable' };
const RETIRED: PassbandTuple = { tupleState: 'unknown', tupleReason: 'retired' };
/** The state animation frame `t` found on the panel, recorded before that frame paints. */
const change = (t: number, from: PassbandTuple | null, to: PassbandTuple): PanoramaEvent => ({ kind: 'passband-state', t, frame: t, from, to });
const suspend = (t: number): PanoramaEvent => change(t, CURRENT, SILENT);
const restore = (t: number): PanoramaEvent => change(t, SILENT, CURRENT);
const snapshot = (events: PanoramaEvent[], previous: PanoramaWork = { ...work, events: [] }): PanoramaWork => ({
  ...work, static: previous.static + events.filter(event => event.kind === 'paint').length, events: [...previous.events, ...events],
});
const work: PanoramaWork = { raf: 0, rafMs: 0, texture: 0, draw: 0, static: 0, labels: AXIS, events: [] };

describe('static axis redraws attributed to the passband state the animation frames consumed (MOR-5192)', () => {
  it('explains nothing and finds nothing in an idle window', () => {
    const start = snapshot(redraw(1));
    const end = snapshot([], start);
    expect(staticAxisRedraws(start, end)).toMatchObject({ paints: 0, suspensions: 0, restores: 0, explained: 0, unexplained: [], redraws: [] });
  });
  it('attributes one axis redraw each to a suspension and its restore, painted in the frame that consumed them', () => {
    const start = snapshot([]);
    const end = snapshot([suspend(100), ...redraw(100), restore(700), ...redraw(700)], start);
    expect(staticAxisRedraws(start, end)).toMatchObject({ paints: 22, suspensions: 1, restores: 1, explained: 22, unexplained: [] });
  });
  it('counts only the transitions a frame inside the window consumed when a cycle straddles an edge', () => {
    // The suspension and its redraw landed before the window; the frame that restores is inside it.
    const start = snapshot([suspend(1), ...redraw(1)]);
    const restored = snapshot([restore(100), ...redraw(100)], start);
    expect(staticAxisRedraws(start, restored)).toMatchObject({ paints: 11, suspensions: 0, restores: 1, explained: 11, unexplained: [] });
    const open = snapshot([suspend(100), ...redraw(100)], snapshot([]));
    expect(staticAxisRedraws(snapshot([]), open)).toMatchObject({ paints: 11, suspensions: 1, restores: 0, explained: 11, unexplained: [] });
  });
  it('still reports a redraw no suspension or restore explains', () => {
    const stray = [...redraw(300)];
    const end = snapshot(stray, snapshot([]));
    expect(staticAxisRedraws(snapshot([]), end)).toMatchObject({ paints: 11, suspensions: 0, restores: 0, explained: 0, unexplained: stray });
    // Between two explained cycles a stray redraw is still the one reported.
    const mixed = [suspend(100), ...redraw(100), restore(700), ...redraw(700), ...redraw(3000)];
    expect(staticAxisRedraws(snapshot([]), snapshot(mixed))).toMatchObject({
      paints: 33, suspensions: 1, restores: 1, explained: 22, unexplained: redraw(3000),
    });
  });
  it('reports a redraw beside a state change that is neither a suspension nor a restore', () => {
    const events = [change(100, CURRENT, { tupleState: 'stale', tupleReason: null }), ...redraw(100)];
    expect(staticAxisRedraws(snapshot([]), snapshot(events))).toMatchObject({
      paints: 11, suspensions: 0, restores: 0, explained: 0, unexplained: redraw(100),
      otherTransitions: [{ from: 'current', to: 'stale' }],
    });
  });
  it('reports a burst that is more than one axis redraw', () => {
    const double = [...redraw(100), ...redraw(100)];
    expect(staticAxisRedraws(snapshot([]), snapshot([suspend(100), ...double]))).toMatchObject({
      paints: 22, suspensions: 1, explained: 11, unexplained: double,
    });
  });
  it('never explains a paint outside an animation frame: the spectrum renderer paints only inside one', () => {
    const outside = AXIS.map(text => ({ kind: 'paint' as const, t: 100, text, frame: null }));
    const result = staticAxisRedraws(snapshot([]), snapshot([suspend(100), ...outside]));
    expect(result).toMatchObject({ suspensions: 1, explained: 11, unexplained: outside });
    expect(result.paints).toBe(11);
  });
  it('does not pass a transition that left the axis unpainted', () => {
    const result = staticAxisRedraws(snapshot([]), snapshot([suspend(100), ...redraw(100), restore(700)]));
    expect(result.explained).toBe(22);
    expect(result.paints).toBe(11);
    // A transition whose own frame painted nothing licenses no later frame's redraw.
    const deferred = [...redraw(116)];
    expect(staticAxisRedraws(snapshot([]), snapshot([suspend(100), ...deferred]))).toMatchObject({
      paints: 11, suspensions: 1, explained: 11, unexplained: deferred,
    });
  });
  it('explains only recovery from a frame-unavailable suspension: a window opening in unknown/retired keeps its recovery redraw unexplained', () => {
    const recovered = [...redraw(116)];
    // The retirement itself happened before the window; only its recovery and its redraw are inside.
    const result = staticAxisRedraws(snapshot([]), snapshot([change(100, RETIRED, CURRENT), ...recovered]));
    expect(result).toMatchObject({ suspensions: 0, restores: 0, explained: 0, unexplained: recovered, otherTransitions: [{ from: 'unknown', to: 'current' }] });
    expect(result.paints).toBe(11);
  });
});

/** The producer's document with the given tuple legs; every other gate is the IC-705 CENTER hold's. */
const gates = (tupleState: ScopePassbandDiagnostics['tupleState'], tupleReason: string | null): ScopePassbandDiagnostics => ({
  tuneVisible: tupleState === 'current', confirmed: true, freqHz: tupleState === 'current' ? 14_250_000 : null,
  viewStartHz: 14_200_000, viewEndHz: 14_300_000, inView: tupleState === 'current', proportional: false,
  mode: 'LSB', widthHz: 3000, shiftHz: 0, tuple: tupleState === 'current', tupleState, tupleFrameMode: tupleState === 'current' ? 0 : null,
  tupleReason, tupleStale: false, passbandHz: tupleState === 'current' ? 3000 : 0, spanPositive: true,
  overlay: tupleState === 'current',
}) satisfies ScopePassbandDiagnostics;

/**
 * A page that follows the product's contract for the two things the probe
 * observes. The panel carries the producer's document in
 * `data-passband-gates` and `data-passband-state` (SpectrumPanel.svelte),
 * delivered to mutation observers as a browser delivers them. The spectrum
 * canvas draws in one animation frame per wake (`ScopeRenderScheduler`) and
 * repaints the axis labels only when the tuple state its draw consumes
 * differs from the previous draw's (`spectrum-renderer.ts` static keys).
 */
function fakePage() {
  const queued = new Map<number, FrameRequestCallback>();
  let nextId = 0;
  let now = 0;
  let attributes: Record<string, string> = {};
  const observers: Array<{ callback: (records: unknown[]) => void; attributeFilter?: string[] }> = [];
  const panel = { getAttribute: (name: string) => attributes[name] ?? null };
  const context = createContext({
    performance: { now: () => now },
    requestAnimationFrame: (callback: FrameRequestCallback) => { const id = ++nextId; queued.set(id, callback); return id; },
    document: { querySelector: () => panel },
    CanvasRenderingContext2D: class { fillText() {} },
    MutationObserver: class {
      constructor(private callback: (records: unknown[]) => void) {}
      observe(_target: unknown, options: { attributeFilter?: string[] }) { observers.push({ callback: this.callback, attributeFilter: options.attributeFilter }); }
      disconnect() { observers.pop(); }
    },
    WebGL2RenderingContext: class { texImage2D() {} drawArrays() {} },
  });
  context.window = context;
  const execute = (callback: unknown) => runInContext(ts.transpileModule(`(${String(callback)})();`, {
    compilerOptions: { target: ts.ScriptTarget.ES2022 },
  }).outputText, context);
  let painted: PassbandTuple | null = null;
  return {
    context,
    /** The page flushes a new producer document into the panel's attributes. */
    publish(gates: ScopePassbandDiagnostics) {
      const oldValue = attributes['data-passband-state'] ?? null;
      attributes = { 'data-passband-gates': JSON.stringify(gates), 'data-passband-state': gates.tupleState };
      const records = [{ target: panel, attributeName: 'data-passband-state', oldValue }];
      for (const observer of observers) {
        if (!observer.attributeFilter || observer.attributeFilter.includes('data-passband-state')) observer.callback(records);
      }
    },
    /** A changed option wakes the scheduler: one draw in the next animation frame, painted like the axis (`labelX(0)` is 20). */
    wake() {
      context.requestAnimationFrame(() => {
        const current = (JSON.parse(attributes['data-passband-gates'] ?? 'null') as ScopePassbandDiagnostics | null);
        if (current === null || (painted !== null && painted.tupleState === current.tupleState && painted.tupleReason === current.tupleReason)) return;
        painted = current;
        for (const [index, text] of AXIS.entries()) new context.CanvasRenderingContext2D().fillText(text, 20 + index * 60, 100);
      });
    },
    /** One animation frame: the queued callbacks run, and nothing else does. */
    frame(at: number) {
      now = at;
      const callbacks = [...queued.values()];
      queued.clear();
      for (const callback of callbacks) callback(at);
    },
    /** What `page.evaluate(() => ({ ...window.panoramaWork }))` returns. */
    snapshot: (): PanoramaWork => JSON.parse(JSON.stringify(context.panoramaWork as PanoramaWork)),
    install: () => installPanoramaWorkProbe({ addInitScript: execute } as never),
  };
}

describe('the work probe judges spectrum draws by the state they consumed (MOR-5192)', () => {
  it('records the suspension from a producer-typed document, with its reason', async () => {
    const page = fakePage();
    await page.install();
    page.publish(gates('current', null));
    page.wake();
    page.frame(16);
    const start = page.snapshot();
    page.publish(gates('unknown', 'frame-unavailable'));
    page.wake();
    page.frame(116);
    const end = page.snapshot();
    expect(end.events.slice(start.events.length)[0]).toMatchObject({
      kind: 'passband-state', to: { tupleState: 'unknown', tupleReason: 'frame-unavailable' }, from: { tupleState: 'current' },
    });
    expect(staticAxisRedraws(start, end)).toMatchObject({ paints: 11, suspensions: 1, restores: 0, explained: 11, unexplained: [] });
  });
  it('does not fail a healthy run: a suspension and its restore inside one animation frame paint nothing and explain nothing', async () => {
    const page = fakePage();
    await page.install();
    page.publish(gates('current', null));
    page.wake();
    page.frame(16);
    const start = page.snapshot();
    // Both flush before the frame the first one woke; that draw consumes the original options.
    page.publish(gates('unknown', 'frame-unavailable'));
    page.publish(gates('current', null));
    page.wake();
    page.frame(116);
    const end = page.snapshot();
    expect(end.events.slice(start.events.length)).toEqual([]);
    expect(staticAxisRedraws(start, end)).toMatchObject({ paints: 0, suspensions: 0, restores: 0, explained: 0, unexplained: [] });
  });
  it('does not fail a healthy run: a snapshot between a transition and the frame that paints it explains nothing yet, and the next window the redraw', async () => {
    const page = fakePage();
    await page.install();
    page.publish(gates('current', null));
    page.wake();
    page.frame(16);
    const start = page.snapshot();
    page.publish(gates('unknown', 'frame-unavailable'));
    page.wake();
    const mid = page.snapshot();
    page.frame(116);
    const end = page.snapshot();
    expect(staticAxisRedraws(start, mid)).toMatchObject({ paints: 0, suspensions: 0, explained: 0, unexplained: [] });
    expect(staticAxisRedraws(mid, end)).toMatchObject({ paints: 11, suspensions: 1, explained: 11, unexplained: [] });
  });
  it('still reports an unrelated redraw the page paints in a frame that consumed no transition', async () => {
    const page = fakePage();
    await page.install();
    page.publish(gates('current', null));
    page.wake();
    page.frame(16);
    const start = page.snapshot();
    // A resize repaints the axis with the tuple unchanged.
    const ctx = new (page.context.CanvasRenderingContext2D as new () => { fillText(text: string, x: number, y: number): void })();
    page.context.requestAnimationFrame(() => { AXIS.forEach((text, index) => ctx.fillText(text, 20 + index * 60, 100)); });
    page.frame(116);
    const result = staticAxisRedraws(start, page.snapshot());
    expect(result).toMatchObject({ suspensions: 0, restores: 0, explained: 0 });
    expect(result.unexplained).toHaveLength(11);
  });
});

describe('tuning burst contract (MOR-5192)', () => {
  const range = (from: number, count: number) => Array.from({ length: count }, (_, i) => from + (i + 1) * 1000);
  it('accepts twelve single steps', () => {
    expect(tuningBurstProblems(range(14_276_000, 12), 14_276_000)).toEqual([]);
  });
  it('accepts the coalesced CI row (14.277, 14.279, 14.280 … 14.288 MHz)', () => {
    const ci = [14_277_000, 14_279_000, ...range(14_279_000, 9)];
    expect(ci.at(-1)).toBe(14_288_000);
    expect(tuningBurstProblems(ci, 14_276_000)).toEqual([]);
  });
  it('rejects a lost step, an extra step, a non-multiple, a step back and too many writes', () => {
    expect(tuningBurstProblems(range(14_276_000, 11), 14_276_000)).toEqual([
      'the steps sum to 11000 Hz, expected 12000 Hz', 'the last write is 14287000 Hz, expected 14288000 Hz',
    ]);
    expect(tuningBurstProblems(range(14_276_000, 13), 14_276_000)).toEqual([
      '13 writes for 12 presses', 'the steps sum to 13000 Hz, expected 12000 Hz', 'the last write is 14289000 Hz, expected 14288000 Hz',
    ]);
    expect(tuningBurstProblems([14_277_500, ...range(14_277_000, 11)], 14_276_000)).toEqual([
      'write 1 (14277500 Hz) steps 1500 Hz from the previous one: not a positive multiple of the 1000 Hz tuning step',
      'write 2 (14278000 Hz) steps 500 Hz from the previous one: not a positive multiple of the 1000 Hz tuning step',
    ]);
    // +1k, back to the start, then a coalesced +3k and nine +1k: 12 writes, +12 kHz, one step back.
    expect(tuningBurstProblems([14_277_000, 14_276_000, 14_279_000, ...range(14_279_000, 9)], 14_276_000)).toEqual([
      'write 2 (14276000 Hz) steps -1000 Hz from the previous one: not a positive multiple of the 1000 Hz tuning step',
    ]);
    expect(tuningBurstProblems([], 14_276_000)).toEqual([
      'no set_freq write for the burst', 'the steps sum to 0 Hz, expected 12000 Hz', 'the last write is undefined Hz, expected 14288000 Hz',
    ]);
  });
});
