/**
 * MOR-6208: UiCheckbox — native checkbox with its label (spec §2).
 * Label toggles the box, checked binding, disabled (still under the
 * pointer), accessible name from the label text.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { mount, flushSync, tick } from 'svelte';
// @ts-expect-error -- Svelte does not publish types for its reactive test harness.
import { proxy } from 'svelte/internal/client';

import UiCheckbox from '../UiCheckbox.svelte';

function setup(props: Record<string, unknown> = {}) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const values = proxy({ checked: false, label: 'Favourites only', ...props });
  mount(UiCheckbox, { target, props: values });
  flushSync();
  return { target, values };
}

function box(target: HTMLElement): HTMLInputElement {
  return target.querySelector('input[type="checkbox"]')!;
}

describe('UiCheckbox', () => {
  afterEach(() => {
    document.body.innerHTML = '';
  });

  it('names itself from the label text', () => {
    const { target } = setup();
    expect(box(target).getAttribute('aria-label')).toBe('Favourites only');
    expect(target.querySelector('label')?.textContent).toContain('Favourites only');
  });

  it('clicking the label toggles the bound value', async () => {
    const onchange = vi.fn();
    const { target, values } = setup({ onchange });
    target.querySelector('label')!.click();
    await tick();
    expect(values.checked).toBe(true);
    expect(onchange).toHaveBeenCalledWith(true);
  });

  it('reflects an externally set value', async () => {
    const { target, values } = setup();
    values.checked = true;
    await tick();
    expect(box(target).checked).toBe(true);
  });

  it('switch appearance keeps the same label, tooltip and toggle', async () => {
    const onchange = vi.fn();
    const { target, values } = setup({
      appearance: 'switch',
      label: 'Step follows mode',
      title: 'Picks a sensible step',
      onchange,
    });
    expect(target.querySelector('.ui-checkbox')?.classList.contains('is-switch')).toBe(true);
    expect(box(target).getAttribute('aria-label')).toBe('Step follows mode');
    expect(target.querySelector('label')?.getAttribute('title')).toBe('Picks a sensible step');
    // The focused input carries it too, as its accessible description.
    expect(target.querySelector('input')?.getAttribute('title')).toBe('Picks a sensible step');
    target.querySelector('label')!.click();
    await tick();
    expect(values.checked).toBe(true);
    expect(onchange).toHaveBeenCalledWith(true);
  });

  it('switch appearance refuses toggles while guarded', () => {
    const onchange = vi.fn();
    const { target, values } = setup({ appearance: 'switch', disabled: true, onchange });
    expect(target.querySelector('.ui-checkbox')?.classList.contains('is-switch')).toBe(true);
    expect(box(target).getAttribute('aria-disabled')).toBe('true');
    target.querySelector('label')!.click();
    expect(values.checked).toBe(false);
    expect(onchange).not.toHaveBeenCalled();
  });

  it('disabled boxes stay under the pointer and refuse toggles', () => {
    const onchange = vi.fn();
    const { target, values } = setup({
      disabled: true,
      title: 'Unavailable offline',
      onchange,
    });
    const el = box(target);
    expect(el.getAttribute('aria-disabled')).toBe('true');
    // The wrapping label carries the tooltip; the whole control stays
    // under the pointer.
    expect(target.querySelector('label')?.getAttribute('title')).toBe('Unavailable offline');
    expect(el.hasAttribute('disabled')).toBe(false);
    target.querySelector('label')!.click();
    expect(values.checked).toBe(false);
    expect(onchange).not.toHaveBeenCalled();
  });

  it('takes focus, and Space reaches it only while it is enabled', () => {
    const { target, values } = setup();
    const press = () => {
      const event = new KeyboardEvent('keydown', { key: ' ', bubbles: true, cancelable: true });
      box(target).dispatchEvent(event);
      return event.defaultPrevented;
    };
    box(target).focus();
    expect(document.activeElement).toBe(box(target));
    expect(press()).toBe(false); // the native toggle runs
    values.disabled = true;
    flushSync();
    expect(document.activeElement).toBe(box(target));
    expect(press()).toBe(true);
  });
});
