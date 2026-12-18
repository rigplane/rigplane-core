import type { MemoryChannelTag } from '$lib/types/state';

/**
 * A form fits a box when its measured width is at most the box's layout
 * width plus this slack. Both are whole pixels, each rounded from its own
 * fractional layout value: the FTX-1's tray tab measures its text at 146 px
 * and its box at 145.95 px.
 */
export const MEMORY_TAG_FIT_SLACK_PX = 1;

/**
 * MOR-5853 — the form of the memory tag that fits a box `availableWidth`
 * layout pixels wide: the longest of the tag's forms that does, each judged
 * by its OWN measured width (`formWidths`: one per form, in `forms` order,
 * read in the face's font — a glyph count cannot tell `MEM 25` from `M25` in
 * a proportional font). A form without a measurement never counts as
 * fitting. When not even the shortest one does, that shortest one — never
 * an empty label; the box clips it.
 */
export function memoryTagFormFor(
  tag: MemoryChannelTag,
  formWidths: readonly (number | undefined)[],
  availableWidth: number,
): string {
  const room = availableWidth + MEMORY_TAG_FIT_SLACK_PX;
  const index = tag.forms.findIndex(
    (_form, i) => formWidths[i] !== undefined && formWidths[i] <= room,
  );
  return tag.forms[index === -1 ? tag.forms.length - 1 : index];
}
