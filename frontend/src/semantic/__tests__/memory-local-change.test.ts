import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { loadMemoryChannels, MEMORY_STORAGE_KEY, persistMemoryChannels, type MemoryEntry } from '../memory-channels';
import { changeMessage } from '../memory-change-text';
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

  it('channels saved by an earlier version survive an edit and its undo unchanged', async () => {
    // The stored text as today's app writes it, plus what must not get lost:
    // a field this version does not know and two damaged entries.
    const stored = '{"1":{"freq":145250000,"mode":"FM","name":"Pine Ridge","note":"kept"},'
      + '"2":{"freq":7074000,"mode":"USB","name":"FT8"},"5":null,"9":{"freq":"14.074","mode":"USB","name":"Bad"}}';
    localStorage.setItem(MEMORY_STORAGE_KEY, stored);
    const send = localChangeSender(() => {});

    const changed = await send(editName('New'));
    expect(changed.outcome).toBe('done');
    expect(localStorage.getItem(MEMORY_STORAGE_KEY)).toBe(stored.replace('Pine Ridge', 'New'));

    const undone = await send({
      group: 0, channel: 1, expected: changed.revision!, action: 'restore', revision: changed.keptRevision!,
    });
    expect(undone.outcome).toBe('done');
    expect(localStorage.getItem(MEMORY_STORAGE_KEY)).toBe(stored);
  });

  it('never writes to a number without a usable channel', async () => {
    const before = localStorage.getItem(MEMORY_STORAGE_KEY);
    const answer = await localChangeSender(() => {})({
      group: 0, channel: 7, expected: 'empty', action: 'edit', edit: { name: 'X' },
    });
    expect(answer.outcome).toBe('refused');
    expect(localStorage.getItem(MEMORY_STORAGE_KEY)).toBe(before);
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

  it('trims a name and never saves an empty one', async () => {
    const send = localChangeSender(() => {});
    const empty = await send(editName('   '));
    expect(empty).toMatchObject({ outcome: 'refused', reason: 'name_required' });
    expect(changeMessage(empty)).toBe('Enter a name for the channel.');
    expect(loadMemoryChannels().get(1)).toEqual(OLD);
    await send(editName('  New '));
    expect(loadMemoryChannels().get(1)?.name).toBe('New');
  });

  it('a channel changed meanwhile is not said to be in the radio', async () => {
    const changed = await localChangeSender(() => {})(editName('New', 'an older revision'));
    expect(changed.outcome).toBe('changed');
    expect(changeMessage(changed)).not.toMatch(/radio/i);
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
