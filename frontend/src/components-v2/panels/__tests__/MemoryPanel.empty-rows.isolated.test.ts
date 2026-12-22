/**
 * MOR-6150 — a memory channel the app has no record of is UNKNOWN, never
 * "empty": the radio may hold something there (the IC-7610 class cannot be
 * read over CI-V at all, `memory-channels.ts`). The unknown row keeps the
 * channel number and its Store affordance, shows one explicit unknown
 * marker (`.ch-unknown`), and takes no empty wording or empty styling —
 * MOR-2682's empty-row treatment (dimmed `.channel-row.empty`, blank value
 * cells) read as "nothing is stored here" and is superseded.
 *
 * Seeding/mount idiom mirrors `MemoryPanel.empty-fields.isolated.test.ts`
 * (mocked panel-adapters, localStorage seed before mount); the "All"
 * checkbox click mirrors `MemorySurface.test.ts` (`checkbox.click()` +
 * flush).
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { mount, tick, unmount } from 'svelte';
import { readFileSync } from 'node:fs';

const handlers = vi.hoisted(() => ({ onRecall: vi.fn(() => false), onStore: vi.fn(() => false), onClear: vi.fn(() => false) }));
const props = vi.hoisted(() => ({ activeFreqHz: 14_074_000, activeMode: 'USB', vfoIdentityKnown: true }));
vi.mock('$lib/runtime/adapters/panel-adapters', () => ({
  deriveMemoryPanelProps: () => props,
  getMemoryHandlers: () => handlers,
}));

import MemoryPanel from '../MemoryPanel.svelte';

let component: ReturnType<typeof mount> | undefined;
let target: HTMLElement | undefined;

async function render(): Promise<HTMLElement> {
  target = document.createElement('div');
  document.body.appendChild(target);
  component = mount(MemoryPanel, { target });
  await tick();
  return target;
}

function seed(entries: Record<number, { freq: number; mode: string; name: string }>): void {
  localStorage.setItem('rigplane:memory-channels', JSON.stringify(entries));
}

async function showAll(t: HTMLElement): Promise<void> {
  (t.querySelector('.show-empty input') as HTMLInputElement).click();
  await tick();
}

afterEach(() => {
  if (component) unmount(component);
  component = undefined;
  target?.remove();
  target = undefined;
  localStorage.clear();
  vi.clearAllMocks();
});

describe('MemoryPanel channels the app knows nothing about render as unknown, not empty (MOR-6150)', () => {
  it('shows every channel once "All" is checked, recorded and unknown alike', async () => {
    seed({ 2: { freq: 7_100_000, mode: 'LSB', name: 'saved' } });
    const t = await render();
    await showAll(t);
    expect(t.querySelectorAll('[role="listitem"]')).toHaveLength(99);
    expect(t.querySelector('[data-channel="1"]')).not.toBeNull();
    expect(t.querySelector('[data-channel="2"]')).not.toBeNull();
  });

  it('marks the unknown channel with the unknown marker, never empty wording or the empty row class', async () => {
    seed({ 2: { freq: 7_100_000, mode: 'LSB', name: 'saved' } });
    const t = await render();
    await showAll(t);
    const row = t.querySelector('[data-channel="1"]');
    expect(row).not.toBeNull();
    expect(row?.classList.contains('empty')).toBe(false);
    expect(row?.getAttribute('aria-label')).toBeNull();
    expect(row?.textContent).not.toContain('empty');
    expect(row?.textContent).not.toContain('-- empty --');
    expect(row?.querySelector('.ch-empty-label')).toBeNull();
    const marker = row?.querySelector('.ch-unknown');
    expect(marker?.textContent?.trim()).toBe('Unknown');
  });

  it('keeps the channel number and gives the unknown marker no edit affordance', async () => {
    seed({ 2: { freq: 7_100_000, mode: 'LSB', name: 'saved' } });
    const t = await render();
    await showAll(t);
    expect(t.querySelector('[data-channel="1"] .ch-number')?.textContent).toBe('01');
    expect(t.querySelector('[data-channel="1"] .ch-unknown')?.tagName).toBe('SPAN');
    expect(t.querySelector('[data-channel="2"] .ch-name')?.tagName).toBe('BUTTON');
  });

  it('keeps the store affordance on the unknown row, labelled in words', async () => {
    seed({ 2: { freq: 7_100_000, mode: 'LSB', name: 'saved' } });
    const t = await render();
    await showAll(t);
    const store = t.querySelector('[data-channel="1"] .store-btn-inline') as HTMLButtonElement | null;
    expect(store).not.toBeNull();
    expect(store?.textContent?.trim()).toBe('Store');
    expect(store?.disabled).toBe(false);
  });

  it('labels the recall affordance in words too', async () => {
    seed({ 2: { freq: 7_100_000, mode: 'LSB', name: 'saved' } });
    const t = await render();
    const recall = t.querySelector('[data-channel="2"] .recall-btn') as HTMLButtonElement | null;
    expect(recall?.textContent?.trim()).toBe('Recall');
  });

  it('drops the empty-row dimming from the stylesheet entirely', () => {
    const source = readFileSync('src/components-v2/panels/MemoryPanel.svelte', 'utf8')
      .replace(/\/\*[\s\S]*?\*\//g, '');
    expect(source).not.toContain('.channel-row.empty');
    expect(source).not.toContain('class:empty');
    const marker = source.match(/\.ch-unknown \{([^}]*)\}/);
    expect(marker).not.toBeNull();
    expect(marker![1]).toContain('flex: 1 1 auto');
    expect(marker![1]).toContain('font-style: italic');
  });

  it('reserves the frequency slot the populated rows keep', () => {
    const source = readFileSync('src/components-v2/panels/MemoryPanel.svelte', 'utf8')
      .replace(/\/\*[\s\S]*?\*\//g, '');
    const rule = source.match(/\.ch-freq \{([^}]*)\}/);
    expect(rule).not.toBeNull();
    expect(rule![1]).toContain('min-width: 80px');
  });

  it('keeps the pointer cursor on the name button only, never on the unknown marker', () => {
    const source = readFileSync('src/components-v2/panels/MemoryPanel.svelte', 'utf8')
      .replace(/\/\*[\s\S]*?\*\//g, '');
    const name = source.match(/\.ch-name \{([^}]*)\}/);
    expect(name).not.toBeNull();
    expect(name![1]).not.toContain('cursor');
    const unknown = source.match(/\.ch-unknown \{([^}]*)\}/);
    expect(unknown).not.toBeNull();
    expect(unknown![1]).not.toContain('cursor');
    const button = source.match(/button\.ch-name \{([^}]*)\}/);
    expect(button).not.toBeNull();
    expect(button![1]).toContain('cursor: pointer');
  });
});
