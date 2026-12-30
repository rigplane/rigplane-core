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
  /**
   * Host px kept clear above the sheets (MOR-6398): the phone's landscape
   * overlay bar covers the top of the host, so narrow sheets stack below it.
   * Absent means zero; wide placements ignore it and clamp in CSS instead.
   */
  topReserve?: number;
}

/** Width and height of a floating panel, in px inside the host area. */
export interface LocalExtensionFloatingSize {
  width: number;
  height: number;
}

export type LocalExtensionRect = LocalExtensionFloatingPosition & LocalExtensionFloatingSize;

export interface LocalExtensionDockPlacement {
  mode: LocalExtensionDockMode;
  /** Open mode Restore returns to; stored only while collapsed. Absent on older records. */
  lastOpenMode?: LocalExtensionDockMode;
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
    if (isLocalExtensionDockMode(placement.lastOpenMode) && placement.lastOpenMode !== 'collapsed') {
      kept.lastOpenMode = placement.lastOpenMode;
    }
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
  const previous = current[id];
  const placement: LocalExtensionDockPlacement = { ...previous, mode };
  if (mode === 'collapsed') {
    // Remember where Restore returns to; records from before MOR-6341 have no
    // memory and restore to the default floating mode.
    const restore = previous && previous.mode !== 'collapsed' ? previous.mode : previous?.lastOpenMode;
    if (restore && restore !== 'collapsed') {
      placement.lastOpenMode = restore;
    } else {
      delete placement.lastOpenMode;
    }
  } else {
    delete placement.lastOpenMode;
  }

  return {
    version: LOCAL_EXTENSION_DOCK_LAYOUT_VERSION,
    extensions: {
      ...current,
      [id]: placement,
    },
  };
}

