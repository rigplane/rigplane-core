import { expect, it } from 'vitest';
import type { MemoryEntryDto } from '../../lib/types/memory-list';
import { csvChannels, planCsvExport } from '../memory-csv-export';
import { localRow, rowFromEntry, type MemoryRow } from '../memory-window-model';

/** Throwaway: prints one export of a simulated, invented radio book. */
it('prints the export sample', () => {
  const E = (channel: number, name: string, mhz: number, mode: string, extra: Partial<MemoryEntryDto> = {}): MemoryEntryDto => ({
    group: 0, channel, empty: false, status: 'stored', name, frequencyHz: Math.round(mhz * 1e6), mode, dataMode: false,
    duplex: 'simplex', offsetHz: 0, toneMode: 'off', toneCentiHz: 8_850, tsqlCentiHz: 8_850, dtcsCode: 23, filter: 1,
    dtcsPolarity: 0, split: false, txBlock: null, ...extra,
  });
  const book = [
    E(1, 'Pine Ridge', 145.25, 'FM', { toneMode: 'tone', toneCentiHz: 10_000, duplex: 'minus', offsetHz: 600_000 }),
    E(2, 'High Meadow', 443.3, 'FM', { toneMode: 'tsql', tsqlCentiHz: 12_300, duplex: 'plus', offsetHz: 5_000_000 }),
    E(3, 'Coast Watch', 145.49, 'FM', { toneMode: 'dtcs', dtcsCode: 23, duplex: 'minus', offsetHz: 600_000 }),
    E(4, 'Harbor DTCS RN', 446.1, 'FM', { toneMode: 'dtcs', dtcsCode: 754, dtcsPolarity: 0x10 }),
    E(5, 'Split Test', 145.8, 'FM', {
      split: true,
      txBlock: {
        frequencyHz: 437_800_000, mode: 'FM', filter: 1, dataMode: false, duplex: 'simplex', offsetHz: 0,
        toneMode: 'tone', toneCentiHz: 6_700, tsqlCentiHz: 8_850, dtcsCode: 23, dtcsPolarity: 0,
      },
    }),
    E(6, 'Репитер Север', 145.6, 'FM', { toneMode: 'tone', toneCentiHz: 8_850, duplex: 'minus', offsetHz: 600_000 }),
    E(7, 'Narrow FM', 446.00625, 'FM-N'),
    E(8, 'Narrow AM', 118.1, 'AM-N'),
    E(9, '40m Evening', 7.1, 'LSB'),
    E(10, '20m Maritime', 14.3, 'USB'),
    E(11, 'CW 40', 7.03, 'CW'),
    E(12, 'CW reverse', 7.035, 'CW-R'),
    E(13, 'RTTY 20', 14.085, 'RTTY'),
    E(14, 'RTTY reverse', 14.09, 'RTTY-R'),
    E(15, 'WWV 10', 10, 'AM'),
    E(16, 'Broadcast', 101.1, 'WFM'),
    E(17, 'D-STAR Call', 145.67, 'DV'),
    E(18, 'Fusion', 144.55, 'C4FM-DN'),
    E(19, '=2+2, "quoted"', 146.52, 'FM'),
  ];
  const print = (name: string, shown: MemoryRow[], entries: MemoryEntryDto[] | null): void => {
    const { channels, unreadable } = csvChannels(shown, entries);
    const plan = planCsvExport(channels, unreadable);
    expect(plan.count).toBe(shown.length);
    const bytes = new TextEncoder().encode(plan.csv);
    console.log(`CSVSAMPLE:${name}:${btoa(String.fromCharCode(...bytes))}:END`);
    console.log(`CSVLOSSES:${name}:${JSON.stringify(plan.losses)}`);
  };
  const rowsOf = (entries: MemoryEntryDto[]): MemoryRow[] =>
    entries.map((entry) => rowFromEntry(entry, true)).filter((row): row is MemoryRow => row !== null);
  print('radio', rowsOf(book), book);
  print('list', [
    localRow(1, { freq: 145_500_000, mode: 'FM', name: 'Alpha' }),
    localRow(2, { freq: 7_100_000, mode: 'LSB', name: 'Вечер 40' }),
    localRow(5, { freq: 446_006_250, mode: 'FM-N', name: 'Narrow' }),
  ], null);
  const ftx1: MemoryEntryDto[] = [
    { group: 0, channel: 1, empty: false, status: 'stored', name: 'Repeater', frequencyHz: 145_600_000, mode: 'FM', duplex: 'minus', offsetHz: null, toneMode: 'tone', toneCentiHz: null },
    { group: 0, channel: 2, empty: false, status: 'stored', name: 'Simplex', frequencyHz: 145_500_000, mode: 'FM', duplex: 'simplex', offsetHz: null, toneMode: 'off', toneCentiHz: null },
  ];
  print('no-shift', rowsOf(ftx1), ftx1);
});
