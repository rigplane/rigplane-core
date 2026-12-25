/**
 * The view model of the new Memory window (MOR-6203): pure derivations over
 * the page DTOs of `GET /api/v1/memories` and the local catalogue. No state,
 * no i18n, no DOM — the components render what these functions return.
 *
 * Statuses follow `slotStatus` (`memory-list-format.ts`): `stored` rows are
 * listed, `empty` slots are not, `unreadable` is a row that says so, cannot
 * be tuned and is never counted; an unknown status is treated as unreadable
 * and an older server (no `status`) is derived from `empty`.
 */
import { formatFrequency } from '../components-v2/display/frequency-format';
import type { MemoryEntryDto } from '../lib/types/memory-list';
import { MAX_MEMORY_CHANNELS, type MemoryEntry } from './memory-channels';
import { formatTone, slotStatus } from './memory-list-format';

export type MemoryColumnId = 'number' | 'name' | 'frequency' | 'mode' | 'tone' | 'shift' | 'group';

export interface MemoryRow {
  /** Stable identity: `radio/<group>/<channel>` or `local/<channel>`. */
  key: string;
  group: number;
  channel: number;
  status: 'stored' | 'unreadable';
  name: string;
  frequencyHz: number | null;
  /** `444.825 000` — the window's separator, the picture's. */
  frequencyText: string;
  mode: string;
  tone: string;
  /** Shift in kHz with its sign, e.g. `−600`, `+5000`; sign alone when unknown. */
  shift: string;
  /** Sort key for the shift column; null sorts last. */
  shiftKhz: number | null;
  tunable: boolean;
  /** Lowercase haystack for the name/frequency search. */
  searchText: string;
}

/** `444.825 000` (the picture), from the shared digit groups. */
export function formatFrequencyText(frequencyHz: number): string {
  const { mhz, khz, hz } = formatFrequency(frequencyHz);
  return `${mhz}.${khz} ${hz}`;
}

/** Shift cell in kHz (the picture's `Сдвиг, кГц`): `−600`, `+5000`. */
export function formatShiftKhz(entry: MemoryEntryDto): string {
  if (entry.duplex !== 'plus' && entry.duplex !== 'minus') return '';
  const sign = entry.duplex === 'plus' ? '+' : '−'; // U+2212, the picture's minus
  if (entry.offsetHz == null) return sign; // unknown (FTX-1: a band menu value)
  return `${sign}${Math.round(entry.offsetHz / 1000)}`;
}

function searchHaystack(name: string, frequencyText: string): string {
  // The spaced form (`444.825 000`), the compact one (`444.825000`) and the
  // bare digits (`444825000`), so a query matches any typing habit — "145350"
  // finds 145.350 (MOR-6204).
  return `${name} ${frequencyText} ${frequencyText.replace(' ', '')} ${frequencyText.replace(/\D/g, '')}`
    .toLowerCase();
}

/** One radio slot as a window row; `recall` is the page's recall capability. */
export function rowFromEntry(entry: MemoryEntryDto, recall: boolean): MemoryRow | null {
  const status = slotStatus(entry);
  if (status === 'empty') return null;
  const stored = status === 'stored';
  const frequencyHz = stored ? (entry.frequencyHz ?? null) : null;
  const frequencyText = frequencyHz === null ? '' : formatFrequencyText(frequencyHz);
  const name = stored ? (entry.name ?? '') : '';
  return {
    key: `radio/${entry.group}/${entry.channel}`,
    group: entry.group,
    channel: entry.channel,
    status,
    name,
    frequencyHz,
    frequencyText,
    mode: stored ? `${entry.mode ?? ''}${entry.dataMode ? ' DATA' : ''}` : '',
    tone: stored ? formatTone(entry) : '',
    shift: stored ? formatShiftKhz(entry) : '',
    shiftKhz: stored && entry.offsetHz != null ? Math.round(entry.offsetHz / 1000) : null,
    tunable: stored && recall,
    searchText: searchHaystack(name, frequencyText),
  };
}

/** One channel of the local catalogue (`memory-channels.ts`) as a window row. */
export function localRow(channel: number, entry: MemoryEntry): MemoryRow {
  const frequencyText = formatFrequencyText(entry.freq);
  return {
    key: `local/${channel}`,
    group: 0,
    channel,
    status: 'stored',
    name: entry.name,
    frequencyHz: entry.freq,
    frequencyText,
    mode: entry.mode,
    tone: '',
    shift: '',
    shiftKhz: null,
    tunable: true,
    searchText: searchHaystack(entry.name, frequencyText),
  };
}

const FIELD_COLUMNS: Readonly<Record<string, MemoryColumnId>> = {
  name: 'name',
  frequency: 'frequency',
  mode: 'mode',
  toneMode: 'tone',
  tone: 'tone',
  tsql: 'tone',
  dtcs: 'tone',
  duplex: 'shift',
  offset: 'shift',
  // filter, dataMode and split carry no column of their own; a dataMode
  // flag prints inside the mode cell.
};

function ordered(columns: ReadonlySet<MemoryColumnId>, hasGroups: boolean): MemoryColumnId[] {
  const result: MemoryColumnId[] = ['number'];
  for (const id of ['name', 'frequency', 'mode', 'tone', 'shift'] as const) {
    if (columns.has(id)) result.push(id);
  }
  if (hasGroups) result.push('group');
  return result;
}

/**
 * The columns the window shows from the page's `fields` (MOR-6209): a column
 * the radio does not carry is not shown, and a name the window does not know
 * is skipped. `fields` missing (older server): the columns that carry values
 * in the rows read so far.
 */
