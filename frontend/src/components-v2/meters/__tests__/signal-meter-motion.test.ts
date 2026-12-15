import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type {
  MeterContinuitySession,
  MeterSourceIdentity,
} from '../../../primitives/meters/meter-ballistics.svelte';
import type { SignalMeterProjection } from '../smeter-scale';
import {
  AFTERGLOW_FADE_MILLISECONDS,
  createSignalMeterMotion as createMotion,
} from '../signal-meter-motion.svelte';

const MAIN_SOURCE = {
  providerGeneration: 1,
  scope: 'receiver',
  receiver: 'MAIN',
  path: 'main.sMeter',
} as const satisfies MeterSourceIdentity;
const SUB_SOURCE = {
  providerGeneration: 1,
  scope: 'receiver',
  receiver: 'SUB',
  path: 'sub.sMeter',
} as const satisfies MeterSourceIdentity;
const SESSION_1 = { controlSessionEpoch: 1 } as const satisfies MeterContinuitySession;
const SESSION_2 = { controlSessionEpoch: 2 } as const satisfies MeterContinuitySession;

function projection(
  motionFraction: number | null,
  primaryText = motionFraction === null ? '' : 'S5',
  scaleMode: SignalMeterProjection['scaleMode'] = motionFraction === null ? 'none' : 's',
): SignalMeterProjection {
  return {
    scaleMode,
    motionFraction,
    primaryText,
    secondaryText: motionFraction === null ? '' : '\u2212121 dBm',
    accessibleDescription: primaryText,
    crossoverFraction: scaleMode === 's' ? 0.55 : null,
    uniformScaleKnots: [{ at: 0, to: 0 }, { at: 1, to: 1 }],
    uniformScaleMarks: [],
    marks: [],
    ticks: [],
  };
}

interface MotionHarness {
  readonly activeFrames: number;
  readonly listenerCount: number;
  setReduced(reduced: boolean): void;
  /** Advance the fake clock and run every scheduled frame at `nowMs`. */
  runFrame(nowMs: number): void;
  restore(): void;
}

function installMotionHarness(initialReduced = false): MotionHarness {
  let reduced = initialReduced;
  let nextFrameId = 1;
  const frames = new Map<number, FrameRequestCallback>();
  const listeners = new Set<() => void>();
  const mql = {
    get matches() { return reduced; },
    addEventListener: (_type: string, callback: () => void) => { listeners.add(callback); },
    removeEventListener: (_type: string, callback: () => void) => { listeners.delete(callback); },
  } as unknown as MediaQueryList;
  const originalMatchMedia = window.matchMedia;
  window.matchMedia = vi.fn().mockReturnValue(mql) as unknown as typeof window.matchMedia;
  const requestFrame = vi.spyOn(window, 'requestAnimationFrame').mockImplementation((callback) => {
    const id = nextFrameId++;
    frames.set(id, callback);
    return id;
  });
  const cancelFrame = vi.spyOn(window, 'cancelAnimationFrame').mockImplementation((id) => {
    frames.delete(id);
  });
  const nowSpy = vi.spyOn(performance, 'now');
  let clock = 0;
  nowSpy.mockImplementation(() => clock);
  return {
    get activeFrames() { return frames.size; },
    get listenerCount() { return listeners.size; },
    setReduced(next) {
      reduced = next;
      listeners.forEach((callback) => callback());
    },
    runFrame(nowMs: number) {
      clock = nowMs;
      // One-shot semantics, matching the platform: pending callbacks are
      // removed before they run, so a rescheduling callback survives to the
      // next call instead of being re-invoked (and duplicated) forever.
      const pending = [...frames.values()];
      frames.clear();
      for (const callback of pending) callback(nowMs);
    },
    restore() {
      window.matchMedia = originalMatchMedia;
      requestFrame.mockRestore();
      cancelFrame.mockRestore();
      nowSpy.mockRestore();
    },
  };
}

let harness: MotionHarness | undefined;
const bindings: ReturnType<typeof createMotion>[] = [];

function createSignalMeterMotion(...args: Parameters<typeof createMotion>): ReturnType<typeof createMotion> {
  const binding = createMotion(...args);
  bindings.push(binding);
  return binding;
}

function stopBindings(): void {
  for (const binding of bindings) binding.stop();
  bindings.length = 0;
}

