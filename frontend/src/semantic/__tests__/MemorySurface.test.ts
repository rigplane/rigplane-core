/**
 * MOR-2425 phase A — the semantic memory-channel surface.
 *
 * `MemorySurface` is not wired into any zone yet (no `memory` entry exists
 * in `SEMANTIC_SURFACE_NAMES` — see the phase A handoff report for why).
 * This file pins the surface in isolation: facts/callbacks in, the shared
 * `memory-channels.ts` module as the one storage owner, no legacy
 * `data-panel-id` markers.
 *
 * Every gate is pinned by a REAL click event dispatched past the `disabled`
 * attribute (`forceClick`), not `.click()` — `.click()` is a documented
 * no-op on a disabled button in this codebase's test suite
 * (`AntennaSurface.test.ts`) and would make the handler-level guard pin
 * vacuous.
 */
import { readFileSync } from 'node:fs';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import MemorySurface, { MAX_MEMORY_CHANNELS } from '../MemorySurface.svelte';
import { formatFrequencyString } from '../../components-v2/display/frequency-format';
import { MEMORY_STORAGE_KEY, type MemoryEntry } from '../memory-channels';
import type { MemoryPanelProps } from '../../lib/runtime/props/panel-props';

const SOURCE = readFileSync('src/semantic/MemorySurface.svelte', 'utf8');
/** Comments stripped, so the file's own doctrine prose can never be what a
 *  source-scanning test matches (same idiom as `AntennaSurface.test.ts`). */
const CODE = SOURCE.replace(/<!--[\s\S]*?-->/g, '');

const KNOWN: MemoryPanelProps = { activeFreqHz: 14_074_000, activeMode: 'USB', vfoIdentityKnown: true };
const UNKNOWN_IDENTITY: MemoryPanelProps = { activeFreqHz: 7_100_000, activeMode: 'LSB', vfoIdentityKnown: false };

function seed(entries: Record<number, MemoryEntry>): void {
  const obj: Record<string, MemoryEntry> = {};
  for (const [k, v] of Object.entries(entries)) obj[k] = v;
  localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify(obj));
}

function render(facts: MemoryPanelProps, handlers: Record<string, unknown> = {}) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = mount(MemorySurface, { target, props: { facts, ...handlers } });
  flushSync();
  const q = <T extends HTMLElement>(sel: string) => target.querySelector(sel) as T | null;
  return {
    target,
    dispose: () => { unmount(component); target.remove(); },
    row: (ch: number) => q<HTMLElement>(`[data-channel="${ch}"]`),
    btn: (ch: number, suffix: string) => q<HTMLButtonElement>(`[data-testid="memory-channel-${ch}-${suffix}"]`),
  };
}

/** The bypass pattern from `AntennaSurface.test.ts`: a REAL click event past
 *  `disabled`, proving the handler's own guard rather than the attribute. */
function forceClick(node: HTMLElement): void {
  node.dispatchEvent(new MouseEvent('click', { bubbles: true }));
  flushSync();
}

afterEach(() => { localStorage.clear(); });

describe('the memory surface owns no radio state and duplicates no storage logic', () => {
  it('imports only facts, display formatting, the shared confirm dialog, i18n and the shared storage module', () => {
    const specifiers = [...CODE.matchAll(/from\s+'([^']+)'/g)].map((m) => m[1]);
    expect(specifiers.length).toBeGreaterThan(0);
    expect([...new Set(specifiers)].sort()).toEqual([
      '$lib/i18n',
      '../components-v2/dialogs/ConfirmDialog.svelte',
      '../components-v2/display/frequency-format',
      '../lib/runtime/props/panel-props',
      './RadioMemoryList.svelte',
      './memory-channels',
    ]);
  });

  // Kills: reintroducing a second copy of the localStorage key/persist logic
  // inside the surface instead of routing through `memory-channels.ts`.
  it('never spells out the storage key itself — it is owned once, by memory-channels.ts', () => {
    expect(CODE).not.toContain(MEMORY_STORAGE_KEY);
  });

  it('declares no lifecycle hook and no effect', () => {
    for (const forbidden of ['onMount', 'onDestroy', '$effect', 'import(']) {
      expect(CODE).not.toContain(forbidden);
    }
  });

  it('renders no legacy data-panel-id marker', () => {
    const r = render(KNOWN);
    expect(r.target.querySelector('[data-panel-id]')).toBeNull();
    r.dispose();
  });
});

