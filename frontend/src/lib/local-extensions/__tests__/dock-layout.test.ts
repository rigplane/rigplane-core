import { describe, expect, it, vi } from 'vitest';

import {
  LOCAL_EXTENSION_DOCK_LAYOUT_LEGACY_STORAGE_KEY,
  LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY,
  clampLocalExtensionPosition,
  clampLocalExtensionSize,
  defaultLocalExtensionSize,
  dockedPanelFreeRange,
  getLocalExtensionDockGeometry,
  getLocalExtensionPosition,
  getLocalExtensionRestoreMode,
  getLocalExtensionSize,
  layoutLocalExtensionPanels,
  resizeDockedGeometry,
  resizeLocalExtensionRect,
  setLocalExtensionDockGeometry,
  setLocalExtensionPosition,
  setLocalExtensionSize,
  getLocalExtensionDockMode,
  loadLocalExtensionDockLayout,
  normalizeLocalExtensionDockLayout,
  saveLocalExtensionDockLayout,
  setLocalExtensionDockMode,
  type LocalExtensionDockStorage,
} from '../dock-layout';

function memoryStorage(initial = new Map<string, string>()): LocalExtensionDockStorage {
  return {
    getItem: (key) => initial.get(key) ?? null,
    setItem: (key, value) => {
      initial.set(key, value);
    },
  };
}

describe('local extension dock layout', () => {
  it('loads a default floating layout when storage is empty or invalid', () => {
    expect(loadLocalExtensionDockLayout(null)).toEqual({
      version: 2,
      extensions: {},
    });
    expect(normalizeLocalExtensionDockLayout({ version: 3, extensions: {} })).toEqual({
      version: 2,
      extensions: {},
    });
    expect(getLocalExtensionDockMode(loadLocalExtensionDockLayout(null), 'meter')).toBe('floating');
  });

  it('validates persisted extension placement state', () => {
    const state = normalizeLocalExtensionDockLayout({
      version: 1,
      extensions: {
        meter: { mode: 'dock-right' },
        '': { mode: 'dock-left' },
        badMode: { mode: 'popup' },
        badShape: 'dock-bottom',
        keyer: { mode: 'collapsed' },
      },
    });

    expect(state).toEqual({
      version: 2,
      extensions: {
        meter: { mode: 'dock-right' },
        keyer: { mode: 'collapsed' },
      },
    });
  });

  it('persists validated layout under the rigplane storage key', () => {
    const backing = new Map<string, string>();
    const storage = memoryStorage(backing);
    const state = setLocalExtensionDockMode(loadLocalExtensionDockLayout(storage), 'meter', 'dock-bottom');

    saveLocalExtensionDockLayout(state, storage);

    expect(JSON.parse(backing.get(LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY) ?? '')).toEqual({
      version: 2,
      extensions: {
        meter: { mode: 'dock-bottom' },
      },
    });
    expect(loadLocalExtensionDockLayout(storage)).toEqual(state);
  });

  it('treats storage failures as best-effort persistence', () => {
    const storage: LocalExtensionDockStorage = {
      getItem: vi.fn(() => {
        throw new Error('blocked');
      }),
      setItem: vi.fn(() => {
        throw new Error('quota');
      }),
    };

    expect(loadLocalExtensionDockLayout(storage)).toEqual({
      version: 2,
      extensions: {},
    });
    expect(() => saveLocalExtensionDockLayout({
      version: 2,
      extensions: { meter: { mode: 'dock-left' } },
    }, storage)).not.toThrow();
  });

  it('reads a v1 layout (mode only) without loss and writes v2 beside it', () => {
    const backing = new Map<string, string>([
      [
        LOCAL_EXTENSION_DOCK_LAYOUT_LEGACY_STORAGE_KEY,
        JSON.stringify({ version: 1, extensions: { meter: { mode: 'dock-left' }, keyer: { mode: 'collapsed' } } }),
      ],
    ]);
    const storage = memoryStorage(backing);

    const migrated = loadLocalExtensionDockLayout(storage);
    expect(migrated).toEqual({
      version: 2,
      extensions: { meter: { mode: 'dock-left' }, keyer: { mode: 'collapsed' } },
    });

    saveLocalExtensionDockLayout(setLocalExtensionPosition(migrated, 'meter', { x: 10, y: 20 }), storage);
    expect(JSON.parse(backing.get(LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY) ?? '')).toEqual({
      version: 2,
      extensions: {
        meter: { mode: 'dock-left', position: { x: 10, y: 20 } },
        keyer: { mode: 'collapsed' },
      },
    });
    // v2 wins over v1 once it exists.
    expect(getLocalExtensionPosition(loadLocalExtensionDockLayout(storage), 'meter')).toEqual({ x: 10, y: 20 });
    expect(backing.has(LOCAL_EXTENSION_DOCK_LAYOUT_LEGACY_STORAGE_KEY)).toBe(true);
  });

  it('persists and validates a dragged position, keeping it across mode changes', () => {
    const storage = memoryStorage();
    let state = setLocalExtensionPosition(loadLocalExtensionDockLayout(storage), 'meter', { x: 100.4, y: 50.6 });
    expect(getLocalExtensionPosition(state, 'meter')).toEqual({ x: 100, y: 51 });

    state = setLocalExtensionDockMode(state, 'meter', 'dock-right');
    expect(getLocalExtensionPosition(state, 'meter')).toEqual({ x: 100, y: 51 });

    saveLocalExtensionDockLayout(state, storage);
    expect(loadLocalExtensionDockLayout(storage)).toEqual(state);

    expect(normalizeLocalExtensionDockLayout({
      version: 2,
      extensions: {
        a: { mode: 'floating', position: { x: 'left', y: 1 } },
        b: { mode: 'floating', position: { x: Number.NaN, y: 1 } },
        c: { mode: 'floating', position: 'top' },
      },
    }).extensions).toEqual({ a: { mode: 'floating' }, b: { mode: 'floating' }, c: { mode: 'floating' } });

    expect(getLocalExtensionPosition(setLocalExtensionPosition(state, 'meter', null), 'meter')).toBeUndefined();
  });
});

