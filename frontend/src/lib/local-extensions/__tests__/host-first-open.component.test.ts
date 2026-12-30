import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import LocalExtensionsHost from '../LocalExtensionsHost.svelte';
import { LOCAL_SUPERVISOR_META_NAME, type LocalExtensionManifest } from '../manifest';
import type { LocalExtensionHostApiV3, LocalExtensionHostWindow, LocalExtensionRegistration } from '../host-api';
import {
  LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY,
  localExtensionRectsOverlap,
  placeLocalExtensionClear,
  type LocalExtensionRect,
} from '../dock-layout';
import { isLocalExtensionKeyboardScopeActive } from '../keyboard-scope';
import { UNKEY_ATTRIBUTE } from '../../transmit-capabilities';

const manifest: LocalExtensionManifest = {
  version: 1,
  host_api: '3.0',
  extensions: [{ id: 'alpha', entry: '/ext/alpha.js', mount: 'floating-overlay', title: 'ALPHA' }],
};

let app: ReturnType<typeof mount> | undefined;
let button: { left: number; top: number };

function setViewport(width: number, height: number) {
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: width });
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: height });
}

const rect = (left: number, top: number, width: number, height: number) =>
  ({ left, top, width, height, right: left + width, bottom: top + height, x: left, y: top, toJSON() {} }) as DOMRect;
const panel = () => document.querySelector<HTMLElement>('section.local-extension-panel')!;
const place = () => panel().style.getPropertyValue('--lx-x');
async function frames() {
  for (let frame = 0; frame < 3; frame += 1) await new Promise(requestAnimationFrame);
  flushSync();
}
function addUnkey() {
  const row = document.createElement('div');
  row.append(document.createElement('button'));
  row.firstElementChild!.setAttribute(UNKEY_ATTRIBUTE, '');
  document.body.append(row);
  return row;
}
async function start(render: LocalExtensionRegistration['render'] = () => {}) {
  app = mount(LocalExtensionsHost, { target: document.body });
  await vi.waitFor(() => expect((window as LocalExtensionHostWindow).rigplaneExtensionHost).toBeDefined());
  const host = (window as LocalExtensionHostWindow).rigplaneExtensionHost as LocalExtensionHostApiV3;
  await vi.waitFor(() => {
    host.register({ id: 'alpha', render });
    flushSync();
    expect(panel()).not.toBeNull();
  });
  await frames();
}

