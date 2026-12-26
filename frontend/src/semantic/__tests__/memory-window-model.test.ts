import { describe, expect, it } from 'vitest';
import type { MemoryEntryDto } from '../../lib/types/memory-list';
import {
  columnsFor,
  formatFrequencyText,
  formatShiftKhz,
  groupCounts,
  localRow,
  observedLocalKey,
  observedRadioKey,
  rowFromEntry,
  rowInScope,
  rowMatches,
  sortRows,
  type MemoryRow,
} from '../memory-window-model';

const stored: MemoryEntryDto = {
  group: 0, channel: 3, empty: false, status: 'stored', name: 'West Relay',
  frequencyHz: 444_825_000, mode: 'FM', duplex: 'plus', offsetHz: 5_000_000,
  toneMode: 'tone', toneCentiHz: 8_850,
};

describe('formatFrequencyText / formatShiftKhz', () => {
  it('formats the window frequency with the picture separator', () => {
    expect(formatFrequencyText(444_825_000)).toBe('444.825 000');
    expect(formatFrequencyText(14_074_000)).toBe('14.074 000');
  });

  it('formats the shift in kHz with the picture minus', () => {
    expect(formatShiftKhz(stored)).toBe('+5000');
    expect(formatShiftKhz({ ...stored, duplex: 'minus', offsetHz: 600_000 })).toBe('−600');
    expect(formatShiftKhz({ ...stored, duplex: 'simplex' })).toBe('');
    // FTX-1: the offset is a band menu value — the sign alone, never a zero.
    expect(formatShiftKhz({ ...stored, offsetHz: null })).toBe('+');
  });
});

describe('rowFromEntry', () => {
  it('lists a stored slot as a tunable row when the profile recalls', () => {
    const row = rowFromEntry(stored, true);
    expect(row).toMatchObject({
      key: 'radio/0/3', status: 'stored', name: 'West Relay',
      frequencyText: '444.825 000', mode: 'FM', tone: 'T 88.5', shift: '+5000',
      tunable: true,
    });
    expect(rowFromEntry(stored, false)?.tunable).toBe(false);
  });

  it('drops empty slots and keeps unreadable ones as untunable rows', () => {
    expect(rowFromEntry({ group: 0, channel: 4, empty: true, status: 'empty' }, true)).toBeNull();
    const unreadable = rowFromEntry({ group: 0, channel: 5, empty: false, status: 'unreadable' }, true);
    expect(unreadable).toMatchObject({ status: 'unreadable', tunable: false, name: '', frequencyText: '' });
  });

  it('treats an unknown status as unreadable and derives a missing one from empty', () => {
    const unknown = rowFromEntry(
      { group: 0, channel: 6, empty: false, status: 'scrambled' as never, name: 'X' }, true,
    );
    expect(unknown?.status).toBe('unreadable');
    const legacy = rowFromEntry({ group: 0, channel: 7, empty: false, name: 'Old' }, true);
    expect(legacy?.status).toBe('stored');
  });

  it('prints a data mode inside the mode cell', () => {
    expect(rowFromEntry({ ...stored, dataMode: true }, true)?.mode).toBe('FM DATA');
  });
});

describe('localRow', () => {
  it('maps the browser catalogue channel, always tunable, without group columns', () => {
    const row = localRow(12, { freq: 146_520_000, mode: 'FM', name: 'River Club' });
    expect(row).toMatchObject({
      key: 'local/12', channel: 12, name: 'River Club',
      frequencyText: '146.520 000', mode: 'FM', tunable: true,
    });
  });
});

describe('columnsFor', () => {
  const entries = [stored];

  it('shows the columns the radio carries and skips names the window does not know', () => {
    expect(columnsFor(['name', 'frequency', 'mode', 'tone', 'dtcs', 'futureField'], entries, true))
      .toEqual(['number', 'name', 'frequency', 'mode', 'tone', 'group']);
    expect(columnsFor(['name', 'frequency', 'mode'], entries, true))
      .toEqual(['number', 'name', 'frequency', 'mode', 'group']);
    // dataMode, filter and split carry no column of their own.
    expect(columnsFor(['frequency', 'mode', 'dataMode', 'split'], entries, false))
      .toEqual(['number', 'frequency', 'mode']);
  });

  it('derives the columns from the rows that carry values on an older server', () => {
    expect(columnsFor(undefined, entries, true))
      .toEqual(['number', 'name', 'frequency', 'mode', 'tone', 'shift', 'group']);
    expect(columnsFor(undefined, [{ group: 0, channel: 1, empty: false, frequencyHz: 7_000_000, mode: 'CW' }], false))
      .toEqual(['number', 'frequency', 'mode']);
    // An unreadable slot alone carries no values.
    expect(columnsFor(undefined, [{ group: 0, channel: 1, empty: false, status: 'unreadable' }], false))
      .toEqual(['number']);
  });
});

describe('groupCounts', () => {
  it('counts stored rows only — an unreadable slot is never counted', () => {
    const rows = [
      rowFromEntry(stored, true)!,
      rowFromEntry({ ...stored, group: 0, channel: 4 }, true)!,
      rowFromEntry({ group: 1, channel: 0, empty: false, status: 'unreadable' }, true)!,
    ];
    expect([...groupCounts(rows).entries()]).toEqual([[0, 2]]);
  });
});

