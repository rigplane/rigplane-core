/**
 * MOR-5853 — the one unit that draws the memory tag picks the longest form
 * that fits its box, each form judged by its own width.
 *
 * jsdom lays nothing out and has no `ResizeObserver`, so this file rebuilds
 * the browser facts the unit reads: how wide its box is in LAYOUT pixels
 * (`clientWidth`, whole pixels; a number the test sets per measurement), how
 * wide its rectangle looks (`getBoundingClientRect().width` — the layout
 * width times the transform of an ancestor, which must not matter), each
 * form's own content width (`scrollWidth` of its hidden sizer; here every
 * glyph is 10px unless a test says otherwise) and how a real
 * `ResizeObserver` reports a resize (the callback it handed out).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync } from 'svelte';
import { createClassComponent } from 'svelte/legacy';
import MemoryTag from '../MemoryTag.svelte';
import {
  CAPE_CORAL, memoryTagFixture,
} from '$lib/runtime/props/__tests__/support/memory-tag-fixture';

const NAMED = memoryTagFixture(CAPE_CORAL);
const NO_NAME = memoryTagFixture({ ...CAPE_CORAL, memoryChannelName: null });
const GLYPH = 10;
/** `MEM 25 · Cape Coral` is 19 glyphs: 190px here. */
const FULL_WIDTH = NAMED.text.length * GLYPH;

/** The box's layout width in CSS pixels, as a fractional number. */
let boxWidth = 0;
/** What `getBoundingClientRect().width` reports relative to the layout
 *  width: 1, or the scale of a transformed ancestor (a half-scaled stage). */
let rectScale = 1;
/** Each form's own content width in the face's font; `null`: every glyph is `GLYPH`. */
let formWidth: ((form: string) => number) | null = null;
/** Every `ResizeObserver` callback a mounted unit still holds. */
const observers = new Set<ResizeObserverCallback>();

/** What the browser rounds `clientWidth` to: the nearest whole pixel. */
const clientWidthOf = (layout: number): number => Math.round(layout);

class FakeResizeObserver {
  constructor(private readonly callback: ResizeObserverCallback) {
    observers.add(callback);
  }
  observe(): void {}
  disconnect(): void { observers.delete(this.callback); }
}

/** The browser reports the new width, then delivers it to the observers. */
function resizeTo(width: number): void {
  boxWidth = width;
  for (const callback of observers) callback([], {} as ResizeObserver);
  flushSync();
}

let components: ReturnType<typeof createClassComponent>[] = [];

function mountTag(tag = NAMED, width = 0): { target: HTMLElement; set: (next: typeof NAMED) => void } {
  boxWidth = width;
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = createClassComponent({ component: MemoryTag, target, props: { tag } });
  components.push(component);
  flushSync();
  return {
    target,
    set: (next) => { component.$set({ tag: next }); flushSync(); },
  };
}

const label = (root: HTMLElement) => root.querySelector<HTMLElement>('[data-memory-tag]');

beforeEach(() => {
  components = [];
  rectScale = 1;
  formWidth = null;
  observers.clear();
  vi.stubGlobal('ResizeObserver', FakeResizeObserver);
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
    // A transformed ancestor scales the rectangle, not the layout.
    const width = this.classList.contains('memory-tag') ? boxWidth * rectScale : 0;
    return { width, height: 0, top: 0, left: 0, right: width, bottom: 0, x: 0, y: 0 } as DOMRect;
  });
  vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockImplementation(function (this: HTMLElement) {
    return this.classList.contains('memory-tag') ? clientWidthOf(boxWidth) : 0;
  });
  vi.spyOn(HTMLElement.prototype, 'scrollWidth', 'get').mockImplementation(function (this: HTMLElement) {
    if (!this.classList.contains('memory-tag-sizer')) return 0;
    const text = this.textContent ?? '';
    return Math.round(formWidth === null ? text.length * GLYPH : formWidth(text));
  });
});

