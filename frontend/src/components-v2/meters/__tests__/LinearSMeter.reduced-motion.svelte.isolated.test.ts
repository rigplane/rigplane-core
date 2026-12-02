import { browserRenderTiming, ScopeRenderScheduler } from '$lib/canvas/scope-render-scheduler';
import { createSmoother, onReducedMotionChange, prefersReducedMotion } from '$lib/utils/smoothing.svelte';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { mount, unmount, flushSync } from 'svelte';
import type { ComponentProps } from 'svelte';

// MOR-1451: `smeter-scale.ts` has no hardcoded fallback calibration curve —
// an uncalibrated radio collapses `value` (dB-rel-S9) toward the raw-scale
// identity mapping, which drags a `value: 20` fixture from "~S9+20" (near
// full-scale) down to a few segments and starves the peak-hold ballistics
// below of the travel distance they're built to exercise. None of the
// assertions here are about calibration correctness — they need *some*
// stable calibrated domain, so this fixture (the numbers `rigs/ic7610.toml`
// happens to declare) stands in for "a radio profile published a curve".
const IC7610_LIKE_CAL = [
  { raw: 0, actual: -54, label: 'S0' },
  { raw: 26, actual: -48, label: 'S1' },
  { raw: 52, actual: -36, label: 'S3' },
  { raw: 78, actual: -24, label: 'S5' },
  { raw: 103, actual: -12, label: 'S7' },
  { raw: 130, actual: 0, label: 'S9' },
  { raw: 165, actual: 10, label: 'S9+10' },
  { raw: 200, actual: 20, label: 'S9+20' },
  { raw: 240, actual: 40, label: 'S9+40' },
];

// The curve is seeded into the REAL capabilities store, not vi.mock'd, and
// this file runs in the `isolated` project (`*.isolated.test.ts`, the
// MOR-1272 pool-membership convention): it mounts real components with live
// requestAnimationFrame loops, spies on `window.requestAnimationFrame`, and
// replaces `window.matchMedia`, so in the shared `fast` pool
// (`isolate: false`) a sibling file's leftover module state or pending frame
// timers reddened it with no production change (MOR-2710: one full-suite
// run failed "schedules no animation frame on mount…" with rafSpy called
// 180 times, then passed 10/10 in isolation on the same head). A fresh
// module registry and globals per file make the run order-independent by
// construction.
import type { Capabilities } from '$lib/types/capabilities';
import { clearCapabilities, setCapabilities } from '$lib/stores/capabilities.svelte';

function makeCaps(): Capabilities {
  return {
    model: 'IC-7610',
    scope: true,
    audio: true,
    tx: true,
    capabilities: ['scope', 'tx'],
    receivers: 2,
    vfoScheme: 'main_sub',
    freqRanges: [{ start: 1800000, end: 30000000, label: 'HF' }],
    modes: ['USB', 'LSB', 'CW', 'AM', 'FM'],
    filters: ['FIL1', 'FIL2', 'FIL3'],
    audioConfig: { sampleRate: 48000, channels: 1, codecs: ['opus'] },
    webrtc: { available: true, enabled: false },
    txBands: null,
    stateContractVersion: 1,
    providerGeneration: 0,
    meterCalibrations: { s_meter: IC7610_LIKE_CAL },
  };
}

import LinearSMeter from '../LinearSMeter.svelte';

// MOR-1233: LinearSMeter runs two independent requestAnimationFrame loops —
// the ballistics smoother (via createSmoother) and its own peak-hold
// hold-then-decay loop — neither of which previously checked
// `prefers-reduced-motion`. These tests pin the fix: under reduced motion,
// mounting the meter must not schedule any animation frame, and the peak
// indicator must track the bar directly (no stale hold) rather than
// lingering after a value drop.
//
// requestAnimationFrame is mocked to a no-op (never actually fires) so these
// tests assert on *scheduling* deterministically, without a real ~16ms timer
// callback bleeding into a later test after its component is unmounted.
//
// Peak-line presence is asserted via querySelectorAll(...).length rather
// than querySelector(...) + toBeNull(): comparing a live DOM Element with
// toBeNull() drives vitest's failure-message pretty-printer through the
// element's own properties, which on a Svelte-mounted node trips Svelte's
// dev-mode "rune used outside .svelte" guard as a red herring unrelated to
// this fix. Asserting on the NodeList length sidesteps that entirely.
//
// Fix cycle 1 (verifier F1/F2): mounting under a *fixed* preference was
// proven, but the decision was latched at mount — a runtime OS flip in
// either direction left the peak-hold loop (like the ballistics loop in
// smoothing.svelte.ts) either frozen forever or gliding forever. The mock
// below gets working addEventListener/removeEventListener + a setMatches()
// trigger so these tests can simulate a live flip.

