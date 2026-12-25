/**
 * MOR-3649: CSV import into the "In RigPlane" list. Pure planning over the
 * codec's result plus the one write; the window renders what this returns.
 *
 * The rules: nothing is written while any row of the file fails; a row whose
 * number is in use, by a damaged entry too, is skipped and counted unless the
 * user ticks it, and then it takes a free number; every column the list has no
 * place for is named. The radio is never touched.
 */
import {
  formatCsvMode,
  type MemoryCsvColumnMapping,
  type MemoryCsvField,
  type MemoryCsvImportResult,
  type MemoryCsvRowError,
} from '../lib/memory-csv';
import {
  damagedMemoryChannels,
  loadMemoryChannels,
  MAX_MEMORY_CHANNELS,
  persistMemoryChannels,
  type MemoryEntry,
} from './memory-channels';
import { formatFrequencyText } from './memory-window-model';

export interface CsvImportRow {
  /** Line number in the file; the row's identity. */
  line: number;
  kind: 'new' | 'number-in-use' | 'already-there' | 'error';
  /** The number the file gives the channel; null when it gives none. */
  number: number | null;
  frequencyHz: number | null;
  /** As in the file; null when it has none. See {@link csvModeQuestions}. */
  mode: string | null;
  name: string;
  error: MemoryCsvRowError | null;
}

export interface CsvImportPlan {
  rows: CsvImportRow[];
  errorCount: number;
  /** Rows whose number the list already uses. */
  inUseCount: number;
  /** The file's column names whose values the list cannot keep, in file order. */
  lostColumns: string[];
}

/** The channel fields an entry of the list has a place for. */
const KEPT: ReadonlySet<MemoryCsvField> = new Set<MemoryCsvField>(['channel', 'name', 'frequencyHz', 'mode']);

function sameEntry(entry: MemoryEntry, row: { frequencyHz: number; mode: string | null; name: string }): boolean {
  return entry.freq === row.frequencyHz && entry.name === row.name && (row.mode === null || entry.mode === row.mode);
}

/** The list's numbers in use now, by damaged entries too. */
export function occupiedNumbers(): Set<number> {
  return new Set(
    [...loadMemoryChannels().keys(), ...damagedMemoryChannels()]
      .filter((number) => Number.isInteger(number) && number >= 1 && number <= MAX_MEMORY_CHANNELS),
  );
}

/** A mode of the file the rows cannot keep; the user picks what replaces it. */
export interface CsvModeQuestion {
  /** The mode as the row carries it; null when the file has none. */
  fileMode: string | null;
  /** The file's own spelling; empty when the file has none. */
  label: string;
  /** Rows that can be imported and need the answer. */
  count: number;
  /** The answer unless the user picks another one. */
  suggested: string | null;
}

/** Narrow FM or AM on a radio that has only the wide one: the same channel, tuned wide. */
function wideMode(mode: string, radioModes: readonly string[]): string | null {
  const wide = mode.endsWith('-N') ? mode.slice(0, -2) : null;
  return wide !== null && radioModes.includes(wide) ? wide : null;
}

/** One question per mode the connected radio does not have, and one for rows
 *  without a mode. No modes known (no radio): every mode stays as it is. */
export function csvModeQuestions(plan: CsvImportPlan, radioModes: readonly string[]): CsvModeQuestion[] {
  const questions = new Map<string | null, CsvModeQuestion>();
  for (const { kind, mode } of plan.rows) {
    if (kind !== 'new' && kind !== 'number-in-use') continue;
    if (mode !== null && (radioModes.length === 0 || radioModes.includes(mode))) continue;
    const question = questions.get(mode) ?? {
      fileMode: mode,
      label: mode === null ? '' : formatCsvMode(mode).text,
      count: 0,
      suggested: mode === null ? null : wideMode(mode, radioModes),
    };
    questions.set(mode, { ...question, count: question.count + 1 });
  }
  return [...questions.values()];
}

export function planCsvImport(
  result: MemoryCsvImportResult,
  existing: ReadonlyMap<number, MemoryEntry>,
  occupied: ReadonlySet<number>,
  radioModes: readonly string[],
): CsvImportPlan {
  const numbered = result.dialect.fieldColumns.channel !== undefined;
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
    // Our extra column (MOR-6530): the real mode, but only for a radio that
    // has it — the same `includes` check the questions below use. Otherwise
    // the row reads exactly as before the column existed: no extra choice,
    // and Import stays enabled.
    const rigplane = row.rigplaneMode;
    const mode = rigplane !== null && (radioModes.length === 0 || radioModes.includes(rigplane))
      ? rigplane
      : (channel.mode ?? null);
    // An unnamed channel is named by its frequency, as "Save frequency" does.
    const name = channel.name?.trim() || formatFrequencyText(frequencyHz);
    const replaced = mode !== null && !radioModes.includes(mode) ? wideMode(mode, radioModes) : null;
    const there = known.some((entry) => sameEntry(entry, { frequencyHz, mode, name })
      || (replaced !== null && sameEntry(entry, { frequencyHz, mode: replaced, name })));
    const number = numbered ? channel.channel : null;
    const inUse = number !== null && occupied.has(number);
    return {
      line: row.row,
      kind: there ? 'already-there' : inUse ? 'number-in-use' : 'new',
      number,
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
    inUseCount: rows.filter((row) => row.kind === 'number-in-use').length,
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
  occupied: ReadonlySet<number>,
): Map<number, number> {
  const rows = plan.rows.filter(
    (row) => (row.kind === 'new' || row.kind === 'number-in-use') && chosen.has(row.line),
  );
  const taken = new Set(occupied);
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
export function defaultChoice(plan: CsvImportPlan, occupied: ReadonlySet<number>): Set<number> {
  const room = MAX_MEMORY_CHANNELS - occupied.size;
  return new Set(plan.rows.filter((row) => row.kind === 'new').slice(0, room).map((row) => row.line));
}

export type CsvImportOutcome =
  | {
    status: 'saved';
    count: number;
    /** Rows left out because their number is in use. */
    skipped: number;
    channels: Map<number, MemoryEntry>;
  }
  /** Another tab took one of the shown numbers; nothing was written. */
  | { status: 'list-changed' }
  /** Nothing was written: a row is incomplete or the browser refused. */
  | { status: 'not-saved' };

/** Write the rows under exactly the numbers the preview showed, all or none. */
export function applyCsvImport(
  plan: CsvImportPlan,
  numbers: ReadonlyMap<number, number>,
  modeOf: (row: CsvImportRow) => string | null,
): CsvImportOutcome {
  if (plan.errorCount > 0) return { status: 'not-saved' };
  const occupied = occupiedNumbers();
  if ([...numbers.values()].some((number) => occupied.has(number))) return { status: 'list-changed' };
  const next = loadMemoryChannels();
  let skipped = 0;
  for (const row of plan.rows) {
    const number = numbers.get(row.line);
    if (number === undefined) {
      if (row.kind === 'number-in-use') skipped += 1;
      continue;
    }
    const mode = modeOf(row);
    if (row.frequencyHz === null || mode === null) return { status: 'not-saved' };
    next.set(number, { freq: row.frequencyHz, mode, name: row.name });
  }
  if (!persistMemoryChannels(next)) return { status: 'not-saved' };
  return { status: 'saved', count: numbers.size, skipped, channels: next };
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
