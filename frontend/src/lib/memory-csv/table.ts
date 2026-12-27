/**
 * CSV text handling for the memory-channel codec: parsing, field quoting,
 * delimiter detection, text sanitising and exact decimal-to-integer parsing.
 * Everything here is pure string work; CHIRP semantics live in the callers.
 */

import { parseDecimal } from '../decimal-input';

export type MemoryCsvDelimiter = ',' | ';' | '\t';

/** In the order a tie is decided: a decimal comma can equal the real separators in number. */
const DELIMITERS: readonly MemoryCsvDelimiter[] = [';', '\t', ','];

export interface MemoryCsvParsedRow {
  cells: string[];
  /** 1-based physical line number where the row starts. */
  line: number;
}

export type MemoryCsvParse =
  | { ok: true; rows: MemoryCsvParsedRow[] }
  | { ok: false; line: number };

/**
 * Split CSV text into rows of cells with their starting line numbers. Handles
 * quotes, escaped quotes and CR/LF/CRLF (a quoted line break stays in the
 * field and does not start a new row). Strict about quotes: a quote opens only
 * at the start of a field and must close at its end, otherwise one stray quote
 * would silently swallow the rows after it.
 */
export function parseCsvRows(text: string, delimiter: string): MemoryCsvParse {
  const rows: MemoryCsvParsedRow[] = [];
  let row: string[] = [];
  let field = '';
  let quoted = false;
  let closed = false; // a quoted field just ended: only a delimiter or a line end may follow
  let line = 1;
  let rowLine = 1;
  let i = 0;
  const pushField = (): void => {
    row.push(field);
    field = '';
    closed = false;
  };
  while (i < text.length) {
    const char = text[i];
    if (quoted) {
      if (char === '"') {
        if (text[i + 1] === '"') {
          field += '"';
          i += 2;
        } else {
          quoted = false;
          closed = true;
          i += 1;
        }
      } else if (char === '\r' && text[i + 1] === '\n') {
        line += 1;
        field += '\r\n';
        i += 2;
      } else {
        if (char === '\r' || char === '\n') line += 1;
        field += char;
        i += 1;
      }
      continue;
    }
    if (char === '"') {
      if (closed || field !== '') return { ok: false, line };
      quoted = true;
      i += 1;
    } else if (char === delimiter) {
      pushField();
      i += 1;
    } else if (char === '\r' || char === '\n') {
      pushField();
      rows.push({ cells: row, line: rowLine });
      row = [];
      i += char === '\r' && text[i + 1] === '\n' ? 2 : 1;
      line += 1;
      rowLine = line;
    } else {
      if (closed) return { ok: false, line };
      field += char;
      i += 1;
    }
  }
  if (quoted) return { ok: false, line: rowLine };
  pushField();
  rows.push({ cells: row, line: rowLine });
  return { ok: true, rows };
}

/**
 * Pick the delimiter for one line: the candidate with the most occurrences
 * outside double quotes. Ties prefer `;`, then tab, then `,`. Null when the
 * line holds none of them.
 */
export function detectDelimiter(line: string): MemoryCsvDelimiter | null {
  let best: MemoryCsvDelimiter | null = null;
  let bestCount = 0;
  for (const delimiter of DELIMITERS) {
    let count = 0;
    let quoted = false;
    for (let i = 0; i < line.length; i += 1) {
      const char = line[i];
      if (char === '"') quoted = !quoted;
      else if (!quoted && char === delimiter) count += 1;
    }
    if (count > bestCount) {
      best = delimiter;
      bestCount = count;
    }
  }
  return best;
}

/** True when every cell of the row is blank or whitespace. */
export function isBlankRow(cells: string[]): boolean {
  return cells.every((cell) => cell.trim() === '');
}

/** Quote one field for output: when it holds the delimiter, a quote, a line break or edge whitespace. */
export function quoteField(text: string, delimiter: string): string {
  const needsQuotes =
    text.includes('"') ||
    text.includes('\n') ||
    text.includes('\r') ||
    text.includes(delimiter) ||
    text !== text.trim();
  return needsQuotes ? `"${text.replaceAll('"', '""')}"` : text;
}

