import { describe, expect, it } from 'vitest';
import { exportMemoryCsv } from '../export';
import { importMemoryCsv } from '../import';
import { suggestMemoryCsvMapping } from '../mapping';
import { parseCsvRows } from '../table';
import { MAX_MEMORY_CSV_BYTES, MAX_MEMORY_CSV_ROWS, type MemoryCsvChannel } from '../types';

/**
 * Fixtures are invented (MOR-3647): generic test channels, no real-world
 * lists copied from anywhere.
 */
const simplex = (): MemoryCsvChannel => ({
  group: 0,
  channel: 1,
  empty: false,
  name: 'Testville Call',
  frequencyHz: 145_500_000,
  mode: 'FM',
  duplex: null,
  offsetHz: null,
  toneMode: null,
  toneCentiHz: null,
  tsqlCentiHz: null,
  dtcsCode: null,
  dtcsPolarity: null,
});

const repeater = (): MemoryCsvChannel => ({
  group: 0,
  channel: 2,
  empty: false,
  name: 'Testville RPT',
  frequencyHz: 145_600_000,
  mode: 'FM',
  duplex: 'minus',
  offsetHz: 600_000,
  toneMode: 'tone',
  toneCentiHz: 8_850,
  tsqlCentiHz: null,
  dtcsCode: null,
  dtcsPolarity: null,
});

const dtcsSimplex = (): MemoryCsvChannel => ({
  group: 0,
  channel: 3,
  empty: false,
  name: 'North Ridge',
  frequencyHz: 433_200_000,
  mode: 'FM',
  duplex: null,
  offsetHz: null,
  toneMode: 'dtcs',
  toneCentiHz: null,
  tsqlCentiHz: null,
  dtcsCode: 23,
  dtcsPolarity: 0,
});

/** The file's cells by column name, for a 1-based data row. */
function written(csv: string, row = 1): Record<string, string> {
  const parsed = parseCsvRows(csv, ',');
  if (!parsed.ok) throw new Error('bad quotes');
  const [header, ...rows] = parsed.rows.map((item) => item.cells);
  expect(rows[row - 1]).toHaveLength(header.length);
  return Object.fromEntries(header.map((column, at) => [column, rows[row - 1][at]]));
}

/** All 21 columns of the layout, as CHIRP itself writes them. */
const HEADER =
  'Location,Name,Frequency,Duplex,Offset,Tone,rToneFreq,cToneFreq,DtcsCode,' +
  'DtcsPolarity,RxDtcsCode,CrossMode,Mode,TStep,Skip,Power,Comment,URCALL,RPT1CALL,RPT2CALL,DVCODE';

