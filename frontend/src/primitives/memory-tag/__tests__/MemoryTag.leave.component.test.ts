/**
 * MOR-5872 — the memory tag is the operator's way out of the memory mode.
 *
 * The action reaches the unit through the context channel `memory-tag.ts`
 * owns (the composition root provides it — `App.svelte` — from the one
 * function that gates it on the capability, `panel-commands.ts:
 * memoryTagLeave`), so these tests supply it the way
 * `MobileRadioLayout.power.component.test.ts` supplies a surface plan:
 * through `mount`'s `context` option. No face is involved.
 *
 * jsdom lays nothing out, so a tag draws its full form unless a test sets
 * the widths the unit would measure in a browser (10px a glyph here).
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import MemoryTag from '../MemoryTag.svelte';
import { MEMORY_TAG_LEAVE_CONTEXT_KEY, type MemoryTagLeaveSource } from '../memory-tag';
import {
  CAPE_CORAL, memoryTagFixture,
} from '$lib/runtime/props/__tests__/support/memory-tag-fixture';

const NAMED = memoryTagFixture(CAPE_CORAL);
const LEAVE = { label: 'Return to VFO', run: vi.fn() };

let mounted: ReturnType<typeof mount>[] = [];

/** `null`: no composition root above the tag. */
function mountTag(source: MemoryTagLeaveSource | null): HTMLElement {
  const target = document.createElement('div');
  document.body.appendChild(target);
  mounted.push(mount(MemoryTag, {
    target,
    props: { tag: NAMED },
    ...(source === null ? {} : { context: new Map([[MEMORY_TAG_LEAVE_CONTEXT_KEY, source]]) }),
  }));
  flushSync();
  return target;
}

/** The widths the unit would measure in a browser: the box's layout width
 *  and each sizer's content width. */
function layout(boxWidth: number): void {
  vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockImplementation(function (this: HTMLElement) {
    return this.classList.contains('memory-tag') ? boxWidth : 0;
  });
  vi.spyOn(HTMLElement.prototype, 'scrollWidth', 'get').mockImplementation(function (this: HTMLElement) {
    return this.classList.contains('memory-tag-sizer') ? (this.textContent ?? '').length * 10 : 0;
  });
}

afterEach(() => {
  mounted.forEach((component) => unmount(component));
  mounted = [];
  document.body.innerHTML = '';
  LEAVE.run.mockClear();
  vi.restoreAllMocks();
});

describe('MemoryTag, the way back to the VFO (MOR-5872)', () => {
  it('is a plain label when nothing provides the action', () => {
    const target = mountTag(null);
    expect(target.querySelector('button')).toBeNull();
    const tag = target.querySelector('[data-memory-tag]');
    expect(tag?.tagName).toBe('SPAN');
    expect(tag?.getAttribute('title')).toBe('MEM 25 · Cape Coral');
  });

  it('stays a plain label while the provider has no action: a radio that cannot switch', () => {
    const target = mountTag(() => null);
    expect(target.querySelector('button')).toBeNull();
    const tag = target.querySelector('[data-memory-tag]');
    expect(tag?.tagName).toBe('SPAN');
    expect(tag?.getAttribute('title')).toBe('MEM 25 · Cape Coral');
  });

  it('wraps the label in a button that names the action and runs it on a click', () => {
    const target = mountTag(() => LEAVE);
    const button = target.querySelector<HTMLButtonElement>('button.memory-tag-leave');
    expect(button).not.toBeNull();
    expect(button?.type).toBe('button');
    expect(button?.getAttribute('title')).toBe('MEM 25 · Cape Coral');
    expect(button?.getAttribute('aria-label')).toBe('Return to VFO');
    // The label itself is the radio's own data, on the same hook every
    // face and test reads, exactly as the plain label drew it.
    const tag = button?.querySelector('[data-memory-tag]');
    expect(tag?.tagName).toBe('SPAN');
    expect(tag?.textContent?.trim()).toBe('MEM 25 · Cape Coral');
    expect(tag?.getAttribute('data-memory-tag-form')).toBe('full');
    expect(tag?.getAttribute('title')).toBeNull();
    expect(target.querySelectorAll('[data-memory-tag]')).toHaveLength(1);

    button?.click();
    expect(LEAVE.run).toHaveBeenCalledTimes(1);
  });

  it('gives the arrow its room: a form fits only together with it (MOR-5861)', () => {
    // 60px: room for `MEM 25` (6 glyphs) alone, not for the arrow beside it.
    layout(60);
    expect(mountTag(null).querySelector('[data-memory-tag]')?.textContent?.trim()).toBe('MEM 25');
    const narrow = mountTag(() => LEAVE);
    expect(narrow.querySelector('[data-memory-tag]')?.textContent?.trim()).toBe('M25');

    layout(70);
    const target = mountTag(() => LEAVE);
    const button = target.querySelector<HTMLButtonElement>('button.memory-tag-leave');
    expect(button?.querySelector('.memory-tag-arrow')?.getAttribute('aria-hidden')).toBe('true');
    const tag = button?.querySelector('[data-memory-tag]');
    expect(tag?.textContent?.trim()).toBe('MEM 25');
    expect(tag?.getAttribute('data-memory-tag-form')).toBe('medium');
    // The action is named whatever form fits.
    expect(button?.getAttribute('aria-label')).toBe('Return to VFO');
    // The hidden sizers hold the box at the full form's width, arrow included.
    expect([...target.querySelectorAll('.memory-tag-sizer')].map((sizer) => sizer.textContent))
      .toEqual(['↩MEM 25 · Cape Coral', '↩MEM 25', '↩M25']);
  });
});
