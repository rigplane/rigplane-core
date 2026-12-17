import { writeFile } from 'node:fs/promises';
import { expect, type Page, type TestInfo } from '@playwright/test';
import { awaitRenderPipeline, clickPanorama } from './panorama-ready';
import type { ScopePassbandDiagnostics } from '../../../src/lib/runtime/adapters/scope-passband-display';
import { parseCurrentScopeFrame } from '../../../src/lib/runtime/scope-frame';

interface PassbandSample {
  t: number;
  /** 'frame': an animation frame ran; 'dom': the panel's DOM changed. */
  kind: 'frame' | 'dom';
  overlay: boolean;
  gates: ScopePassbandDiagnostics | null;
  state: string | null;
}

declare global {
  interface Window {
    passbandSamples: PassbandSample[];
    passbandZoomClicks: number[];
    stopPassbandSampler: () => void;
    /** Page-clock arrival of every binary message of the scope socket (MOR-5192). */
    scopeFrameArrivals: number[];
    panoramaSocketEvents: Array<{ t: number; path: string; event: 'open' | 'close'; code?: number; wasClean?: boolean }>;
  }
}

/**
 * Records the passband overlay's presence from two independent triggers:
 * every animation frame (what the operator could see) and every DOM change
 * under the document (what the page did). MOR-4214: the first alone made the
 * probe a measure of the host. Under software WebGL on a loaded runner the
 * page can go seconds without producing a frame, and a frame-only sampler
 * then reported "samples do not cover the interval" for a page that was
 * simply not painting. A DOM-driven record is made at the moment of each
 * change whatever the frame rate, so a missing sample means "nothing
 * changed", never "the sampler was not running".
 */
export async function installSampler(page: import('@playwright/test').Page): Promise<void> {
  await page.addInitScript(() => {
    window.passbandSamples = [];
    window.passbandZoomClicks = [];
    // Use the page's sample clock at the click, after Playwright's actionability waits.
    const recordZoomClick = (event: MouseEvent) => {
      if (event.target instanceof Element && event.target.closest('[data-testid="scope-zoom-in"]')) {
        window.passbandZoomClicks.push(performance.now());
      }
    };
    document.addEventListener('click', recordZoomClick, true);
    // MOR-5192: scope frames as the transport saw them, not as the page
    // reports them. One binary message is one scope frame on the simulator.
    // The listener is registered in the constructor, so it runs before the
    // product's own inside the same `message` dispatch: an arrival is on
    // record before any sample the frame's processing can produce.
    window.scopeFrameArrivals = [];
    window.panoramaSocketEvents = [];
    const NativeWebSocket = window.WebSocket;
    window.WebSocket = class extends NativeWebSocket {
      constructor(url: string | URL, protocols?: string | string[]) {
        super(url, protocols);
        const path = new URL(String(url), window.location.href).pathname;
        if (path === '/api/v1/ws' || path === '/api/v1/scope') {
          this.addEventListener('open', () => {
            window.panoramaSocketEvents.push({ t: performance.now(), path, event: 'open' });
            window.panoramaSocketEvents = window.panoramaSocketEvents.slice(-100);
          });
          this.addEventListener('close', (event: CloseEvent) => {
            window.panoramaSocketEvents.push({ t: performance.now(), path, event: 'close', code: event.code, wasClean: event.wasClean });
            window.panoramaSocketEvents = window.panoramaSocketEvents.slice(-100);
          });
        }
        if (!String(url).endsWith('/api/v1/scope')) return;
        this.addEventListener('message', (event: MessageEvent) => {
          if (typeof event.data !== 'string') window.scopeFrameArrivals.push(performance.now());
        });
      }
    };
    const snapshot = (kind: 'frame' | 'dom') => {
      const panel = document.querySelector('.spectrum-panel');
      const overlay = panel?.querySelector('.waterfall-content .passband-overlay');
      const gatesRaw = panel?.getAttribute('data-passband-gates');
      const sample: PassbandSample = {
        t: performance.now(),
        kind,
        overlay: overlay instanceof HTMLElement && overlay.getBoundingClientRect().width > 0,
        gates: gatesRaw ? JSON.parse(gatesRaw) as ScopePassbandDiagnostics : null,
        state: panel?.getAttribute('data-passband-state') ?? null,
      };
      // A DOM record that repeats the previous state adds nothing.
      const last = window.passbandSamples.at(-1);
      if (kind === 'dom' && last && last.overlay === sample.overlay && last.state === sample.state
        && JSON.stringify(last.gates) === JSON.stringify(sample.gates)) return;
      window.passbandSamples.push(sample);
    };
    let frame: number;
    const loop = () => {
      snapshot('frame');
      frame = requestAnimationFrame(loop);
    };
    frame = requestAnimationFrame(loop);
    const observer = new MutationObserver(() => snapshot('dom'));
    observer.observe(document, {
      subtree: true, childList: true, attributes: true,
    });
    window.stopPassbandSampler = () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      document.removeEventListener('click', recordZoomClick, true);
    };
  });
}