describe('exportMemoryCsv', () => {
  it('leaves out the four columns CHIRP refuses when they are blank', () => {
    const [header, line] = exportMemoryCsv([{ ...dtcsSimplex(), toneCentiHz: 8_850, tsqlCentiHz: 8_850 }]).csv.split('\n');
    expect(header).toBe(
      'Location,Name,Frequency,Duplex,Offset,Tone,rToneFreq,cToneFreq,DtcsCode,DtcsPolarity,'
      + 'Mode,Skip,Comment,URCALL,RPT1CALL,RPT2CALL,DVCODE',
    );
    expect(line).toBe('3,North Ridge,433.200000,,0.000000,DTCS,88.5,88.5,023,NN,FM,,,,,,');
  });

  it('leaves out a tone or DTCS column no channel has a value for, as in the RigPlane list', () => {
    const header = exportMemoryCsv([simplex()]).csv.split('\n')[0];
    expect(header).toBe('Location,Name,Frequency,Duplex,Offset,Tone,Mode,Skip,Comment,URCALL,RPT1CALL,RPT2CALL,DVCODE');
    const both = exportMemoryCsv([simplex(), repeater()]).csv;
    expect(both.split('\n')[0]).toContain(',rToneFreq,Mode,');
    expect(written(both, 2).rToneFreq).toBe('88.5');
  });

  // CHIRP refuses a row with a blank cell in a tone or DTCS column that is
  // present, and does not show the value where Tone is blank.
  it('writes no blank value cell in a mixed list of simplex, tone, DTCS and unknown', () => {
    const { csv, rows } = exportMemoryCsv([
      simplex(),
      { ...repeater(), toneCentiHz: 10_000, tsqlCentiHz: 12_300 },
      { ...dtcsSimplex(), dtcsCode: 754, dtcsPolarity: 0x10 },
      { ...repeater(), channel: 4, name: 'Unknown', offsetHz: null, toneCentiHz: null },
    ]);
    expect(csv.split('\n')).toEqual([
      'Location,Name,Frequency,Duplex,Offset,Tone,rToneFreq,cToneFreq,DtcsCode,DtcsPolarity,'
      + 'Mode,Skip,Comment,URCALL,RPT1CALL,RPT2CALL,DVCODE',
      '1,Testville Call,145.500000,,0.000000,,88.5,88.5,023,NN,FM,,,,,,',
      '2,Testville RPT,145.600000,-,0.600000,Tone,100.0,123.0,023,NN,FM,,,,,,',
      '3,North Ridge,433.200000,,0.000000,DTCS,88.5,88.5,754,RN,FM,,,,,,',
      '4,Unknown,145.600000,,0.000000,,88.5,88.5,023,NN,FM,,'
      + '"shift -, tone on; values not reported by the radio",,,,',
    ]);
    expect(rows.map((row) => row.notes.map((note) => note.code))).toEqual([[], [], [], ['value-unknown', 'value-unknown']]);
  });

  it('writes one exact row under its header', () => {
    const result = exportMemoryCsv([repeater()]);
    expect(result.fileNotes).toEqual([]);
    expect(result.rows).toHaveLength(1);
    expect(result.rows[0]).toMatchObject({ row: 0, ok: true, error: null });
    expect(result.rows[0]?.notes).toEqual([]);
    const [header, line] = result.csv.split('\n');
    expect(header).toBe('Location,Name,Frequency,Duplex,Offset,Tone,rToneFreq,Mode,Skip,Comment,URCALL,RPT1CALL,RPT2CALL,DVCODE');
    expect(line).toBe('2,Testville RPT,145.600000,-,0.600000,Tone,88.5,FM,,,,,,');
  });

  it('writes a simplex channel with blank duplex, zero offset and blank polarity', () => {
    const result = exportMemoryCsv([simplex()]);
    const line = result.csv.split('\n')[1];
    expect(line).toBe('1,Testville Call,145.500000,,0.000000,,FM,,,,,,');
  });

  it('skips empty entries with a machine-readable note instead of dropping them silently', () => {
    const result = exportMemoryCsv([{ group: 0, channel: 9, empty: true }]);
    expect(result.csv.split('\n')).toHaveLength(1);
    expect(result.rows[0]).toMatchObject({ row: 0, ok: true, error: null });
    expect(result.rows[0]?.notes).toEqual([
      { row: 0, column: null, field: 'empty', code: 'skipped-empty', from: 'true', to: null },
    ]);
  });

  it('reports a non-zero group that has no CSV column', () => {
    const result = exportMemoryCsv([{ ...simplex(), group: 5 }]);
    expect(result.rows[0]?.notes).toEqual([
      { row: 0, column: null, field: 'group', code: 'value-dropped', from: '5', to: null },
    ]);
  });

  it('makes a formula-looking name inert and keeps duplex +/- intact', () => {
    const result = exportMemoryCsv([
      { ...repeater(), name: '=2+2', duplex: 'plus' },
      { ...simplex(), name: '+5 net' },
    ]);
    const [, first, second] = result.csv.split('\n');
    expect(first).toContain(`,'=2+2,`);
    expect(first).toContain(',+,');
    expect(second).toContain(`,'+5 net,`);
    expect(result.rows[0]?.notes).toEqual([
      { row: 0, column: 'Name', field: 'name', code: 'value-changed', from: '=2+2', to: "'=2+2" },
    ]);
  });

  it('writes split duplex as an absolute TX frequency in Offset', () => {
    const result = exportMemoryCsv([
      { ...simplex(), duplex: null, split: true, offsetHz: -600_000 },
    ]);
    const line = result.csv.split('\n')[1];
    expect(line?.split(',')[3]).toBe('split');
    expect(line?.split(',')[4]).toBe('144.900000');
  });

  it('takes the split transmit frequency from the second block of the radio record', () => {
    const txBlock = {
      frequencyHz: 147_000_000, mode: 'FM', filter: 1, dataMode: false, duplex: null, offsetHz: 0,
      toneMode: null, toneCentiHz: 8_850, tsqlCentiHz: 8_850, dtcsCode: 23, dtcsPolarity: 0,
    };
    const split = exportMemoryCsv([{ ...simplex(), split: true, offsetHz: 600_000, txBlock }]);
    expect(split.csv.split('\n')[1]?.split(',').slice(3, 5)).toEqual(['split', '147.000000']);
    expect(split.rows[0]?.notes.map((note) => note.field)).toEqual(['txBlock']);
    // Icom records always carry the block; without split it means nothing.
    expect(exportMemoryCsv([{ ...simplex(), txBlock }]).rows[0]?.notes).toEqual([]);
  });

  it.each([
    ['CW-U', 'CW'], ['CW-L', 'CWR'], ['RTTY-L', 'RTTY'], ['RTTY-U', 'RTTYR'],
    ['DATA-U', 'USB'], ['DATA-L', 'LSB'], ['DATA-FM', 'FM'], ['DATA-FM-N', 'NFM'],
    ['PSK', 'USB'], ['PSK-R', 'LSB'], ['DIG', 'USB'], ['DIGI', 'USB'], ['C4FM', 'DN'], ['C4FM-VW', 'DN'],
    ['SOMETHING', 'FM'], ['=HYPERLINK("http://x")', 'FM'], ['+1', 'FM'], ['@SUM(A1)', 'FM'],
  ])('writes mode %s, which CHIRP does not know, as %s and names it in Comment', (mode, csvMode) => {
    const result = exportMemoryCsv([{ ...simplex(), mode }]);
    expect(written(result.csv)).toMatchObject({ Mode: csvMode, Comment: `mode ${mode}` });
    const modeNote = { row: 0, column: 'Mode', field: 'mode', code: 'value-changed', from: mode, to: csvMode };
    if (mode === '+1' || mode === '=HYPERLINK("http://x")' || mode === '@SUM(A1)') {
      expect(result.rows[0]?.notes).toEqual([
        { row: 0, column: 'RigPlane mode', field: 'mode', code: 'value-changed', from: mode, to: `'${mode}` },
        modeNote,
      ]);
    } else {
      expect(result.rows[0]?.notes).toEqual([modeNote]);
    }
  });

  it('never writes a blank mode', () => {
    const { csv } = exportMemoryCsv([{ ...simplex(), mode: undefined }, { ...simplex(), mode: '' }]);
    expect([1, 2].map((row) => [written(csv, row).Mode, written(csv, row).Comment]))
      .toEqual([['FM', 'mode not known'], ['FM', 'mode not known']]);
  });

  it('writes no extra column for a list of plain CHIRP modes: the header is exactly as before', () => {
    const modes = ['FM', 'WFM', 'AM', 'USB', 'LSB', 'CW', 'RTTY', 'DV',
      'CW-R', 'RTTY-R', 'FM-N', 'AM-N', 'C4FM-DN'];
    const csv = exportMemoryCsv(modes.map((mode, index) => ({ ...simplex(), channel: index + 1, mode }))).csv;
    expect(csv.split('\n')[0]).toBe(
      'Location,Name,Frequency,Duplex,Offset,Tone,Mode,Skip,Comment,URCALL,RPT1CALL,RPT2CALL,DVCODE',
    );
  });

  it('writes the real mode in a last RigPlane mode column when CHIRP has no spelling for it', () => {
    const csv = exportMemoryCsv([
      { ...simplex(), mode: 'DATA-U' },
      { ...simplex(), channel: 2, mode: 'FM' },
      { ...simplex(), channel: 3, mode: '+1' },
    ]).csv;
    expect(csv.split('\n')[0]).toBe(
      'Location,Name,Frequency,Duplex,Offset,Tone,Mode,Skip,Comment,URCALL,RPT1CALL,RPT2CALL,DVCODE,RigPlane mode',
    );
    expect(written(csv, 1)).toMatchObject({ Mode: 'USB', Comment: 'mode DATA-U', 'RigPlane mode': 'DATA-U' });
    expect(written(csv, 2)).toMatchObject({ Mode: 'FM', 'RigPlane mode': '' });
    expect(written(csv, 3)).toMatchObject({ Mode: 'FM', 'RigPlane mode': "'+1" });
  });

  it('reports a real mode the file cannot keep the same way other text losses are reported', () => {
    const dirty = exportMemoryCsv([{ ...simplex(), mode: 'DATA-U\x01' }]);
    expect(written(dirty.csv, 1)['RigPlane mode']).toBe('DATA-U');
    expect(dirty.rows[0]?.notes).toContainEqual(
      { row: 0, column: 'RigPlane mode', field: 'mode', code: 'value-changed', from: 'DATA-U\x01', to: 'DATA-U' },
    );
  });

  it('guards only a name that needs it, and reads third-party apostrophes unchanged', () => {
    const csv = exportMemoryCsv([
      { ...simplex(), name: "'@Home" },
      { ...simplex(), channel: 2, name: "'Home" },
      { ...simplex(), channel: 3, name: "''Home" },
      { ...simplex(), channel: 4, name: '@home' },
      { ...simplex(), channel: 5, name: "''@Home" },
    ]).csv;
    const [, first, second, third, fourth, fifth] = csv.split('\n');
    expect(first).toContain("''@Home");
    expect(second).toContain("'Home");
    expect(second).not.toContain("''Home");
    expect(third).toContain("''Home");
    expect(third).not.toContain("'''Home");
    expect(fourth).toContain("'@home");
    expect(fifth).toContain("'''@Home");
    expect(importMemoryCsv(csv).channels.map((channel) => channel.name)).toEqual([
      "'@Home", "'Home", "''Home", '@home', "''@Home",
    ]);
  });

  it('adds the extra column, blank, when only a name needs the newer reading, and not otherwise', () => {
    const marked = exportMemoryCsv([{ ...simplex(), name: "'@Home" }]);
    expect(marked.csv.split('\n')[0]?.endsWith(',RigPlane mode')).toBe(true);
    expect(written(marked.csv, 1)['RigPlane mode']).toBe('');
    expect(importMemoryCsv(marked.csv).channels[0]?.name).toBe("'@Home");
    // Two apostrophes before anything else, or the one of our own guard, read the same either way.
    const plain = exportMemoryCsv([{ ...simplex(), name: "''Home" }, { ...simplex(), channel: 2, name: '@home' }]);
    expect(plain.csv.split('\n')[0]).not.toContain('RigPlane mode');
    expect(importMemoryCsv(plain.csv).channels.map((channel) => channel.name)).toEqual(["''Home", '@home']);
  });

  it("reads a third-party ''Home unchanged", () => {
    const result = importMemoryCsv('Location,Name,Frequency\n1,\'\'Home,145.5');
    expect(result.channels[0]?.name).toBe("''Home");
  });

  it("keeps ''@Home in a file without the RigPlane mode column: the export before it wrote such a name as it was", () => {
    const legacy = importMemoryCsv('Location,Name,Frequency\n1,\'\'@Home,145.5');
    expect(legacy.fileError).toBeNull();
    expect(legacy.channels[0]?.name).toBe("''@Home");
    expect(importMemoryCsv('Location,Name,Frequency\n2,\'\'\'@Home,145.5').channels[0]?.name).toBe("'''@Home");
    const mapped = importMemoryCsv('Name;Frequency\n\'\'@Home;145.5', {
      mapping: { 0: 'name', 1: 'frequencyHz' },
    });
    expect(mapped.channels[0]?.name).toBe("''@Home");
  });

  it('keeps a split channel that transmits on its receive frequency through export and back', () => {
    const imported = importMemoryCsv('Location,Frequency,Duplex,Offset,Mode\n1,145.5,split,145.5,FM').channels;
    const csv = exportMemoryCsv(imported).csv;
    expect(csv.split('\n')[1]?.split(',').slice(3, 5)).toEqual(['split', '145.500000']);
    expect(importMemoryCsv(csv).channels).toEqual(imported);
  });

  it('never takes the repeater shift of a radio record for its split transmit frequency', () => {
    const result = exportMemoryCsv([{ ...simplex(), split: true, offsetHz: 600_000, txBlock: null }]);
    expect(written(result.csv)).toMatchObject({
      Duplex: '', Offset: '0.000000', Comment: 'split on; values not reported by the radio',
    });
    expect(result.rows[0]?.notes.map((note) => note.code)).toEqual(['value-unknown']);
  });

  // CHIRP opens a blank Offset as 0 and a tone type without its value as 88.5
  // or 023 NN, without a warning: neither may reach the file.
  it('writes no shift and no tone type whose value the radio does not report (FTX-1)', () => {
    const result = exportMemoryCsv([{ ...repeater(), offsetHz: null, toneCentiHz: null }]);
    expect(written(result.csv)).toMatchObject({
      Duplex: '', Offset: '0.000000', Tone: '', Comment: 'shift -, tone on; values not reported by the radio',
    });
    expect(written(result.csv)).not.toHaveProperty('rToneFreq');
    expect(result.rows[0]?.notes.map((note) => [note.code, note.column])).toEqual([
      ['value-unknown', 'Offset'],
      ['value-unknown', 'rToneFreq'],
    ]);
  });

  it.each([
    ['tone', { toneCentiHz: null, tsqlCentiHz: 8_850 }, 'tone on', 'rToneFreq'],
    ['tsql', { toneCentiHz: 8_850, tsqlCentiHz: null }, 'tone squelch on', 'cToneFreq'],
    ['dtcs', { toneCentiHz: 8_850, dtcsCode: null, dtcsPolarity: null }, 'DTCS on', 'DtcsCode'],
    ['dtcs', { dtcsCode: 23, dtcsPolarity: null }, 'DTCS on', 'DtcsPolarity'],
  ] as const)('blanks the tone type %s without the value it needs: %o', (toneMode, values, words, column) => {
    const result = exportMemoryCsv([{ ...simplex(), toneMode, ...values }]);
    expect(written(result.csv)).toMatchObject({ Tone: '', Comment: `${words}; values not reported by the radio` });
    expect(result.rows[0]?.notes.map((note) => [note.code, note.column])).toEqual([['value-unknown', column]]);
  });

  it('keeps the known half, and the comment the caller gave', () => {
    const result = exportMemoryCsv(
      [{ ...repeater(), duplex: 'plus', offsetHz: null }, { ...repeater(), toneCentiHz: null }],
      { commentFor: (_, index) => `Group 1, channel ${index}` },
    );
    expect(written(result.csv, 1)).toMatchObject({
      Duplex: '', Offset: '0.000000', Tone: 'Tone', rToneFreq: '88.5',
      Comment: 'Group 1, channel 0; shift +; values not reported by the radio',
    });
    expect(written(result.csv, 2)).toMatchObject({
      Duplex: '-', Offset: '0.600000', Tone: '',
      Comment: 'Group 1, channel 1; tone on; values not reported by the radio',
    });
  });

  it('blanks an unrepresentable tone mode and reports it', () => {
    const result = exportMemoryCsv([{ ...simplex(), toneMode: 'pr_freq' }]);
    expect(written(result.csv).Tone).toBe('');
    expect(result.rows[0]?.notes).toEqual([
      { row: 0, column: 'Tone', field: 'toneMode', code: 'value-dropped', from: 'pr_freq', to: null },
    ]);
  });

  it('writes a comment from commentFor and guards it like a name', () => {
    const result = exportMemoryCsv([simplex()], { commentFor: () => '@watch' });
    expect(written(result.csv).Comment).toBe(`'@watch`);
  });

  it('fails a row that has no frequency instead of inventing one', () => {
    const result = exportMemoryCsv([{ group: 0, channel: 4, empty: false }]);
    expect(result.rows[0]).toMatchObject({
      row: 0,
      ok: false,
      error: { code: 'empty-value', column: 'Frequency', value: null },
    });
    expect(result.csv.split('\n')).toHaveLength(1);
  });

  it('exports a DTCS channel with a zero-padded code and NN polarity', () => {
    const result = exportMemoryCsv([dtcsSimplex()]);
    expect(written(result.csv)).toMatchObject({ Tone: 'DTCS', DtcsCode: '023', DtcsPolarity: 'NN', Mode: 'FM' });
  });

  it.each([
    [0, 'NN'],
    [1, 'NR'],
    [16, 'RN'],
    [17, 'RR'],
  ])('writes polarity byte %i as %s with no note', (dtcsPolarity, spelling) => {
    const result = exportMemoryCsv([{ ...dtcsSimplex(), dtcsPolarity }]);
    expect(written(result.csv).DtcsPolarity).toBe(spelling);
    expect(result.rows[0]).toMatchObject({ ok: true, error: null });
    expect(result.rows[0]?.notes).toEqual([]);
  });

  it.each([2, 3, 15, 18, 255, -1])(
    'never writes polarity byte %i, which is not one of the four, as NN: the cell is blank and the loss is reported',
    (dtcsPolarity) => {
      const result = exportMemoryCsv([{ ...dtcsSimplex(), dtcsPolarity }]);
      expect(written(result.csv).DtcsPolarity ?? '').toBe('');
      expect(written(result.csv).Tone).toBe('');
      expect(result.rows[0]).toMatchObject({ ok: true, error: null });
      expect(result.rows[0]?.notes).toEqual([
        {
          row: 0,
          column: 'DtcsPolarity',
          field: 'dtcsPolarity',
          code: 'value-dropped',
          from: String(dtcsPolarity),
          to: null,
        },
      ]);
    },
  );

  it('still fails a polarity that is not an integer', () => {
    const result = exportMemoryCsv([{ ...dtcsSimplex(), dtcsPolarity: 1.5 }]);
    expect(result.rows[0]).toMatchObject({
      ok: false,
      error: { code: 'bad-format', column: 'DtcsPolarity', value: '1.5' },
    });
  });
});

