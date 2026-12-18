/**
 * MOR-5853 — the one unit that draws the memory tag picks the longest form
 * that fits its box.
 *
 * jsdom lays nothing out and has no `ResizeObserver`, so this file rebuilds
 * the two browser facts the unit reads: how wide its box is (a number the
 * test sets per measurement, through `getBoundingClientRect`) and how a real
 * `ResizeObserver` reports a resize (the callback it handed out). The unit
 * takes the glyph width from the hidden full text's own content width
 * (`scrollWidth`); here every glyph is 10px, so a width reads as a glyph
 * count.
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

let boxWidth = 0;
/** The hidden full text's content width; `null`: every glyph is `GLYPH` wide. */
let fullTextWidth: number | null = null;
/** Every `ResizeObserver` callback a mounted unit still holds. */
const observers = new Set<ResizeObserverCallback>();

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
  fullTextWidth = null;
  observers.clear();
  vi.stubGlobal('ResizeObserver', FakeResizeObserver);
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
    const width = this.classList.contains('memory-tag') ? boxWidth : 0;
    return { width, height: 0, top: 0, left: 0, right: width, bottom: 0, x: 0, y: 0 } as DOMRect;
  });
  vi.spyOn(HTMLElement.prototype, 'scrollWidth', 'get').mockImplementation(function (this: HTMLElement) {
    return this.classList.contains('memory-tag-sizer')
      ? fullTextWidth ?? (this.textContent ?? '').length * GLYPH : 0;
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

  it('a box exactly as wide as the full text holds it, in a font whose glyphs are not whole pixels', () => {
    // Seen on the FTX-1 (tray tab, 146px for `MEM 10 · Fort Myers`): a glyph
    // width measured from a lone digit rounded the 19 glyphs down to 18.
    // The browser measured the content at 146px (whole pixels) and the box
    // at 145.95px.
    fullTextWidth = 146;
    const { target } = mountTag(NAMED, 145.95);
    expect(label(target)?.getAttribute('data-memory-tag-form')).toBe('full');
    resizeTo(137);
    expect(label(target)?.getAttribute('data-memory-tag-form')).toBe('medium');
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

  it('holds the box at the full form whatever it draws', () => {
    const { target } = mountTag(NAMED, 3 * GLYPH);
    resizeTo(3 * GLYPH);
    expect(label(target)?.textContent?.trim()).toBe('M25');
    expect(target.querySelector('.memory-tag-sizer')?.textContent).toBe('MEM 25 · Cape Coral');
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
