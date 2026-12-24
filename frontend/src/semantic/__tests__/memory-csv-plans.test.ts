import { beforeEach, describe, expect, it, vi } from 'vitest';
import { importMemoryCsv } from '../../lib/memory-csv';
import type { MemoryEntryDto } from '../../lib/types/memory-list';
import { loadMemoryChannels, persistMemoryChannels, type MemoryEntry } from '../memory-channels';
import { csvChannels, csvFileName, planCsvExport } from '../memory-csv-export';
import {
  applyCsvImport,
  assignNumbers,
  defaultChoice,
  planCsvImport,
  recallMatch,
  rememberMatch,
} from '../memory-csv-import';
import { localRow, rowFromEntry, type MemoryRow } from '../memory-window-model';

/** Invented channels; the radio records are simulated. */
const entry = (group: number, channel: number, extra: Partial<MemoryEntryDto> = {}): MemoryEntryDto => ({
  group, channel, empty: false, status: 'stored', name: `N${group}-${channel}`,
  frequencyHz: 145_500_000, mode: 'FM', ...extra,
});
const rowsOf = (entries: MemoryEntryDto[]): MemoryRow[] =>
  entries.map((item) => rowFromEntry(item, true)).filter((row): row is MemoryRow => row !== null);
const plan = (text: string, existing: Map<number, MemoryEntry> = new Map()) =>
  planCsvImport(importMemoryCsv(text), existing);
const fill = (count: number): Map<number, MemoryEntry> =>
  new Map(Array.from({ length: count }, (_, i) => [i + 1, { freq: 7_000_000 + i, mode: 'LSB', name: `L${i}` }]));

beforeEach(() => localStorage.clear());

describe('CSV export plan', () => {
  it('keeps two groups holding the same number apart and records the radio address', () => {
    const entries = [entry(1, 5), entry(0, 5)];
    const { channels, unreadable } = csvChannels(rowsOf(entries), entries);
    const result = planCsvExport(channels, unreadable);
    const lines = result.csv.split('\n').slice(1).map((line) => line.split('"')[0].split(',').slice(0, 2));
    expect(lines).toEqual([['1', 'N0-5'], ['2', 'N1-5']]);
    expect(result.csv).toContain('"Group 0, channel 5"');
    expect(result.csv).toContain('"Group 1, channel 5"');
    expect(result.losses).toEqual([{ kind: 'renumbered', count: 2 }]);
  });

  it('exports only the shown rows, names what is lost and counts unreadable slots', () => {
    const entries = [
      entry(0, 1, { filter: 2, dataMode: true }),
      entry(0, 2, { duplex: 'plus', offsetHz: null }),
      entry(0, 3, { status: 'unreadable' }),
      entry(0, 4),
    ];
    const shown = rowsOf(entries).filter((row) => row.channel !== 4);
    const { channels, unreadable } = csvChannels(shown, entries);
    const result = planCsvExport(channels, unreadable);
    expect(result.count).toBe(2);
    expect(result.losses).toEqual([
      { kind: 'unreadable', count: 1 },
      { kind: 'data', count: 1 },
      { kind: 'filter', count: 1 },
      { kind: 'shiftUnknown', count: 1 },
    ]);
  });

  it('exports the local list and reads it back unchanged', () => {
    const list = fill(3);
    const { channels } = csvChannels([...list].map(([number, item]) => localRow(number, item)), null);
    const back = planCsvImport(importMemoryCsv(planCsvExport(channels, 0).csv), new Map());
    expect(applyCsvImport(back, defaultChoice(back, new Map()), null)).toMatchObject({ status: 'saved', count: 3 });
    expect(loadMemoryChannels()).toEqual(list);
  });

  it('makes a safe file name', () => {
    expect(csvFileName('IC-705')).toBe('rigplane-IC-705.csv');
    expect(csvFileName('../x/"')).toBe('rigplane-x.csv');
  });
});