interface MatchMediaMock {
  mql: MediaQueryList;
  setMatches: (matches: boolean) => void;
  listenerCount: () => number;
}

function createMatchMediaMock(initialMatches: boolean): MatchMediaMock {
  let matches = initialMatches;
  const listeners = new Set<() => void>();
  const mql = {
    get matches() { return matches; },
    addEventListener: (_type: string, fn: () => void) => { listeners.add(fn); },
    removeEventListener: (_type: string, fn: () => void) => { listeners.delete(fn); },
  } as unknown as MediaQueryList;
  return {
    mql,
    setMatches: (next: boolean) => {
      matches = next;
      listeners.forEach((fn) => fn());
    },
    listenerCount: () => listeners.size,
  };
}

function mockReducedMotion(matches: boolean) {
  const original = window.matchMedia;
  const { mql, setMatches, listenerCount } = createMatchMediaMock(matches);
  window.matchMedia = vi.fn().mockReturnValue(mql) as unknown as typeof window.matchMedia;
  return {
    setMatches,
    listenerCount,
    restore: () => { window.matchMedia = original; },
  };
}

let rafSpy: ReturnType<typeof vi.spyOn>;
let cafSpy: ReturnType<typeof vi.spyOn>;

let components: ReturnType<typeof mount>[] = [];
let roots: HTMLElement[] = [];

function mountReactive(props: ComponentProps<typeof LinearSMeter>) {
  const state = $state(props);
  const target = document.createElement('div');
  document.body.appendChild(target);
  roots.push(target);
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const component = mount(LinearSMeter as any, { target, props: state });
  flushSync();
  components.push(component);
  return { target, state, component };
}

beforeEach(() => {
  // Never let a real frame fire — tests only care whether scheduling was
  // attempted, not about animating an actual frame forward. The fake id
  // must be non-zero: production code treats a falsy frameId (its initial
  // value) as "nothing scheduled" — an id of 0 would make a real scheduled
  // frame indistinguishable from none, silently defeating the
  // cancelAnimationFrame assertions below.
  // restoreAllMocks() does not clear a reused spy's call history.
  rafSpy = vi.spyOn(window, 'requestAnimationFrame').mockClear().mockImplementation(() => 1);
  cafSpy = vi.spyOn(window, 'cancelAnimationFrame').mockClear().mockImplementation(() => {});
  setCapabilities(makeCaps());
});

afterEach(() => {
  components.forEach((component) => unmount(component));
  roots.forEach((root) => root.remove());
  components = [];
  roots = [];
  vi.restoreAllMocks();
  clearCapabilities();
});

function peakLineCount(target: HTMLElement): number {
  // MOR-2521: the peak line is a permanent node; count the shown ones.
  return [...target.querySelectorAll<SVGLineElement>('line[stroke-width="2"]')]
    .filter((line) => line.getAttribute('visibility') !== 'hidden').length;
}

