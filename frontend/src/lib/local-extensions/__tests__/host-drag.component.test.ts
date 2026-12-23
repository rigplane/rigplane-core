import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import LocalExtensionsHost from '../LocalExtensionsHost.svelte';
import { LOCAL_SUPERVISOR_META_NAME } from '../manifest';
import { LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY } from '../dock-layout';
import type { LocalExtensionHostApiV3, LocalExtensionHostWindow } from '../host-api';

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

async function start() {
  app = mount(LocalExtensionsHost, { target: document.body });
  await vi.waitFor(() => expect((window as LocalExtensionHostWindow).rigplaneExtensionHost).toBeDefined());
  const host = (window as LocalExtensionHostWindow).rigplaneExtensionHost as LocalExtensionHostApiV3;
  for (const id of ['alpha', 'beta']) {
    host.register({ id, render: (container) => { container.textContent = id; } });
  }
  await vi.waitFor(() => expect(document.querySelectorAll('section.local-extension-panel')).toHaveLength(2));
}

const panel = (id: string) =>
  document.querySelector<HTMLElement>(`[data-local-extension-container="${id}"]`)!.closest('section')!;
const header = (id: string) => panel(id).querySelector<HTMLElement>('[data-local-extension-drag-handle]')!;
const stored = () => JSON.parse(localStorage.getItem(LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY) ?? 'null');