describe('restore mode memory (MOR-6341)', () => {
  it('remembers the open mode on collapse and clears it on restore', () => {
    let state = setLocalExtensionDockMode(loadLocalExtensionDockLayout(null), 'meter', 'dock-right');
    state = setLocalExtensionDockMode(state, 'meter', 'collapsed');
    expect(state.extensions.meter).toEqual({ mode: 'collapsed', lastOpenMode: 'dock-right' });
    expect(getLocalExtensionRestoreMode(state, 'meter')).toBe('dock-right');

    state = setLocalExtensionDockMode(state, 'meter', getLocalExtensionRestoreMode(state, 'meter'));
    expect(state.extensions.meter).toEqual({ mode: 'dock-right' });

    state = setLocalExtensionDockMode(state, 'meter', 'collapsed');
    expect(getLocalExtensionRestoreMode(state, 'meter')).toBe('dock-right');
  });

  it('restores records written before this change (no lastOpenMode) to floating', () => {
    const v2 = normalizeLocalExtensionDockLayout({
      version: 2,
      extensions: { keyer: { mode: 'collapsed' } },
    });
    expect(getLocalExtensionRestoreMode(v2, 'keyer')).toBe('floating');
    const v1 = normalizeLocalExtensionDockLayout({
      version: 1,
      extensions: { keyer: { mode: 'collapsed' } },
    });
    expect(getLocalExtensionRestoreMode(v1, 'keyer')).toBe('floating');
    expect(getLocalExtensionRestoreMode(loadLocalExtensionDockLayout(null), 'unknown')).toBe('floating');
  });

  it('validates lastOpenMode on load and keeps it only when usable', () => {
    const state = normalizeLocalExtensionDockLayout({
      version: 2,
      extensions: {
        a: { mode: 'collapsed', lastOpenMode: 'dock-left' },
        b: { mode: 'collapsed', lastOpenMode: 'collapsed' },
        c: { mode: 'collapsed', lastOpenMode: 'popup' },
        d: { mode: 'dock-bottom', lastOpenMode: 'dock-left' },
      },
    });
    expect(state.extensions).toEqual({
      a: { mode: 'collapsed', lastOpenMode: 'dock-left' },
      b: { mode: 'collapsed' },
      c: { mode: 'collapsed' },
      d: { mode: 'dock-bottom', lastOpenMode: 'dock-left' },
    });
  });
});

