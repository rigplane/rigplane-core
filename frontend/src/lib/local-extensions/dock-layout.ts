export const LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY = 'rigplane:local-extension-dock-layout:v2';
/** v1 stored the dock mode only; it is still read (never written) so no choice is lost. */
export const LOCAL_EXTENSION_DOCK_LAYOUT_LEGACY_STORAGE_KEY =
  'rigplane:local-extension-dock-layout:v1';
export const LOCAL_EXTENSION_DOCK_LAYOUT_VERSION = 2;

/** Width of a floating panel and the height of its header, used to keep the header reachable. */
export const LOCAL_EXTENSION_FLOATING_WIDTH = 420;
export const LOCAL_EXTENSION_HEADER_HEIGHT = 40;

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

export interface LocalExtensionDockPlacement {
  mode: LocalExtensionDockMode;
  /** Present only after the user dragged the panel; absent means the default stack place. */
  position?: LocalExtensionFloatingPosition;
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
    extensions[id] = position ? { mode: placement.mode, position } : { mode: placement.mode };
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
  const placement: LocalExtensionDockPlacement = position && Number.isFinite(position.x)
    && Number.isFinite(position.y)
    ? { mode, position: { x: Math.round(position.x), y: Math.round(position.y) } }
    : { mode };
  return {
    version: LOCAL_EXTENSION_DOCK_LAYOUT_VERSION,
    extensions: { ...current, [id]: placement },
  };
}
