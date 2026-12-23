import {
  MAX_MEMORY_CSV_BYTES,
  MAX_MEMORY_CSV_FREQUENCY_HZ,
  MAX_MEMORY_CSV_GROUP,
  MAX_MEMORY_CSV_LOCATION,
  MAX_MEMORY_CSV_OFFSET_HZ,
  MAX_MEMORY_CSV_ROWS,
  MAX_MEMORY_CSV_TONE_CENTIHZ,
  MIN_MEMORY_CSV_TONE_CENTIHZ,
  type MemoryCsvChannel,
  type MemoryCsvColumnMapping,
  type MemoryCsvField,
  type MemoryCsvImportResult,
  type MemoryCsvNote,
  type MemoryCsvRowError,
  type MemoryCsvRowResult,
} from './types';
import {
  detectDelimiter,
  isBlankRow,
  parseCsvRows,
  parseMhzToHz,
  parseToneToCentiHz,
  stripControlChars,
  type MemoryCsvDelimiter,
} from './table';
import {
  MEMORY_CSV_COLUMNS,
  MEMORY_CSV_FIELD_COLUMNS,
  validateMappingKeys,
  type MemoryCsvCanonicalColumn,
} from './mapping';

export interface MemoryCsvImportOptions {
  /**
   * Explicit column mapping for an unknown layout (column index to channel
   * field, or `'not-used'`). Bypasses header recognition entirely, including
   * the Location-first rule. Without it the header must be CHIRP's layout.
   */
  mapping?: MemoryCsvColumnMapping;
  /** False when the file has no header row and starts with data. Default true. */
  hasHeader?: boolean;
}

/** Defaults applied for missing canonical columns, shown to the window as file notes. */
const MISSING_COLUMN_DEFAULTS: Readonly<
  Record<MemoryCsvCanonicalColumn, { field: string | null; to: string }>
> = {
  Location: { field: 'channel', to: 'required' },
  Name: { field: 'name', to: 'blank' },
  Frequency: { field: 'frequencyHz', to: 'required' },
  Duplex: { field: 'duplex', to: 'simplex' },
  Offset: { field: 'offsetHz', to: '0' },
  Tone: { field: 'toneMode', to: 'off' },
  rToneFreq: { field: 'toneCentiHz', to: 'unset' },
  cToneFreq: { field: 'tsqlCentiHz', to: 'unset' },
  DtcsCode: { field: 'dtcsCode', to: 'unset' },
  DtcsPolarity: { field: 'dtcsPolarity', to: 'unset' },
  RxDtcsCode: { field: null, to: 'ignored' },
  CrossMode: { field: null, to: 'blank' },
  Mode: { field: 'mode', to: 'unset' },
  TStep: { field: null, to: 'ignored' },
  Skip: { field: null, to: 'ignored' },
  Power: { field: null, to: 'ignored' },
  Comment: { field: null, to: 'ignored' },
  URCALL: { field: null, to: 'ignored' },
  RPT1CALL: { field: null, to: 'ignored' },
  RPT2CALL: { field: null, to: 'ignored' },
  DVCODE: { field: null, to: 'ignored' },
};

const KNOWN_HEADER = new Map<string, MemoryCsvCanonicalColumn>(
  MEMORY_CSV_COLUMNS.map((column) => [column.toLowerCase(), column]),
);

/**
 * Resolved per-file cell access. Fields are channel fields; canonical columns
 * are the file's own header names (rule mode only).
 */
interface RowAccess {
  cell: (cells: string[], field: MemoryCsvField) => string;
  display: (field: MemoryCsvField) => string;
  raw: (cells: string[], column: MemoryCsvCanonicalColumn) => string;
  rawDisplay: (column: MemoryCsvCanonicalColumn) => string;
  /** Non-blank cells with no channel field, for drop reporting. */
  extras: (cells: string[]) => { column: string; value: string }[];
  group: (cells: string[]) => { value: number } | { error: MemoryCsvRowError };
}

