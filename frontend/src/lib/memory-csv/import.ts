import {
  MAX_MEMORY_CSV_BYTES,
  MAX_MEMORY_CSV_FREQUENCY_HZ,
  MAX_MEMORY_CSV_GROUP,
  MAX_MEMORY_CSV_LOCATION,
  MAX_MEMORY_CSV_NAME_LENGTH,
  MAX_MEMORY_CSV_OFFSET_HZ,
  MAX_MEMORY_CSV_ROWS,
  MAX_MEMORY_CSV_TONE_CENTIHZ,
  MIN_MEMORY_CSV_TONE_CENTIHZ,
  type MemoryCsvChannel,
  type MemoryCsvColumnMapping,
  type MemoryCsvField,
  type MemoryCsvFileErrorCode,
  type MemoryCsvImportResult,
  type MemoryCsvNote,
  type MemoryCsvRowError,
  type MemoryCsvRowResult,
} from './types';
import {
  detectDelimiter,
  hasControlChars,
  isBlankRow,
  parseCsvRows,
  parseMhzToHz,
  parseToneToCentiHz,
  unguardFormulaCell,
  type MemoryCsvDelimiter,
} from './table';
import {
  isRigplaneModeCellValid,
  MEMORY_CSV_COLUMNS,
  MEMORY_CSV_FIELD_COLUMNS,
  RIGPLANE_MODE_COLUMN,
  exportedCsvMode,
  parseCsvMode,
  parseDtcsPolarity,
  validateMappingKeys,
  type MemoryCsvCanonicalColumn,
} from './mapping';

