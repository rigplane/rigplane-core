import { hasControlChars } from './table';
import { MAX_MEMORY_CSV_NAME_LENGTH, type MemoryCsvColumnTarget, type MemoryCsvField } from './types';

/**
 * The generic CSV header a running CHIRP program writes (MOR-3647): the
 * column names and value spellings; `exportedColumns` says which of them the
 * export side emits. The order below is
 * the file's own order. `Location` is first: the CHIRP documentation requires
 * it to stay the first column even when the rest are reordered.
 */
export const MEMORY_CSV_COLUMNS = [
  'Location',
  'Name',
  'Frequency',
  'Duplex',
  'Offset',
  'Tone',
  'rToneFreq',
  'cToneFreq',
  'DtcsCode',
  'DtcsPolarity',
  'RxDtcsCode',
  'CrossMode',
  'Mode',
  'TStep',
  'Skip',
  'Power',
  'Comment',
  'URCALL',
  'RPT1CALL',
  'RPT2CALL',
  'DVCODE',
] as const;

export type MemoryCsvCanonicalColumn = (typeof MEMORY_CSV_COLUMNS)[number];

/**
 * Columns the export never writes: a channel has no value for them, and CHIRP
 * (next-20250110) refuses every row where one of them is present but blank.
 * Without the column it takes its own default. Import still reads them.
 */
const NEVER_EXPORTED: ReadonlySet<MemoryCsvCanonicalColumn> = new Set(['RxDtcsCode', 'CrossMode', 'TStep', 'Power']);

/**
 * Columns with a tone value, left out when no channel in the file has one.
 * CHIRP refuses a row where such a cell is blank and does not show the value
 * where Tone is blank, so a cell without a value of its own gets this one.
 */
export const NEUTRAL_TONE_CELLS = {
  rToneFreq: '88.5',
  cToneFreq: '88.5',
  DtcsCode: '023',
  DtcsPolarity: 'NN',
} as const satisfies Partial<Record<MemoryCsvCanonicalColumn, string>>;

/** The columns of an export whose rows are `cells`, in the layout's order. */
export function exportedColumns(
  cells: readonly Partial<Record<MemoryCsvCanonicalColumn, string>>[],
): MemoryCsvCanonicalColumn[] {
  return MEMORY_CSV_COLUMNS.filter((column) => !NEVER_EXPORTED.has(column)
    && (!(column in NEUTRAL_TONE_CELLS) || cells.some((row) => row[column])));
}

/** Columns that carry a channel field in rule-based (header-driven) import. */
export const MEMORY_CSV_FIELD_COLUMNS: Readonly<Record<MemoryCsvCanonicalColumn, MemoryCsvField | null>> = {
  Location: 'channel',
  Name: 'name',
  Frequency: 'frequencyHz',
  Duplex: 'duplex',
  Offset: 'offsetHz',
  Tone: 'toneMode',
  rToneFreq: 'toneCentiHz',
  cToneFreq: 'tsqlCentiHz',
  DtcsCode: 'dtcsCode',
  DtcsPolarity: 'dtcsPolarity',
  RxDtcsCode: null,
  CrossMode: null,
  Mode: 'mode',
  TStep: null,
  Skip: null,
  Power: null,
  Comment: null,
  URCALL: null,
  RPT1CALL: null,
  RPT2CALL: null,
  DVCODE: null,
};

const HEADER_ALIASES: Readonly<Record<string, MemoryCsvColumnTarget>> = {
  location: 'channel',
  loc: 'channel',
  name: 'name',
  frequency: 'frequencyHz',
  freq: 'frequencyHz',
  mode: 'mode',
  duplex: 'duplex',
  offset: 'offsetHz',
  tone: 'toneMode',
  rtonesfreq: 'toneCentiHz',
  rtonfreq: 'toneCentiHz',
  ctonesfreq: 'tsqlCentiHz',
  ctonfreq: 'tsqlCentiHz',
  dtcscode: 'dtcsCode',
  dtcspolarity: 'dtcsPolarity',
  dtcspol: 'dtcsPolarity',
  group: 'group',
  channel: 'channel',
  channelnumber: 'channel',
  number: 'channel',
  channelname: 'name',
  receivefrequency: 'frequencyHz',
  rxfrequency: 'frequencyHz',
  rxfreq: 'frequencyHz',
  operatingmode: 'mode',
};

/**
 * Mode names that differ between RigPlane and the generic CSV. NFM (narrow FM)
 * and DN (System Fusion voice) are defined on CHIRP's `MemoryEditorColumns`
 * page; CWR, RTTYR and NAM are in the mode list of the public generic-CSV page
 * at webchirp.org. Every other mode is written and read as it is.
 *
 * One table for both directions: import and export cannot disagree.
 */
const CSV_MODES: ReadonlyArray<readonly [rigplane: string, csv: string]> = [
  ['CW-R', 'CWR'],
  ['RTTY-R', 'RTTYR'],
  ['FM-N', 'NFM'],
  ['AM-N', 'NAM'],
  ['C4FM-DN', 'DN'],
];

/** Modes both sides spell the same way. */
const COMMON_MODES: ReadonlySet<string> = new Set(['FM', 'WFM', 'AM', 'USB', 'LSB', 'CW', 'RTTY', 'DV']);

/** The CSV spelling of a RigPlane mode; `known` is false when CHIRP lists no such mode. */
export function formatCsvMode(mode: string): { text: string; known: boolean } {
  const csv = CSV_MODES.find(([rigplane]) => rigplane === mode)?.[1];
  if (csv !== undefined) return { text: csv, known: true };
  return { text: mode, known: COMMON_MODES.has(mode) };
}