afterEach(() => {
  components.forEach((component) => component.$destroy());
  components = [];
  document.body.innerHTML = '';
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('MemoryTag (MOR-5853)', () => {
  it('draws the full form, names it, and keeps the full text as its title', () => {
    const tag = label(mountTag(NAMED, FULL_WIDTH).target);
    expect(tag?.textContent?.trim()).toBe('MEM 25 · Cape Coral');
    expect(tag?.getAttribute('data-memory-tag-form')).toBe('full');
    expect(tag?.getAttribute('title')).toBe('MEM 25 · Cape Coral');
  });

  it('keeps one hidden sizer per form, the full text first: the box is held at the widest', () => {
    const { target } = mountTag(NAMED, 3 * GLYPH);
    expect([...target.querySelectorAll('.memory-tag-sizer')].map((sizer) => sizer.textContent))
      .toEqual(['MEM 25 · Cape Coral', 'MEM 25', 'M25']);
    expect(label(target)?.textContent?.trim()).toBe('M25');
  });

  it('draws the longest form that fits: the full label, then the number, then the letter form', () => {
    const { target } = mountTag(NAMED, FULL_WIDTH);
    const text = () => label(target)?.textContent?.trim();
    const form = () => label(target)?.getAttribute('data-memory-tag-form');
    expect(text()).toBe('MEM 25 · Cape Coral');

    // Room for 8 glyphs, not the 19 of the full label: the number alone.
    resizeTo(8 * GLYPH);
    expect([text(), form()]).toEqual(['MEM 25', 'medium']);

    // Room for 3: the letter form, which every channel fits.
    resizeTo(3 * GLYPH);
    expect([text(), form()]).toEqual(['M25', 'short']);

    // The box widens again: the label grows back with it.
    resizeTo(FULL_WIDTH);
    expect([text(), form()]).toEqual(['MEM 25 · Cape Coral', 'full']);
  });

  it('counts a width equal to the label as fitting, and one glyph less as not', () => {
    const { target } = mountTag(NAMED, FULL_WIDTH);
    const text = () => label(target)?.textContent?.trim();
    resizeTo(FULL_WIDTH - GLYPH);
    expect(text()).toBe('MEM 25');
    resizeTo(FULL_WIDTH);
    expect(text()).toBe('MEM 25 · Cape Coral');
  });

  it('measures the layout width, not the transformed rectangle: a half-scaled stage keeps the full form', () => {
    // The Segmentline `ScaledStage` scales the whole stage. The box is 190
    // layout pixels wide and holds the 190px label, though its rectangle
    // reads 95: read through the rectangle, the label would fit only half.
    rectScale = 0.5;
    const { target } = mountTag(NAMED, FULL_WIDTH);
    expect(label(target)?.textContent?.trim()).toBe('MEM 25 · Cape Coral');
    expect(label(target)?.getAttribute('data-memory-tag-form')).toBe('full');

    // The same stage narrows for real: the layout width still decides.
    resizeTo(8 * GLYPH);
    expect(label(target)?.textContent?.trim()).toBe('MEM 25');
    resizeTo(3 * GLYPH);
    expect(label(target)?.textContent?.trim()).toBe('M25');
  });

  it('a quarter-scaled stage with a fractional box still reads the layout: 146px of text in 145.95px', () => {
    rectScale = 0.25;
    formWidth = (form) => form.length * (146 / NAMED.text.length);
    const { target } = mountTag(NAMED, 145.95);
    expect(label(target)?.getAttribute('data-memory-tag-form')).toBe('full');
  });

  it('judges each form by its own width in a proportional font: `M25` fits where `MEM 25` does not', () => {
    // `MEM 25 · Cape Coral` 146px, `MEM 25` 61px, `M25` 38px in this font.
    // The full label's average glyph (7.7px) would call `MEM 25` fitting a
    // 50px box; its own width does not, so the letter form is drawn.
    formWidth = (form) => ({ [NAMED.text]: 146, 'MEM 25': 61, 'M25': 38 })[form] ?? 0;
    const { target } = mountTag(NAMED, 50);
    const text = () => label(target)?.textContent?.trim();
    expect(text()).toBe('M25');
    resizeTo(62);
    expect(text()).toBe('MEM 25');
    resizeTo(145);
    expect(text()).toBe('MEM 25 · Cape Coral');
  });

  it('a box exactly as wide as the full text holds it, in a font whose glyphs are not whole pixels', () => {
    // Seen on the FTX-1 (tray tab, 146px for `MEM 10 · Fort Myers`): the
    // browser measured the content at 146px (whole pixels) and the box at
    // 145.95px. Every form is measured in the same font, 146/19 px a glyph.
    formWidth = (form) => form.length * (146 / NAMED.text.length);
    const { target } = mountTag(NAMED, 145.95);
    expect(label(target)?.getAttribute('data-memory-tag-form')).toBe('full');
    resizeTo(137);
    expect(label(target)?.getAttribute('data-memory-tag-form')).toBe('medium');
    resizeTo(44);
    expect(label(target)?.getAttribute('data-memory-tag-form')).toBe('short');
  });

  it('a form narrower than its box reports the box width and fits', () => {
    // `scrollWidth` is never less than the sizer's own box: in a 100px box
    // every form of 60px and 30px reads 100px — which fits.
    vi.spyOn(HTMLElement.prototype, 'scrollWidth', 'get').mockImplementation(function (this: HTMLElement) {
      if (!this.classList.contains('memory-tag-sizer')) return 0;
      const own = (this.textContent ?? '').length * GLYPH;
      return Math.max(own, clientWidthOf(boxWidth));
    });
    const { target } = mountTag(NAMED, 100);
    expect(label(target)?.textContent?.trim()).toBe('MEM 25');
  });

  it('keeps the full label as its title while a shorter form is drawn', () => {
    const { target } = mountTag(NAMED, 3 * GLYPH);
    resizeTo(3 * GLYPH);
    expect(label(target)?.textContent?.trim()).toBe('M25');
    expect(label(target)?.getAttribute('title')).toBe('MEM 25 · Cape Coral');
  });

  it('a channel without a name steps from the number to the letter form', () => {
    const { target } = mountTag(NO_NAME, 6 * GLYPH);
    const text = () => label(target)?.textContent?.trim();
    expect(text()).toBe('MEM 25');
    resizeTo(5 * GLYPH);
    expect(text()).toBe('M25');
  });

  it('draws the short form, to be clipped, when the box is narrower than any form', () => {
    const { target } = mountTag(NAMED, GLYPH / 2);
    resizeTo(GLYPH / 2);
    const tag = label(target);
    expect(tag?.textContent?.trim()).toBe('M25');
    expect(tag?.getAttribute('data-memory-tag-form')).toBe('short');
  });

  it('measures again when the tag changes', () => {
    // Six glyphs: exactly `MEM 25`.
    const { target, set } = mountTag(NAMED, 6 * GLYPH);
    const text = () => label(target)?.textContent?.trim();
    expect(text()).toBe('MEM 25');

    // Three digits: `MEM 125` is one glyph wider than the box holds.
    set(memoryTagFixture({ ...CAPE_CORAL, memoryChannel: 125 }));
    expect(text()).toBe('M125');
    set(NO_NAME);
    expect(text()).toBe('MEM 25');
  });

  it('a tag the box could not be measured for draws its full form, never a form chosen by the old tag\'s widths', () => {
    // A 60px box holds `MEM 25`. The face then hides the box (no layout
    // width) and the radio recalls another channel: nothing was measured
    // for that tag, so its full form is drawn, not `MEM 25` picked by the
    // previous tag's 60px.
    const { target, set } = mountTag(NAMED, 6 * GLYPH);
    expect(label(target)?.textContent?.trim()).toBe('MEM 25');
    resizeTo(0);
    expect(label(target)?.textContent?.trim()).toBe('MEM 25');
    set(memoryTagFixture({ ...CAPE_CORAL, memoryChannelName: 'West Palm Beach' }));
    expect(label(target)?.textContent?.trim()).toBe('MEM 25 · West Palm Beach');
    // Visible again: measured for the new tag.
    resizeTo(6 * GLYPH);
    expect(label(target)?.textContent?.trim()).toBe('MEM 25');
  });

  it('keeps the full form when nothing can be measured', () => {
    const { target } = mountTag(NAMED, 0);
    resizeTo(0);
    expect(label(target)?.textContent?.trim()).toBe('MEM 25 · Cape Coral');
    expect(label(target)?.getAttribute('data-memory-tag-form')).toBe('full');
  });

  it('works without a ResizeObserver, and stops observing once unmounted', () => {
    const { target } = mountTag(NAMED, FULL_WIDTH);
    expect(observers.size).toBe(1);
    expect(label(target)?.textContent?.trim()).toBe('MEM 25 · Cape Coral');
    components[0].$destroy();
    components = [];
    expect(observers.size).toBe(0);

    vi.stubGlobal('ResizeObserver', undefined);
    const bare = mountTag(NAMED, 4 * GLYPH);
    expect(label(bare.target)?.textContent?.trim()).toBe('M25');
  });
});
