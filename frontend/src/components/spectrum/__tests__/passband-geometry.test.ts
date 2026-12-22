import { describe, expect, it } from 'vitest';

import { canResizeFromRightEdge, getFilterWidthFromRightEdgeHz, getPassbandEdgesHz } from '$lib/radio/passband';
import { getPassbandGeometry } from '../passband-geometry';

describe('getPassbandGeometry', () => {
  it('converts passband width into pixels', () => {
    expect(getPassbandGeometry({ lowHz: 0, highHz: 2400 }, 12000, 600)).toEqual({
      leftPx: 300,
      rightPx: 420,
      widthPx: 120,
    });
  });

  it('moves the overlay right when IF shift is positive', () => {
    expect(getPassbandGeometry({ lowHz: 300, highHz: 2700 }, 12000, 600)).toEqual({
      leftPx: 315,
      rightPx: 435,
      widthPx: 120,
    });
  });

  it('clamps geometry to the visible span', () => {
    expect(getPassbandGeometry({ lowHz: 6000, highHz: 8400 }, 12000, 600)).toEqual({
      leftPx: 600,
      rightPx: 600,
      widthPx: 0,
    });
  });

  it('returns null for absent or empty edges', () => {
    expect(getPassbandGeometry(null, 12000, 600)).toBeNull();
    const edges = getPassbandEdgesHz('USB', 500, { kind: 'twin-pbt', innerHz: -250, outerHz: 250 });
    expect(getPassbandGeometry(edges, 12000, 600)).toBeNull();
  });

  it('returns null for zero span', () => {
    expect(getPassbandGeometry({ lowHz: 0, highHz: 2400 }, 0, 600)).toBeNull();
  });

  it('returns null for zero canvas width', () => {
    expect(getPassbandGeometry({ lowHz: 0, highHz: 2400 }, 12000, 0)).toBeNull();
  });

  it('projects the segmentline skin’s legacy RF offset', () => {
    expect(getPassbandGeometry('LSB', 2400, 300, 12000, 600)).toEqual({
      leftPx: 195, rightPx: 315, widthPx: 120,
    });
  });
});

describe('getPassbandGeometry with tunePx offset (#552)', () => {
  it('centers passband on tunePx when provided', () => {
    // USB 2400 Hz passband, 12 kHz span, 600px width, indicator at 240px (40%)
    const geo = getPassbandGeometry({ lowHz: 0, highHz: 2400 }, 12000, 600, 240);
    expect(geo).not.toBeNull();
    // USB passband is to the right of carrier: left=carrier, right=carrier+2400
    // At 600px/12000Hz = 0.05 px/Hz, 2400Hz = 120px
    expect(geo!.leftPx).toBe(240);   // carrier position
    expect(geo!.rightPx).toBe(360);  // carrier + 120px
    expect(geo!.widthPx).toBe(120);
  });

  it('defaults to center when tunePx is omitted', () => {
    const geo = getPassbandGeometry({ lowHz: 0, highHz: 2400 }, 12000, 600);
    expect(geo).not.toBeNull();
    expect(geo!.leftPx).toBe(300);   // center of 600px
    expect(geo!.rightPx).toBe(420);
  });

  it('passband follows carrier left of center in CTR+Filter mode', () => {
    // Carrier at 42% of scope (filter center offset), 100px width
    const tunePx = 42;
    const geo = getPassbandGeometry({ lowHz: 0, highHz: 2400 }, 20000, 100, tunePx);
    expect(geo).not.toBeNull();
    expect(geo!.leftPx).toBe(42);    // carrier position
    expect(geo!.rightPx).toBe(54);   // 42 + 2400/20000*100 = 42 + 12
  });

  it('LSB passband extends left from carrier', () => {
    const geo = getPassbandGeometry({ lowHz: -2400, highHz: 0 }, 12000, 600, 360);
    expect(geo).not.toBeNull();
    // LSB: passband below carrier. left=carrier-2400Hz, right=carrier
    expect(geo!.leftPx).toBe(240);   // 360 - 120px
    expect(geo!.rightPx).toBe(360);  // carrier position
  });
});

describe('getFilterWidthFromRightEdgeHz', () => {
  it('derives USB width from the dragged right edge', () => {
    expect(getFilterWidthFromRightEdgeHz('USB', 0, 2400)).toBe(2400);
  });

  it('accounts for IF shift when resizing USB passband', () => {
    expect(getFilterWidthFromRightEdgeHz('USB', 300, 2700)).toBe(2400);
  });

  it('derives symmetric AM width from the right edge', () => {
    expect(getFilterWidthFromRightEdgeHz('AM', 0, 1500)).toBe(3000);
  });

  it('derives symmetric FM width from the right edge (#1719)', () => {
    expect(getFilterWidthFromRightEdgeHz('FM', 0, 1500)).toBe(3000);
  });

  it('disables right-edge resize for LSB', () => {
    expect(canResizeFromRightEdge('LSB')).toBe(false);
    expect(getFilterWidthFromRightEdgeHz('LSB', 0, 0)).toBeNull();
  });
});
