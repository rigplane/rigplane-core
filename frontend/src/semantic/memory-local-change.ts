/**
 * Edit and undo of one "In RigPlane" channel (MOR-6204), answering
 * like the radio's `memory_change`, so the same Edit channel dialog serves
 * both places. The list stays with its one owner, `memory-channels.ts`;
 * nothing here is ever sent to the radio.
 */
import {
  EMPTY_REVISION,
  type MemoryChangeDto,
  type MemoryChangeRequest,
  type SendMemoryChange,
} from '../lib/types/memory-change';
import type { MemoryEntryDto, MemoryField } from '../lib/types/memory-list';
import { loadMemoryChannels, persistMemoryChannels, type MemoryEntry } from './memory-channels';

/** What a "In RigPlane" channel stores. */
export const LOCAL_EDITABLE: readonly MemoryField[] = ['name', 'frequency', 'mode'];

export function localRevision(entry: MemoryEntry | undefined): string {
  return entry === undefined ? EMPTY_REVISION : JSON.stringify([entry.freq, entry.mode, entry.name]);
}

/** One local channel in the shape the Edit channel dialog takes. */
export function localEntryDto(channel: number, entry: MemoryEntry): MemoryEntryDto {
  return {
    group: 0, channel, empty: false, status: 'stored', name: entry.name, frequencyHz: entry.freq, mode: entry.mode,
  };
}

/**
 * A sender for the local list. Each request works on the list as stored now
 * (another tab may have written it) and is read back, so a browser that
 * refuses to save is reported instead of losing the change silently.
 * `onStored` gets the list after every accepted change. Replaced channels are
 * kept for `restore` while the window that owns this sender is open.
 */
export function localChangeSender(onStored: (channels: Map<number, MemoryEntry>) => void): SendMemoryChange {
  const kept = new Map<string, MemoryEntry>();
  const keptKey = (channel: number, revision: string): string => `${channel}|${revision}`;

  /** Null: not possible here. Deleting stays with the window's own Delete. */
  function next(request: MemoryChangeRequest, now: MemoryEntry): MemoryEntry | null {
    if (request.action === 'edit') {
      const { name, frequencyHz, mode } = request.edit;
      return { ...now, name: name?.trim() ?? now.name, freq: frequencyHz ?? now.freq, mode: mode ?? now.mode };
    }
    if (request.action === 'restore') return kept.get(keptKey(request.channel, request.revision)) ?? null;
    return null;
  }

  return async (request) => {
    const answer = (patch: Partial<MemoryChangeDto>): MemoryChangeDto => ({
      outcome: 'done', reason: null, detail: null, entry: null, revision: null, keptRevision: null, ...patch,
    });
    const channels = loadMemoryChannels();
    const now = channels.get(request.channel);
    const before = localRevision(now);
    if (before !== request.expected) return answer({ outcome: 'changed', reason: 'slot_changed', revision: before });
    // The rule the rename dialog had: a local channel is never left unnamed.
    if (request.action === 'edit' && request.edit.name?.trim() === '') {
      return answer({ outcome: 'refused', reason: 'name_required', revision: before });
    }
    // A number without a usable channel is never written: it can hold a damaged
    // entry, which the list keeps as it is.
    const wanted = now === undefined ? null : next(request, now);
    if (now === undefined || wanted === null) return answer({ outcome: 'refused', reason: 'not_storable', revision: before });

    channels.set(request.channel, wanted);
    persistMemoryChannels(channels);
    const stored = loadMemoryChannels();
    const after = stored.get(request.channel);
    if (localRevision(after) !== localRevision(wanted)) {
      return answer({ outcome: 'refused', reason: 'not_saved', revision: localRevision(after) });
    }
    kept.set(keptKey(request.channel, before), now);
    onStored(stored);
    return answer({
      entry: localEntryDto(request.channel, wanted),
      revision: localRevision(wanted),
      keptRevision: before,
    });
  };
}
