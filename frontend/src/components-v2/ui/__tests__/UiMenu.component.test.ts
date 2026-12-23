/**
 * MOR-6208: UiMenu — popup list of actions (spec §5).
 * role=menu, arrow keys move between enabled rows, Esc closes and returns
 * focus, disabled rows are skipped and inert, every row has a name.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { mount, unmount, flushSync, tick } from 'svelte';
// @ts-expect-error -- Svelte does not publish types for its reactive test harness.
import { proxy } from 'svelte/internal/client';

import UiMenu from '../UiMenu.svelte';
import type { UiMenuItem } from '../UiMenu.svelte';

const ITEMS: UiMenuItem[] = [
  { id: 'tune', label: 'Tune' },
  { id: 'edit', label: 'Edit channel' },
  { id: 'wipe', label: 'Delete', disabled: true },
  { id: 'copy', label: 'Copy to…' },
];

function setup(props: Record<string, unknown> = {}) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const onAction = vi.fn();
  const onClose = vi.fn();
  const values = proxy({ open: true, label: 'Channel actions', items: ITEMS, onAction, onClose, ...props });
  const component = mount(UiMenu, { target, props: values });
  flushSync();
  return { target, onAction, onClose, values, component };
}

function rows(target: HTMLElement): HTMLButtonElement[] {
  return [...target.querySelectorAll('[role="menuitem"]')] as HTMLButtonElement[];
}

describe('UiMenu', () => {
  afterEach(() => {
    document.body.innerHTML = '';
  });

  it('renders nothing when closed', () => {
    const { target } = setup({ open: false });
    expect(target.querySelector('[role="menu"]')).toBeNull();
  });

  it('names the menu and every row', () => {
    const { target } = setup();
    const menu = target.querySelector('[role="menu"]')!;
    expect(menu.getAttribute('aria-label')).toBe('Channel actions');
    expect(rows(target).map((row) => row.textContent?.trim())).toEqual([
      'Tune',
      'Edit channel',
      'Delete',
      'Copy to…',
    ]);
  });

  it('focuses the first enabled row on open', async () => {
    const { target } = setup();
    await tick();
    expect(document.activeElement).toBe(rows(target)[0]);
  });

  it('arrow keys move between enabled rows and wrap around', async () => {
    const { target } = setup();
    await tick();
    const menu = target.querySelector('[role="menu"]')!;
    const down = () =>
      (document.activeElement as HTMLElement).dispatchEvent(
        new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true, cancelable: true }),
      );

    down(); // Tune -> Edit
    expect(document.activeElement).toBe(rows(target)[1]);
    down(); // Edit -> Copy (Delete is disabled)
    expect(document.activeElement).toBe(rows(target)[3]);
    down(); // Copy -> wraps to Tune
    expect(document.activeElement).toBe(rows(target)[0]);

    (document.activeElement as HTMLElement).dispatchEvent(
      new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true, cancelable: true }),
    );
    expect(document.activeElement).toBe(rows(target)[3]);
    expect(menu.contains(document.activeElement)).toBe(true);
  });

  it('disabled rows cannot be activated', () => {
    const { target, onAction } = setup();
    const disabled = rows(target)[2];
    expect(disabled.getAttribute('aria-disabled')).toBe('true');
    disabled.click();
    expect(onAction).not.toHaveBeenCalled();
  });

  it('choosing a row reports its id', () => {
    const { target, onAction } = setup();
    rows(target)[1].click();
    expect(onAction).toHaveBeenCalledWith('edit');
  });

  it('Esc closes and returns focus to the opener', async () => {
    const opener = document.createElement('button');
    opener.textContent = 'Open';
    document.body.appendChild(opener);
    opener.focus();

    const { onClose, component } = setup();
    await tick();
    (document.activeElement as HTMLElement).dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
    );
    expect(onClose).toHaveBeenCalledTimes(1);
    unmount(component);
    await tick();
    expect(document.activeElement).toBe(opener);
    opener.remove();
  });

  it('keeps the full text of long labels', () => {
    const long = 'A very long channel label that must wrap instead of clipping';
    const { target } = setup({ items: [{ id: 'long', label: long }] });
    expect(rows(target)).toHaveLength(1);
    expect(rows(target)[0].textContent).toContain(long);
  });

  it('clicking outside the list closes the menu', () => {
    const { target, onClose } = setup();
    target.querySelector('[data-testid="ui-menu-layer"]')!.dispatchEvent(
      new MouseEvent('click', { bubbles: true }),
    );
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