export interface MemoryCsvImportOptions {
  /**
   * Explicit column mapping for an unknown layout (column index to channel
   * field, or `'not-used'`). Bypasses header recognition entirely, including
   * the Location-first rule. Without it the header must be CHIRP's layout:
   * Location first and a Frequency column.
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
  /**
   * Index of our extra `RigPlane mode` column, or -1 when the file has none.
   * Its cells never fail a row and never surface as dropped values. The
   * column also marks a file of this export, whose name guard is undone.
   */
  rigplaneAt: number;
  importedAt: (at: number) => boolean;
  /**
   * Whether the extra column may name the real mode: only for an
   * automatically recognised layout. Columns mapped by hand never read it,
   * so a `RigPlane mode` column left at `not-used` cannot override `Mode`.
   */
  rigplaneAuto: boolean;
  /** The file's own column name for every channel field it carries. */
  fieldColumns: Partial<Record<MemoryCsvField, string>>;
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
  const rigplaneAt = headers.findIndex((header) => header.toLowerCase() === RIGPLANE_MODE_COLUMN.toLowerCase());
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
    rigplaneAt,
    importedAt: (at) => consumed.has(at) || canonicalIndex.get('CrossMode') === at,
    rigplaneAuto: true,
    fieldColumns: Object.fromEntries([...fieldIndex].map(([field, at]) => [field, headers[at]])),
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
        if (at === rigplaneAt || consumed.has(at)) return;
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
  const rigplaneAt = headers?.findIndex(
    (header) => header.toLowerCase() === RIGPLANE_MODE_COLUMN.toLowerCase(),
  ) ?? -1;
  const label = (at: number): string => headers?.[at] || `#${at + 1}`;
  const empty: RowAccess['raw'] = () => '';
  return {
    rigplaneAt,
    importedAt: (at) => [...byField.values()].includes(at),
    rigplaneAuto: false,
    fieldColumns: Object.fromEntries([...byField].map(([field, at]) => [field, label(at)])),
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
        if (at === rigplaneAt || (target !== undefined && target !== 'not-used')) continue;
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
function parseRow(
  line: number,
  ordinal: number,
  cells: string[],
  headers: string[],
  access: RowAccess,
  decimalComma: boolean,
): MemoryCsvRowResult {
  const notes: MemoryCsvNote[] = [];
  const fail = (error: MemoryCsvRowError): MemoryCsvRowResult => ({
    row: line,
    ok: false,
    channel: null,
    error,
    notes,
    rigplaneMode: null,
  });

  // Our extra column never blocks a row: a bad cell there is ignored below.
  const dirty = cells.findIndex((cell, at) => access.importedAt(at) && hasControlChars(cell));
  if (dirty !== -1) {
    return fail({ code: 'control-character', column: headers[dirty] || `#${dirty + 1}`, value: null });
  }
  if (headers.length > 0) {
    const extra = cells.slice(headers.length).find((cell) => cell.trim() !== '');
    if (extra !== undefined) return fail({ code: 'extra-cells', column: null, value: extra.trim() });
  }

  // A file mapped by hand may have no number column: its rows are numbered in
  // file order. A CHIRP file always has Location.
  const numbered = access.fieldColumns.channel !== undefined;
  const rawLocation = numbered ? access.cell(cells, 'channel').trim() : String(ordinal);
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
  const frequency = parseMhzToHz(rawFrequency, MAX_MEMORY_CSV_FREQUENCY_HZ, decimalComma);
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
    // a shift (CHIRP's `MemoryEditorColumns` page).
    if (rawOffset === '') {
      return fail({ code: 'empty-value', column: access.display('offsetHz'), value: null });
    }
    const tx = parseMhzToHz(rawOffset, MAX_MEMORY_CSV_FREQUENCY_HZ, decimalComma);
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
  } else if (rawOffset !== '') {
    const offset = parseMhzToHz(rawOffset, MAX_MEMORY_CSV_OFFSET_HZ, decimalComma);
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
    const parsed = parseToneToCentiHz(
      rawText, MIN_MEMORY_CSV_TONE_CENTIHZ, MAX_MEMORY_CSV_TONE_CENTIHZ, decimalComma,
    );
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
    const polarity = parseDtcsPolarity(rawPolarity);
    if (polarity === null) {
      return fail({ code: 'bad-format', column: access.display('dtcsPolarity'), value: rawPolarity });
    }
    dtcsPolarity = polarity;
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

  // A file with our extra column comes from this export and reads back with
  // its name guard undone; any other file reads as before the column existed.
  const unguard = (text: string): string => unguardFormulaCell(text, access.rigplaneAt === -1);

  // Preserve inner spacing; only the edges decide blankness.
  const name = unguard(access.cell(cells, 'name'));
  if (name.length > MAX_MEMORY_CSV_NAME_LENGTH) {
    return fail({ code: 'too-long', column: access.display('name'), value: name.slice(0, MAX_MEMORY_CSV_NAME_LENGTH) });
  }
  if (name.trim() !== '') channel.name = name;

  // The documentation enumerates no accepted Mode list, so a mode without a
  // RigPlane spelling of its own passes through; the length is still bounded.
  const rawMode = unguard(access.cell(cells, 'mode').trim());
  if (rawMode.length > MAX_MEMORY_CSV_NAME_LENGTH) {
    return fail({ code: 'too-long', column: access.display('mode'), value: rawMode.slice(0, MAX_MEMORY_CSV_NAME_LENGTH) });
  }
  if (rawMode !== '') channel.mode = parseCsvMode(rawMode);

  // Our own extra column (MOR-6530): the real mode, carried beside the Mode
  // cell and used only when the Mode cell still holds the spelling it
  // exports to. Somebody who edited Mode elsewhere wins over a stale extra
  // column; a bad cell is ignored, never a failure. Columns mapped by hand
  // never read it. The planner picks it only for a radio that has it.
  let rigplaneMode: string | null = null;
  if (access.rigplaneAuto && access.rigplaneAt !== -1) {
    const rigplaneCell = cells[access.rigplaneAt] ?? '';
    const rigplaneRaw = rigplaneCell.trim();
    // The whole cell must be clean: trimming would hide a tab or a line break at its edge.
    if (rigplaneRaw !== '' && !hasControlChars(rigplaneCell)) {
      const candidate = unguard(rigplaneRaw);
      if (
        isRigplaneModeCellValid(candidate)
        && exportedCsvMode(candidate).text.toUpperCase() === rawMode.toUpperCase()
      ) {
        rigplaneMode = candidate;
      }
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

  return { row: line, ok: true, channel, error: null, notes, rigplaneMode };
}

export function importMemoryCsv(
  text: string,
  options: MemoryCsvImportOptions = {},
): MemoryCsvImportResult {
  const mapped = options.mapping !== undefined;
  const refuse = (
    code: MemoryCsvFileErrorCode,
    value: string | null = null,
    delimiter: MemoryCsvDelimiter = ',',
    columns: string[] = [],
  ): MemoryCsvImportResult => ({
    channels: [],
    rows: [],
    fileError: { code, value },
    fileNotes: [],
    dialect: { delimiter, columns, mapped, fieldColumns: {} },
  });
  if (text.length > MAX_MEMORY_CSV_BYTES) {
    return refuse('file-too-large', String(text.length));
  }
  const withoutBom = text.startsWith('﻿') ? text.slice(1) : text;

  if (options.mapping) {
    if (validateMappingKeys(options.mapping as Record<number, string>) === 'mapping-invalid') {
      return refuse('mapping-invalid');
    }
    const targets = new Set(Object.values(options.mapping));
    if (!targets.has('frequencyHz')) {
      return refuse('mapping-incomplete');
    }
  }

  const probe = withoutBom.split(/\r\n|\r|\n/).find((line) => line.trim() !== '');
  if (probe === undefined) {
    return refuse('empty-file');
  }
  const delimiter: MemoryCsvDelimiter = detectDelimiter(probe) ?? ',';

  const parsed = parseCsvRows(withoutBom, delimiter);
  if (!parsed.ok) return refuse('bad-quotes', String(parsed.line), delimiter);
  const nonBlank = parsed.rows.filter((row) => !isBlankRow(row.cells));
  if (nonBlank.length === 0) {
    return refuse('empty-file', null, delimiter);
  }

  const hasHeader = options.hasHeader ?? true;
  if (!hasHeader && !options.mapping) {
    return refuse('unknown-layout', null, delimiter);
  }

  const headers: string[] = hasHeader ? (nonBlank[0]?.cells.map((cell) => cell.trim()) ?? []) : [];
  const initialBody = hasHeader ? nonBlank.slice(1) : nonBlank;
  const rigplaneAt = headers.findIndex((header) => header.toLowerCase() === RIGPLANE_MODE_COLUMN.toLowerCase());
  const ignoredModeAt = options.mapping && options.mapping[rigplaneAt] !== undefined
    && options.mapping[rigplaneAt] !== 'not-used' ? -1 : rigplaneAt;
  const body = initialBody.filter((row) => !row.cells.every((cell, at) => at === ignoredModeAt || cell.trim() === ''));

  if (headers.some((header) => hasControlChars(header))) {
    return refuse('control-character', null, delimiter);
  }
  if (body.length > MAX_MEMORY_CSV_ROWS) {
    return refuse('too-many-rows', String(body.length), delimiter, headers);
  }

  const fileNotes: MemoryCsvNote[] = [];
  let access: RowAccess;
  if (options.mapping) {
    access = explicitAccess(options.mapping, hasHeader ? headers : null);
  } else {
    // "Location" alone proves nothing: in a list of one's own it can be a town.
    const isChirp = headers[0]?.toLowerCase() === 'location'
      && headers.some((header) => header.toLowerCase() === 'frequency');
    if (!isChirp) {
      return refuse('unknown-layout', headers[0] ?? null, delimiter, headers);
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

  // Spreadsheets in German, French or Russian write `145,500` and then separate
  // the cells with something else.
  const decimalComma = delimiter !== ',';
  const rows: MemoryCsvRowResult[] = body.map((row, index) =>
    parseRow(row.line, index + 1, row.cells, headers, access, decimalComma),
  );
  return {
    channels: rows.flatMap((row) => (row.channel ? [row.channel] : [])),
    rows,
    fileError: null,
    fileNotes,
    dialect: { delimiter, columns: headers, mapped, fieldColumns: access.fieldColumns },
  };
}

/** The first rows of a file as plain cells, for matching columns by hand. */
export function sampleMemoryCsv(text: string, count: number): string[][] {
  const withoutBom = text.startsWith('\ufeff') ? text.slice(1) : text;
  const probe = withoutBom.split(/\r\n|\r|\n/).find((line) => line.trim() !== '') ?? '';
  const parsed = parseCsvRows(withoutBom, detectDelimiter(probe) ?? ',');
  if (!parsed.ok) return [];
  return parsed.rows.filter((row) => !isBlankRow(row.cells)).slice(0, count).map((row) => row.cells);
}
