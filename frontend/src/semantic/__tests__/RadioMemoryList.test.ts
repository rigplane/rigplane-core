import { readFileSync } from 'node:fs';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import RadioMemoryList from '../RadioMemoryList.svelte';
import { formatShift, formatTone } from '../memory-list-format';
import type { MemoryEntryDto } from '../../lib/types/memory-list';

const SOURCE = readFileSync('src/semantic/RadioMemoryList.svelte', 'utf8');

const stored: MemoryEntryDto = {
  group: 0, channel: 4, empty: false, name: 'TEST RPT', frequencyHz: 146_940_000, mode: 'FM',
  duplex: 'plus', offsetHz: 600_000, toneMode: 'tone', toneCentiHz: 13_650, tsqlCentiHz: 13_650, dtcsCode: 23,
};
const empty: MemoryEntryDto = { group: 0, channel: 5, empty: true };

const mounted: Array<() => void> = [];
function render(props: Record<string, unknown> = {}) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = mount(RadioMemoryList, {
    target,
    props: { status: 'ready', error: null, entries: [stored, empty], group: 0, groups: { first: 0, last: 99 }, recall: true, hasMore: false, ...props },
  });
  flushSync();
  mounted.push(() => { unmount(component); target.remove(); });
  return target;
}
afterEach(() => { while (mounted.length) mounted.pop()?.(); });

describe('formatShift / formatTone', () => {
  it('prints the shift with its offset and the tone with its frequency', () => {
    expect(formatShift(stored)).toBe('+0.600');
    expect(formatShift({ ...stored, duplex: 'minus', offsetHz: 5_000_000 })).toBe('-5.000');
    expect(formatShift({ ...stored, offsetHz: 600_100 })).toBe('+0.6001'); // the radio keeps 100 Hz
    expect(formatShift({ ...stored, duplex: 'simplex' })).toBe('');
    expect(formatTone(stored)).toBe('T 136.5');
    expect(formatTone({ ...stored, toneMode: 'tsql', tsqlCentiHz: 8_850 })).toBe('TSQL 88.5');
    expect(formatTone({ ...stored, toneMode: 'dtcs' })).toBe('DCS 023');
    expect(formatTone({ ...stored, toneMode: 'off' })).toBe('');
    expect(formatTone({ ...stored, toneMode: 'pr_freq' })).toBe('PR FREQ');
    expect(formatTone({ ...stored, toneMode: 'rev_tone' })).toBe('REV TONE');
  });

  it('keeps what the FTX-1 does not report unknown instead of printing zeros', () => {
    const ftx1: MemoryEntryDto = { group: 0, channel: 25, empty: false, mode: 'FM', duplex: 'plus', offsetHz: null, toneMode: 'tone', toneCentiHz: null, dtcsCode: null };
    expect(formatShift(ftx1)).toBe('+');
    expect(formatTone(ftx1)).toBe('T');
    expect(formatTone({ ...ftx1, toneMode: 'dtcs' })).toBe('DCS');
  });
});

