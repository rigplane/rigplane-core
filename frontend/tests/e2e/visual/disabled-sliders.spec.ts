/**
 * MOR-6188 — a disabled slider shows its `title` and still changes nothing.
 *
 * A disabled value-control slider used to drop out of hit-testing
 * (`pointer-events: none` on its wrapper), so the wrapper's `title` — the
 * disabled reason the operator is meant to read on hover — never showed. With
 * the slider back under the pointer, this spec pins in a real browser, on
 * every drawn renderer and on every variant that carries its own hover rule,
 * on the RF/SQL pair and on the professional knob skin:
 *
 *   1. the element under the pointer is the slider itself, and the tooltip
 *      at that point is the wrapper's `title` — no element between the pointer
 *      and the wrapper carries a `title` of its own that would win;
 *   2. it looks exactly the same hovered, pressed and after a click as it
 *      does untouched: the computed paint and geometry of every element of
 *      its subtree are compared, and the press never focuses it;
 *   3. click, drag, wheel, the keyboard (arrows, Home, End, PageUp,
 *      PageDown, Enter, Space) and a double-click change nothing and send no
 *      command — the witness stays empty for the disabled twin, while the
 *      enabled twin of the same renderer answers the same gestures, so the
 *      gestures are proven to reach a slider on this page.
 *
 * The last point is what makes the input guard load-bearing: the events do
 * reach the renderer's handlers (the enabled twin proves the path), and only
 * the lease refusing them (`view.editable` is false) keeps the command log
 * empty. Drop that refusal and these tests go red.
 *
 * `fixtures/disabled-sliders.html` mounts the matrix. The shipped rows — the
 * native `<input type="range" disabled>` that carry a `title`, and the drawn
 * sliders of the desktop shell — are driven on the harness page
 * `fixtures/index.html` with every field unobserved, where the stubbed command
 * bus records whatever reaches it.
 *
 * No pixel baselines here: the "same look" proof is computed style, not a
 * screenshot (a screenshot cannot separate a cursor or a focus ring, and the
 * headless browser paints no tooltip).
 */
import { expect, test, type Locator, type Page } from '@playwright/test';

const WITNESS = '/fixtures/disabled-sliders.html';
/** The desktop-v2 stand-in in its reconnect window: full capabilities, no
 *  reading — every scalar is unobserved, i.e. disabled with a reason. */
const SHELL = '/fixtures/index.html?fixture=connection-loss-state-null--reference&theme=v2';
/** The disabled reason the witness puts on every disabled slider's wrapper. */
const REASON = 'Not supported by this radio';
const KEYS = [
  'ArrowRight', 'ArrowLeft', 'ArrowUp', 'ArrowDown',
  'Home', 'End', 'PageUp', 'PageDown',
] as const;
/** One entry per renderer, plus each variant with a hover rule of its own. */
const CASES = [
  'hbar-modern', 'hbar-hardware', 'hbar-illuminated',
  'bipolar-modern', 'bipolar-hardware', 'bipolar-illuminated',
  'discrete-modern-notch', 'discrete-modern-ruler', 'discrete-modern-led',
  'discrete-hardware', 'discrete-illuminated',
  'knob-modern', 'knob-hardware', 'knob-professional',
  'dual-illuminated', 'dual-modern',
] as const;
const NO_MOTION = '*, *::before, *::after { transition: none !important; animation: none !important; }';

type Point = { readonly x: number; readonly y: number };
interface Command { readonly id: string; readonly value: string }
interface Hit {
  readonly under: 'nothing' | 'element';
  readonly inSlider: boolean;
  readonly innerTitles: string[];
  readonly wrapperTitle: string | null;
  /** The slider element itself carries a `title` (a native row does; a drawn
   *  renderer's focusable element must not — the wrapper's is the tooltip). */
  readonly sliderTitled: boolean;
  readonly cursor: string;
}
/** Fractions along the slider's width and height → a viewport point. */
interface Track { readonly at: (fx: number, fy?: number) => Point }
type Tooltip = Pick<Hit, 'innerTitles' | 'wrapperTitle' | 'sliderTitled'>;

/* The next four functions run inside the page: no closures over this module. */

/** Computed paint and geometry of every element of a subtree. A hover, press
 *  or focus style that changed anything visible would have to change one of
 *  these; a change anywhere in the subtree shows as a different line. */
