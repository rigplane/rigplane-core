import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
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

function setViewport(width: number, height: number) {
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: width });
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: height });
}

async function frames() {
  for (let frame = 0; frame < 3; frame += 1) await new Promise(requestAnimationFrame);
  flushSync();
}

const section = (id: string) =>
  document.querySelector(`[data-local-extension-container="${id}"]`)?.closest('section');
const modeOf = (id: string) => section(id)?.getAttribute('data-local-extension-dock-mode');

beforeEach(() => {
  localStorage.clear();
  setViewport(390, 844);
  const meta = document.createElement('meta');
  meta.name = LOCAL_SUPERVISOR_META_NAME;
  document.head.append(meta);
  // A phone layout is mounted: the single-open rule applies.
  const strip = document.createElement('div');
  strip.className = 'm-tuning-strip';
  document.body.append(strip);
  vi.stubGlobal('fetch', vi.fn(async () =>
    new Response(JSON.stringify(manifest), { status: 200, headers: { 'Content-Type': 'application/json' } })));
});

afterEach(async () => {
  if (app) { await unmount(app); app = undefined; }
  document.body.replaceChildren();
  document.querySelector(`meta[name="${LOCAL_SUPERVISOR_META_NAME}"]`)?.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  setViewport(1024, 768);
});

describe('one phone panel open at a time (MOR-6398)', () => {
  it('collapses a stored second open panel and moves the open one on Restore', async () => {
    localStorage.setItem('rigplane:local-extension-dock-layout:v2', JSON.stringify({
      version: 2,
      extensions: { alpha: { mode: 'floating' }, beta: { mode: 'floating' } },
    }));
    app = mount(LocalExtensionsHost, { target: document.body });
    await vi.waitFor(() => expect((window as LocalExtensionHostWindow).rigplaneExtensionHost).toBeDefined());
    const host = (window as LocalExtensionHostWindow).rigplaneExtensionHost as LocalExtensionHostApiV3;
    host.register({ id: 'alpha', render: () => {} });
    host.register({ id: 'beta', render: () => {} });
    flushSync();
    await frames();

    // The phone keeps the first panel and collapses the rest.
    expect(modeOf('alpha')).toBe('floating');
    expect(modeOf('beta')).toBe('collapsed');
    expect(document.querySelectorAll('.local-extension-pill')).toHaveLength(1);

    // Opening the collapsed panel collapses the first one.
    document.querySelector<HTMLButtonElement>('[aria-label="Restore BETA"]')!.click();
    flushSync();
    await frames();

    expect(modeOf('beta')).toBe('floating');
    expect(modeOf('alpha')).toBe('collapsed');
    expect(document.querySelectorAll('.local-extension-pill')).toHaveLength(1);
    expect(document.querySelector('[aria-label="Restore ALPHA"]')).not.toBeNull();
  });
});