/** Cancel the queued frame and disconnect DOM sampling before measuring renderer work. */
export async function stopSampler(page: import('@playwright/test').Page): Promise<void> {
  await page.evaluate(() => window.stopPassbandSampler());
}

interface Gap {
  startMs: number;
  /** Animation frames that ran with the overlay absent (what could be seen). */
  frames: number;
  durationMs: number;
  /** Gate JSON at the last good sample and the first bad one. */
  before: ScopePassbandDiagnostics | null;
  atDrop: ScopePassbandDiagnostics | null;
  stateAtDrop: string | null;
}

/** A DOM recovery does not close a painted setup outage; require the target mode on both. */
export function passbandProbeReady(samples: PassbandSample[], frameMode: number): boolean {
  const ready = (sample: PassbandSample | undefined) => sample?.overlay === true
    && sample.gates?.tupleState === 'current'
    && (frameMode === 0 || sample.gates.proportional === true)
    && sample.gates.tupleFrameMode === frameMode;
  return ready(samples.at(-1)) && ready(samples.filter(sample => sample.kind === 'frame').at(-1));
}

export async function expectPassbandProbeReady(
  page: import('@playwright/test').Page, frameMode: number,
): Promise<void> {
  await awaitRenderPipeline(page);
  await expect.poll(async () => passbandProbeReady(await page.evaluate(() => {
    const painted = window.passbandSamples.filter(sample => sample.kind === 'frame').at(-1);
    const latest = window.passbandSamples.at(-1);
    return [painted, latest].filter(sample => sample !== undefined);
  }), frameMode), { timeout: 30_000 }).toBe(true);
}

/**
 * The product's own declaration that the scope is not live: the passband
 * tuple is suspended for `frame-unavailable` (no frame for
 * SCOPE_FRAME_SILENCE_MS). Such a sample is "scope not live" for the
 * continuity oracle — the same class as a cleared sample plane — and is
 * excluded only under `frameUnavailableNotRestored` below.
 */
export function scopeNotLive(sample: PassbandSample): boolean {
  return sample.gates?.tupleState === 'unknown' && sample.gates.tupleReason === 'frame-unavailable';
}

/** The last sample before the window describes its initial state until the next sample. */
export function missingLivePassband(samples: PassbandSample[], fromT: number, toT: number): PassbandSample | undefined {
  const first = samples.findIndex(sample => sample.t >= fromT);
  const start = first === -1 ? samples.length - 1
    : samples[first]?.t === fromT ? first : Math.max(0, first - 1);
  return samples.find((sample, index) => index >= start && sample.t <= toT
    && !sample.overlay && sample.gates?.spanPositive !== false && !scopeNotLive(sample));
}

/**
 * MOR-5192: the condition under which `missingLivePassband` may overlook a
 * `frame-unavailable` sample. A suspension — inside [fromT, toT], or still
 * holding when the window opens — must end at the very next sample that is
 * not itself suspended, with the overlay present, and it may not outlive a
 * scope frame: `frameArrivals` (`scopeFrameArrivals`) are the arrivals of
 * every binary message of the scope socket on the samples' own clock,
 * recorded before the product reads the message, and the page resumes the
 * tuple on the frame it reads. A sample still suspended after one is a
 * frame the page did not resume on, whatever a later recovery shows; so is,
 * under sparse sampling, a first recovered sample that follows more than one
 * arrival, which no sample shows the tuple resumed on the first of.
 * Returns the sample that proves either; `undefined` when every suspension
 * was restored on the scope frame after it.
 */
