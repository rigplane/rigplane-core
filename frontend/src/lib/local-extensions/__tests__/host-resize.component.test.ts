import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import LocalExtensionsHost from '../LocalExtensionsHost.svelte';
import { LOCAL_SUPERVISOR_META_NAME } from '../manifest';
import { LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY } from '../dock-layout';
import type { LocalExtensionHostApiV3, LocalExtensionHostWindow, LocalExtensionRegistration } from '../host-api';

const manifest = {
  version: 1,
  host_api: '3.0',
  extensions: ['alpha', 'beta'].map((id) => ({
    id, entry: `/ext/${id}.js`, mount: 'floating-overlay', title: id.toUpperCase(),
  })),
};

let app: ReturnType<typeof mount> | undefined;

function setViewport(width: number, height: number) {
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: width });
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: height });
}

function pointer(type: string, init: { clientX?: number; clientY?: number; pointerId?: number } = {}) {
  const event = new MouseEvent(type, { bubbles: true, cancelable: true, button: 0, clientX: init.clientX, clientY: init.clientY });
  Object.defineProperty(event, 'pointerId', { value: init.pointerId ?? 1 });
  return event;
}

async function start(extra: Partial<LocalExtensionRegistration> = {}) {
  app = mount(LocalExtensionsHost, { target: document.body });
  await vi.waitFor(() => expect((window as LocalExtensionHostWindow).rigplaneExtensionHost).toBeDefined());
  const host = (window as LocalExtensionHostWindow).rigplaneExtensionHost as LocalExtensionHostApiV3;
  for (const id of ['alpha', 'beta']) {
    host.register({ id, render: (container) => { container.textContent = id; }, ...extra });
  }
  await vi.waitFor(() => expect(document.querySelectorAll('section.local-extension-panel')).toHaveLength(2));
}

const panel = (id: string) =>
  document.querySelector<HTMLElement>(`[data-local-extension-container="${id}"]`)!.closest('section')!;
const handle = (id: string, edge: string) =>
  panel(id).querySelector<HTMLElement>(`[data-local-extension-resize="${edge}"]`)!;
const stored = () => JSON.parse(localStorage.getItem(LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY) ?? 'null');

async function resize(id: string, edge: string, from: [number, number], to: [number, number]) {
  handle(id, edge).dispatchEvent(pointer('pointerdown', { clientX: from[0], clientY: from[1] }));
  handle(id, edge).dispatchEvent(pointer('pointermove', { clientX: to[0], clientY: to[1] }));
  flushSync();
  handle(id, edge).dispatchEvent(pointer('pointerup', { clientX: to[0], clientY: to[1] }));
  flushSync();
}

beforeEach(() => {
  localStorage.clear();
  setViewport(1200, 800);
  const meta = document.createElement('meta');
  meta.name = LOCAL_SUPERVISOR_META_NAME;
  document.head.append(meta);
  vi.stubGlobal('fetch', vi.fn(async () =>
    new Response(JSON.stringify(manifest), { status: 200, headers: { 'Content-Type': 'application/json' } })));
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    const host = this.classList.contains('local-extension-host');
    const [left, top] = host ? [0, 0] : [700, 300];
    return { left, top, right: left + 420, bottom: top + 260, width: 420, height: 260, x: left, y: top, toJSON() {} } as DOMRect;
  });
});

afterEach(async () => {
  if (app) { await unmount(app); app = undefined; }
  document.body.replaceChildren();
  document.querySelector(`meta[name="${LOCAL_SUPERVISOR_META_NAME}"]`)?.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  setViewport(1024, 768);
});

