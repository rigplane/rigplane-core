/**
 * Memory-channel CSV codec (MOR-3647/MOR-3649).
 *
 * Export channels to the generic CSV layout the CHIRP program opens, and
 * import such text back into channels. Pure TypeScript: no Svelte, no DOM, no
 * network, no dependencies.
 *
 * Documentation used (never CHIRP source code): the `CSV_HowTo` wiki page,
 * the `MemoryEditorColumns` wiki page, and one program-written example file
 * (the `US Calling Frequencies.csv` attachment). The column mapping for users
 * is `docs/guide/memory-csv.md`.
 *
 * Rules that come straight from the documentation:
 *
 * - `Location` is the first column; other columns may be reordered.
 * - Duplex is blank (simplex), `+`, `-` or `split`; a missing column takes
 *   the documented default. `off` (receive-only) has no channel field and is
 *   reported, not lost.
 * - Tone is blank, `Tone`, `TSQL`, `DTCS` or `Cross`. `Cross` has no channel
 *   field: the row imports with `toneMode: null` plus a note naming the raw
 *   cross value.
 * - Frequencies and offsets are MHz decimals (6 places in program-written
 *   files); tones are Hz decimals. Every one is parsed by code with exact
 *   integer arithmetic and range-checked; an unparsable value fails its row,
 *   never becomes a default.
 * - Columns with no channel field (`Skip`, `Power`, `Comment`, …) are
 *   reported per row when non-blank, ignored when blank.
 * - Under `split` the Offset cell is the transmit frequency itself.
 *
 * Rules that come from elsewhere:
 *
 * - `DtcsPolarity` is `NN`, `NR`, `RN` or `RR` (transmit letter first). Each
 *   maps to the radio's CI-V polarity byte and back (`mapping.ts` names the
 *   source). A byte that is none of the four is reported as dropped on
 *   export, never written as `NN`.
 */
export type {
  MemoryCsvChannel,
  MemoryCsvColumnMapping,
  MemoryCsvColumnTarget,
  MemoryCsvExportResult,
  MemoryCsvExportRowResult,
  MemoryCsvField,
  MemoryCsvFileError,
  MemoryCsvFileErrorCode,
  MemoryCsvImportResult,
  MemoryCsvNote,
  MemoryCsvNoteCode,
  MemoryCsvRowError,
  MemoryCsvRowErrorCode,
  MemoryCsvRowResult,
} from './types';
export type { MemoryCsvDelimiter, MemoryCsvParsedRow } from './table';
export {
  MAX_MEMORY_CSV_BYTES,
  MAX_MEMORY_CSV_FREQUENCY_HZ,
  MAX_MEMORY_CSV_GROUP,
  MAX_MEMORY_CSV_LOCATION,
  MAX_MEMORY_CSV_NAME_LENGTH,
  MAX_MEMORY_CSV_OFFSET_HZ,
  MAX_MEMORY_CSV_ROWS,
  MAX_MEMORY_CSV_TONE_CENTIHZ,
  MIN_MEMORY_CSV_TONE_CENTIHZ,
} from './types';
export { importMemoryCsv, sampleMemoryCsv, type MemoryCsvImportOptions } from './import';
export { exportMemoryCsv, type MemoryCsvExportOptions } from './export';
export {
  formatCsvMode,
  isRigplaneModeCellValid,
  MEMORY_CSV_COLUMNS,
  suggestMemoryCsvMapping,
  type MemoryCsvCanonicalColumn,
} from './mapping';
