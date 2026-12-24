import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, tick, unmount, type Component } from 'svelte';
import type { MemoryChangeDto, MemoryChangeRequest } from '../../lib/types/memory-change';
import type { MemoryEntryDto } from '../../lib/types/memory-list';
import MemoryEditDialog from '../MemoryEditDialog.svelte';
import MemoryQuickPick from '../MemoryQuickPick.svelte';
import MemoryTransferDialog from '../MemoryTransferDialog.svelte';
import { rowFromEntry, type MemoryRow } from '../memory-window-model';

const mounted: Array<() => void> = [];

function render(component: Component<any>, props: Record<string, unknown>): void {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const instance = mount(component, { target, props });
  flushSync();
  mounted.push(() => { unmount(instance); target.remove(); });
}

afterEach(() => {
  while (mounted.length) mounted.pop()?.();
  localStorage.clear();
});

const find = (testid: string): HTMLElement | null => document.querySelector(`[data-testid="${testid}"]`);
const get = (testid: string): HTMLElement => {
  const element = find(testid);
  if (element === null) throw new Error(`no ${testid}`);
  return element;
};
async function click(testid: string): Promise<void> {
  get(testid).click();
  for (let i = 0; i < 20; i += 1) await tick();
  flushSync();
}
function type(label: string, value: string): void {
  const input = document.querySelector<HTMLInputElement>(`input[aria-label="${label}"]`);
  if (input === null) throw new Error(`no field ${label}`);
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
}

const answer = (patch: Partial<MemoryChangeDto> = {}): MemoryChangeDto => ({
  outcome: 'done', reason: null, detail: null, entry: null, revision: null, keptRevision: null, ...patch,
});
const entry = (channel: number, patch: Partial<MemoryEntryDto> = {}): MemoryEntryDto => ({
  group: 0, channel, empty: false, status: 'stored', name: `CH${channel}`, frequencyHz: 7_074_000, mode: 'USB',
  dataMode: false, filter: 1, toneMode: 'off', toneCentiHz: 8850, tsqlCentiHz: 8850, ...patch,
});
const row = (channel: number): MemoryRow => rowFromEntry(entry(channel), true)!;

