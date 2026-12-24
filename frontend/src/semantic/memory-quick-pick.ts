/**
 * Favourites and recent channels of the quick pick (MOR-6204). Browser-only,
 * like the "In RigPlane" list, under a key of its own: nothing here is ever
 * sent to the radio. A radio channel is remembered with its radio's name, so
 * channel 7 of one radio is never offered for another.
 */
import type { MemoryRow } from './memory-window-model';

export const QUICK_PICK_STORAGE_KEY = 'rigplane:memory-quick-pick';
export const MAX_RECENT = 8;

/** What the list shows before (or without) a fresh read of the channel. */
export interface QuickPickItem {
  /** Radio name, or null for a channel of the "In RigPlane" list. */
  radio: string | null;
  group: number;
  channel: number;
  name: string;
  frequencyHz: number;
  mode: string;
}

export interface QuickPick {
  favourites: QuickPickItem[];
  recent: QuickPickItem[];
}

function isItem(value: unknown): value is QuickPickItem {
  if (typeof value !== 'object' || value === null) return false;
  const item = value as Record<string, unknown>;
  return (item.radio === null || typeof item.radio === 'string')
    && Number.isInteger(item.group) && Number.isInteger(item.channel)
    && typeof item.name === 'string' && Number.isFinite(item.frequencyHz) && typeof item.mode === 'string';
}

/** A damaged entry is skipped, never the whole list. */
export function loadQuickPick(): QuickPick {
  let parsed: unknown = null;
  try {
    parsed = JSON.parse(localStorage.getItem(QUICK_PICK_STORAGE_KEY) ?? 'null');
  } catch { /* unreadable or unparsable: start empty */ }
  const list = (key: keyof QuickPick): QuickPickItem[] => {
    const raw = (parsed as Record<string, unknown> | null)?.[key];
    return Array.isArray(raw) ? raw.filter(isItem) : [];
  };
  return { favourites: list('favourites'), recent: list('recent') };
}

/** False when the browser refused to store the list. */
export function saveQuickPick(picks: QuickPick): boolean {
  try {
    localStorage.setItem(QUICK_PICK_STORAGE_KEY, JSON.stringify(picks));
    return true;
  } catch {
    return false;
  }
}

export function itemFromRow(row: MemoryRow, radio: string | null): QuickPickItem | null {
  if (row.frequencyHz === null) return null;
  return {
    radio, group: row.group, channel: row.channel, name: row.name, frequencyHz: row.frequencyHz, mode: row.mode,
  };
}

export function sameSlot(a: QuickPickItem, b: QuickPickItem): boolean {
  return a.radio === b.radio && a.group === b.group && a.channel === b.channel;
}

export function toggleFavourite(picks: QuickPick, item: QuickPickItem): QuickPick {
  const rest = picks.favourites.filter((candidate) => !sameSlot(candidate, item));
  return { ...picks, favourites: rest.length < picks.favourites.length ? rest : [...rest, item] };
}

/** The newest first, each channel once. */
export function noteRecent(picks: QuickPick, item: QuickPickItem): QuickPick {
  const rest = picks.recent.filter((candidate) => !sameSlot(candidate, item));
  return { ...picks, recent: [item, ...rest].slice(0, MAX_RECENT) };
}

/** The items the connected radio can tune: its own channels and the local list. */
export function forRadio(items: readonly QuickPickItem[], radio: string | null): QuickPickItem[] {
  return items.filter((item) => item.radio === null || item.radio === radio);
}
