import { getLegacyPassbandEdgesHz, type PassbandEdges } from '$lib/radio/passband';

export interface PassbandGeometry {
  leftPx: number;
  rightPx: number;
  widthPx: number;
}

function clamp(value: number, min: number, max: number): number {
  return value < min ? min : value > max ? max : value;
}

type GeometryArgs = [edges: PassbandEdges | null, spanHz: number, widthPx: number, tunePx?: number];
type LegacyGeometryArgs = [mode: string, widthHz: number, rfShiftHz: number, spanHz: number, widthPx: number, tunePx?: number];

function isLegacyGeometryArgs(args: GeometryArgs | LegacyGeometryArgs): args is LegacyGeometryArgs {
  return typeof args[0] === 'string';
}

export function getPassbandGeometry(...args: GeometryArgs | LegacyGeometryArgs): PassbandGeometry | null {
  if (isLegacyGeometryArgs(args)) {
    const [mode, widthHz, rfShiftHz, spanHz, widthPx, tunePx] = args;
    return getPassbandGeometry(getLegacyPassbandEdgesHz(mode, widthHz, rfShiftHz), spanHz, widthPx, tunePx);
  }
  const [edges, spanHz, widthPx, tunePx] = args;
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
