import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import LocalExtensionsHost from '../LocalExtensionsHost.svelte';
import { LOCAL_SUPERVISOR_META_NAME } from '../manifest';
import { LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY } from '../dock-layout';
import { isLocalExtensionKeyboardScopeActive, resetLocalExtensionKeyboardScope } from '../keyboard-scope';
import { shouldIgnoreEvent } from '../../../components-v2/layout/keyboard-map';
import type { LocalExtensionHostApiV3, LocalExtensionHostWindow, LocalExtensionRegistration } from '../host-api';

const manifest = {
  version: 1,
  host_api: '3.0',
  extensions: ['alpha', 'beta'].map((id) => ({
    id, entry: `/ext/${id}.js`, mount: 'floating-overlay', title: id.toUpperCase(),
  })),
};

let app: ReturnType<typeof mount> | undefined;
const renderSpies: Record<string, Mock<LocalExtensionRegistration['render']>> = {};
const disposeSpies: Record<string, Mock<() => void>> = {};

function setViewport(width: number, height: number) {
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: width });
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: height });
}

async function start() {
  app = mount(LocalExtensionsHost, { target: document.body });
  await vi.waitFor(() => expect((window as LocalExtensionHostWindow).rigplaneExtensionHost).toBeDefined());
  const host = (window as LocalExtensionHostWindow).rigplaneExtensionHost as LocalExtensionHostApiV3;
  for (const id of ['alpha', 'beta']) {
    host.register({ id, render: renderSpies[id] });
  }
  await vi.waitFor(() => expect(document.querySelectorAll('section.local-extension-panel')).toHaveLength(2));
}

const container = (id: string) =>
  document.querySelector<HTMLElement>(`[data-local-extension-container="${id}"]`)!;