describe('the channel list', () => {
  it('renders all 99 channels once "All" is shown', () => {
    const r = render(KNOWN);
    const checkbox = r.target.querySelector('input[type="checkbox"]') as HTMLInputElement;
    checkbox.click();
    flushSync();
    expect(r.target.querySelectorAll('[role="listitem"]')).toHaveLength(MAX_MEMORY_CHANNELS);
    expect(MAX_MEMORY_CHANNELS).toBe(99);
    r.dispose();
  });

  it('renders only populated channels by default', () => {
    seed({ 4: { freq: 7_074_000, mode: 'USB', name: 'net' }, 40: { freq: 3_573_000, mode: 'LSB', name: '' } });
    const r = render(KNOWN);
    expect(r.target.querySelectorAll('[role="listitem"]')).toHaveLength(2);
    expect(r.row(4)).not.toBeNull();
    expect(r.row(40)).not.toBeNull();
    r.dispose();
  });
});

describe('recall — per-channel wiring (MUTATION: wiring every button to channel 0)', () => {
  it.each([2, 5, 9])('channel %d recalls itself, not channel 0 or another channel', (ch) => {
    seed({ 2: { freq: 1, mode: 'USB', name: '' }, 5: { freq: 2, mode: 'USB', name: '' }, 9: { freq: 3, mode: 'USB', name: '' } });
    const onRecall = vi.fn(() => Promise.resolve(true));
    const r = render(KNOWN, { onRecall });
    r.btn(ch, 'recall')!.click();
    flushSync();
    expect(onRecall).toHaveBeenCalledExactlyOnceWith(ch);
    r.dispose();
  });

  it('does not recall when the button reports refusal', () => {
    seed({ 2: { freq: 1, mode: 'USB', name: '' } });
    const onRecall = vi.fn(() => false as false | Promise<boolean>);
    const r = render(KNOWN, { onRecall });
    r.btn(2, 'recall')!.click();
    flushSync();
    expect(r.row(2)?.classList.contains('selected')).toBe(false);
    r.dispose();
  });
});