describe('LinearSMeter — prefers-reduced-motion (MOR-1233)', () => {
  it('schedules no animation frame on mount when reduced motion is preferred', () => {
    const { restore } = mockReducedMotion(true);
    try {
      mountReactive({ value: 20 });
      expect(rafSpy).not.toHaveBeenCalled();
    } finally {
      restore();
    }
  });

  it('still schedules animation frames on mount when reduced motion is NOT preferred (baseline)', () => {
    const { restore } = mockReducedMotion(false);
    try {
      mountReactive({ value: 20 });
      // Ballistics smoother + peak-hold decay loop each schedule one frame.
      expect(rafSpy).toHaveBeenCalledTimes(2);
    } finally {
      restore();
    }
  });

  // MOR-1252 owner decision (2026-08-04, option b): under reduced motion the
  // peak indicator is a STATIC HOLD, not a removal — it latches at the
  // highest observed value and stays visible (motion removed, information
  // kept) instead of vanishing. This replaces the MOR-1233-era removal pin
  // above (peakSegs forced to smoother.value on every update, so the gap
  // that gates `showPeak` was always 0).
  it('KILL: holds the peak marker statically after a value drop, instead of vanishing (MOR-1252 static hold)', () => {
    const { restore } = mockReducedMotion(true);
    try {
      const { target, state } = mountReactive({ value: 20 });
      flushSync();
      // At mount the peak is freshly captured at the current value — no gap
      // yet, so no marker (unchanged from before).
      expect(peakLineCount(target)).toBe(0);

      // A drop must LATCH the prior peak, not erase it: the marker appears
      // and holds at the old high-water mark rather than tracking the bar
      // down to 0. A mutant reverting to the old
      // `peakSegs = smoother.value` behavior collapses the gap to 0 and
      // this assertion fails.
      state.value = 0;
      flushSync();
      expect(peakLineCount(target)).toBe(1);
    } finally {
      restore();
    }
  });

  it('KILL: does not move the held peak marker when fed a further-lower value (true static hold, not a slow follow)', () => {
    const { restore } = mockReducedMotion(true);
    try {
      const { target, state } = mountReactive({ value: 20 });
      flushSync();

      state.value = 0;
      flushSync();
      const firstLine = target.querySelector('line[stroke-width="2"]');
      const xAfterFirstDrop = firstLine?.getAttribute('x1');
      expect(xAfterFirstDrop).toBeTruthy();

      // A further, even-lower value within the same hold window must NOT
      // move the latch — a mutant that keeps recomputing the peak as some
      // function of the live value (rather than truly holding it) would
      // shift the marker here.
      state.value = -30;
      flushSync();
      const secondLine = target.querySelector('line[stroke-width="2"]');
      expect(secondLine?.getAttribute('x1')).toBe(xAfterFirstDrop);
    } finally {
      restore();
    }
  });

  it('KILL: resets the held peak instantly (no glide, no scheduled frames) once the hold window elapses', () => {
    const { restore } = mockReducedMotion(true);
    vi.useFakeTimers();
    vi.setSystemTime(0);
    try {
      const { target, state } = mountReactive({ value: 20 });
      flushSync();

      state.value = 0;
      flushSync();
      expect(peakLineCount(target)).toBe(1);
      rafSpy.mockClear();

      // Advance well past the 1s hold window with NO new sample arriving.
      // The static-hold design is event-driven (computed on the next real
      // update), not a ticking reset — nothing should fire on its own, and
      // no rAF/interval should ever be scheduled under reduced motion.
      vi.advanceTimersByTime(1500);
      expect(peakLineCount(target)).toBe(1); // still held — no timer reset it
      expect(rafSpy).not.toHaveBeenCalled();

      // The next genuine sample after expiry resets in a single synchronous
      // jump: the marker collapses back onto the live bar immediately
      // (peakSegs re-seats to the new current value), with no intermediate
      // decaying frame ever rendered.
      state.value = -20; // distinct from the previous value, still well below the old peak
      flushSync();
      expect(peakLineCount(target)).toBe(0); // reset landed instantly
      expect(rafSpy).not.toHaveBeenCalled(); // reset was computed, not animated
    } finally {
      vi.useRealTimers();
      restore();
    }
  });

  // J2 (verifier finding, MOR-1252 review): the reduce branch reads AND
  // writes peakSegs/peakTime, so without untrack() it depends on its own
  // writes and self-invalidates — it only converged incidentally (the
  // re-seat is idempotent and `||` short-circuits). The verifier's Z5
  // mutant (a step-glide reset instead of an instant jump) demonstrated
  // ~140 synchronous effect passes inside a single flush before landing on
  // the same end state, which is why a *bound* on this effect's pass count
  // is the cheap regression pin — not just its converged output.
  //
  // `performance.now()` is called only from this effect while reduced
  // motion holds (the smoother's own rAF-driven call site never runs under
  // reduce, and the non-reduce branch is dead code on this path), so its
  // call count is a precise, direct proxy for how many times the effect
  // body actually executed for one external update.
  //
  // A drop (current < peakSegs, within the hold window) never writes, so it
  // cannot discriminate a missing untrack() — measured empirically at
  // exactly 1 call with or without the wrap, since nothing invalidates a
  // dependency that was never written. A RISE (current >= peakSegs, the
  // write-back path) is what discriminates: measured empirically at
  // exactly 1 call with untrack() correctly scoping the read/write, vs 2
  // without it (the effect re-runs once more after writing peakSegs to a
  // genuinely new value, before the idempotent second pass settles) —
  // proving this effect's dependency set no longer includes its own
  // writes.
  it('KILL J2: the reduce-branch peak effect does not self-invalidate on a new-peak write (bounded performance.now() calls)', () => {
    const { restore } = mockReducedMotion(true);
    const nowSpy = vi.spyOn(performance, 'now');
    try {
      const { state } = mountReactive({ value: 20 });
      flushSync();
      nowSpy.mockClear();

      // Drop: no write occurs (current < peakSegs, hold window not
      // expired) — sanity check that this path stays a single read, not a
      // kill signal on its own.
      state.value = 0;
      flushSync();
      expect(nowSpy.mock.calls.length).toBe(1);

      // Rise: current >= peakSegs, so this DOES write peakSegs/peakTime —
      // the actual kill signal. Exactly 1 call proves the effect ran
      // exactly once; a missing untrack() measures 2 (see comment above).
      nowSpy.mockClear();
      state.value = 40;
      flushSync();
      expect(nowSpy.mock.calls.length).toBe(1);
    } finally {
      restore();
    }
  });
});