describe('RadioMemoryList', () => {
  it('lists stored channels only, with name, frequency, mode, shift and tone', () => {
    const root = render();
    expect(root.querySelector('[data-testid="radio-memory-5"]')).toBeNull();
    const row = root.querySelector('[data-testid="radio-memory-4"]') as HTMLElement;
    expect(row.textContent).toContain('TEST RPT');
    expect(row.textContent).toContain('FM');
    expect(row.textContent).toContain('+0.600');
    expect(row.textContent).toContain('T 136.5');
    expect(root.querySelector('[data-testid="radio-memories-status"]')?.textContent).toContain('1 stored');
  });

  it('tells a DATA channel from a voice channel of the same mode', () => {
    const root = render({ entries: [stored, { ...stored, channel: 6, dataMode: true }] });
    expect(root.querySelector('[data-testid="radio-memory-4"] .rm-mode')?.textContent).toBe('FM');
    expect(root.querySelector('[data-testid="radio-memory-6"] .rm-mode')?.textContent).toBe('FM DATA');
  });

  it('recall is an explicit click that passes the slot to the callback', () => {
    const onRecall = vi.fn(() => Promise.resolve(true));
    const root = render({ onRecall });
    expect(onRecall).not.toHaveBeenCalled();
    (root.querySelector('[data-testid="radio-memory-4-recall"]') as HTMLButtonElement).click();
    expect(onRecall).toHaveBeenCalledWith(0, 4);
  });

  it('highlights the row only after the recall is reported accepted, and keeps it after a refusal (MOR-6150)', async () => {
    const answers: Array<(accepted: boolean) => void> = [];
    const onRecall = vi.fn(() => new Promise<boolean>((resolve) => { answers.push(resolve); }));
    const root = render({ entries: [stored, { ...stored, channel: 6 }], onRecall });
    const row = (ch: number) => root.querySelector(`[data-testid="radio-memory-${ch}"]`);
    (root.querySelector('[data-testid="radio-memory-4-recall"]') as HTMLButtonElement).click();
    flushSync();
    // The click alone never moves the highlight — it is still undecided.
    expect(row(4)?.classList.contains('selected')).toBe(false);
    answers[0]!(true);
    await Promise.resolve();
    flushSync();
    expect(row(4)?.classList.contains('selected')).toBe(true);
    // A refused recall of another channel leaves the highlight where it was.
    (root.querySelector('[data-testid="radio-memory-6-recall"]') as HTMLButtonElement).click();
    flushSync();
    answers[1]!(false);
    await Promise.resolve();
    flushSync();
    expect(row(4)?.classList.contains('selected')).toBe(true);
    expect(row(6)?.classList.contains('selected')).toBe(false);
  });

  it('keys the highlight by group and channel, so another group\'s channel 04 is not the recalled one (MOR-6150)', async () => {
    const answers: Array<(accepted: boolean) => void> = [];
    const onRecall = vi.fn(() => new Promise<boolean>((resolve) => { answers.push(resolve); }));
    // Channel 04 of group 07 and channel 04 of group 02 are different memories.
    const root = render({ entries: [{ ...stored, group: 7 }, { ...stored, group: 2 }], group: 7, onRecall });
    const rows = root.querySelectorAll('[data-testid="radio-memory-4"]');
    (root.querySelector('[data-testid="radio-memory-4-recall"]') as HTMLButtonElement).click();
    flushSync();
    expect(onRecall).toHaveBeenCalledWith(7, 4);
    answers[0]!(true);
    await Promise.resolve();
    flushSync();
    expect(rows[0]!.classList.contains('selected')).toBe(true);
    expect(rows[1]!.classList.contains('selected')).toBe(false);
  });

  describe('an accepted recall moves the highlight unless a later one was already accepted (MOR-6150)', () => {
    /** Channel 04 then 06 recalled at once, both still undecided. */
    function pendingRecalls() {
      const answers: Array<(accepted: boolean) => void> = [];
      const onRecall = vi.fn(() => new Promise<boolean>((resolve) => { answers.push(resolve); }));
      const root = render({ entries: [stored, { ...stored, channel: 6 }], onRecall });
      const selected = (ch: number) =>
        root.querySelector(`[data-testid="radio-memory-${ch}"]`)?.classList.contains('selected');
      const recall = (ch: number) =>
        (root.querySelector(`[data-testid="radio-memory-${ch}-recall"]`) as HTMLButtonElement).click();
      const answer = async (index: number, accepted: boolean) => {
        answers[index]!(accepted);
        await Promise.resolve();
        flushSync();
      };
      recall(4);
      flushSync();
      recall(6);
      flushSync();
      return { selected, answer };
    }

    it('moves it when the radio accepts the first and refuses the second', async () => {
      const { selected, answer } = pendingRecalls();
      await answer(0, true);
      expect(selected(4)).toBe(true);
      await answer(1, false);
      // The refusal moves nothing: the highlight stays on the channel the radio took.
      expect(selected(4)).toBe(true);
      expect(selected(6)).toBe(false);
    });

    it('does not move it back when the later recall was accepted first', async () => {
      const { selected, answer } = pendingRecalls();
      await answer(1, true);
      expect(selected(6)).toBe(true);
      // 04's answer arrives late; the radio is on 06 now.
      await answer(0, true);
      expect(selected(6)).toBe(true);
      expect(selected(4)).toBe(false);
    });
  });

  it('gives the recalled row the selected look of the other memory list, in that list\'s own colours (MOR-6150)', () => {
    // The `selected` class alone paints nothing: the rule must exist, and
    // each of its colours must be the one `MemoryPanel.svelte` already uses.
    const rule = /\.radio-memory-row\.selected\s*\{([^}]*)\}/.exec(SOURCE)?.[1] ?? '';
    const legacy = /\.channel-row\.selected\s*\{([^}]*)\}/.exec(
      readFileSync('src/components-v2/panels/MemoryPanel.svelte', 'utf8'),
    )?.[1] ?? '';
    expect(rule).not.toBe('');
    for (const colour of ['background: rgba(0, 212, 255, 0.08)', 'var(--v2-accent-cyan, #00d4ff)']) {
      expect(rule).toContain(colour);
      expect(legacy).toContain(colour);
    }
  });

  it('shows the group chooser only for radios with groups and reports a change', () => {
    const onGroupChange = vi.fn();
    const root = render({ onGroupChange });
    const input = root.querySelector('[data-testid="radio-memories-group"]') as HTMLInputElement;
    input.value = '3';
    input.dispatchEvent(new Event('change', { bubbles: true }));
    expect(onGroupChange).toHaveBeenCalledWith(3);
    const none = render({ groups: { first: 0, last: 0 } });
    expect(none.querySelector('[data-testid="radio-memories-group"]')).toBeNull();
  });

  it('shows loading and the failure text', () => {
    expect(render({ status: 'loading', entries: [] }).textContent).toContain('Reading');
    expect(render({ status: 'error', error: 'fetchMemoryPage: 503', entries: [] }).textContent).toContain('503');
  });

  it('shows More only when channels remain and invokes the callback only on click', () => {
    const onLoadMore = vi.fn();
    const root = render({ hasMore: true, onLoadMore });
    const more = root.querySelector<HTMLButtonElement>('[data-testid="radio-memories-more"]');
    expect(more).not.toBeNull();
    expect(more!.textContent?.trim()).toBe('More');
    expect(more!.disabled).toBe(false);
    expect(onLoadMore).not.toHaveBeenCalled();
    more!.click();
    expect(onLoadMore).toHaveBeenCalledOnce();
    expect(render({ hasMore: false, onLoadMore }).querySelector('[data-testid="radio-memories-more"]')).toBeNull();
  });

  it('disables More while a page is in flight', () => {
    const onLoadMore = vi.fn();
    const root = render({ hasMore: true, status: 'loading', onLoadMore });
    const more = root.querySelector<HTMLButtonElement>('[data-testid="radio-memories-more"]');
    expect(more).not.toBeNull();
    expect(more!.disabled).toBe(true);
    more!.click();
    expect(onLoadMore).not.toHaveBeenCalled();
  });
});

