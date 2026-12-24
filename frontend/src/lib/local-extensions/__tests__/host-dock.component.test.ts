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
const handle = (id: string, edge: string) =>
  panel(id).querySelector<HTMLElement>(`[data-local-extension-resize="${edge}"]`)!;
const dockButton = (id: string, label: string) =>
  panel(id).querySelector<HTMLButtonElement>(`button[aria-label="Dock ${id.toUpperCase()} ${label}"]`)!;
const stored = () => JSON.parse(localStorage.getItem(LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY) ?? 'null');

async function resize(id: string, edge: string, from: [number, number], to: [number, number]) {
  handle(id, edge).dispatchEvent(pointer('pointerdown', { clientX: from[0], clientY: from[1] }));
  handle(id, edge).dispatchEvent(pointer('pointermove', { clientX: to[0], clientY: to[1] }));
  flushSync();
  handle(id, edge).dispatchEvent(pointer('pointerup', { clientX: to[0], clientY: to[1] }));
  flushSync();
}

async function drag(id: string, from: [number, number], to: [number, number]) {
  header(id).dispatchEvent(pointer('pointerdown', { clientX: from[0], clientY: from[1] }));
  header(id).dispatchEvent(pointer('pointermove', { clientX: to[0], clientY: to[1] }));
  flushSync();
  header(id).dispatchEvent(pointer('pointerup', { clientX: to[0], clientY: to[1] }));
  flushSync();
}