function ruleAccess(headers: string[]): RowAccess {
  const fieldIndex = new Map<MemoryCsvField, number>();
  const consumed = new Set<number>();
  headers.forEach((header, at) => {
    const canonical = KNOWN_HEADER.get(header.toLowerCase());
    const field = canonical ? MEMORY_CSV_FIELD_COLUMNS[canonical] : undefined;
    if (canonical && field && !fieldIndex.has(field)) {
      fieldIndex.set(field, at);
      consumed.add(at);
    }
  });
  const canonicalIndex = new Map<MemoryCsvCanonicalColumn, number>();
  headers.forEach((header, at) => {
    const canonical = KNOWN_HEADER.get(header.toLowerCase());
    if (canonical && !canonicalIndex.has(canonical)) canonicalIndex.set(canonical, at);
  });
  return {
    cell: (cells, field) => {
      const at = fieldIndex.get(field);
      return at === undefined ? '' : (cells[at] ?? '');
    },
    display: (field) => {
      const at = fieldIndex.get(field);
      if (at === undefined) {
        const canonical = MEMORY_CSV_COLUMNS.find((column) => MEMORY_CSV_FIELD_COLUMNS[column] === field);
        return canonical ?? field;
      }
      return headers[at] ?? field;
    },
    raw: (cells, column) => {
      const at = canonicalIndex.get(column);
      return at === undefined ? '' : (cells[at] ?? '');
    },
    rawDisplay: (column) => {
      const at = canonicalIndex.get(column);
      return at === undefined ? column : (headers[at] ?? column);
    },
    extras: (cells) => {
      const dropped: { column: string; value: string }[] = [];
      headers.forEach((header, at) => {
        if (consumed.has(at)) return;
        const value = (cells[at] ?? '').trim();
        if (value !== '') dropped.push({ column: header, value });
      });
      return dropped;
    },
    group: () => ({ value: 0 }),
  };
}

function explicitAccess(mapping: MemoryCsvColumnMapping, headers: string[] | null): RowAccess {
  const byField = new Map<string, number>();
  for (const [key, target] of Object.entries(mapping)) {
    if (target !== 'not-used' && !byField.has(target)) byField.set(target, Number(key));
  }
  const label = (at: number): string => headers?.[at] ?? `#${at}`;
  const empty: RowAccess['raw'] = () => '';
  return {
    cell: (cells, field) => {
      const at = byField.get(field);
      return at === undefined ? '' : (cells[at] ?? '');
    },
    display: (field) => {
      const at = byField.get(field);
      return at === undefined ? field : label(at);
    },
    raw: empty,
    rawDisplay: (column) => column,
    extras: (cells) => {
      const dropped: { column: string; value: string }[] = [];
      const widest = Math.max(cells.length, headers?.length ?? 0);
      for (let at = 0; at < widest; at += 1) {
        const target = mapping[at];
        if (target !== undefined && target !== 'not-used') continue;
        const value = (cells[at] ?? '').trim();
        if (value !== '') dropped.push({ column: label(at), value });
      }
      return dropped;
    },
    group: (cells) => {
      const at = byField.get('group');
      if (at === undefined) return { value: 0 };
      const rawText = (cells[at] ?? '').trim();
      if (rawText === '') return { value: 0 };
      if (!/^\d+$/.test(rawText)) {
        return { error: { code: 'bad-format', column: label(at), value: rawText } };
      }
      const value = Number(rawText);
      if (value > MAX_MEMORY_CSV_GROUP) {
        return { error: { code: 'out-of-range', column: label(at), value: rawText } };
      }
      return { value };
    },
  };
}

