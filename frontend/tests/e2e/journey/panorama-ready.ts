import { expect, type Page } from '@playwright/test';

/**
 * One entry of the ordered log that attributes renderer work to its cause
 * (MOR-5192). A paint is one 2D `fillText`; a passband-state change is one
 * mutation of the panel's `data-passband-state` attribute. Both land in the
 * same array in execution order, so a redraw and the transition that caused
 * it are neighbours whatever the effect order inside the page's flush.
 */
export type PanoramaEvent =
  | { kind: 'paint'; t: number; text: string }
  | { kind: 'passband-state'; t: number; from: string | null; to: string | null; reason: string | null };

export interface PanoramaWork {
  raf: number; rafMs: number; texture: number; draw: number; static: number; labels: string[]; events: PanoramaEvent[];
}
declare global { interface Window { panoramaWork: PanoramaWork } }

export async function installPanoramaWorkProbe(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const work: PanoramaWork = { raf: 0, rafMs: 0, texture: 0, draw: 0, static: 0, labels: [], events: [] };
    window.panoramaWork = work;
    const raf = window.requestAnimationFrame.bind(window);
    window.requestAnimationFrame = callback => raf(time => {
      const start = performance.now(); work.raf++;
      try { callback(time); } finally { work.rafMs += performance.now() - start; }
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
      work.events.push({ kind: 'paint', t: performance.now(), text: String(args[0]) });
      return Reflect.apply(paint, this, args);
    };
    new MutationObserver(records => {
      for (const record of records) {
        const panel = record.target as Element | null;
        const gates = panel?.getAttribute('data-passband-gates');
        let reason: string | null = null;
        try {
          const parsed = gates ? JSON.parse(gates) as { tupleState?: string; tupleReason?: string | null } : null;
          reason = parsed?.tupleState === 'unknown' ? parsed.tupleReason ?? null : null;
        } catch { reason = null; }
        work.events.push({ kind: 'passband-state', t: performance.now(), from: record.oldValue ?? null,
          to: panel?.getAttribute('data-passband-state') ?? null, reason });
      }
    }).observe(document, { subtree: true, attributes: true, attributeFilter: ['data-passband-state'], attributeOldValue: true });
  });
}

type PassbandStateChange = Extract<PanoramaEvent, { kind: 'passband-state' }>;
type PaintEvent = Extract<PanoramaEvent, { kind: 'paint' }>;

/** The product's own declaration that the scope went silent (`SCOPE_FRAME_SILENCE_MS` without a frame). */
const isSuspension = (event: PassbandStateChange): boolean =>
  event.to === 'unknown' && event.reason === 'frame-unavailable';
/** The suspension ended: the tuple left `unknown` on a later frame. */
const isRestore = (event: PassbandStateChange): boolean => event.from === 'unknown' && event.to !== 'unknown';
const isSuspendRestore = (event: PanoramaEvent | undefined): boolean =>
  event?.kind === 'passband-state' && (isSuspension(event) || isRestore(event));

export interface StaticAxisWork {
  /** Text paints between the two snapshots (`end.static - start.static`). */
  paints: number;
  suspensions: number;
  restores: number;
  /** Passband-state changes inside the window that are neither a suspension nor a restore. */
  otherTransitions: PassbandStateChange[];
  /** Maximal runs of consecutive paints: one static redraw each. */
  redraws: Array<{ texts: string[]; explained: boolean }>;
  /** What the recorded suspensions and restores explain: one axis redraw each. */
  explained: number;
  /** Paints of every redraw no suspension or restore borders, or that are not exactly one axis redraw. */
  unexplained: PanoramaEvent[];
  summary: string;
}

/**
 * MOR-5192: attributes the text paints between two `panoramaWork` snapshots
 * to the `data-passband-state` transitions recorded in the same interval.
 * `spectrum-renderer.ts` repaints its cached static layer (the frequency
 * axis, `end.labels`) only when a static key changed, and a frame-unavailable
 * suspension and its restore each change `tuneHz` / `passbandHz` /
 * `showTuneIndicator` — so each explains exactly one axis redraw and nothing
 * else does. A redraw counts as explained only when a suspension or restore
 * is matched to it and it is exactly one axis redraw; each transition is
 * matched to at most one redraw.
 *
 * Both snapshots are read atomically with their log (one `page.evaluate`),
 * so a redraw and its transition can never be split by a window edge.
 */
export function staticAxisRedraws(start: PanoramaWork, end: PanoramaWork): StaticAxisWork {
  const axis = end.labels;
  type Item = { kind: 'redraw'; paints: PaintEvent[] } | { kind: 'transition'; event: PassbandStateChange };
  const items: Item[] = [];
  for (const event of end.events.slice(start.events.length)) {
    if (event.kind === 'paint') {
      const last = items.at(-1);
      if (last?.kind === 'redraw') last.paints.push(event);
      else items.push({ kind: 'redraw', paints: [event] });
    } else items.push({ kind: 'transition', event });
  }
  const transitions = items.flatMap(item => item.kind === 'transition' ? [item.event] : []);
  const suspensions = transitions.filter(isSuspension).length;
  const restores = transitions.filter(isRestore).length;
  // One transition explains at most one redraw. A suspension or restore not yet
  // matched explains the next redraw; an unmatched redraw takes the suspension
  // or restore recorded right after it (the labels are painted from a Svelte
  // effect, so the paint can precede the attribute's mutation record), which
  // is then consumed. Any other passband-state change explains nothing.
  const consumed = new Set<Item>();
  let pending: Item | undefined;
  const redraws: Array<{ paints: PaintEvent[]; texts: string[]; explained: boolean }> = [];
  items.forEach((item, index) => {
    if (item.kind === 'transition') {
      if (pending === undefined && !consumed.has(item) && isSuspendRestore(item.event)) pending = item;
      return;
    }
    const texts = item.paints.map(paint => paint.text);
    const after = items[index + 1];
    const transition = pending ?? (after?.kind === 'transition' && !consumed.has(after) && isSuspendRestore(after.event)
      ? after : undefined);
    if (transition === pending) pending = undefined; else if (transition !== undefined) consumed.add(transition);
    const oneAxisRedraw = texts.length === axis.length && texts.every((text, i) => text === axis[i]);
    redraws.push({ paints: item.paints, texts, explained: transition !== undefined && oneAxisRedraw });
  });
  const unexplained = redraws.filter(redraw => !redraw.explained).flatMap(redraw => redraw.paints);
  const result: StaticAxisWork = {
    paints: end.static - start.static, suspensions, restores,
    otherTransitions: transitions.filter(event => !isSuspension(event) && !isRestore(event)),
    redraws: redraws.map(({ texts, explained }) => ({ texts, explained })),
    explained: axis.length * (suspensions + restores), unexplained,
    summary: `${suspensions} suspension(s), ${restores} restore(s), ${redraws.length} redraw(s) of ${axis.length} labels, `
      + `${redraws.filter(redraw => !redraw.explained).length} unexplained`,
  };
  return result;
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
      for (const { context } of current) context!.finish();
      if (current.length === previous.length && current.every(({ canvas, bounds }, index) => {
        const before = previous[index]!;
        return canvas === before.canvas && bounds.x === before.bounds.x && bounds.y === before.bounds.y
          && bounds.width === before.bounds.width && bounds.height === before.bounds.height;
      })) {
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
  await page.goto(url);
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