/** Mode the Restore action returns a panel to; an open panel restores to itself. */
export function getLocalExtensionRestoreMode(
  state: LocalExtensionDockLayoutState,
  id: string,
): LocalExtensionDockMode {
  const placement = state.extensions[id];
  const restore = placement?.mode === 'collapsed' ? placement.lastOpenMode : placement?.mode;
  return restore && restore !== 'collapsed' && isLocalExtensionDockMode(restore)
    ? restore
    : DEFAULT_LOCAL_EXTENSION_DOCK_MODE;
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
  const lastOpenMode = current[id]?.lastOpenMode;
  const placement: LocalExtensionDockPlacement = { mode };
  if (lastOpenMode) placement.lastOpenMode = lastOpenMode;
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
  const lastOpenMode = current[id]?.lastOpenMode;
  const placement: LocalExtensionDockPlacement = { mode };
  if (lastOpenMode) placement.lastOpenMode = lastOpenMode;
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

/** Host-area margin and inter-panel gap used by every placement branch. */
export const LOCAL_EXTENSION_LAYOUT_MARGIN = 12;
export const LOCAL_EXTENSION_LAYOUT_GAP = 8;
/** At or below this host width panels form a full-width bottom sheet; free placement is off. */
export const LOCAL_EXTENSION_SHEET_MAX_WIDTH = 760;
const LOCAL_EXTENSION_SHEET_MARGIN = 8;
const LOCAL_EXTENSION_DOCK_SIDE_MAX_WIDTH = 440;
const LOCAL_EXTENSION_DOCK_SIDE_WIDTH_RATIO = 0.34;
const LOCAL_EXTENSION_DOCK_BOTTOM_MAX_HEIGHT = 360;
const LOCAL_EXTENSION_DOCK_BOTTOM_HEIGHT_RATIO = 0.45;
/** Offset between never-moved floating panels that cannot all fit apart. */
const LOCAL_EXTENSION_FLOATING_CASCADE_STEP = LOCAL_EXTENSION_HEADER_HEIGHT;

/** One panel as the placement function sees it. */
export interface LocalExtensionLayoutPanel {
  id: string;
  /** Mode to lay out in; a collapsed panel passes the mode it restores to. */
  mode: LocalExtensionDockMode;
  /** A collapsed panel stays laid out alone (hidden) so its content keeps its size. */
  collapsed?: boolean;
  position?: LocalExtensionFloatingPosition;
  size?: LocalExtensionFloatingSize;
  preferredSize?: LocalExtensionFloatingSize | null;
}

/** Rectangle of one panel in px inside the host area (below the app chrome). */
export interface LocalExtensionPanelRect {
  x: number;
  y: number;
  width: number;
  height: number;
}

/**
 * Pure placement: one rectangle per panel id inside the host area. Docked
 * panels share their side in input order; floating panels keep a dragged
 * position or cascade from the bottom right; a narrow viewport stacks every
 * open panel in the full-width bottom sheet (MOR-6343 adds per-mode sizes);
 * the sheets stack in the area below `viewport.topReserve` (MOR-6398).
 */
export function layoutLocalExtensionPanels(
  panels: LocalExtensionLayoutPanel[],
  viewport: LocalExtensionViewport,
): Record<string, LocalExtensionPanelRect> {
  const rects: Record<string, LocalExtensionPanelRect> = {};
  const open = panels.filter((panel) => !panel.collapsed && panel.mode !== 'collapsed');
  // A collapsed panel keeps the rect Restore will give it, so nothing inside it
  // is resized (and its scroll place survives).
  for (const panel of panels.filter((candidate) => candidate.collapsed || candidate.mode === 'collapsed')) {
    const mode = panel.mode === 'collapsed' ? DEFAULT_LOCAL_EXTENSION_DOCK_MODE : panel.mode;
    const restored = panels.flatMap((candidate) => {
      if (candidate === panel) return [{ ...panel, mode, collapsed: false }];
      return open.includes(candidate) ? [candidate] : [];
    });
    rects[panel.id] = layoutLocalExtensionPanels(restored, viewport)[panel.id];
  }

  if (viewport.width <= LOCAL_EXTENSION_SHEET_MAX_WIDTH) {
    // The host reaches behind the landscape overlay bar: stack the sheets in
    // the area below it, so no sheet starts over PTT or UNKEY (MOR-6398).
    const topReserve = Math.max(0, Math.min(viewport.topReserve ?? 0, viewport.height));
    const span = viewport.height - topReserve;
    const width = Math.max(0, viewport.width - 2 * LOCAL_EXTENSION_SHEET_MARGIN);
    const total = Math.max(0, Math.min(420, Math.round(0.52 * span),
      span - 2 * LOCAL_EXTENSION_SHEET_MARGIN));
    const gaps = LOCAL_EXTENSION_LAYOUT_GAP * (open.length - 1);
    // At least 180px each while that fits; never more than the host holds, so
    // the first panel's header stays on screen.
    const share = open.length > 0
      ? Math.min(
        Math.max(Math.min(180, total), Math.floor((total - gaps) / open.length)),
        Math.max(0, Math.floor((span - 2 * LOCAL_EXTENSION_SHEET_MARGIN - gaps) / open.length)),
      )
      : 0;
    let y = viewport.height - LOCAL_EXTENSION_SHEET_MARGIN;
    for (const panel of [...open].reverse()) {
      y -= share;
      rects[panel.id] = { x: LOCAL_EXTENSION_SHEET_MARGIN, y, width, height: share };
      y -= LOCAL_EXTENSION_LAYOUT_GAP;
    }
    return rects;
  }

  // The bottom dock takes its height first, so no side column runs under it.
  const dockedBottom = open.filter((panel) => panel.mode === 'dock-bottom');
  const bottomHeight = Math.min(LOCAL_EXTENSION_DOCK_BOTTOM_MAX_HEIGHT,
    Math.round(LOCAL_EXTENSION_DOCK_BOTTOM_HEIGHT_RATIO * viewport.height),
    Math.max(0, viewport.height - 2 * LOCAL_EXTENSION_LAYOUT_MARGIN));
  const sideHeight = viewport.height - 2 * LOCAL_EXTENSION_LAYOUT_MARGIN
    - (dockedBottom.length > 0 ? bottomHeight + LOCAL_EXTENSION_LAYOUT_GAP : 0);

  const width = Math.min(LOCAL_EXTENSION_DOCK_SIDE_MAX_WIDTH,
    Math.round(LOCAL_EXTENSION_DOCK_SIDE_WIDTH_RATIO * viewport.width),
    Math.max(0, viewport.width - 2 * LOCAL_EXTENSION_LAYOUT_MARGIN));
  // Never-moved floating panels start in the area the docks leave free.
  const free = {
    right: viewport.width - LOCAL_EXTENSION_LAYOUT_MARGIN,
    bottom: viewport.height - LOCAL_EXTENSION_LAYOUT_MARGIN
      - (dockedBottom.length > 0 ? bottomHeight + LOCAL_EXTENSION_LAYOUT_GAP : 0),
    left: LOCAL_EXTENSION_LAYOUT_MARGIN,
  };

  for (const side of ['dock-left', 'dock-right'] as const) {
    const docked = open.filter((panel) => panel.mode === side);
    if (docked.length === 0) continue;
    if (side === 'dock-left') free.left += width + LOCAL_EXTENSION_LAYOUT_GAP;
    else free.right -= width + LOCAL_EXTENSION_LAYOUT_GAP;
    const x = side === 'dock-left' ? LOCAL_EXTENSION_LAYOUT_MARGIN
      : viewport.width - LOCAL_EXTENSION_LAYOUT_MARGIN - width;
    const share = Math.max(0,
      Math.floor((sideHeight - LOCAL_EXTENSION_LAYOUT_GAP * (docked.length - 1)) / docked.length));
    let y = LOCAL_EXTENSION_LAYOUT_MARGIN;
    for (const panel of docked) {
      rects[panel.id] = { x, y, width, height: share };
      y += share + LOCAL_EXTENSION_LAYOUT_GAP;
    }
  }

  if (dockedBottom.length > 0) {
    const height = bottomHeight;
    const y = viewport.height - LOCAL_EXTENSION_LAYOUT_MARGIN - height;
    const total = viewport.width - 2 * LOCAL_EXTENSION_LAYOUT_MARGIN;
    const share = Math.floor((total - LOCAL_EXTENSION_LAYOUT_GAP * (dockedBottom.length - 1)) / dockedBottom.length);
    let x = LOCAL_EXTENSION_LAYOUT_MARGIN;
    for (const panel of dockedBottom) {
      rects[panel.id] = { x, y, width: share, height };
      x += share + LOCAL_EXTENSION_LAYOUT_GAP;
    }
  }

  const floating = open.filter((panel) => panel.mode === 'floating');
  const unmoved = floating.filter((panel) => !panel.position);
  // The usable minimum size never pushes a panel out of a very small window.
  const floatingSize = (panel: LocalExtensionLayoutPanel): LocalExtensionFloatingSize => {
    const size = panel.size
      ? clampLocalExtensionSize(panel.size, viewport)
      : defaultLocalExtensionSize(viewport, panel.preferredSize);
    return {
      width: Math.min(size.width, Math.max(0, viewport.width - 2 * LOCAL_EXTENSION_LAYOUT_MARGIN)),
      height: Math.min(size.height, Math.max(0, viewport.height - 2 * LOCAL_EXTENSION_LAYOUT_MARGIN)),
    };
  };
  for (const panel of floating) {
    const size = floatingSize(panel);
    if (!panel.position) continue;
    rects[panel.id] = { ...clampLocalExtensionPosition(panel.position, viewport, size.width), ...size };
  }
  const sizes = unmoved.map(floatingSize);
  const apart = placeApart(sizes, free);
  unmoved.forEach((panel, index) => {
    const size = sizes[index];
    const offset = (unmoved.length - 1 - index) * LOCAL_EXTENSION_FLOATING_CASCADE_STEP;
    const spot = apart ? apart[index] : {
      x: Math.max(LOCAL_EXTENSION_LAYOUT_MARGIN, free.right - size.width - offset),
      y: Math.max(LOCAL_EXTENSION_LAYOUT_MARGIN, free.bottom - size.height - offset),
    };
    rects[panel.id] = { ...spot, ...size };
  });
  return rects;
}

/**
 * Top-left corners that keep panels from covering each other: upwards from the
 * bottom right of the free area, then another column to the left. Null when
 * they do not all fit.
 */
function placeApart(
  sizes: LocalExtensionFloatingSize[],
  area: { left: number; right: number; bottom: number },
): LocalExtensionFloatingPosition[] | null {
  const spots: LocalExtensionFloatingPosition[] = [];
  let right = area.right;
  let bottom = area.bottom;
  let columnWidth = 0;
  for (let index = sizes.length - 1; index >= 0; index -= 1) {
    const { width, height } = sizes[index];
    if (columnWidth > 0 && bottom - height < LOCAL_EXTENSION_LAYOUT_MARGIN) {
      right -= columnWidth + LOCAL_EXTENSION_LAYOUT_GAP;
      bottom = area.bottom;
      columnWidth = 0;
    }
    spots[index] = { x: right - width, y: bottom - height };
    bottom -= height + LOCAL_EXTENSION_LAYOUT_GAP;
    columnWidth = Math.max(columnWidth, width);
  }
  return spots.every((spot) => spot.x >= area.left && spot.y >= LOCAL_EXTENSION_LAYOUT_MARGIN)
    ? spots
    : null;
}
