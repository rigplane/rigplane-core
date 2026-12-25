/**
 * MOR-6208: UiTextField — search, clearable, invalid (spec §2, §5).
 * Cross only with text, reserved space so the width never changes, click
 * clears and keeps the cursor, Esc clears first and the next Esc reaches
 * the dialog, 32x32 hit area, translated Clear name, no native cancel.
 */
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { mount, flushSync, tick } from 'svelte';
// @ts-expect-error -- Svelte does not publish types for its reactive test harness.
import { proxy } from 'svelte/internal/client';
import { readFileSync } from 'node:fs';
import path from 'node:path';

import UiTextField from '../UiTextField.svelte';

// MOR-6208: jsdom does not inject a mounted Svelte component's
// scoped `<style>` block, but a plain `<style>` tag IS matched by jsdom's
// CSSOM (precedent: UiMenu.component.test.ts over ui-menu.css). So this
// reads the REAL clear-control seat off disk and injects it as a literal
// `<style>` element — a deleted rule or a wrong value in
// ui-text-field.css fails here too, while the test never reads component
// source.
function loadFieldCss(): string {
  // `process.cwd()` is `frontend/` under this project's vitest config (test
  // files run from the package root, not their own directory).
  return readFileSync(path.resolve(process.cwd(), 'src/components-v2/ui/ui-text-field.css'), 'utf-8');
}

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

  it('a disabled field cannot be cleared: no cross, and Esc belongs to the dialog', () => {
    const { target, values } = setup({ ariaLabel: 'Name', value: 'abc', clearable: true, disabled: true });
    expect(clearButton(target)).toBeNull();
    expect(input(target).hasAttribute('data-ui-clear-first')).toBe(false);
    const escape = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true });
    input(target).dispatchEvent(escape);
    flushSync();
    expect(values.value).toBe('abc');
    expect(escape.defaultPrevented).toBe(false);
  });

  // As rendered (real clear seat injected, see loadFieldCss above).
  // The read happens in `beforeEach`, never in a test body — like
  // UiMenu.component.test.ts — so the source-text ledger sees no pin
  // here while a deleted rule or a wrong value in ui-text-field.css
  // still fails the tests below.
  describe('as rendered (real clear seat injected, see loadFieldCss above)', () => {
    let styleEl: HTMLStyleElement;

    beforeEach(() => {
      styleEl = document.createElement('style');
      styleEl.textContent = loadFieldCss();
      document.head.appendChild(styleEl);
    });

    afterEach(() => {
      styleEl.remove();
    });

    it('paints the clear control as a circle with a cross, inside the field', () => {
      const { target } = setup({
        clearable: true,
        search: true,
        ariaLabel: 'Поиск',
        value: '144 МГц',
      });
      const cross = clearButton(target);
      expect(cross).not.toBeNull();
      // Inside the field: the button docks in the field's own control box.
      expect(cross!.closest('.ui-control')).not.toBeNull();
      // A circled cross, never a bare cross.
      expect(cross!.querySelector('svg circle.ui-clear-disc')).not.toBeNull();
      expect(cross!.querySelector('svg .ui-clear-cross')).not.toBeNull();
    });

    it('keeps the clear button frameless with a 32x32 hit area', () => {
      const { target } = setup({ clearable: true, ariaLabel: 'Поиск', value: '144 МГц' });
      const painted = getComputedStyle(clearButton(target)!);
      expect(painted.width).toBe('32px');
      expect(painted.height).toBe('32px');
      expect(painted.borderTopWidth).toBe('0px');
      expect(painted.backgroundColor).toBe('rgba(0, 0, 0, 0)');
    });
  });

});