function subtreePaint(root: Element): string[] {
  const properties = [
    'cursor', 'boxShadow', 'opacity', 'filter', 'backgroundColor', 'outlineStyle',
    'outlineColor', 'outlineWidth', 'outlineOffset', 'transform', 'color', 'visibility',
    'display', 'width', 'height',
  ];
  return [root, ...root.querySelectorAll('*')].map((element) => {
    const style = getComputedStyle(element) as unknown as Record<string, string>;
    return properties.map((property) => style[property]).join('|');
  });
}

/** What the pointer is over, and which `title` a tooltip at that point shows:
 *  the nearest `title` walking up from the element under the pointer. */
function readHit(slider: Element, point: Point): Hit {
  const sliderTitled = slider.hasAttribute('title');
  const hit = document.elementFromPoint(point.x, point.y);
  if (hit === null) {
    return { under: 'nothing', inSlider: false, innerTitles: [], wrapperTitle: null, sliderTitled, cursor: '' };
  }
  const wrapper = slider.closest('[title]');
  const innerTitles: string[] = [];
  for (let node: Element | null = hit; node !== null && node !== wrapper; node = node.parentElement) {
    if (node.hasAttribute('title')) innerTitles.push(node.tagName.toLowerCase());
  }
  return {
    under: 'element',
    inSlider: hit === slider || slider.contains(hit),
    innerTitles,
    wrapperTitle: wrapper?.getAttribute('title') ?? null,
    sliderTitled,
    cursor: getComputedStyle(hit).cursor,
  };
}

function commandsOf(id: string): Command[] {
  const witness = (window as unknown as { __disabledSliders: { commands: () => Command[] } })
    .__disabledSliders;
  return witness.commands().filter((command) => command.id === id);
}

/** What has reached the harness's stubbed command bus, by handler name. Bare
 *  arrows and PageUp/PageDown tune the active receiver when no widget owns
 *  them (keyboard-map.ts, MOR-2507): that is the global layer's doing, not a
 *  slider's, so it is not counted against the slider under test. */
function sliderCalls(): string[] {
  const harness = (window as unknown as { __harness: { calls: () => Array<{ fn: string }> } }).__harness;
  return harness.calls().map((call) => call.fn).filter((fn) => !fn.startsWith('vfo.'));
}

/* ── helpers on this side ──────────────────────────────────────────────── */

/** One frame: Chromium applies `:hover`/`:active` in the frame after the
 *  pointer event, not inside it. */
function frame(page: Page): Promise<void> {
  return page.evaluate(() => new Promise<void>((resolve) => {
    requestAnimationFrame(() => { resolve(); });
  }));
}

/** Transitions off: the thumb's box-shadow eases over 0.1 s, so a hover that
 *  did change it could otherwise be read before the ease has moved it. */
async function open(page: Page, url: string): Promise<void> {
  await page.goto(url);
  await page.waitForSelector('body[data-harness-ready="true"]');
  await page.addStyleTag({ content: NO_MOTION });
}

async function trackOf(locator: Locator): Promise<Track> {
  const box = await locator.boundingBox();
  expect(box, 'the slider must be laid out').not.toBeNull();
  return { at: (fx, fy = 0.5) => ({ x: box!.x + box!.width * fx, y: box!.y + box!.height * fy }) };
}

/** A press on the slider and a drag across it and up over it (knobs are
 *  dragged vertically), corner to corner inside its own box: a disabled
 *  slider takes no pointer capture, and a pointer leaving it would only be
 *  exercising whatever control sits next to it. */
async function drag(page: Page, track: Track): Promise<void> {
  const start = track.at(0.15, 0.8);
  await page.mouse.move(start.x, start.y);
  await page.mouse.down();
  await page.mouse.move(track.at(0.5).x, track.at(0.5, 0.5).y, { steps: 5 });
  await page.mouse.move(track.at(0.9, 0.2).x, track.at(0.9, 0.2).y, { steps: 5 });
  await page.mouse.up();
}

/** Hover, press and release over the slider. Every point of the track keeps
 *  the slider under the pointer with the expected tooltip, the whole `painted`
 *  subtree keeps its untouched computed paint throughout, and the press does
 *  not focus the slider. Answers that untouched paint for later comparison.
 *  `cursor`, when given, is the computed cursor the element under the pointer
 *  must have (the paint comparison already pins it to the untouched value). */
