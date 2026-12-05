import { describe, expect, it } from 'vitest';
import { createContext, runInContext } from 'node:vm';
import ts from 'typescript';
import {
  frameUnavailableNotRestored, installSampler, missingLivePassband, paintedOutages, passbandFailureDump, passbandGaps,
  passbandProbeReady, requireProbeStimulus, scopeFrameArrivals, stopSampler,
} from '../../../../tests/e2e/journey/panorama-passband-probe';
import type { ScopePassbandDiagnostics } from '../adapters/scope-passband-display';
import { installPanoramaWorkProbe } from '../../../../tests/e2e/journey/panorama-ready';

describe('passband sampler and renderer work', () => {
  for (const activeRenderer of [false, true]) {
    it(`quiesces the sampler while ${activeRenderer ? 'still rejecting a continuous' : 'accepting an idle'} renderer`, async () => {
      const queued = new Map<number, FrameRequestCallback>();
      let nextId = 0;
      let observing = false;
      const context = createContext({
        performance: { now: () => 0 },
        requestAnimationFrame: (callback: FrameRequestCallback) => {
          const id = ++nextId;
          queued.set(id, callback);
          return id;
        },
        cancelAnimationFrame: (id: number) => queued.delete(id),
        document: { addEventListener() {}, removeEventListener() {}, querySelector: () => null },
        HTMLElement: class {},
        MutationObserver: class {
          observe() { observing = true; }
          disconnect() { observing = false; }
        },
        WebGL2RenderingContext: class { texImage2D() {} drawArrays() {} },
        CanvasRenderingContext2D: class { fillText() {} },
        // The sampler's scope-arrival hook subclasses the page's WebSocket.
        WebSocket: class { addEventListener() {} },
      });
      context.window = context;
      const execute = (callback: unknown) => runInContext(ts.transpileModule(`(${String(callback)})();`, {
        compilerOptions: { target: ts.ScriptTarget.ES2022 },
      }).outputText, context);
      const page = { addInitScript: execute, evaluate: execute };
      await installPanoramaWorkProbe(page as never);
      await installSampler(page as never);
      const advanceFrames = () => {
        for (let frame = 0; frame < 20; frame++) {
          const callbacks = [...queued.values()];
          queued.clear();
          for (const callback of callbacks) callback(frame * 16.67);
        }
      };
      advanceFrames();
      expect(context.passbandSamples).toHaveLength(20);
      expect(context.panoramaWork.raf).toBe(20);
      expect(observing).toBe(true);
      if (activeRenderer) runInContext(`
        function render() { requestAnimationFrame(render); }
        requestAnimationFrame(render);
      `, context);
      await stopSampler(page as never);
      expect(observing).toBe(false);
      expect(queued.size).toBe(activeRenderer ? 1 : 0);
      const start = context.panoramaWork.raf as number;
      advanceFrames();
      const idleRaf = (context.panoramaWork.raf as number) - start;
      expect(idleRaf).toBe(activeRenderer ? 20 : 0);
      expect(idleRaf <= 4).toBe(!activeRenderer);
      expect(context.passbandSamples).toHaveLength(20);
      expect(queued.size).toBe(activeRenderer ? 1 : 0);
    });
  }
});

