import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { loadMemoryChannels, MEMORY_STORAGE_KEY, persistMemoryChannels, type MemoryEntry } from '../memory-channels';
import { localChangeSender, localRevision } from '../memory-local-change';

const OLD: MemoryEntry = { freq: 145_250_000, mode: 'FM', name: 'Pine Ridge' };
const OTHER: MemoryEntry = { freq: 7_074_000, mode: 'USB', name: 'FT8' };

beforeEach(() => persistMemoryChannels(new Map([[1, OLD], [2, OTHER]])));
afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
});

const editName = (name: string, expected = localRevision(OLD)) =>
  ({ group: 0, channel: 1, expected, action: 'edit' as const, edit: { name } });

describe('changing an "In RigPlane" channel', () => {
  it('changes only the named fields, and undo puts the old channel back', async () => {
    const onStored = vi.fn();
    const send = localChangeSender(onStored);
    const changed = await send({
      group: 0, channel: 1, expected: localRevision(OLD), action: 'edit', edit: { frequencyHz: 145_500_000, mode: 'AM' },
    });
    expect(changed.outcome).toBe('done');
    expect(loadMemoryChannels().get(1)).toEqual({ freq: 145_500_000, mode: 'AM', name: 'Pine Ridge' });
    expect(loadMemoryChannels().get(2)).toEqual(OTHER);

    const undone = await send({
      group: 0, channel: 1, expected: changed.revision!, action: 'restore', revision: changed.keptRevision!,
    });
    expect(undone.outcome).toBe('done');
    expect(loadMemoryChannels().get(1)).toEqual(OLD);
    expect(onStored).toHaveBeenCalledTimes(2);
  });

  it('undo refuses when another tab has changed the channel since', async () => {
    const send = localChangeSender(() => {});
    const changed = await send(editName('Mine'));
    persistMemoryChannels(new Map([[1, { ...OLD, name: 'Theirs' }]]));
    const undone = await send({
      group: 0, channel: 1, expected: changed.revision!, action: 'restore', revision: changed.keptRevision!,
    });
    expect(undone).toMatchObject({ outcome: 'changed', reason: 'slot_changed' });
    expect(loadMemoryChannels().get(1)?.name).toBe('Theirs');
  });

  it('keeps a channel another tab saved meanwhile', async () => {
    const send = localChangeSender(() => {});
    persistMemoryChannels(new Map([[1, OLD], [3, OTHER]]));
    await send(editName('New'));
    expect([...loadMemoryChannels().keys()]).toEqual([1, 3]);
  });

  it('says so when the browser refuses to save', async () => {
    const before = localStorage.getItem(MEMORY_STORAGE_KEY);
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('quota'); });
    const onStored = vi.fn();
    expect(await localChangeSender(onStored)(editName('New'))).toMatchObject({
      outcome: 'refused', reason: 'not_saved',
    });
    expect(onStored).not.toHaveBeenCalled();
    expect(localStorage.getItem(MEMORY_STORAGE_KEY)).toBe(before);
  });
});