describe('LinearSMeter — runtime prefers-reduced-motion flips (MOR-1233 fix cycle 1, F1/F2)', () => {
  it('holds a pending high sample when reduced motion turns ON before its first frame', () => {
    const { setMatches, restore } = mockReducedMotion(false);
    try {
      const { target, state } = mountReactive({ value: 20 });
      flushSync();

      setMatches(true);
      state.value = 0;
      flushSync();

      expect(peakLineCount(target)).toBe(1);
      expect(rafSpy).toHaveBeenCalledTimes(2);
      expect(cafSpy).toHaveBeenCalledTimes(2);
    } finally {
      restore();
    }
  });

  it('KILL F1: stops both live loops when reduced motion turns ON mid-session', () => {
    const { setMatches, restore } = mockReducedMotion(false);
    try {
      mountReactive({ value: 20 });
      flushSync();
      rafSpy.mockClear();
      cafSpy.mockClear();

      // OS preference flips to "reduce" while both loops (ballistics +
      // peak-hold) are already scheduled.
      setMatches(true);

      // Both loops must be torn down independently — exactly one
      // cancelAnimationFrame per loop (2 total). toHaveBeenCalled() alone
      // is satisfied by either loop cancelling on its own, so a mutant that
      // severs just one loop's cancel branch (verifier N6/N8) would survive
      // undetected; toHaveBeenCalledTimes(2) requires both.
      expect(cafSpy).toHaveBeenCalledTimes(2);
      expect(rafSpy).not.toHaveBeenCalled();
    } finally {
      restore();
    }
  });

  it('KILL F2: resumes both loops when reduced motion turns OFF mid-session', () => {
    const { setMatches, restore } = mockReducedMotion(true);
    try {
      mountReactive({ value: 20 });
      flushSync();
      expect(rafSpy).not.toHaveBeenCalled(); // nothing scheduled at mount

      // OS preference clears while mounted — both loops must (re)start
      // independently: exactly one requestAnimationFrame per loop (2
      // total). toHaveBeenCalled() alone would still pass if only one loop
      // resumed (verifier N6/N8); toHaveBeenCalledTimes(2) requires both.
      setMatches(false);

      expect(rafSpy).toHaveBeenCalledTimes(2);
    } finally {
      restore();
    }
  });

  it('detaches all reduced-motion change listeners on unmount — no leak', () => {
    const { listenerCount, restore } = mockReducedMotion(false);
    try {
      const { component } = mountReactive({ value: 20 });
      flushSync();
      expect(listenerCount()).toBe(1);

      unmount(component);
      components = components.filter((c) => c !== component);
      expect(listenerCount()).toBe(0);
    } finally {
      restore();
    }
  });
});

function frameClock(initiallyHidden = false) {
  let hidden = initiallyHidden;
  let nextId = 0;
  const frames = new Map<number, FrameRequestCallback>();
  vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden);
  vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => hidden ? 'hidden' : 'visible');
  const request = vi.spyOn(window, 'requestAnimationFrame').mockImplementation((callback) => {
    frames.set(++nextId, callback);
    return nextId;
  });
  vi.spyOn(window, 'cancelAnimationFrame').mockImplementation((id) => { frames.delete(id); });
  return {
    frames, request,
    visibility(value: boolean) {
      hidden = value;
      document.dispatchEvent(new Event('visibilitychange'));
    },
    flush(now = 16) {
      const pending = [...frames.entries()];
      for (const [id, callback] of pending) {
        if (!frames.delete(id)) continue;
        callback(now);
      }
      flushSync();
    },
  };
}

