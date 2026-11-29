import { describe, expect, it, vi } from 'vitest';

import {
  LOCAL_EXTENSION_DOCK_LAYOUT_LEGACY_STORAGE_KEY,
  LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY,
  clampLocalExtensionPosition,
  getLocalExtensionPosition,
  setLocalExtensionPosition,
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
});