export function frameUnavailableNotRestored(
  samples: PassbandSample[], fromT: number, toT: number, frameArrivals: readonly number[],
): PassbandSample | undefined {
  const first = samples.findIndex(sample => sample.t >= fromT);
  // The sample before the window describes the state entering it; nothing earlier is read.
  const from = first === -1 ? samples.length - 1 : Math.max(0, first - 1);
  let suspended: PassbandSample | undefined;
  for (const sample of samples.slice(Math.max(0, from))) {
    if (sample.t > toT) break;
    if (scopeNotLive(sample) && !sample.overlay) {
      suspended ??= sample;
      // A frame arrived after the suspension was declared and before this sample: not restored on it.
      if (frameArrivals.some(arrival => arrival > suspended!.t && arrival < sample.t)) return sample;
      continue;
    }
    if (suspended === undefined) continue;
    if (!sample.overlay) return suspended;
    // Sparse sampling: more than one frame arrived before the first recovered sample, so no sample shows the
    // tuple resumed on the frame after the suspension. It outlived one, whatever this recovery shows.
    if (frameArrivals.filter(arrival => arrival > suspended!.t && arrival < sample.t).length > 1) return suspended;
    suspended = undefined;
  }
  return suspended;
}

/**
 * The scope-frame arrivals the page recorded, for `frameArrivals` above.
 * `parsedFrames` is the count the test process parsed on the same socket
 * (`watchScopeFrames`), read before this call: the page, whose listener
 * runs first, has seen every message the test process has.
 */
export async function scopeFrameArrivals(page: import('@playwright/test').Page, parsedFrames: number): Promise<number[]> {
  const arrivals = await page.evaluate(() => window.scopeFrameArrivals);
  if (arrivals.length < parsedFrames) {
    throw new Error(`the page saw ${arrivals.length} scope frames at the socket, fewer than the ${parsedFrames} the test parsed`);
  }
  return arrivals;
}

/**
 * Runs of absent overlay inside [fromT, toT], plus the gate diff at each
 * drop. The page is in the state of the last sample before the window until
 * something changes, so no sample needs to land inside the window for the
 * interval to be covered.
 *
 * Only painted frames are evidence of what an operator saw. A run opens at the
 * first absent sample (frame or DOM) and `frames` counts the absent frames in
 * it. A run a frame has seen (`frames > 0`) is closed only by a frame that
 * shows the overlay, so a DOM-only restoration between two absent frames does
 * not split one outage. A run no frame has seen (`frames === 0`) is closed by
 * the first sample that shows the overlay, so an unpainted hole never merges
 * into, or hides, a later painted outage. `paintedOutages` keeps the runs a
 * frame saw.
 *
 * A run still open when the window starts (absent in the last sample before
 * it, or a painted outage a DOM restoration has not yet closed) continues
 * into the window as a gap starting at the window start, keeping the painted
 * frames already counted.
 */
export function passbandGaps(samples: PassbandSample[], fromT: number, toT: number): Gap[] {
  if (!samples.some((sample) => sample.t < fromT)) {
    throw new Error('Passband sampler recorded nothing before the stimulus interval');
  }
  const gaps: Gap[] = [];
  let run: Gap | null = null;
  let lastGood: PassbandSample | null = null;
  let entered = false;
  for (const sample of samples) {
    if (sample.t > toT) break;
    if (!entered && sample.t >= fromT) {
      entered = true;
      if (run !== null) {
        // Annotation required: without it the clone's flow type derives from
        // `run` while `run`'s does from the clone (TS7022), and the spread
        // in the next statement then reports TS2698 on TS 5.9.
        const carried: Gap = run;
        run = { ...carried, startMs: fromT, durationMs: 0 };
        gaps.push(run);
      }
    }
    if (sample.overlay) {
      if (run) {
        run.durationMs = sample.t - run.startMs;
        if (sample.kind === 'frame' || run.frames === 0) run = null;
      }
      lastGood = sample;
      continue;
    }
    if (run === null) {
      run = {
        startMs: sample.t, frames: 0, durationMs: 0,
        before: lastGood?.gates ?? null, atDrop: sample.gates, stateAtDrop: sample.state,
      };
      if (entered) gaps.push(run);
    }
    if (sample.kind === 'frame') run.frames += 1;
    run.durationMs = sample.t - run.startMs;
  }
  if (!entered && run !== null) gaps.push({ ...run, startMs: fromT, durationMs: 0 });
  return gaps;
}

