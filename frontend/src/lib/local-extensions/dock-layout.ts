export const LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY = 'rigplane:local-extension-dock-layout:v2';
/** v1 stored the dock mode only; it is still read (never written) so no choice is lost. */
export const LOCAL_EXTENSION_DOCK_LAYOUT_LEGACY_STORAGE_KEY =
  'rigplane:local-extension-dock-layout:v1';
export const LOCAL_EXTENSION_DOCK_LAYOUT_VERSION = 2;

/** Width of a floating panel and the height of its header, used to keep the header reachable. */
export const LOCAL_EXTENSION_FLOATING_WIDTH = 420;
export const LOCAL_EXTENSION_HEADER_HEIGHT = 40;

/** Smallest floating-panel size that stays usable (title, a few content rows, input). */
export const LOCAL_EXTENSION_MIN_WIDTH = 320;
export const LOCAL_EXTENSION_MIN_HEIGHT = 260;

/** First-open size on a large window, clamped to the available host area below. */
export const LOCAL_EXTENSION_DEFAULT_WIDTH = 560;
export const LOCAL_EXTENSION_DEFAULT_HEIGHT = 600;

export type LocalExtensionDockMode =
  | 'floating'
  | 'dock-bottom'
  | 'dock-right'
  | 'dock-left'
  | 'collapsed';

/** Top-left corner of a floating panel, in px inside the host area (below the app chrome). */
export interface LocalExtensionFloatingPosition {
  x: number;
  y: number;
}

export interface LocalExtensionViewport {
  width: number;
  height: number;
}

/** Width and height of a floating panel, in px inside the host area. */
export interface LocalExtensionFloatingSize {
  width: number;
  height: number;
}

export type LocalExtensionRect = LocalExtensionFloatingPosition & LocalExtensionFloatingSize;

export interface LocalExtensionDockPlacement {
  mode: LocalExtensionDockMode;
  /** Present only after the user dragged the panel; absent means the default stack place. */
  position?: LocalExtensionFloatingPosition;
  /** Present only after the user resized the panel; absent means the default size. */
  size?: LocalExtensionFloatingSize;
}

export interface LocalExtensionDockLayoutState {
  version: typeof LOCAL_EXTENSION_DOCK_LAYOUT_VERSION;
  extensions: Record<string, LocalExtensionDockPlacement>;
}

export type LocalExtensionDockStorage = Pick<Storage, 'getItem' | 'setItem'> | null | undefined;

export const DEFAULT_LOCAL_EXTENSION_DOCK_MODE: LocalExtensionDockMode = 'floating';

const SUPPORTED_DOCK_MODES = new Set<LocalExtensionDockMode>([
  'floating',
  'dock-bottom',
  'dock-right',
  'dock-left',
  'collapsed',
]);

function asObject(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null;
}

function createDefaultState(): LocalExtensionDockLayoutState {
  return {
    version: LOCAL_EXTENSION_DOCK_LAYOUT_VERSION,
    extensions: {},
  };
}

function defaultStorage(): Storage | null {
  try {
    return globalThis.localStorage ?? null;
  } catch {
    return null;
  }
}

function parsePosition(value: unknown): LocalExtensionFloatingPosition | undefined {
  const raw = asObject(value);
  if (!raw || !Number.isFinite(raw.x) || !Number.isFinite(raw.y)) {
    return undefined;
  }
  return { x: Math.round(raw.x as number), y: Math.round(raw.y as number) };
}

function parseSize(value: unknown): LocalExtensionFloatingSize | undefined {
  const raw = asObject(value);
  if (!raw || !Number.isFinite(raw.width) || !Number.isFinite(raw.height)) {
    return undefined;
  }
  const width = Math.round(raw.width as number);
  const height = Math.round(raw.height as number);
  if (width <= 0 || height <= 0) {
    return undefined;
  }
  return { width, height };
}

/**
 * Keep a floating panel inside the viewport: fully inside horizontally, and
 * vertically at least its header, so the header can always be grabbed again.
 */
export function clampLocalExtensionPosition(
  position: LocalExtensionFloatingPosition,
  viewport: LocalExtensionViewport,
  panelWidth: number = LOCAL_EXTENSION_FLOATING_WIDTH,
): LocalExtensionFloatingPosition {
  const width = Math.min(panelWidth, viewport.width);
  const maxX = Math.max(0, viewport.width - width);
  const maxY = Math.max(0, viewport.height - LOCAL_EXTENSION_HEADER_HEIGHT);
  return {
    x: Math.round(Math.min(Math.max(position.x, 0), maxX)),
    y: Math.round(Math.min(Math.max(position.y, 0), maxY)),
  };
}

