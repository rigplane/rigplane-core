import { describe, expect, it } from 'vitest';
import { parseDecimal } from '../decimal-input';

describe('parseDecimal', () => {
  it.each([
    ['145.5', 6, false, 145_500_000],
    ['145,5', 6, true, 145_500_000],
    ['145.', 6, false, 145_000_000],
    ['88.5', 2, true, 8_850],
    ['0', 6, false, 0],
  ])('%s with %i digits (comma: %s) is %i', (raw, digits, comma, value) => {
    expect(parseDecimal(raw, digits, comma)).toBe(value);
  });

  it.each([
    ['145,5', 6, false],
    ['1.145,5', 6, true],
    ['1,145,5', 6, true],
    ['145.1234567', 6, false],
    ['-1', 6, false],
    ['1e3', 6, false],
    ['', 6, true],
    ['99999999999999999', 6, false],
  ])('%s with %i digits (comma: %s) is refused', (raw, digits, comma) => {
    expect(parseDecimal(raw, digits, comma)).toBeNull();
  });
});