describe('recall highlight follows the server\'s answer (MOR-6150)', () => {
  it('highlights no row before any recall was accepted', () => {
    seed({ 1: { freq: 1, mode: 'USB', name: '' }, 2: { freq: 2, mode: 'USB', name: '' } });
    const r = render(KNOWN);
    expect(r.target.querySelectorAll('.channel-row.selected')).toHaveLength(0);
  });

  it('highlights the row only after the recall is reported accepted', async () => {
    seed({ 2: { freq: 1, mode: 'USB', name: '' } });
    let answer!: (accepted: boolean) => void;
    const onRecall = vi.fn(() => new Promise<boolean>((resolve) => { answer = resolve; }));
    const r = render(KNOWN, { onRecall });
    r.btn(2, 'recall')!.click();
    flushSync();
    // The click alone never moves the highlight — it is still undecided.
    expect(r.row(2)?.classList.contains('selected')).toBe(false);
    answer(true);
    await Promise.resolve();
    flushSync();
    expect(r.row(2)?.classList.contains('selected')).toBe(true);
    r.dispose();
  });

  it('keeps the previous highlight after a refusal', async () => {
    seed({ 2: { freq: 1, mode: 'USB', name: '' }, 5: { freq: 2, mode: 'USB', name: '' } });
    const answers: Array<(accepted: boolean) => void> = [];
    const onRecall = vi.fn(() => new Promise<boolean>((resolve) => { answers.push(resolve); }));
    const r = render(KNOWN, { onRecall });
    // Channel 2 is accepted — the highlight lands on it.
    r.btn(2, 'recall')!.click();
    flushSync();
    answers[0]!(true);
    await Promise.resolve();
    flushSync();
    expect(r.row(2)?.classList.contains('selected')).toBe(true);
    // Channel 5 is recalled next but refused: the highlight stays on 2.
    r.btn(5, 'recall')!.click();
    flushSync();
    answers[1]!(false);
    await Promise.resolve();
    flushSync();
    expect(r.row(2)?.classList.contains('selected')).toBe(true);
    expect(r.row(5)?.classList.contains('selected')).toBe(false);
    r.dispose();
  });

  describe('an accepted recall moves the highlight unless a later one was already accepted (MOR-6150)', () => {
    /** Channel 02 then 05 recalled at once, both still undecided. */
    function pendingRecalls() {
      seed({ 2: { freq: 1, mode: 'USB', name: '' }, 5: { freq: 2, mode: 'USB', name: '' } });
      const answers: Array<(accepted: boolean) => void> = [];
      const onRecall = vi.fn(() => new Promise<boolean>((resolve) => { answers.push(resolve); }));
      const r = render(KNOWN, { onRecall });
      const selected = (ch: number) => r.row(ch)?.classList.contains('selected');
      const answer = async (index: number, accepted: boolean) => {
        answers[index]!(accepted);
        await Promise.resolve();
        flushSync();
      };
      r.btn(2, 'recall')!.click();
      flushSync();
      r.btn(5, 'recall')!.click();
      flushSync();
      return { r, selected, answer };
    }

    it('moves it when the radio accepts the first and refuses the second', async () => {
      const { r, selected, answer } = pendingRecalls();
      await answer(0, true);
      expect(selected(2)).toBe(true);
      await answer(1, false);
      // The refusal moves nothing: the highlight stays on the channel the radio took.
      expect(selected(2)).toBe(true);
      expect(selected(5)).toBe(false);
      r.dispose();
    });

    it('does not move it back when the later recall was accepted first', async () => {
      const { r, selected, answer } = pendingRecalls();
      await answer(1, true);
      expect(selected(5)).toBe(true);
      // 02's answer arrives late; the radio is on 05 now.
      await answer(0, true);
      expect(selected(5)).toBe(true);
      expect(selected(2)).toBe(false);
      r.dispose();
    });
  });

  it('gives the recalled row the selected look of the other memory list, in that list\'s own colours (MOR-6150)', () => {
    // The `selected` class alone paints nothing: the rule must exist, and
    // each of its colours must be the one `MemoryPanel.svelte` already uses.
    const rule = /\.channel-row\.selected\s*\{([^}]*)\}/.exec(SOURCE)?.[1] ?? '';
    const legacy = /\.channel-row\.selected\s*\{([^}]*)\}/.exec(
      readFileSync('src/components-v2/panels/MemoryPanel.svelte', 'utf8'),
    )?.[1] ?? '';
    expect(rule).not.toBe('');
    for (const colour of ['background: rgba(0, 212, 255, 0.08)', 'var(--v2-accent-cyan, #00d4ff)']) {
      expect(rule).toContain(colour);
      expect(legacy).toContain(colour);
    }
  });
});