describe('importMemoryCsv', () => {
  const canonical = [
    HEADER,
    '1,Testville Call,145.500000,,0.000000,,,,,,,,FM,,,,,,,,',
    '2,Testville RPT,145.600000,-,0.600000,Tone,88.5,,,,,,FM,,,,,,,,',
    '3,North Ridge,433.200000,,0.000000,DTCS,,,023,NN,,,FM,,,,,,,,',
  ].join('\n');

  it('reads the same channels from its own export and from a file with all 21 columns', () => {
    const channels = importMemoryCsv(canonical).channels;
    expect(channels).toHaveLength(3);
    // Unused value cells come back as the neutral ones, with a blank Tone.
    expect(importMemoryCsv(exportMemoryCsv(channels).csv).channels)
      .toEqual(channels.map((channel) => ({ ...channel, toneCentiHz: 8_850, dtcsCode: 23, dtcsPolarity: 0 })));
  });

  it('reads canonical CHIRP rows into channels', () => {
    const result = importMemoryCsv(canonical);
    expect(result.fileError).toBeNull();
    expect(result.channels).toEqual([simplex(), repeater(), dtcsSimplex()]);
    expect(result.rows.map((row) => ({ row: row.row, ok: row.ok }))).toEqual([
      { row: 2, ok: true },
      { row: 3, ok: true },
      { row: 4, ok: true },
    ]);
  });

  it('tolerates semicolons, reordered columns, quotes, a BOM and CRLF', () => {
    const text =
      String.fromCharCode(0xfeff) +
      'Location;Name;Frequency;Tone;rToneFreq;Duplex;Offset;Mode\r\n' +
      '2;"Testville, RPT";145.600000;Tone;88.5;-;0.600000;FM\r\n';
    const result = importMemoryCsv(text);
    expect(result.fileError).toBeNull();
    expect(result.channels).toEqual([{ ...repeater(), name: 'Testville, RPT' }]);
    expect(result.dialect.delimiter).toBe(';');
  });

  it('tolerates tab separators', () => {
    const text = 'Location\tName\tFrequency\n1\tTabbed\t145.500000';
    const result = importMemoryCsv(text);
    expect(result.fileError).toBeNull();
    expect(result.channels).toEqual([
      {
        group: 0,
        channel: 1,
        empty: false,
        name: 'Tabbed',
        frequencyHz: 145_500_000,
        duplex: null,
        offsetHz: null,
        toneMode: null,
        toneCentiHz: null,
        tsqlCentiHz: null,
        dtcsCode: null,
        dtcsPolarity: null,
      },
    ]);
  });

  it('rejects an unknown layout without a mapping', () => {
    const result = importMemoryCsv('Name,Frequency\nTestville Call,145.500000\n');
    expect(result.fileError).toMatchObject({ code: 'unknown-layout' });
    expect(result.channels).toEqual([]);
  });

  it.each([
    'Location,Name,Freq,Mode\n1,Alpha,145.5,FM',
    'Location,Name\nTestville,Alpha',
  ])('does not take a file for CHIRP on the word Location alone: no Frequency column', (text) => {
    expect(importMemoryCsv(text).fileError).toEqual({ code: 'unknown-layout', value: 'Location' });
  });

  it('reads a decimal comma in frequency, offset and tone when the comma is not the separator', () => {
    const text = [
      'Location;Name;Frequency;Duplex;Offset;Tone;rToneFreq;cToneFreq;Mode',
      '1;Alpha;145,500;-;0,600;Tone;88,5;91,5;FM',
      '2;Beta;145.600;split;146,2;;;;FM',
    ].join('\n');
    const result = importMemoryCsv(text);
    expect(result.rows.map((row) => row.error)).toEqual([null, null]);
    expect(result.channels[0]).toMatchObject({
      frequencyHz: 145_500_000, offsetHz: 600_000, toneCentiHz: 8_850, tsqlCentiHz: 9_150,
    });
    expect(result.channels[1]).toMatchObject({ frequencyHz: 145_600_000, split: true, offsetHz: 600_000 });
    expect(importMemoryCsv('Location\tFrequency\n1\t7,1').channels[0]?.frequencyHz).toBe(7_100_000);
  });

  it('refuses more than one decimal separator, and a comma where the comma is the separator', () => {
    const errors = (text: string) => importMemoryCsv(text).rows.map((row) => row.error?.code);
    expect(errors('Location;Frequency\n1;1.145,5\n2;145,5,0')).toEqual(['bad-format', 'bad-format']);
    expect(errors('Location,Frequency\n1,"145,5"')).toEqual(['bad-format']);
  });

  it('splits a semicolon file without a header when a decimal comma ties with the separator', () => {
    const result = importMemoryCsv('Alpha;145,500', { mapping: { 0: 'name', 1: 'frequencyHz' }, hasHeader: false });
    expect(result.channels[0]).toMatchObject({ name: 'Alpha', frequencyHz: 145_500_000 });
  });

  it('reads an unknown layout through an explicit column mapping', () => {
    const text = 'Nr;Bezeichnung;QRG\n2;Testville RPT;145.600000\n';
    const result = importMemoryCsv(text, { mapping: { 0: 'channel', 1: 'name', 2: 'frequencyHz' } });
    expect(result.fileError).toBeNull();
    expect(result.channels).toEqual([
      {
        group: 0,
        channel: 2,
        empty: false,
        name: 'Testville RPT',
        frequencyHz: 145_600_000,
        duplex: null,
        offsetHz: null,
        toneMode: null,
        toneCentiHz: null,
        tsqlCentiHz: null,
        dtcsCode: null,
        dtcsPolarity: null,
      },
    ]);
  });

  it('reads data without a header row when told there is none', () => {
    const text = '2;Testville RPT;145.600000\n';
    const result = importMemoryCsv(text, {
      mapping: { 0: 'channel', 1: 'name', 2: 'frequencyHz' },
      hasHeader: false,
    });
    expect(result.fileError).toBeNull();
    expect(result.rows).toHaveLength(1);
    expect(result.rows[0]).toMatchObject({ row: 1, ok: true });
    expect(result.channels[0]).toMatchObject({ channel: 2, frequencyHz: 145_600_000 });
  });

  it('applies a suggested mapping exactly as a hand-written one', () => {
    const headers = HEADER.split(',');
    const suggested = suggestMemoryCsvMapping(headers);
    const asRecord: Record<number, (typeof suggested)[number]> = {};
    suggested.forEach((target, index) => {
      asRecord[index] = target;
    });
    const viaSuggested = importMemoryCsv(canonical, { mapping: asRecord });
    const viaRules = importMemoryCsv(canonical);
    expect(viaSuggested.channels).toEqual(viaRules.channels);
  });

  it('refuses an explicit mapping without channel and frequency', () => {
    const result = importMemoryCsv('A;B\n1;145.600000\n', { mapping: { 0: 'channel' } });
    expect(result.fileError).toMatchObject({ code: 'mapping-incomplete' });
  });

  it('flags a row whose frequency does not parse, and keeps the good rows', () => {
    const text = [
      HEADER,
      '1,Bad Row,abcd,,,,,,,,,,,,,,,,',
      '2,Testville RPT,145.600000,,,,,,,,,FM,,,,,,,,',
    ].join('\n');
    const result = importMemoryCsv(text);
    expect(result.channels).toHaveLength(1);
    expect(result.rows[0]).toMatchObject({
      row: 2,
      ok: false,
      error: { code: 'bad-format', column: 'Frequency', value: 'abcd' },
    });
    expect(result.rows[1]).toMatchObject({ row: 3, ok: true });
  });

  it('flags blank locations, unknown duplex spellings and out-of-range offsets', () => {
    const text = [
      HEADER,
      ',No Location,145.500000,,,,,,,,,,,,,,,,',
      '5,Bad Duplex,145.500000,dup,,,,,,,,,,,,,,,',
      '6,Big Offset,145.500000,+,99999.000000,,,,,,,,,,,,,,',
    ].join('\n');
    const result = importMemoryCsv(text);
    expect(result.channels).toEqual([]);
    expect(result.rows.map((row) => row.error)).toEqual([
      { code: 'empty-value', column: 'Location', value: null },
      { code: 'unsupported-value', column: 'Duplex', value: 'dup' },
      { code: 'out-of-range', column: 'Offset', value: '99999.000000' },
    ]);
  });

  it('imports Cross and RX-only rows with notes instead of losing them silently', () => {
    const text = [
      HEADER,
      '7,Crossed,145.500000,,0.000000,,88.5,88.5,023,NN,023,Tone->Tone,FM,,,,,,,,',
      '8,Listen Only,145.500000,off,0.000000,,,,,,,,FM,,,,,,,,',
    ].join('\n');
    const result = importMemoryCsv(text);
    expect(result.fileError).toBeNull();
    expect(result.channels).toHaveLength(2);
    expect(result.channels[0]).toMatchObject({ channel: 7, toneMode: null, toneCentiHz: 8_850 });
    expect(result.channels[1]).toMatchObject({ channel: 8, duplex: null, toneMode: null });
    expect(result.rows[1]?.notes).toContainEqual({
      row: 3,
      column: 'Duplex',
      field: 'duplex',
      code: 'value-changed',
      from: 'off',
      to: null,
    });
    const codes = result.rows.flatMap((row) => row.notes.map((note) => note.code));
    expect(codes).toContain('value-changed');
  });

  it('reports non-blank cells in columns the channel has no field for', () => {
    const text = [HEADER, '1,Noted,145.500000,,0.000000,,,,,,,,FM,,S,50W,hello,,,,'].join('\n');
    const result = importMemoryCsv(text);
    expect(result.fileError).toBeNull();
    expect(result.channels).toHaveLength(1);
    const dropped = result.rows[0]?.notes.filter((note) => note.code === 'value-dropped') ?? [];
    expect(dropped.map((note) => note.column).sort()).toEqual(['Comment', 'Power', 'Skip']);
  });

  it.each([
    ['name', 'AB\x01CD', '', 'Name'],
    ['quoted line break', '"AB\nCD"', '', 'Name'],
  ])('refuses a row with a control character: %s', (_, name, comment, column) => {
    const text = [HEADER, `1,${name},145.500000,,,,,,,,,,FM,,,,${comment},,,,`].join('\n');
    const result = importMemoryCsv(text);
    expect(result.channels).toEqual([]);
    expect(result.rows[0]?.error).toEqual({ code: 'control-character', column, value: null });
  });

  it('imports a row when an unused cell has a control character', () => {
    const result = importMemoryCsv('Location,Frequency,Comment\n1,145.5,bell\x07');
    expect(result.channels).toHaveLength(1);
    expect(result.rows[0]?.ok).toBe(true);
  });

  it('skips a spacer containing only the extra mode', () => {
    const result = importMemoryCsv('Location,Frequency,Mode,RigPlane mode\n1,145.5,FM,\n,,,DATA-U\n2,145.6,FM,');
    expect(result.rows.map((row) => row.row)).toEqual([2, 4]);
    expect(result.rows.every((row) => row.ok)).toBe(true);
  });

  it.each([
    ['unclosed', '1,"Open,145.500000\n2,Next,145.600000'],
    ['in the middle of a cell', '1,Six" mast,145.500000\n2,Next,145.600000'],
    ['followed by text', '1,"Mast"x,145.500000'],
  ])('refuses the file on a misplaced quote (%s) instead of swallowing the rows after it', (_, rows) => {
    const result = importMemoryCsv(`Location,Name,Frequency\n${rows}`);
    expect(result.fileError).toEqual({ code: 'bad-quotes', value: '2' });
    expect(result.rows).toEqual([]);
  });

  it('refuses more rows than the cap and a file over the size cap', () => {
    const rows = Array.from({ length: MAX_MEMORY_CSV_ROWS + 1 }, (_, i) => `${i},N,145.500000`);
    expect(importMemoryCsv(['Location,Name,Frequency', ...rows].join('\n')).fileError)
      .toEqual({ code: 'too-many-rows', value: String(MAX_MEMORY_CSV_ROWS + 1) });
    expect(importMemoryCsv(['Location,Name,Frequency', ...rows.slice(1)].join('\n')).rows)
      .toHaveLength(MAX_MEMORY_CSV_ROWS);
    expect(importMemoryCsv('x'.repeat(MAX_MEMORY_CSV_BYTES + 1)).fileError?.code).toBe('file-too-large');
  });

  it('refuses cells beyond the header and a name that is too long; blank extra cells pass', () => {
    const text = [
      'Location,Name,Frequency',
      '1,Two,145.500000,surplus',
      `2,${'x'.repeat(65)},145.500000`,
      '3,Fine,145.500000,,',
    ].join('\n');
    expect(importMemoryCsv(text).rows.map((row) => row.error?.code ?? null))
      .toEqual(['extra-cells', 'too-long', null]);
  });

  it('numbers the rows of a hand-matched file that has no number column', () => {
    const result = importMemoryCsv('Name,MHz\nA,145.5\nB,146.5', { mapping: { 0: 'name', 1: 'frequencyHz' } });
    expect(result.channels.map((channel) => channel.channel)).toEqual([1, 2]);
    expect(result.dialect.fieldColumns).toEqual({ name: 'Name', frequencyHz: 'MHz' });
  });

  it('refuses a mapping that gives two columns the same field', () => {
    const result = importMemoryCsv('A,B\n145.5,146.5', { mapping: { 0: 'frequencyHz', 1: 'frequencyHz' } });
    expect(result.fileError?.code).toBe('mapping-invalid');
  });

  it.each([['CWR', 'CW-R'], ['RTTYR', 'RTTY-R'], ['nfm', 'FM-N'], ['NAM', 'AM-N'], ['DN', 'C4FM-DN'], ['USB', 'USB']])(
    'reads mode %s as %s and writes it back',
    (csv, mode) => {
      const channel = importMemoryCsv(`Location,Frequency,Mode\n1,7.1,${csv}`).channels[0];
      expect(channel?.mode).toBe(mode);
      const back = exportMemoryCsv([channel as MemoryCsvChannel]);
      expect(written(back.csv).Mode).toBe(csv.toUpperCase());
      expect(back.rows[0]?.notes).toEqual([]);
    },
  );

  it('reads back its own guarded names unchanged', () => {
    const names = ['=2+2', '+5 net', '-20 m', '@home'];
    const csv = exportMemoryCsv(names.map((name, index) => ({ ...simplex(), channel: index + 1, name }))).csv;
    expect(importMemoryCsv(csv).channels.map((channel) => channel.name)).toEqual(names);
  });

  it("keeps a third-party leading apostrophe that cannot be our escaping", () => {
    const result = importMemoryCsv('Location,Name,Frequency\n1,\'Home,145.5');
    expect(result.channels[0]?.name).toBe("'Home");
  });

  it('still reads a lone apostrophe before =,+,-,@ as our escaping', () => {
    // Indistinguishable from a third-party literal `'@Home` (MOR-6558): the
    // single-apostrophe shape stays ours, since changing what our export
    // writes for ordinary `=`, `+`, `-`, `@` names is out of scope.
    const result = importMemoryCsv('Location,Name,Frequency\n1,\'@Home,145.5');
    expect(result.channels[0]?.name).toBe('@Home');
  });

  it('carries the real mode beside the Mode cell, only while Mode still holds its spelling', () => {
    const matching = importMemoryCsv('Location,Frequency,Mode,RigPlane mode\n1,145.5,USB,DATA-U');
    expect(matching.channels[0]?.mode).toBe('USB');
    expect(matching.rows[0]?.rigplaneMode).toBe('DATA-U');
    const stale = importMemoryCsv('Location,Frequency,Mode,RigPlane mode\n1,145.5,FM,DATA-U');
    expect(stale.channels[0]?.mode).toBe('FM');
    expect(stale.rows[0]?.rigplaneMode).toBeNull();
    const lower = importMemoryCsv('location,frequency,mode,rigplane mode\n1,145.5,usb,DATA-U');
    expect(lower.channels[0]?.mode).toBe('USB');
    expect(lower.rows[0]?.rigplaneMode).toBe('DATA-U');
  });

  it('ignores the RigPlane mode column when columns are mapped by hand', () => {
    const text = 'RigPlane mode,Frequency,Mode\nDATA-U,145.5,USB';
    const result = importMemoryCsv(text, {
      mapping: { 0: 'not-used', 1: 'frequencyHz', 2: 'mode' },
    });
    expect(result.fileError).toBeNull();
    expect(result.channels[0]?.mode).toBe('USB');
    expect(result.rows[0]?.rigplaneMode).toBeNull();
  });

  it('never fails a row on a bad RigPlane mode cell', () => {
    const text = [
      'Location,Frequency,Mode,RigPlane mode',
      '1,145.5,USB,DATA-U',
      '2,145.6,FM,',
      `3,145.7,FM,${'x'.repeat(65)}`,
      '4,145.8,FM,bad\x01cell',
      // A tab at the edge is a control character too; trimming must not hide it.
      '5,145.9,FM,FM\t',
    ].join('\n');
    const result = importMemoryCsv(text);
    expect(result.fileError).toBeNull();
    expect(result.rows.map((row) => row.ok)).toEqual([true, true, true, true, true]);
    expect(result.channels.map((channel) => channel.mode)).toEqual(['USB', 'FM', 'FM', 'FM', 'FM']);
    expect(result.rows.map((row) => row.rigplaneMode)).toEqual(['DATA-U', null, null, null, null]);
    expect(result.rows.flatMap((row) => row.notes)).toEqual([]);
  });

  it('normalises a zero offset to null so the round trip is exact', () => {
    const text = [HEADER, '1,Testville Call,145.500000,,0.000000,,,,,,,,FM,,,,,,,,'].join('\n');
    expect(importMemoryCsv(text).channels[0]?.offsetHz).toBeNull();
  });

  it('reads all four DTCS polarities into the radio polarity byte, transmit letter first', () => {
    const row = (location: number, polarity: string): string =>
      `${location},Polarity ${polarity},433.200000,,0.000000,DTCS,,,023,${polarity},,,FM,,,,,,,,`;
    const text = [HEADER, row(1, 'NN'), row(2, 'NR'), row(3, 'RN'), row(4, 'RR')].join('\n');
    const result = importMemoryCsv(text);
    expect(result.fileError).toBeNull();
    expect(result.rows.map((row) => row.ok)).toEqual([true, true, true, true]);
    expect(result.channels.map((channel) => channel.dtcsPolarity)).toEqual([0, 1, 16, 17]);
    expect(result.channels.map((channel) => channel.dtcsCode)).toEqual([23, 23, 23, 23]);
    expect(result.channels.map((channel) => channel.toneMode)).toEqual(['dtcs', 'dtcs', 'dtcs', 'dtcs']);
  });

  it('reads a DTCS polarity regardless of letter case', () => {
    const text = [
      HEADER,
      '1,Lower,433.200000,,0.000000,DTCS,,,023,nr,,,FM,,,,,,,,',
      '2,Mixed,433.200000,,0.000000,DTCS,,,023,rN,,,FM,,,,,,,,',
    ].join('\n');
    const result = importMemoryCsv(text);
    expect(result.rows.map((row) => row.ok)).toEqual([true, true]);
    expect(result.channels.map((channel) => channel.dtcsPolarity)).toEqual([1, 16]);
  });

  it('still fails a polarity cell that is not one of the four spellings', () => {
    const row = (location: number, polarity: string): string =>
      `${location},Bad ${polarity},433.200000,,0.000000,DTCS,,,023,${polarity},,,FM,,,,,,,,`;
    const text = [HEADER, row(1, 'FF'), row(2, 'NNN'), row(3, 'N'), row(4, '01')].join('\n');
    const result = importMemoryCsv(text);
    expect(result.channels).toEqual([]);
    expect(result.rows.map((row) => row.error)).toEqual([
      { code: 'bad-format', column: 'DtcsPolarity', value: 'FF' },
      { code: 'bad-format', column: 'DtcsPolarity', value: 'NNN' },
      { code: 'bad-format', column: 'DtcsPolarity', value: 'N' },
      { code: 'bad-format', column: 'DtcsPolarity', value: '01' },
    ]);
  });

  it('reads the DTCS polarity byte through an explicit column mapping too', () => {
    const text = '2;Testville RPT;433.200000;RR\n';
    const result = importMemoryCsv(text, {
      mapping: { 0: 'channel', 1: 'name', 2: 'frequencyHz', 3: 'dtcsPolarity' },
      hasHeader: false,
    });
    expect(result.fileError).toBeNull();
    expect(result.rows).toHaveLength(1);
    expect(result.channels[0]?.dtcsPolarity).toBe(17);
  });

  it('caps file size and row count', () => {
    const big = `${HEADER}\n${'1,x,1.000000,,,,,,,,,,,,,,,,,,\n'.repeat(11_000)}`;
    const rows = importMemoryCsv(big);
    expect(rows.fileError).toMatchObject({ code: 'too-many-rows' });
    const large = importMemoryCsv(`Location\n${' '.repeat(3_000_000)}`);
    expect(large.fileError).toMatchObject({ code: 'file-too-large' });
  });
});

