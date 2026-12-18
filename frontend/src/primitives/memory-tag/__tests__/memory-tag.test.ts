/**
 * MOR-5853 — the one formatter that picks a memory tag's form by the width
 * of its box. The tags come from the one derivation (`memoryTagFixture`), so
 * the ladder under test is the product's. The widths are what the
 * `MemoryTag` unit measures for each form in its face's font.
 */
import { describe, expect, it } from 'vitest';
import { MEMORY_TAG_FIT_SLACK_PX, memoryTagFormFor } from '../memory-tag';
import type { MemoryChannelTag } from '$lib/types/state';
import {
  CAPE_CORAL, memoryTagFixture,
} from '$lib/runtime/props/__tests__/support/memory-tag-fixture';

const NAMED = memoryTagFixture(CAPE_CORAL);
const NO_NAME = memoryTagFixture({ ...CAPE_CORAL, memoryChannelName: null });
const THREE_DIGIT = memoryTagFixture({ ...CAPE_CORAL, memoryChannel: 125 });

/** A monospace font at 10 px a glyph: each form's measured width. */
const mono = (tag: MemoryChannelTag): number[] => tag.forms.map((form) => form.length * 10);
/** Every form the formatter may return, over a run of box widths. */
const ladder = (tag: MemoryChannelTag, widths: readonly number[], boxes: readonly number[]): string[] =>
  boxes.map((box) => memoryTagFormFor(tag, widths, box));

describe('memoryTagFormFor (MOR-5853)', () => {
  it('a named channel steps down through its three forms', () => {
    expect(NAMED.forms).toEqual(['MEM 25 · Cape Coral', 'MEM 25', 'M25']);
    // 19, 6 and 3 glyphs: 190, 60 and 30 px.
    expect(ladder(NAMED, mono(NAMED), [400, 190, 180, 62, 60, 31, 30, 20, 0]))
      .toEqual(['MEM 25 · Cape Coral', 'MEM 25 · Cape Coral', 'MEM 25', 'MEM 25', 'MEM 25', 'M25', 'M25', 'M25', 'M25']);
  });

  it('counts the boundary as fitting, with one pixel of slack for the rounding', () => {
    const [full, medium, short] = mono(NAMED);
    expect(MEMORY_TAG_FIT_SLACK_PX).toBe(1);
    // The width equal to a form is that form; one pixel less is too, since
    // each side is rounded to whole pixels on its own.
    expect(ladder(NAMED, mono(NAMED), [full, full - 1, full - 2]))
      .toEqual(['MEM 25 · Cape Coral', 'MEM 25 · Cape Coral', 'MEM 25']);
    expect(ladder(NAMED, mono(NAMED), [medium, medium - 1, medium - 2]))
      .toEqual(['MEM 25', 'MEM 25', 'M25']);
    // The shortest form is drawn whatever the box holds; the box clips it.
    expect(ladder(NAMED, mono(NAMED), [short, short - 1, short - 2]))
      .toEqual(['M25', 'M25', 'M25']);
  });

  it('judges each form by its own measured width, never by a glyph count', () => {
    // A proportional font: `MEM 25 · Cape Coral` 146 px, `MEM 25` 61 px,
    // `M25` 38 px. The full label's average glyph (7.7 px) would call six
    // glyphs — `MEM 25` — fitting a 50 px box; its own 61 px do not.
    const proportional = [146, 61, 38];
    expect(ladder(NAMED, proportional, [50, 61, 62, 145, 146, 147]))
      .toEqual(['M25', 'MEM 25', 'MEM 25', 'MEM 25 · Cape Coral', 'MEM 25 · Cape Coral', 'MEM 25 · Cape Coral']);
    // Wide glyphs in the name: the average (10.5 px) leaves room for five
    // glyphs only, yet `MEM 25`'s own 58 px fit a 59 px box.
    expect(ladder(NAMED, [200, 58, 31], [59, 56]))
      .toEqual(['MEM 25', 'M25']);
  });

  it('a form without a measurement never counts as fitting', () => {
    expect(memoryTagFormFor(NAMED, [190, undefined, undefined], 190)).toBe('MEM 25 · Cape Coral');
    expect(memoryTagFormFor(NAMED, [190, undefined, undefined], 100)).toBe('M25');
    expect(memoryTagFormFor(NAMED, [], 400)).toBe('M25');
  });

  it('a channel without a name has two forms: the number, then the letter form', () => {
    expect(NO_NAME.forms).toEqual(['MEM 25', 'M25']);
    expect(ladder(NO_NAME, mono(NO_NAME), [40, 60, 59, 0])).toEqual(['M25', 'MEM 25', 'MEM 25', 'M25']);
  });

  it('carries every digit of a three-digit channel into each form', () => {
    expect(THREE_DIGIT.forms).toEqual(['MEM 125 · Cape Coral', 'MEM 125', 'M125']);
    // `MEM 125 · Cape Coral` is 20 glyphs, `MEM 125` 7 and `M125` 4.
    expect(ladder(THREE_DIGIT, mono(THREE_DIGIT), [20, 19, 7, 6, 4, 3].map((glyphs) => glyphs * 10))).toEqual([
      'MEM 125 · Cape Coral', 'MEM 125', 'MEM 125', 'M125', 'M125', 'M125',
    ]);
  });

  it.each([
    ['a named channel', NAMED, [146, 61, 38]],
    ['a channel without a name', NO_NAME, [61, 38]],
    ['a three-digit channel', THREE_DIGIT, [151, 67, 39]],
  ] satisfies [string, MemoryChannelTag, number[]][])('%s: never empty, always the longest form that fits', (_name, tag, widths) => {
    const shortest = tag.forms[tag.forms.length - 1];
    for (let box = -3; box <= 200; box += 1) {
      const form = memoryTagFormFor(tag, widths, box);
      const width = widths[tag.forms.indexOf(form)];
      // It fits — or nothing does and the shortest form is the answer, to be clipped.
      expect(width <= box + MEMORY_TAG_FIT_SLACK_PX || form === shortest, `box ${box}`).toBe(true);
      // Nothing longer fits: a longer neighbour would have been chosen.
      expect(tag.forms.some((other, i) => i < tag.forms.indexOf(form) && widths[i] <= box + MEMORY_TAG_FIT_SLACK_PX), `box ${box}`)
        .toBe(false);
      expect(form.length, `box ${box}`).toBeGreaterThan(0);
    }
  });

  it('a width below every form returns the shortest one, which the box then clips', () => {
    expect(memoryTagFormFor(NAMED, mono(NAMED), 0)).toBe('M25');
    expect(memoryTagFormFor(NAMED, mono(NAMED), Number.NEGATIVE_INFINITY)).toBe('M25');
    expect(memoryTagFormFor(NAMED, mono(NAMED), Number.NaN)).toBe('M25');
    expect(memoryTagFormFor(NO_NAME, mono(NO_NAME), -1)).toBe('M25');
  });
});