describe('store — always confirms first (MOR-6150)', () => {
  it('asks "Replace channel NN?" before anything is sent; confirm calls onStore exactly once with the target channel, active frequency and mode', () => {
    const onStore = vi.fn(() => true);
    const r = render(KNOWN, { onStore });
    const checkbox = r.target.querySelector('input[type="checkbox"]') as HTMLInputElement;
    checkbox.click();
    flushSync();
    r.btn(7, 'store')!.click();
    flushSync();
    // Nothing is sent before the dialog's own confirm.
    expect(onStore).not.toHaveBeenCalled();
    const dialog = r.target.querySelector('[role="alertdialog"]');
    expect(dialog).not.toBeNull();
    expect(dialog!.querySelector('[data-testid="confirm-dialog-message"]')?.textContent).toBe('Replace channel 07?');
    (dialog!.querySelector('[data-testid="confirm-dialog-confirm"]') as HTMLButtonElement).click();
    flushSync();
    expect(onStore).toHaveBeenCalledExactlyOnceWith(7, 14_074_000, 'USB');
    r.dispose();
  });

  it('Cancel sends nothing and closes the dialog', () => {
    const onStore = vi.fn(() => true);
    const r = render(KNOWN, { onStore });
    const checkbox = r.target.querySelector('input[type="checkbox"]') as HTMLInputElement;
    checkbox.click();
    flushSync();
    r.btn(7, 'store')!.click();
    flushSync();
    const dialog = r.target.querySelector('[role="alertdialog"]')!;
    (dialog.querySelector('[data-testid="confirm-dialog-cancel"]') as HTMLButtonElement).click();
    flushSync();
    expect(onStore).not.toHaveBeenCalled();
    expect(r.target.querySelector('[role="alertdialog"]')).toBeNull();
    r.dispose();
  });

  it('says RigPlane cannot see what is stored there when the radio was never read — the app\'s own record is not the radio\'s content', () => {
    seed({ 7: { freq: 14_074_000, mode: 'USB', name: 'MINE' } });
    const r = render(KNOWN, { onStore: vi.fn(() => true) });
    // The toolbar store flow reaches a channel with a LOCAL record.
    (r.target.querySelector('[data-testid="memory-store-toggle"]') as HTMLButtonElement).click();
    flushSync();
    const input = r.target.querySelector('.store-input') as HTMLInputElement;
    input.value = '7';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    (r.target.querySelector('[data-testid="memory-store-confirm"]') as HTMLButtonElement).click();
    flushSync();
    const dialog = r.target.querySelector('[role="alertdialog"]')!;
    expect(dialog.querySelector('[data-testid="confirm-dialog-message"]')?.textContent).toBe('Replace channel 07?');
    const detail = dialog.querySelector('[data-testid="confirm-dialog-detail"]');
    expect(detail?.textContent).toBe('RigPlane cannot see what is stored there.');
    expect(detail?.textContent).not.toContain('MINE');
    expect(detail?.textContent).not.toContain('14.074');
    r.dispose();
  });

  it('shows the old content RigPlane actually read from the radio (single channel list)', () => {
    const r = render(KNOWN, {
      onStore: vi.fn(() => true),
      radioMemories: {
        status: 'ready', error: null, group: 0, groups: { first: 0, last: 0 }, recall: true,
        entries: [{ group: 0, channel: 7, empty: false, name: 'TEST RPT', frequencyHz: 146_940_000, mode: 'FM' }],
      },
    });
    const checkbox = r.target.querySelector('input[type="checkbox"]') as HTMLInputElement;
    checkbox.click();
    flushSync();
    r.btn(7, 'store')!.click();
    flushSync();
    const detail = r.target.querySelector('[data-testid="confirm-dialog-detail"]');
    expect(detail?.textContent).toBe('146.940.000 FM TEST RPT');
    r.dispose();
  });

  it('cannot map a grouped radio\'s channel number onto the flat catalogue, so it says it cannot see', () => {
    const r = render(KNOWN, {
      onStore: vi.fn(() => true),
      radioMemories: {
        status: 'ready', error: null, group: 0, groups: { first: 0, last: 99 }, recall: true,
        entries: [{ group: 0, channel: 7, empty: false, name: 'TEST RPT', frequencyHz: 146_940_000, mode: 'FM' }],
      },
    });
    const checkbox = r.target.querySelector('input[type="checkbox"]') as HTMLInputElement;
    checkbox.click();
    flushSync();
    r.btn(7, 'store')!.click();
    flushSync();
    expect(r.target.querySelector('[data-testid="confirm-dialog-detail"]')?.textContent)
      .toBe('RigPlane cannot see what is stored there.');
    r.dispose();
  });

  it('says the channel is in the memory group selected on the radio — only for a radio with memory groups (MOR-6150)', () => {
    /** The store confirmation the toolbar flow opens, as its three lines. */
    const confirmation = (props: Record<string, unknown>) => {
      const r = render(KNOWN, { onStore: vi.fn(() => true), ...props });
      (r.target.querySelector('[data-testid="memory-store-toggle"]') as HTMLButtonElement).click();
      flushSync();
      (r.target.querySelector('[data-testid="memory-store-confirm"]') as HTMLButtonElement).click();
      flushSync();
      const line = (testid: string) =>
        r.target.querySelector(`[data-testid="${testid}"]`)?.textContent ?? null;
      const text = {
        message: line('confirm-dialog-message'),
        detail: line('confirm-dialog-detail'),
        note: line('confirm-dialog-note'),
      };
      r.dispose();
      return text;
    };
    // A radio with memory groups: the question still names the channel, the
    // detail still says RigPlane cannot see its content, and one more line
    // says which group the store lands in.
    expect(confirmation({ groupedMemory: true })).toEqual({
      message: 'Replace channel 01?',
      detail: 'RigPlane cannot see what is stored there.',
      note: 'The channel is in the memory group selected on the radio.',
    });
    // One numbered channel list: nothing about a group.
    const flat = {
      message: 'Replace channel 01?',
      detail: 'RigPlane cannot see what is stored there.',
      note: null,
    };
    expect(confirmation({})).toEqual(flat);
    expect(confirmation({ groupedMemory: false })).toEqual(flat);
  });

  // MUTATION: removing the `!facts.vfoIdentityKnown` guard inside
  // `openStoreConfirm` must be caught even though the button is ALSO
  // `disabled` — bypass the attribute with a real dispatched click.
  it('never opens the dialog — and never fires onStore — when vfoIdentityKnown is false, even past the disabled attribute', () => {
    const onStore = vi.fn(() => true);
    const r = render(UNKNOWN_IDENTITY, { onStore });
    const checkbox = r.target.querySelector('input[type="checkbox"]') as HTMLInputElement;
    checkbox.click();
    flushSync();
    const button = r.btn(11, 'store')!;
    expect(button.disabled).toBe(true);
    forceClick(button);
    expect(r.target.querySelector('[role="alertdialog"]')).toBeNull();
    expect(onStore).not.toHaveBeenCalled();
    r.dispose();
  });
});