/** Parse one data row into a channel. The first failure wins; notes kept so far are returned too. */
function parseRow(line: number, cells: string[], access: RowAccess): MemoryCsvRowResult {
  const notes: MemoryCsvNote[] = [];
  const fail = (error: MemoryCsvRowError): MemoryCsvRowResult => ({
    row: line,
    ok: false,
    channel: null,
    error,
    notes,
  });

  const rawLocation = access.cell(cells, 'channel').trim();
  if (rawLocation === '') {
    return fail({ code: 'empty-value', column: access.display('channel'), value: null });
  }
  if (!/^\d+$/.test(rawLocation)) {
    return fail({ code: 'bad-format', column: access.display('channel'), value: rawLocation });
  }
  const channelNumber = Number(rawLocation);
  if (channelNumber > MAX_MEMORY_CSV_LOCATION) {
    return fail({ code: 'out-of-range', column: access.display('channel'), value: rawLocation });
  }

  const rawFrequency = access.cell(cells, 'frequencyHz').trim();
  if (rawFrequency === '') {
    return fail({ code: 'empty-value', column: access.display('frequencyHz'), value: null });
  }
  const frequency = parseMhzToHz(rawFrequency, MAX_MEMORY_CSV_FREQUENCY_HZ);
  if (!frequency.ok || frequency.value === 0) {
    return fail({
      code: !frequency.ok && frequency.reason === 'bad-format' ? 'bad-format' : 'out-of-range',
      column: access.display('frequencyHz'),
      value: rawFrequency,
    });
  }

  const rawDuplexCell = access.cell(cells, 'duplex');
  const rawDuplex = rawDuplexCell.trim().toLowerCase();
  let duplex: MemoryCsvChannel['duplex'] = null;
  let split = false;
  if (rawDuplex === '' || rawDuplex === 'none') {
    duplex = null;
  } else if (rawDuplex === '+') {
    duplex = 'plus';
  } else if (rawDuplex === '-') {
    duplex = 'minus';
  } else if (rawDuplex === 'split') {
    split = true;
  } else if (rawDuplex === 'off') {
    duplex = null;
    notes.push({
      row: line,
      column: access.display('duplex'),
      field: 'duplex',
      code: 'value-changed',
      from: rawDuplexCell.trim(),
      to: null,
    });
  } else {
    return fail({
      code: 'unsupported-value',
      column: access.display('duplex'),
      value: rawDuplexCell.trim(),
    });
  }

  const rawOffset = access.cell(cells, 'offsetHz').trim();
  let offsetHz: number | null = null;
  if (split) {
    // Under split duplex the Offset cell holds the absolute TX frequency, not
    // a shift. This reading is NOT verified against the CHIRP documentation
    // (see the delivery report); it round-trips exactly either way.
    if (rawOffset === '') {
      return fail({ code: 'empty-value', column: access.display('offsetHz'), value: null });
    }
    const tx = parseMhzToHz(rawOffset, MAX_MEMORY_CSV_FREQUENCY_HZ);
    if (!tx.ok || tx.value === 0) {
      return fail({
        code: !tx.ok && tx.reason === 'bad-format' ? 'bad-format' : 'out-of-range',
        column: access.display('offsetHz'),
        value: rawOffset,
      });
    }
    offsetHz = tx.value - frequency.value;
    if (Math.abs(offsetHz) > MAX_MEMORY_CSV_OFFSET_HZ) {
      return fail({ code: 'out-of-range', column: access.display('offsetHz'), value: rawOffset });
    }
    if (offsetHz === 0) offsetHz = null;
  } else if (rawOffset !== '') {
    const offset = parseMhzToHz(rawOffset, MAX_MEMORY_CSV_OFFSET_HZ);
    if (!offset.ok) {
      return fail({
        code: offset.reason === 'bad-format' ? 'bad-format' : 'out-of-range',
        column: access.display('offsetHz'),
        value: rawOffset,
      });
    }
    // A zero shift is the same channel as no shift; normalise to null so the
    // RigPlane -> CSV -> RigPlane round trip compares equal.
    offsetHz = offset.value === 0 ? null : offset.value;
  }

  const rawToneCell = access.cell(cells, 'toneMode');
  const rawCross = access.raw(cells, 'CrossMode').trim();
  const toneKey = rawToneCell.trim().toLowerCase();
  let toneMode: MemoryCsvChannel['toneMode'] = null;
  if (toneKey === '' || toneKey === 'none') {
    if (rawCross !== '') {
      notes.push({
        row: line,
        column: access.rawDisplay('CrossMode'),
        field: 'toneMode',
        code: 'value-changed',
        from: rawCross,
        to: null,
      });
    }
    toneMode = null;
  } else if (toneKey === 'tone') {
    toneMode = 'tone';
  } else if (toneKey === 'tsql') {
    toneMode = 'tsql';
  } else if (toneKey === 'dtcs') {
    toneMode = 'dtcs';
  } else if (toneKey === 'cross') {
    notes.push({
      row: line,
      column: access.display('toneMode'),
      field: 'toneMode',
      code: 'value-changed',
      from: rawToneCell.trim(),
      to: null,
    });
    if (rawCross !== '') {
      notes.push({
        row: line,
        column: access.rawDisplay('CrossMode'),
        field: null,
        code: 'value-dropped',
        from: rawCross,
        to: null,
      });
    }
    toneMode = null;
  } else {
    return fail({
      code: 'unsupported-value',
      column: access.display('toneMode'),
      value: rawToneCell.trim(),
    });
  }
  // The blank-Tone/non-blank-CrossMode combination (seen in a file the
  // program wrote) is Cross too; its note above already covers CrossMode.
  const crossCovered = (toneKey === '' || toneKey === 'none') && rawCross !== '';

  const parseToneCell = (
    field: MemoryCsvField,
  ): { value: number | null } | { error: MemoryCsvRowError } => {
    const rawText = access.cell(cells, field).trim();
    if (rawText === '') return { value: null };
    const parsed = parseToneToCentiHz(rawText, MIN_MEMORY_CSV_TONE_CENTIHZ, MAX_MEMORY_CSV_TONE_CENTIHZ);
    if (!parsed.ok) {
      return {
        error: {
          code: parsed.reason === 'bad-format' ? 'bad-format' : 'out-of-range',
          column: access.display(field),
          value: rawText,
        },
      };
    }
    return { value: parsed.value };
  };

  const rTone = parseToneCell('toneCentiHz');
  if ('error' in rTone) return fail(rTone.error);
  const cTone = parseToneCell('tsqlCentiHz');
  if ('error' in cTone) return fail(cTone.error);

  let dtcsCode: number | null = null;
  const rawDtcs = access.cell(cells, 'dtcsCode').trim();
  if (rawDtcs !== '') {
    if (!/^[0-7]{1,3}$/.test(rawDtcs)) {
      return fail({ code: 'bad-format', column: access.display('dtcsCode'), value: rawDtcs });
    }
    dtcsCode = Number.parseInt(rawDtcs, 10);
  }

  let dtcsPolarity: number | null = null;
  const rawPolarity = access.cell(cells, 'dtcsPolarity').trim();
  if (rawPolarity !== '') {
    if (rawPolarity.toLowerCase() === 'nn') {
      // 'NN' is the only polarity spelling settled by the documentation (the
      // program-written example file). Any other N/R pair is not verified.
      dtcsPolarity = 0;
    } else if (/^[nrNR]{2}$/.test(rawPolarity)) {
      return fail({
        code: 'unsupported-value',
        column: access.display('dtcsPolarity'),
        value: rawPolarity,
      });
    } else {
      return fail({ code: 'bad-format', column: access.display('dtcsPolarity'), value: rawPolarity });
    }
  }

  const channel: MemoryCsvChannel = {
    group: 0,
    channel: channelNumber,
    empty: false,
    frequencyHz: frequency.value,
    duplex,
    offsetHz,
    toneMode,
    toneCentiHz: rTone.value,
    tsqlCentiHz: cTone.value,
    dtcsCode,
    dtcsPolarity,
  };

  const rawName = access.cell(cells, 'name');
  if (rawName.trim() !== '') {
    const stripped = stripControlChars(rawName);
    if (stripped.text.trim() === '') {
      notes.push({
        row: line,
        column: access.display('name'),
        field: 'name',
        code: 'value-changed',
        from: rawName,
        to: null,
      });
    } else {
      if (stripped.changed) {
        notes.push({
          row: line,
          column: access.display('name'),
          field: 'name',
          code: 'value-changed',
          from: rawName,
          to: stripped.text,
        });
      }
      // Preserve inner spacing; only the edges decide blankness.
      channel.name = stripped.text;
    }
  }

  const rawMode = access.cell(cells, 'mode');
  if (rawMode.trim() !== '') {
    const stripped = stripControlChars(rawMode);
    if (stripped.text.trim() === '') {
      notes.push({
        row: line,
        column: access.display('mode'),
        field: 'mode',
        code: 'value-changed',
        from: rawMode,
        to: null,
      });
    } else {
      if (stripped.changed) {
        notes.push({
          row: line,
          column: access.display('mode'),
          field: 'mode',
          code: 'value-changed',
          from: rawMode,
          to: stripped.text,
        });
      }
      // The documentation enumerates no accepted Mode list, so any non-blank
      // mode passes through untouched.
      channel.mode = stripped.text;
    }
  }

  const grouped = access.group(cells);
  if ('error' in grouped) return fail(grouped.error);
  channel.group = grouped.value;

  if (split) channel.split = true;

  for (const extra of access.extras(cells)) {
    if (crossCovered && extra.column === access.rawDisplay('CrossMode')) continue;
    notes.push({
      row: line,
      column: extra.column,
      field: null,
      code: 'value-dropped',
      from: extra.value,
      to: null,
    });
  }

  return { row: line, ok: true, channel, error: null, notes };
}

