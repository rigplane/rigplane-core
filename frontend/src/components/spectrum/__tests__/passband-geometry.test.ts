import { describe, expect, it } from 'vitest';

import { canResizeFromRightEdge, getFilterWidthFromLeftEdgeHz, getFilterWidthFromRightEdgeHz, getPassbandEdgesHz } from '$lib/radio/passband';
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
    const edges = getPassbandEdgesHz('USB', 2400, { kind: 'if-shift', hz: 300 });
    expect(getPassbandGeometry(edges, 12000, 600)).toEqual({
      leftPx: 330,
      rightPx: 450,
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
  it('uses tunePx as the RF origin for the USB passband', () => {
    const edges = getPassbandEdgesHz('USB', 2400, { kind: 'none' });
    expect(getPassbandGeometry(edges, 12000, 600, 240)).toEqual({
      leftPx: 255, rightPx: 375, widthPx: 120,
    });
  });

  it('defaults to center when tunePx is omitted', () => {
    const edges = getPassbandEdgesHz('USB', 2400, { kind: 'none' });
    expect(getPassbandGeometry(edges, 12000, 600)).toEqual({
      leftPx: 315, rightPx: 435, widthPx: 120,
    });
  });

  it('passband follows carrier left of center in CTR+Filter mode', () => {
    const edges = getPassbandEdgesHz('USB', 2400, { kind: 'none' });
    const geo = getPassbandGeometry(edges, 20000, 100, 42);
    expect(geo?.leftPx).toBeCloseTo(43.5);
    expect(geo?.rightPx).toBeCloseTo(55.5);
  });

  it('projects both LSB edges below the carrier', () => {
    const edges = getPassbandEdgesHz('LSB', 2400, { kind: 'none' });
    expect(getPassbandGeometry(edges, 12000, 600, 360)).toEqual({
      leftPx: 225, rightPx: 345, widthPx: 120,
    });
  });
});

describe('getFilterWidthFromRightEdgeHz', () => {
  it('derives USB width from the dragged right edge', () => {
    expect(getFilterWidthFromRightEdgeHz('USB', 0, 2700)).toBe(2400);
  });

  it('accounts for IF shift when resizing USB passband', () => {
    expect(getFilterWidthFromRightEdgeHz('USB', 300, 3000)).toBe(2400);
  });

  it('recovers the full USB width when the outline is clipped at the carrier', () => {
    const edges = getPassbandEdgesHz('USB', 3600, { kind: 'if-shift', hz: -300 });
    expect(edges?.highHz).toBe(3000);
    expect(getFilterWidthFromRightEdgeHz('USB', -300, edges!.highHz)).toBe(3600);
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

describe('getFilterWidthFromLeftEdgeHz', () => {
  it('recovers the full DATA-L width when the outline is clipped at the carrier', () => {
    const edges = getPassbandEdgesHz('DATA-L', 3600, { kind: 'if-shift', hz: -300 });
    expect(edges).toMatchObject({ lowHz: -3000, highHz: 0 });
    expect(getFilterWidthFromLeftEdgeHz('DATA-L', -300, edges!.lowHz)).toBe(3600);
  });
});
