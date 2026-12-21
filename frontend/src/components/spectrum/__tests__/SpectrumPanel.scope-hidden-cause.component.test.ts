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
 * tests/test_scope_hidden_states_mor5640.py::
 * test_enable_over_real_scope_websocket_restores_panorama_frames produces and
 * verifies tests/fixtures/scope-wire/{scope-off,output-off}-state.json from
 * /api/v1/ws?state_delta=2 alongside the enable on /api/v1/scope. These retain
 * the received visibility operations and pin delivery counters to 100/101;
 * unrelated polling leaves are excluded. Regenerate with
 * RIGPLANE_UPDATE_SCOPE_HIDDEN_CAUSE_WIRE=1. Both tests also read
 * tests/fixtures/scope-wire/enable-control.json.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { MockWebSocket, instances } from '$lib/transport/__tests__/support/fake-ws-backend';
import scopeHiddenWire from '$lib/transport/__tests__/fixtures/scope-hidden-wire.json';
import { IC7300_CAPABILITIES } from '$lib/runtime/adapters/__tests__/fixtures/ic7300-profile';
import { validateCapabilities } from '$lib/types/capabilities';
import { setCapabilities, clearCapabilities } from '$lib/stores/capabilities.svelte';
import { radio } from '$lib/stores/radio.svelte';
import { getRadioHealth } from '$lib/stores/connection.svelte';
import { scopeController } from '$lib/runtime/scope-controller.svelte';
import { loadScopeEnableGolden, loadScopeHiddenCauseGolden } from '$lib/runtime/__tests__/scope-wire-fixture';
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
const offWire = {
  scope_off: loadScopeHiddenCauseGolden('scope_off'),
  output_off: loadScopeHiddenCauseGolden('output_off'),
};

describe('SpectrumPanel hidden-cause messages and the turn-on button (MOR-5640)', () => {
  let target: HTMLElement;
  let panel: ReturnType<typeof mount> | undefined;
  let originalWebSocket: typeof WebSocket;

  const deliver = (data: unknown) => {
    instances[0].simulateMessage(JSON.stringify({ type: 'state_update', data }));
    flushSync();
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
    deliver(scopeHiddenWire.shown);
    deliver(scopeHiddenWire.hidden);
    expect(getRadioHealth()?.scopeFlagReadback).toEqual({ scopeOn: true, outputOn: true });
    expect(note()?.textContent).toContain(SILENT);
    expect(note()?.textContent).not.toContain(GENERIC);
    expect(button()?.textContent).toBe(TURN_ON);
  });

  it.each(['tx_holdoff', null, undefined])('uses the generic message for unknown or missing cause %s', (cause) => {
    // Unsupported/legacy payloads are explicit mutations, outside the OFF
    // journeys whose documents are captured by the real-server test.
    const document = JSON.parse(JSON.stringify(scopeHiddenWire.hidden));
    document.set = document.set.filter(
      ([path]: [string[], unknown]) => !(path[0] === 'radioHealth' && path[1] === 'scopeHiddenCause'),
    );
    if (cause === undefined) document.unset = [['radioHealth', 'scopeHiddenCause']];
    else document.set.push([['radioHealth', 'scopeHiddenCause'], cause]);
    deliver(scopeHiddenWire.shown);
    deliver(document);
    expect(note()?.textContent).toContain(GENERIC);
    expect(note()?.textContent).not.toContain(SILENT);
    expect(note()?.textContent).not.toContain(SCOPE_OFF);
    expect(note()?.textContent).not.toContain(OUTPUT_OFF);
  });

  it('names the panel scope reading OFF (0x27 0x10) instead of guessing menu', () => {
    deliver(offWire.scope_off.hidden);
    expect(note()?.textContent).toContain(SCOPE_OFF);
    expect(note()?.textContent).not.toContain('silent');
    expect(note()?.textContent).not.toContain(GENERIC);
  });

  it('names the waveform output reading OFF (0x27 0x11) instead of guessing menu', () => {
    deliver(offWire.output_off.hidden);
    expect(note()?.textContent).toContain(OUTPUT_OFF);
    expect(note()?.textContent).not.toContain('silent');
    expect(note()?.textContent).not.toContain(GENERIC);
  });

  it('offers Resume for a scope paused on the radio and clears when frames return', async () => {
    deliver({
      ...offWire.scope_off.hidden,
      set: [
        [['radioHealth', 'scopeHidden'], true],
        [['radioHealth', 'scopeHiddenCause'], 'scope_paused'],
        [['radioHealth', 'scopeFlagReadback'], { scopeOn: false, outputOn: true }],
      ],
    });
    expect(note()?.textContent).toContain('Scope paused on the radio');
    expect(button()?.textContent).toBe('Resume');

    const handle = scopeController.hardwareScopeDriver.start();
    try {
      const scopeSocket = instances.find((candidate) => candidate.url.includes('/api/v1/scope'));
      if (!scopeSocket) throw new Error('no scope socket opened');
      scopeSocket.simulateOpen();
      flushSync();
      (button() as HTMLButtonElement).click();
      expect(scopeSocket.sent).toContain(JSON.stringify(enableGolden.request));

      deliver({
        ...offWire.scope_off.recovered,
        unset: [['radioHealth', 'scopeFlagReadback']],
      });
      expect(note()).toBeNull();
    } finally {
      await scopeController.hardwareScopeDriver.stop(handle);
    }
  });

  it.each([
    ['scope_off', 'result', SCOPE_OFF],
    ['output_off', 'output_off', OUTPUT_OFF],
  ] as const)('enables %s and clears the overlay with its captured recovery', async (cause, replyName, overlayText) => {
    const reply = enableGolden[replyName];
    deliver(offWire[cause].hidden);
    expect(note()?.textContent).toContain(overlayText);
    expect(button()).not.toBeNull();
    expect(button()?.textContent).toBe(TURN_ON);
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
        const malformed = { ...reply };
        delete malformed.enabled;
        scopeSocket.simulateMessage(JSON.stringify(malformed));
        flushSync();
        expect(scopeController.panoramaEnableResult).toBeNull();
        expect(notifications).toContainEqual(expect.objectContaining({
          type: 'notification', level: 'error', message: 'Invalid scope enable result',
          code: 'scopeEnableResultInvalid',
        }));

        scopeSocket.simulateMessage(JSON.stringify({ ...reply, future: 1 }));
        flushSync();
        expect(scopeController.panoramaEnableResult).toEqual(reply);
        expect(scopeController.panoramaEnableResult?.enabled).toBe(true);
        expect(scopeController.panoramaEnableResult?.scopeOn).toBe(reply.scopeOn);
        expect(scopeController.panoramaEnableResult?.outputOn).toBe(reply.outputOn);
        expect(note()?.textContent).toContain(overlayText);

        deliver(offWire[cause].recovered);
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