describe('floating local extension panels can be resized (MOR-5354)', () => {
  it('opens at a useful default size based on the window', async () => {
    await start();
    expect(panel('alpha').classList.contains('local-extension-panel--sized')).toBe(true);
    expect(panel('alpha').classList.contains('local-extension-panel--free')).toBe(false);
    expect(panel('alpha').style.getPropertyValue('--lx-w')).toBe('560px');
    expect(panel('alpha').style.getPropertyValue('--lx-h')).toBe('600px');
    expect(stored()).toBeNull();
  });

  it('honors a declared preferred size on first open', async () => {
    await start({ preferredSize: { width: 700, height: 500 } });
    expect(panel('alpha').style.getPropertyValue('--lx-w')).toBe('700px');
    expect(panel('alpha').style.getPropertyValue('--lx-h')).toBe('500px');
  });

  it('resizes width and height by the corner, persists and restores after remount', async () => {
    await start();
    await resize('alpha', 'se', [100, 100], [300, 200]);

    expect(panel('alpha').style.getPropertyValue('--lx-w')).toBe('760px');
    // The dragged edge follows the mouse to the viewport edge (188+600+100 > 800),
    // and the resize pins the panel where the gesture left it.
    expect(panel('alpha').style.getPropertyValue('--lx-h')).toBe('612px');
    expect(stored().extensions.alpha).toEqual({
      mode: 'floating',
      position: { x: 60, y: 188 },
      size: { width: 760, height: 612 },
    });
    expect(panel('beta').style.getPropertyValue('--lx-w')).toBe('560px');

    await unmount(app!); app = undefined;
    document.body.replaceChildren();
    await start();
    expect(panel('alpha').style.getPropertyValue('--lx-w')).toBe('760px');
    expect(panel('alpha').style.getPropertyValue('--lx-h')).toBe('612px');
  });

  it('resizes one dimension per edge handle', async () => {
    await start();
    await resize('alpha', 'e', [100, 100], [200, 300]);
    expect(panel('alpha').style.getPropertyValue('--lx-w')).toBe('660px');
    expect(panel('alpha').style.getPropertyValue('--lx-h')).toBe('600px');

    await resize('alpha', 's', [100, 100], [200, 150]);
    expect(panel('alpha').style.getPropertyValue('--lx-w')).toBe('660px');
    // The bottom edge stops at the viewport edge (188 + 650 > 800).
    expect(panel('alpha').style.getPropertyValue('--lx-h')).toBe('612px');
  });

  it('enforces the usable minimum size', async () => {
    await start();
    await resize('alpha', 'se', [100, 100], [-5000, -5000]);
    expect(stored().extensions.alpha.size).toEqual({ width: 320, height: 260 });
  });

  it('clamps a stored size when the window shrinks, without losing it', async () => {
    await start();
    await resize('alpha', 'se', [100, 100], [540, 200]);
    // The bottom edge follows the mouse only as far as the viewport edge.
    expect(stored().extensions.alpha.size).toEqual({ width: 1000, height: 612 });

    setViewport(800, 600);
    window.dispatchEvent(new Event('resize'));
    flushSync();
    expect(panel('alpha').style.getPropertyValue('--lx-w')).toBe('776px');
    expect(panel('alpha').style.getPropertyValue('--lx-h')).toBe('576px');

    setViewport(1200, 800);
    window.dispatchEvent(new Event('resize'));
    flushSync();
    expect(panel('alpha').style.getPropertyValue('--lx-w')).toBe('1000px');
    expect(stored().extensions.alpha.size).toEqual({ width: 1000, height: 612 });
  });

  it('ignores resizes on a narrow (sheet) layout', async () => {
    setViewport(600, 800);
    await start();
    expect(panel('alpha').classList.contains('local-extension-panel--sized')).toBe(false);
    // The placement function lays the sheet out: full width minus the 8px margins.
    expect(panel('alpha').style.getPropertyValue('--lx-w')).toBe('584px');
    await resize('alpha', 'se', [100, 100], [300, 300]);
    expect(stored()).toBeNull();
    expect(panel('alpha').style.getPropertyValue('--lx-w')).toBe('584px');
  });

  it('drops an unfinished resize without saving on lost capture', async () => {
    await start();
    handle('alpha', 'se').dispatchEvent(pointer('pointerdown', { clientX: 100, clientY: 100 }));
    handle('alpha', 'se').dispatchEvent(pointer('pointermove', { clientX: 300, clientY: 300 }));
    handle('alpha', 'se').dispatchEvent(pointer('lostpointercapture'));
    handle('alpha', 'se').dispatchEvent(pointer('pointerup', { clientX: 300, clientY: 300 }));
    flushSync();
    expect(stored()).toBeNull();
    expect(panel('alpha').style.getPropertyValue('--lx-w')).toBe('560px');
  });
});
