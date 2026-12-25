/**
 * MOR-3647: CSV export of the channels the Memory window shows, in the generic
 * CSV layout CHIRP opens. Pure: the text of the file plus everything the file
 * cannot carry, so the window names it before anything is saved.
 */
import { exportMemoryCsv, type MemoryCsvChannel } from '../lib/memory-csv';
import type { MemoryEntryDto } from '../lib/types/memory-list';
import type { MemoryRow } from './memory-window-model';
import { slotStatus } from './memory-list-format';

/** What the file cannot carry; each has its own message in the window. */
export type CsvExportLoss =
  | 'failed'
  | 'unreadable'
  | 'renumbered'
  | 'shiftUnknown'
  | 'toneUnknown'
  | 'toneMode'
  | 'data'
  | 'filter'
  | 'splitDetails'
  | 'mode'
  | 'name';

export interface CsvExportPlan {
  csv: string;
  /** Channels written into the file. */
  count: number;
  losses: { kind: CsvExportLoss; count: number }[];
  /** Modes written as another one, each pair once; reading the file back restores the real mode on a radio that has it, unless Mode was changed. */
  modePairs: { real: string; written: string }[];
}

const NOTE_LOSS: Readonly<Record<string, CsvExportLoss>> = {
  offsetHz: 'shiftUnknown',
  toneCentiHz: 'toneUnknown',
  tsqlCentiHz: 'toneUnknown',
  dtcsCode: 'toneUnknown',
  dtcsPolarity: 'toneUnknown',
  toneMode: 'toneMode',
  dataMode: 'data',
  filter: 'filter',
  txBlock: 'splitDetails',
  mode: 'mode',
  name: 'name',
};

/** The shown rows as channels: the radio's records, or the list's own entries. */
export function csvChannels(
  shown: readonly MemoryRow[],
  entries: readonly MemoryEntryDto[] | null,
): { channels: MemoryCsvChannel[]; unreadable: number } {
  const stored = shown.filter((row) => row.status === 'stored');
  const unreadable = shown.length - stored.length;
  if (entries === null) {
    return {
      unreadable,
      channels: stored.map((row) => ({
        group: 0,
        channel: row.channel,
        empty: false,
        name: row.name,
        frequencyHz: row.frequencyHz ?? undefined,
        mode: row.mode,
      })),
    };
  }
  const keys = new Set(stored.map((row) => `${row.group}/${row.channel}`));
  return {
    unreadable,
    channels: entries.filter(
      (entry) => slotStatus(entry) === 'stored' && keys.has(`${entry.group}/${entry.channel}`),
    ),
  };
}

export function planCsvExport(channels: readonly MemoryCsvChannel[], unreadable: number): CsvExportPlan {
  const ordered = [...channels].sort((a, b) => a.group - b.group || a.channel - b.channel);
  // The file has one flat number per channel. Two groups may both hold a
  // channel 5, and the second would replace the first when the file is opened:
  // number the channels in order. A group has no column either; the radio's own
  // address goes into Comment whenever there is one to lose.
  const renumber = new Set(ordered.map((channel) => channel.channel)).size !== ordered.length;
  const grouped = ordered.some((channel) => channel.group !== 0);
  const written = renumber
    ? ordered.map((channel, index) => ({ ...channel, group: 0, channel: index + 1 }))
    : ordered.map((channel) => ({ ...channel, group: 0 }));
  const result = exportMemoryCsv(written, {
    commentFor: (_, index) => (grouped ? `Group ${ordered[index].group}, channel ${ordered[index].channel}` : null),
  });
  const counts = new Map<CsvExportLoss, number>();
  const add = (kind: CsvExportLoss, count = 1): void => {
    if (count > 0) counts.set(kind, (counts.get(kind) ?? 0) + count);
  };
  add('unreadable', unreadable);
  if (renumber) add('renumbered', ordered.length);
  const modePairs = new Map<string, string>();
  let count = 0;
  for (const row of result.rows) {
    if (!row.ok) {
      add('failed');
      continue;
    }
    count += 1;
    for (const note of row.notes) {
      if (note.field === 'mode' && note.to !== null) modePairs.set(note.from || '?', note.to);
    }
    for (const kind of new Set(row.notes.map((note) => NOTE_LOSS[note.field ?? '']))) {
      if (kind !== undefined) add(kind);
    }
  }
  return {
    csv: result.csv,
    count,
    losses: [...counts].map(([kind, n]) => ({ kind, count: n })),
    modePairs: [...modePairs].map(([real, written]) => ({ real, written })),
  };
}

/** `rigplane-IC-705.csv`: letters, digits and dashes only. */
export function csvFileName(place: string): string {
  return `rigplane-${place.replaceAll(/[^A-Za-z0-9]+/g, '-').replaceAll(/^-+|-+$/g, '') || 'memory'}.csv`;
}
