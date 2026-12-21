import { expect, type Page } from '@playwright/test';
import type { ScopePassbandDiagnostics } from '../../../src/lib/runtime/adapters/scope-passband-display';

/** The two legs of the producer's diagnostic document that move the spectrum renderer's static keys. */
export type PassbandTuple = Pick<ScopePassbandDiagnostics, 'tupleState' | 'tupleReason'>;

/**
 * One entry of the ordered log that attributes renderer work to its cause
 * (MOR-5192). A paint is one 2D `fillText`. A passband-state entry is the
 * tuple state the first animation frame after a change found on the panel
 * — the state that frame's spectrum draw consumes. `ScopeRenderScheduler`
 * coalesces every wake inside one animation frame into one paint, and the
 * renderer repaints its cached static layer only when a static key differs
 * from the previous draw's, so a transition no animation frame saw (a
 * suspension and its restore inside one frame) moves no brush and is not an
 * entry. `frame` is the animation frame's own timestamp (the same for every
 * callback of one frame; a paint outside any frame carries `null`): an entry
 * and the paints of its frame land in the same task, so no snapshot can fall
 * between them, and paints of two frames are never one redraw.
 */
export type PanoramaEvent =
  | { kind: 'paint'; t: number; text: string; frame: number | null }
  | { kind: 'passband-state'; t: number; frame: number; from: PassbandTuple | null; to: PassbandTuple };

export interface PanoramaWork {
  raf: number; rafMs: number; texture: number; draw: number; static: number; labels: string[]; events: PanoramaEvent[];
}
declare global { interface Window { panoramaWork: PanoramaWork } }

export async function installPanoramaWorkProbe(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const work: PanoramaWork = { raf: 0, rafMs: 0, texture: 0, draw: 0, static: 0, labels: [], events: [] };
    window.panoramaWork = work;
    // The panel's own document (SpectrumPanel.svelte, `satisfies ScopePassbandDiagnostics`).
    const tuple = (): PassbandTuple | null => {
      const raw = document.querySelector('.spectrum-panel')?.getAttribute('data-passband-gates');
      return raw ? JSON.parse(raw) as ScopePassbandDiagnostics : null;
    };
    let seen: PassbandTuple | null = null;
    let frame: number | null = null;
    const record = (frame: number) => {
      const current = tuple();
      if (current === null || (seen !== null && seen.tupleState === current.tupleState
        && seen.tupleReason === current.tupleReason)) return;
      work.events.push({ kind: 'passband-state', t: performance.now(), frame, from: seen, to: current });
      seen = current;
    };
    const raf = window.requestAnimationFrame.bind(window);
    window.requestAnimationFrame = callback => raf(time => {
      frame = time;
      record(time);
      const start = performance.now(); work.raf++;
      try { callback(time); } finally { frame = null; work.rafMs += performance.now() - start; }
    });
    const gl = WebGL2RenderingContext.prototype;
    const texture = gl.texImage2D, draw = gl.drawArrays;
    gl.texImage2D = function (this: WebGL2RenderingContext, ...args: unknown[]) {
      work.texture++; return Reflect.apply(texture, this, args);
    } as typeof gl.texImage2D;
    gl.drawArrays = function (...args) { work.draw++; return Reflect.apply(draw, this, args); };
    const paint = CanvasRenderingContext2D.prototype.fillText;
    CanvasRenderingContext2D.prototype.fillText = function (...args) {
      if (/^\d+\.\d{3}$/.test(args[0])) {
        if (args[1] === 20) work.labels = [];
        work.labels.push(args[0]);
      }
      work.static++;
      work.events.push({ kind: 'paint', t: performance.now(), text: String(args[0]), frame });
      return Reflect.apply(paint, this, args);
    };
  });
}

type PassbandStateChange = Extract<PanoramaEvent, { kind: 'passband-state' }>;
export type PaintEvent = Extract<PanoramaEvent, { kind: 'paint' }>;

/** The product's own declaration that the scope went silent (`SCOPE_FRAME_SILENCE_MS` without a frame). */
const isSuspension = (event: PassbandStateChange): boolean =>
  event.from?.tupleState !== 'unknown' && event.to.tupleState === 'unknown' && event.to.tupleReason === 'frame-unavailable';
/**
 * Recovery from a frame-unavailable suspension and nothing else: the tuple
 * leaves that `unknown` for any other state. Leaving an `unknown` another
 * reason caused (`retired`, ...) repainted just as much and explains nothing.
 */
const isRestore = (event: PassbandStateChange): boolean =>
  event.from?.tupleState === 'unknown' && event.from.tupleReason === 'frame-unavailable' && event.to.tupleState !== 'unknown';