describe('clear', () => {
  it('calls onClear exactly once with the channel being cleared', () => {
    seed({ 12: { freq: 1, mode: 'USB', name: '' }, 20: { freq: 2, mode: 'USB', name: '' } });
    const onClear = vi.fn(() => true);
    const r = render(KNOWN, { onClear });
    r.btn(12, 'clear')!.click();
    flushSync();
    (r.row(12)!.querySelector('.clear-confirm') as HTMLButtonElement).click();
    flushSync();
    expect(onClear).toHaveBeenCalledExactlyOnceWith(12);
    r.dispose();
  });
});

describe('rename', () => {
  it('calls onRename once with the channel and the new name, and persists through memory-channels.ts', () => {
    seed({ 3: { freq: 14_200_000, mode: 'USB', name: '' } });
    const onRename = vi.fn();
    const r = render(KNOWN, { onRename });
    r.btn(3, 'name')!.click();
    flushSync();
    const input = r.btn(3, 'name-input') as unknown as HTMLInputElement;
    input.value = 'CLUB NET';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    flushSync();
    expect(onRename).toHaveBeenCalledExactlyOnceWith(3, 'CLUB NET');
    r.dispose();

    // Survives remount — proof the write went through the shared module,
    // not into this component instance's own memory.
    const r2 = render(KNOWN);
    expect(r2.btn(3, 'name')!.textContent?.trim()).toBe('CLUB NET');
    r2.dispose();
  });
});

describe('unknown VFO identity (WRONG-VFO GUARD)', () => {
  // MUTATION: gating the readout on `Number.isFinite(activeFreqHz)` instead
  // of `vfoIdentityKnown` — `UNKNOWN_IDENTITY` carries a real finite
  // frequency, so that reversion would render a number here.
  it('never renders a number for the active-VFO readout, even though the raw frequency is a real finite value', () => {
    const r = render(UNKNOWN_IDENTITY);
    const readout = r.target.querySelector('[data-testid="memory-active-vfo"]')!;
    expect(readout.textContent).not.toMatch(/\d/);
    expect(readout.textContent?.trim()).toBe('');
    expect(readout.textContent).not.toContain('—');
    // Highest shipped `end_hz` (IC-9700, 1_300_000_000) and the longest
    // shipped `[modes].list` label (FTX-1, DATA-FM-N). The pin builds that
    // string; a literal `14ch` that merely repeats the rule is not enough.
    const widest = `${formatFrequencyString(1_300_000_000)} DATA-FM-N`;
    expect(widest).toBe('1300.000.000 DATA-FM-N');
    const reserved = Number(
      ((readout as HTMLElement).style.getPropertyValue('--memory-active-vfo-width').match(/^(\d+)ch$/) ?? [])[1],
    );
    expect(reserved).toBeGreaterThanOrEqual(widest.length);
    const rule = /\.active-vfo\s*\{([^}]*)\}/.exec(SOURCE)?.[1] ?? '';
    expect(rule).toMatch(/min-width:\s*var\(--memory-active-vfo-width/);
    expect(readout.getAttribute('data-observed')).toBe('false');
    r.dispose();
  });

  it('renders the real frequency and mode once identity is known', () => {
    const r = render(KNOWN);
    const readout = r.target.querySelector('[data-testid="memory-active-vfo"]')!;
    expect(readout.textContent).toContain('14.074');
    expect(readout.textContent).toContain('USB');
    r.dispose();
  });
});

