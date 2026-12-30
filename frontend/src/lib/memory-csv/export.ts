import {
  MAX_MEMORY_CSV_FREQUENCY_HZ,
  MAX_MEMORY_CSV_LOCATION,
  MAX_MEMORY_CSV_OFFSET_HZ,
  MAX_MEMORY_CSV_TONE_CENTIHZ,
  MIN_MEMORY_CSV_TONE_CENTIHZ,
  type MemoryCsvChannel,
  type MemoryCsvExportResult,
  type MemoryCsvExportRowResult,
  type MemoryCsvNote,
  type MemoryCsvRowError,
} from './types';
import {
  formatMhz,
  formatToneCentiHz,
  guardFormulaCell,
  quoteField,
  stripControlChars,
  unguardFormulaCell,
} from './table';
import {
  NEUTRAL_TONE_CELLS,
  RIGPLANE_MODE_COLUMN,
  exportedColumns,
  exportedCsvMode,
  formatDtcsPolarity,
  type MemoryCsvCanonicalColumn,
} from './mapping';

/** One row by column name; an absent column is blank, or neutral if it is a tone value. */
type CsvCells = Partial<Record<MemoryCsvCanonicalColumn, string>>;

export interface MemoryCsvExportOptions {
  /**
   * Optional per-row Comment text. The channel has no comment field, so the
   * comment travels as a parameter, not as invented shape.
   */
  commentFor?: (channel: MemoryCsvChannel, index: number) => string | null | undefined;
}

function drop(row: number, field: string, from: string): MemoryCsvNote {
  return { row, column: null, field, code: 'value-dropped', from, to: null };
}

/** Sanitise a free-text cell (Name, Comment): strip controls, guard formulas. */
function textCell(
  row: number,
  column: string,
  field: string,
  rawText: string,
): { cell: string; note: MemoryCsvNote | null } {
  const stripped = stripControlChars(rawText);
  const guarded = guardFormulaCell(stripped.text);
  const finalText = guarded.text;
  if (finalText.trim() === '' && rawText.trim() !== '') {
    return {
      cell: '',
      note: { row, column, field, code: 'value-changed', from: rawText, to: null },
    };
  }
  const note =
    stripped.changed || guarded.changed
      ? { row, column, field, code: 'value-changed' as const, from: rawText, to: finalText }
      : null;
  return { cell: finalText, note };
}

function checkTone(
  row: number,
  column: string,
  value: number | null | undefined,
): { cell: string; error: MemoryCsvRowError | null } {
  if (value === null || value === undefined) return { cell: '', error: null };
  if (
    !Number.isInteger(value) ||
    value < MIN_MEMORY_CSV_TONE_CENTIHZ ||
    value > MAX_MEMORY_CSV_TONE_CENTIHZ
  ) {
    return {
      cell: '',
      error: {
        code: Number.isInteger(value) ? 'out-of-range' : 'bad-format',
        column,
        value: String(value),
      },
    };
  }
  return { cell: formatToneCentiHz(value), error: null };
}

