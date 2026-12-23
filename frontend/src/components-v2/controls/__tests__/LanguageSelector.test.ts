/**
 * Tests for the Core language preference UX (RP-ML-004, issue #1522).
 *
 * The selector is a thin shell over `$lib/i18n`:
 *   - it reads `SUPPORTED_LOCALES` to render options,
 *   - it reads `getLocale()` for the active selection,
 *   - it writes `setLocale()` on change.
 *
 * These tests verify the component honors that contract without
 * re-implementing browser-locale detection, persistence, or unsupported-
 * locale fallback (the runtime owns those — covered by `store.test.ts`).
 */
import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import { mount, unmount, flushSync, tick } from 'svelte';

import LanguageSelector from '../LanguageSelector.svelte';
import {
  getLocale,
  setLocale,
  SUPPORTED_LOCALES,
  STORAGE_KEY,
} from '$lib/i18n';
import { _resetLocale } from '$lib/i18n/store.svelte';
import enUS from '$lib/i18n/locales/en-US.json' with { type: 'json' };

function setup() {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = mount(LanguageSelector, { target, props: {} });
  flushSync();
  return { target, component };
}

beforeEach(() => {
  localStorage.clear();
  _resetLocale();
});

afterEach(() => {
  document.querySelector('meta[name="rigplane-local-supervisor"]')?.remove();
  document.body.innerHTML = '';
  localStorage.clear();
  // The i18n store is a module singleton and this file runs in the `fast`
  // pool (`isolate: false`). Tests here switch the locale to `ja-JP`; leave
  // it set and the next file in the worker reads Japanese strings (canonical
  // victim: `bar-meter-projector.test.ts`). Hand the locale back on the way
  // out the same way the other i18n tests do.
  _resetLocale();
});

describe('LanguageSelector', () => {
  it.each([false, true])('honors host language ownership %s', (language) => {
    const meta = document.createElement('meta');
    meta.name = 'rigplane-local-supervisor';
    meta.content = JSON.stringify({ version: 1, report: false, language });
    document.head.append(meta);
    const { target, component } = setup();
    expect(target.querySelector('.language-selector') === null).toBe(language);
    unmount(component);
  });
  it('renders one option per SUPPORTED_LOCALES entry', () => {
    const { target, component } = setup();
    const options = target.querySelectorAll('option');
    // Component must not hardcode a fixed locale set — list comes from
    // SUPPORTED_LOCALES so community translators get free coverage.
    expect(options.length).toBe(SUPPORTED_LOCALES.length);
    const values = Array.from(options).map((o) => (o as HTMLOptionElement).value);
    for (const code of SUPPORTED_LOCALES) {
      expect(values).toContain(code);
    }
    unmount(component);
  });

  // MOR-6325: the shared select renders native options without per-option
  // test hooks, so the rows are found by value, not by test id.
  const optionByValue = (target: HTMLElement, value: string): HTMLOptionElement | null => {
    const select = target.querySelector('[data-testid="language-select"]');
    return select?.querySelector(`option[value="${value}"]`) ?? null;
  };

  it('uses endonyms for known locales', () => {
    const { target, component } = setup();
    expect(optionByValue(target, 'en-US')?.textContent?.trim()).toBe('English');
    expect(optionByValue(target, 'ja-JP')?.textContent?.trim()).toBe('日本語');
    unmount(component);
  });

  it('marks the pseudo-locale as a developer pseudo-locale', () => {
    const { target, component } = setup();
    const pseudoOpt = optionByValue(target, 'qps-ploc');
    expect(pseudoOpt).not.toBeNull();
    // The endonym/code stays verbatim; the en-US suffix string is appended.
    expect(pseudoOpt!.textContent).toContain('qps-ploc');
    expect(pseudoOpt!.textContent).toContain('developer pseudo-locale');
    unmount(component);
  });

  it('reflects the active locale in the <select> value', () => {
    setLocale('ja-JP');
    const { target, component } = setup();
    const sel = target.querySelector(
      '[data-testid="language-select"]',
    ) as HTMLSelectElement;
    expect(sel.value).toBe('ja-JP');
    unmount(component);
  });

  it('persists the explicit selection through the store on change', async () => {
    const { target, component } = setup();
    const sel = target.querySelector(
      '[data-testid="language-select"]',
    ) as HTMLSelectElement;

    sel.value = 'ja-JP';
    sel.dispatchEvent(new Event('change', { bubbles: true }));
    flushSync();
    await tick();

    expect(getLocale()).toBe('ja-JP');
    expect(localStorage.getItem(STORAGE_KEY)).toBe('ja-JP');

    unmount(component);
  });

  it('exposes a localized aria-label and title on the select', () => {
    const { target, component } = setup();
    const sel = target.querySelector(
      '[data-testid="language-select"]',
    ) as HTMLSelectElement;
    // en-US active by default — string comes from the catalog so we
    // verify it tracks the bundled English source.
    expect(sel.getAttribute('aria-label')).toBe('Choose language');
    expect(sel.getAttribute('title')).toBe('Choose language');
    unmount(component);
  });

  it('renders a hint paragraph for screen readers / sighted users', () => {
    const { target, component } = setup();
    const hint = target.querySelector('[data-testid="language-hint"]');
    expect(hint).not.toBeNull();
    expect(hint!.textContent).toContain('Selecting a language');
    unmount(component);
  });

  it('catalog source ships every key the component reads', () => {
    // Guard: if a future PR removes a key, this test will catch it
    // before the missing-key handler fires at runtime.
    const required = [
      'core.settings.language.label',
      'core.settings.language.choose',
      'core.settings.language.srHint',
      'core.settings.language.devLocaleSuffix',
    ];
    const catalog = enUS as Record<string, unknown>;
    for (const key of required) {
      expect(catalog[key], `en-US missing ${key}`).toBeTypeOf('string');
    }
  });

  it('updates the accessible name when the locale flips', async () => {
    // Mount in en-US, switch to ja-JP via the store, and confirm the name
    // re-renders. This exercises the $derived(t(...)) subscription path.
    // (MOR-6325: the visible heading lives on the dialog card; the control
    // keeps only the accessible name.)
    const { target, component } = setup();

    const sel = () => target.querySelector(
      '[data-testid="language-select"]',
    ) as HTMLSelectElement;
    expect(sel().getAttribute('aria-label')).toBe('Choose language');

    setLocale('ja-JP');
    flushSync();
    await tick();

    expect(sel().getAttribute('aria-label')).toBe('言語を選択');

    unmount(component);
  });
});