describe('layoutLocalExtensionPanels (MOR-6341)', () => {
  const wide = { width: 1440, height: 900 };

  it('places a single panel of each open mode with the current geometry', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'float', mode: 'floating' },
      { id: 'right', mode: 'dock-right' },
      { id: 'left', mode: 'dock-left' },
      { id: 'bottom', mode: 'dock-bottom' },
    ], wide);

    // Too little room is left for the floating panel: it starts left of the right dock.
    expect(rects.float).toEqual({ x: 420, y: 12, width: 560, height: 600 });
    expect(rects.right).toEqual({ x: 988, y: 12, width: 440, height: 508 });
    expect(rects.left).toEqual({ x: 12, y: 12, width: 440, height: 508 });
    expect(rects.bottom).toEqual({ x: 12, y: 528, width: 1416, height: 360 });
  });

  it('shares one side column between two panels with a gap', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'dock-right' },
      { id: 'b', mode: 'dock-right' },
    ], { width: 1000, height: 800 });

    expect(rects.a).toEqual({ x: 648, y: 12, width: 340, height: 384 });
    expect(rects.b).toEqual({ x: 648, y: 404, width: 340, height: 384 });
  });

  it('lays open panels out as a full-width bottom sheet on a narrow viewport', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'floating' },
      { id: 'b', mode: 'dock-right' },
    ], { width: 700, height: 800 });

    expect(rects.a).toEqual({ x: 8, y: 376, width: 684, height: 204 });
    expect(rects.b).toEqual({ x: 8, y: 588, width: 684, height: 204 });
  });

  it('offsets never-moved floating panels so every header stays reachable', () => {
    const viewport = { width: 1000, height: 1000 };
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'floating' },
      { id: 'b', mode: 'floating' },
    ], viewport);

    expect(rects.b).toEqual({ x: 428, y: 388, width: 560, height: 600 });
    expect(rects.a).toEqual({ x: 388, y: 348, width: 560, height: 600 });
    for (const rect of [rects.a, rects.b]) {
      expect(rect.x).toBeGreaterThanOrEqual(12);
      expect(rect.y).toBeGreaterThanOrEqual(12);
      expect(rect.x + rect.width).toBeLessThanOrEqual(viewport.width - 12);
      // The 40px header stays inside the host area, so the panel can be grabbed.
      expect(rect.y + 40).toBeLessThanOrEqual(viewport.height);
    }
  });

  it('keeps never-moved floating panels apart while the window has room', () => {
    const two = [
      { id: 'a', mode: 'floating' as const },
      { id: 'b', mode: 'floating' as const },
    ];
    // Room beside: 1600x1000 takes two 560x600 panels side by side.
    expect(layoutLocalExtensionPanels(two, { width: 1600, height: 1000 })).toEqual({
      a: { x: 460, y: 388, width: 560, height: 600 },
      b: { x: 1028, y: 388, width: 560, height: 600 },
    });
    // Room above: a tall window stacks them in one column.
    expect(layoutLocalExtensionPanels(two, { width: 1600, height: 1400 })).toEqual({
      a: { x: 1028, y: 180, width: 560, height: 600 },
      b: { x: 1028, y: 788, width: 560, height: 600 },
    });
  });

  it('never lets a floating panel outgrow a short host area', () => {
    const rects = layoutLocalExtensionPanels([{ id: 'a', mode: 'floating' }], { width: 1280, height: 140 });
    expect(rects.a).toEqual({ x: 708, y: 12, width: 560, height: 116 });
  });

  it('keeps every sheet panel inside a short narrow host', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'floating' },
      { id: 'b', mode: 'floating' },
    ], { width: 700, height: 346 });
    expect(rects.a).toEqual({ x: 8, y: 8, width: 684, height: 161 });
    expect(rects.b).toEqual({ x: 8, y: 177, width: 684, height: 161 });
  });

  it('gives a collapsed panel the rect Restore will give it', () => {
    const viewport = { width: 1000, height: 800 };
    const open = layoutLocalExtensionPanels([
      { id: 'a', mode: 'dock-right' },
      { id: 'b', mode: 'dock-right' },
    ], viewport);
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'dock-right', collapsed: true },
      { id: 'b', mode: 'dock-right' },
    ], viewport);
    expect(rects.a).toEqual(open.a);
    expect(rects.b.height).toBeGreaterThan(open.b.height);
  });

  it('ends every side column above the bottom dock', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'dock-right' },
      { id: 'b', mode: 'dock-right' },
      { id: 'c', mode: 'dock-right' },
      { id: 'd', mode: 'dock-bottom' },
    ], { width: 1280, height: 800 });
    for (const id of ['a', 'b', 'c']) {
      expect(rects[id].y + rects[id].height).toBeLessThanOrEqual(rects.d.y - 8);
      expect(rects[id].height).toBeGreaterThan(40);
    }
  });

  it('keeps a never-moved floating panel clear of the docks', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'float', mode: 'floating' },
      { id: 'bottom', mode: 'dock-bottom' },
    ], { width: 1600, height: 1000 });
    expect(rects.float.y + rects.float.height).toBeLessThanOrEqual(rects.bottom.y - 8);

    const beside = layoutLocalExtensionPanels([
      { id: 'float', mode: 'floating' },
      { id: 'right', mode: 'dock-right' },
    ], { width: 1600, height: 1000 });
    expect(beside.float.x + beside.float.width).toBeLessThanOrEqual(beside.right.x - 8);
  });

  it('keeps a dragged floating panel at its clamped stored position', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'floating', position: { x: 5000, y: 5000 } },
    ], { width: 1200, height: 800 });

    expect(rects.a).toEqual({ x: 640, y: 760, width: 560, height: 600 });
  });

  it('takes no space from the open panels for a collapsed one', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'dock-right', collapsed: true },
      { id: 'b', mode: 'dock-right' },
    ], { width: 1000, height: 800 });

    // The open panel has the whole column; the hidden one holds its restore rect.
    expect(rects.b).toEqual({ x: 648, y: 12, width: 340, height: 776 });
    expect(rects.a).toEqual({ x: 648, y: 12, width: 340, height: 384 });
  });
});

