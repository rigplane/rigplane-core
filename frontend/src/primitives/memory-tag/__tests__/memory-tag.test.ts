/**
 * MOR-5853 — the one formatter that picks a memory tag's form by the width
 * of its box. The tags come from the one derivation
 * (`memoryTagFixture`), so the ladder under test is the product's.
 */
import { describe, expect, it } from 'vitest';
import { memoryTagFormFor } from '../memory-tag';
import type { MemoryChannelTag } from '$lib/types/state';
import {
  CAPE_CORAL, memoryTagFixture,
} from '$lib/runtime/props/__tests__/support/memory-tag-fixture';

const NAMED = memoryTagFixture(CAPE_CORAL);
const NO_NAME = memoryTagFixture({ ...CAPE_CORAL, memoryChannelName: null });
const THREE_DIGIT = memoryTagFixture({ ...CAPE_CORAL, memoryChannel: 125 });

/** Every form the formatter may return, over a run of widths. */
const ladder = (tag: MemoryChannelTag, widths: readonly number[]): string[] =>
  widths.map((chars) => memoryTagFormFor(tag, chars));

describe('memoryTagFormFor (MOR-5853)', () => {
  it('a named channel steps down through its three forms', () => {
    expect(NAMED.forms).toEqual(['MEM 25 · Cape Coral', 'MEM 25', 'M25']);
    expect(ladder(NAMED, [40, 19, 18, 7, 6, 5, 3, 0]))
      .toEqual(['MEM 25 · Cape Coral', 'MEM 25 · Cape Coral', 'MEM 25', 'MEM 25', 'MEM 25', 'M25', 'M25', 'M25']);
  });

  it('counts the boundary as fitting: the width equal to a form is that form', () => {
    expect(memoryTagFormFor(NAMED, NAMED.text.length)).toBe('MEM 25 · Cape Coral');
    expect(memoryTagFormFor(NAMED, NAMED.text.length - 1)).toBe('MEM 25');
    expect(memoryTagFormFor(NAMED, 'MEM 25'.length)).toBe('MEM 25');
    expect(memoryTagFormFor(NAMED, 'MEM 25'.length - 1)).toBe('M25');
    expect(memoryTagFormFor(NAMED, 'M25'.length)).toBe('M25');
  });

  it('a channel without a name has two forms: the number, then the letter form', () => {
    expect(NO_NAME.forms).toEqual(['MEM 25', 'M25']);
    expect(ladder(NO_NAME, [40, 6, 5, 0])).toEqual(['MEM 25', 'MEM 25', 'M25', 'M25']);
  });

  it('carries every digit of a three-digit channel into each form', () => {
    expect(THREE_DIGIT.forms).toEqual(['MEM 125 · Cape Coral', 'MEM 125', 'M125']);
    // `MEM 125 · Cape Coral` is 20 glyphs, `MEM 125` 7 and `M125` 4.
    expect(ladder(THREE_DIGIT, [20, 19, 7, 6, 4, 3])).toEqual([
      'MEM 125 · Cape Coral', 'MEM 125', 'MEM 125', 'M125', 'M125', 'M125',
    ]);
  });

  it.each([
    ['a named channel', NAMED],
    ['a channel without a name', NO_NAME],
    ['a three-digit channel', THREE_DIGIT],
  ] satisfies [string, MemoryChannelTag][])('%s: never empty, always the longest form that fits', (_name, tag) => {
    const shortest = tag.forms[tag.forms.length - 1];
    for (let chars = -3; chars <= 40; chars += 1) {
      const form = memoryTagFormFor(tag, chars);
      // It fits — or nothing does and the shortest form is the answer, to be clipped.
      expect(form.length <= chars || form === shortest, `width ${chars}`).toBe(true);
      // Nothing longer fits: a longer neighbour would have been chosen.
      expect(tag.forms.some((other) => other.length > form.length && other.length <= chars), `width ${chars}`)
        .toBe(false);
      expect(form.length, `width ${chars}`).toBeGreaterThan(0);
    }
  });

  it('a width below every form returns the shortest one, which the box then clips', () => {
    expect(memoryTagFormFor(NAMED, 0)).toBe('M25');
    expect(memoryTagFormFor(NAMED, Number.NEGATIVE_INFINITY)).toBe('M25');
    expect(memoryTagFormFor(NO_NAME, -1)).toBe('M25');
  });
});
