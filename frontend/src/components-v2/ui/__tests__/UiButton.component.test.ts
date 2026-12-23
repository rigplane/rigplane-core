/**
 * MOR-6208: UiButton — variants, states and accessible names (spec §4).
 * default/primary/quiet/danger, icon (square, labelled), chosen, busy
 * (label kept, full colour, no second press, wait indicator beside it), disabled
 * (dimmed, still under the pointer so its title shows), keyboard focus.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { mount, unmount, flushSync, createRawSnippet } from 'svelte';
import { readFileSync } from 'node:fs';
import { dirname, resolve as resolvePath } from 'node:path';
import { fileURLToPath } from 'node:url';

import UiButton from '../UiButton.svelte';

const here = dirname(fileURLToPath(import.meta.url));
const sveltePath = resolvePath(here, '..', 'UiButton.svelte');

type Variant = 'default' | 'primary' | 'quiet' | 'danger';

const text = (value: string) => createRawSnippet(() => ({ render: () => `<span>${value}</span>` }));

function setup(props: Record<string, unknown> = {}, label = 'Save') {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const onclick = vi.fn();
  const component = mount(UiButton, {
    target,
    props: { onclick, children: text(label), ...props } as never,
  });
  flushSync();
  return { target, onclick, component };
}

function button(target: HTMLElement): HTMLButtonElement {
  return target.querySelector('button')!;
}

describe('UiButton', () => {
  afterEach(() => {
    document.body.innerHTML = '';
  });

  it('renders a text button with variant classes', () => {
    for (const variant of ['default', 'primary', 'quiet', 'danger'] as Variant[]) {
      const { target, component } = setup({ variant }, `Go ${variant}`);
      const el = button(target);
      expect(el.textContent).toContain(`Go ${variant}`);
      expect(el.classList.contains(`is-${variant}`)).toBe(true);
      expect(el.getAttribute('aria-label')).toBeNull();
      unmount(component);
      document.body.innerHTML = '';
    }
  });

  it('forwards clicks when enabled', () => {
    const { target, onclick } = setup({}, 'Go');
    button(target).click();
    expect(onclick).toHaveBeenCalledTimes(1);
  });

  it('chosen state is exposed for pressed/toggled buttons', () => {
    const { target } = setup({ chosen: true }, 'Picked');
    const el = button(target);
    expect(el.classList.contains('is-chosen')).toBe(true);
    expect(el.getAttribute('aria-pressed')).toBe('true');
  });

  it('busy keeps its label, refuses a second press, renders no inner spinner', () => {
    // Spec §4: busy keeps the label and the width; the common wait
    // indicator (MOR-6140) is placed beside the button by the caller.
    const { target, onclick } = setup({ busy: true }, 'Saving');
    const el = button(target);
    expect(el.textContent).toContain('Saving');
    expect(el.getAttribute('aria-busy')).toBe('true');
    expect(el.childElementCount).toBe(1);
    el.click();
    el.click();
    expect(onclick).not.toHaveBeenCalled();
  });

  it('disabled dims the button but busy keeps full colour', () => {
    // jsdom does not inject the mounted component's scoped `<style>` block,
    // but a plain `<style>` tag IS matched by jsdom's CSSOM — so inject the
    // REAL `<style>` block off disk (precedent: ModePanel.isolated.test.ts).
    // A deleted rule or a wrong selector in UiButton.svelte changes what
    // gets injected here too, so this fails on the old
    // `[aria-disabled='true'] { opacity: ... }` rule, which dimmed busy too.
    const source = readFileSync(sveltePath, 'utf8');
    const style = source.match(/<style>([\s\S]*)<\/style>/);
    expect(style, 'UiButton.svelte must carry its <style> block').not.toBeNull();
    const styleEl = document.createElement('style');
    styleEl.textContent = style![1];
    document.head.appendChild(styleEl);
    try {
      const disabled = setup({ disabled: true }, 'Tune');
      const busy = setup({ busy: true }, 'Saving');
      expect(getComputedStyle(button(disabled.target)).opacity).toBe('0.45');
      expect(getComputedStyle(button(busy.target)).opacity).not.toBe('0.45');
      unmount(disabled.component);
      unmount(busy.component);
    } finally {
      styleEl.remove();
    }
  });

  it('disabled dims the button, ignores clicks, but keeps it under the pointer', () => {
    const { target, onclick } = setup(
      { disabled: true, title: 'Connect the radio first' },
      'Tune',
    );
    const el = button(target);
    expect(el.getAttribute('aria-disabled')).toBe('true');
    expect(el.getAttribute('title')).toBe('Connect the radio first');
    // Still under the pointer: no native disabled attribute.
    expect(el.hasAttribute('disabled')).toBe(false);
    el.click();
    expect(onclick).not.toHaveBeenCalled();
  });

  it('icon button is square and carries its accessible name as label and title', () => {
    const { target } = setup({ icon: true, label: 'Close the window' }, '×');
    const el = button(target);
    expect(el.classList.contains('is-icon')).toBe(true);
    expect(el.getAttribute('aria-label')).toBe('Close the window');
    expect(el.getAttribute('title')).toBe('Close the window');
  });

  it('icon button prefers an explicit tooltip over the label', () => {
    const { target } = setup(
      { icon: true, label: 'Actions', title: 'Channel actions: tune, edit' },
      '⋯',
    );
    const el = button(target);
    expect(el.getAttribute('aria-label')).toBe('Actions');
    expect(el.getAttribute('title')).toBe('Channel actions: tune, edit');
  });

  it('primary draws the focus ring outside, every other button inside', () => {
    // MOR-6208 ruling: primary keeps the same colour and width but moves
    // the ring outside (offset 2px); everything else keeps -2px.
    const source = readFileSync(sveltePath, 'utf8');
    const style = source.match(/<style>([\s\S]*)<\/style>/);
    expect(style, 'UiButton.svelte must carry its <style> block').not.toBeNull();
    const css = style![1];
    expect(css).toMatch(
      /\.ui-button:focus-visible\s*\{\s*outline:\s*2px solid var\(--ui-accent\);\s*outline-offset:\s*-2px;\s*\}/,
    );
    expect(css).toMatch(
      /\.ui-button\.is-primary:focus-visible\s*\{\s*outline:\s*2px solid var\(--ui-accent\);\s*outline-offset:\s*2px;\s*\}/,
    );
  });

  it('is a plain button by default', () => {
    const { target } = setup({}, 'Delete');
    expect(button(target).type).toBe('button');
  });
});