describe('clampLocalExtensionPosition', () => {
  const viewport = { width: 1000, height: 700 };

  it('keeps the panel inside horizontally and its header inside vertically', () => {
    expect(clampLocalExtensionPosition({ x: 50, y: 60 }, viewport)).toEqual({ x: 50, y: 60 });
    expect(clampLocalExtensionPosition({ x: -30, y: -5 }, viewport)).toEqual({ x: 0, y: 0 });
    expect(clampLocalExtensionPosition({ x: 9999, y: 9999 }, viewport)).toEqual({ x: 580, y: 660 });
  });

  it('handles a viewport narrower than the panel', () => {
    expect(clampLocalExtensionPosition({ x: 200, y: 10 }, { width: 300, height: 700 })).toEqual({ x: 0, y: 10 });
  });

  it('accounts for a resized (wider) panel when clamping horizontally', () => {
    expect(clampLocalExtensionPosition({ x: 700, y: 60 }, viewport, 560)).toEqual({ x: 440, y: 60 });
  });
});

describe('local extension panel size (MOR-5354)', () => {
  const viewport = { width: 1440, height: 900 };

  it('persists a resized size next to the position and keeps both across mode changes', () => {
    let state = setLocalExtensionPosition(loadLocalExtensionDockLayout(null), 'meter', { x: 10, y: 20 });
    state = setLocalExtensionSize(state, 'meter', { width: 500.4, height: 400.6 });
    expect(getLocalExtensionSize(state, 'meter')).toEqual({ width: 500, height: 401 });
    expect(getLocalExtensionPosition(state, 'meter')).toEqual({ x: 10, y: 20 });

    const docked = setLocalExtensionDockMode(state, 'meter', 'dock-right');
    expect(getLocalExtensionSize(docked, 'meter')).toEqual({ width: 500, height: 401 });

    const cleared = setLocalExtensionSize(docked, 'meter', null);
    expect(getLocalExtensionSize(cleared, 'meter')).toBeUndefined();
    expect(getLocalExtensionPosition(cleared, 'meter')).toEqual({ x: 10, y: 20 });
  });

  it('drops invalid sizes and keeps the mode', () => {
    expect(normalizeLocalExtensionDockLayout({
      version: 2,
      extensions: {
        a: { mode: 'floating', size: { width: 'wide', height: 100 } },
        b: { mode: 'floating', size: { width: Number.NaN, height: 100 } },
        c: { mode: 'floating', size: { width: -50, height: 100 } },
        d: { mode: 'floating', size: 'large' },
      },
    }).extensions).toEqual({
      a: { mode: 'floating' },
      b: { mode: 'floating' },
      c: { mode: 'floating' },
      d: { mode: 'floating' },
    });
  });

  it('clamps a size to the usable minimum and the host area', () => {
    expect(clampLocalExtensionSize({ width: 560, height: 600 }, viewport)).toEqual({ width: 560, height: 600 });
    expect(clampLocalExtensionSize({ width: 10, height: 10 }, viewport)).toEqual({ width: 320, height: 260 });
    expect(clampLocalExtensionSize({ width: 5000, height: 5000 }, viewport))
      .toEqual({ width: 1416, height: 876 });
    expect(clampLocalExtensionSize({ width: 5000, height: 5000 }, { width: 400, height: 300 }))
      .toEqual({ width: 376, height: 276 });
  });

  it('defaults to a roomy first-open size based on the available window', () => {
    expect(defaultLocalExtensionSize(viewport)).toEqual({ width: 560, height: 600 });
    expect(defaultLocalExtensionSize({ width: 800, height: 600 })).toEqual({ width: 560, height: 576 });
    expect(defaultLocalExtensionSize({ width: 400, height: 300 })).toEqual({ width: 376, height: 276 });
  });

  it('honors a declared preferred size when it fits, clamping it when it does not', () => {
    expect(defaultLocalExtensionSize(viewport, { width: 700, height: 500 }))
      .toEqual({ width: 700, height: 500 });
    expect(defaultLocalExtensionSize(viewport, { width: 5000, height: 5000 }))
      .toEqual({ width: 1416, height: 876 });
    expect(defaultLocalExtensionSize(viewport, { width: -10, height: 0 }))
      .toEqual({ width: 560, height: 600 });
  });
});


