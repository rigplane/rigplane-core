import type { MemoryCsvColumnTarget, MemoryCsvField } from './types';

/**
 * The generic CSV header a running CHIRP program writes (MOR-3647): the
 * column names and value spellings the export side emits. The order below is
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
};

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
  for (const [key, target] of Object.entries(mapping)) {
    if (!/^\d+$/.test(key)) return 'mapping-invalid';
    if (target !== 'not-used' && !MEMORY_CSV_MAPPABLE_FIELDS.has(target)) return 'mapping-invalid';
  }
  return 'ok';
}
