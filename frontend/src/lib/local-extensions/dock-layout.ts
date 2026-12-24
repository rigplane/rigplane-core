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

/** A side a panel can attach to; 'floating' and 'collapsed' are not dock sides. */
export type LocalExtensionDockSide = 'dock-bottom' | 'dock-right' | 'dock-left';

export function isLocalExtensionDockSide(mode: LocalExtensionDockMode): mode is LocalExtensionDockSide {
  return mode === 'dock-left' || mode === 'dock-right' || mode === 'dock-bottom';
}

/** Draggable panel edges and corners; a corner combines its two edges. */
export type LocalExtensionResizeEdge = 'n' | 's' | 'e' | 'w' | 'ne' | 'nw' | 'se' | 'sw';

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

export interface LocalExtensionDockPlacement {
  mode: LocalExtensionDockMode;
  /** Open mode Restore returns to; stored only while collapsed. Absent on older records. */
  lastOpenMode?: LocalExtensionDockMode;
  /** Present only after the user dragged the panel; absent means the default stack place. */
  position?: LocalExtensionFloatingPosition;
  /** Present only after the user resized the panel; absent means the default size. */
  size?: LocalExtensionFloatingSize;
  /**
   * Per dock side: the thickness, span and offset the user gave the panel.
   * Absent sides keep their default share of the side.
   */
  dock?: Partial<Record<LocalExtensionDockSide, LocalExtensionDockGeometry>>;
}

/**
 * Stored geometry of a docked panel: the thickness across its side (width for
 * side docks, height for the bottom dock), the span along the side, and the
 * span's offset from the side's start, in px inside the host area.
 */