describe('resizeLocalExtensionRect (MOR-6343)', () => {
  const viewport = { width: 1200, height: 800 };
  const rect = { x: 100, y: 100, width: 560, height: 600 };

  it('drags each edge while the opposite edge stays fixed', () => {
    expect(resizeLocalExtensionRect(rect, 'e', 40, 999, viewport))
      .toEqual({ x: 100, y: 100, width: 600, height: 600 });
    expect(resizeLocalExtensionRect(rect, 'w', 40, 999, viewport))
      .toEqual({ x: 140, y: 100, width: 520, height: 600 });
    expect(resizeLocalExtensionRect(rect, 's', 999, -40, viewport))
      .toEqual({ x: 100, y: 100, width: 560, height: 560 });
    expect(resizeLocalExtensionRect(rect, 'n', 999, 40, viewport))
      .toEqual({ x: 100, y: 140, width: 560, height: 560 });
  });

  it('moves both edges of every corner together', () => {
    expect(resizeLocalExtensionRect(rect, 'se', 40, -60, viewport))
      .toEqual({ x: 100, y: 100, width: 600, height: 540 });
    expect(resizeLocalExtensionRect(rect, 'nw', 40, 60, viewport))
      .toEqual({ x: 140, y: 160, width: 520, height: 540 });
    expect(resizeLocalExtensionRect(rect, 'ne', 40, 60, viewport))
      .toEqual({ x: 100, y: 160, width: 600, height: 540 });
    expect(resizeLocalExtensionRect(rect, 'sw', 40, -60, viewport))
      .toEqual({ x: 140, y: 100, width: 520, height: 540 });
  });

  it('keeps the usable minimum size at the dragged edge', () => {
    expect(resizeLocalExtensionRect(rect, 'e', -5000, 0, viewport))
      .toEqual({ x: 100, y: 100, width: 320, height: 600 });
    expect(resizeLocalExtensionRect(rect, 'n', 0, 5000, viewport))
      .toEqual({ x: 100, y: 440, width: 560, height: 260 });
  });

  it('clamps the dragged edge at the viewport edges', () => {
    expect(resizeLocalExtensionRect(rect, 'e', 5000, 0, viewport))
      .toEqual({ x: 100, y: 100, width: 1100, height: 600 });
    expect(resizeLocalExtensionRect(rect, 'w', -5000, 0, viewport))
      .toEqual({ x: 0, y: 100, width: 660, height: 600 });
    expect(resizeLocalExtensionRect(rect, 's', 0, 5000, viewport))
      .toEqual({ x: 100, y: 100, width: 560, height: 700 });
    expect(resizeLocalExtensionRect(rect, 'n', 0, -5000, viewport))
      .toEqual({ x: 100, y: 0, width: 560, height: 700 });
  });
});