beforeEach(() => {
  harness = installMotionHarness();
});

afterEach(() => {
  stopBindings();
  harness?.restore();
  harness = undefined;
});

describe('createSignalMeterMotion', () => {
  it('cleans up multiple started bindings at the end of a test', () => {
    const first = createSignalMeterMotion({ projection: projection(0.5), present: true });
    const second = createSignalMeterMotion({ projection: projection(0.8), present: true });
    first.start();
    second.start();
    expect(harness!.activeFrames).toBe(4);
    stopBindings();
    expect(harness!.activeFrames).toBe(0);
    expect(harness!.listenerCount).toBe(0);
  });

  it('does not schedule frames from earlier bindings after replacing the harness', () => {
    const current = createSignalMeterMotion({ projection: projection(0.3), present: true });
    current.start();
    expect(harness!.activeFrames).toBe(2);
    stopBindings();
    expect(harness!.activeFrames).toBe(0);
    expect(harness!.listenerCount).toBe(0);
    harness!.restore();
    harness = installMotionHarness();
    harness!.setReduced(true);
    harness!.setReduced(false);
    expect(harness!.activeFrames).toBe(0);
  });

  it('owns exactly the existing smoother and peak schedules with idempotent lifecycle', () => {
    const binding = createSignalMeterMotion({ projection: projection(0.75), present: true });
    expect(harness!.activeFrames).toBe(0);

    binding.start();
    binding.start();
    expect(harness!.activeFrames).toBe(2);
    expect(harness!.listenerCount).toBe(1);

    binding.stop();
    binding.stop();
    expect(harness!.activeFrames).toBe(0);
    expect(harness!.listenerCount).toBe(0);
  });

  it('keeps projection atomic while sample-only updates retain motion history', () => {
    const high = projection(0.8, 'S9+20');
    const low = projection(0.2, 'S2');
    const binding = createSignalMeterMotion({
      projection: high, present: true, source: MAIN_SOURCE, session: SESSION_1,
    });
    expect(binding.frame.projection).toBe(high);
    expect(binding.frame.smoothedFraction).toBe(0.8);
    expect(binding.frame.peakFraction).toBe(0.8);

    binding.sync({ projection: low, present: true, source: MAIN_SOURCE, session: SESSION_1 });
    expect(binding.frame.projection).toBe(low);
    expect(binding.frame.smoothedFraction).toBe(0.8);
    expect(binding.frame.peakFraction).toBe(0.8);
  });

  it('observes synchronous source and session A-B-A boundaries without a render flush', () => {
    const binding = createSignalMeterMotion({
      projection: projection(0.8), present: true, source: MAIN_SOURCE, session: SESSION_1,
    });
    binding.sync({
      projection: projection(0.2), present: true, source: SUB_SOURCE, session: SESSION_1,
    });
    expect(binding.frame.smoothedFraction).toBe(0.2);
    binding.sync({
      projection: projection(0.6), present: true, source: MAIN_SOURCE, session: SESSION_2,
    });
    expect(binding.frame.smoothedFraction).toBe(0.6);
    expect(binding.frame.peakFraction).toBe(0.6);
  });

  it('preserves independent undefined, null, and object continuity semantics', () => {
    const binding = createSignalMeterMotion({
      projection: projection(0.7), present: true, source: MAIN_SOURCE, session: SESSION_1,
    });
    binding.sync({ projection: projection(0.3), present: true, source: SUB_SOURCE });
    expect(binding.frame.smoothedFraction).toBe(0.3);
    binding.sync({ projection: projection(0.2), present: true, session: SESSION_2 });
    expect(binding.frame.smoothedFraction).toBe(0.3);

    binding.sync({
      projection: projection(0.4), present: true, source: MAIN_SOURCE, session: SESSION_1,
    });
    expect(binding.frame.smoothedFraction).toBe(0.4);
    binding.sync({
      projection: projection(0.9), present: true, source: null, session: SESSION_1,
    });
    expect(binding.frame.smoothedFraction).toBe(0);
    expect(binding.frame.peakFraction).toBeNull();
    binding.sync({
      projection: projection(0.6), present: true, source: MAIN_SOURCE, session: SESSION_1,
    });
    binding.sync({
      projection: projection(0.9), present: true, source: MAIN_SOURCE, session: null,
    });
    expect(binding.frame.smoothedFraction).toBe(0);
    expect(binding.frame.peakFraction).toBeNull();
  });

  it('keeps known raw projection text but resets motion for unknown or absent samples', () => {
    const raw = projection(0.4, 'raw 103', 'raw');
    const binding = createSignalMeterMotion({ projection: raw, present: true });
    expect(binding.frame.projection.primaryText).toBe('raw 103');

    const unknown = projection(null, '', 'none');
    binding.sync({ projection: unknown, present: true });
    expect(binding.frame.projection).toBe(unknown);
    expect(binding.frame.smoothedFraction).toBe(0);
    expect(binding.frame.peakFraction).toBeNull();

    binding.sync({ projection: raw, present: false });
    expect(binding.frame.projection).toBe(raw);
    expect(binding.frame.smoothedFraction).toBe(0);
    expect(binding.frame.peakFraction).toBeNull();
  });

  it('stops both channels when reduced motion turns on and restores them when it turns off', () => {
    const binding = createSignalMeterMotion({ projection: projection(0.5), present: true });
    binding.start();
    expect(harness!.activeFrames).toBe(2);

    harness!.setReduced(true);
    expect(harness!.activeFrames).toBe(0);
    expect(binding.frame.smoothedFraction).toBe(0.5);
    harness!.setReduced(false);
    expect(harness!.activeFrames).toBe(2);
  });
});