function motionQuery() {
  let matches = false;
  const listeners = new Set<() => void>();
  const read = vi.fn(() => matches);
  const query = {
    get matches() { return read(); },
    addEventListener: (_: string, callback: () => void) => { listeners.add(callback); },
    removeEventListener: (_: string, callback: () => void) => { listeners.delete(callback); },
  } as unknown as MediaQueryList;
  const matchMedia = vi.fn().mockReturnValue(query);
  vi.stubGlobal('matchMedia', matchMedia);
  return {
    read, matchMedia, listeners,
    change(value: boolean) {
      matches = value;
      for (const callback of [...listeners]) callback();
      flushSync();
    },
  };
}

afterEach(() => { vi.unstubAllGlobals(); });

describe('MOR-2551 shared rendering clock', () => {
  it('cancels an in-flight draw while hidden and resumes with only the latest intake state', () => {
    const clock = frameClock();
    let latest = 1;
    const painted: number[] = [];
    const scheduler = new ScopeRenderScheduler(() => { painted.push(latest); });
    try {
      scheduler.wake();
      expect(clock.frames.size).toBe(1);
      clock.visibility(true);
      expect(clock.frames.size).toBe(0);
      const requests = clock.request.mock.calls.length;
      for (latest = 2; latest < 20; latest += 1) scheduler.wake();
      latest = 20;
      expect(clock.request).toHaveBeenCalledTimes(requests);
      expect(painted).toEqual([]);
      clock.visibility(false);
      expect(clock.frames.size).toBe(1);
      clock.flush();
      expect(painted).toEqual([20]);
      expect(clock.frames.size).toBe(0);
    } finally { scheduler.dispose(); }
  });

  it('retains a hidden-start wake and removes cancelled/disposed work before resuming', () => {
    const clock = frameClock(true);
    expect(document.hidden).toBe(true);
    expect(document.visibilityState).toBe('hidden');
    expect(clock.request).not.toHaveBeenCalled();
    const paint = vi.fn();
    const disposedPaint = vi.fn();
    const cancelledPaint = vi.fn();
    const scheduler = new ScopeRenderScheduler(paint);
    const disposed = new ScopeRenderScheduler(disposedPaint);
    const cancelled = browserRenderTiming.requestFrame(cancelledPaint);
    try {
      scheduler.wake();
      disposed.wake();
      expect(clock.request).not.toHaveBeenCalled();
      browserRenderTiming.cancelFrame(cancelled);
      disposed.dispose();
      clock.visibility(false);
      expect(clock.frames.size).toBe(1);
      clock.flush();
      expect(paint).toHaveBeenCalledTimes(1);
      expect(disposedPaint).not.toHaveBeenCalled();
      expect(cancelledPaint).not.toHaveBeenCalled();
      expect(clock.frames.size).toBe(0);
    } finally {
      browserRenderTiming.cancelFrame(cancelled);
      scheduler.dispose();
      disposed.dispose();
    }
  });

  it('pauses the mounted meter loops, including afterglow, and cleans up while hidden', () => {
    const clock = frameClock();
    motionQuery();
    vi.spyOn(performance, 'now').mockReturnValue(0);
    const { state, component } = mountReactive({ value: 20 });
    expect(clock.frames.size).toBe(2);
    clock.flush(100);
    state.value = -30;
    flushSync();
    expect(clock.frames.size).toBe(3);
    clock.visibility(true);
    expect(clock.frames.size).toBe(0);
    const requests = clock.request.mock.calls.length;
    state.value = -10;
    flushSync();
    expect(clock.request).toHaveBeenCalledTimes(requests);
    clock.visibility(false);
    expect(clock.frames.size).toBeGreaterThan(0);
    clock.flush(1000);
    clock.visibility(true);
    unmount(component);
    components = components.filter((mounted) => mounted !== component);
    clock.visibility(false);
    expect(clock.frames.size).toBe(0);
  });

  it('pauses a self-rescheduling animation and uses the target updated while hidden', () => {
    const clock = frameClock();
    const query = motionQuery();
    const smoother = createSmoother();
    vi.spyOn(performance, 'now').mockReturnValue(0);
    try {
      smoother.update(1);
      smoother.start();
      clock.flush(16);
      const before = smoother.value;
      expect(before).toBeGreaterThan(0);
      clock.visibility(true);
      expect(clock.frames.size).toBe(0);
      smoother.update(100);
      expect(smoother.value).toBe(before);
      const requests = clock.request.mock.calls.length;
      clock.flush(500);
      expect(clock.request).toHaveBeenCalledTimes(requests);
      clock.visibility(false);
      clock.flush(1000);
      expect(smoother.value).toBeGreaterThan(1);
      query.change(true);
      expect(smoother.value).toBe(100);
      expect(clock.frames.size).toBe(0);
    } finally { smoother.stop(); }
  });
});

