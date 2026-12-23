/**
 * MOR-6208: UiSelect — native select styled as a field (spec §2).
 * Label association, option list, value binding, disabled (still under
 * the pointer), accessible name.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { mount, flushSync, tick } from 'svelte';
// @ts-expect-error -- Svelte does not publish types for its reactive test harness.
import { proxy } from 'svelte/internal/client';

import UiSelect from '../UiSelect.svelte';

const OPTIONS = [
  { value: 'fm', label: 'FM' },
  { value: 'usb', label: 'USB' },
  { value: 'cw', label: 'CW' },
];

function setup(props: Record<string, unknown> = {}) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const values = proxy({ value: 'fm', options: OPTIONS, ...props });
  mount(UiSelect, { target, props: values });
  flushSync();
  return { target, values };
}

function select(target: HTMLElement): HTMLSelectElement {
  return target.querySelector('select')!;
}

describe('UiSelect', () => {
  afterEach(() => {
    document.body.innerHTML = '';
  });

  it('renders every option and the bound value', () => {
    const { target } = setup({ label: 'Mode' });
    const el = select(target);
    expect([...el.options].map((o) => o.text)).toEqual(['FM', 'USB', 'CW']);
    expect(el.value).toBe('fm');
    expect(target.querySelector('label')?.textContent).toBe('Mode');
    expect(el.getAttribute('aria-label')).toBe('Mode');
  });

  it('notifies on change with the new value', async () => {
    const onchange = vi.fn();
    const { target, values } = setup({ label: 'Mode', onchange });
    const el = select(target);
    el.value = 'cw';
    el.dispatchEvent(new Event('change', { bubbles: true }));
    await tick();
    expect(values.value).toBe('cw');
    expect(onchange).toHaveBeenCalledWith('cw');
  });

  it('disabled selects stay under the pointer and refuse to open', () => {
    const { target } = setup({ label: 'Mode', disabled: true, title: 'Read only' });
    const el = select(target);
    expect(el.getAttribute('aria-disabled')).toBe('true');
    expect(el.getAttribute('title')).toBe('Read only');
    expect(el.hasAttribute('disabled')).toBe(false);

    const blocked = !el.dispatchEvent(
      new MouseEvent('mousedown', { bubbles: true, cancelable: true }),
    );
    expect(blocked).toBe(true);
    expect(el.value).toBe('fm');
  });

  it('falls back to ariaLabel without a visible label', () => {
    const { target } = setup({ ariaLabel: 'Sort order' });
    expect(select(target).getAttribute('aria-label')).toBe('Sort order');
  });

  it('stays a native select: popup and keyboard are never custom', () => {
    const { target } = setup({ label: 'Mode' });
    const el = select(target);
    expect(el.tagName).toBe('SELECT');
    // A custom listbox would carry the listbox role; the native popup does not.
    expect(el.getAttribute('role')).toBeNull();
    // The native popup content is the bound option list.
    expect([...el.options].map((o) => o.value)).toEqual(['fm', 'usb', 'cw']);
  });
});