const panel = (id: string) => container(id).closest('section')!;
const headerButton = (id: string, label: string) =>
  panel(id).querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`)!;
const stored = () => JSON.parse(localStorage.getItem(LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY) ?? 'null');

beforeEach(() => {
  localStorage.clear();
  setViewport(1200, 800);
  const meta = document.createElement('meta');
  meta.name = LOCAL_SUPERVISOR_META_NAME;
  document.head.append(meta);
  vi.stubGlobal('fetch', vi.fn(async () =>
    new Response(JSON.stringify(manifest), { status: 200, headers: { 'Content-Type': 'application/json' } })));
  for (const id of ['alpha', 'beta']) {
    disposeSpies[id] = vi.fn<() => void>();
    renderSpies[id] = vi.fn<LocalExtensionRegistration['render']>((node) => {
      const input = document.createElement('input');
      input.dataset.draft = id;
      node.append(input);
      const scroller = document.createElement('div');
      scroller.dataset.scroller = id;
      node.append(scroller);
      // One extension appends its own button to the host header during render.
      const tool = document.createElement('button');
      tool.dataset.extensionTool = id;
      node.closest('section')?.querySelector('.local-extension-tools')?.append(tool);
      return disposeSpies[id];
    });
  }
});

afterEach(async () => {
  if (app) { await unmount(app); app = undefined; }
  document.body.replaceChildren();
  document.querySelector(`meta[name="${LOCAL_SUPERVISOR_META_NAME}"]`)?.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  setViewport(1024, 768);
});

describe('local extension panels keep their place and content (MOR-6341)', () => {
  it('keeps one DOM node per panel across dock, collapse, restore and a dock change', async () => {
    await start();
    await vi.waitFor(() => {
      expect(renderSpies.alpha).toHaveBeenCalledTimes(1);
      expect(renderSpies.beta).toHaveBeenCalledTimes(1);
    });

    const containerA = container('alpha');
    const containerB = container('beta');
    const inputA = containerA.querySelector<HTMLInputElement>('input[data-draft="alpha"]')!;
    const scrollerA = containerA.querySelector<HTMLElement>('[data-scroller="alpha"]')!;
    inputA.value = 'draft text';
    scrollerA.scrollTop = 42;

    headerButton('alpha', 'Dock ALPHA right').click();
    headerButton('beta', 'Dock BETA right').click();
    flushSync();
    expect(panel('alpha').dataset.localExtensionDockMode).toBe('dock-right');
    expect(container('alpha')).toBe(containerA);
    expect(container('beta')).toBe(containerB);
    expect(renderSpies.alpha).toHaveBeenCalledTimes(1);
    expect(renderSpies.beta).toHaveBeenCalledTimes(1);
    expect(disposeSpies.alpha).not.toHaveBeenCalled();
    expect(disposeSpies.beta).not.toHaveBeenCalled();

    headerButton('alpha', 'Collapse ALPHA').click();
    flushSync();
    expect(panel('alpha').dataset.localExtensionDockMode).toBe('collapsed');
    expect(stored().extensions.alpha).toEqual({ mode: 'collapsed', lastOpenMode: 'dock-right' });
    expect(document.querySelector('button[aria-label="Restore ALPHA"]')).not.toBeNull();
    // The panel stays mounted and hidden; content, draft and scroll survive.
    expect(container('alpha')).toBe(containerA);
    expect(container('alpha').querySelector('input[data-draft="alpha"]')).toBe(inputA);
    expect(inputA.value).toBe('draft text');
    expect(container('alpha').querySelector('[data-scroller="alpha"]')).toBe(scrollerA);
    expect(scrollerA.scrollTop).toBe(42);
    expect(panel('alpha').querySelector('button[data-extension-tool="alpha"]')).not.toBeNull();
    expect(renderSpies.alpha).toHaveBeenCalledTimes(1);
    expect(disposeSpies.alpha).not.toHaveBeenCalled();

    document.querySelector<HTMLButtonElement>('button[aria-label="Restore ALPHA"]')!.click();
    flushSync();
    // Restore returns to the last open mode, not always to floating.
    expect(panel('alpha').dataset.localExtensionDockMode).toBe('dock-right');
    expect(container('alpha')).toBe(containerA);
    expect(container('alpha').querySelector('input[data-draft="alpha"]')).toBe(inputA);
    expect(inputA.value).toBe('draft text');
    expect(scrollerA.scrollTop).toBe(42);
    expect(panel('alpha').querySelector('button[data-extension-tool="alpha"]')).not.toBeNull();
    expect(renderSpies.alpha).toHaveBeenCalledTimes(1);
    expect(disposeSpies.alpha).not.toHaveBeenCalled();

    headerButton('alpha', 'Dock ALPHA bottom').click();
    flushSync();
    expect(panel('alpha').dataset.localExtensionDockMode).toBe('dock-bottom');
    expect(container('alpha')).toBe(containerA);
    expect(container('alpha').querySelector('input[data-draft="alpha"]')).toBe(inputA);
    expect(renderSpies.alpha).toHaveBeenCalledTimes(1);
    expect(renderSpies.beta).toHaveBeenCalledTimes(1);
    expect(disposeSpies.alpha).not.toHaveBeenCalled();
    expect(disposeSpies.beta).not.toHaveBeenCalled();
  });

  it('floats a docked panel back to its stored place; Float again resets it', async () => {
    localStorage.setItem(LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY, JSON.stringify({
      version: 2,
      extensions: { alpha: { mode: 'floating', position: { x: 100, y: 120 } } },
    }));
    await start();
    await vi.waitFor(() => expect(renderSpies.alpha).toHaveBeenCalledTimes(1));

    headerButton('alpha', 'Dock ALPHA right').click();
    flushSync();
    headerButton('alpha', 'Float ALPHA').click();
    flushSync();
    expect(panel('alpha').dataset.localExtensionDockMode).toBe('floating');
    expect(stored().extensions.alpha.position).toEqual({ x: 100, y: 120 });
    expect(panel('alpha').style.getPropertyValue('--lx-x')).toBe('100px');

    headerButton('alpha', 'Float ALPHA').click();
    flushSync();
    expect(stored().extensions.alpha.position).toBeUndefined();
  });

  it('renders a stored-collapsed panel only on first open', async () => {
    localStorage.setItem(LOCAL_EXTENSION_DOCK_LAYOUT_STORAGE_KEY, JSON.stringify({
      version: 2,
      extensions: {
        alpha: { mode: 'collapsed', lastOpenMode: 'dock-right' },
        // Written before this change: no lastOpenMode, restores to floating.
        beta: { mode: 'collapsed' },
      },
    }));
    await start();
    expect(renderSpies.alpha).not.toHaveBeenCalled();
    expect(renderSpies.beta).not.toHaveBeenCalled();

    document.querySelector<HTMLButtonElement>('button[aria-label="Restore ALPHA"]')!.click();
    flushSync();
    expect(panel('alpha').dataset.localExtensionDockMode).toBe('dock-right');
    await vi.waitFor(() => expect(renderSpies.alpha).toHaveBeenCalledTimes(1));
    expect(renderSpies.beta).not.toHaveBeenCalled();

    document.querySelector<HTMLButtonElement>('button[aria-label="Restore BETA"]')!.click();
    flushSync();
    expect(panel('beta').dataset.localExtensionDockMode).toBe('floating');
    await vi.waitFor(() => expect(renderSpies.beta).toHaveBeenCalledTimes(1));
  });

  it('renders once and disposes that render when registered twice in one turn', async () => {
    await start();
    const host = (window as LocalExtensionHostWindow).rigplaneExtensionHost as LocalExtensionHostApiV3;
    renderSpies.alpha.mockClear();
    disposeSpies.alpha.mockClear();
    host.register({ id: 'alpha', render: renderSpies.alpha });
    host.register({ id: 'alpha', render: renderSpies.alpha });
    await vi.waitFor(() => expect(renderSpies.alpha).toHaveBeenCalled());
    flushSync();
    // The earlier render is disposed once; the two calls above render once.
    expect(disposeSpies.alpha).toHaveBeenCalledTimes(1);
    expect(renderSpies.alpha).toHaveBeenCalledTimes(1);
  });

  it('disposes a render that registered its own replacement', async () => {
    await start();
    const host = (window as LocalExtensionHostWindow).rigplaneExtensionHost as LocalExtensionHostApiV3;
    renderSpies.alpha.mockClear();
    const replaced = vi.fn<() => void>();
    host.register({
      id: 'alpha',
      render: () => {
        host.register({ id: 'alpha', render: renderSpies.alpha });
        return replaced;
      },
    });
    await vi.waitFor(() => expect(renderSpies.alpha).toHaveBeenCalledTimes(1));
    flushSync();
    expect(replaced).toHaveBeenCalledTimes(1);
  });

  it('gives the keyboard back to the radio when a panel is collapsed', async () => {
    await start();
    resetLocalExtensionKeyboardScope();
    const draft = container('alpha').querySelector('input')!;
    draft.focus();
    expect(shouldIgnoreEvent(document.activeElement)).toBe(true);

    headerButton('alpha', 'Collapse alpha').click();
    flushSync();

    expect(document.activeElement).toBe(document.body);
    expect(shouldIgnoreEvent(document.activeElement)).toBe(false);
  });

  it('refuses a keyboard scope from a collapsed extension', async () => {
    await start();
    resetLocalExtensionKeyboardScope();
    const alphaApi = renderSpies.alpha.mock.calls.at(-1)![1];
    headerButton('alpha', 'Collapse alpha').click();
    flushSync();

    alphaApi.setKeyboardScope('alpha');
    expect(isLocalExtensionKeyboardScopeActive()).toBe(false);

    document.querySelector<HTMLButtonElement>('button[aria-label="Restore alpha"]')!.click();
    flushSync();
    alphaApi.setKeyboardScope('alpha');
    expect(isLocalExtensionKeyboardScopeActive()).toBe(true);
    alphaApi.setKeyboardScope(null);
    expect(isLocalExtensionKeyboardScopeActive()).toBe(false);
  });

  it('refuses the window-wide keyboard scope while every panel is collapsed', async () => {
    await start();
    resetLocalExtensionKeyboardScope();
    headerButton('alpha', 'Collapse alpha').click();
    headerButton('beta', 'Collapse beta').click();
    flushSync();

    (window as LocalExtensionHostWindow).rigplaneExtensionHost!.setKeyboardScope('alpha');
    expect(isLocalExtensionKeyboardScopeActive()).toBe(false);
  });

  it('shows after Restore the text an extension received while collapsed', async () => {
    await start();
    const host = (window as LocalExtensionHostWindow).rigplaneExtensionHost as LocalExtensionHostApiV3;
    // Like a decoder console: its live feed writes into the DOM it rendered and
    // stops for good once the render is disposed.
    let receive: (text: string) => void = () => {};
    const render = vi.fn<LocalExtensionRegistration['render']>((node) => {
      const transcript = document.createElement('pre');
      node.append(transcript);
      let disposed = false;
      receive = (text) => { if (!disposed) transcript.textContent += text; };
      return () => { disposed = true; };
    });
    host.register({ id: 'alpha', render });
    await vi.waitFor(() => expect(render).toHaveBeenCalled());
    receive('CQ CQ ');

    headerButton('alpha', 'Collapse alpha').click();
    flushSync();
    receive('DE K1ABC ');
    document.querySelector<HTMLButtonElement>('button[aria-label="Restore alpha"]')!.click();
    flushSync();

    expect(container('alpha').querySelector('pre')!.textContent).toBe('CQ CQ DE K1ABC ');
    expect(render).toHaveBeenCalledTimes(1);
  });

  it('gives the keyboard scope again on focus after Restore', async () => {
    await start();
    resetLocalExtensionKeyboardScope();
    const host = (window as LocalExtensionHostWindow).rigplaneExtensionHost as LocalExtensionHostApiV3;
    let field: HTMLInputElement | undefined;
    let ask: () => void = () => {};
    const render = vi.fn<LocalExtensionRegistration['render']>((node, api) => {
      field = document.createElement('input');
      ask = () => api.setKeyboardScope('alpha');
      field.addEventListener('focus', () => ask());
      field.addEventListener('blur', () => api.setKeyboardScope(null));
      node.append(field);
    });
    host.register({ id: 'alpha', render });
    await vi.waitFor(() => expect(render).toHaveBeenCalled());
    field!.focus();
    expect(isLocalExtensionKeyboardScopeActive()).toBe(true);

    headerButton('alpha', 'Collapse alpha').click();
    flushSync();
    ask();
    expect(isLocalExtensionKeyboardScopeActive()).toBe(false);

    document.querySelector<HTMLButtonElement>('button[aria-label="Restore alpha"]')!.click();
    flushSync();
    field!.focus();
    expect(isLocalExtensionKeyboardScopeActive()).toBe(true);
  });
});
