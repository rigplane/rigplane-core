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
import { readFileSync } from 'node:fs';
import { dirname, resolve as resolvePath } from 'node:path';
import { fileURLToPath } from 'node:url';

import UiDialog from '../UiDialog.svelte';

const here = dirname(fileURLToPath(import.meta.url));
const sveltePath = resolvePath(here, '..', 'UiDialog.svelte');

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

  it('pins the meta look off the real stylesheet', () => {
    const source = readFileSync(sveltePath, 'utf8');
    const style = source.match(/<style>([\s\S]*)<\/style>/);
    expect(style, 'UiDialog.svelte must carry its <style> block').not.toBeNull();
    const css = style![1];
    expect(css).toMatch(/\.ui-meta\s*\{[^}]*color:\s*var\(--ui-text-soft\)/);
    expect(css).toMatch(/\.ui-meta\s*\{[^}]*font-size:\s*13px/);
  });

  it('wide dialogs take the transfer width', () => {
    const { target } = setup({ wide: true });
    expect(panel(target)!.classList.contains('is-wide')).toBe(true);
  });
});
