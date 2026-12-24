/**
 * MOR-3649: CSV import into the "In RigPlane" list. Pure planning over the
 * codec's result plus the one write; the window renders what this returns.
 *
 * The rules: nothing is written while any row of the file fails, nothing in
 * the list is ever replaced (a row takes a free number), and every column the
 * list has no place for is named. The radio is never touched.
 */
import type {
  MemoryCsvColumnMapping,
  MemoryCsvField,
  MemoryCsvImportResult,
  MemoryCsvRowError,
} from '../lib/memory-csv';
import {
  loadMemoryChannels,
  MAX_MEMORY_CHANNELS,
  persistMemoryChannels,
  type MemoryEntry,
} from './memory-channels';
import { formatFrequencyText } from './memory-window-model';

export interface CsvImportRow {
  /** Line number in the file; the row's identity. */
  line: number;
  kind: 'new' | 'already-there' | 'error';
  /** The number the file gives the channel; null on an error row. */
  number: number | null;
  frequencyHz: number | null;
  /** Null when the file has no mode for the row: the user picks one. */
  mode: string | null;
  name: string;
  error: MemoryCsvRowError | null;
}

export interface CsvImportPlan {
  rows: CsvImportRow[];
  errorCount: number;
  /** The file's column names whose values the list cannot keep, in file order. */
  lostColumns: string[];
}

/** The channel fields an entry of the list has a place for. */
const KEPT: ReadonlySet<MemoryCsvField> = new Set<MemoryCsvField>(['channel', 'name', 'frequencyHz', 'mode']);

function sameEntry(entry: MemoryEntry, row: { frequencyHz: number; mode: string | null; name: string }): boolean {
  return entry.freq === row.frequencyHz && entry.name === row.name && (row.mode === null || entry.mode === row.mode);
}

export function planCsvImport(
  result: MemoryCsvImportResult,
  existing: ReadonlyMap<number, MemoryEntry>,
): CsvImportPlan {
  const lost = new Set<string>();
  const known = [...existing.values()];
  const rows = result.rows.map((row): CsvImportRow => {
    const { channel } = row;
    const frequencyHz = channel?.frequencyHz ?? null;
    if (channel === null || frequencyHz === null) {
      return { line: row.row, kind: 'error', number: null, frequencyHz: null, mode: null, name: '', error: row.error };
    }
    for (const [field, column] of Object.entries(result.dialect.fieldColumns)) {
      if (KEPT.has(field as MemoryCsvField)) continue;
      if (channel[field as MemoryCsvField] != null || (field === 'duplex' && channel.split)) lost.add(column);
    }
    for (const note of row.notes) if (note.column !== null) lost.add(note.column);
    const mode = channel.mode ?? null;
    // An unnamed channel is named by its frequency, as "Save frequency" does.
    const name = channel.name?.trim() || formatFrequencyText(frequencyHz);
    const there = known.some((entry) => sameEntry(entry, { frequencyHz, mode, name }));
    return {
      line: row.row,
      kind: there ? 'already-there' : 'new',
      number: channel.channel,
      frequencyHz,
      mode,
      name,
      error: null,
    };
  });
  const order = result.dialect.columns;
  return {
    rows,
    errorCount: rows.filter((row) => row.kind === 'error').length,
    lostColumns: [...lost].sort((a, b) => order.indexOf(a) - order.indexOf(b)),
  };
}

/**
 * The list number each chosen row gets: the file's own number where it is
 * free, else the lowest free one. A row that finds no room is absent.
 */
export function assignNumbers(
  plan: CsvImportPlan,
  chosen: ReadonlySet<number>,
  existing: ReadonlyMap<number, MemoryEntry>,
): Map<number, number> {
  const rows = plan.rows.filter((row) => row.kind === 'new' && chosen.has(row.line));
  const taken = new Set(existing.keys());
  const numbers = new Map<number, number>();
  for (const row of rows) {
    const wanted = row.number;
    if (wanted === null || wanted < 1 || wanted > MAX_MEMORY_CHANNELS || taken.has(wanted)) continue;
    taken.add(wanted);
    numbers.set(row.line, wanted);
  }
  let next = 1;
  for (const row of rows) {
    if (numbers.has(row.line)) continue;
    while (taken.has(next)) next += 1;
    if (next > MAX_MEMORY_CHANNELS) break;
    taken.add(next);
    numbers.set(row.line, next);
  }
  return numbers;
}