/**
 * The nearest known spelling for modes the layout has no name for, by sideband
 * or carrier. The export names the real mode in Comment.
 */
const NEAREST_CSV_MODE: ReadonlyMap<string, string> = new Map([
  ['CW-U', 'CW'],
  ['CW-L', 'CWR'],
  ['RTTY-L', 'RTTY'],
  ['RTTY-U', 'RTTYR'],
  ['DATA-U', 'USB'],
  ['DATA-L', 'LSB'],
  ['DATA-FM', 'FM'],
  ['DATA-FM-N', 'NFM'],
  ['PSK', 'USB'],
  ['PSK-R', 'LSB'],
  ['DIG', 'USB'],
  ['DIGI', 'USB'],
  ['C4FM', 'DN'],
  ['C4FM-VW', 'DN'],
]);

/**
 * Extra last column the export writes when a row's mode has no CHIRP
 * spelling (MOR-6530): the row's real mode. It is written blank as well when
 * a name keeps its own apostrophes, because import undoes that guard only in
 * a file with the column. CHIRP warns about the unknown field but opens every
 * row; a file that needs neither omits the column and stays byte-for-byte as
 * before. Not a canonical column: import recognises it by name and it never
 * takes a channel field.
 */
export const RIGPLANE_MODE_COLUMN = 'RigPlane mode';

/**
 * Whether a `RigPlane mode` cell may be used on import (MOR-6530): non-blank,
 * within the name length, and free of control characters. A bad cell is
 * ignored, never a failure.
 */
export function isRigplaneModeCellValid(cell: string): boolean {
  return cell !== '' && cell.length <= MAX_MEMORY_CSV_NAME_LENGTH && !hasControlChars(cell);
}

/** The Mode cell of an export: always a spelling CHIRP opens; FM when nothing is nearer. */
export function exportedCsvMode(mode: string): { text: string; known: boolean } {
  const spelled = formatCsvMode(mode);
  return spelled.known ? spelled : { text: NEAREST_CSV_MODE.get(mode) ?? 'FM', known: false };
}

/** The RigPlane name of a CSV mode; an unknown one passes through in upper case. */
export function parseCsvMode(raw: string): string {
  const key = raw.trim().toUpperCase();
  return CSV_MODES.find(([, csv]) => csv === key)?.[0] ?? key;
}

/**
 * Propose a column mapping from header names by fixed rules: the canonical
 * header (case-insensitive) plus a small alias list. Unknown headers map to
 * `'not-used'`. Pure and deterministic: the proposal carries no judgement, so
 * applying a mapping never depends on who made it.
 */
export function suggestMemoryCsvMapping(headers: string[]): MemoryCsvColumnTarget[] {
  return headers.map((header) => {
    const canonical = MEMORY_CSV_COLUMNS.find(
      (column) => column.toLowerCase() === header.trim().toLowerCase(),
    );
    if (canonical) return MEMORY_CSV_FIELD_COLUMNS[canonical] ?? 'not-used';
    const alias = HEADER_ALIASES[header.trim().toLowerCase().replaceAll(/[^a-z0-9]/g, '')];
    return alias ?? 'not-used';
  });
}

/** All field names an explicit mapping may target. */
export const MEMORY_CSV_MAPPABLE_FIELDS: ReadonlySet<string> = new Set<string>([
  'group',
  'channel',
  'name',
  'frequencyHz',
  'mode',
  'duplex',
  'offsetHz',
  'toneMode',
  'toneCentiHz',
  'tsqlCentiHz',
  'dtcsCode',
  'dtcsPolarity',
]);

/**
 * DTCS polarity: the CSV's two-letter spelling against the radio's polarity
 * byte (`MemoryEntryDto.dtcsPolarity`). The first letter is transmit, the
 * second receive; N is Normal, R is Reverse.
 *
 * The byte is the first data byte of the Icom CI-V command "DTCS code and
 * polarity setting" (`1B 02`): transmit polarity in the high nibble, receive
 * polarity in the low nibble, 0 = Normal and 1 = Reverse in each. Source:
 * IC-705 CI-V Reference Guide (2020), p. 21; the IC-9700 CI-V Reference
 * Guide, p. 19, draws the same byte. So NN = 0x00, NR = 0x01, RN = 0x10,
 * RR = 0x11. This matches the backend, which already documents 0 as "NN".
 *
 * One table for both directions: import and export cannot disagree.
 */
const DTCS_POLARITIES: ReadonlyArray<readonly [spelling: string, byte: number]> = [
  ['NN', 0x00],
  ['NR', 0x01],
  ['RN', 0x10],
  ['RR', 0x11],
];

/** The polarity byte for a CSV spelling (any letter case), or null when it is not one of the four. */
export function parseDtcsPolarity(raw: string): number | null {
  const key = raw.toUpperCase();
  return DTCS_POLARITIES.find(([spelling]) => spelling === key)?.[1] ?? null;
}

/** The CSV spelling for a polarity byte, or null when the byte is not one of the four. */
export function formatDtcsPolarity(byte: number): string | null {
  return DTCS_POLARITIES.find(([, value]) => value === byte)?.[0] ?? null;
}

/** Runtime validation for a caller-supplied mapping (untrusted across the model boundary). */
export function validateMappingKeys(mapping: Record<number, string>): 'ok' | 'mapping-invalid' {
  const used = Object.values(mapping).filter((target) => target !== 'not-used');
  if (new Set(used).size !== used.length) return 'mapping-invalid';
  for (const [key, target] of Object.entries(mapping)) {
    if (!/^\d+$/.test(key)) return 'mapping-invalid';
    if (target !== 'not-used' && !MEMORY_CSV_MAPPABLE_FIELDS.has(target)) return 'mapping-invalid';
  }
  return 'ok';
}
