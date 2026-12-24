/**
 * MOR-6208: UiDialog — header, body, footer shell (spec §5).
 * Close in every state, Esc closes, focus stays inside and returns to the
 * opener, backdrop closes, footer buttons right-aligned, phone full
 * screen, 556px (606px wide), no clipped text, accessible name.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { mount, unmount, flushSync, tick, createRawSnippet } from 'svelte';
// @ts-expect-error -- Svelte does not publish types for its reactive test harness.
import { proxy } from 'svelte/internal/client';

import UiDialog from '../UiDialog.svelte';
import UiMenu from '../UiMenu.svelte';
import ConfirmDialog from '../../dialogs/ConfirmDialog.svelte';
import { modalDialogOpen } from '../modal-count.svelte';

const body = (html: string) => createRawSnippet(() => ({ render: () => `<div>${html}</div>` }));

const mounted: ReturnType<typeof mount>[] = [];

function setup(props: Record<string, unknown> = {}) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const onClose = vi.fn();
  const values = proxy({
    open: true,
    title: 'Edit channel',
    onClose,
    children: body('<button type="button">First</button><button type="button">Second</button>'),
    ...props,
  });
  const component = mount(UiDialog, { target, props: values });
  mounted.push(component);
  flushSync();
  return { target, onClose, values, component };
}

function panel(target: HTMLElement): HTMLElement | null {
  return target.querySelector('[role="dialog"]');
}

describe('UiDialog', () => {
  afterEach(() => {
    // Unmount: a live dialog keeps a window Escape handler that would
    // swallow the next test's keypress via stopPropagation.
    while (mounted.length) unmount(mounted.pop()!);
    document.body.innerHTML = '';
  });

  it('renders nothing when closed', () => {
    const { target } = setup({ open: false });
    expect(panel(target)).toBeNull();
  });

  it('names itself from the title', () => {
    const { target } = setup();
    const el = panel(target)!;
    expect(el.getAttribute('aria-modal')).toBe('true');
    const labelledBy = el.getAttribute('aria-labelledby');
    expect(labelledBy).toBeTruthy();
    expect(target.querySelector(`#${labelledBy}`)?.textContent).toBe('Edit channel');
  });

  it('Close is a framed icon button', () => {
    // Owner window style: the dialog's close cross carries the icon
    // variant's frame.
    const { target } = setup();
    const cross = target.querySelector('[data-testid="ui-dialog-close"]')!;
    expect(cross.classList.contains('is-icon')).toBe(true);
  });

  it('offers Close in every state, even with a busy footer', async () => {
    const { target, onClose } = setup({
      footer: body('<button type="button" disabled>Saving…</button>'),
    });
    await tick();
    const cross = target.querySelector('[data-testid="ui-dialog-close"]')!;
    expect(cross).not.toBeNull();
    expect(cross.hasAttribute('disabled')).toBe(false);
    expect(cross.getAttribute('aria-disabled')).toBeNull();
    (cross as HTMLButtonElement).click();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('Esc closes from a focused control and from the panel itself', () => {
    const { target, onClose } = setup();
    const first = target.querySelector('.ui-body button')!;
    first.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
    );
    expect(onClose).toHaveBeenCalledTimes(1);

    onClose.mockClear();
    panel(target)!.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
    );
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('Esc in a filled field clears it and keeps the dialog; the next Esc closes', async () => {
    const { default: EscHarness } = await import('./EscHarness.svelte');
    const target = document.createElement('div');
    document.body.appendChild(target);
    const onClose = vi.fn();
    mounted.push(mount(EscHarness, { target, props: { onClose } }));
    flushSync();
    await tick();

    const field = target.querySelector('.ui-body input') as HTMLInputElement;
    expect(field.value).toBe('abc');
    field.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
    );
    await tick();
    expect(field.value).toBe('');
    expect(onClose).not.toHaveBeenCalled();

    field.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
    );
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('backdrop click closes; a click inside does not', () => {
    const { target, onClose } = setup();
    target.querySelector('[data-testid="ui-dialog-backdrop"]')!.dispatchEvent(
      new MouseEvent('click', { bubbles: true }),
    );
    expect(onClose).toHaveBeenCalledTimes(1);
    panel(target)!.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('keeps Tab inside the dialog', async () => {
    const { target } = setup();
    await tick();
    const buttons = [...target.querySelectorAll('button')];
    const last = buttons[buttons.length - 1];
    last.focus();
    expect(document.activeElement).toBe(last);
    last.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true }),
    );
    expect(panel(target)!.contains(document.activeElement)).toBe(true);
  });

  it('leaves a middle Tab to the browser instead of freezing focus (MOR-6205)', async () => {
    const { target, onClose } = setup();
    await tick();
    // DOM order: the header Close, then First, then Second — First sits
    // in the middle of the cycle. jsdom never moves focus by itself, so
    // the contract here is only that the dialog does NOT cancel the key:
    // a real browser then walks to Second (the journey step proves it).
    const first = target.querySelector<HTMLElement>('.ui-body button')!;
    first.focus();
    const tab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
    first.dispatchEvent(tab);
    expect(tab.defaultPrevented).toBe(false);
    expect(onClose).not.toHaveBeenCalled();
  });

  it('registers the modal count while open, so the force-off UNKEY shows (MOR-6205)', async () => {
    expect(modalDialogOpen()).toBe(false);
    const { component } = setup();
    await tick();
    expect(modalDialogOpen()).toBe(true);
    unmount(component);
    await tick();
    expect(modalDialogOpen()).toBe(false);
  });

  it('Escape on a menu above the dialog does not close the dialog (MOR-6205)', async () => {
    const { onClose } = setup();
    await tick();
    const layer = document.createElement('div');
    layer.setAttribute('data-testid', 'ui-menu-layer');
    const menu = document.createElement('div');
    menu.setAttribute('role', 'menu');
    const row = document.createElement('button');
    row.textContent = 'Tune';
    menu.appendChild(row);
    layer.appendChild(menu);
    document.body.appendChild(layer);
    try {
      row.focus();
      row.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
      );
      expect(onClose).not.toHaveBeenCalled();
    } finally {
      layer.remove();
    }
  });

  it('Escape on a confirm popup above the dialog does not close the dialog (MOR-6205)', async () => {
    const { onClose } = setup();
    await tick();
    const popup = document.createElement('div');
    popup.setAttribute('role', 'alertdialog');
    const confirm = document.createElement('button');
    confirm.textContent = 'OK';
    popup.appendChild(confirm);
    document.body.appendChild(popup);
    try {
      confirm.focus();
      confirm.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
      );
      expect(onClose).not.toHaveBeenCalled();
    } finally {
      popup.remove();
    }
  });

  it('Escape on a focused closed select closes the dialog (MOR-6205 regression)', async () => {
    const { target, onClose } = setup();
    await tick();
    // Fails before the fix (the closed select claimed Escape, so the
    // dialog stayed open): an open select popup handles Escape inside the
    // browser and no keydown reaches the page, so a keydown from a select
    // is a closed one and must close the dialog — the Store dialog opens
    // with its channel select focused.
    const select = document.createElement('select');
    target.querySelector('.ui-body')!.appendChild(select);
    select.focus();
    select.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
    );
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('focuses the first body control on open, not the header Close', async () => {
    const { target } = setup();
    await tick();
    const first = target.querySelector('.ui-body button')!;
    expect(document.activeElement).toBe(first);
  });

  it('returns focus to the opener on close', async () => {
    const opener = document.createElement('button');
    opener.textContent = 'Open';
    document.body.appendChild(opener);
    opener.focus();

    const { component } = setup();
    await tick();
    expect(panel(document.body)).not.toBeNull();
    unmount(component);
    await tick();
    expect(document.activeElement).toBe(opener);
    opener.remove();
  });

  it('renders the footer', () => {
    const { target } = setup({
      footer: body('<button type="button">Cancel</button>'),
    });
    expect(target.querySelector('[data-testid="ui-dialog-footer"]')?.textContent).toContain(
      'Cancel',
    );
  });

  it('renders the optional meta text beside the title, left of Close', () => {
    const { target } = setup({ meta: body('444.825 000 FM') });
    const header = target.querySelector('.ui-header')!;
    const meta = header.querySelector('.ui-meta')!;
    expect(meta.textContent).toContain('444.825 000 FM');
    const title = header.querySelector('h1')!;
    const close = header.querySelector('[data-testid="ui-dialog-close"]')!;
    expect(title.compareDocumentPosition(meta) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(meta.compareDocumentPosition(close) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('renders no meta slot by default', () => {
    const { target } = setup();
    expect(target.querySelector('.ui-meta')).toBeNull();
  });

  it('wide dialogs take the transfer width', () => {
    const { target } = setup({ wide: true });
    expect(panel(target)!.classList.contains('is-wide')).toBe(true);
  });

  describe('a menu or confirm open on top owns the keyboard (MOR-6318)', () => {
    const press = (key: string, shiftKey = false) => {
      const event = new KeyboardEvent('keydown', { key, shiftKey, bubbles: true, cancelable: true });
      (document.activeElement ?? document.body).dispatchEvent(event);
      flushSync();
    };

    async function over(overlay: 'menu' | 'confirm') {
      const dialog = setup();
      await tick();
      const target = document.createElement('div');
      document.body.appendChild(target);
      const onClose = vi.fn();
      const component = overlay === 'menu'
        ? mount(UiMenu, {
            target,
            props: {
              open: true, label: 'Actions', onAction: vi.fn(), onClose,
              items: [{ id: 'a', label: 'Tune' }, { id: 'b', label: 'Copy' }, { id: 'c', label: 'Wipe', disabled: true }],
            },
          })
        : mount(ConfirmDialog, {
            target,
            props: {
              open: true, message: 'Clear it?', confirmLabel: 'Clear', cancelLabel: 'Cancel',
              onConfirm: vi.fn(), onCancel: onClose,
            },
          });
      mounted.push(component);
      flushSync();
      await tick();
      return { dialog, target, onClose };
    }

    it.each(['menu', 'confirm'] as const)('Tab and Shift+Tab stay in the %s', async (overlay) => {
      const { target } = await over(overlay);
      const [first, second] = [...target.querySelectorAll('button')];
      expect(document.activeElement).toBe(first);
      press('Tab', true);
      expect(document.activeElement).toBe(second);
      press('Tab');
      expect(document.activeElement).toBe(first);
    });

    it.each(['menu', 'confirm'] as const)('Escape closes only the %s', async (overlay) => {
      const { dialog, onClose } = await over(overlay);
      press('Escape');
      expect(onClose).toHaveBeenCalledTimes(1);
      expect(dialog.onClose).not.toHaveBeenCalled();
    });

    it('Escape reaches the menu after focus was lost to the page', async () => {
      const { dialog, onClose } = await over('menu');
      (document.activeElement as HTMLElement).blur();
      press('Escape');
      expect(onClose).toHaveBeenCalledTimes(1);
      expect(dialog.onClose).not.toHaveBeenCalled();
    });

    it.each(['menu', 'confirm'] as const)('the force-off UNKEY is a step of the %s cycle', async (overlay) => {
      const unkey = document.createElement('button');
      unkey.setAttribute('data-tx-force-off', '');
      document.body.appendChild(unkey);
      const { target } = await over(overlay);
      press('Tab', true);
      expect(document.activeElement).toBe(unkey);
      press('Tab');
      expect(document.activeElement).toBe(target.querySelector('button'));
    });
  });
});
