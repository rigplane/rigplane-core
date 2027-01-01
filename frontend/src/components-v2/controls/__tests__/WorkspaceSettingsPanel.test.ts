/**
 * MOR-1080 — the workspace selection surface: layout / design language /
 * theme pickers enumerate only the ids the workspace validator itself pins,
 * the discard/repair notice is surfaced with an override where safe, and
 * reset is recoverable via an in-session undo.
 *
 * Storage is injected (`initWorkspaceStore(fake)`), no module is
 * `vi.mock`-ed, and no global is stubbed, so this file stays in the fast
 * pool per the MOR-1272 doctrine (see `store.test.ts`).
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { mount, unmount, flushSync, tick } from 'svelte';
import WorkspaceSettingsPanel from '../WorkspaceSettingsPanel.svelte';
import {
  getWorkspace, initWorkspaceStore, setDesignLanguage, setLayout, setPinnedCommands, setTheme,
} from '../../../presentation/workspace/store.svelte';
import type { SkinId } from '../../../skins/registry';
import {
  DEFAULT_WORKSPACE, WORKSPACE_LAYOUT_IDS, WORKSPACE_SKIN_DESIGN_LANGUAGES, WORKSPACE_THEME_IDS,
} from '../../../presentation/workspace/contract';
import { WORKSPACE_STORAGE_KEY } from '../../../presentation/workspace/repository';
import { getLayoutOptions } from '$lib/local-extensions/host-ui';
import { clearCapabilities, setCapabilities } from '$lib/stores/capabilities.svelte';
import type { Capabilities } from '$lib/types/capabilities';
import enUS from '$lib/i18n/locales/en-US.json' with { type: 'json' };

class FakeStorage {
  readonly map = new Map<string, string>();
  getItem(key: string): string | null {
    return this.map.has(key) ? this.map.get(key)! : null;
  }
  setItem(key: string, value: string): void {
    this.map.set(key, value);
  }
}

let storage: FakeStorage;

/** One-receiver radio facts built from the real producer type — no casts. */
function makeOneReceiverCapabilities(): Capabilities {
  return {
    model: 'FTX-1',
    scope: true,
    audio: true,
    tx: true,
    capabilities: ['scope', 'audio', 'tx'],
    receivers: 1,
    vfoScheme: 'single',
    freqRanges: [{ start: 144_000_000, end: 148_000_000, label: '2m' }],
    modes: ['USB', 'LSB', 'CW', 'AM', 'FM'],
    filters: ['WIDE', 'MID', 'NARROW'],
    audioConfig: { sampleRate: 48_000, channels: 1, codecs: ['pcm_f32le'] },
    webrtc: { available: false, enabled: false },
    txBands: null,
    stateContractVersion: 1,
    providerGeneration: 0,
  };
}

function setup(skinId?: SkinId) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = mount(WorkspaceSettingsPanel, { target, props: skinId === undefined ? {} : { skinId } });
  flushSync();
  return { target, component };
}

beforeEach(() => {
  storage = new FakeStorage();
  initWorkspaceStore(storage);
});

afterEach(() => {
  vi.unstubAllEnvs();
  document.body.innerHTML = '';
  delete document.documentElement.dataset.theme;
  clearCapabilities();
});