/** The rows chosen when the preview opens: the new ones, as many as fit. */
export function defaultChoice(plan: CsvImportPlan, existing: ReadonlyMap<number, MemoryEntry>): Set<number> {
  const room = Math.max(0, MAX_MEMORY_CHANNELS - existing.size);
  return new Set(plan.rows.filter((row) => row.kind === 'new').slice(0, room).map((row) => row.line));
}

export type CsvImportOutcome =
  | { status: 'saved'; count: number; channels: Map<number, MemoryEntry> }
  /** The list changed meanwhile (another tab) and the rows no longer fit. */
  | { status: 'no-room' }
  /** The browser refused to keep the list. */
  | { status: 'not-saved' };

/** Write the chosen rows, all or none, into the list as it is now. */
export function applyCsvImport(
  plan: CsvImportPlan,
  chosen: ReadonlySet<number>,
  modeForRowsWithout: string | null,
): CsvImportOutcome {
  if (plan.errorCount > 0) return { status: 'not-saved' };
  const next = loadMemoryChannels();
  const numbers = assignNumbers(plan, chosen, next);
  if (numbers.size !== chosen.size) return { status: 'no-room' };
  for (const row of plan.rows) {
    const number = numbers.get(row.line);
    const mode = row.mode ?? modeForRowsWithout;
    if (number === undefined) continue;
    if (row.frequencyHz === null || mode === null) return { status: 'not-saved' };
    next.set(number, { freq: row.frequencyHz, mode, name: row.name });
  }
  persistMemoryChannels(next);
  // persistMemoryChannels swallows a storage failure: read back, so a full or
  // blocked browser storage is told to the user, not reported as success.
  const kept = loadMemoryChannels();
  for (const [number, entry] of next) {
    const back = kept.get(number);
    if (back === undefined || !sameEntry(back, { frequencyHz: entry.freq, mode: entry.mode, name: entry.name })) {
      return { status: 'not-saved' };
    }
  }
  return { status: 'saved', count: chosen.size, channels: kept };
}

// ── Column matches made by hand, remembered per layout ──

const LAYOUTS_KEY = 'rigplane:memory-csv-layouts';
const MAX_LAYOUTS = 20;

/** The targets the match offers: what an entry of the list can hold. */
export const MATCH_TARGETS = ['not-used', 'channel', 'name', 'frequencyHz', 'mode'] as const;
export type MatchTarget = (typeof MATCH_TARGETS)[number];

export interface ColumnMatch {
  targets: MatchTarget[];
  hasHeader: boolean;
}

function isMatch(value: unknown, columns: number): value is ColumnMatch {
  const match = value as Partial<ColumnMatch> | null;
  return typeof match === 'object' && match !== null && typeof match.hasHeader === 'boolean'
    && Array.isArray(match.targets) && match.targets.length === columns
    && match.targets.every((target) => MATCH_TARGETS.includes(target));
}

function loadLayouts(): [string, unknown][] {
  try {
    const parsed: unknown = JSON.parse(localStorage.getItem(LAYOUTS_KEY) ?? '[]');
    return Array.isArray(parsed)
      ? parsed.filter((item): item is [string, unknown] => Array.isArray(item) && typeof item[0] === 'string')
      : [];
  } catch {
    return [];
  }
}

export function recallMatch(header: readonly string[]): ColumnMatch | null {
  const found = loadLayouts().find(([key]) => key === JSON.stringify(header))?.[1];
  return isMatch(found, header.length) ? found : null;
}

/** Only a file with a header row has a layout to recognise next time. */
export function rememberMatch(header: readonly string[], match: ColumnMatch): void {
  if (!match.hasHeader) return;
  const key = JSON.stringify(header);
  const rest = loadLayouts().filter(([other]) => other !== key);
  try {
    localStorage.setItem(LAYOUTS_KEY, JSON.stringify([[key, match], ...rest].slice(0, MAX_LAYOUTS)));
  } catch { /* the match is asked again next time */ }
}

export function mappingOf(match: ColumnMatch): MemoryCsvColumnMapping {
  return Object.fromEntries(match.targets.map((target, index) => [index, target]));
}
