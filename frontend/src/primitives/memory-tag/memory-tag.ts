import { getContext, setContext } from 'svelte';
import type { MemoryChannelTag } from '$lib/types/state';

/**
 * MOR-5872 — the memory tag's way back to the VFO. While the radio tunes a
 * memory the tag is a button that returns it to the VFO; the action and its
 * already-localized name (this primitive is i18n-blind) arrive from the one
 * composition point that owns them (`lib/runtime/commands/panel-commands.ts:
 * memoryTagLeave`), so no face wires the click its own way.
 *
 * A Svelte context rather than a prop for the same reason `stage-scale.ts`
 * publishes the stage scale: every face hands the tag its box and nothing
 * else. A GETTER, so the tag's `$derived` re-runs when the capability or the
 * locale changes.
 */
export interface MemoryTagLeave {
  /** Already-localized name of the action: the tooltip and the
   *  screen-reader label of the button. */
  readonly label: string;
  readonly run: () => void;
}

/** Returns the action while the radio can leave the memory mode, else `null`
 *  — and `null` keeps the tag a plain label. */
export type MemoryTagLeaveSource = () => MemoryTagLeave | null;

/** Exported so a test can supply the action through `mount`'s `context`
 *  option, the way `SURFACE_PLAN_CONTEXT_KEY` carries a surface plan. */
export const MEMORY_TAG_LEAVE_CONTEXT_KEY = Symbol('MemoryTagLeave');
const NO_LEAVE: MemoryTagLeaveSource = () => null;

/** The composition root hands the memory tag its way back to the VFO. */
export function provideMemoryTagLeave(source: MemoryTagLeaveSource): void {
  setContext(MEMORY_TAG_LEAVE_CONTEXT_KEY, source);
}

/** The provided action, or none: a tag mounted outside a composition root
 *  (a standalone component mount) is always a plain label. */
export function useMemoryTagLeave(): MemoryTagLeaveSource {
  return getContext<MemoryTagLeaveSource | undefined>(MEMORY_TAG_LEAVE_CONTEXT_KEY) ?? NO_LEAVE;
}

/** MOR-5861 — the localized explanation of a tag RigPlane selected on a radio
 *  that does not report its memory mode; provided like the way back. */
export type MemoryTagNoteSource = () => string | null;
const MEMORY_TAG_NOTE_CONTEXT_KEY = Symbol('MemoryTagNote');

export function provideMemoryTagNote(source: MemoryTagNoteSource): void {
  setContext(MEMORY_TAG_NOTE_CONTEXT_KEY, source);
}

export function useMemoryTagNote(): MemoryTagNoteSource {
  return getContext<MemoryTagNoteSource | undefined>(MEMORY_TAG_NOTE_CONTEXT_KEY) ?? (() => null);
}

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
