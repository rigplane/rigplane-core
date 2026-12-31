import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { fromStore, writable } from 'svelte/store';
import { EXTENSION_LAYOUT, LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY, type ExtensionLayout } from '../dock-layout';
import { isLocalExtensionKeyboardScopeActive } from '../keyboard-scope';
import LocalExtensionsHost from '../LocalExtensionsHost.svelte';
import { LOCAL_SUPERVISOR_META_NAME, type LocalExtensionManifest } from '../manifest';
import type { LocalExtensionHostApiV3, LocalExtensionHostWindow } from '../host-api';

const manifest: LocalExtensionManifest = {
  version: 1,
  host_api: '3.0',
  extensions: [
    { id: 'alpha', entry: '/ext/alpha.js', mount: 'floating-overlay', title: 'ALPHA' },
    { id: 'beta', entry: '/ext/beta.js', mount: 'floating-overlay', title: 'BETA' },
  ],
};

let app: ReturnType<typeof mount> | undefined;

const section = (id: string) =>
  document.querySelector(`[data-local-extension-container="${id}"]`)?.closest('section');
const modeOf = (id: string) => section(id)?.getAttribute('data-local-extension-dock-mode');

beforeEach(() => {
  localStorage.clear();
  const meta = document.createElement('meta');
  meta.name = LOCAL_SUPERVISOR_META_NAME;
  document.head.append(meta);
  vi.stubGlobal('fetch', vi.fn(async () =>
    new Response(JSON.stringify(manifest), { status: 200, headers: { 'Content-Type': 'application/json' } })));
});

afterEach(async () => {
  if (app) { await unmount(app); app = undefined; }
  document.body.replaceChildren();
  document.querySelector(`meta[name="${LOCAL_SUPERVISOR_META_NAME}"]`)?.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('one phone panel open at a time (MOR-6398)', () => {
  it('lets the window release panel claims and clears anonymous claims when panels hide or start collapsed', async () => {
    const layout: ExtensionLayout = { phone: { headerBottom: 60, bottom: 0, height: 160 }, panels: 'none' };
    app = mount(LocalExtensionsHost, {
      target: document.body, context: new Map([[EXTENSION_LAYOUT, layout]]),
    });
    await vi.waitFor(() => expect(document.querySelectorAll('script[data-local-extension-id]')).toHaveLength(2));
    const host = (window as LocalExtensionHostWindow).rigplaneExtensionHost!;
    host.setKeyboardScope('editor');
    expect(isLocalExtensionKeyboardScopeActive()).toBe(true);
    host.register({ id: 'alpha', render: (_, api) => api.setKeyboardScope('editor') });
    host.register({ id: 'beta', render: vi.fn() });
    flushSync();
    expect(modeOf('alpha')).toBe('collapsed');
    expect(modeOf('beta')).toBe('collapsed');
    expect(isLocalExtensionKeyboardScopeActive()).toBe(false);

    document.querySelector<HTMLButtonElement>('[aria-label="Restore ALPHA"]')!.click();
    await vi.waitFor(() => expect(isLocalExtensionKeyboardScopeActive()).toBe(true));
    host.setKeyboardScope(null);
    expect(isLocalExtensionKeyboardScopeActive()).toBe(false);

    host.setKeyboardScope('editor');
    expect(isLocalExtensionKeyboardScopeActive()).toBe(true);
    document.querySelector<HTMLButtonElement>('[aria-label="Restore BETA"]')!.click();
    flushSync();
    expect(modeOf('alpha')).toBe('collapsed');
    expect(modeOf('beta')).toBe('floating');
    expect(isLocalExtensionKeyboardScopeActive()).toBe(false);
  });

  it.each(['alpha', 'beta'])('releases the keyboard only when its owner %s is hidden', async (owner) => {
    const saved = JSON.stringify({
      version: 2,
      extensions: { alpha: { mode: 'dock-left' }, beta: { mode: 'dock-right' } },
    });
    localStorage.setItem(LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY, saved);
    const phone = fromStore(writable<ExtensionLayout['phone']>(null));
    const layout: ExtensionLayout = { get phone() { return phone.current; }, panels: 'none' };
    app = mount(LocalExtensionsHost, {
      target: document.body, context: new Map([[EXTENSION_LAYOUT, layout]]),
    });
    await vi.waitFor(() => expect(document.querySelectorAll('script[data-local-extension-id]')).toHaveLength(2));
    const host = (window as LocalExtensionHostWindow).rigplaneExtensionHost as LocalExtensionHostApiV3;
    const apis = new Map<string, LocalExtensionHostApiV3>();
    for (const id of ['beta', 'alpha']) {
      host.register({ id, render: (_, api) => { apis.set(id, api); } });
    }
    await vi.waitFor(() => expect(apis.size).toBe(2));
    expect(modeOf('beta')).toBe('dock-right');
    apis.get(owner)!.setKeyboardScope('editor');
    expect(isLocalExtensionKeyboardScopeActive()).toBe(true);

    phone.current = { headerBottom: 60, bottom: 0, height: 160 };
    flushSync();
    expect(modeOf('alpha')).toBe('floating');
    expect(modeOf('beta')).toBe('collapsed');
    expect(isLocalExtensionKeyboardScopeActive()).toBe(owner === 'alpha');

    apis.get('alpha')!.setKeyboardScope('alpha');
    expect(isLocalExtensionKeyboardScopeActive()).toBe(true);
    document.querySelector<HTMLButtonElement>('[aria-label="Restore BETA"]')!.click();
    flushSync();
    expect(modeOf('beta')).toBe('floating');
    expect(modeOf('alpha')).toBe('collapsed');
    expect(isLocalExtensionKeyboardScopeActive()).toBe(false);
    apis.get('alpha')!.setKeyboardScope('alpha');
    expect(isLocalExtensionKeyboardScopeActive()).toBe(false);
    apis.get('beta')!.setKeyboardScope('beta');
    apis.get('alpha')!.setKeyboardScope(null);
    expect(isLocalExtensionKeyboardScopeActive()).toBe(true);

    phone.current = null;
    flushSync();
    expect(modeOf('alpha')).toBe('dock-left');
    expect(modeOf('beta')).toBe('dock-right');
    expect(localStorage.getItem(LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY)).toBe(saved);
  });
});