/** True when the text holds a control character (including tab/CR/LF). */
export function hasControlChars(text: string): boolean {
  return /[\x00-\x1f\x7f-\x9f]/.test(text);
}

/** Remove control characters (including tab/CR/LF) from display text. */
export function stripControlChars(text: string): { text: string; changed: boolean } {
  const stripped = text.replaceAll(/[\x00-\x1f\x7f-\x9f]/g, '');
  return { text: stripped, changed: stripped !== text };
}

/**
 * Make a text cell inert for spreadsheet formula evaluation: prefix a single
 * quote when it starts with `=`, `+`, `-` or `@`, even after its own leading
 * apostrophes (MOR-6558) so a name such as `'@Home` still reads back with it.
 * A leading apostrophe already marks the cell as text, so the file stays safe
 * for spreadsheets either way. A leading apostrophe before anything else is a
 * third-party literal and is left alone, as is a doubled one. On export the
 * Name, Comment and extra RigPlane mode cells go through the guard; on import
 * the Name, Mode and extra RigPlane mode cells go through the undo. CHIRP's
 * own `+`/`-` duplex values never do.
 */
export function guardFormulaCell(text: string): { text: string; changed: boolean } {
  if (/^'*[=+\-@]/.test(text)) return { text: `'${text}`, changed: true };
  return { text, changed: false };
}

/**
 * Undo {@link guardFormulaCell}, so our own export reads back unchanged: one
 * apostrophe is removed only from one-or-more apostrophes before `=`, `+`,
 * `-` or `@`. A third-party literal such as `'Home` or `''Home` stays as it
 * is: we never write that shape. A lone apostrophe before `=`, `+`, `-` or
 * `@` is ambiguous (our escaping or a third-party literal) and still reads as
 * our escaping.
 *
 * `legacy` reads a file without our `RigPlane mode` column: the export adds
 * that column whenever the guard gives a text a second apostrophe, so every
 * other file holds `''@Home` as the name itself. There one apostrophe is
 * removed from a lone one before `=`, `+`, `-` or `@` only, as the export
 * before the column existed wrote it.
 */
export function unguardFormulaCell(text: string, legacy = false): string {
  return (legacy ? /^'[=+\-@]/ : /^'+[=+\-@]/).test(text) ? text.slice(1) : text;
}

export type DecimalParse =
  | { ok: true; value: number }
  | { ok: false; reason: 'bad-format' | 'out-of-range' };

function inRange(value: number | null, min: number, max: number): DecimalParse {
  if (value === null) return { ok: false, reason: 'bad-format' };
  return value < min || value > max ? { ok: false, reason: 'out-of-range' } : { ok: true, value };
}

/**
 * Parse a MHz decimal with up to 6 fraction digits into an exact integer Hz.
 * Zero is representable; callers decide whether it is valid (a zero offset
 * normalises to null, a zero frequency is out of range).
 */
export function parseMhzToHz(raw: string, maxHz: number, decimalComma: boolean): DecimalParse {
  return inRange(parseDecimal(raw, 6, decimalComma), 0, maxHz);
}

/** Parse a tone decimal with up to 2 fraction digits into exact centi-Hz. */
export function parseToneToCentiHz(raw: string, min: number, max: number, decimalComma: boolean): DecimalParse {
  return inRange(parseDecimal(raw, 2, decimalComma), min, max);
}

/** Format integer Hz as MHz with exactly 6 decimals, without float error. */
export function formatMhz(hz: number): string {
  const whole = Math.trunc(hz / 1_000_000);
  return `${whole}.${String(hz - whole * 1_000_000).padStart(6, '0')}`;
}

/** Format integer centi-Hz with one decimal, or two when the second is non-zero. */
export function formatToneCentiHz(centiHz: number): string {
  const whole = Math.trunc(centiHz / 100);
  const fraction = centiHz - whole * 100;
  if (fraction % 10 === 0) return `${whole}.${fraction / 10}`;
  return `${whole}.${String(fraction).padStart(2, '0')}`;
}
