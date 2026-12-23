/**
 * MOR-6188 — a disabled slider shows its `title` and still changes nothing.
 *
 * A disabled value-control slider used to drop out of hit-testing as a whole
 * (`pointer-events: none` on its wrapper), so the wrapper's `title` — the
 * disabled reason the operator is meant to read on hover — never showed. Now
 * only what is inside the wrapper drops out (`.vc-inert *`,
 * value-control.css). This spec pins in a real browser, on every drawn
 * renderer, the RF/SQL pair and the professional knob skin:
 *
 *   1. the element under the pointer is the wrapper itself, so the tooltip at
 *      that point is the disabled reason;
 *   2. it looks exactly the same hovered, pressed and after a click as it
 *      does untouched (computed paint and geometry of its whole subtree), and
 *      a press leaves no slider focused, not even one focused before;
 *   3. click, drag, wheel, the keyboard (arrows, Home, End, PageUp, PageDown,
 *      Enter, Space), a double-click, a tap and a swipe change nothing and
 *      send no command, and the swipe scrolls the panel;
 *   4. the enabled twin of the same renderer answers each of those gestures,
 *      so they are proven to reach a slider on this page.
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
import type { WitnessCommand } from '../../../fixtures/disabled-sliders';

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
/** One case per renderer, for the touch gestures. */
const TOUCH_CASES = [
  'hbar-modern', 'bipolar-hardware', 'discrete-illuminated',
  'knob-modern', 'knob-professional', 'dual-modern',
] as const;
const NO_MOTION = '*, *::before, *::after { transition: none !important; animation: none !important; }';

type Point = { readonly x: number; readonly y: number };
interface Hit {
  /** The element under the pointer is the wrapper itself. */
  readonly onWrapper: boolean;
  /** The tooltip at that point: the nearest `title` walking up from it. */
  readonly title: string | null;
  readonly cursor: string;
}
/** Fractions along the slider's width and height → a viewport point. */
interface Track { readonly at: (fx: number, fy?: number) => Point }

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

/** What the pointer is over, and which `title` a tooltip at that point shows. */
function readHit(wrapper: Element, point: Point): Hit {
  const hit = document.elementFromPoint(point.x, point.y);
  return {
    onWrapper: hit === wrapper,
    title: hit?.closest('[title]')?.getAttribute('title') ?? null,
    cursor: hit === null ? '' : getComputedStyle(hit).cursor,
  };
}

function commandsOf(id: string): WitnessCommand[] {
  return window.__disabledSliders.commands().filter((command) => command.id === id);
}

/** What has reached the harness's stubbed command bus, by handler name. Bare
 *  arrows and PageUp/PageDown tune the active receiver when no widget owns
 *  them (keyboard-map.ts, MOR-2507): that is the global layer's doing, not a
 *  slider's, so it is not counted against the slider under test. */