/** Keep a floating-panel size usable and inside the host area. */
export function clampLocalExtensionSize(
  size: LocalExtensionFloatingSize,
  viewport: LocalExtensionViewport,
): LocalExtensionFloatingSize {
  const maxWidth = Math.max(LOCAL_EXTENSION_MIN_WIDTH, viewport.width - 24);
  const maxHeight = Math.max(LOCAL_EXTENSION_MIN_HEIGHT, viewport.height - 24);
  return {
    width: Math.round(Math.min(Math.max(size.width, LOCAL_EXTENSION_MIN_WIDTH), maxWidth)),
    height: Math.round(Math.min(Math.max(size.height, LOCAL_EXTENSION_MIN_HEIGHT), maxHeight)),
  };
}

/**
 * First-open size: the panel's declared preference when it fits, otherwise a
 * roomier-than-before default, always clamped to the available host area.
 */
export function defaultLocalExtensionSize(
  viewport: LocalExtensionViewport,
  preferred?: LocalExtensionFloatingSize | null,
): LocalExtensionFloatingSize {
  const size = preferred && Number.isFinite(preferred.width) && Number.isFinite(preferred.height)
    && preferred.width > 0 && preferred.height > 0
    ? { width: Math.round(preferred.width), height: Math.round(preferred.height) }
    : { width: LOCAL_EXTENSION_DEFAULT_WIDTH, height: LOCAL_EXTENSION_DEFAULT_HEIGHT };
  return clampLocalExtensionSize(size, viewport);
}

/** Margin to the host-area edge (the default stack's) and gap to whatever a panel is placed beside. */
const PLACE_MARGIN = 12;
const PLACE_GAP = 8;

function overlapArea(a: LocalExtensionRect, b: LocalExtensionRect): number {
  return Math.max(0, Math.min(a.x + a.width, b.x + b.width) - Math.max(a.x, b.x))
    * Math.max(0, Math.min(a.y + a.height, b.y + b.height) - Math.max(a.y, b.y));
}

export function localExtensionRectsOverlap(a: LocalExtensionRect, b: LocalExtensionRect): boolean {
  return overlapArea(a, b) > 0;
}

/**
 * Place for a panel nobody has moved: fully inside the host area and clear of
 * every `keepClear` rectangle, covering `others` as little as possible, then
 * closest to the default bottom-right place. Null when no place is clear.
 */
export function placeLocalExtensionClear(
  size: LocalExtensionFloatingSize,
  viewport: LocalExtensionViewport,
  keepClear: LocalExtensionRect[],
  others: LocalExtensionRect[] = [],
): LocalExtensionFloatingPosition | null {
  const right = viewport.width - PLACE_MARGIN - size.width;
  const bottom = viewport.height - PLACE_MARGIN - size.height;
  const beside = [...keepClear, ...others];
  const xs = [right, PLACE_MARGIN,
    ...beside.flatMap((rect) => [rect.x - PLACE_GAP - size.width, rect.x + rect.width + PLACE_GAP])];
  const ys = [bottom, PLACE_MARGIN,
    ...beside.flatMap((rect) => [rect.y - PLACE_GAP - size.height, rect.y + rect.height + PLACE_GAP])];

  let best: { position: LocalExtensionFloatingPosition; covered: number; distance: number } | null = null;
  for (const x of xs) {
    for (const y of ys) {
      const rect = { x, y, ...size };
      if (x < PLACE_MARGIN || x > right || y < PLACE_MARGIN || y > bottom
        || keepClear.some((other) => localExtensionRectsOverlap(rect, other))) {
        continue;
      }
      const covered = others.reduce((sum, other) => sum + overlapArea(rect, other), 0);
      const distance = right - x + bottom - y;
      if (!best || covered < best.covered || (covered === best.covered && distance < best.distance)) {
        best = { position: { x: Math.round(x), y: Math.round(y) }, covered, distance };
      }
    }
  }
  return best?.position ?? null;
}

export function isLocalExtensionDockMode(value: unknown): value is LocalExtensionDockMode {
  return typeof value === 'string' && SUPPORTED_DOCK_MODES.has(value as LocalExtensionDockMode);
}

export function normalizeLocalExtensionDockLayout(
  value: unknown,
): LocalExtensionDockLayoutState {
  const source = asObject(value);
  if (!source || (source.version !== 1 && source.version !== LOCAL_EXTENSION_DOCK_LAYOUT_VERSION)) {
    return createDefaultState();
  }

  const rawExtensions = asObject(source.extensions);
  if (!rawExtensions) {
    return createDefaultState();
  }

  const extensions: Record<string, LocalExtensionDockPlacement> = {};
  for (const [id, rawPlacement] of Object.entries(rawExtensions)) {
    const placement = asObject(rawPlacement);
    if (id.trim() === '' || !placement || !isLocalExtensionDockMode(placement.mode)) {
      continue;
    }
    const position = parsePosition(placement.position);
    const size = parseSize(placement.size);
    const kept: LocalExtensionDockPlacement = { mode: placement.mode };
    if (position) kept.position = position;
    if (size) kept.size = size;
    extensions[id] = kept;
  }

  return {
    version: LOCAL_EXTENSION_DOCK_LAYOUT_VERSION,
    extensions,
  };
}

