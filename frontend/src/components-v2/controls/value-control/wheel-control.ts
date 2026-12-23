import type { ScalarStepInput } from '../../../primitives/scalar/continuous-scalar.svelte';

interface WheelView { readonly editable: boolean; readonly interactionEpoch?: number }
interface WheelLease { readonly view: WheelView; wheel(event: ScalarStepInput): void }
interface WheelControl { readonly view: WheelView | null | undefined; readonly lease: WheelLease }

export function wheelControl(node: HTMLElement, initial: WheelControl) {
  let options = initial;
  // MOR-2507: every value-control renderer mounts this action on its
  // focusable element; while editable, that element consumes all four
  // arrow keys (Shift = fine step) and declares them for the global
  // shortcut layer. A non-editable control (tabindex -1, aria-disabled)
  // consumes nothing, so the declaration retracts — RadioLayout focuses
  // such controls programmatically.
  function syncArrowOwnership(): void {
    if (options.view?.editable) node.setAttribute('data-owns-arrows', 'both shift');
    else node.removeAttribute('data-owns-arrows');
  }
  syncArrowOwnership();
  let armed = false;
  let epoch = initial.view?.interactionEpoch;
  let lastTime = 0;
  let lastDirection = 0;
  const originalTitle = node.getAttribute('title');
  const WHEEL_HINT = 'Click or press Enter to adjust with the wheel';

  function disarm() {
    armed = false;
    lastTime = 0;
    lastDirection = 0;
    node.dataset.wheelArmed = 'false';
    syncIdleTitle();
  }
  // MOR-6188: the idle `title` carries the wheel hint only while the wheel
  // can adjust the control. A non-editable control is under the pointer (its
  // renderer wrapper's `title`, the disabled reason, is the tooltip to show),
  // and a `title` on the inner element would win over the wrapper's.
  function syncIdleTitle(): void {
    const hint = options.view?.editable ? WHEEL_HINT : null;
    const title = [originalTitle, hint].filter(Boolean).join(' · ');
    if (title === '') node.removeAttribute('title');
    else node.title = title;
  }
  function current() {
    const view = options.lease.view;
    if (!view.editable || view.interactionEpoch !== epoch) disarm();
    epoch = view.interactionEpoch;
    return view.editable;
  }
  function arm() {
    if (!current()) return;
    armed = true;
    node.focus({ preventScroll: true });
    // MOR-2522: arming must not paint an inline outline frame — inline style
    // beats every stylesheet rule, so the owner could not override the
    // rectangle it drew. The dataset attribute is the only arming signal;
    // value-control.css lights the control from it.
    node.dataset.wheelArmed = 'true';
    node.title = 'Wheel adjustment active · Esc to finish';
  }
  function pointer(event: PointerEvent) {
    if (event.button !== 0 || event.isPrimary === false) return;
    if (!current()) {
      // MOR-6188: a disabled control is under the pointer now, so a press
      // reaches it the way it reaches an editable one. Keep that press from
      // focusing a control that cannot be adjusted: mouse focus used to be
      // unreachable while the wrapper ignored pointer events, and a focused
      // control swallows Enter and Space in `key` below even when `arm`
      // refuses it.
      event.preventDefault();
      return;
    }
    arm();
  }
  function key(event: KeyboardEvent) {
    // MOR-2754: the Escape that ends a wheel adjustment is consumed here —
    // without this, it bubbles to the window layer and fires the global
    // clear_rit_xit binding. A bare Escape on an unarmed control passes
    // through untouched.
    if (event.key === 'Escape') {
      const wasArmed = armed;
      disarm();
      if (wasArmed) {
        event.preventDefault();
        event.stopImmediatePropagation();
      }
    }
    else if ((event.key === 'Enter' || event.key === ' ') && !event.repeat) {
      arm();
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }
  function wheel(event: WheelEvent) {
    if (!current() || !armed || event.ctrlKey || event.metaKey || event.shiftKey
      || !Number.isFinite(event.deltaY) || event.deltaY === 0
      || Math.abs(event.deltaX) >= Math.abs(event.deltaY)) return;
    const scale = event.deltaMode === 0 ? 1 : event.deltaMode === 1 ? 40 : event.deltaMode === 2 ? 800 : 0;
    if (scale === 0) return;
    const magnitude = Math.abs(event.deltaY) * scale;
    const direction = event.deltaY > 0 ? -1 : 1;
    const elapsed = event.timeStamp - lastTime;
    const burst = lastDirection === direction && elapsed > 0 && elapsed < 160;
    const steps = Math.min(8, Math.max(1, Math.floor(magnitude / 120),
      burst ? Math.floor(magnitude / Math.max(8, elapsed)) : 1));
    lastTime = event.timeStamp;
    lastDirection = direction;
    event.preventDefault();
    options.lease.wheel({ direction, fine: false, steps });
  }
  disarm();
  node.addEventListener('pointerdown', pointer, true);
  node.addEventListener('keydown', key, true);
  node.addEventListener('wheel', wheel, { passive: false });
  node.addEventListener('blur', disarm);
  node.addEventListener('pointerleave', disarm);
  node.ownerDocument.defaultView?.addEventListener('blur', disarm);
  return {
    update(next: WheelControl) {
      if (next.lease !== options.lease) disarm();
      options = next;
      syncArrowOwnership();
      if (!next.view?.editable || next.view.interactionEpoch !== epoch) disarm();
      // MOR-6188: editable again and idle — the wheel hint returns to the title.
      else if (!armed) syncIdleTitle();
      epoch = next.view?.interactionEpoch;
    },
    destroy() {
      disarm();
      node.removeEventListener('pointerdown', pointer, true);
      node.removeEventListener('keydown', key, true);
      node.removeEventListener('wheel', wheel);
      node.removeEventListener('blur', disarm);
      node.removeEventListener('pointerleave', disarm);
      node.ownerDocument.defaultView?.removeEventListener('blur', disarm);
      delete node.dataset.wheelArmed;
      if (originalTitle === null) node.removeAttribute('title');
      else node.title = originalTitle;
    },
  };
}