describe('RadioMemoryList controls in the memory rail', () => {
  it('keeps Recall and the toolbar controls available with a long channel name', () => {
    const onRecall = vi.fn(() => Promise.resolve(true));
    const onReload = vi.fn();
    const onGroupChange = vi.fn();
    const root = render({
      entries: [{ ...stored, name: 'A long repeater name in the narrow memory rail' }],
      onRecall, onReload, onGroupChange,
    });
    const toolbar = root.querySelector<HTMLElement>('.radio-memories-toolbar')!;
    const recall = root.querySelector<HTMLButtonElement>('[data-testid="radio-memory-4-recall"]')!;
    const reload = toolbar.querySelector<HTMLButtonElement>('[data-testid="radio-memories-reload"]')!;
    const group = toolbar.querySelector<HTMLInputElement>('[data-testid="radio-memories-group"]')!;
    for (const element of [toolbar, recall, reload, group]) {
      expect(getComputedStyle(element).display).not.toBe('none');
    }
    expect(recall.disabled).toBe(false);
    expect(reload.disabled).toBe(false);
    recall.focus();
    expect(document.activeElement).toBe(recall);
    recall.click();
    reload.click();
    group.value = '3';
    group.dispatchEvent(new Event('change', { bubbles: true }));
    expect(onRecall).toHaveBeenCalledWith(0, 4);
    expect(onReload).toHaveBeenCalledOnce();
    expect(onGroupChange).toHaveBeenCalledWith(3);
  });

  it('renders a long list with the last Recall and the toolbar still available', () => {
    const entries = Array.from({ length: 100 }, (_, channel) => ({ ...stored, channel }));
    const onRecall = vi.fn(() => Promise.resolve(true));
    const root = render({ entries, onRecall });
    const list = root.querySelector<HTMLElement>('[role="list"]')!;
    const toolbar = root.querySelector<HTMLElement>('.radio-memories-toolbar')!;
    expect(list.querySelectorAll('[role="listitem"]')).toHaveLength(entries.length);
    expect(list.contains(toolbar)).toBe(false);
    expect(toolbar.querySelector('[data-testid="radio-memories-reload"]')).not.toBeNull();
    expect(toolbar.querySelector('[data-testid="radio-memories-status"]')?.textContent).toContain('100 stored');
    const recall = list.querySelector<HTMLButtonElement>('[data-testid="radio-memory-99-recall"]')!;
    for (const element of [list, toolbar, recall]) {
      expect(getComputedStyle(element).display).not.toBe('none');
    }
    expect(recall.disabled).toBe(false);
    recall.focus();
    expect(document.activeElement).toBe(recall);
    recall.click();
    expect(onRecall).toHaveBeenCalledWith(0, 99);
  });
});