async function expectPointerChangesNothing(
  page: Page, slider: Locator, painted: Locator, track: Track, tooltip: Tooltip, cursor?: string,
): Promise<string[]> {
  const untouched = await painted.evaluate(subtreePaint);
  for (const fx of [0.15, 0.5, 0.85]) {
    await page.mouse.move(track.at(fx).x, track.at(fx).y);
    await frame(page);
    const { cursor: seen, ...hit } = await slider.evaluate(readHit, track.at(fx));
    expect(hit, `pointer at ${fx}`).toEqual({ under: 'element', inSlider: true, ...tooltip });
    if (cursor !== undefined) expect(seen, `cursor at ${fx}`).toBe(cursor);
    expect(await painted.evaluate(subtreePaint), `hovered at ${fx}`).toEqual(untouched);
  }
  await page.mouse.down();
  await frame(page);
  expect(await painted.evaluate(subtreePaint), 'pressed').toEqual(untouched);
  expect(await slider.evaluate((element) => document.activeElement === element),
    'a press focuses a disabled slider').toBe(false);
  await page.mouse.up();
  await frame(page);
  expect(await painted.evaluate(subtreePaint), 'after the click').toEqual(untouched);
  return untouched;
}

/** One wheel notch with the pointer on the slider. A wheel over a slider that
 *  takes no input scrolls the panel under it, so the slider is brought back and
 *  located again before every notch: stale coordinates would aim at a
 *  neighbouring control. */
async function wheelOver(page: Page, slider: Locator, delta: number): Promise<void> {
  await slider.scrollIntoViewIfNeeded();
  const track = await trackOf(slider);
  await page.mouse.move(track.at(0.5).x, track.at(0.5).y);
  await page.mouse.wheel(0, delta);
  await frame(page);
}

/** Click, drag, double-click, the keyboard and the wheel, thrown at the slider
 *  and at whatever follows it. The keys go to the slider focused the way
 *  RadioLayout focuses a non-editable control (programmatically) where
 *  `focus` allows it; Enter and Space are what arms the wheel on a slider. */
async function throwEveryGesture(page: Page, slider: Locator, track: Track, focus: boolean): Promise<void> {
  await drag(page, track);
  await page.mouse.dblclick(track.at(0.5).x, track.at(0.5).y);
  if (focus) await slider.focus();
  // A native disabled input cannot take focus, so whatever still holds it is
  // another control: keys sent there would be that control's input, not this
  // slider's.
  else await page.evaluate(() => { (document.activeElement as HTMLElement | null)?.blur(); });
  for (const key of [...KEYS, 'Enter', 'Space']) await page.keyboard.press(key);
  for (const delta of [-240, 240, -120]) await wheelOver(page, slider, delta);
  if (focus) await slider.blur();
  await page.mouse.move(0, 0);
  await frame(page);
}

/* ── the matrix: every renderer, disabled and with an enabled twin ─────── */

for (const id of CASES) {
  test(`${id}: disabled — under the pointer, same look, changes nothing`, async ({ page }) => {
    await open(page, WITNESS);
    const root = page.locator(`[data-case="${id}"]`);
    const slider = root.locator('[role="slider"]');
    await expect(slider).toHaveAttribute('aria-disabled', 'true');
    await slider.scrollIntoViewIfNeeded();
    const track = await trackOf(slider);
    const value = await slider.getAttribute('aria-valuenow');
    const text = await root.textContent();

    const untouched = await expectPointerChangesNothing(page, slider, root, track, {
      innerTitles: [], wrapperTitle: REASON, sliderTitled: false,
    }, 'auto');
    await throwEveryGesture(page, slider, track, true);

    expect(await slider.getAttribute('data-wheel-armed')).not.toBe('true');
    expect(await root.evaluate(subtreePaint), 'look after every gesture').toEqual(untouched);
    expect({ value: await slider.getAttribute('aria-valuenow'), text: await root.textContent() })
      .toEqual({ value, text });
    expect(await page.evaluate(commandsOf, id), 'commands sent').toEqual([]);
    expect(await page.evaluate(() => String(getSelection())), 'a press or double-click selected text')
      .toBe('');
  });

  test(`${id}: enabled twin — the same gestures reach a slider here`, async ({ page }) => {
    await open(page, WITNESS);
    const twin = `${id}--enabled`;
    const slider = page.locator(`[data-case="${twin}"] [role="slider"]`);
    await expect(slider).toHaveAttribute('aria-disabled', 'false');
    await slider.scrollIntoViewIfNeeded();
    const track = await trackOf(slider);
    const bipolar = id.startsWith('bipolar');
    const pair = id.startsWith('dual');
    // A double-click is the reset to the witness's declared default.
    const reset = pair ? 'sql 0' : bipolar ? '0' : '40';

    await page.mouse.click(track.at(0.85).x, track.at(0.85).y);
    await page.keyboard.press('ArrowRight');
    await page.keyboard.press('Home');
    await page.mouse.wheel(0, -120);
    await drag(page, track);
    await page.mouse.dblclick(track.at(0.5).x, track.at(0.5).y);

    const commands = await page.evaluate(commandsOf, twin);
    expect(commands.length, 'keys, wheel and drag each sent a command').toBeGreaterThanOrEqual(3);
    expect(commands.at(-1)?.value, 'the double-click reset').toBe(reset);
    // The pair's default is its centre: RF gain full, squelch at minimum.
    expect(await slider.getAttribute('aria-valuenow'), 'back at the default')
      .toBe(bipolar ? '0' : pair ? '50' : '40');
  });
}