describe('passband probe evidence', () => {
  it('rejects no-op tuning and no-op zoom witnesses', () => {
    expect(() => requireProbeStimulus(100, 100, 'up')).toThrow('stimulus');
    expect(() => requireProbeStimulus(100, 100, 'down')).toThrow('stimulus');
    expect(() => requireProbeStimulus(100, 101, 'up')).not.toThrow();
    expect(() => requireProbeStimulus(100, 50, 'down')).not.toThrow();
  });
  const sample = (t: number, overlay: boolean, kind: 'frame' | 'dom' = 'frame') =>
    ({ t, kind, overlay, gates: null, state: null });
  const current = (t: number, tupleFrameMode: number, kind: 'frame' | 'dom' = 'frame', proportional = true) => ({
    ...sample(t, true, kind), state: 'current',
    gates: {
      tuneVisible: true, confirmed: true, freqHz: 14_250_000,
      viewStartHz: 14_200_000, viewEndHz: 14_300_000, inView: true, proportional,
      mode: 'LSB', widthHz: 3000, shiftHz: 0, tuple: true, tupleState: 'current',
      tupleFrameMode, tupleReason: null, tupleStale: false, passbandHz: 3000,
      spanPositive: true, overlay: true,
    } satisfies ScopePassbandDiagnostics,
  });
  it('dumps the inclusive sample windows around each action and the computed gaps', () => {
    const firstWindow = [current(500, 1), sample(1000, false, 'dom'), sample(1016, false), current(2000, 1)];
    const secondWindow = [current(3500, 1), current(5000, 1)];
    const samples = [sample(499, true), ...firstWindow, sample(2001, true), sample(3499, true),
      ...secondWindow, sample(5001, true)];
    const gaps = passbandGaps(samples, 1000, 5500);
    const dump = passbandFailureDump(samples, gaps, 1000, 5500, {
      actionTimes: [1000, 4000], arrivals: [499, 500, 2001, 5000, 5001],
    });
    expect(dump.windows).toEqual([
      { actionT: 1000, startT: 500, endT: 2000 }, { actionT: 4000, startT: 3500, endT: 5000 },
    ]);
    expect(dump.samples).toEqual([...firstWindow, ...secondWindow]);
    expect(dump.arrivals).toEqual([500, 5000]);
    expect(dump.gaps).toEqual(gaps);
  });
  it('caps the dump entries and reports the original counts', () => {
    const samples = Array.from({ length: 500 }, (_, i) => sample(999 + i, i % 2 === 0));
    const gaps = passbandGaps(samples, 1000, 2000);
    const arrivals = samples.map(({ t }) => t);
    const dump = passbandFailureDump(samples, gaps, 1000, 2000, { arrivals });
    expect(dump.samples).toEqual(samples.slice(0, 300));
    expect(dump.arrivals).toEqual(arrivals.slice(0, 300));
    expect(dump.gaps).toEqual(gaps.slice(0, 100));
    expect(dump).toMatchObject({ sampleCount: 500, arrivalCount: 500, gapCount: 250 });
  });
  it('accepts a painted CENTER tuple with either a centered marker or a requested window', () => {
    for (const proportional of [false, true]) {
      const painted = current(0, 0, 'frame', proportional);
      expect(passbandProbeReady([painted], 0)).toBe(true);
      expect(passbandProbeReady([painted, current(1, 0, 'dom', proportional)], 0)).toBe(true);
      expect(passbandProbeReady([current(0, 0, 'dom', proportional)], 0)).toBe(false);
      expect(passbandProbeReady([current(-1, 1), current(0, 0, 'dom', proportional)], 0)).toBe(false);
      expect(passbandProbeReady([painted, sample(1, false, 'dom')], 0)).toBe(false);
    }
  });
  it('still requires proportional geometry and a painted target tuple in FIX', () => {
    expect(passbandProbeReady([current(0, 1, 'frame', false)], 1)).toBe(false);
    expect(passbandProbeReady([current(0, 1), current(1, 1, 'dom', false)], 1)).toBe(false);
    expect(passbandProbeReady([current(0, 0, 'frame', false), current(1, 1, 'dom')], 1)).toBe(false);
    expect(passbandProbeReady([current(0, 1)], 1)).toBe(true);
  });
  it('starts FIX continuity only after its current tuple has painted', () => {
    const samples = [current(-50, 0), sample(-30, false), sample(-20, false), sample(-10, false),
      current(-5, 1, 'dom')];
    expect(samples.at(-1)).toMatchObject({ overlay: true, gates: { proportional: true, tupleState: 'current' } });
    // DOM recovery has not closed the painted setup outage.
    expect(passbandGaps(samples, 0, 10)).toMatchObject([{ frames: 3 }]);
    expect(passbandProbeReady(samples, 1)).toBe(false);
    samples.push(current(5, 1));
    expect(passbandProbeReady(samples, 1)).toBe(true);
    expect(passbandGaps(samples, 6, 10)).toEqual([]);
    samples.push(sample(7, false), sample(8, false), sample(9, false));
    expect(passbandGaps(samples, 6, 10)).toMatchObject([{ frames: 3 }]);
  });
  it('rejects a painted CENTER tuple and a newer loss after a good FIX frame', () => {
    expect(passbandProbeReady([], 1)).toBe(false);
    expect(passbandProbeReady([current(0, 0)], 1)).toBe(false);
    expect(passbandProbeReady([current(0, 1), sample(1, false, 'dom')], 1)).toBe(false);
    expect(passbandProbeReady([current(0, 1), current(1, 0, 'dom')], 1)).toBe(false);
    expect(passbandProbeReady([current(0, 1), current(1, 1, 'dom')], 1)).toBe(true);
  });
  const suspended = (t: number, kind: 'frame' | 'dom' = 'dom') => ({
    ...sample(t, false, kind), state: 'unknown',
    gates: {
      tuneVisible: false, confirmed: true, freqHz: null, viewStartHz: 14_000_000, viewEndHz: 14_100_000,
      inView: false, proportional: false, mode: 'LSB', widthHz: 2400, shiftHz: 0, tuple: false,
      tupleState: 'unknown' as const, tupleFrameMode: null, tupleReason: 'frame-unavailable', tupleStale: false,
      passbandHz: 0, spanPositive: true, overlay: false,
    },
  });
  const retired = (t: number, kind: 'frame' | 'dom' = 'dom') => {
    const { gates, ...rest } = suspended(t, kind);
    return { ...rest, gates: { ...gates!, tupleReason: 'retired' } };
  };
  it('detects a live absence carried into the interval when recovery is the next sample', () => {
    const absent = retired(-5);
    expect(missingLivePassband([sample(-10, false), absent, sample(200, true)], 0, 200)).toBe(absent);
    const offline = { ...absent, gates: { ...absent.gates, spanPositive: false } };
    expect(missingLivePassband([absent, offline, sample(200, true)], 0, 200)).toBeUndefined();
    expect(missingLivePassband([absent, sample(0, true)], 0, 200)).toBeUndefined();
  });
  it('MOR-5192: treats a frame-unavailable sample as scope not live only while the overlay is restored at the next sample', () => {
    const hold = [sample(-10, true), suspended(-5), sample(100, true)];
    expect(missingLivePassband(hold, 0, 200)).toBeUndefined();
    expect(frameUnavailableNotRestored(hold, 0, 200, [])).toBeUndefined();
    // DOM record plus the frames that painted the silent scope, then the restore.
    const painted = [sample(-10, true), suspended(50), suspended(66, 'frame'), suspended(83, 'frame'), sample(100, true)];
    expect(missingLivePassband(painted, 0, 200)).toBeUndefined();
    expect(frameUnavailableNotRestored(painted, 0, 200, [])).toBeUndefined();
    // A suspension entirely inside the window, restored by a DOM record and then a frame.
    const inside = [sample(-10, true), sample(40, true), suspended(50), sample(100, true, 'dom'), sample(116, true)];
    expect(missingLivePassband(inside, 0, 200)).toBeUndefined();
    expect(frameUnavailableNotRestored(inside, 0, 200, [])).toBeUndefined();
  });
  it('MOR-5192: still fails a suspension the overlay does not leave at the next sample', () => {
    // Still holding when the window ends.
    expect(frameUnavailableNotRestored([suspended(-5), suspended(60, 'frame')], 0, 200, [])).toMatchObject({ t: -5 });
    expect(frameUnavailableNotRestored([sample(-10, true), suspended(50), suspended(150, 'frame')], 0, 200, []))
      .toMatchObject({ t: 50 });
    // The scope is live again under another reason and the overlay has not returned.
    expect(frameUnavailableNotRestored([suspended(-5), retired(60), sample(200, true)], 0, 200, [])).toMatchObject({ t: -5 });
    expect(missingLivePassband([suspended(-5), retired(60), sample(200, true)], 0, 200)).toMatchObject({ t: 60 });
    // A later live absence after a restored suspension is still an absence.
    expect(frameUnavailableNotRestored([suspended(-5), sample(60, true), retired(150)], 0, 200, [])).toBeUndefined();
    expect(missingLivePassband([suspended(-5), sample(60, true), retired(150)], 0, 200)).toMatchObject({ t: 150 });
    // Two suspensions: the second one unrecovered is reported, not the first.
    expect(frameUnavailableNotRestored([suspended(-5), sample(60, true), suspended(150), suspended(190, 'frame')], 0, 200, []))
      .toMatchObject({ t: 150 });
  });
  it('MOR-5192: judges restoration against the scope frames the socket delivered, not the page\'s recovery', () => {
    // Healthy: suspended at 50, painted silent at 516, resumed by the frame that arrived at 690.
    const healthy = [sample(-10, true), suspended(50), suspended(516, 'frame'), sample(690, true, 'dom'), sample(700, true)];
    expect(frameUnavailableNotRestored(healthy, 0, 900, [690, 810])).toBeUndefined();
    // Sparse sampling: suspended at 50, frames arrived at 600 and 720, and the next sample at 800 has already
    // recovered. No sample shows the tuple resumed on the first frame: fails, whatever the recovery shows.
    // Judged by the suspended samples alone, as before, this trace passed.
    const sparse = [sample(-10, true), suspended(50), sample(800, true, 'dom')];
    expect(frameUnavailableNotRestored(sparse, 0, 900, [600, 720])).toMatchObject({ t: 50 });
    // One frame between the suspension and that recovery is the one it resumed on.
    expect(frameUnavailableNotRestored(sparse, 0, 900, [600])).toBeUndefined();
    // The frames before the suspension was declared are the ones it was declared after: they demand nothing.
    expect(frameUnavailableNotRestored([suspended(50), sample(100, true)], 0, 200, [0, 45])).toBeUndefined();
    // Frames resumed at 690 while the tuple stayed frame-unavailable at 700 and 716 and the overlay came back at 800:
    // fails on the first sample after the arrival. Judged by the recovery alone, as before, this trace passed.
    const late = [sample(-10, true), suspended(50), suspended(516, 'frame'), suspended(700, 'frame'), suspended(716, 'frame'),
      sample(800, true, 'dom')];
    expect(frameUnavailableNotRestored(late, 0, 900, [690, 810])).toMatchObject({ t: 700 });
    // A frame that arrived during the painted silence and was not resumed on fails there already, whatever follows.
    expect(frameUnavailableNotRestored([sample(-10, true), suspended(50), suspended(516, 'frame'), sample(690, true)], 0, 900, [400]))
      .toMatchObject({ t: 516 });
    // A suspension carried into the window and resumed inside it is held to the same proof.
    expect(frameUnavailableNotRestored([suspended(-5), suspended(60, 'frame'), sample(100, true)], 0, 200, [30]))
      .toMatchObject({ t: 60 });
  });
  it('MOR-5192: hands over the page\'s arrivals only once it has seen every frame the test process parsed', async () => {
    const page = { evaluate: async () => [10, 20, 30] };
    expect(await scopeFrameArrivals(page as never, 3)).toEqual([10, 20, 30]);
    await expect(scopeFrameArrivals(page as never, 4)).rejects.toThrow('the page saw 3 scope frames at the socket, fewer than the 4 the test parsed');
  });
  it('rejects an empty interval or one with no state before it instead of passing', () => {
    expect(() => passbandGaps([], 0, 1000)).toThrow('recorded nothing');
    // The sampler only started inside the window: nothing says what the page showed entering it.
    expect(() => passbandGaps([sample(500, true)], 0, 1000)).toThrow('recorded nothing');
  });
  it('does not call a page that merely did not paint a blink', () => {
    // Overlay present entering the window, then no frame and no DOM change for the whole window.
    expect(passbandGaps([sample(-10, true)], 0, 1000)).toEqual([]);
    // Overlay removed by a DOM change and restored by one, with no frame painted in between.
    const unseen = passbandGaps([sample(-10, true), sample(100, false, 'dom'), sample(900, true, 'dom')], 0, 1000);
    expect(unseen).toHaveLength(1);
    expect(unseen[0]).toMatchObject({ frames: 0, durationMs: 800 });
  });
  it('still reports an overlay that stayed absent across painted frames', () => {
    const samples = [sample(-10, true), sample(100, false, 'dom'), sample(116, false), sample(133, false), sample(150, true)];
    expect(passbandGaps(samples, 0, 1000)).toMatchObject([{ frames: 2, durationMs: 50 }]);
  });
  it('carries a painted absence entering the window as a gap starting at the window', () => {
    const gaps = passbandGaps([sample(-10, false), sample(200, true)], 0, 1000);
    expect(gaps).toMatchObject([{ frames: 1, startMs: 0, durationMs: 200 }]);
    // The last sample before the window was a frame that saw it absent, and the next frame
    // inside the window sees it absent too: two painted frames.
    expect(passbandGaps([sample(-10, false), sample(16, false), sample(40, true)], 0, 1000))
      .toMatchObject([{ frames: 2, startMs: 0, durationMs: 40 }]);
    expect(paintedOutages(passbandGaps([sample(-10, false), sample(300, true)], 0, 1000), 200)).toHaveLength(1);
  });
  it('carries an unpainted absence entering the window, and it is never a painted outage', () => {
    const gaps = passbandGaps([sample(-10, true), sample(-5, false, 'dom'), sample(200, true, 'dom')], 0, 1000);
    expect(gaps).toMatchObject([{ frames: 0, startMs: 0, durationMs: 200 }]);
    expect(paintedOutages(gaps, 100)).toEqual([]);
  });
  it('drops a run that closed before the window', () => {
    expect(passbandGaps([sample(-30, false), sample(-20, true), sample(500, true)], 0, 1000)).toEqual([]);
  });
  it('closes an unpainted run before a later painted outage, so neither hides the other', () => {
    const gaps = passbandGaps([
      sample(-10, true), sample(100, false, 'dom'), sample(200, true, 'dom'),
      sample(300, false), sample(316, false), sample(400, true),
    ], 0, 1000);
    expect(gaps).toMatchObject([{ frames: 0, durationMs: 100 }, { frames: 2, durationMs: 100 }]);
    expect(paintedOutages(gaps, 50)).toMatchObject([{ frames: 2, startMs: 300 }]);
  });
  it('closes a painted outage before a later unpainted run', () => {
    const gaps = passbandGaps([
      sample(-10, true), sample(100, false), sample(116, false), sample(130, true),
      sample(200, false, 'dom'), sample(900, true, 'dom'),
    ], 0, 1000);
    expect(gaps).toMatchObject([{ frames: 2, durationMs: 30 }, { frames: 0, durationMs: 700 }]);
    expect(paintedOutages(gaps, 20)).toHaveLength(1);
  });
  it('keeps two absent frames one gap when a DOM-only restoration falls between them', () => {
    const samples = [sample(-10, true), sample(116, false), sample(120, true, 'dom'), sample(125, false, 'dom'), sample(133, false), sample(150, true)];
    const gaps = passbandGaps(samples, 0, 1000);
    expect(gaps).toHaveLength(1);
    expect(gaps[0]).toMatchObject({ frames: 2, durationMs: 34 });
  });
  it('lets only painted outages longer than the limit count as a blink', () => {
    const unpainted = passbandGaps([sample(-10, true), sample(100, false, 'dom'), sample(900, true, 'dom')], 0, 1000);
    expect(paintedOutages(unpainted, 200)).toEqual([]);
    const painted = passbandGaps([sample(-10, true), sample(100, false), sample(400, false), sample(600, true)], 0, 1000);
    expect(paintedOutages(painted, 200)).toHaveLength(1);
    expect(paintedOutages(painted, 600)).toEqual([]);
  });
});
