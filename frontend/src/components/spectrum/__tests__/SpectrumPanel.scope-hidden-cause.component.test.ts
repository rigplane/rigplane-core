import { webglFixture } from '$lib/renderers/__tests__/webgl-fixture';
/**
 * MOR-5640 product seam: the hidden overlay's state-based message and the
 * operator's explicit "turn the panorama on" button.
 *
 * The server publishes `radioHealth.scopeHiddenCause` next to the MOR-4014
 * `scopeHidden` bool: the radio's panel scope reads OFF (0x27 0x10,
 * `scope_off`), its waveform output reads OFF (0x27 0x11, `output_off`),
 * or both read ON while frames stop (`silent`, the MOR-3690 menu case).
 * Each gets its own message, and the overlay carries the button whose
 * press asks the server to read both settings back and re-send the enable
 * only for what reads OFF — over the real scope WebSocket channel.
 *
 * The documents ride the real ws-client, the real stores and the real
 * runtime facade into a MOUNTED SpectrumPanel; only the browser's
 * WebSocket and canvas are stand-ins.
 * The real endpoint counterpart is tests/test_scope_hidden_states_mor5640.py::
 * test_enable_over_real_scope_websocket_restores_panorama_frames; both tests
 * read tests/fixtures/scope-wire/enable-control.json.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { MockWebSocket, instances } from '$lib/transport/__tests__/support/fake-ws-backend';
import scopeHiddenWire from '$lib/transport/__tests__/fixtures/scope-hidden-wire.json';
import { IC7300_CAPABILITIES } from '$lib/runtime/adapters/__tests__/fixtures/ic7300-profile';
import { validateCapabilities } from '$lib/types/capabilities';
import { setCapabilities, clearCapabilities } from '$lib/stores/capabilities.svelte';
import { radio } from '$lib/stores/radio.svelte';
import { scopeController } from '$lib/runtime/scope-controller.svelte';
import { loadScopeEnableGolden } from '$lib/runtime/__tests__/scope-wire-fixture';
import * as wsClient from '$lib/transport/ws-client';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';
import SpectrumPanel from '../SpectrumPanel.svelte';

const fetchCapabilities = vi.hoisted(() => vi.fn());
vi.mock('$lib/transport/http-client', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/transport/http-client')>(), fetchCapabilities }));

// TX is not the subject; the panel only needs the managed-TX provider its
// host page supplies.
const appTxHost = vi.hoisted(() => ({ controller: null as unknown }));
vi.mock('$lib/runtime/tx-controller/managed-app-host', () => ({
  getManagedAppTxController: () => appTxHost.controller,
}));

// The browser stand-ins every mounted-panel test in this directory installs.
const noop = () => {};
const canvas2d: Record<string, unknown> = new Proxy({ canvas: { width: 800, height: 400 } }, {
  get: (target, key: string) => (key in target ? (target as Record<string, unknown>)[key]
    : key === 'getImageData' || key === 'createImageData'
      ? (_a: number, _b: number, w: number, h: number) => ({ data: new Uint8ClampedArray(w * h * 4), width: w, height: h })
      : key === 'createLinearGradient' || key === 'createRadialGradient' ? () => ({ addColorStop: noop })
        : key === 'measureText' ? () => ({ width: 0 }) : noop),
  set: () => true,
});
HTMLCanvasElement.prototype.getContext = vi.fn(function (this: HTMLCanvasElement, type: string) {
  if (type === 'webgl2') return webglFixture(this.width, this.height).gl;
  return type === '2d' ? canvas2d : null;
}) as never;
globalThis.ResizeObserver = class {
  constructor(private readonly callback: ResizeObserverCallback) {}
  observe(target: Element) {
    this.callback([{ target, contentRect: { width: 200, height: 100 } } as ResizeObserverEntry], this as never);
  }
  unobserve() {}
  disconnect() {}
} as never;
globalThis.requestAnimationFrame = vi.fn((cb: FrameRequestCallback) => setTimeout(() => cb(performance.now()), 0) as never);
globalThis.cancelAnimationFrame = vi.fn((id: number) => clearTimeout(id));
Element.prototype.scrollIntoView = vi.fn();

const SILENT = 'Scope is on but silent — the radio is showing a menu or another screen';
const GENERIC = 'The radio is not sending panorama data';
const SCOPE_OFF = 'Scope is off on the radio';
const OUTPUT_OFF = 'Waveform output is off on the radio';
const TURN_ON = 'Turn panorama on';
const enableGolden = loadScopeEnableGolden();

/** The hidden wire document re-cast with another cause. */
const hiddenDelta = (cause: string | null | undefined) => {
  const doc = JSON.parse(JSON.stringify(scopeHiddenWire.hidden));
  doc.set = doc.set.filter(
    ([path]: [string[], unknown]) => !(path[0] === 'radioHealth' && (path[1] === 'scopeHidden' || path[1] === 'scopeHiddenCause')),
  );
  doc.set.unshift([['radioHealth', 'scopeHidden'], true]);
  if (cause === undefined) doc.unset = [['radioHealth', 'scopeHiddenCause']];
  else doc.set.unshift([['radioHealth', 'scopeHiddenCause'], cause]);
  return doc;
};