/* ── the shipped rows ──────────────────────────────────────────────────── */

test.describe('the desktop shell with every field unobserved', () => {
  test.beforeEach(async ({ page }) => {
    // Each test walks every disabled slider the shell draws, a dozen gestures each.
    test.setTimeout(240_000);
    await open(page, SHELL);
  });

  test('every native range row that carries a title is under the pointer and sends nothing', async ({ page }) => {
    const rows = page.locator('input[type="range"][disabled][title]').filter({ visible: true });
    const count = await rows.count();
    expect(count, 'the shell draws disabled native range rows with a title').toBeGreaterThan(0);
    for (let index = 0; index < count; index += 1) {
      const row = rows.nth(index);
      await row.scrollIntoViewIfNeeded();
      const track = await trackOf(row);
      const title = await row.getAttribute('title');
      const value = await row.inputValue();
      await row.evaluate((element) => {
        (element as unknown as { sent: number }).sent = 0;
        for (const type of ['input', 'change']) {
          element.addEventListener(type, () => { (element as unknown as { sent: number }).sent += 1; });
        }
      });
      const calls = await page.evaluate(sliderCalls);

      const untouched = await expectPointerChangesNothing(page, row, row, track, {
        innerTitles: [], wrapperTitle: title, sliderTitled: true,
      });
      await row.focus();
      expect(await row.evaluate((element) => document.activeElement === element),
        `row ${index} takes keyboard focus`).toBe(false);
      await throwEveryGesture(page, row, track, false);

      expect(await row.inputValue(), `row ${index} value`).toBe(value);
      expect(await row.evaluate((element) => (element as unknown as { sent: number }).sent),
        `row ${index} input/change events`).toBe(0);
      expect(await row.evaluate(subtreePaint), `row ${index} look after every gesture`).toEqual(untouched);
      expect(await page.evaluate(sliderCalls), `row ${index} reached the command bus`).toEqual(calls);
    }
  });

  test('every drawn slider the shell disables is under the pointer, keeps its look and changes nothing', async ({ page }) => {
    const sliders = page.locator('[role="slider"][aria-disabled="true"]').filter({ visible: true });
    const count = await sliders.count();
    expect(count, 'the shell draws disabled sliders').toBeGreaterThan(0);
    for (let index = 0; index < count; index += 1) {
      const slider = sliders.nth(index);
      await slider.scrollIntoViewIfNeeded();
      const track = await trackOf(slider);
      // The renderer's wrapper — the element that carries the `title` — is
      // the focusable element's parent in every renderer.
      const wrapper = slider.locator('..');
      expect(await slider.evaluate((element) => element.closest('[title]') === element.parentElement),
        `slider ${index}: its wrapper is the nearest titled element`).toBe(true);
      const value = await slider.getAttribute('aria-valuenow');
      const calls = await page.evaluate(sliderCalls);

      const untouched = await expectPointerChangesNothing(page, slider, wrapper, track, {
        innerTitles: [], wrapperTitle: await wrapper.getAttribute('title'), sliderTitled: false,
      });
      await throwEveryGesture(page, slider, track, true);

      expect(await slider.getAttribute('data-wheel-armed')).not.toBe('true');
      expect(await slider.getAttribute('aria-valuenow'), `slider ${index} value`).toBe(value);
      expect(await wrapper.evaluate(subtreePaint), `slider ${index} look after every gesture`).toEqual(untouched);
      expect(await page.evaluate(sliderCalls), `slider ${index} reached the command bus`).toEqual(calls);
    }
  });
});