function exportRow(
  channel: MemoryCsvChannel,
  index: number,
  commentFor: MemoryCsvExportOptions['commentFor'],
): { cells: CsvCells | null; rigplaneMode: string | null; result: MemoryCsvExportRowResult } {
  const notes: MemoryCsvNote[] = [];
  const fail = (error: MemoryCsvRowError): {
    cells: CsvCells | null;
    rigplaneMode: string | null;
    result: MemoryCsvExportRowResult;
  } => ({
    cells: null,
    rigplaneMode: null,
    result: { row: index, ok: false, error, notes },
  });

  if (channel.empty) {
    notes.push({ row: index, column: null, field: 'empty', code: 'skipped-empty', from: 'true', to: null });
    return { cells: null, rigplaneMode: null, result: { row: index, ok: true, error: null, notes } };
  }

  if (!Number.isInteger(channel.channel) || channel.channel < 0) {
    return fail({
      code: channel.channel > MAX_MEMORY_CSV_LOCATION ? 'out-of-range' : 'bad-format',
      column: 'Location',
      value: String(channel.channel),
    });
  }
  if (channel.channel > MAX_MEMORY_CSV_LOCATION) {
    return fail({ code: 'out-of-range', column: 'Location', value: String(channel.channel) });
  }

  const frequencyHz = channel.frequencyHz;
  if (frequencyHz === null || frequencyHz === undefined) {
    return fail({ code: 'empty-value', column: 'Frequency', value: null });
  }
  if (!Number.isInteger(frequencyHz) || frequencyHz <= 0 || frequencyHz > MAX_MEMORY_CSV_FREQUENCY_HZ) {
    return fail({
      code: !Number.isInteger(frequencyHz) ? 'bad-format' : 'out-of-range',
      column: 'Frequency',
      value: String(frequencyHz),
    });
  }

  if (channel.group !== undefined && channel.group !== 0) {
    notes.push(drop(index, 'group', String(channel.group)));
  }
  if (channel.dataMode === true) notes.push(drop(index, 'dataMode', 'true'));
  if (channel.filter !== undefined && channel.filter !== null) {
    notes.push(drop(index, 'filter', String(channel.filter)));
  }
  // The second block matters only on a split channel. Its frequency goes into
  // Offset below; its own mode and tones have no column.
  if (channel.split && channel.txBlock) notes.push(drop(index, 'txBlock', 'present'));

  let duplexCell = '';
  if (channel.split) {
    duplexCell = 'split';
    if (channel.duplex === 'plus' || channel.duplex === 'minus') {
      notes.push({
        row: index,
        column: 'Duplex',
        field: 'duplex',
        code: 'value-changed',
        from: channel.duplex,
        to: 'split',
      });
    }
  } else if (channel.duplex === 'plus') {
    duplexCell = '+';
  } else if (channel.duplex === 'minus') {
    duplexCell = '-';
  } else if (channel.duplex !== null && channel.duplex !== undefined && channel.duplex !== 'simplex') {
    return fail({ code: 'unsupported-value', column: 'Duplex', value: channel.duplex });
  }

  const offsetHz = channel.offsetHz ?? null;
  if (offsetHz !== null && (!Number.isInteger(offsetHz) || Math.abs(offsetHz) > MAX_MEMORY_CSV_OFFSET_HZ)) {
    return fail({
      code: Number.isInteger(offsetHz) ? 'out-of-range' : 'bad-format',
      column: 'Offset',
      value: String(offsetHz),
    });
  }
  const unknown = (column: string, field: string): void => {
    notes.push({ row: index, column, field, code: 'value-unknown', from: null, to: null });
  };
  // CHIRP opens a blank Offset as 0 and a tone type without its value as 88.5
  // or 023 NN, without a warning, and those could then go into a radio. So
  // Duplex and Tone stay blank without their value, and Comment names them.
  const unreported: string[] = [];
  let offsetCell = '';
  if (channel.split) {
    // A radio record keeps the transmit frequency in its second block (null:
    // not reported; its offsetHz is the repeater shift, not this). An imported
    // channel has no such field and carries the difference in offsetHz.
    const txHz = channel.txBlock === undefined
      ? (offsetHz === null ? null : frequencyHz + offsetHz)
      : (channel.txBlock?.frequencyHz ?? null);
    if (txHz === null) {
      unknown('Offset', 'offsetHz');
      unreported.push('split on');
      duplexCell = '';
      offsetCell = formatMhz(0);
    } else if (!Number.isInteger(txHz) || txHz <= 0 || txHz > MAX_MEMORY_CSV_FREQUENCY_HZ) {
      return fail({ code: 'out-of-range', column: 'Offset', value: String(txHz) });
    } else {
      offsetCell = formatMhz(txHz);
    }
  } else if (duplexCell !== '' && offsetHz === null) {
    // FTX-1: the shift size is a band menu value.
    unknown('Offset', 'offsetHz');
    unreported.push(`shift ${duplexCell}`);
    duplexCell = '';
    offsetCell = formatMhz(0);
  } else {
    offsetCell = formatMhz(offsetHz ?? 0);
  }

  let toneCell = '';
  const toneMode = channel.toneMode ?? null;
  if (toneMode === 'tone') toneCell = 'Tone';
  else if (toneMode === 'tsql') toneCell = 'TSQL';
  else if (toneMode === 'dtcs') toneCell = 'DTCS';
  else if (toneMode !== null && toneMode !== 'off') {
    if (toneMode === 'pr_freq' || toneMode === 'rev_tone') {
      notes.push({
        row: index,
        column: 'Tone',
        field: 'toneMode',
        code: 'value-dropped',
        from: toneMode,
        to: null,
      });
    } else {
      return fail({ code: 'unsupported-value', column: 'Tone', value: toneMode });
    }
  }

  const rTone = checkTone(index, 'rToneFreq', channel.toneCentiHz);
  if (rTone.error) return fail(rTone.error);
  const cTone = checkTone(index, 'cToneFreq', channel.tsqlCentiHz);
  if (cTone.error) return fail(cTone.error);

  if (toneMode === 'tone' && rTone.cell === '') {
    unknown('rToneFreq', 'toneCentiHz');
    unreported.push('tone on');
    toneCell = '';
  }
  if (toneMode === 'tsql' && cTone.cell === '') {
    unknown('cToneFreq', 'tsqlCentiHz');
    unreported.push('tone squelch on');
    toneCell = '';
  }

  let dtcsCell = '';
  if (channel.dtcsCode !== undefined && channel.dtcsCode !== null) {
    const code = channel.dtcsCode;
    if (!Number.isInteger(code) || code < 0 || code > 777 || /[89]/.test(String(code))) {
      return fail({
        code: Number.isInteger(code) ? 'out-of-range' : 'bad-format',
        column: 'DtcsCode',
        value: String(code),
      });
    }
    dtcsCell = String(code).padStart(3, '0');
  }

  let polarityCell = '';
  if (channel.dtcsPolarity !== undefined && channel.dtcsPolarity !== null) {
    if (!Number.isInteger(channel.dtcsPolarity)) {
      return fail({ code: 'bad-format', column: 'DtcsPolarity', value: String(channel.dtcsPolarity) });
    }
    const spelling = formatDtcsPolarity(channel.dtcsPolarity);
    if (spelling !== null) {
      polarityCell = spelling;
    } else if (toneMode === 'dtcs') {
      // A byte that is not one of the four polarities: Tone is blanked below.
      notes.push({
        row: index,
        column: 'DtcsPolarity',
        field: 'dtcsPolarity',
        code: 'value-dropped',
        from: String(channel.dtcsPolarity),
        to: null,
      });
    }
  }

  if (toneMode === 'dtcs' && (dtcsCell === '' || polarityCell === '')) {
    if (dtcsCell === '') unknown('DtcsCode', 'dtcsCode');
    // A polarity byte outside the four has its own note above.
    else if (channel.dtcsPolarity == null) unknown('DtcsPolarity', 'dtcsPolarity');
    unreported.push('DTCS on');
    toneCell = '';
  }

  const named = textCell(index, 'Name', 'name', channel.name ?? '');
  if (named.note) notes.push(named.note);

  // An unknown mode would make CHIRP refuse the row: the nearest one is
  // written, and the real one travels in the extra last column (MOR-6530).
  const mode = channel.mode?.trim() ?? '';
  const spelled = exportedCsvMode(mode);
  let rigplaneMode: string | null = null;
  if (mode !== '' && !spelled.known) {
    const guarded = textCell(index, RIGPLANE_MODE_COLUMN, 'mode', mode);
    if (guarded.note) notes.push(guarded.note);
    rigplaneMode = guarded.cell;
  }
  if (!spelled.known) {
    notes.push({
      row: index,
      column: 'Mode',
      field: 'mode',
      code: 'value-changed',
      from: channel.mode ?? null,
      to: spelled.text,
    });
  }

  const commentRaw = [
    commentFor?.(channel, index),
    spelled.known ? null : `mode ${mode || 'not known'}`,
    ...(unreported.length > 0 ? [unreported.join(', '), 'values not reported by the radio'] : []),
  ].filter(Boolean).join('; ');
  const commented = textCell(index, 'Comment', 'comment', commentRaw);
  if (commented.note) notes.push(commented.note);

  return {
    cells: {
      Location: String(channel.channel),
      Name: named.cell,
      Frequency: formatMhz(frequencyHz),
      Duplex: duplexCell,
      Offset: offsetCell,
      Tone: toneCell,
      rToneFreq: rTone.cell,
      cToneFreq: cTone.cell,
      DtcsCode: dtcsCell,
      DtcsPolarity: polarityCell,
      Mode: spelled.text,
      Comment: commented.cell,
    },
    rigplaneMode,
    result: { row: index, ok: true, error: null, notes },
  };
}