async function drag(id: string, from: [number, number], to: [number, number]) {
  header(id).dispatchEvent(pointer('pointerdown', { clientX: from[0], clientY: from[1] }));
  header(id).dispatchEvent(pointer('pointermove', { clientX: to[0], clientY: to[1] }));
  flushSync();
  header(id).dispatchEvent(pointer('pointerup', { clientX: to[0], clientY: to[1] }));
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
  // Default stack place of every panel, as the layout engine would report it.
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

describe('floating local extension panels can be dragged', () => {
  it('has no custom position until the header is dragged', async () => {
    await start();
    expect(panel('alpha').classList.contains('local-extension-panel--free')).toBe(false);
    expect(panel('alpha').style.zIndex).toBe('');
    expect(stored()).toBeNull();
  });

  it('drags by the header, persists the position and restores it after remount', async () => {
    await start();
    await drag('alpha', [750, 320], [450, 220]);

    expect(panel('alpha').classList.contains('local-extension-panel--free')).toBe(true);
    expect(panel('alpha').style.getPropertyValue('--lx-x')).toBe('400px');
    expect(panel('alpha').style.getPropertyValue('--lx-y')).toBe('200px');
    expect(stored().extensions.alpha).toEqual({ mode: 'floating', position: { x: 400, y: 200 } });
    expect(panel('beta').classList.contains('local-extension-panel--free')).toBe(false);

    await unmount(app!); app = undefined;
    document.body.replaceChildren();
    await start();
    expect(panel('alpha').style.getPropertyValue('--lx-x')).toBe('400px');
    expect(panel('alpha').style.getPropertyValue('--lx-y')).toBe('200px');
    expect(panel('beta').classList.contains('local-extension-panel--free')).toBe(false);
  });

  it('clamps the drag so the header stays reachable', async () => {
    await start();
    await drag('alpha', [750, 320], [5000, 5000]);
    expect(stored().extensions.alpha.position).toEqual({ x: 640, y: 760 });
    await drag('alpha', [750, 320], [-5000, -5000]);
    expect(stored().extensions.alpha.position).toEqual({ x: 0, y: 0 });
  });

  it('re-clamps a stored position when the window shrinks, without losing it', async () => {
    await start();
    await drag('alpha', [750, 320], [700, 400]);
    expect(panel('alpha').style.getPropertyValue('--lx-x')).toBe('640px');

    setViewport(800, 600);
    window.dispatchEvent(new Event('resize'));
    flushSync();
    expect(panel('alpha').style.getPropertyValue('--lx-x')).toBe('240px');
    expect(panel('alpha').style.getPropertyValue('--lx-y')).toBe('380px');

    setViewport(1200, 800);
    window.dispatchEvent(new Event('resize'));
    flushSync();
    expect(panel('alpha').style.getPropertyValue('--lx-x')).toBe('640px');
    expect(stored().extensions.alpha.position).toEqual({ x: 640, y: 380 });
  });

  it('brings the dragged or focused panel to the front', async () => {
    await start();
    await drag('alpha', [750, 320], [450, 220]);
    await drag('beta', [750, 320], [650, 420]);
    const z = (id: string) => Number(panel(id).style.zIndex);
    expect(z('beta')).toBeGreaterThan(z('alpha'));

    panel('alpha').dispatchEvent(new FocusEvent('focusin', { bubbles: true }));
    flushSync();
    expect(z('alpha')).toBeGreaterThan(z('beta'));
  });

  it('raises a never-moved floating panel when it is used', async () => {
    await start();
    panel('alpha').dispatchEvent(new FocusEvent('focusin', { bubbles: true }));
    flushSync();
    expect(panel('alpha').style.zIndex).toBe('3');
    panel('beta').dispatchEvent(new FocusEvent('focusin', { bubbles: true }));
    flushSync();
    expect(Number(panel('beta').style.zIndex)).toBeGreaterThan(Number(panel('alpha').style.zIndex));
  });

  it('does not start a drag from the dock buttons and keeps docking working', async () => {
    await start();
    const dockRight = panel('alpha').querySelector<HTMLButtonElement>('button[aria-label="Dock ALPHA right"]')!;
    dockRight.dispatchEvent(pointer('pointerdown', { clientX: 10, clientY: 10 }));
    dockRight.dispatchEvent(pointer('pointermove', { clientX: 90, clientY: 90 }));
    dockRight.dispatchEvent(pointer('pointerup', { clientX: 90, clientY: 90 }));
    dockRight.click();
    flushSync();
    expect(panel('alpha').dataset.localExtensionDockMode).toBe('dock-right');
    expect(stored().extensions.alpha).toEqual({ mode: 'dock-right' });
  });

  it('Float returns a moved panel to its default place', async () => {
    await start();
    await drag('alpha', [750, 320], [450, 220]);
    panel('alpha').querySelector<HTMLButtonElement>('button[aria-label="Float ALPHA"]')!.click();
    flushSync();
    expect(panel('alpha').classList.contains('local-extension-panel--free')).toBe(false);
    expect(stored().extensions.alpha).toEqual({ mode: 'floating' });
  });

  it('ignores drags on a narrow (sheet) layout', async () => {
    setViewport(600, 800);
    await start();
    await drag('alpha', [100, 100], [200, 200]);
    expect(stored()).toBeNull();
  });

  it('measures the host element, not the window, so a saved position cannot hide the header', async () => {
    localStorage.setItem(LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY, JSON.stringify({
      version: 2, extensions: { alpha: { mode: 'floating', position: { x: 100, y: 780 } } },
    }));
    let hostHeight = 600; // below a 40 px app title bar in an 800 px window
    vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockImplementation(function (this: HTMLElement) {
      return this.classList.contains('local-extension-host') ? hostHeight : 0;
    });
    let notify: () => void = () => {};
    vi.stubGlobal('ResizeObserver', class {
      constructor(callback: () => void) { notify = callback; }
      observe() {} unobserve() {} disconnect() {}
    });
    await start();
    expect(panel('alpha').style.getPropertyValue('--lx-y')).toBe('560px');

    hostHeight = 400; // the host's bounds change without a window resize
    notify();
    flushSync();
    expect(panel('alpha').style.getPropertyValue('--lx-y')).toBe('360px');
  });

  it('clamps the live drag preview after a window resize', async () => {
    await start();
    header('alpha').dispatchEvent(pointer('pointerdown', { clientX: 750, clientY: 320 }));
    header('alpha').dispatchEvent(pointer('pointermove', { clientX: 1150, clientY: 700 }));
    flushSync();
    expect(panel('alpha').style.getPropertyValue('--lx-x')).toBe('640px');

    setViewport(600 + 161, 500);
    window.dispatchEvent(new Event('resize'));
    flushSync();
    expect(panel('alpha').style.getPropertyValue('--lx-x')).toBe('201px');
    expect(panel('alpha').style.getPropertyValue('--lx-y')).toBe('460px');
    header('alpha').dispatchEvent(pointer('pointerup', { clientX: 1150, clientY: 700 }));
    expect(stored().extensions.alpha.position).toEqual({ x: 201, y: 460 });
  });

  it('lets one pointer own a drag: a second pointer cannot take over or save', async () => {
    await start();
    header('alpha').dispatchEvent(pointer('pointerdown', { clientX: 750, clientY: 320, pointerId: 1 }));
    header('alpha').dispatchEvent(pointer('pointerdown', { clientX: 100, clientY: 100, pointerId: 2 }));
    header('alpha').dispatchEvent(pointer('pointermove', { clientX: 650, clientY: 220, pointerId: 2 }));
    header('alpha').dispatchEvent(pointer('pointerup', { clientX: 650, clientY: 220, pointerId: 2 }));
    flushSync();
    expect(stored()).toBeNull();
    expect(panel('alpha').classList.contains('local-extension-panel--free')).toBe(false);

    header('alpha').dispatchEvent(pointer('pointermove', { clientX: 650, clientY: 220, pointerId: 1 }));
    header('alpha').dispatchEvent(pointer('pointerup', { clientX: 650, clientY: 220, pointerId: 1 }));
    flushSync();
    expect(stored().extensions.alpha.position).toEqual({ x: 600, y: 200 });
  });

  it('ends an unfinished drag without saving on lost capture, cancel or header removal', async () => {
    await start();
    header('alpha').dispatchEvent(pointer('pointerdown', { clientX: 750, clientY: 320 }));
    header('alpha').dispatchEvent(pointer('pointermove', { clientX: 650, clientY: 220 }));
    header('alpha').dispatchEvent(pointer('lostpointercapture'));
    header('alpha').dispatchEvent(pointer('pointerup', { clientX: 650, clientY: 220 }));
    flushSync();
    expect(stored()).toBeNull();
    expect(panel('alpha').classList.contains('local-extension-panel--free')).toBe(false);

    header('alpha').dispatchEvent(pointer('pointerdown', { clientX: 750, clientY: 320 }));
    header('alpha').dispatchEvent(pointer('pointermove', { clientX: 650, clientY: 220 }));
    header('alpha').dispatchEvent(pointer('pointercancel'));
    flushSync();
    expect(stored()).toBeNull();

    // Collapse mid-drag ends it (the panel hides, its pill leaves the section);
    // a later restore must not resume the drag.
    header('alpha').dispatchEvent(pointer('pointerdown', { clientX: 750, clientY: 320 }));
    header('alpha').dispatchEvent(pointer('pointermove', { clientX: 650, clientY: 220 }));
    panel('alpha').querySelector<HTMLButtonElement>('button[aria-label="Collapse ALPHA"]')!.click();
    flushSync();
    document.querySelector<HTMLButtonElement>('button[aria-label="Restore ALPHA"]')!.click();
    flushSync();
    expect(panel('alpha').classList.contains('local-extension-panel--free')).toBe(false);
    expect(stored().extensions.alpha).toEqual({ mode: 'floating' });
  });
});
