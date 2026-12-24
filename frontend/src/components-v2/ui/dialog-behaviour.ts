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
  'textarea:not([disabled]), a[href], summary, ' +
  '[tabindex]:not([tabindex="-1"])';

/**
 * MOR-6204: a control CSS hid (the Memory window's group rail below its
 * container breakpoint, `display: none`) still matches the focusable
 * selector but can never take focus — Tab onto it stalls the cycle on a
 * control that is not there. Browsers answer through `checkVisibility`;
 * a browser without it (and the test DOM) gets the same answer from the
 * computed styles, so a control hidden by a stylesheet or a container
 * query is skipped there too (MOR-6318). The content of a folded
 * `<details>` cannot take focus, its `summary` can.
 */
function canTakeFocus(element: HTMLElement): boolean {
  // Only the summary that opens a `<details>` is a control.
  if (element.tagName === 'SUMMARY' && !element.hasAttribute('tabindex')
    && element.parentElement?.querySelector(':scope > summary') !== element) return false;
  if (typeof element.checkVisibility === 'function') {
    return element.checkVisibility({ checkVisibilityCSS: true });
  }
  // `visibility` is inherited, so the element's own computed value answers.
  if (getComputedStyle(element).visibility === 'hidden') return false;
  let child: HTMLElement = element;
  for (let node: HTMLElement | null = element; node !== null; node = node.parentElement) {
    if (node.hidden || getComputedStyle(node).display === 'none') return false;
    if (node !== child && node instanceof HTMLDetailsElement && !node.open
      && child !== node.querySelector(':scope > summary')) return false;
    child = node;
  }
  return true;
}

/** Focusable controls inside `container`, in tab order. */
export function queryFocusable(
  container: ParentNode,
  selector: string = FOCUSABLE_SELECTOR,
): HTMLElement[] {
  return [...container.querySelectorAll<HTMLElement>(selector)].filter(canTakeFocus);
}

/**
 * Wrap Tab around inside `container`. Returns true only when the trap
 * moved focus (callers then stop there); false means the browser's own
 * Tab step applies and the caller must NOT preventDefault — otherwise
 * focus freezes on the control it already holds (MOR-6205: Tab did
 * nothing in the middle of the cycle). Escape and other keys are left
 * to the caller.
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
    return true;
  }
  if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
    return true;
  }
  if (extras.length > 0) {
    const index = nodes.indexOf(document.activeElement as HTMLElement);
    if (index >= 0) {
      event.preventDefault();
      const step = event.shiftKey ? -1 : 1;
      nodes[(index + step + nodes.length) % nodes.length].focus();
      return true;
    }
  }
  return false;
}

/**
 * True when an Escape keypress already belongs to an overlay sitting on
 * top of the dialog (MOR-6205): a `UiMenu` list (`role="menu"`) or a
 * confirm popup (`ConfirmDialog`, `role="alertdialog"`). The dialog
 * must not close underneath: Escape closes only the topmost thing.
 * Same ask-the-control-first shape as `fieldClaimsEscape`.
 *
 * A closed native select must NOT claim Escape: `UiSelect` renders a
 * plain `<select>`, and an open select popup handles Escape inside the
 * browser — no keydown reaches the page — so any Escape keydown the
 * page sees from a select comes from a closed one and must close the
 * dialog (MOR-6205: the Store dialog opens with its channel select
 * focused, and Escape did nothing).
 */
export function topOverlayClaimsEscape(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return target.closest('[role="menu"], [role="alertdialog"]') !== null;
}

/**
 * MOR-6204: the TOPMOST modal dialog owns Tab and Escape. Two dialogs can
 * cover the layout at once — the Memory window's name dialog sits on top of
 * the window's own dialog frame — and every dialog's window-level key
 * handler would otherwise act on the same keypress: Tab hijacked into the
 * covered dialog's cycle, Escape closing the whole window instead of the
 * name dialog. Each open dialog registers here; a covered dialog leaves
 * every key to the one on top.
 */
const modalStack: object[] = [];

export interface ModalSeat {
  /** True while this dialog is the topmost open modal. */
  isTopmost(): boolean;
  /** Idempotent release (a close racing the component's unmount). */
  release(): void;
}

/** Registers one open modal dialog on top of the stack. */
export function pushModalDialog(): ModalSeat {
  const token = {};
  modalStack.push(token);
  let released = false;
  return {
    isTopmost: () => modalStack[modalStack.length - 1] === token,
    release: () => {
      if (released) return;
      released = true;
      const index = modalStack.indexOf(token);
      if (index !== -1) modalStack.splice(index, 1);
    },
  };
}

/**
 * MOR-6204 SAFETY: the global force-off UNKEY (`data-tx-force-off`,
 * AppGlobalHost) lives outside every dialog panel but must stay reachable
 * while a dialog is modal — a dialog must never cost the operator the
 * ability to unkey. It joins the dialog's Tab cycle as the one allowed
 * step outside the panel.
 */
export function queryForceOffControl(): HTMLElement[] {
  const control = document.querySelector<HTMLElement>('[data-tx-force-off]');
  return control === null ? [] : [control];
}

/**
 * A key that started on the force-off UNKEY while a modal layer is open
 * (MOR-6204 SAFETY): Tab steps back into the layer's own controls, Enter
 * and Space keep their default action (UNKEY fires) but do not leak to the
 * layout shortcuts, every other key is cancelled. Returns false when the
 * key did not start there.
 */
export function handleForceOffKey(event: KeyboardEvent, nodes: readonly HTMLElement[]): boolean {
  if (!(event.target instanceof HTMLElement) || !event.target.closest('[data-tx-force-off]')) {
    return false;
  }
  event.stopPropagation();
  if (event.key === 'Enter' || event.key === ' ') return true;
  event.preventDefault();
  if (event.key === 'Tab') (event.shiftKey ? nodes[nodes.length - 1] : nodes[0])?.focus();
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
