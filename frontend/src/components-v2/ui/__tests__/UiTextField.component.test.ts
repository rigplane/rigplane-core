/**
 * MOR-6208: UiTextField — search, clearable, invalid (spec §2, §5).
 * Cross only with text, reserved space so the width never changes, click
 * clears and keeps the cursor, Esc clears first and the next Esc reaches
 * the dialog, 32x32 hit area, translated Clear name, no native cancel.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { mount, flushSync, tick } from 'svelte';
// @ts-expect-error -- Svelte does not publish types for its reactive test harness.
import { proxy } from 'svelte/internal/client';

import UiTextField from '../UiTextField.svelte';

function setup(props: Record<string, unknown> = {}) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const values = proxy({ value: '', ...props });
  mount(UiTextField, { target, props: values });
  flushSync();
  return { target, values };
}

function input(target: HTMLElement): HTMLInputElement {
  return target.querySelector('input')!;
}

function clearButton(target: HTMLElement): HTMLButtonElement | null {
  return target.querySelector('[data-testid="ui-field-clear"]');
}

describe('UiTextField', () => {
  afterEach(() => {
    document.body.innerHTML = '';
  });

  it('renders a labelled field with an accessible name', () => {
    const { target } = setup({ label: 'Name', value: '' });
    const el = input(target);
    expect(el.getAttribute('aria-label')).toBe('Name');
    expect(target.querySelector('label')?.textContent).toBe('Name');
  });

  it('falls back to ariaLabel when no visible label is given', () => {
    const { target } = setup({ ariaLabel: 'Search', search: true });
    expect(input(target).getAttribute('aria-label')).toBe('Search');
  });

  it('shows the magnifier for search fields', () => {
    const { target } = setup({ search: true, ariaLabel: 'Search' });
    expect(target.querySelector('[data-testid="ui-field-search"]')).not.toBeNull();
  });

  it('shows no cross when the field is empty, but reserves its space', () => {
    const { target } = setup({ clearable: true, ariaLabel: 'Name', value: '' });
    expect(clearButton(target)).toBeNull();
    // Space is always reserved so the width never changes.
    const control = target.querySelector('.ui-control');
    expect(control?.classList.contains('has-clear-space')).toBe(true);
  });

  it('shows the cross only with text; clicking it clears and keeps focus', async () => {
    const { target, values } = setup({ clearable: true, ariaLabel: 'Name', value: 'abc' });
    const cross = clearButton(target);
    expect(cross).not.toBeNull();
    expect(cross!.getAttribute('aria-label')).toBe('Clear');
    expect(cross!.getAttribute('title')).toBe('Clear');

    input(target).focus();
    cross!.click();
    await tick();
    expect(values.value).toBe('');
    expect(document.activeElement).toBe(input(target));
    expect(clearButton(target)).toBeNull();
  });

  it('marks clearable inputs so the dialog yields the first Esc', () => {
    const { target } = setup({ clearable: true, ariaLabel: 'Name', value: 'abc' });
    expect(input(target).hasAttribute('data-ui-clear-first')).toBe(true);
    const { target: plain } = setup({ ariaLabel: 'Name', value: 'abc' });
    expect(input(plain).hasAttribute('data-ui-clear-first')).toBe(false);
  });

  it('Esc clears first; the keypress still bubbles (the dialog defers on its own)', async () => {
    const { target, values } = setup({ clearable: true, ariaLabel: 'Name', value: 'abc' });
    const seen: string[] = [];
    target.addEventListener('keydown', (event) => {
      if ((event as KeyboardEvent).key === 'Escape') seen.push('bubbled');
    });

    input(target).dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
    );
    await tick();
    expect(values.value).toBe('');
    // Svelte delegates the field handler above synchronously attached
    // ancestors, so they see the keypress; the dialog must yield via
    // fieldClaimsEscape instead of relying on the field to swallow it.
    expect(seen).toEqual(['bubbled']);
  });

  it('never uses a native search input', () => {
    const { target } = setup({ search: true, ariaLabel: 'Search', value: 'x' });
    expect(input(target).getAttribute('type')).toBe('text');
  });

  it('marks invalid fields with an error message', () => {
    const { target } = setup({
      ariaLabel: 'Name',
      value: 'x',
      invalid: true,
      error: 'Enter a name.',
    });
    const el = input(target);
    expect(el.getAttribute('aria-invalid')).toBe('true');
    const error = target.querySelector('[data-testid="ui-field-error"]');
    expect(error?.getAttribute('role')).toBe('alert');
    expect(error?.textContent).toBe('Enter a name.');
    expect(el.getAttribute('aria-describedby')).toBe(error?.getAttribute('id'));
  });

  it('disabled fields stay under the pointer with their tooltip', () => {
    const { target } = setup({
      ariaLabel: 'Name',
      value: 'abc',
      disabled: true,
      title: 'Read only',
    });
    const el = input(target);
    expect(el.getAttribute('aria-disabled')).toBe('true');
    expect(el.getAttribute('title')).toBe('Read only');
    expect(el.hasAttribute('disabled')).toBe(false);
  });

  it('calls onEnter on Enter', () => {
    const onEnter = vi.fn();
    const { target } = setup({ ariaLabel: 'Name', value: 'abc', onEnter });
    input(target).dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }),
    );
    expect(onEnter).toHaveBeenCalledTimes(1);
  });
});