describe('rowMatches', () => {
  const row = rowFromEntry(stored, true)!;

  it('matches by name and by frequency, spaced, compact or with a comma', () => {
    expect(rowMatches(row, 'west')).toBe(true);
    expect(rowMatches(row, 'RELAY')).toBe(true);
    expect(rowMatches(row, '444.825 000')).toBe(true);
    expect(rowMatches(row, '444.825000')).toBe(true);
    expect(rowMatches(row, '444,825')).toBe(true);
    expect(rowMatches(row, 'west 444')).toBe(true);
    expect(rowMatches(row, '')).toBe(true);
    expect(rowMatches(row, 'bayview')).toBe(false);
    // Bare digits find the frequency without any separator (MOR-6204).
    expect(rowMatches(row, '444825')).toBe(true);
    const summit = rowFromEntry({ ...stored, group: 1, frequencyHz: 145_350_000 }, true)!;
    expect(rowMatches(summit, '145350')).toBe(true);
  });
});

describe('rowInScope', () => {
  const row = rowFromEntry(stored, true)!; // group 0

  it('applies the group filter only while the query is empty (MOR-6204)', () => {
    expect(rowInScope(row, 'all', '')).toBe(true);
    expect(rowInScope(row, 1, '')).toBe(false);
    expect(rowInScope(row, 1, '   ')).toBe(false);
    // A search covers every group of the current place.
    expect(rowInScope(row, 1, 'west')).toBe(true);
    expect(rowInScope(row, 0, 'west')).toBe(true);
  });
});

describe('sortRows', () => {
  const base = rowFromEntry(stored, true)!;
  const rows: MemoryRow[] = [
    { ...base, key: 'a', group: 1, channel: 0, name: 'Zulu', frequencyHz: 145_000_000 },
    { ...base, key: 'b', group: 0, channel: 2, name: 'alpha', frequencyHz: 444_000_000 },
    { ...base, key: 'c', group: 0, channel: 1, name: 'Mike', frequencyHz: null, frequencyText: '' },
  ];

  it('sorts by column and direction, ties and nulls by slot address', () => {
    expect(sortRows(rows, 'name', 1).map((row) => row.key)).toEqual(['b', 'c', 'a']);
    expect(sortRows(rows, 'name', -1).map((row) => row.key)).toEqual(['a', 'c', 'b']);
    expect(sortRows(rows, 'frequency', 1).map((row) => row.key)).toEqual(['a', 'b', 'c']);
    expect(sortRows(rows, 'number', 1).map((row) => row.key)).toEqual(['c', 'b', 'a']);
  });
});

describe('observed keys', () => {
  const rows = [
    rowFromEntry(stored, true)!,
    rowFromEntry({ group: 0, channel: 4, empty: false, status: 'unreadable' }, true)!,
    rowFromEntry({ ...stored, group: 1, channel: 3 }, true)!,
  ];

  it('marks only the observed channel, matching the group when it is known', () => {
    // Group unknown (no profile reports it) and two groups hold channel 3:
    // the mark would be a guess — no mark (MOR-6204).
    expect(observedRadioKey({ group: null, channel: 3 }, rows)).toBeNull();
    expect(observedRadioKey({ group: 1, channel: 3 }, rows)).toBe('radio/1/3');
    expect(observedRadioKey({ group: null, channel: 4 }, rows)).toBeNull(); // unreadable
    expect(observedRadioKey({ group: null, channel: 9 }, rows)).toBeNull();
    expect(observedRadioKey(null, rows)).toBeNull();
    // A group-less report still marks the row the number names unambiguously.
    const unique = [...rows, rowFromEntry({ ...stored, channel: 7 }, true)!];
    expect(observedRadioKey({ group: null, channel: 7 }, unique)).toBe('radio/0/7');
  });

  it('a group-addressed radio with no group in the report gets no mark at all (MOR-6204)', () => {
    // Even the one match a partial read shows can be another group's
    // channel: the mark stays off until the radio names the group.
    const unique = [...rows, rowFromEntry({ ...stored, channel: 7 }, true)!];
    expect(observedRadioKey({ group: null, channel: 7 }, unique, true)).toBeNull();
    expect(observedRadioKey({ group: null, channel: 3 }, rows, true)).toBeNull();
    // A known group still marks, and a channel-addressed radio keeps the
    // unambiguous match (its channel numbers are unique by construction).
    expect(observedRadioKey({ group: 1, channel: 3 }, rows, true)).toBe('radio/1/3');
    expect(observedRadioKey({ group: null, channel: 7 }, unique, false)).toBe('radio/0/7');
  });

  it('marks a local row only when the observed VFO matches frequency and mode', () => {
    const local = [localRow(1, { freq: 146_520_000, mode: 'FM', name: 'A' })];
    expect(observedLocalKey({ frequencyHz: 146_520_000, mode: 'FM' }, local)).toBe('local/1');
    expect(observedLocalKey({ frequencyHz: 146_520_000, mode: 'USB' }, local)).toBeNull();
    expect(observedLocalKey(null, local)).toBeNull();
  });
});