describe('docked panel geometry storage (MOR-6343)', () => {
  it('stores thickness, span and offset per dock side across collapse and restore', () => {
    let state = setLocalExtensionDockGeometry(
      loadLocalExtensionDockLayout(null), 'meter', 'dock-right', { cross: 300.4, main: 400.6, offset: 12.2 });
    expect(getLocalExtensionDockGeometry(state, 'meter', 'dock-right'))
      .toEqual({ cross: 300, main: 401, offset: 12 });

    state = setLocalExtensionDockMode(state, 'meter', 'dock-right');
    state = setLocalExtensionDockMode(state, 'meter', 'collapsed');
    expect(getLocalExtensionDockGeometry(state, 'meter', 'dock-right'))
      .toEqual({ cross: 300, main: 401, offset: 12 });
    state = setLocalExtensionDockMode(state, 'meter', getLocalExtensionRestoreMode(state, 'meter'));
    expect(getLocalExtensionDockGeometry(state, 'meter', 'dock-right'))
      .toEqual({ cross: 300, main: 401, offset: 12 });

    // Each dock side remembers its own geometry.
    state = setLocalExtensionDockGeometry(state, 'meter', 'dock-bottom', { cross: 200, main: 900, offset: 0 });
    expect(getLocalExtensionDockGeometry(state, 'meter', 'dock-right'))
      .toEqual({ cross: 300, main: 401, offset: 12 });

    // Floating position and size live beside the dock geometry.
    state = setLocalExtensionSize(state, 'meter', { width: 500, height: 400 });
    state = setLocalExtensionPosition(state, 'meter', { x: 5, y: 6 });
    expect(getLocalExtensionDockGeometry(state, 'meter', 'dock-right'))
      .toEqual({ cross: 300, main: 401, offset: 12 });

    const storage = memoryStorage();
    saveLocalExtensionDockLayout(state, storage);
    expect(loadLocalExtensionDockLayout(storage)).toEqual(state);

    state = setLocalExtensionDockGeometry(state, 'meter', 'dock-right', null);
    expect(getLocalExtensionDockGeometry(state, 'meter', 'dock-right')).toBeUndefined();
    expect(getLocalExtensionDockGeometry(state, 'meter', 'dock-bottom'))
      .toEqual({ cross: 200, main: 900, offset: 0 });
  });

  it('drops invalid stored geometry but keeps the record', () => {
    const state = normalizeLocalExtensionDockLayout({
      version: 2,
      extensions: {
        a: { mode: 'dock-right', dock: { 'dock-right': { cross: -3, main: 100, offset: 0 } } },
        b: { mode: 'dock-right', dock: { 'dock-right': { cross: 100, main: 100, offset: -1 } } },
        c: { mode: 'dock-right', dock: { 'dock-left': 'wide' } },
        d: { mode: 'dock-right', dock: {} },
      },
    });
    expect(state.extensions).toEqual({
      a: { mode: 'dock-right' },
      b: { mode: 'dock-right' },
      c: { mode: 'dock-right' },
      d: { mode: 'dock-right' },
    });
  });

  it('loads records written before MOR-6343 (no dock field) unchanged', () => {
    const state = normalizeLocalExtensionDockLayout({
      version: 2,
      extensions: {
        meter: {
          mode: 'dock-right',
          position: { x: 1, y: 2 },
          size: { width: 300, height: 200 },
          lastOpenMode: 'dock-left',
        },
      },
    });
    expect(state.extensions.meter).toEqual({
      mode: 'dock-right',
      position: { x: 1, y: 2 },
      size: { width: 300, height: 200 },
      lastOpenMode: 'dock-left',
    });
    expect(getLocalExtensionDockGeometry(state, 'meter', 'dock-right')).toBeUndefined();
  });
});

