/**
 * memory-channels — the single owner of the 99-channel local memory catalog
 * (MOR-2425 phase A extraction).
 *
 * The IC-7610 class does not support reading memory channel contents over
 * CI-V (`components-v2/panels/MemoryPanel.svelte`'s own docstring), so the
 * catalog is tracked client-side in `localStorage`, never on the radio. This
 * module used to live inline inside `MemoryPanel.svelte`; it is pulled out
 * here so the semantic `MemorySurface.svelte` can read/write the identical
 * key without a second copy of the load/persist logic drifting out of sync
 * with the legacy panel's.
 */

export const MEMORY_STORAGE_KEY = 'rigplane:memory-channels';
export const MAX_MEMORY_CHANNELS = 99;

export interface MemoryEntry {
  freq: number;
  mode: string;
  name: string;
}

function isMemoryEntry(value: unknown): value is MemoryEntry {
  if (typeof value !== 'object' || value === null) return false;
  const { freq, mode, name } = value as Record<string, unknown>;
  return typeof freq === 'number' && Number.isFinite(freq) && freq > 0
    && typeof mode === 'string' && typeof name === 'string';
}

/** The stored catalog, split into usable channels and damaged entries kept
 *  as they are. Throws on unparsable JSON or a refused `localStorage`. */
function readCatalog(): { channels: Map<number, MemoryEntry>; damaged: Map<string, unknown> } {
  const channels = new Map<number, MemoryEntry>();
  const damaged = new Map<string, unknown>();
  const parsed: unknown = JSON.parse(localStorage.getItem(MEMORY_STORAGE_KEY) ?? '{}');
  if (typeof parsed !== 'object' || parsed === null) return { channels, damaged };
  for (const [key, value] of Object.entries(parsed)) {
    const channel = Number(key);
    if (Number.isInteger(channel) && channel >= 1 && channel <= MAX_MEMORY_CHANNELS && isMemoryEntry(value)) {
      channels.set(channel, value);
    } else {
      damaged.set(key, value);
    }
  }
  return { channels, damaged };
}

/** Reads the catalog from `localStorage`, skipping damaged entries (MOR-6318).
 *  Returns an empty map on a missing key, unparsable JSON, or a
 *  `localStorage` access failure — never throws. */
export function loadMemoryChannels(): Map<number, MemoryEntry> {
  if (typeof window === 'undefined') return new Map();
  try {
    return readCatalog().channels;
  } catch {
    return new Map();
  }
}

/** The channel numbers a damaged entry occupies: never offered as free, so
 *  a save does not replace what is stored there. */
export function damagedMemoryChannels(): ReadonlySet<number> {
  try {
    return new Set([...readCatalog().damaged.keys()].map(Number));
  } catch {
    return new Set();
  }
}

/** Writes the catalog back to `localStorage`, keeping the damaged entries as
 *  they are stored. Returns false when the browser refused the write (quota,
 *  private browsing): nothing was saved, and the caller must say so
 *  (MOR-6318). */
export function persistMemoryChannels(channels: ReadonlyMap<number, MemoryEntry>): boolean {
  let damaged: ReadonlyMap<string, unknown> = new Map();
  try {
    damaged = readCatalog().damaged;
  } catch { /* nothing readable to keep */ }
  try {
    const obj: Record<string, unknown> = Object.fromEntries(damaged);
    for (const [k, v] of channels) {
      obj[String(k)] = v;
    }
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify(obj));
    return true;
  } catch (error) {
    console.warn('[memory] the browser refused to save the channel list:', error);
    return false;
  }
}
