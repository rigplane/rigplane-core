import { describe, expect, it } from 'vitest';
import {
  localExtensionRectsOverlap,
  placeLocalExtensionClear,
  type LocalExtensionRect,
} from '../dock-layout';

const place = (
  size: { width: number; height: number },
  viewport: { width: number; height: number },
  keepClear: LocalExtensionRect[],
  others: LocalExtensionRect[] = [],
) => {
  const position = placeLocalExtensionClear(size, viewport, keepClear, others);
  return position && { ...position, ...size };
};

describe('placeLocalExtensionClear (MOR-6412)', () => {
  const size = { width: 560, height: 600 };

  it.each([
    { viewport: { width: 1600, height: 900 }, button: { x: 1380, y: 700, width: 200, height: 32 } },
    { viewport: { width: 1280, height: 800 }, button: { x: 1060, y: 600, width: 200, height: 32 } },
  ])('stays inside $viewport.width x $viewport.height and off the button', ({ viewport, button }) => {
    const rect = place(size, viewport, [button])!;
    expect(localExtensionRectsOverlap(rect, button)).toBe(false);
    expect(rect.x).toBeGreaterThanOrEqual(0);
    expect(rect.y).toBeGreaterThanOrEqual(0);
    expect(rect.x + rect.width).toBeLessThanOrEqual(viewport.width);
    expect(rect.y + rect.height).toBeLessThanOrEqual(viewport.height);
  });

  it('keeps the bottom-right place when nothing is in the way', () => {
    expect(placeLocalExtensionClear(size, { width: 1600, height: 900 }, [])).toEqual({ x: 1028, y: 288 });
  });

  it('avoids another window when there is room for both', () => {
    const button = { x: 1380, y: 700, width: 200, height: 32 };
    const other = { x: 812, y: 288, width: 560, height: 600 };
    const rect = place(size, { width: 1600, height: 900 }, [button], [other])!;
    expect(localExtensionRectsOverlap(rect, button)).toBe(false);
    expect(localExtensionRectsOverlap(rect, other)).toBe(false);
  });

  it('returns null when no place clears the button', () => {
    expect(placeLocalExtensionClear(
      { width: 560, height: 366 }, { width: 800, height: 390 }, [{ x: 380, y: 180, width: 60, height: 44 }],
    )).toBeNull();
  });
});
