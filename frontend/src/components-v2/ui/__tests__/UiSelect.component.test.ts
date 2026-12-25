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

  it('draws exactly one thin chevron, never a filled triangle', () => {
    const { target } = setup({ label: 'Mode' });
    const chevrons = target.querySelectorAll('svg');
    expect(chevrons).toHaveLength(1);
    const chevron = chevrons[0];
    expect(chevron.getAttribute('viewBox')).toBe('0 0 12 7');
    expect(chevron.getAttribute('aria-hidden')).toBe('true');
    const paths = chevron.querySelectorAll('path');
    expect(paths).toHaveLength(1);
    expect(paths[0].getAttribute('d')).toBe('M1 1l5 5 5-5');
    expect(paths[0].getAttribute('fill')).toBe('none');
    expect(paths[0].getAttribute('stroke-width')).toBe('1.5');
    // The chevron sits inside the field next to the select, so it stays
    // centred on the field with or without a visible label.
    expect(chevron.previousElementSibling?.tagName).toBe('SELECT');
  });

  it('disabled dims the chevron with the control', () => {
    const { target } = setup({ label: 'Mode', disabled: true });
    expect(target.querySelector('.ui-select')?.classList.contains('is-disabled')).toBe(true);
    expect(target.querySelectorAll('svg')).toHaveLength(1);
    const enabled = setup({ label: 'Mode' });
    expect(enabled.target.querySelector('.ui-select')?.classList.contains('is-disabled')).toBe(false);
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

  it('a disabled select refuses the keys that would change it but lets Tab and Esc through', () => {
    const { target } = setup({ disabled: true });
    const select = target.querySelector('select')!;
    const refused = (key: string) => {
      const event = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true });
      select.dispatchEvent(event);
      return event.defaultPrevented;
    };
    expect(['ArrowDown', 'Enter', ' '].map(refused)).toEqual([true, true, true]);
    expect(['Tab', 'Escape'].map(refused)).toEqual([false, false]);
  });
});