export interface StaticAxisWork {
  /** Text paints between the two snapshots (`end.static - start.static`). */
  paints: number;
  /** Suspensions and restores an animation frame's draw consumed. */
  suspensions: number;
  restores: number;
  /** State changes a draw consumed that are neither a suspension nor a restore. */
  otherTransitions: Array<{ from: string | null; to: string | null }>;
  /** Maximal runs of paints not separated by a state entry: one static redraw each. */
  redraws: Array<{ texts: string[]; explained: boolean }>;
  /** What the consumed suspensions and restores account for: one axis redraw each. */
  explained: number;
  /** Paints of every redraw no consumed suspension or restore explains, or that is not exactly one axis redraw. */
  unexplained: PaintEvent[];
  summary: string;
}

/**
 * MOR-5192: attributes the text paints between two `panoramaWork` snapshots
 * to the passband-state changes the animation frames in the same interval
 * consumed. `spectrum-renderer.ts` repaints its cached static layer (the
 * frequency axis, `end.labels`) only when a static key changed, and a
 * frame-unavailable suspension and its restore each change `tuneHz` /
 * `passbandHz` / `showTuneIndicator` — so each explains exactly one axis
 * redraw, painted inside the frame that consumed it, and nothing else does.
 * A redraw is the paints of one animation frame. It is explained only when
 * it is exactly one axis redraw, painted by the same animation frame that
 * consumed a suspension or restore; each consumed transition explains at
 * most one redraw, and one whose own frame left the axis unpainted still
 * counts in `explained` and licenses no later frame's paint.
 *
 * Both snapshots are read atomically with their log (one `page.evaluate`),
 * and an entry and its paints share one animation frame (one task), so a
 * redraw and the transition that caused it can never be split by a window
 * edge.
 */
export function staticAxisRedraws(start: PanoramaWork, end: PanoramaWork): StaticAxisWork {
  const axis = end.labels;
  const events = end.events.slice(start.events.length);
  const transitions = events.filter((event): event is PassbandStateChange => event.kind === 'passband-state');
  const suspensions = transitions.filter(isSuspension).length;
  const restores = transitions.filter(isRestore).length;
  const unexplained: PaintEvent[] = [];
  const redraws: Array<{ texts: string[]; explained: boolean }> = [];
  let consumed: PassbandStateChange | undefined;
  let run: PaintEvent[] = [];
  const closeRun = () => {
    if (run.length === 0) return;
    const texts = run.map(paint => paint.text);
    const explained = consumed !== undefined && consumed.frame === run[0]!.frame
      && texts.length === axis.length && texts.every((text, i) => text === axis[i]);
    redraws.push({ texts, explained });
    if (!explained) unexplained.push(...run);
    // One transition explains at most one redraw, matched or not.
    consumed = undefined;
    run = [];
  };
  for (const event of events) {
    if (event.kind === 'paint') {
      if (run.length > 0 && run[0]!.frame !== event.frame) closeRun();
      run.push(event);
      continue;
    }
    closeRun();
    if (isSuspension(event) || isRestore(event)) consumed = event;
  }
  closeRun();
  return {
    paints: end.static - start.static, suspensions, restores,
    otherTransitions: transitions.filter(event => !isSuspension(event) && !isRestore(event))
      .map(event => ({ from: event.from?.tupleState ?? null, to: event.to.tupleState })),
    redraws, unexplained,
    explained: axis.length * (suspensions + restores),
    summary: `${suspensions} suspension(s), ${restores} restore(s), ${redraws.length} redraw(s) of ${axis.length} labels, `
      + `${redraws.filter(redraw => !redraw.explained).length} unexplained`,
  };
}

/** What the page-side drain needs from `window`; a fake satisfies it in unit tests. */
export interface GlDrainWindow {
  document: Pick<Document, 'querySelectorAll'>;
  __journeyGlContexts?: Array<{ canvas: HTMLCanvasElement; finish(): void }>;
  __journeyGlDraws?: number;
  __journeyGlDrawnContexts?: WeakSet<object>;
}

declare global {
  interface Window {
    __journeyGlContexts?: WebGL2RenderingContext[];
    __journeyGlDraws?: number;
    __journeyGlDrawnContexts?: WeakSet<object>;
  }
}

/**
 * Registers every WebGL2 context the page creates and counts every draw call
 * submitted on any of them; call before navigating.
 */
export async function trackWebglContexts(page: Page): Promise<void> {
  await page.addInitScript(() => {
    window.__journeyGlContexts = [];
    window.__journeyGlDraws = 0;
    window.__journeyGlDrawnContexts = new WeakSet();
    const original = HTMLCanvasElement.prototype.getContext;
    HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, ...args: unknown[]) {
      const context = (original as (...a: unknown[]) => unknown).apply(this, args);
      if (typeof WebGL2RenderingContext !== 'undefined' && context instanceof WebGL2RenderingContext
        && !window.__journeyGlContexts!.includes(context)) window.__journeyGlContexts!.push(context);
      return context;
    } as typeof original;
    if (typeof WebGL2RenderingContext !== 'undefined') {
      for (const name of ['drawArrays', 'drawElements'] as const) {
        const draw = WebGL2RenderingContext.prototype[name] as (...a: unknown[]) => void;
        (WebGL2RenderingContext.prototype as unknown as Record<string, unknown>)[name] = function (
          this: WebGL2RenderingContext, ...args: unknown[]
        ) {
          window.__journeyGlDraws = (window.__journeyGlDraws ?? 0) + 1;
          const result = draw.apply(this, args);
          window.__journeyGlDrawnContexts!.add(this);
          return result;
        };
      }
    }
  });
}

