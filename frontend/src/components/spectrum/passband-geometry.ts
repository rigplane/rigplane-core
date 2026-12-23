import type { PassbandEdges } from '$lib/radio/passband';

export interface PassbandGeometry {
  leftPx: number;
  rightPx: number;
  widthPx: number;
}

function clamp(value: number, min: number, max: number): number {
  return value < min ? min : value > max ? max : value;
}

export function getPassbandGeometry(
  edges: PassbandEdges | null, spanHz: number, widthPx: number, tunePx?: number,
): PassbandGeometry | null {
  if (!edges || edges.highHz <= edges.lowHz || spanHz <= 0 || widthPx <= 0) {
    return null;
  }

  const centerPx = tunePx ?? widthPx / 2;
  const hzToPx = widthPx / spanHz;

  const leftPx = clamp(centerPx + edges.lowHz * hzToPx, 0, widthPx);
  const rightPx = clamp(centerPx + edges.highHz * hzToPx, 0, widthPx);

  return {
    leftPx,
    rightPx,
    widthPx: Math.max(0, rightPx - leftPx),
  };
}
