/**
 * A decimal written by a person or a file, as an exact integer: `145.5` with
 * six fraction digits is 145500000. Floating point is never involved. Null
 * when it is not one plain number with at most that many fraction digits.
 * `decimalComma` also takes one comma as the decimal point.
 */
export function parseDecimal(raw: string, fractionDigits: number, decimalComma: boolean): number | null {
  const text = decimalComma ? raw.replace(',', '.') : raw;
  const match = /^(\d+)(?:\.(\d*))?$/.exec(text);
  if (match === null) return null;
  const fraction = match[2] ?? '';
  if (fraction.length > fractionDigits) return null;
  const value = Number(match[1]) * 10 ** fractionDigits + Number(fraction.padEnd(fractionDigits, '0'));
  return Number.isSafeInteger(value) ? value : null;
}