export interface LocalExtensionDockGeometry {
  cross: number;
  main: number;
  offset: number;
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

function parseDockGeometry(value: unknown): LocalExtensionDockGeometry | undefined {
  const raw = asObject(value);
  if (!raw || !Number.isFinite(raw.cross) || !Number.isFinite(raw.main) || !Number.isFinite(raw.offset)) {
    return undefined;
  }
  const cross = Math.round(raw.cross as number);
  const main = Math.round(raw.main as number);
  const offset = Math.round(raw.offset as number);
  if (cross <= 0 || main <= 0 || offset < 0) {
    return undefined;
  }
  return { cross, main, offset };
}

const DOCK_SIDES: readonly LocalExtensionDockSide[] = ['dock-left', 'dock-right', 'dock-bottom'];

function parseDock(value: unknown): Partial<Record<LocalExtensionDockSide, LocalExtensionDockGeometry>> | undefined {
  const raw = asObject(value);
  if (!raw) {
    return undefined;
  }
  const dock: Partial<Record<LocalExtensionDockSide, LocalExtensionDockGeometry>> = {};
  for (const side of DOCK_SIDES) {
    const geometry = parseDockGeometry(raw[side]);
    if (geometry) {
      dock[side] = geometry;
    }
  }
  return Object.keys(dock).length > 0 ? dock : undefined;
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
    const dock = parseDock(placement.dock);
    const kept: LocalExtensionDockPlacement = { mode: placement.mode };
    if (isLocalExtensionDockMode(placement.lastOpenMode) && placement.lastOpenMode !== 'collapsed') {
      kept.lastOpenMode = placement.lastOpenMode;
    }
    if (position) kept.position = position;
    if (size) kept.size = size;
    if (dock) kept.dock = dock;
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
  const placement: LocalExtensionDockPlacement = {
    ...current[id],
    mode: current[id]?.mode ?? DEFAULT_LOCAL_EXTENSION_DOCK_MODE,
  };
  delete placement.position;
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
  const placement: LocalExtensionDockPlacement = {
    ...current[id],
    mode: current[id]?.mode ?? DEFAULT_LOCAL_EXTENSION_DOCK_MODE,
  };
  delete placement.size;
  if (size && Number.isFinite(size.width) && Number.isFinite(size.height)
    && size.width > 0 && size.height > 0) {
    placement.size = { width: Math.round(size.width), height: Math.round(size.height) };
  }
  return {
    version: LOCAL_EXTENSION_DOCK_LAYOUT_VERSION,
    extensions: { ...current, [id]: placement },
  };
}

export function getLocalExtensionDockGeometry(
  state: LocalExtensionDockLayoutState,
  id: string,
  side: LocalExtensionDockSide,
): LocalExtensionDockGeometry | undefined {
  return state.extensions[id]?.dock?.[side];
}

/** Store (or, with null, forget) the geometry the user gave a docked panel on one side. */
export function setLocalExtensionDockGeometry(
  state: LocalExtensionDockLayoutState,
  id: string,
  side: LocalExtensionDockSide,
  geometry: LocalExtensionDockGeometry | null,
): LocalExtensionDockLayoutState {
  const current = normalizeLocalExtensionDockLayout(state).extensions;
  if (id.trim() === '' || !DOCK_SIDES.includes(side)) {
    return { version: LOCAL_EXTENSION_DOCK_LAYOUT_VERSION, extensions: current };
  }
  const placement: LocalExtensionDockPlacement = {
    ...current[id],
    mode: current[id]?.mode ?? DEFAULT_LOCAL_EXTENSION_DOCK_MODE,
  };
  const dock = { ...placement.dock };
  const parsed = geometry ? parseDockGeometry(geometry) : undefined;
  if (parsed) {
    dock[side] = parsed;
  } else {
    delete dock[side];
  }
  if (Object.keys(dock).length > 0) {
    placement.dock = dock;
  } else {
    delete placement.dock;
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
/** Smallest docked-panel thickness and span that stay usable (header plus content rows). */
export const LOCAL_EXTENSION_DOCK_MIN_CROSS = 180;
export const LOCAL_EXTENSION_DOCK_MIN_MAIN = 120;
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
  /** Stored geometry for the panel's current dock mode; absent means the default share. */
  dockGeometry?: LocalExtensionDockGeometry;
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
 * panels share their side in input order; a stored dock geometry sets a panel's
 * thickness, span and place along its side, clamped so the panel stays visible
 * and never covers a neighbour. Floating panels keep a dragged position or
 * cascade from the bottom right; a narrow viewport stacks every open panel in
 * the full-width bottom sheet.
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
    const width = Math.max(0, viewport.width - 2 * LOCAL_EXTENSION_SHEET_MARGIN);
    const total = Math.max(0, Math.min(420, Math.round(0.52 * viewport.height),
      viewport.height - 2 * LOCAL_EXTENSION_SHEET_MARGIN));
    const gaps = LOCAL_EXTENSION_LAYOUT_GAP * (open.length - 1);
    // At least 180px each while that fits; never more than the host holds, so
    // the first panel's header stays on screen.
    const share = open.length > 0
      ? Math.min(
        Math.max(Math.min(180, total), Math.floor((total - gaps) / open.length)),
        Math.max(0, Math.floor((viewport.height - 2 * LOCAL_EXTENSION_SHEET_MARGIN - gaps) / open.length)),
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
  const bottomHeight = dockedBottom.length > 0
    ? Math.max(...dockedBottom.map((panel) => dockBottomCross(panel, viewport)))
    : 0;
  const sideHeight = viewport.height - 2 * LOCAL_EXTENSION_LAYOUT_MARGIN
    - (dockedBottom.length > 0 ? bottomHeight + LOCAL_EXTENSION_LAYOUT_GAP : 0);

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
    const columnWidth = Math.max(...docked.map((panel) => dockSideCross(panel, viewport)));
    if (side === 'dock-left') free.left += columnWidth + LOCAL_EXTENSION_LAYOUT_GAP;
    else free.right -= columnWidth + LOCAL_EXTENSION_LAYOUT_GAP;
    const spans = layoutDockedSpans(docked, sideHeight);
    for (const panel of docked) {
      const width = dockSideCross(panel, viewport);
      const span = spans.get(panel.id) ?? { offset: 0, main: 0 };
      rects[panel.id] = {
        x: side === 'dock-left'
          ? LOCAL_EXTENSION_LAYOUT_MARGIN
          : viewport.width - LOCAL_EXTENSION_LAYOUT_MARGIN - width,
        y: LOCAL_EXTENSION_LAYOUT_MARGIN + span.offset,
        width,
        height: span.main,
      };
    }
  }

  if (dockedBottom.length > 0) {
    const extent = viewport.width - 2 * LOCAL_EXTENSION_LAYOUT_MARGIN;
    const spans = layoutDockedSpans(dockedBottom, extent);
    for (const panel of dockedBottom) {
      const height = dockBottomCross(panel, viewport);
      const span = spans.get(panel.id) ?? { offset: 0, main: 0 };
      rects[panel.id] = {
        x: LOCAL_EXTENSION_LAYOUT_MARGIN + span.offset,
        y: viewport.height - LOCAL_EXTENSION_LAYOUT_MARGIN - height,
        width: span.main,
        height,
      };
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

function clampDockCross(cross: number, limit: number): number {
  const max = Math.max(0, limit);
  return Math.min(Math.max(cross, Math.min(LOCAL_EXTENSION_DOCK_MIN_CROSS, max)), max);
}

/** A panel's thickness across its side: the stored value, else the default share. */
function dockSideCross(panel: LocalExtensionLayoutPanel, viewport: LocalExtensionViewport): number {
  const fallback = Math.min(LOCAL_EXTENSION_DOCK_SIDE_MAX_WIDTH,
    Math.round(LOCAL_EXTENSION_DOCK_SIDE_WIDTH_RATIO * viewport.width),
    Math.max(0, viewport.width - 2 * LOCAL_EXTENSION_LAYOUT_MARGIN));
  return panel.dockGeometry
    ? clampDockCross(panel.dockGeometry.cross, viewport.width - 2 * LOCAL_EXTENSION_LAYOUT_MARGIN)
    : fallback;
}

function dockBottomCross(panel: LocalExtensionLayoutPanel, viewport: LocalExtensionViewport): number {
  const fallback = Math.min(LOCAL_EXTENSION_DOCK_BOTTOM_MAX_HEIGHT,
    Math.round(LOCAL_EXTENSION_DOCK_BOTTOM_HEIGHT_RATIO * viewport.height),
    Math.max(0, viewport.height - 2 * LOCAL_EXTENSION_LAYOUT_MARGIN));
  return panel.dockGeometry
    ? clampDockCross(panel.dockGeometry.cross, viewport.height - 2 * LOCAL_EXTENSION_LAYOUT_MARGIN)
    : fallback;
}

/**
 * Spans along one dock side in side coordinates (0 at the side's start). Stored
 * spans are clamped into the side and slide past their neighbours; panels
 * without a stored span share the intervals the stored ones leave.
 */
function layoutDockedSpans(
  panels: LocalExtensionLayoutPanel[],
  extent: number,
): Map<string, { offset: number; main: number }> {
  const spans = new Map<string, { offset: number; main: number }>();
  const placed: { start: number; end: number }[] = [];
  const flex: LocalExtensionLayoutPanel[] = [];
  for (const panel of panels) {
    const geometry = panel.dockGeometry;
    if (!geometry) {
      flex.push(panel);
      continue;
    }
    const main = Math.min(Math.max(geometry.main, Math.min(LOCAL_EXTENSION_DOCK_MIN_MAIN, extent)), extent);
    let start = Math.min(Math.max(geometry.offset, 0), Math.max(0, extent - main));
    let end = start + main;
    for (const other of [...placed].sort((a, b) => a.start - b.start)) {
      if (start < other.end + LOCAL_EXTENSION_LAYOUT_GAP && end > other.start - LOCAL_EXTENSION_LAYOUT_GAP) {
        start = other.end + LOCAL_EXTENSION_LAYOUT_GAP;
        end = Math.min(start + main, extent);
      }
    }
    end = Math.min(end, extent);
    placed.push({ start, end });
    spans.set(panel.id, { offset: start, main: Math.max(0, end - start) });
  }
  if (flex.length > 0) {
    const intervals: { start: number; end: number }[] = [];
    let cursor = 0;
    for (const other of [...placed].sort((a, b) => a.start - b.start)) {
      if (other.start - LOCAL_EXTENSION_LAYOUT_GAP > cursor) {
        intervals.push({ start: cursor, end: other.start - LOCAL_EXTENSION_LAYOUT_GAP });
      }
      cursor = Math.max(cursor, other.end + LOCAL_EXTENSION_LAYOUT_GAP);
    }
    if (cursor < extent) {
      intervals.push({ start: cursor, end: extent });
    }
    let index = 0;
    for (let intervalIndex = 0; intervalIndex < intervals.length && index < flex.length; intervalIndex += 1) {
      const interval = intervals[intervalIndex];
      const group = Math.ceil((flex.length - index) / (intervals.length - intervalIndex));
      const share = Math.max(0, Math.floor(
        (interval.end - interval.start - LOCAL_EXTENSION_LAYOUT_GAP * (group - 1)) / group,
      ));
      let start = interval.start;
      for (let k = 0; k < group; k += 1, index += 1) {
        spans.set(flex[index].id, { offset: start, main: share });
        start += share + LOCAL_EXTENSION_LAYOUT_GAP;
      }
    }
    // An overfull side leaves nothing to share; keep a (zero-height) rect per panel.
    for (; index < flex.length; index += 1) {
      spans.set(flex[index].id, { offset: extent, main: 0 });
    }
  }
  return spans;
}

/**
 * The span a docked panel may take along its side, bounded by its neighbours
 * (in side coordinates, 0 at the side's start). Null for a panel with no side.
 */
export function dockedPanelFreeRange(
  panels: LocalExtensionLayoutPanel[],
  viewport: LocalExtensionViewport,
  id: string,
): { start: number; end: number } | null {
  const panel = panels.find((candidate) => candidate.id === id);
  if (!panel || panel.collapsed || !isLocalExtensionDockSide(panel.mode)) {
    return null;
  }
  const rects = layoutLocalExtensionPanels(panels, viewport);
  const rect = rects[id];
  if (!rect) {
    return null;
  }
  const isBottom = panel.mode === 'dock-bottom';
  const dockedBottom = panels.filter(
    (candidate) => !candidate.collapsed && candidate.mode === 'dock-bottom');
  const bottomHeight = dockedBottom.length > 0
    ? Math.max(...dockedBottom.map((candidate) => dockBottomCross(candidate, viewport)))
    : 0;
  const extent = isBottom
    ? viewport.width - 2 * LOCAL_EXTENSION_LAYOUT_MARGIN
    : viewport.height - 2 * LOCAL_EXTENSION_LAYOUT_MARGIN
      - (dockedBottom.length > 0 ? bottomHeight + LOCAL_EXTENSION_LAYOUT_GAP : 0);
  const spanOf = (candidate: LocalExtensionPanelRect): { start: number; end: number } => isBottom
    ? {
      start: candidate.x - LOCAL_EXTENSION_LAYOUT_MARGIN,
      end: candidate.x - LOCAL_EXTENSION_LAYOUT_MARGIN + candidate.width,
    }
    : {
      start: candidate.y - LOCAL_EXTENSION_LAYOUT_MARGIN,
      end: candidate.y - LOCAL_EXTENSION_LAYOUT_MARGIN + candidate.height,
    };
  const target = spanOf(rect);
  let start = 0;
  let end = Math.max(0, extent);
  for (const other of panels) {
    if (other.id === id || other.collapsed || other.mode !== panel.mode) continue;
    const otherRect = rects[other.id];
    if (!otherRect) continue;
    const span = spanOf(otherRect);
    if (span.end <= target.start) {
      start = Math.max(start, span.end + LOCAL_EXTENSION_LAYOUT_GAP);
    } else if (span.start >= target.end) {
      end = Math.min(end, span.start - LOCAL_EXTENSION_LAYOUT_GAP);
    }
  }
  return { start, end };
}

/**
 * A floating-panel resize by any edge or corner: the dragged edge follows the
 * mouse, the opposite edge stays fixed, the panel keeps its usable minimum size
 * and never crosses the viewport edge.
 */
export function resizeLocalExtensionRect(
  rect: LocalExtensionPanelRect,
  edge: LocalExtensionResizeEdge,
  dx: number,
  dy: number,
  viewport: LocalExtensionViewport,
): LocalExtensionPanelRect {
  const clampSpan = (value: number, min: number, max: number): number =>
    Math.min(Math.max(value, Math.min(min, max)), Math.max(min, max));
  let { x, y, width, height } = rect;
  if (edge.includes('e')) {
    width = clampSpan(rect.width + dx, LOCAL_EXTENSION_MIN_WIDTH, viewport.width - rect.x);
  }
  if (edge.includes('w')) {
    const right = rect.x + rect.width;
    x = clampSpan(rect.x + dx, 0, right - LOCAL_EXTENSION_MIN_WIDTH);
    width = right - x;
  }
  if (edge.includes('s')) {
    height = clampSpan(rect.height + dy, LOCAL_EXTENSION_MIN_HEIGHT, viewport.height - rect.y);
  }
  if (edge.includes('n')) {
    const bottom = rect.y + rect.height;
    y = clampSpan(rect.y + dy, 0, bottom - LOCAL_EXTENSION_MIN_HEIGHT);
    height = bottom - y;
  }
  return {
    x: Math.round(x),
    y: Math.round(y),
    width: Math.round(width),
    height: Math.round(height),
  };
}

/**
 * A docked-panel resize by the free edge or a corner of the free side: the
 * thickness grows across the side, the span grows along it and stops at the
 * neighbours (`range`, in side coordinates). The panel stays on its side.
 */
export function resizeDockedGeometry(
  mode: LocalExtensionDockSide,
  geometry: LocalExtensionDockGeometry,
  edge: LocalExtensionResizeEdge,
  dx: number,
  dy: number,
  range: { start: number; end: number },
  viewport: LocalExtensionViewport,
): LocalExtensionDockGeometry {
  const isBottom = mode === 'dock-bottom';
  let { cross, main, offset } = geometry;
  if (!isBottom
    && ((edge.includes('e') && mode === 'dock-left') || (edge.includes('w') && mode === 'dock-right'))) {
    cross += mode === 'dock-left' ? dx : -dx;
  }
  if (isBottom && edge.includes('n')) {
    cross -= dy;
  }
  cross = clampDockCross(cross,
    (isBottom ? viewport.height : viewport.width) - 2 * LOCAL_EXTENSION_LAYOUT_MARGIN);

  // Along the side: the leading edge (top/left) moves offset and span together,
  // the trailing edge (bottom/right) grows the span, both bounded by neighbours.
  const along = isBottom ? dx : dy;
  const leading = isBottom ? edge.includes('w') : edge.includes('n');
  const trailing = isBottom ? edge.includes('e') : edge.includes('s');
  if (trailing) {
    const room = Math.max(0, range.end - offset);
    main = Math.min(Math.max(main + along, Math.min(LOCAL_EXTENSION_DOCK_MIN_MAIN, room)), room);
  }
  if (leading) {
    const minMain = Math.min(LOCAL_EXTENSION_DOCK_MIN_MAIN, main);
    const next = Math.min(Math.max(offset + along, range.start), offset + main - minMain);
    main += offset - next;
    offset = next;
  }
  return { cross: Math.round(cross), main: Math.round(main), offset: Math.round(offset) };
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