describe('docked panel layout with stored geometry (MOR-6343)', () => {
  const wide = { width: 1440, height: 900 };

  it('uses a stored thickness and span on a side dock', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'dock-right', dockGeometry: { cross: 300, main: 400, offset: 100 } },
    ], wide);

    expect(rects.a).toEqual({ x: 1128, y: 112, width: 300, height: 400 });
  });

  it('uses a stored thickness and span on the bottom dock', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'dock-bottom', dockGeometry: { cross: 200, main: 500, offset: 60 } },
    ], wide);

    expect(rects.a).toEqual({ x: 72, y: 688, width: 500, height: 200 });
  });

  it('clamps stored geometry when the window shrinks, keeping the panel fully visible', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'dock-left', dockGeometry: { cross: 400, main: 700, offset: 500 } },
    ], { width: 900, height: 700 });

    expect(rects.a.y).toBeGreaterThanOrEqual(12);
    expect(rects.a.y + rects.a.height).toBeLessThanOrEqual(700 - 12);
    expect(rects.a.x + rects.a.width).toBeLessThanOrEqual(900 - 12);
    expect(rects.a.width).toBe(400);
  });

  it('never lets two stored panels cover each other', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'dock-right', dockGeometry: { cross: 300, main: 500, offset: 0 } },
      { id: 'b', mode: 'dock-right', dockGeometry: { cross: 300, main: 500, offset: 300 } },
    ], wide);

    expect(rects.a.y + rects.a.height + 8).toBeLessThanOrEqual(rects.b.y);
    expect(rects.b.y + rects.b.height).toBeLessThanOrEqual(wide.height - 12);
  });

  it('gives a newcomer without geometry the space a resized neighbour leaves', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'dock-right', dockGeometry: { cross: 300, main: 300, offset: 0 } },
      { id: 'b', mode: 'dock-right' },
    ], wide);

    expect(rects.b).toEqual({ x: 988, y: 320, width: 440, height: 568 });
  });

  it('ends side columns above the tallest bottom panel', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'side', mode: 'dock-left' },
      { id: 'bottom', mode: 'dock-bottom', dockGeometry: { cross: 200, main: 800, offset: 0 } },
    ], wide);

    expect(rects.bottom).toEqual({ x: 12, y: 688, width: 800, height: 200 });
    expect(rects.side.y + rects.side.height).toBeLessThanOrEqual(rects.bottom.y - 8);
  });
});