describe('SpectrumPanel hidden-cause messages and the turn-on button (MOR-5640)', () => {
  let target: HTMLElement;
  let panel: ReturnType<typeof mount> | undefined;
  let originalWebSocket: typeof WebSocket;

  const deliver = (data: unknown) => {
    instances[0].simulateMessage(JSON.stringify({ type: 'state_update', data }));
    flushSync();
  };
  /** The live verdict, then the hidden one carrying `cause`, in the wire
   * documents' own revision order. */
  const deliverHidden = (cause: string | null | undefined) => {
    deliver(scopeHiddenWire.shown);
    deliver(hiddenDelta(cause));
  };
  const note = () => target.querySelector('[data-testid="scope-hidden-overlay"]');
  const button = () => target.querySelector('[data-testid="scope-turn-on"]');

  beforeEach(() => {
    vi.useFakeTimers();
    originalWebSocket = globalThis.WebSocket;
    // @ts-expect-error the browser's WebSocket, replaced by the fake backend
    globalThis.WebSocket = MockWebSocket;
    instances.length = 0;
    const full = scopeHiddenWire.ordinary;
    setCapabilities(validateCapabilities({
      ...IC7300_CAPABILITIES,
      providerGeneration: full.providerGeneration,
      stateContractVersion: full.stateContractVersion,
    }));
    fetchCapabilities.mockResolvedValue(validateCapabilities({
      ...IC7300_CAPABILITIES,
      providerGeneration: full.providerGeneration,
      stateContractVersion: full.stateContractVersion,
    }));
    wsClient.connect('ws://test/api/v1/ws');
    instances[0].simulateOpen();
    appTxHost.controller = new ManagedAppTxHarness().controller;
    target = document.createElement('div');
    document.body.appendChild(target);
    deliver(scopeHiddenWire.ordinary);
    panel = mount(SpectrumPanel, { target, props: {} });
    flushSync();
  });

  afterEach(async () => {
    if (panel) await unmount(panel);
    panel = undefined;
    appTxHost.controller = null;
    wsClient.disconnect();
    document.body.innerHTML = '';
    radio.current = null;
    clearCapabilities();
    globalThis.WebSocket = originalWebSocket;
    vi.useRealTimers();
  });

  it('names the silent (menu) state when both settings read ON', () => {
    deliverHidden('silent');
    expect(note()?.textContent).toContain(SILENT);
    expect(note()?.textContent).not.toContain(GENERIC);
    expect(button()?.textContent).toBe(TURN_ON);
  });

  it.each(['tx_holdoff', null, undefined])('uses the generic message for unknown or missing cause %s', (cause) => {
    deliverHidden(cause);
    expect(note()?.textContent).toContain(GENERIC);
    expect(note()?.textContent).not.toContain(SILENT);
    expect(note()?.textContent).not.toContain(SCOPE_OFF);
    expect(note()?.textContent).not.toContain(OUTPUT_OFF);
  });

  it('names the panel scope reading OFF (0x27 0x10) instead of guessing menu', () => {
    deliverHidden('scope_off');
    expect(note()?.textContent).toContain(SCOPE_OFF);
    expect(note()?.textContent).not.toContain('silent');
    expect(note()?.textContent).not.toContain(GENERIC);
  });

  it('names the waveform output reading OFF (0x27 0x11) instead of guessing menu', () => {
    deliverHidden('output_off');
    expect(note()?.textContent).toContain(OUTPUT_OFF);
    expect(note()?.textContent).not.toContain('silent');
    expect(note()?.textContent).not.toContain(GENERIC);
  });

  it('sends the shared enable request, consumes its reply and clears the recovered overlay', async () => {
    deliverHidden('scope_off');
    expect(button()).not.toBeNull();
    // The shared scope channel, as the app's demand opens it (the singleton
    // controller the panel's `runtime.scope` facade wraps).
    const handle = scopeController.hardwareScopeDriver.start();
    try {
      const scopeSocket = instances.find((candidate) => candidate.url.includes('/api/v1/scope'));
      if (!scopeSocket) throw new Error('no scope socket opened — did the driver connect?');
      scopeSocket.simulateOpen();
      flushSync();

      (button() as HTMLButtonElement).click();
      flushSync();

      expect(scopeSocket.sent).toContain(JSON.stringify(enableGolden.request));
      const notifications: unknown[] = [];
      const stopNotifications = wsClient.onMessage(message => notifications.push(message));
      try {
        const malformed = { ...enableGolden.result };
        delete malformed.enabled;
        scopeSocket.simulateMessage(JSON.stringify(malformed));
        flushSync();
        expect(scopeController.panoramaEnableResult).toBeNull();
        expect(notifications).toContainEqual(expect.objectContaining({
          type: 'notification', level: 'error', message: 'Invalid scope enable result',
        }));

        scopeSocket.simulateMessage(JSON.stringify({ ...enableGolden.result, future: 1 }));
        flushSync();
        expect(scopeController.panoramaEnableResult).toEqual(enableGolden.result);
        expect(scopeController.panoramaEnableResult?.enabled).toBe(true);
        expect(scopeController.panoramaEnableResult?.scopeOn).toBe(false);
        expect(scopeController.panoramaEnableResult?.outputOn).toBe(false);
        expect(note()?.textContent).toContain(SCOPE_OFF);

        deliver(scopeHiddenWire.recovered);
        expect(note()).toBeNull();
        expect(button()).toBeNull();
      } finally {
        stopNotifications();
      }
    } finally {
      await scopeController.hardwareScopeDriver.stop(handle);
    }
  });
});