/**
 * Waits for the mounted waterfalls' own draws and unchanged bounds across
 * an animation frame, draining their GPU work before returning coordinates.
 * The GPU flush happens once, after stability is confirmed: flushing on
 * every iteration stalls the pipeline per frame (MOR-5212 — under software
 * WebGL on a loaded runner each `finish()` costs a full rasterizer stall,
 * and the next frame's paint invalidates it anyway), while the return
 * condition — an observed draw per visible canvas plus two consecutive
 * frames with identical bounds — is unchanged.
 * The unit cases in panorama-ready-drain.isolated.test.ts cover late mount, resize
 * and a draw from an unrelated canvas.
 */
export async function drainAfterFirstDraw(
  win: GlDrainWindow = window as unknown as GlDrainWindow,
  nextFrame: () => Promise<void> = () => new Promise<void>((resolve) => requestAnimationFrame(() => resolve())),
): Promise<{ x: number; y: number; width: number; height: number }> {
  if (win.__journeyGlDraws === undefined || win.__journeyGlContexts === undefined
    || win.__journeyGlDrawnContexts === undefined) {
    throw new Error('Panorama WebGL probe is not installed; navigate with openPanorama(page, url)');
  }
  const surfaces = () => Array.from(win.document.querySelectorAll<HTMLCanvasElement>('.waterfall-content canvas'))
    .map(canvas => ({ canvas, bounds: canvas.getBoundingClientRect(),
      context: win.__journeyGlContexts!.find(context => context.canvas === canvas) }))
    .filter(({ bounds }) => bounds.width > 0 && bounds.height > 0);
  let previous: ReturnType<typeof surfaces> = [];
  for (;;) {
    const current = surfaces();
    if (current.length > 0 && current.every(({ canvas, context }) => canvas.width > 0 && canvas.height > 0
      && context !== undefined && win.__journeyGlDrawnContexts!.has(context))) {
      if (current.length === previous.length && current.every(({ canvas, bounds }, index) => {
        const before = previous[index]!;
        return canvas === before.canvas && bounds.x === before.bounds.x && bounds.y === before.bounds.y
          && bounds.width === before.bounds.width && bounds.height === before.bounds.height;
      })) {
        for (const { context } of current) context!.finish();
        const { x, y, width, height } = current[0]!.bounds;
        return { x, y, width, height };
      }
      previous = current;
    } else {
      previous = [];
    }
    await nextFrame();
  }
}

/** Returns the first waterfall's stable bounds after its render work drains. */
export async function awaitRenderPipeline(page: Page): Promise<{ x: number; y: number; width: number; height: number }> {
  // Serialised into the page: the function must stay self-contained.
  return page.evaluate(drainAfterFirstDraw as () => ReturnType<typeof drainAfterFirstDraw>);
}

/** `page.goto` for panorama journeys: navigate, then wait for the pipeline. */
export async function openPanorama(page: Page, url: string): Promise<void> {
  await trackWebglContexts(page);
  // The page's load is progress the runner decides; the test timeout bounds a page that never loads.
  await page.goto(url, { timeout: 0 });
  await awaitRenderPipeline(page);
}

/** Drain render work on both sides of an action without extending its action budget. */
export async function clickPanorama(page: Page, control: import('@playwright/test').Locator): Promise<void> {
  await awaitRenderPipeline(page);
  await expect(control).toBeVisible({ timeout: 10_000 });
  await expect(control).toBeEnabled({ timeout: 10_000 });
  await control.click({ timeout: 10_000 });
  await awaitRenderPipeline(page);
}

export async function reloadPanorama(page: Page): Promise<void> {
  await awaitRenderPipeline(page);
  await page.reload({ waitUntil: 'commit', timeout: 10_000 });
  await page.waitForLoadState('domcontentloaded');
  await awaitRenderPipeline(page);
}

/** Measurement duration, not a substitute for a readiness condition. */
export async function observePanorama(page: Page, durationMs: number): Promise<void> {
  await awaitRenderPipeline(page);
  await page.waitForFunction(({ start, duration }) => performance.now() - start >= duration,
    { start: await page.evaluate(() => performance.now()), duration: durationMs },
    { polling: 100, timeout: 0 });
  await awaitRenderPipeline(page);
}

export async function expectPanoramaFrequency(page: Page, freqHz: number): Promise<void> {
  await awaitRenderPipeline(page);
  await page.waitForFunction(expected => {
    const readout = document.querySelector<HTMLElement>('.receiver-instrument [data-vfo-freq]');
    return readout !== null && Number(readout.innerText.replace(/\D/g, '')) === expected;
  }, freqHz, { timeout: 10_000 });
  await awaitRenderPipeline(page);
}
