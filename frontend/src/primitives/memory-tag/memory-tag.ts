import type { MemoryChannelTag } from '$lib/types/state';

/**
 * MOR-5853 — the form of the memory tag that fits a box `availableChars`
 * glyphs wide: the longest of the tag's forms that does. When not even the
 * shortest one does, that shortest one — never an empty label; the box clips
 * it. `availableChars` is a whole glyph count; a narrower box, whatever its
 * face, always reads the same.
 */
export function memoryTagFormFor(tag: MemoryChannelTag, availableChars: number): string {
  return tag.forms.find((form) => form.length <= availableChars)
    ?? tag.forms[tag.forms.length - 1];
}