it('reads reduced motion once for shared consumers and reacts to a query change', () => {
  const query = motionQuery();
  const first = vi.fn();
  const second = vi.fn();
  const stopFirst = onReducedMotionChange(first);
  const stopSecond = onReducedMotionChange(second);
  const observed: boolean[] = [];
  const stopReactive = $effect.root(() => {
    $effect(() => { observed.push(prefersReducedMotion()); });
  });
  flushSync();
  try {
    expect(observed).toEqual([false]);
    for (let frame = 0; frame < 100; frame += 1) expect(prefersReducedMotion()).toBe(false);
    expect(query.matchMedia).toHaveBeenCalledTimes(1);
    expect(query.read).toHaveBeenCalledTimes(1);
    expect(query.listeners.size).toBe(1);
    query.change(true);
    expect(observed).toEqual([false, true]);
    for (let frame = 0; frame < 100; frame += 1) expect(prefersReducedMotion()).toBe(true);
    expect(query.matchMedia).toHaveBeenCalledTimes(1);
    expect(query.read).toHaveBeenCalledTimes(2);
    expect(first).toHaveBeenCalledWith(true);
    expect(second).toHaveBeenCalledWith(true);
    stopFirst();
    query.change(false);
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenLastCalledWith(false);
  } finally { stopReactive(); stopFirst(); stopSecond(); }
  expect(query.listeners.size).toBe(0);
});

it('keeps a surviving reactive reader on the shared state across subscriber turnover (MOR-2551 P2a)', () => {
  const query = motionQuery();
  const observed: boolean[] = [];
  const stopReactive = $effect.root(() => {
    $effect(() => { observed.push(prefersReducedMotion()); });
  });
  flushSync();
  try {
    expect(observed).toEqual([false]);

    const stopFirst = onReducedMotionChange(() => {});
    // The last callback subscriber goes away while the reactive reader above
    // survives: only the native listener is removed, the shared state stays.
    stopFirst();
    expect(query.listeners.size).toBe(0);

    // Re-subscribing must reuse the same query and state — not strand the
    // surviving reader on a discarded object.
    const seen: boolean[] = [];
    const stopSecond = onReducedMotionChange((reduced) => { seen.push(reduced); });
    try {
      expect(query.matchMedia).toHaveBeenCalledTimes(1);
      query.change(true);
      expect(prefersReducedMotion()).toBe(true);
      expect(seen).toEqual([true]);
      expect(observed).toEqual([false, true]);
    } finally {
      stopSecond();
    }
  } finally {
    stopReactive();
  }
  expect(query.listeners.size).toBe(0);
});

it('reads reduced motion through a $derived after a detached spell without writing state (MOR-2551 P2c)', () => {
  const query = motionQuery();
  // Every callback subscriber has left, so the native listener is detached...
  onReducedMotionChange(() => {})();
  expect(query.listeners.size).toBe(0);
  // ...and the OS preference changes while nobody is listening.
  query.change(true);

  // A template or $derived that reads the preference re-attaches the listener
  // (LinearSMeter reads it through `afterglowFraction`). That read used to
  // resync the shared $state, which Svelte rejects from a derived or template
  // expression: state_unsafe_mutation. No leaked subscriber hides it here.
  const observed: boolean[] = [];
  let read: () => boolean = () => { throw new Error('reactive reader not mounted'); };
  const stopReactive = $effect.root(() => {
    const reduced = $derived(prefersReducedMotion());
    read = () => reduced;
    $effect(() => { observed.push(reduced); });
  });
  try {
    expect(read()).toBe(true);
    flushSync();
    expect(observed).toEqual([true]);
    expect(query.listeners.size).toBe(1);

    // The preference returns to the stale shared value: the readers that saw
    // the live value must still re-run, and later changes keep arriving.
    query.change(false);
    expect(observed).toEqual([true, false]);
    expect(read()).toBe(false);
    query.change(true);
    expect(observed).toEqual([true, false, true]);
    expect(read()).toBe(true);
  } finally {
    stopReactive();
    onReducedMotionChange(() => {})();
  }
  expect(query.listeners.size).toBe(0);
});