async function remount() {
  await unmount(app!); app = undefined;
  document.body.replaceChildren();
  await start();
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

// Geometry reference at 1200x800: a side dock is 408px wide, 776px tall at x=780;
// the bottom dock is 360px tall at y=428, 1176px wide.
describe('docked local extension panels resize and move along their side (MOR-6343)', () => {
  it('resizes a side-docked panel by its free edge and keeps the size after a remount', async () => {
    await start();
    dockButton('alpha', 'right').click();
    flushSync();
    expect(panel('alpha').style.getPropertyValue('--lx-w')).toBe('408px');
    expect(panel('alpha').style.getPropertyValue('--lx-x')).toBe('780px');

    await resize('alpha', 'w', [700, 400], [640, 400]);
    expect(panel('alpha').style.getPropertyValue('--lx-w')).toBe('468px');
    expect(panel('alpha').style.getPropertyValue('--lx-x')).toBe('720px');
    expect(stored().extensions.alpha).toEqual({
      mode: 'dock-right',
      dock: { 'dock-right': { cross: 468, main: 776, offset: 0 } },
    });

    await remount();
    expect(panel('alpha').style.getPropertyValue('--lx-w')).toBe('468px');
    expect(panel('alpha').style.getPropertyValue('--lx-x')).toBe('720px');
  });

  it('shortens a docked panel by a corner, moves it by the header, and keeps both after collapse and a remount', async () => {
    await start();
    dockButton('alpha', 'right').click();
    flushSync();
    // Filling its whole side, the panel cannot be moved along it.
    expect(header('alpha').classList.contains('local-extension-header--draggable')).toBe(false);

    await resize('alpha', 'sw', [700, 700], [700, 500]);
    expect(panel('alpha').style.getPropertyValue('--lx-h')).toBe('576px');
    expect(panel('alpha').style.getPropertyValue('--lx-y')).toBe('12px');
    expect(header('alpha').classList.contains('local-extension-header--draggable')).toBe(true);

    await drag('alpha', [800, 30], [800, 130]);
    expect(panel('alpha').style.getPropertyValue('--lx-y')).toBe('112px');
    expect(stored().extensions.alpha).toEqual({
      mode: 'dock-right',
      dock: { 'dock-right': { cross: 408, main: 576, offset: 100 } },
    });

    panel('alpha').querySelector<HTMLButtonElement>('button[aria-label="Collapse ALPHA"]')!.click();
    flushSync();
    expect(stored().extensions.alpha).toEqual({
      mode: 'collapsed',
      lastOpenMode: 'dock-right',
      dock: { 'dock-right': { cross: 408, main: 576, offset: 100 } },
    });
    document.querySelector<HTMLButtonElement>('button[aria-label="Restore ALPHA"]')!.click();
    flushSync();
    expect(panel('alpha').style.getPropertyValue('--lx-y')).toBe('112px');
    expect(panel('alpha').style.getPropertyValue('--lx-h')).toBe('576px');

    await remount();
    expect(panel('alpha').style.getPropertyValue('--lx-y')).toBe('112px');
    expect(panel('alpha').style.getPropertyValue('--lx-h')).toBe('576px');
    expect(panel('alpha').style.getPropertyValue('--lx-w')).toBe('408px');
  });

  it('stops a resize and a move at the neighbour on the same side, which keeps its place', async () => {
    await start();
    dockButton('alpha', 'right').click();
    dockButton('beta', 'right').click();
    flushSync();
    expect(panel('alpha').style.getPropertyValue('--lx-h')).toBe('384px');
    expect(panel('beta').style.getPropertyValue('--lx-y')).toBe('404px');

    // Growing into the neighbour stops at it; the neighbour is stored where it was.
    await resize('alpha', 'sw', [700, 300], [700, 800]);
    expect(panel('alpha').style.getPropertyValue('--lx-h')).toBe('384px');
    expect(stored().extensions.alpha.dock).toEqual({ 'dock-right': { cross: 408, main: 384, offset: 0 } });
    expect(stored().extensions.beta.dock).toEqual({ 'dock-right': { cross: 408, main: 384, offset: 392 } });

    // Shrinking leaves the neighbour in place; a later move still stops at it.
    await resize('alpha', 'sw', [700, 300], [700, 200]);
    expect(panel('alpha').style.getPropertyValue('--lx-h')).toBe('284px');
    expect(panel('beta').style.getPropertyValue('--lx-y')).toBe('404px');

    await drag('alpha', [800, 30], [800, 330]);
    expect(panel('alpha').style.getPropertyValue('--lx-y')).toBe('112px');
    expect(stored().extensions.alpha.dock).toEqual({ 'dock-right': { cross: 408, main: 284, offset: 100 } });
  });

  it('resizes a bottom-docked panel by its top edge and corner, then moves it along the side', async () => {
    await start();
    dockButton('alpha', 'bottom').click();
    flushSync();
    expect(panel('alpha').style.getPropertyValue('--lx-y')).toBe('428px');
    expect(panel('alpha').style.getPropertyValue('--lx-h')).toBe('360px');

    await resize('alpha', 'n', [600, 428], [600, 388]);
    expect(panel('alpha').style.getPropertyValue('--lx-y')).toBe('388px');
    expect(panel('alpha').style.getPropertyValue('--lx-h')).toBe('400px');

    // A corner changes width and height together; the panel stays on its side.
    await resize('alpha', 'ne', [1188, 388], [888, 388]);
    expect(panel('alpha').style.getPropertyValue('--lx-w')).toBe('876px');
    expect(panel('alpha').style.getPropertyValue('--lx-h')).toBe('400px');
    expect(panel('alpha').style.getPropertyValue('--lx-x')).toBe('12px');

    // Narrower than its side, the panel moves along it by the header.
    await drag('alpha', [400, 400], [500, 400]);
    expect(panel('alpha').style.getPropertyValue('--lx-x')).toBe('112px');
    expect(stored().extensions.alpha).toEqual({
      mode: 'dock-bottom',
      dock: { 'dock-bottom': { cross: 400, main: 876, offset: 100 } },
    });
  });

  it('ignores docked resize and move on a narrow (sheet) layout', async () => {
    setViewport(600, 800);
    await start();
    dockButton('alpha', 'right').click();
    flushSync();
    await resize('alpha', 'w', [100, 100], [40, 100]);
    await drag('alpha', [100, 100], [100, 200]);
    expect(stored().extensions.alpha).toEqual({ mode: 'dock-right' });
  });
});