const MAX_DUMP_SAMPLES = 300;
const MAX_DUMP_GAPS = 100;

interface PassbandDumpContext {
  actionTimes?: readonly number[];
  arrivals?: readonly number[];
}

export function readPassbandTrace(page: Page) {
  return page.evaluate(() => ({ samples: window.passbandSamples, zoomClicks: window.passbandZoomClicks }));
}

export async function readPassbandFailureDiagnostics(page: Page) {
  const dump = await page.evaluate(({ samplesLimit, historyLimit }) => {
    const samples = window.passbandSamples ?? [];
    const stateHistory = samples.filter((sample, index) => {
      const previous = samples[index - 1];
      return !previous || previous.state !== sample.state
        || previous.gates?.tupleReason !== sample.gates?.tupleReason;
    });
    const panel = document.querySelector('.spectrum-panel');
    return {
      atMs: performance.now(),
      state: panel?.getAttribute('data-passband-state') ?? null,
      gatesRaw: panel?.getAttribute('data-passband-gates') ?? null,
      sampleCount: samples.length,
      samples: samples.slice(-samplesLimit),
      stateHistoryCount: stateHistory.length,
      stateHistory: stateHistory.slice(-historyLimit),
      socketEvents: window.panoramaSocketEvents ?? [],
    };
  }, { samplesLimit: MAX_DUMP_SAMPLES, historyLimit: MAX_DUMP_GAPS });
  const { gatesRaw, ...rest } = dump;
  return { ...rest, gates: readPassbandDiagnostics(gatesRaw) };
}

export function passbandFailureDump(
  samples: PassbandSample[], gaps: Gap[] | null, fromT: number, toT: number,
  { actionTimes = [fromT], arrivals }: PassbandDumpContext = {},
) {
  const windows = actionTimes.map(actionT => ({ actionT, startT: actionT - 500, endT: actionT + 1000 }));
  const inWindow = (t: number) => windows.some(({ startT, endT }) => t >= startT && t <= endT);
  const windowSamples = samples.filter(({ t }) => inWindow(t));
  const windowArrivals = arrivals?.filter(inWindow);
  return {
    fromT, toT, windows,
    samples: windowSamples.slice(0, MAX_DUMP_SAMPLES),
    sampleCount: windowSamples.length,
    gaps: gaps?.slice(0, MAX_DUMP_GAPS) ?? null,
    gapCount: gaps?.length ?? null,
    arrivals: windowArrivals?.slice(0, MAX_DUMP_SAMPLES),
    arrivalCount: windowArrivals?.length,
  };
}

export async function checkPassbandWithFailureDump(
  info: TestInfo, { samples, zoomClicks }: Awaited<ReturnType<typeof readPassbandTrace>>,
  fromT: number, toT: number, check: (gaps: Gap[]) => void, arrivals?: readonly number[],
): Promise<void> {
  let gaps: Gap[] | null = null;
  try {
    gaps = passbandGaps(samples, fromT, toT);
    check(gaps);
  } catch (error) {
    try {
      const clicks = zoomClicks.filter(t => t >= fromT && t <= toT);
      const dump = passbandFailureDump(samples, gaps, fromT, toT, {
        actionTimes: clicks.length ? clicks : [fromT], arrivals,
      });
      const path = info.outputPath('passband-gap-failure.json');
      await writeFile(path, JSON.stringify(dump, null, 2));
    } catch (dumpError) {
      console.warn('Could not write passband-gap-failure.json', dumpError);
    }
    throw error;
  }
}

/** Gaps an operator could have seen (at least one painted absent frame) longer than `minMs`. */
export function paintedOutages(gaps: Gap[], minMs: number): Gap[] {
  return gaps.filter((gap) => gap.frames > 0 && gap.durationMs > minMs);
}