export function exportMemoryCsv(
  channels: MemoryCsvChannel[],
  options: MemoryCsvExportOptions = {},
): MemoryCsvExportResult {
  const rows: MemoryCsvExportRowResult[] = [];
  const written: CsvCells[] = [];
  const rigplaneModes: (string | null)[] = [];
  channels.forEach((channel, index) => {
    const { cells, rigplaneMode, result } = exportRow(channel, index, options.commentFor);
    rows.push(result);
    if (cells !== null) {
      written.push(cells);
      rigplaneModes.push(rigplaneMode);
    }
  });
  // The extra column goes last, and only when a written row needs it: a file
  // that needs no extra mode stays byte-for-byte as before. A name or comment
  // the guard gave a second apostrophe needs it too: import undoes that guard
  // only in a file with the column, so any other file reads as before.
  const newerReading = (text: string | undefined): boolean =>
    text !== undefined && unguardFormulaCell(text, true) !== unguardFormulaCell(text);
  const marked = rigplaneModes.some((cell) => cell !== null)
    || written.some((cells) => newerReading(cells.Name) || newerReading(cells.Comment));
  const columns: (MemoryCsvCanonicalColumn | typeof RIGPLANE_MODE_COLUMN)[] = marked
    ? [...exportedColumns(written), RIGPLANE_MODE_COLUMN]
    : exportedColumns(written);
  const neutral: CsvCells = NEUTRAL_TONE_CELLS;
  const lines = [
    columns.join(','),
    ...written.map((cells, at) =>
      columns.map((column) => quoteField(
        column === RIGPLANE_MODE_COLUMN ? (rigplaneModes[at] ?? '') : (cells[column] || neutral[column] || ''),
        ',',
      )).join(',')),
  ];
  return { csv: lines.join('\n'), rows, fileNotes: [] };
}
