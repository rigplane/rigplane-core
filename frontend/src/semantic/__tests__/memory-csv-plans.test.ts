import { beforeEach, describe, expect, it, vi } from 'vitest';
import { importMemoryCsv } from '../../lib/memory-csv';
import type { MemoryEntryDto } from '../../lib/types/memory-list';
import { loadMemoryChannels, MEMORY_STORAGE_KEY, persistMemoryChannels, type MemoryEntry } from '../memory-channels';
import { csvChannels, csvFileName, planCsvExport } from '../memory-csv-export';
import {
  applyCsvImport,
  assignNumbers,
  csvModeQuestions,
  defaultChoice,
  occupiedNumbers,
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
/** The plan against the list as stored, the way the window makes it. */
const plan = (text: string) => planCsvImport(importMemoryCsv(text), loadMemoryChannels(), occupiedNumbers(), []);
/** Choose lines (default: what the window chooses) and import them. */
const run = (rows: ReturnType<typeof plan>, chosen = defaultChoice(rows, occupiedNumbers()), mode: string | null = null) =>
  applyCsvImport(rows, assignNumbers(rows, chosen, occupiedNumbers()), (row) => row.mode ?? mode);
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

  it('counts the channels with an unknown shift, tone or mode, each once', () => {
    const entries = [
      entry(0, 1, { duplex: 'plus', offsetHz: null, toneMode: 'tone', toneCentiHz: null }),
      entry(0, 2, { toneMode: 'dtcs', dtcsCode: null, dtcsPolarity: null }),
      entry(0, 3, { toneMode: 'dtcs', dtcsCode: 23, dtcsPolarity: 5 }),
      entry(0, 4, { mode: 'DATA-U' }),
      // An odd polarity byte on a channel that uses no DTCS loses nothing.
      entry(0, 5, { toneMode: 'off', dtcsCode: 23, dtcsPolarity: 5 }),
    ];
    const { channels, unreadable } = csvChannels(rowsOf(entries), entries);
    const result = planCsvExport(channels, unreadable);
    expect(result.modePairs).toEqual([{ real: 'DATA-U', written: 'USB' }]);
    expect(result.losses).toEqual([
      { kind: 'shiftUnknown', count: 1 },
      { kind: 'toneUnknown', count: 3 },
      { kind: 'mode', count: 1 },
    ]);
  });

  it('exports the local list and reads it back unchanged', () => {
    const list = fill(3);
    const { channels } = csvChannels([...list].map(([number, item]) => localRow(number, item)), null);
    expect(run(plan(planCsvExport(channels, 0).csv))).toMatchObject({ status: 'saved', count: 3, skipped: 0 });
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
    expect(run(bad).status).toBe('not-saved');
    expect(loadMemoryChannels().size).toBe(0);
  });

  it('names every column the list cannot keep, only when it carries a value', () => {
    expect(plan(`${FILE}1,A,145.5,-,0.6,Tone,88.5,FM,50W,\n2,B,145.6,,0,,,FM,,`).lostColumns)
      .toEqual(['Duplex', 'Offset', 'Tone', 'rToneFreq', 'Power']);
    expect(plan('Location,Frequency,Duplex,Offset,Mode\n1,145.5,split,146.5,FM').lostColumns)
      .toEqual(['Duplex', 'Offset']);
  });

  it('skips and counts a row whose number is in use; the stored channel stays', () => {
    const existing = fill(2);
    persistMemoryChannels(existing);
    const rows = plan(`${FILE}1,A,145.5,,,,,FM,,\n4,C,145.7,,,,,FM,,`);
    expect(rows.rows.map((row) => row.kind)).toEqual(['number-in-use', 'new']);
    expect(rows.inUseCount).toBe(1);
    expect(run(rows)).toMatchObject({ status: 'saved', count: 1, skipped: 1 });
    const saved = loadMemoryChannels();
    expect([...saved.keys()]).toEqual([1, 2, 4]);
    expect(saved.get(1)).toEqual(existing.get(1));
  });

  it('never writes over a damaged entry: its number counts as in use and it stays as stored', () => {
    const damaged = { freq: 'broken', note: 'keep me' };
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({ 1: damaged }));
    const rows = plan(`${FILE}1,A,145.5,,,,,FM,,\n2,B,145.6,,,,,FM,,`);
    expect(rows.rows.map((row) => row.kind)).toEqual(['number-in-use', 'new']);
    expect(run(rows)).toMatchObject({ status: 'saved', count: 1, skipped: 1 });
    expect(JSON.parse(localStorage.getItem(MEMORY_STORAGE_KEY)!)).toEqual({
      1: damaged, 2: { freq: 145_600_000, mode: 'FM', name: 'B' },
    });
  });

  it('gives a skipped row the user ticks a free number, past stored and damaged ones', () => {
    localStorage.setItem(MEMORY_STORAGE_KEY, JSON.stringify({ 1: { freq: 7e6, mode: 'LSB', name: 'L' }, 2: null }));
    const rows = plan(`${FILE}1,A,145.5,,,,,FM,,`);
    expect(run(rows, new Set([2]))).toMatchObject({ status: 'saved', count: 1, skipped: 0 });
    expect([...loadMemoryChannels().keys()]).toEqual([1, 3]);
  });

  it('writes nothing when a shown number was taken after the preview', () => {
    const rows = plan(`${FILE}1,A,145.5,,,,,FM,,\n2,B,145.6,,,,,FM,,`);
    const numbers = assignNumbers(rows, defaultChoice(rows, occupiedNumbers()), occupiedNumbers());
    const other = new Map([[2, { freq: 7_100_000, mode: 'LSB', name: 'Other tab' }]]);
    persistMemoryChannels(other);
    expect(applyCsvImport(rows, numbers, (row) => row.mode)).toEqual({ status: 'list-changed' });
    expect(loadMemoryChannels()).toEqual(other);
  });

  it('numbers a file without a number column freely instead of skipping its rows', () => {
    persistMemoryChannels(fill(1));
    const result = importMemoryCsv('Name,MHz,Mode\nA,145.5,FM', { mapping: { 0: 'name', 1: 'frequencyHz', 2: 'mode' } });
    const rows = planCsvImport(result, loadMemoryChannels(), occupiedNumbers(), []);
    expect(rows.rows[0].kind).toBe('new');
    expect(run(rows)).toMatchObject({ status: 'saved', count: 1 });
    expect(loadMemoryChannels().get(2)?.name).toBe('A');
  });

  it('marks a channel that is already there and does not offer it again', () => {
    persistMemoryChannels(new Map([[7, { freq: 145_500_000, mode: 'FM', name: 'A' }]]));
    const rows = plan(`${FILE}1,A,145.5,,,,,FM,,`);
    expect(rows.rows[0].kind).toBe('already-there');
    expect(defaultChoice(rows, occupiedNumbers()).size).toBe(0);
  });

  it('chooses as many rows as fit; a row without room gets no number', () => {
    persistMemoryChannels(fill(98));
    const rows = plan(`${FILE}0,A,145.5,,,,,FM,,\n0,B,145.6,,,,,FM,,`);
    expect(defaultChoice(rows, occupiedNumbers())).toEqual(new Set([2]));
    expect(assignNumbers(rows, new Set([2, 3]), occupiedNumbers())).toEqual(new Map([[2, 99]]));
  });

  it('needs a mode for a row without one', () => {
    const rows = plan('Location,Frequency\n1,145.5');
    expect(run(rows).status).toBe('not-saved');
    expect(run(rows, undefined, 'FM').status).toBe('saved');
    expect(loadMemoryChannels().get(1)).toEqual({ freq: 145_500_000, mode: 'FM', name: '145.500 000' });
  });

  it('uses the RigPlane mode on a radio that has it, and the Mode cell on one that does not', () => {
    const text = 'Location,Frequency,Mode,RigPlane mode\n1,145.5,USB,DATA-U';
    const withMode = planCsvImport(importMemoryCsv(text), loadMemoryChannels(), occupiedNumbers(), ['USB', 'DATA-U', 'FM']);
    expect(withMode.rows[0]?.mode).toBe('DATA-U');
    const noRadio = planCsvImport(importMemoryCsv(text), loadMemoryChannels(), occupiedNumbers(), []);
    expect(noRadio.rows[0]?.mode).toBe('DATA-U');
    const withoutMode = planCsvImport(importMemoryCsv(text), loadMemoryChannels(), occupiedNumbers(), ['USB', 'FM']);
    expect(withoutMode.rows[0]?.mode).toBe('USB');
  });

  it('asks nothing and imports on a radio without the real mode', () => {
    const text = 'Location,Frequency,Mode,RigPlane mode\n1,145.5,USB,DATA-U';
    const modes = ['USB', 'FM'];
    const rows = planCsvImport(importMemoryCsv(text), loadMemoryChannels(), occupiedNumbers(), modes);
    expect(csvModeQuestions(rows, modes)).toEqual([]);
    expect(run(rows)).toMatchObject({ status: 'saved', count: 1 });
    expect(loadMemoryChannels().get(1)?.mode).toBe('USB');
  });

  it('falls back to the Mode cell when the RigPlane mode cell is garbage', () => {
    const text = `Location,Frequency,Mode,RigPlane mode\n1,145.5,USB,${'x'.repeat(65)}`;
    const modes = ['USB', 'DATA-U', 'FM'];
    const rows = planCsvImport(importMemoryCsv(text), loadMemoryChannels(), occupiedNumbers(), modes);
    expect(rows.rows[0]?.mode).toBe('USB');
    expect(csvModeQuestions(rows, modes)).toEqual([]);
  });

  it('says so when the browser does not keep the list', () => {
    const rows = plan(`${FILE}1,A,145.5,,,,,FM,,`);
    const full = vi.spyOn(localStorage, 'setItem').mockImplementation(() => { throw new Error('quota'); });
    try {
      expect(run(rows)).toEqual({ status: 'not-saved' });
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