describe('dockedPanelFreeRange and resizeDockedGeometry (MOR-6343)', () => {
  const wide = { width: 1440, height: 900 };

  it('bounds a panel by its neighbours on the same side', () => {
    const panels = [
      { id: 'a', mode: 'dock-right' as const, dockGeometry: { cross: 300, main: 300, offset: 0 } },
      { id: 'b', mode: 'dock-right' as const, dockGeometry: { cross: 300, main: 300, offset: 400 } },
    ];

    expect(dockedPanelFreeRange(panels, wide, 'a')).toEqual({ start: 0, end: 392 });
    expect(dockedPanelFreeRange(panels, wide, 'b')).toEqual({ start: 308, end: 876 });
  });

  it('returns the whole side for a lone panel and null for a floating one', () => {
    expect(dockedPanelFreeRange([{ id: 'a', mode: 'dock-left' }], wide, 'a'))
      .toEqual({ start: 0, end: 876 });
    expect(dockedPanelFreeRange([{ id: 'a', mode: 'floating' }], wide, 'a')).toBeNull();
  });

  it('drags the free edge of each dock side', () => {
    const range = { start: 0, end: 392 };
    expect(resizeDockedGeometry('dock-left', { cross: 300, main: 400, offset: 10 }, 'e', 50, 999, range, wide))
      .toEqual({ cross: 350, main: 400, offset: 10 });
    expect(resizeDockedGeometry('dock-right', { cross: 300, main: 400, offset: 10 }, 'w', -50, 999, range, wide))
      .toEqual({ cross: 350, main: 400, offset: 10 });
    expect(resizeDockedGeometry('dock-bottom', { cross: 300, main: 400, offset: 10 }, 'n', 999, -40, range, wide))
      .toEqual({ cross: 340, main: 400, offset: 10 });
  });

  it('drags a corner along the side and stops at the neighbour', () => {
    const range = { start: 0, end: 392 };
    // Trailing corner of a side dock: the span grows downwards up to the neighbour.
    expect(resizeDockedGeometry('dock-right', { cross: 300, main: 300, offset: 100 }, 'sw', 0, 400, range, wide))
      .toEqual({ cross: 300, main: 292, offset: 100 });
    // Leading corner: offset and span move together.
    expect(resizeDockedGeometry('dock-right', { cross: 300, main: 300, offset: 100 }, 'nw', 0, 50, range, wide))
      .toEqual({ cross: 300, main: 250, offset: 150 });
    expect(resizeDockedGeometry('dock-right', { cross: 300, main: 300, offset: 100 }, 'nw', 0, -200, range, wide))
      .toEqual({ cross: 300, main: 400, offset: 0 });
    // Bottom dock corners move along the bottom side.
    const bottomRange = { start: 0, end: 1416 };
    expect(resizeDockedGeometry('dock-bottom', { cross: 200, main: 300, offset: 100 }, 'ne', 400, 0, bottomRange, wide))
      .toEqual({ cross: 200, main: 700, offset: 100 });
    expect(resizeDockedGeometry('dock-bottom', { cross: 200, main: 300, offset: 100 }, 'nw', 50, 0, bottomRange, wide))
      .toEqual({ cross: 200, main: 250, offset: 150 });
  });

  it('keeps the thickness inside the viewport', () => {
    const range = { start: 0, end: 876 };
    expect(resizeDockedGeometry('dock-left', { cross: 300, main: 400, offset: 0 }, 'e', 99999, 0, range, wide))
      .toEqual({ cross: 1416, main: 400, offset: 0 });
    expect(resizeDockedGeometry('dock-left', { cross: 300, main: 400, offset: 0 }, 'e', -99999, 0, range, wide))
      .toEqual({ cross: 180, main: 400, offset: 0 });
  });
});