export function importMemoryCsv(
  text: string,
  options: MemoryCsvImportOptions = {},
): MemoryCsvImportResult {
  const mapped = options.mapping !== undefined;
  if (text.length > MAX_MEMORY_CSV_BYTES) {
    return {
      channels: [],
      rows: [],
      fileError: { code: 'file-too-large', value: String(text.length) },
      fileNotes: [],
      dialect: { delimiter: ',', columns: [], mapped },
    };
  }
  const withoutBom = text.startsWith('﻿') ? text.slice(1) : text;

  if (options.mapping) {
    if (validateMappingKeys(options.mapping as Record<number, string>) === 'mapping-invalid') {
      return {
        channels: [],
        rows: [],
        fileError: { code: 'mapping-invalid', value: null },
        fileNotes: [],
        dialect: { delimiter: ',', columns: [], mapped: true },
      };
    }
    const targets = new Set(Object.values(options.mapping));
    if (!targets.has('channel') || !targets.has('frequencyHz')) {
      return {
        channels: [],
        rows: [],
        fileError: { code: 'mapping-incomplete', value: null },
        fileNotes: [],
        dialect: { delimiter: ',', columns: [], mapped: true },
      };
    }
  }

  const probe = withoutBom.split(/\r\n|\r|\n/).find((line) => line.trim() !== '');
  if (probe === undefined) {
    return {
      channels: [],
      rows: [],
      fileError: { code: 'empty-file', value: null },
      fileNotes: [],
      dialect: { delimiter: ',', columns: [], mapped },
    };
  }
  const delimiter: MemoryCsvDelimiter = detectDelimiter(probe) ?? ',';

  const parsed = parseCsvRows(withoutBom, delimiter);
  const nonBlank = parsed.filter((row) => !isBlankRow(row.cells));
  if (nonBlank.length === 0) {
    return {
      channels: [],
      rows: [],
      fileError: { code: 'empty-file', value: null },
      fileNotes: [],
      dialect: { delimiter, columns: [], mapped },
    };
  }

  const hasHeader = options.hasHeader ?? true;
  if (!hasHeader && !options.mapping) {
    return {
      channels: [],
      rows: [],
      fileError: { code: 'unknown-layout', value: null },
      fileNotes: [],
      dialect: { delimiter, columns: [], mapped },
    };
  }

  const headers: string[] = hasHeader ? (nonBlank[0]?.cells.map((cell) => cell.trim()) ?? []) : [];
  const body = hasHeader ? nonBlank.slice(1) : nonBlank;

  if (body.length > MAX_MEMORY_CSV_ROWS) {
    return {
      channels: [],
      rows: [],
      fileError: { code: 'too-many-rows', value: String(body.length) },
      fileNotes: [],
      dialect: { delimiter, columns: headers, mapped },
    };
  }

  const fileNotes: MemoryCsvNote[] = [];
  let access: RowAccess;
  if (options.mapping) {
    access = explicitAccess(options.mapping, hasHeader ? headers : null);
  } else {
    if (headers.length === 0 || headers[0]?.toLowerCase() !== 'location') {
      return {
        channels: [],
        rows: [],
        fileError: { code: 'unknown-layout', value: headers[0] ?? null },
        fileNotes: [],
        dialect: { delimiter, columns: headers, mapped },
      };
    }
    access = ruleAccess(headers);
    const seen = new Set(headers.map((header) => header.toLowerCase()));
    for (const column of MEMORY_CSV_COLUMNS) {
      if (seen.has(column.toLowerCase())) continue;
      const info = MISSING_COLUMN_DEFAULTS[column];
      fileNotes.push({
        row: 0,
        column,
        field: info.field,
        code: 'default-applied',
        from: null,
        to: info.to,
      });
    }
  }

  const rows: MemoryCsvRowResult[] = body.map((row) => parseRow(row.line, row.cells, access));
  return {
    channels: rows.flatMap((row) => (row.channel ? [row.channel] : [])),
    rows,
    fileError: null,
    fileNotes,
    dialect: { delimiter, columns: headers, mapped },
  };
}