beforeEach(() => {
  localStorage.clear();
  setViewport(1600, 900);
  button = { left: 1378, top: 381 };
  const meta = document.createElement('meta');
  meta.name = LOCAL_SUPERVISOR_META_NAME;
  document.head.append(meta);
  vi.stubGlobal('fetch', vi.fn(async () =>
    new Response(JSON.stringify(manifest), { status: 200, headers: { 'Content-Type': 'application/json' } })));
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
    if (this.hasAttribute(UNKEY_ATTRIBUTE)) return rect(button.left, button.top, 206, 28);
    if (this.classList.contains('local-extension-host')) return rect(0, 0, window.innerWidth, window.innerHeight);
    const style = (this as HTMLElement).style;
    const [x, y, width, height] = ['--lx-x', '--lx-y', '--lx-w', '--lx-h']
      .map((property) => parseInt(style.getPropertyValue(property), 10));
    return rect(x, y, width, height);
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

describe('first-open place of a floating window (MOR-6412)', () => {
  it('moves clear when the buttons first appear after the window', async () => {
    await start();
    expect(place()).toBe('1028px');
    const unkey = addUnkey();
    await frames();
    expect(place()).toBe('810px');
    expect(localStorage.getItem(LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY)).toBeNull();

    unkey.remove();
    panel().querySelector<HTMLButtonElement>('[aria-label="Collapse ALPHA"]')!.click();
    flushSync();
    document.querySelector<HTMLButtonElement>('[aria-label="Restore ALPHA"]')!.click();
    await frames();
    expect(place()).toBe('810px');
  });

  it('keeps a rendered panel and releases its keyboard when a late control forces it to collapse', async () => {
    setViewport(390, 844);
    button = { left: 165, top: 725 };
    const dispose = vi.fn();
    const render = vi.fn<LocalExtensionRegistration['render']>((container) => {
      container.append(document.createElement('input'));
      return dispose;
    });
    await start(render);
    const [content, api] = render.mock.calls[0];
    const input = content.querySelector('input')!;
    input.value = 'unsent draft';
    content.scrollTop = 42;
    input.focus();
    api.setKeyboardScope('alpha');
    expect(document.activeElement).toBe(input);
    expect(isLocalExtensionKeyboardScopeActive()).toBe(true);

    addUnkey();
    await frames();
    expect(panel().dataset.localExtensionDockMode).toBe('collapsed');
    expect(panel().inert).toBe(true);
    expect(document.activeElement).toBe(document.body);
    expect(isLocalExtensionKeyboardScopeActive()).toBe(false);
    api.setKeyboardScope('alpha');
    expect(isLocalExtensionKeyboardScopeActive()).toBe(false);
    expect(localStorage.getItem(LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY)).toBeNull();

    document.querySelector<HTMLButtonElement>('[aria-label="Restore ALPHA"]')!.click();
    await frames();
    expect(panel().dataset.localExtensionDockMode).toBe('floating');
    expect(panel().querySelector('[data-local-extension-container]')).toBe(content);
    expect(content.querySelector('input')).toBe(input);
    expect(input.value).toBe('unsent draft');
    expect(content.scrollTop).toBe(42);
    expect(render).toHaveBeenCalledTimes(1);
    expect(dispose).not.toHaveBeenCalled();
  });

  it('is placed again when the window size changes', async () => {
    addUnkey();
    await start();
    expect(place()).toBe('810px');
    button = { left: 1058, top: 374 };
    setViewport(1280, 800);
    window.dispatchEvent(new Event('resize'));
    await frames();
    expect(place()).toBe('490px');
  });

  it('stops watching once the buttons have been seen: a scroll or a page change does not move it', async () => {
    addUnkey();
    await start();
    const searches = vi.spyOn(Document.prototype, 'querySelectorAll');
    const measured = vi.mocked(Element.prototype.getBoundingClientRect);
    measured.mockClear();
    button = { left: 900, top: 381 };
    addUnkey().remove();
    document.dispatchEvent(new Event('scroll'));
    await frames();
    expect(place()).toBe('810px');
    expect(searches).not.toHaveBeenCalled();
    expect(measured).not.toHaveBeenCalled();
  });

  it('does not search or measure the page for unrelated changes while the buttons are missing', async () => {
    await start();
    const searches = vi.spyOn(Document.prototype, 'querySelectorAll');
    const measured = vi.mocked(Element.prototype.getBoundingClientRect);
    measured.mockClear();
    document.body.append(document.createElement('span'));
    await frames();
    expect(searches).not.toHaveBeenCalled();
    expect(measured).not.toHaveBeenCalled();
  });
});

const placeClear = (
  size: { width: number; height: number },
  viewport: { width: number; height: number },
  keepClear: LocalExtensionRect[],
  others: LocalExtensionRect[] = [],
) => {
  const position = placeLocalExtensionClear(size, viewport, keepClear, others);
  return position && { ...position, ...size };
};

describe('placeLocalExtensionClear (MOR-6412)', () => {
  const size = { width: 560, height: 600 };

  it.each([
    { viewport: { width: 1600, height: 900 }, button: { x: 1380, y: 700, width: 200, height: 32 } },
    { viewport: { width: 1280, height: 800 }, button: { x: 1060, y: 600, width: 200, height: 32 } },
  ])('stays inside $viewport.width x $viewport.height and off the button', ({ viewport, button }) => {
    const rect = placeClear(size, viewport, [button])!;
    expect(localExtensionRectsOverlap(rect, button)).toBe(false);
    expect(rect.x).toBeGreaterThanOrEqual(0);
    expect(rect.y).toBeGreaterThanOrEqual(0);
    expect(rect.x + rect.width).toBeLessThanOrEqual(viewport.width);
    expect(rect.y + rect.height).toBeLessThanOrEqual(viewport.height);
  });

  it('keeps the bottom-right place when nothing is in the way', () => {
    expect(placeLocalExtensionClear(size, { width: 1600, height: 900 }, [])).toEqual({ x: 1028, y: 288 });
  });

  it('avoids another window when there is room for both', () => {
    const button = { x: 1380, y: 700, width: 200, height: 32 };
    const other = { x: 812, y: 288, width: 560, height: 600 };
    const rect = placeClear(size, { width: 1600, height: 900 }, [button], [other])!;
    expect(localExtensionRectsOverlap(rect, button)).toBe(false);
    expect(localExtensionRectsOverlap(rect, other)).toBe(false);
  });

  it('returns null when no place clears the button', () => {
    expect(placeLocalExtensionClear(
      { width: 560, height: 366 }, { width: 800, height: 390 }, [{ x: 380, y: 180, width: 60, height: 44 }],
    )).toBeNull();
  });
});