export function columnsFor(
  fields: readonly string[] | undefined,
  entries: readonly MemoryEntryDto[],
  hasGroups: boolean,
): MemoryColumnId[] {
  if (fields !== undefined) {
    const known = new Set<MemoryColumnId>();
    for (const field of fields) {
      const column = FIELD_COLUMNS[field];
      if (column !== undefined) known.add(column);
    }
    return ordered(known, hasGroups);
  }
  const carried = new Set<MemoryColumnId>();
  for (const entry of entries) {
    if (slotStatus(entry) !== 'stored') continue;
    if (entry.name) carried.add('name');
    if (entry.frequencyHz != null) carried.add('frequency');
    if (entry.mode) carried.add('mode');
    if (formatTone(entry)) carried.add('tone');
    if (formatShiftKhz(entry)) carried.add('shift');
  }
  return ordered(carried, hasGroups);
}

/**
 * MOR-6204: the lowest free channel number of the local catalogue — a saved
 * frequency never asks the operator for a number, it takes the first gap.
 * `reserved` numbers hold damaged entries and are not free (MOR-6318).
 * Null when the catalogue is full.
 */
export function lowestFreeChannel(
  channels: ReadonlyMap<number, MemoryEntry>,
  reserved: ReadonlySet<number> = new Set(),
): number | null {
  for (let channel = 1; channel <= MAX_MEMORY_CHANNELS; channel += 1) {
    if (!channels.has(channel) && !reserved.has(channel)) return channel;
  }
  return null;
}

/** Stored-row count per group, for the group rail; unreadable is never counted. */
export function groupCounts(rows: readonly MemoryRow[]): Map<number, number> {
  const counts = new Map<number, number>();
  for (const row of rows) {
    if (row.status !== 'stored') continue;
    counts.set(row.group, (counts.get(row.group) ?? 0) + 1);
  }
  return counts;
}

/**
 * Name/frequency search across all groups (flow 3): the query is split into
 * tokens, a comma reads as a decimal point and every token must appear in the
 * row's haystack. An empty query lists everything in the group filter.
 */
export function rowMatches(row: MemoryRow, query: string): boolean {
  const tokens = query.trim().toLowerCase().replaceAll(',', '.').split(/\s+/).filter(Boolean);
  return tokens.every((token) => row.searchText.includes(token));
}

/**
 * MOR-6204: a search covers every group of the current place — the group
 * filter applies only while the query is empty, so "Summit" in another
 * group is found instead of reporting "nothing found".
 */
export function rowInScope(row: MemoryRow, groupFilter: number | 'all', query: string): boolean {
  if (query.trim() !== '') return true;
  return groupFilter === 'all' || row.group === groupFilter;
}

const collator = new Intl.Collator(undefined, { sensitivity: 'base' });

function byAddress(a: MemoryRow, b: MemoryRow): number {
  return a.group - b.group || a.channel - b.channel;
}

/** Sort only changes the view. Ties fall back to the slot address. */
export function sortRows(
  rows: readonly MemoryRow[],
  column: MemoryColumnId,
  dir: 1 | -1,
): MemoryRow[] {
  const compare = (a: MemoryRow, b: MemoryRow): number => {
    switch (column) {
      case 'name': return collator.compare(a.name, b.name);
      case 'frequency': return (a.frequencyHz ?? Number.MAX_SAFE_INTEGER) - (b.frequencyHz ?? Number.MAX_SAFE_INTEGER);
      case 'mode': return collator.compare(a.mode, b.mode);
      case 'tone': return collator.compare(a.tone, b.tone);
      case 'shift': return (a.shiftKhz ?? Number.MAX_SAFE_INTEGER) - (b.shiftKhz ?? Number.MAX_SAFE_INTEGER);
      case 'group': return a.group - b.group;
      default: return 0; // number: the address itself, the tie-break below
    }
  };
  return [...rows].sort((a, b) => dir * compare(a, b) || byAddress(a, b));
}

/** The observed row key the speaker/RX mark belongs to, or null. */
export function observedRadioKey(
  rx: { group: number | null; channel: number } | null,
  rows: readonly MemoryRow[],
  groupAddressed = false,
): string | null {
  if (rx === null) return null;
  // MOR-6204: on a group-addressed radio a report that carries no group
  // gets NO active mark at all. Even a single match is a guess there: a
  // read still in progress can hold the same channel number in a group not
  // read yet, and a wrong mark on another group's station is worse than
  // none.
  if (rx.group === null && groupAddressed) return null;
  const matches = rows.filter(
    (candidate) => candidate.status === 'stored' && candidate.channel === rx.channel
      && (rx.group === null || candidate.group === rx.group),
  );
  // The radio's report carries no group on every profile. When the group is
  // unknown, the channel number alone must name exactly one row: two groups
  // holding the same channel number makes the mark a guess, and a wrong mark
  // on another group's station is worse than none.
  if (matches.length !== 1) return null;
  return matches[0].key;
}

/**
 * The local-place counterpart of `observedRadioKey`: a locally tuned channel
 * puts the VFO on its frequency, so the observed VFO frequency and mode are
 * the radio's report — the mark never lands on a row that was merely clicked.
 */
export function observedLocalKey(
  vfo: { frequencyHz: number; mode: string } | null,
  rows: readonly MemoryRow[],
): string | null {
  if (vfo === null) return null;
  const row = rows.find(
    (candidate) => candidate.status === 'stored'
      && candidate.frequencyHz === vfo.frequencyHz && candidate.mode === vfo.mode,
  );
  return row?.key ?? null;
}
