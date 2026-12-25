import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, tick, unmount, type Component } from 'svelte';
import type { MemoryChangeDto, MemoryChangeRequest } from '../../lib/types/memory-change';
import type { MemoryEntryDto } from '../../lib/types/memory-list';
import MemoryEditDialog from '../MemoryEditDialog.svelte';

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
