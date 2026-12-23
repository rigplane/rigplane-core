/**
 * Shared dialog behaviour for the window elements (MOR-6208).
 *
 * Grown out of `semantic/FrequencyEntryDialog.svelte` and
 * `components-v2/dialogs/ConfirmDialog.svelte` (spec §1: no third dialog
 * frame beside them): the focus trap, the opener snapshot/restore, and
 * the backdrop-click check live here so every dialog shares one
 * implementation. The two older dialogs keep their own selectors and
 * Escape semantics — this module changes neither.
 */

/** Default focusable selector for a dialog panel. */
export const FOCUSABLE_SELECTOR =
  'button:not([disabled]), input:not([disabled]), select:not([disabled]), ' +
  'textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/**
 * MOR-6204: a control CSS hid (the Memory window's group rail below its
 * container breakpoint, `display: none`) still matches the focusable
 * selector but can never take focus — Tab onto it stalls the cycle on a
 * control that is not there. Browsers answer through `checkVisibility`; a
 * layout-less test DOM falls back to the inline-style/hidden walk.
 */
function canTakeFocus(element: HTMLElement): boolean {
  for (let node: HTMLElement | null = element; node !== null; node = node.parentElement) {
    if (node.hidden || node.style.display === 'none' || node.style.visibility === 'hidden') {
      return false;
    }
  }
  return typeof element.checkVisibility !== 'function'
    || element.checkVisibility({ checkVisibilityCSS: true });
}

/** Focusable controls inside `container`, in tab order. */
export function queryFocusable(
  container: ParentNode,
  selector: string = FOCUSABLE_SELECTOR,
): HTMLElement[] {
  return [...container.querySelectorAll<HTMLElement>(selector)].filter(canTakeFocus);
}

/**
 * Wrap Tab around inside `container`. Returns true when the key was Tab
 * and the trap handled it (callers then stop there); Escape and other
 * keys are left to the caller.
 *
 * MOR-6204 SAFETY: `extras` appends focusable controls that live OUTSIDE
 * the container but must stay reachable while the dialog is modal (the
 * global force-off UNKEY). With extras present the whole combined list is
 * one deterministic cycle, so Tab can step out of the panel onto exactly
 * that control and back — never onto arbitrary chrome behind the dialog.
 * Without extras the legacy first/last wrap is byte-identical.
 */
export function trapTab(
  container: ParentNode,
  event: KeyboardEvent,
  selector?: string,
  extras: readonly HTMLElement[] = [],
): boolean {
  if (event.key !== 'Tab') return false;
  const nodes = [...queryFocusable(container, selector), ...extras];
  if (nodes.length === 0) {
    event.preventDefault();
    (container as HTMLElement).focus?.();
    return true;
  }
  const first = nodes[0];
  const last = nodes[nodes.length - 1];
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  } else if (extras.length > 0) {
    const index = nodes.indexOf(document.activeElement as HTMLElement);
    if (index >= 0) {
      event.preventDefault();
      const step = event.shiftKey ? -1 : 1;
      nodes[(index + step + nodes.length) % nodes.length].focus();
    }
  }
  return true;
}

/** Remember who holds focus so the dialog can hand it back on close. */
export function snapshotOpener(explicit: HTMLElement | null = null): HTMLElement | null {
  if (explicit) return explicit;
  return document.activeElement instanceof HTMLElement ? document.activeElement : null;
}

/** True for a click directly on the backdrop, not inside the panel. */
export function isBackdropClick(event: MouseEvent): boolean {
  return event.target === event.currentTarget;
}

/**
 * True when the Escape key starts in a non-empty marked field (spec §5:
 * Esc clears the field first, the next Esc closes the dialog).
 *
 * The dialog sees Escape in the capture phase, before the field's own
 * bubble handler runs, so it must ask the field first: a marked field
 * with text claims this keypress and the dialog leaves it alone. The
 * field clears itself (and swallows its own bubble copy); an empty field
 * claims nothing and the dialog closes.
 */
export function fieldClaimsEscape(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const field = target.closest('[data-ui-clear-first]');
  if (!field) return false;
  const input = field instanceof HTMLInputElement ? field : field.querySelector('input');
  return !!input && input.value !== '';
}