/**
 * MOR-6150 — a channel the app has no record of is UNKNOWN, never "empty":
 * the radio may hold something there (some radios cannot be read at all).
 * The unknown row keeps the channel number and its Store affordance, shows
 * one explicit unknown marker, and takes no empty wording or empty styling
 * (no dimmed `empty` row class). This supersedes MOR-2682's empty-row
 * treatment, which read as "nothing is stored here".
 */
describe('channels the app knows nothing about render as unknown, not empty (MOR-6150)', () => {
  function renderAll(): ReturnType<typeof render> {
    seed({ 2: { freq: 7_100_000, mode: 'LSB', name: 'saved' } });
    const r = render(KNOWN);
    const checkbox = r.target.querySelector('input[type="checkbox"]') as HTMLInputElement;
    checkbox.click();
    flushSync();
    return r;
  }

  it('shows the unknown channel alongside the populated one once "All" is shown', () => {
    const r = renderAll();
    expect(r.row(1)).not.toBeNull();
    expect(r.row(2)).not.toBeNull();
    r.dispose();
  });

  it('marks the unknown channel with the unknown marker, never empty wording or the empty row class', () => {
    const r = renderAll();
    const row = r.row(1);
    expect(row).not.toBeNull();
    expect(row?.classList.contains('empty')).toBe(false);
    expect(row?.getAttribute('aria-label')).toBeNull();
    expect(row?.textContent).not.toContain('empty');
    expect(row?.textContent).not.toContain('-- empty --');
    expect(row?.querySelector('.ch-empty-label')).toBeNull();
    const marker = row?.querySelector('.ch-unknown');
    expect(marker?.textContent?.trim()).toBe('Unknown');
    r.dispose();
  });

  it('keeps the channel number and gives the unknown marker no edit affordance', () => {
    const r = renderAll();
    expect(r.row(1)?.querySelector('.ch-number')?.textContent).toBe('01');
    expect(r.row(1)?.querySelector('.ch-unknown')?.tagName).toBe('SPAN');
    expect(r.row(2)?.querySelector('.ch-name')?.tagName).toBe('BUTTON');
    r.dispose();
  });

  it('keeps the store affordance on the unknown row, labelled in words', () => {
    const r = renderAll();
    const store = r.btn(1, 'store');
    expect(store).not.toBeNull();
    expect(store?.textContent?.trim()).toBe('Store');
    expect(store?.disabled).toBe(false);
    r.dispose();
  });

  it('labels the recall affordance in words too', () => {
    const r = renderAll();
    expect(r.btn(2, 'recall')?.textContent?.trim()).toBe('Recall');
    r.dispose();
  });

  it('keeps the channel row a centered flex row, so the marker cannot re-seat it', () => {
    const rule = /\.channel-row\s*\{([^}]*)\}/.exec(SOURCE)?.[1] ?? '';
    expect(rule).toContain('display: flex');
    expect(rule).toContain('align-items: center');
  });

  it('the unknown marker shares the unread-value convention: italic through data-observed', () => {
    const r = renderAll();
    expect(r.row(1)?.querySelector('.ch-unknown')?.getAttribute('data-observed')).toBe('false');
    const rule = /\.ch-unknown\s*\{([^}]*)\}/.exec(SOURCE)?.[1] ?? '';
    expect(rule).toContain('flex: 1 1 auto');
    r.dispose();
  });
});

describe('the radio\'s own stored channels (MOR-3627)', () => {
  it('renders a stored channel through the surface and passes the explicit recall click on', () => {
    const onRecall = vi.fn(() => Promise.resolve(true));
    const r = render(KNOWN, {
      radioMemories: {
        status: 'ready', error: null, group: 0, groups: { first: 0, last: 99 }, recall: true, onRecall,
        entries: [{ group: 0, channel: 4, empty: false, name: 'TEST RPT', frequencyHz: 146_940_000, mode: 'FM' }],
      },
    });
    const row = r.target.querySelector('[data-testid="radio-memory-4"]') as HTMLElement;
    expect(row.textContent).toContain('TEST RPT');
    (r.target.querySelector('[data-testid="radio-memory-4-recall"]') as HTMLButtonElement).click();
    expect(onRecall).toHaveBeenCalledWith(0, 4);
    r.dispose();
  });
});
