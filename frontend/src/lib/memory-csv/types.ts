import type { MemoryEntryDto } from '../types/memory-list';

/**
 * One memory channel as the CSV codec sees it: the field names and types of
 * {@link MemoryEntryDto}, picked — not a second shape. Fields the generic
 * CHIRP CSV has no column for (`group`, `dataMode`, `filter`, `txBlock`) are
 * still part of the type so the export side can report dropping them instead
 * of losing them silently.
 */
export type MemoryCsvChannel = Pick<
  MemoryEntryDto,
  | 'group'
  | 'channel'
  | 'empty'
  | 'name'
  | 'frequencyHz'
  | 'mode'
  | 'dataMode'
  | 'duplex'
  | 'offsetHz'
  | 'toneMode'
  | 'toneCentiHz'
  | 'tsqlCentiHz'
  | 'dtcsCode'
  | 'filter'
  | 'dtcsPolarity'
  | 'split'
  | 'txBlock'
>;

/** Untrusted-input caps: a file bigger than this is refused before parsing. */
export const MAX_MEMORY_CSV_BYTES = 2_000_000;
/**
 * Untrusted-input caps: more data rows than this is refused. The preview shows
 * every row, and the only import target holds 99 channels.
 */
export const MAX_MEMORY_CSV_ROWS = 1_000;
/** Untrusted-input caps: a longer channel name fails its row. */
export const MAX_MEMORY_CSV_NAME_LENGTH = 64;

/**
 * Range guards. None of these bounds come from the CHIRP documentation (it
 * settles no numeric ranges); they only reject values no memory row can mean.
 */
export const MAX_MEMORY_CSV_FREQUENCY_HZ = 10_000_000_000;
export const MAX_MEMORY_CSV_OFFSET_HZ = 1_000_000_000;
export const MIN_MEMORY_CSV_TONE_CENTIHZ = 6_000;
export const MAX_MEMORY_CSV_TONE_CENTIHZ = 30_000;
export const MAX_MEMORY_CSV_LOCATION = 9_999;
export const MAX_MEMORY_CSV_GROUP = 9_999;

/** A channel field an explicit column mapping may target. */
export type MemoryCsvField =
  | 'group'
  | 'channel'
  | 'name'
  | 'frequencyHz'
  | 'mode'
  | 'duplex'
  | 'offsetHz'
  | 'toneMode'
  | 'toneCentiHz'
  | 'tsqlCentiHz'
  | 'dtcsCode'
  | 'dtcsPolarity';

export type MemoryCsvColumnTarget = MemoryCsvField | 'not-used';

/**
 * Explicit column mapping for an unknown layout: zero-based column index to
 * the channel field it holds, or `'not-used'`. Indices with no entry are
 * treated as `'not-used'`. Parsing is driven by the field alone, so the same
 * mapping always yields the same channels no matter who proposed it.
 */
export type MemoryCsvColumnMapping = Record<number, MemoryCsvColumnTarget>;

/**
 * Machine-readable note codes. No user-visible strings: the window that owns
 * the UI translates these.
 */
export type MemoryCsvNoteCode =
  | 'skipped-empty'
  /** The radio reports a shift or a tone but not its value; neither is written, Comment names it. */
  | 'value-unknown'
  | 'value-dropped'
  | 'value-changed'
  | 'default-applied';

export interface MemoryCsvNote {
  /** Physical line number in the file, or the input index on export; 0 for file-level notes. */
  row: number;
  /** Canonical CSV column name, header name, or `#index`; null when no column applies. */
  column: string | null;
  /** Channel field the note is about; null for columns with no channel field. */
  field: string | null;
  code: MemoryCsvNoteCode;
  /** Raw source text, if any. */
  from: string | null;
  /** What was used instead, if anything. */
  to: string | null;
}

export type MemoryCsvRowErrorCode =
  | 'empty-value'
  | 'bad-format'
  | 'out-of-range'
  | 'unsupported-value'
  | 'control-character'
  | 'too-long'
  /** Non-blank cells beyond the header's last column. */
  | 'extra-cells';

export interface MemoryCsvRowError {
  code: MemoryCsvRowErrorCode;
  /** Canonical CSV column name, header name, or `#index`. */
  column: string | null;
  /** Raw cell text, if any. */
  value: string | null;
}

export interface MemoryCsvRowResult {
  /** Physical line number in the file (the header is line 1). */
  row: number;
  ok: boolean;
  channel: MemoryCsvChannel | null;
  error: MemoryCsvRowError | null;
  notes: MemoryCsvNote[];
  /**
   * The `RigPlane mode` cell (MOR-6530): the real mode, or null when the file
   * has none, when it is invalid, when `Mode` no longer holds its spelling,
   * or when the columns were mapped by hand. The channel keeps the `Mode`
   * cell, so without a radio that has the real mode the row reads exactly as
   * before this column existed.
   */
  rigplaneMode: string | null;
}

export type MemoryCsvFileErrorCode =
  | 'empty-file'
  | 'file-too-large'
  | 'too-many-rows'
  | 'unknown-layout'
  | 'mapping-incomplete'
  | 'mapping-invalid'
  /** An unclosed or misplaced double quote; `value` is the line number. */
  | 'bad-quotes'
  | 'control-character';

export interface MemoryCsvFileError {
  code: MemoryCsvFileErrorCode;
  value: string | null;
}

export interface MemoryCsvImportResult {
  channels: MemoryCsvChannel[];
  rows: MemoryCsvRowResult[];
  fileError: MemoryCsvFileError | null;
  /** File-level notes, e.g. defaults applied for missing columns. `row` is 0. */
  fileNotes: MemoryCsvNote[];
  dialect: {
    delimiter: ',' | ';' | '\t';
    /** Header cells in file order, or [] when `hasHeader` is false. */
    columns: string[];
    /** True when the caller supplied an explicit column mapping. */
    mapped: boolean;
    /** The file's own column name for every channel field it carries. */
    fieldColumns: Partial<Record<MemoryCsvField, string>>;
  };
}

export interface MemoryCsvExportRowResult {
  /** Position of the channel in the input array. */
  row: number;
  ok: boolean;
  error: MemoryCsvRowError | null;
  notes: MemoryCsvNote[];
}

export interface MemoryCsvExportResult {
  csv: string;
  rows: MemoryCsvExportRowResult[];
  fileNotes: MemoryCsvNote[];
}