describe('CSV import plan', () => {
  const FILE = 'Location,Name,Frequency,Duplex,Offset,Tone,rToneFreq,Mode,Power,Skip\n';

  it('writes nothing while one row fails', () => {
    const bad = plan(`${FILE}1,Good,145.5,,,,,FM,,\n2,Bad,abc,,,,,FM,,`);
    expect(bad.errorCount).toBe(1);
    expect(applyCsvImport(bad, new Set([2]), null).status).toBe('not-saved');
    expect(loadMemoryChannels().size).toBe(0);
  });

  it('names every column the list cannot keep, only when it carries a value', () => {
    expect(plan(`${FILE}1,A,145.5,-,0.6,Tone,88.5,FM,50W,\n2,B,145.6,,0,,,FM,,`).lostColumns)
      .toEqual(['Duplex', 'Offset', 'Tone', 'rToneFreq', 'Power']);
    expect(plan('Location,Frequency,Duplex,Offset,Mode\n1,145.5,split,146.5,FM').lostColumns)
      .toEqual(['Duplex', 'Offset']);
  });

  it('never replaces an entry: a taken number moves to a free one', () => {
    const existing = fill(2);
    persistMemoryChannels(existing);
    const rows = plan(`${FILE}1,A,145.5,,,,,FM,,\n0,B,145.6,,,,,FM,,\n4,C,145.7,,,,,FM,,`, existing);
    const chosen = defaultChoice(rows, existing);
    expect([...assignNumbers(rows, chosen, existing).values()].sort()).toEqual([3, 4, 5]);
    expect(assignNumbers(rows, chosen, existing).get(4)).toBe(4);
    expect(applyCsvImport(rows, chosen, null)).toMatchObject({ status: 'saved', count: 3 });
    const saved = loadMemoryChannels();
    expect(saved.get(1)).toEqual(existing.get(1));
    expect(saved.get(4)?.name).toBe('C');
  });

  it('marks a channel that is already there and does not offer it again', () => {
    const existing = new Map([[7, { freq: 145_500_000, mode: 'FM', name: 'A' }]]);
    const rows = plan(`${FILE}1,A,145.5,,,,,FM,,`, existing);
    expect(rows.rows[0].kind).toBe('already-there');
    expect(defaultChoice(rows, existing).size).toBe(0);
  });

  it('chooses as many rows as fit and refuses a choice that does not', () => {
    const existing = fill(98);
    persistMemoryChannels(existing);
    const rows = plan(`${FILE}1,A,145.5,,,,,FM,,\n2,B,145.6,,,,,FM,,`, existing);
    expect(defaultChoice(rows, existing)).toEqual(new Set([2]));
    expect(applyCsvImport(rows, new Set([2, 3]), null)).toEqual({ status: 'no-room' });
    expect(loadMemoryChannels().size).toBe(98);
  });

  it('needs a mode for a row without one', () => {
    const rows = plan('Location,Frequency\n1,145.5');
    expect(applyCsvImport(rows, new Set([2]), null).status).toBe('not-saved');
    expect(applyCsvImport(rows, new Set([2]), 'FM').status).toBe('saved');
    expect(loadMemoryChannels().get(1)).toEqual({ freq: 145_500_000, mode: 'FM', name: '145.500 000' });
  });

  it('says so when the browser does not keep the list', () => {
    const rows = plan(`${FILE}1,A,145.5,,,,,FM,,`);
    const full = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('quota'); });
    try {
      expect(applyCsvImport(rows, new Set([2]), null)).toEqual({ status: 'not-saved' });
    } finally {
      full.mockRestore();
    }
  });

  it('remembers a match per header row and ignores a damaged record', () => {
    const match = { targets: ['name', 'frequencyHz'] as ('name' | 'frequencyHz')[], hasHeader: true };
    rememberMatch(['Station', 'QRG'], match);
    expect(recallMatch(['Station', 'QRG'])).toEqual(match);
    expect(recallMatch(['Station', 'Freq'])).toBeNull();
    localStorage.setItem('rigplane:memory-csv-layouts', JSON.stringify([['["Station","QRG"]', { targets: ['x'] }]]));
    expect(recallMatch(['Station', 'QRG'])).toBeNull();
  });
});
