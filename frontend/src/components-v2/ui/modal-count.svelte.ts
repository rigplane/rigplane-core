/**
 * How many modal dialogs currently cover the layout (MOR-6204).
 *
 * The App-global force-off UNKEY (AppGlobalHost) shows on transmit only
 * while a modal dialog covers the desktop UNKEY button — a plain transmit
 * on the desktop or phone with no dialog open keeps the pre-MOR-6204 look.
 * Dialogs register here while open; the host only reads.
 */

import { untrack } from 'svelte';

let openCount = $state(0);

/** Whether at least one modal dialog covers the layout right now. */
export function modalDialogOpen(): boolean {
  return openCount > 0;
}

/**
 * Registers one open modal dialog and returns its release. Safe against a
 * double release (a close racing the component's unmount). The counter
 * moves untracked: a dialog usually registers from inside its own $effect,
 * and a tracked read-modify-write would re-trigger that very effect.
 */
export function modalDialogOpened(): () => void {
  untrack(() => { openCount += 1; });
  let released = false;
  return () => {
    if (released) return;
    released = true;
    untrack(() => { openCount = Math.max(0, openCount - 1); });
  };
}
