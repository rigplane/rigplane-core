import { describe, expect, it } from 'vitest';
import type { MemoryEntryDto } from '../../lib/types/memory-list';
import { draftFromEntry, editFromDraft, parseMhz, type MemoryDraft } from '../memory-edit-model';

const ENTRY: MemoryEntryDto = {
  group: 1, channel: 7, empty: false, status: 'stored', name: 'Pine Ridge', frequencyHz: 145_250_000,
  mode: 'FM', dataMode: false, filter: 1, duplex: 'minus', offsetHz: 600_000, toneMode: 'tone',
  toneCentiHz: 10_000, tsqlCentiHz: 8850, dtcsCode: 23, dtcsPolarity: 2, split: false,
};

const edit = (changes: Partial<MemoryDraft>, entry = ENTRY) =>
  editFromDraft(entry, { ...draftFromEntry(entry), ...changes });

describe('the edit draft', () => {
  it('an untouched draft changes nothing', () => {
    expect(edit({})).toEqual({ ok: true, edit: {} });
  });

  it('sends only the changed fields', () => {
    expect(edit({ name: 'New ', frequency: '145,5' })).toEqual({
      ok: true, edit: { name: 'New', frequencyHz: 145_500_000 },
    });
    expect(edit({ duplex: 'plus', offsetKhz: '5000' })).toEqual({
      ok: true, edit: { duplex: 'plus', offsetHz: 5_000_000 },
    });
    expect(edit({ dataMode: true, filter: '3' })).toEqual({ ok: true, edit: { dataMode: true, filter: 3 } });
  });

  it('the same frequency typed another way is no change', () => {
    expect(edit({ frequency: '145.25' })).toEqual({ ok: true, edit: {} });
  });

  it('the tone box belongs to the chosen tone mode', () => {
    expect(edit({ toneHz: '123.0' })).toEqual({ ok: true, edit: { toneCentiHz: 12_300 } });
    expect(edit({ toneMode: 'tsql', toneHz: '100.0' })).toEqual({
      ok: true, edit: { toneMode: 'tsql', tsqlCentiHz: 10_000 },
    });
    // Back to a value the record already holds for that mode: only the mode.
    expect(edit({ toneMode: 'tsql', toneHz: '88.5' })).toEqual({ ok: true, edit: { toneMode: 'tsql' } });
    expect(edit({ toneMode: 'off', toneHz: 'x' })).toEqual({ ok: true, edit: { toneMode: 'off' } });
  });

  it.each([
    [{ frequency: '14O.5' }, 'frequency'],
    [{ frequency: '' }, 'frequency'],
    [{ offsetKhz: 'six' }, 'offsetKhz'],
    [{ toneHz: '' }, 'toneHz'],
    [{ toneMode: 'dtcs', dtcs: '089' }, 'dtcs'],
    [{ toneMode: 'dtcs', dtcs: '000' }, 'dtcs'],
  ] as const)('%o names the field it cannot read', (changes, field) => {
    expect(edit(changes)).toEqual({ ok: false, field });
  });

  it('a DCS code keeps its octal digits', () => {
    expect(edit({ toneMode: 'dtcs', dtcs: '754' })).toEqual({
      ok: true, edit: { toneMode: 'dtcs', dtcsCode: 754 },
    });
  });

  it('reads MHz with the window separators', () => {
    expect(parseMhz('145.250 000')).toBe(145_250_000);
    expect(parseMhz('7,0741')).toBe(7_074_100);
    expect(parseMhz('0')).toBeNull();
  });
});