describe('MemoryEditDialog', () => {
  const open = (props: Record<string, unknown> = {}) => {
    const send = vi.fn(async (_request: MemoryChangeRequest) => answer());
    const onDone = vi.fn();
    const onClose = vi.fn();
    render(MemoryEditDialog, {
      entry: entry(7), revision: 'rev7', editable: ['name', 'frequency', 'mode', 'filter', 'dataMode', 'toneMode', 'tone', 'tsql'],
      modes: ['USB', 'CW'], tones: [8850, 10_000], slotText: '07', send, onDone, onClose, ...props,
    });
    return { send, onDone, onClose };
  };

  it('shows only the fields this radio stores', () => {
    open();
    expect(find('me-shift')).toBeNull();
    expect(find('me-tone')).not.toBeNull();
  });

  it('sends the changed field with the revision it was read at', async () => {
    const { send, onDone } = open();
    type('Name', 'NEW');
    await click('me-save');
    expect(send).toHaveBeenCalledWith({
      group: 0, channel: 7, expected: 'rev7', action: 'edit', edit: { name: 'NEW' },
    });
    expect(onDone).toHaveBeenCalledOnce();
  });

  it('a refusal keeps the draft and says why', async () => {
    const send = vi.fn(async () => answer({ outcome: 'refused', reason: 'radio_refused' }));
    const { onDone, onClose } = open({ send });
    type('Name', 'NEW');
    await click('me-save');
    expect(get('me-message').textContent).toContain('refused');
    expect(document.querySelector<HTMLInputElement>('input[aria-label="Name"]')?.value).toBe('NEW');
    expect(onDone).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it('an unknown result is never written a second time', async () => {
    const send = vi.fn(async () => answer({ outcome: 'uncertain', reason: 'no_answer' }));
    open({ send });
    type('Name', 'NEW');
    await click('me-save');
    await click('me-save');
    expect(send).toHaveBeenCalledOnce();
    expect(get('me-message').textContent).toContain('not known');
  });

  it('a frequency that cannot be read is not sent', async () => {
    const { send } = open();
    type('Frequency, MHz', 'abc');
    await click('me-save');
    expect(send).not.toHaveBeenCalled();
    expect(find('ui-field-error')).not.toBeNull();
  });

  it('saving with nothing changed only closes', async () => {
    const { send, onClose } = open();
    await click('me-save');
    expect(send).not.toHaveBeenCalled();
    expect(onClose).toHaveBeenCalledOnce();
  });
});

describe('MemoryTransferDialog', () => {
  const open = (props: Record<string, unknown> = {}) => {
    const send = vi.fn(async (_request: MemoryChangeRequest) => answer());
    render(MemoryTransferDialog, {
      kind: 'move', sources: [1, 2].map((channel) => ({ group: 0, channel, revision: `rev${channel}`, row: row(channel) })),
      slots: [10, 12].map((channel) => ({ group: 0, channel, revision: 'empty' })),
      channels: { first: 1, last: 99 }, groupOptions: [], group: 0,
      slotLabel: (_group: number, channel: number) => String(channel).padStart(2, '0'),
      send, onChanged: vi.fn(), onClose: vi.fn(), ...props,
    });
    return { send };
  };
  const rows = () => [...document.querySelectorAll<HTMLElement>('[data-testid="mt-row"]')];

  it('shows the exact old and new numbers before anything is sent', () => {
    const { send } = open();
    const cells = rows().map((item) => [...item.querySelectorAll('td')].map((cell) => cell.textContent?.trim()));
    expect(cells).toEqual([[expect.stringMatching(/^CH1\s+01\s/), '10'], [expect.stringMatching(/^CH2\s+02\s/), '12']]);
    expect(send).not.toHaveBeenCalled();
  });

  it('will not start without enough free numbers', async () => {
    const { send } = open({ slots: [{ group: 0, channel: 10, revision: 'empty' }] });
    expect(find('mt-no-room')).not.toBeNull();
    await click('mt-go');
    expect(send).not.toHaveBeenCalled();
  });

  it('reports done, not known and not started separately', async () => {
    const send = vi.fn(async () => answer())
      .mockImplementationOnce(async () => answer({ outcome: 'uncertain', reason: 'no_answer' }));
    open({ send });
    await click('mt-go');
    expect(rows().map((item) => item.dataset.state)).toEqual(['uncertain', 'untouched']);
    expect(get('mt-summary').textContent).toContain('not started: 1');
    expect(find('mt-go')).toBeNull();
    expect(find('mt-close')).not.toBeNull();
  });
});

describe('MemoryQuickPick', () => {
  const open = (props: Record<string, unknown> = {}) => {
    const onTune = vi.fn(() => true);
    render(MemoryQuickPick, {
      radio: 'IC-705', radioRows: [row(1), row(2)], localRows: [], onTune, onAllChannels: vi.fn(), onClose: vi.fn(), ...props,
    });
    return { onTune };
  };

  it('searches every known channel, and tuning one makes it recent', async () => {
    const { onTune } = open();
    expect(find('mq-empty')).not.toBeNull();
    type('Search channels', 'CH2');
    await click('mq-tune');
    expect(onTune).toHaveBeenCalledWith(expect.objectContaining({ radio: 'IC-705', channel: 2 }));
    mounted.pop()?.();
    open();
    expect(get('mq-recent').textContent).toContain('CH2');
  });

  it('a starred channel moves to the favourites', async () => {
    open();
    type('Search channels', 'CH1');
    await click('mq-star');
    type('Search channels', '');
    expect(get('mq-favourites').textContent).toContain('CH1');
  });
});