// ── MOR-2509: attack/decay constants and the afterglow envelope ────────────

describe('createSignalMeterMotion ballistics constants and afterglow (MOR-2509)', () => {
  it('exposes the v7 afterglow fade window as a named constant', () => {
    expect(AFTERGLOW_FADE_MILLISECONDS).toBe(250);
  });

  it('afterglow never drops below the displayed level and converges onto it', () => {
    const binding = createSignalMeterMotion({
      projection: projection(0.8), present: true, source: MAIN_SOURCE, session: SESSION_1,
    });
    binding.start();
    expect(binding.frame.afterglowFraction).toBeCloseTo(0.8, 5);

    // A drop: the displayed level decays toward 0.2 while the afterglow
    // trails it, decaying over ~250 ms and never falling behind the bar.
    binding.sync({ projection: projection(0.2), present: true, source: MAIN_SOURCE, session: SESSION_1 });
    let sawTrailing = false;
    for (let frame = 1; frame <= 40; frame += 1) {
      harness!.runFrame(frame * 16.7);
      const glow = binding.frame.afterglowFraction!;
      const displayed = binding.frame.smoothedFraction;
      expect(glow).toBeGreaterThanOrEqual(displayed - 1e-9);
      if (glow > displayed + 0.02) sawTrailing = true;
    }
    expect(sawTrailing).toBe(true);
    for (let frame = 41; frame <= 120; frame += 1) harness!.runFrame(frame * 16.7);
    expect(binding.frame.afterglowFraction! - binding.frame.smoothedFraction)
      .toBeLessThanOrEqual(0.02);
  });

  it('runs a third frame loop only while the afterglow is decaying', () => {
    const binding = createSignalMeterMotion({
      projection: projection(0.8), present: true, source: MAIN_SOURCE, session: SESSION_1,
    });
    binding.start();
    // Steady state: smoother + peak ticker only.
    expect(harness!.activeFrames).toBe(2);

    binding.sync({ projection: projection(0.2), present: true, source: MAIN_SOURCE, session: SESSION_1 });
    expect(harness!.activeFrames).toBe(3);
    // The trail follows the bar one 250 ms window back, so it keeps a frame
    // scheduled until the bar itself has settled.
    for (let frame = 1; frame <= 120; frame += 1) harness!.runFrame(frame * 16.7);
    expect(harness!.activeFrames).toBe(2);
    binding.stop();
    expect(harness!.activeFrames).toBe(0);
  });

  it('stops the peak ticker on a steady sample and wakes it again on a higher one (MOR-2613)', () => {
    const binding = createSignalMeterMotion({
      projection: projection(0.4), present: true, source: MAIN_SOURCE, session: SESSION_1,
    });
    binding.start();
    let frames = 0;
    for (; frames < 400 && harness!.activeFrames > 0; frames += 1) {
      harness!.runFrame((frames + 1) * 16.67);
      const peak = binding.frame.peakFraction;
      if (peak !== null) expect(peak).toBeGreaterThanOrEqual(binding.frame.smoothedFraction - 1e-9);
    }
    expect(frames).toBeLessThan(400);
    expect(harness!.activeFrames).toBe(0);
    expect(binding.frame.peakFraction).toBeCloseTo(0.4, 5);
    expect(binding.frame.smoothedFraction).toBeCloseTo(0.4, 5);

    const settledAt = frames * 16.67;
    binding.sync({
      projection: projection(0.8), present: true, source: MAIN_SOURCE, session: SESSION_1,
    });
    expect(harness!.activeFrames).toBeGreaterThan(0);
    let latched = false;
    let heldThroughWindow = true;
    for (let step = 1; step <= 400 && harness!.activeFrames > 0; step += 1) {
      const now = settledAt + step * 16.67;
      harness!.runFrame(now);
      const peak = binding.frame.peakFraction!;
      expect(peak).toBeGreaterThanOrEqual(binding.frame.smoothedFraction - 1e-9);
      if (Math.abs(peak - 0.8) < 1e-4) latched = true;
      if (now - settledAt <= 1000 && peak + 1e-4 < 0.4) heldThroughWindow = false;
    }
    expect(latched).toBe(true);
    expect(heldThroughWindow).toBe(true);
    expect(harness!.activeFrames).toBe(0);
    expect(binding.frame.peakFraction).toBeCloseTo(0.8, 4);
    binding.stop();
  });

  it('holds the peak above a lower sample, then decays to it and stops (MOR-2613)', () => {
    const binding = createSignalMeterMotion({
      projection: projection(0.8), present: true, source: MAIN_SOURCE, session: SESSION_1,
    });
    binding.start();
    let frames = 0;
    for (; frames < 400 && harness!.activeFrames > 0; frames += 1) {
      harness!.runFrame((frames + 1) * 16.67);
    }
    expect(harness!.activeFrames).toBe(0);
    const settledAt = frames * 16.67;

    binding.sync({
      projection: projection(0.2), present: true, source: MAIN_SOURCE, session: SESSION_1,
    });
    expect(harness!.activeFrames).toBeGreaterThan(0);
    let stillHeldAtWindow = false;
    for (let step = 1; step <= 400 && harness!.activeFrames > 0; step += 1) {
      const now = settledAt + step * 16.67;
      harness!.runFrame(now);
      const peak = binding.frame.peakFraction!;
      expect(peak).toBeGreaterThanOrEqual(binding.frame.smoothedFraction - 1e-9);
      if (Math.abs(now - settledAt - 1000) < 20) stillHeldAtWindow = peak > 0.2 + 0.05;
    }
    expect(stillHeldAtWindow).toBe(true);
    expect(harness!.activeFrames).toBe(0);
    expect(binding.frame.peakFraction).toBeCloseTo(0.2, 3);
    expect(binding.frame.smoothedFraction).toBeCloseTo(0.2, 3);
    binding.stop();
  });

  it('reports a null afterglow and the reduced flag under reduced motion', () => {
    const binding = createSignalMeterMotion({
      projection: projection(0.8), present: true, source: MAIN_SOURCE, session: SESSION_1,
    });
    binding.start();
    harness!.setReduced(true);
    expect(binding.frame.reducedMotion).toBe(true);
    expect(binding.frame.afterglowFraction).toBeNull();
    expect(binding.frame.smoothedFraction).toBeCloseTo(0.8, 5);
    binding.stop();
  });

  it('clears the afterglow with the sample when presence drops', () => {
    const binding = createSignalMeterMotion({
      projection: projection(0.8), present: true, source: MAIN_SOURCE, session: SESSION_1,
    });
    binding.start();
    binding.sync({ projection: projection(0.2), present: true, source: MAIN_SOURCE, session: SESSION_1 });
    harness!.runFrame(16.7);
    expect(binding.frame.afterglowFraction).not.toBeNull();

    binding.sync({ projection: projection(0.2), present: false });
    expect(binding.frame.afterglowFraction).toBeNull();
    expect(binding.frame.smoothedFraction).toBe(0);
    binding.stop();
  });
});