export function loadLocalExtensionDockLayout(
  storage: LocalExtensionDockStorage = defaultStorage(),
): LocalExtensionDockLayoutState {
  if (!storage) {
    return createDefaultState();
  }

  try {
    const item = storage.getItem(LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY)
      ?? storage.getItem(LOCAL_EXTENSION_DOCK_LAYOUT_LEGACY_STORAGE_KEY);
    return item ? normalizeLocalExtensionDockLayout(JSON.parse(item)) : createDefaultState();
  } catch {
    return createDefaultState();
  }
}

export function saveLocalExtensionDockLayout(
  state: LocalExtensionDockLayoutState,
  storage: LocalExtensionDockStorage = defaultStorage(),
): void {
  if (!storage) {
    return;
  }

  try {
    storage.setItem(
      LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY,
      JSON.stringify(normalizeLocalExtensionDockLayout(state)),
    );
  } catch {
    // localStorage can be unavailable or quota-limited; layout persistence is best-effort.
  }
}

export function getLocalExtensionDockMode(
  state: LocalExtensionDockLayoutState,
  id: string,
): LocalExtensionDockMode {
  return state.extensions[id]?.mode ?? DEFAULT_LOCAL_EXTENSION_DOCK_MODE;
}

export function setLocalExtensionDockMode(
  state: LocalExtensionDockLayoutState,
  id: string,
  mode: LocalExtensionDockMode,
): LocalExtensionDockLayoutState {
  if (id.trim() === '' || !isLocalExtensionDockMode(mode)) {
    return normalizeLocalExtensionDockLayout(state);
  }
  const current = normalizeLocalExtensionDockLayout(state).extensions;

  return {
    version: LOCAL_EXTENSION_DOCK_LAYOUT_VERSION,
    extensions: {
      ...current,
      [id]: { ...current[id], mode },
    },
  };
}

export function getLocalExtensionPosition(
  state: LocalExtensionDockLayoutState,
  id: string,
): LocalExtensionFloatingPosition | undefined {
  return state.extensions[id]?.position;
}

/** Store (or, with null, forget) where the user dragged a floating panel. */
export function setLocalExtensionPosition(
  state: LocalExtensionDockLayoutState,
  id: string,
  position: LocalExtensionFloatingPosition | null,
): LocalExtensionDockLayoutState {
  const current = normalizeLocalExtensionDockLayout(state).extensions;
  if (id.trim() === '') {
    return { version: LOCAL_EXTENSION_DOCK_LAYOUT_VERSION, extensions: current };
  }
  const mode = current[id]?.mode ?? DEFAULT_LOCAL_EXTENSION_DOCK_MODE;
  const size = current[id]?.size;
  const placement: LocalExtensionDockPlacement = { mode };
  if (size) placement.size = size;
  if (position && Number.isFinite(position.x) && Number.isFinite(position.y)) {
    placement.position = { x: Math.round(position.x), y: Math.round(position.y) };
  }
  return {
    version: LOCAL_EXTENSION_DOCK_LAYOUT_VERSION,
    extensions: { ...current, [id]: placement },
  };
}

export function getLocalExtensionSize(
  state: LocalExtensionDockLayoutState,
  id: string,
): LocalExtensionFloatingSize | undefined {
  return state.extensions[id]?.size;
}

/** Store (or, with null, forget) the size the user gave a floating panel. */
export function setLocalExtensionSize(
  state: LocalExtensionDockLayoutState,
  id: string,
  size: LocalExtensionFloatingSize | null,
): LocalExtensionDockLayoutState {
  const current = normalizeLocalExtensionDockLayout(state).extensions;
  if (id.trim() === '') {
    return { version: LOCAL_EXTENSION_DOCK_LAYOUT_VERSION, extensions: current };
  }
  const mode = current[id]?.mode ?? DEFAULT_LOCAL_EXTENSION_DOCK_MODE;
  const position = current[id]?.position;
  const placement: LocalExtensionDockPlacement = { mode };
  if (position) placement.position = position;
  if (size && Number.isFinite(size.width) && Number.isFinite(size.height)
    && size.width > 0 && size.height > 0) {
    placement.size = { width: Math.round(size.width), height: Math.round(size.height) };
  }
  return {
    version: LOCAL_EXTENSION_DOCK_LAYOUT_VERSION,
    extensions: { ...current, [id]: placement },
  };
}