export function gateDiff(gap: Gap): Record<string, unknown> {
  const diff: Record<string, unknown> = {};
  if (!gap.before || !gap.atDrop) return diff;
  for (const key of (Object.keys(gap.atDrop) as Array<keyof ScopePassbandDiagnostics>)) {
    if (JSON.stringify(gap.before[key]) !== JSON.stringify(gap.atDrop[key])) {
      diff[key] = { before: gap.before[key], at: gap.atDrop[key] };
    }
  }
  return diff;
}

/**
 * Bring the simulator into a state where the passband overlay can draw at
 * all: the harness models CI-V 1A 03 (filter width) and 14 07/08 (PBT), but
 * the tuple's evidence chain needs a confirmed mode+filter+width set first
 * (same setup as panorama-zoom-fix.spec.ts's passband spec). Dumps the last
 * gate sample when the overlay never appears, so a setup failure names the
 * missing leg instead of a bare timeout.
 */
export async function settlePassband(page: import('@playwright/test').Page, port: number): Promise<void> {
  const radioState = async () => (await (await page.request.get(`http://127.0.0.1:${port}/api/v1/state`)).json()) as {
    main?: { freqHz?: number; mode?: string; filterWidth?: number };
  };
  await expect.poll(async () => (await radioState()).main?.filterWidth, { timeout: 30_000 }).toBe(2400);
  await clickPanorama(page, page.locator('[data-testid="standard-mode-LSB"]').getByRole('radio'));
  await page.locator('[data-testid="filter-width"] input[type=range]').fill('3000');
  await expect.poll(radioState).toMatchObject({ main: { mode: 'LSB', filterWidth: 3000 } });
  const overlay = page.locator('.waterfall-content .passband-overlay');
  try {
    await expect(overlay).toBeVisible({ timeout: 30_000 });
  } catch (error) {
    const last = await page.evaluate(() => window.passbandSamples.at(-1) ?? null);
    console.log(`[passband-setup] overlay never appeared; last sample: ${JSON.stringify(last)}`);
    throw error;
  }
}


/** A no-op control cannot establish overlay continuity during a stimulus. */
export function requireProbeStimulus(before: number, after: number, direction: 'up' | 'down'): void {
  if (!Number.isFinite(before) || !Number.isFinite(after)
    || (direction === 'up' ? after <= before : after >= before)) {
    throw new Error('Passband stimulus did not advance');
  }
}

export function readPassbandDiagnostics(raw: string | null): ScopePassbandDiagnostics | null {
  return raw === null ? null : JSON.parse(raw) as ScopePassbandDiagnostics;
}

/**
 * Follow mode after a retune (MOR-4214): poll until the displayed window
 * centres on the radio's CURRENT frequency. Both legs are live producers —
 * the HTTP state moves with every in-flight drag write while the frame
 * stream re-centres a beat after the last one — so the comparison samples
 * both inside the one poll. A frequency captured once pins an intermediate
 * drag step the radio has already moved past: quick-frontend-e2e run
 * 44878602539 captured 14.273 MHz mid-gesture while the settled retune was
 * 14.280 MHz, and the frames correctly centred on 14.280 MHz, so the poll
 * against the stale capture timed out.
 */
export async function expectFollowWindowOnVfo(
  frames: Array<{ view: number[] }>,
  readRadioFreqHz: () => Promise<number>,
  movedFromHz: number,
): Promise<void> {
  await expect.poll(async () => {
    const freqHz = await readRadioFreqHz();
    const view = frames.at(-1)?.view;
    return freqHz !== movedFromHz && view !== undefined
      && (view[0]! + view[1]!) / 2 === freqHz;
  }).toBe(true);
}

export function watchScopeFrames(page: import('@playwright/test').Page) {
  const frames: Array<{ view: number[]; pixels: boolean; receivedAt: number }> = [];
  page.on('websocket', (socket) => {
    if (!socket.url().endsWith('/api/v1/scope')) return;
    socket.on('framereceived', ({ payload }) => {
      if (typeof payload === 'string') return;
      const buffer = Uint8Array.from(payload).buffer;
      const parsed = parseCurrentScopeFrame(buffer, { source: 'radio', sourceId: 'radio', epoch: 0 });
      if (parsed.ok) frames.push({ view: [parsed.frame.viewStartHz, parsed.frame.viewEndHz],
        pixels: parsed.frame.pixels?.some((value) => value > 0) === true, receivedAt: performance.now() });
    });
  });
  return frames;
}

