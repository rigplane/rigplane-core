import { describe, expect, it, vi } from 'vitest';

import {
  LOCAL_EXTENSION_DOCK_LAYOUT_LEGACY_STORAGE_KEY,
  LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY,
  clampLocalExtensionPosition,
  clampLocalExtensionSize,
  defaultLocalExtensionSize,
  getLocalExtensionPosition,
  getLocalExtensionRestoreMode,
  getLocalExtensionSize,
  layoutLocalExtensionPanels,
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

  it('lays one phone sheet below the top of a narrow viewport (MOR-6398)', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'floating' },
    ], { width: 700, height: 800 });

    expect(rects.a).toEqual({ x: 8, y: 376, width: 684, height: 416 });
  });

  it('gives every open phone panel the same single sheet instead of stacking (MOR-6398)', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'floating' },
      { id: 'b', mode: 'dock-right' },
    ], { width: 700, height: 800 });

    // The host keeps only one panel open on the phone; the layout itself
    // never stacks a second sheet beside or over the first.
    expect(rects.b).toEqual(rects.a);
    expect(rects.a).toEqual({ x: 8, y: 376, width: 684, height: 416 });
  });

  it('counts the phone sheet height from below the top bar reserve (MOR-6398)', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'floating' },
    ], { width: 700, height: 800, topReserve: 100 });

    // span 700: total min(420, 364, 684) = 364, set up from the bottom.
    expect(rects.a).toEqual({ x: 8, y: 428, width: 684, height: 364 });
    expect(rects.a.y).toBeGreaterThanOrEqual(100 + 8);
  });

  it('takes the single sheet on a wide phone landscape with a top reserve (MOR-6398)', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'dock-right' },
    ], { width: 844, height: 390, topReserve: 100 });

    // span 290: total min(420, 151, 274) = 151 — no side dock on the phone.
    expect(rects.a).toEqual({ x: 8, y: 231, width: 828, height: 151 });
  });

  it('still side-docks a wide viewport with no top reserve (desktop/tablet)', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'dock-right' },
    ], { width: 844, height: 390 });

    expect(rects.a).toEqual({ x: 545, y: 12, width: 287, height: 366 });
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

  it('keeps the single phone sheet inside a short narrow host', () => {
    const rects = layoutLocalExtensionPanels([
      { id: 'a', mode: 'floating' },
    ], { width: 700, height: 346 });
    expect(rects.a).toEqual({ x: 8, y: 158, width: 684, height: 180 });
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