function sliderCalls(): string[] {
  return window.__harness.calls().map((call) => call.fn).filter((fn) => !fn.startsWith('vfo.'));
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

/** Hover, press and release over the slider. At every point of the track the
 *  element under the pointer is the wrapper and the tooltip is `title`; the
 *  wrapper's subtree keeps its untouched computed paint throughout, and the
 *  press does not focus the slider. Answers that untouched paint.
 *  `cursor`, when given, is the computed cursor the wrapper must have. */
async function expectPointerChangesNothing(
  page: Page, slider: Locator, wrapper: Locator, track: Track, title: string, cursor?: string,
): Promise<string[]> {
  const untouched = await wrapper.evaluate(subtreePaint);
  for (const fx of [0.15, 0.5, 0.85]) {
    await page.mouse.move(track.at(fx).x, track.at(fx).y);
    await frame(page);
    const { cursor: seen, ...hit } = await wrapper.evaluate(readHit, track.at(fx));
    expect(hit, `pointer at ${fx}`).toEqual({ onWrapper: true, title });
    if (cursor !== undefined) expect(seen, `cursor at ${fx}`).toBe(cursor);
    expect(await wrapper.evaluate(subtreePaint), `hovered at ${fx}`).toEqual(untouched);
  }
  await page.mouse.down();
  await frame(page);
  expect(await wrapper.evaluate(subtreePaint), 'pressed').toEqual(untouched);
  expect(await slider.evaluate((element) => document.activeElement === element),
    'a press focuses a disabled slider').toBe(false);
  await page.mouse.up();
  await frame(page);
  expect(await wrapper.evaluate(subtreePaint), 'after the click').toEqual(untouched);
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
  test(`${id}: disabled — tooltip over it, same look, changes nothing`, async ({ page }) => {
    await open(page, WITNESS);
    const root = page.locator(`[data-case="${id}"]`);
    const slider = root.locator('[role="slider"]');
    const wrapper = slider.locator('..');
    await expect(slider).toHaveAttribute('aria-disabled', 'true');
    await slider.scrollIntoViewIfNeeded();
    const track = await trackOf(slider);
    const value = await slider.getAttribute('aria-valuenow');
    const text = await root.textContent();

    const untouched = await expectPointerChangesNothing(
      page, slider, wrapper, track, REASON, 'auto',
    );
    await throwEveryGesture(page, slider, track, true);

    expect(await slider.getAttribute('data-wheel-armed')).not.toBe('true');
    expect(await wrapper.evaluate(subtreePaint), 'look after every gesture').toEqual(untouched);
    expect({ value: await slider.getAttribute('aria-valuenow'), text: await root.textContent() })
      .toEqual({ value, text });
    expect(await page.evaluate(commandsOf, id), 'commands sent').toEqual([]);
    expect(await page.evaluate(() => String(getSelection())), 'a press or double-click selected text')
      .toBe('');
  });

  test(`${id}: disabled — a press takes the focus off another slider`, async ({ page }) => {
    await open(page, WITNESS);
    const twin = `${id}--enabled`;
    const other = page.locator(`[data-case="${twin}"] [role="slider"]`);
    const slider = page.locator(`[data-case="${id}"] [role="slider"]`);
    await other.focus();
    await slider.scrollIntoViewIfNeeded();
    const track = await trackOf(slider);
    await page.mouse.click(track.at(0.5).x, track.at(0.5).y);
    await frame(page);
    expect(await page.evaluate(() => document.activeElement?.getAttribute('role') ?? null))
      .not.toBe('slider');
    await page.keyboard.press('ArrowRight');
    await frame(page);
    expect(await page.evaluate(commandsOf, twin), 'the other slider').toEqual([]);
    expect(await page.evaluate(commandsOf, id), 'the disabled slider').toEqual([]);
  });

  test(`${id}: enabled twin — each gesture reaches a slider here`, async ({ page }) => {
    await open(page, WITNESS);
    const twin = `${id}--enabled`;
    const slider = page.locator(`[data-case="${twin}"] [role="slider"]`);
    await expect(slider).toHaveAttribute('aria-disabled', 'false');
    await slider.scrollIntoViewIfNeeded();
    const track = await trackOf(slider);
    const knob = id.startsWith('knob');
    const bipolar = id.startsWith('bipolar');
    const pair = id.startsWith('dual');
    // A double-click is the reset to the witness's declared default. The pair's
    // default is its centre: RF gain full, squelch at minimum.
    const reset = pair ? 'sql 0' : bipolar ? '0' : '40';
    const atReset = pair ? '50' : bipolar ? '0' : '40';

    const sent = async () => (await page.evaluate(commandsOf, twin)).length;
    const expectCommand = async (gesture: string, run: () => Promise<void>) => {
      const before = await sent();
      await run();
      await expect.poll(sent, { message: `${gesture} sends a command` }).toBeGreaterThan(before);
    };

    // A click sets a linear slider; a knob only takes the focus and the wheel.
    const click = () => page.mouse.click(track.at(0.85).x, track.at(0.85).y);
    if (knob) await click();
    else await expectCommand('a click', click);
    await expectCommand('an arrow key', () => page.keyboard.press('ArrowLeft'));
    await expectCommand('the wheel', () => page.mouse.wheel(0, -120));
    // The press and the movement are counted apart: on a linear slider the
    // press alone already sends a command.
    const [from, to] = [track.at(0.15, 0.8), track.at(0.9, 0.2)];
    await page.mouse.move(from.x, from.y);
    await page.mouse.down();
    await frame(page);
    const pressed = await sent();
    await page.mouse.move(to.x, to.y, { steps: 5 });
    await expect.poll(sent, { message: 'moving the pressed pointer sends a command' })
      .toBeGreaterThan(pressed);
    await page.mouse.up();

    await expect(slider, 'away from the default before the reset')
      .not.toHaveAttribute('aria-valuenow', atReset);
    const spot = track.at(knob ? 0.5 : 0.85);
    await page.mouse.dblclick(spot.x, spot.y);
    await expect(slider, 'the double-click reset').toHaveAttribute('aria-valuenow', atReset);
    expect((await page.evaluate(commandsOf, twin)).map((command) => command.value).slice(-2))
      .toContain(reset);
  });
}

/* ── touch ─────────────────────────────────────────────────────────────── */

test.describe('touch', () => {
  test.use({ hasTouch: true });

  /** Moves in one swipe: enough for the browser to see a drag, not a flick. */
  const SWIPE_STEPS = 12;

  /** A tap near the right end of the track, then a finger swipe from it, up
   *  and to the left. `tapped` runs between the two. Answers a reader of how
   *  far the panel has scrolled: the scroll can land after the gesture. */
  async function tapAndSwipe(
    page: Page, caseId: string, tapped: () => Promise<void> = async () => {},
  ): Promise<() => Promise<number>> {
    const slider = page.locator(`[data-case="${caseId}"] [role="slider"]`);
    await slider.evaluate((element) => { element.scrollIntoView({ block: 'center' }); });
    const panel = page.locator('#app');
    const before = await panel.evaluate((element) => element.scrollTop);
    const { x, y } = (await trackOf(slider)).at(0.85);
    await page.touchscreen.tap(x, y);
    await frame(page);
    await tapped();
    // Real touch events, not `Input.synthesizeScrollGesture`: that one sends
    // no touchmove and scrolls nothing in headless Chromium on Linux.
    const session = await page.context().newCDPSession(page);
    await session.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] });
    for (let step = 1; step <= SWIPE_STEPS; step += 1) {
      const point = { x: x - (80 * step) / SWIPE_STEPS, y: y - (120 * step) / SWIPE_STEPS };
      await session.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [point] });
      await frame(page);
    }
    await session.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await frame(page);
    return async () => (await panel.evaluate((element) => element.scrollTop)) - before;
  }

  for (const id of TOUCH_CASES) {
    test(`${id}: disabled — a tap and a swipe change nothing, the panel scrolls`, async ({ page }) => {
      await open(page, WITNESS);
      const scrolled = await tapAndSwipe(page, id);
      await expect.poll(scrolled, { message: 'the panel scrolled' }).toBeGreaterThan(0);
      expect(await page.evaluate(commandsOf, id), 'commands sent').toEqual([]);
    });

    test(`${id}: enabled twin — the same tap and swipe reach the slider`, async ({ page }) => {
      await open(page, WITNESS);
      const sent = async () => (await page.evaluate(commandsOf, `${id}--enabled`)).length;
      let afterTap = 0;
      const scrolled = await tapAndSwipe(page, `${id}--enabled`, async () => { afterTap = await sent(); });
      await expect.poll(sent, { message: 'the swipe sends a command' }).toBeGreaterThan(afterTap);
      expect(await scrolled(), 'the panel stayed').toBe(0);
    });
  }
});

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

      const untouched = await expectPointerChangesNothing(page, row, row, track, title!);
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
      // The renderer's wrapper — the element that carries the reason — is the
      // focusable element's parent in every renderer.
      const wrapper = slider.locator('..');
      const title = await wrapper.getAttribute('title');
      expect(title, `slider ${index} says why it is disabled`).not.toBeNull();
      const value = await slider.getAttribute('aria-valuenow');
      const calls = await page.evaluate(sliderCalls);

      const untouched = await expectPointerChangesNothing(page, slider, wrapper, track, title!);
      await throwEveryGesture(page, slider, track, true);

      expect(await slider.getAttribute('data-wheel-armed')).not.toBe('true');
      expect(await slider.getAttribute('aria-valuenow'), `slider ${index} value`).toBe(value);
      expect(await wrapper.evaluate(subtreePaint), `slider ${index} look after every gesture`).toEqual(untouched);
      expect(await page.evaluate(sliderCalls), `slider ${index} reached the command bus`).toEqual(calls);
    }
  });
});