describe('suggestMemoryCsvMapping', () => {
  it('proposes the known fields for the canonical header and not-used for the rest', () => {
    const mapping = suggestMemoryCsvMapping(HEADER.split(','));
    expect(mapping.slice(0, 12)).toEqual([
      'channel',
      'name',
      'frequencyHz',
      'duplex',
      'offsetHz',
      'toneMode',
      'toneCentiHz',
      'tsqlCentiHz',
      'dtcsCode',
      'dtcsPolarity',
      'not-used',
      'not-used',
    ]);
    expect(mapping[12]).toBe('mode');
  });

  it('marks unknown headers as not-used', () => {
    expect(suggestMemoryCsvMapping(['Nr', 'Bezeichnung', 'QRG'])).toEqual([
      'not-used',
      'not-used',
      'not-used',
    ]);
  });
});

describe('round trip', () => {
  it('compares all fields through export and back', () => {
    const channels = [simplex(), repeater(), dtcsSimplex()];
    const exported = exportMemoryCsv(channels);
    expect(exported.rows.every((row) => row.ok)).toBe(true);
    const imported = importMemoryCsv(exported.csv);
    expect(imported.fileError).toBeNull();
    // The neutral values come back with a blank Tone, so no channel gains a tone.
    const neutral = { toneCentiHz: 8_850, dtcsCode: 23, dtcsPolarity: 0 };
    expect(imported.channels).toEqual([
      { ...simplex(), ...neutral },
      { ...repeater(), ...neutral },
      { ...dtcsSimplex(), ...neutral },
    ]);
  });

  it('keeps each of the four DTCS polarity bytes through export and back', () => {
    const channels = [0, 1, 16, 17].map((dtcsPolarity, at) => ({
      ...dtcsSimplex(),
      channel: at + 1,
      name: `Polarity ${dtcsPolarity}`,
      dtcsPolarity,
    }));
    const exported = exportMemoryCsv(channels);
    expect(exported.rows.map((row) => row.ok)).toEqual([true, true, true, true]);
    expect(exported.rows.flatMap((row) => row.notes)).toEqual([]);
    expect(channels.map((_, at) => written(exported.csv, at + 1).DtcsPolarity)).toEqual([
      'NN',
      'NR',
      'RN',
      'RR',
    ]);
    const imported = importMemoryCsv(exported.csv);
    expect(imported.fileError).toBeNull();
    expect(imported.channels).toEqual(channels);
  });

  it('reports a polarity byte outside the four as a loss instead of turning it into NN', () => {
    const channels = [{ ...dtcsSimplex(), dtcsPolarity: 3 }];
    const exported = exportMemoryCsv(channels);
    expect(exported.rows[0]?.notes).toEqual([
      { row: 0, column: 'DtcsPolarity', field: 'dtcsPolarity', code: 'value-dropped', from: '3', to: null },
    ]);
    const imported = importMemoryCsv(exported.csv);
    expect(imported.channels).toEqual([{ ...dtcsSimplex(), toneMode: null, dtcsPolarity: null }]);
  });

  it.each([
    'CW-U', 'CW-L', 'RTTY-L', 'RTTY-U', 'DATA-U', 'DATA-L', 'DATA-FM', 'DATA-FM-N',
    'PSK', 'PSK-R', 'DIG', 'DIGI', 'C4FM', 'C4FM-VW', 'SOMETHING',
    '=HYPERLINK("http://x")', '+1', '@SUM(A1)',
  ])('carries the lost mode %s beside its nearest spelling', (mode) => {
    const csv = exportMemoryCsv([{ ...simplex(), mode }]).csv;
    expect(csv.split('\n')[0].split(',').slice(-1)).toEqual(['RigPlane mode']);
    const result = importMemoryCsv(csv);
    // The channel keeps the Mode cell, as before the column existed; the
    // planner restores the real one on a radio that has it.
    expect(result.rows[0]?.rigplaneMode).toBe(mode);
    expect(result.channels[0]?.mode).not.toBe(mode);
  });
});