describe('WorkspaceSettingsPanel (MOR-1080)', () => {
  it('excludes test layouts from the release workspace selector', () => {
    vi.stubEnv('DEV', false);
    const { target, component } = setup();
    const sel = target.querySelector('[data-testid="workspace-layout-select"]') as HTMLSelectElement;
    expect(Array.from(sel.options).map(o => o.value)).not.toContain('sdr-test');
    unmount(component);
  });
  it('MOR-6565: a saved layout the release build does not offer shows Standard and stays stored', () => {
    vi.stubEnv('DEV', false);
    setLayout('dual-sdr-face');
    const { target, component } = setup();
    const sel = target.querySelector('[data-testid="workspace-layout-select"]') as HTMLSelectElement;
    expect(sel.value).toBe('standard');
    expect(getWorkspace().layout).toBe('dual-sdr-face');
    unmount(component);
  });
  it.each(['peer-split', 'panadapter-first'] as const)(
    'MOR-6575: a saved display-only segmentline layout %s shows its fallback and stays stored',
    (layout) => {
      vi.stubEnv('DEV', false);
      setLayout(layout);
      const { target, component } = setup();
      const sel = target.querySelector('[data-testid="workspace-layout-select"]') as HTMLSelectElement;
      expect(sel.value).toBe('lcd-cockpit');
      expect(getWorkspace().layout).toBe(layout);
      unmount(component);
    },
  );
  it('selects LCD Cockpit for a saved retired layout without a workspace notice', () => {
    storage.setItem(WORKSPACE_STORAGE_KEY, JSON.stringify({
      ...DEFAULT_WORKSPACE,
      layout: 'unified-instrument',
      theme: 'nord',
    }));
    initWorkspaceStore(storage);

    const { target, component } = setup();
    const sel = target.querySelector<HTMLSelectElement>('[data-testid="workspace-layout-select"]')!;
    expect(sel.value).toBe('lcd-cockpit');
    expect(Array.from(sel.options, option => option.value)).not.toContain('unified-instrument');
    expect(getWorkspace().theme).toBe('nord');
    expect(target.querySelector('[data-testid="workspace-notice"]')).toBeNull();
    unmount(component);
  });


  it('enumerates exactly the registered layout ids minus auto, in order', () => {
    const { target, component } = setup();
    const sel = target.querySelector('[data-testid="workspace-layout-select"]') as HTMLSelectElement;
    // MOR-6667: the list shows one Standard entry; 'auto' stays accepted and
    // stored but is displayed as Standard (covered below), never listed.
    expect(Array.from(sel.options).map((o) => o.value))
      .toEqual([...WORKSPACE_LAYOUT_IDS].filter((id) => id !== 'auto'));
    unmount(component);
  });

  it('MOR-6667: a saved two-receiver layout on a one-receiver radio shows its manifest fallback and stays stored', () => {
    setLayout('peer-split');
    const { target, component } = setup();
    const sel = target.querySelector('[data-testid="workspace-layout-select"]') as HTMLSelectElement;
    expect(sel.value).toBe('peer-split');
    setCapabilities(makeOneReceiverCapabilities());
    flushSync();
    expect(Array.from(sel.options, option => option.value)).not.toContain('peer-split');
    expect(sel.value).toBe('lcd-cockpit');
    expect(getWorkspace().layout).toBe('peer-split');
    unmount(component);
  });

  it('MOR-6667: every layout option carries the shared label and a tooltip; a saved auto shows Standard', () => {
    setLayout('auto');
    const { target, component } = setup();
    const sel = target.querySelector('[data-testid="workspace-layout-select"]') as HTMLSelectElement;
    type LayoutOption = ReturnType<typeof getLayoutOptions>[number];
    const shared = new Map<string, LayoutOption>(
      getLayoutOptions().map((option): [string, LayoutOption] => [option.value, option]),
    );
    expect(sel.value).toBe('standard');
    expect(getWorkspace().layout).toBe('auto');
    expect(sel.options.length).toBeGreaterThan(0);
    for (const option of Array.from(sel.options)) {
      const entry = shared.get(option.value);
      expect(entry, `shared entry for ${option.value}`).toBeDefined();
      expect(option.text, `label of ${option.value}`).toBe(entry!.label);
      expect(option.title, `tooltip of ${option.value}`).toBe(entry!.hint);
      expect(option.title.trim()).not.toBe('');
    }
    // MOR-6159: the row tooltip is on the row title (and on the select).
    const rowTitle = sel.closest('.ws-row')?.querySelector<HTMLElement>('.ws-row-title');
    expect(rowTitle?.title, 'row tooltip').toBe(enUS['core.settings.workspace.layoutHint']);
    unmount(component);
  });

  it('MOR-2218: enumerates only the current skin declared languages (variant B)', () => {
    for (const [skinId, expected] of [
      ['desktop-v2', WORKSPACE_SKIN_DESIGN_LANGUAGES['desktop-v2'].supported],
      ['peer-split', ['segmentline']],
    ] as const) {
      const { target, component } = setup(skinId);
      const sel = target.querySelector('[data-testid="workspace-language-select"]') as HTMLSelectElement;
      expect(Array.from(sel.options).map((o) => o.value)).toEqual([...expected]);
      unmount(component);
    }
    const none = setup('lcd-cockpit'); // no declared language: no select
    expect(none.target.querySelector('[data-testid="workspace-language-select"]')).toBeNull();
    unmount(none.component);
  });

  it('enumerates exactly the registered theme ids, in order', () => {
    const { target, component } = setup();
    const sel = target.querySelector('[data-testid="workspace-theme-select"]') as HTMLSelectElement;
    expect(Array.from(sel.options).map((o) => o.value)).toEqual([...WORKSPACE_THEME_IDS]);
    unmount(component);
  });

  it('reflects the current workspace values in each select', () => {
    setLayout('lcd-scope');
    setDesignLanguage('desktop-v2', 'fieldline');
    setTheme('nord', true);

    const { target, component } = setup();

    expect((target.querySelector('[data-testid="workspace-layout-select"]') as HTMLSelectElement).value).toBe('lcd-scope');
    expect((target.querySelector('[data-testid="workspace-language-select"]') as HTMLSelectElement).value).toBe('fieldline');
    expect((target.querySelector('[data-testid="workspace-theme-select"]') as HTMLSelectElement).value).toBe('nord');
    unmount(component);
  });

  it('every select carries a visible row title as its accessible name', () => {
    // MOR-6325: the shared select owns its field; the visible row title is a
    // sibling, so the name travels on aria-label instead of a wrapping label.
    const { target, component } = setup();
    for (const testid of ['workspace-layout-select', 'workspace-language-select', 'workspace-theme-select']) {
      const sel = target.querySelector(`[data-testid="${testid}"]`) as HTMLSelectElement;
      expect(sel.getAttribute('aria-label')?.trim().length, `${testid} needs a name`).toBeGreaterThan(0);
      const row = sel.closest('.ws-row');
      expect(row?.querySelector('.ws-row-title')?.textContent?.trim()).toBe(
        sel.getAttribute('aria-label')?.trim(),
      );
    }
    unmount(component);
  });

  it('changing the layout select writes through the store', async () => {
    const { target, component } = setup();
    const sel = target.querySelector('[data-testid="workspace-layout-select"]') as HTMLSelectElement;

    sel.value = 'standard';
    sel.dispatchEvent(new Event('change', { bubbles: true }));
    flushSync();
    await tick();

    expect(getWorkspace().layout).toBe('standard');
    unmount(component);
  });

  it('changing the theme select writes through the store AND applies the DOM attribute', async () => {
    const { target, component } = setup();
    const sel = target.querySelector('[data-testid="workspace-theme-select"]') as HTMLSelectElement;

    sel.value = 'crt-green';
    sel.dispatchEvent(new Event('change', { bubbles: true }));
    flushSync();
    await tick();

    expect(getWorkspace().theme).toBe('crt-green');
    expect(document.documentElement.dataset.theme).toBe('crt-green');
    unmount(component);
  });

  it('reset restores the frozen defaults and offers an undo that restores the prior values', async () => {
    setLayout('lcd-scope');
    setTheme('nord', true);
    const { target, component } = setup();

    (target.querySelector('[data-testid="workspace-reset-button"]') as HTMLButtonElement).click();
    flushSync();
    await tick();

    expect(getWorkspace()).toEqual(DEFAULT_WORKSPACE);
    const undoBtn = target.querySelector('[data-testid="workspace-undo-button"]') as HTMLButtonElement;
    expect(undoBtn).not.toBeNull();

    undoBtn.click();
    flushSync();
    await tick();

    expect(getWorkspace().layout).toBe('lcd-scope');
    expect(getWorkspace().theme).toBe('nord');
    // Undo is a one-shot: the affordance disappears once used.
    expect(target.querySelector('[data-testid="workspace-undo-button"]')).toBeNull();
    unmount(component);
  });

  it('F2 — undo does not restore pinnedCommands: MOR-1076 decision 7 keeps it a field with no UI consumer', async () => {
    setPinnedCommands(['set_compressor']);
    const { target, component } = setup();

    (target.querySelector('[data-testid="workspace-reset-button"]') as HTMLButtonElement).click();
    flushSync();
    await tick();
    expect(getWorkspace().pinnedCommands).toEqual([]);

    (target.querySelector('[data-testid="workspace-undo-button"]') as HTMLButtonElement).click();
    flushSync();
    await tick();

    // If `handleUndo` ever grew a `setPinnedCommands(prior.pinnedCommands)` call
    // (it looks like a natural bug fix), this value would flip back to
    // `['set_compressor']`. It must stay exactly what the reset left it at.
    expect(getWorkspace().pinnedCommands).toEqual([]);
    unmount(component);
  });

  it('shows no notice and no undo affordance on a clean mount', () => {
    const { target, component } = setup();
    expect(target.querySelector('[data-testid="workspace-notice"]')).toBeNull();
    expect(target.querySelector('[data-testid="workspace-undo-button"]')).toBeNull();
    unmount(component);
  });

  it('a repaired notice is shown as a status region and can be dismissed without resetting anything', async () => {
    storage.map.set('rigplane:workspace', JSON.stringify({ version: 2, theme: 'no-such-theme' }));
    initWorkspaceStore(storage);
    const { target, component } = setup();

    const notice = target.querySelector('[data-testid="workspace-notice"]');
    expect(notice).not.toBeNull();
    expect(notice!.getAttribute('role')).toBe('status');
    const rejections = target.querySelector('[data-testid="workspace-notice-rejections"]');
    expect(rejections!.textContent).toContain('theme');
    expect(rejections!.textContent).toContain('unknown-id');
    // Repaired is not the latched forward-read-only case: no override button.
    expect(target.querySelector('[data-testid="workspace-override-reset"]')).toBeNull();

    (target.querySelector('[data-testid="workspace-notice-dismiss"]') as HTMLButtonElement).click();
    flushSync();
    await tick();

    expect(target.querySelector('[data-testid="workspace-notice"]')).toBeNull();
    unmount(component);
  });

  it('a forward-read-only notice offers exactly the safe override: reset to defaults', async () => {
    storage.map.set('rigplane:workspace', JSON.stringify({
      ...DEFAULT_WORKSPACE, version: 3, theme: 'v3-only-theme',
    }));
    initWorkspaceStore(storage);
    const { target, component } = setup();

    const overrideBtn = target.querySelector('[data-testid="workspace-override-reset"]') as HTMLButtonElement;
    expect(overrideBtn).not.toBeNull();

    overrideBtn.click();
    flushSync();
    await tick();

    expect(target.querySelector('[data-testid="workspace-notice"]')).toBeNull();
    expect(getWorkspace()).toEqual(DEFAULT_WORKSPACE);
    expect(target.querySelector('[data-testid="workspace-undo-button"]')).not.toBeNull();
    unmount(component);
  });

  it('explains its rows and the reset with tooltips, not paragraphs (MOR-6159)', () => {
    const { target, component } = setup();
    const catalog = enUS as unknown as Record<string, string>;
    for (const [testid, key] of [
      ['workspace-layout-select', 'layoutHint'], ['workspace-language-select', 'designLanguageHint'],
      ['workspace-theme-select', 'themeHint'], ['workspace-reset-button', 'resetHint'],
    ]) {
      const text = catalog[`core.settings.workspace.${key}`];
      expect(text, key).toBeTypeOf('string');
      expect(target.querySelector<HTMLElement>(`[data-testid="${testid}"]`)?.title, testid).toBe(text);
    }
    expect(target.querySelector('p')).toBeNull();
    unmount(component);
  });

  it('catalog source ships every key the component reads', () => {
    const required = [
      'core.settings.workspace.layoutLabel', 'core.settings.workspace.designLanguageLabel',
      'core.settings.workspace.themeLabel', 'core.settings.workspace.resetButton',
      'core.settings.workspace.resetHint', 'core.settings.workspace.undoButton',
      'core.settings.workspace.dismissButton', 'core.settings.workspace.overrideButton',
      'core.settings.workspace.overrideHint',
      'core.settings.workspace.noticeForwardReadOnly', 'core.settings.workspace.noticeRepaired',
      'core.settings.workspace.noticeReset', 'core.settings.workspace.noticeVersionDiscarded',
      'core.settings.workspace.noticePersistFailed',
    ];
    const catalog = enUS as Record<string, unknown>;
    for (const key of required) expect(catalog[key], `en-US missing ${key}`).toBeTypeOf('string');
  });
});
