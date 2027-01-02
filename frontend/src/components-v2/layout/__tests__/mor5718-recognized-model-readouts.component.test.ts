/**
 * MOR-5718 — an external rigctld whose CONFIGURED model resolves to a
 * RigPlane profile (`rigplane --backend rigctld --model FT-991A … web`)
 * shows its frequency and mode on the default AUTO layout and on the LCD
 * Cockpit skin, like the profile-less one
 * (`mor5718-provider-owned-readouts.component.test.ts`).
 *
 * The documents in
 * `lib/transport/__tests__/fixtures/external-rigctld-recognized-model.json`
 * come from the real web server for two models whose profiles disagree about
 * the shape of a radio: FT-991A (`ab`, absolute A/B slots, one receiver) and
 * IC-7610 (`main_sub`, no A/B, two receivers). `tests/test_mor2901_rigctld_profileless_state.py`
 * keeps the file equal to the server's output. The daemon answered
 * `7074000` / `PKTUSB` through the backend's own decoder.
 *
 * Reviewed on the first fix: the server carried both readings under `main`,
 * but advertised the profile's `ab` / `absolute` topology. AUTO looked for
 * per-slot readings no daemon supplies and marked frequency and mode unknown
 * for both slots. Whoever owns the state owns its shape: the profile lends
 * its catalogs (the mode catalog is served here), never the topology.
 *
 * Same real client chain as the profile-less suite — `fetchCapabilities`
 * (its own validator), the real ws-client, the real stores, the view-model
 * adapter — and the same two skins. One control session per model.
 *
 * Isolated pool by name (`*.component.test.ts`), per the MOR-1272 doctrine.
 */
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount, type Component } from 'svelte';
import type { ControlSessionSnapshot } from '$lib/runtime/frontend-runtime';
import type { Capabilities } from '$lib/types/capabilities';
import type { RxAudioTargetSnapshot } from '$lib/stores/audio.svelte';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';

const txHarness = new ManagedAppTxHarness();

const h = vi.hoisted(() => {
  const box = {
    /** Which configured model's server documents the HTTP seam answers with. */
    modelKey: 'FT-991A' as string,
    /** A daemon that refused its VFO probe: the server publishes no `vfo` tag. */
    withoutVfo: false,
    useLcd: false,
    layoutMode: 'standard' as string,
    audio: { rxEnabled: false, txEnabled: false, volume: 50, muted: false },
    authoritySubscribers: new Set<(next: {
      state: unknown;
      caps: unknown;
      session: ControlSessionSnapshot;
      rxAudioTarget: RxAudioTargetSnapshot;
    }) => void>(),
  };
  return {
    ...box,
    presentationResources: {
      acquire: vi.fn(() => ({})),
      release: vi.fn(),
      configure: vi.fn(),
      snapshot: vi.fn(() => ({ demand: 0, health: 'inactive' })),
    },
    scope: {
      registerPresentationDriver: vi.fn(),
      stream: vi.fn(),
      setFrameAuthority: vi.fn(),
      snapshotHealth: vi.fn(() => ({ demanded: false, transport: 'disconnected', frameSeen: false })),
      hardwareScopeConnected: false,
    },
    /** The runtime facade reads the REAL stores, so the mounted skins see
     * exactly what the real ws-client committed — never a second copy of
     * the fixture. Same `createSubscriber` idiom as the LCD migration suite. */
    runtimePromise: null as Promise<unknown> | null,
    runtime(): Promise<unknown> {
      h.runtimePromise ??= (async () => {
        const { createSubscriber } = await import('svelte/reactivity');
        const { ScopeStream } = await import('$lib/runtime/scope-stream');
        const radio = await import('$lib/stores/radio.svelte');
        const capabilities = await import('$lib/stores/capabilities.svelte');
        const streams = Object.fromEntries((['hardware', 'audio_fft'] as const).map((source) => [source,
          new ScopeStream({ subscribe: () => () => {}, close() {} }, {
            source: source === 'hardware' ? 'radio' : 'audio_fft',
            sourceId: source === 'hardware' ? 'scope' : 'audio-scope', epoch: 0,
          }, 'borrowed')]));
        h.scope.stream.mockImplementation((source: 'hardware' | 'audio_fft') => streams[source as 'hardware' | 'audio_fft']);
        const subscribe = createSubscriber(() => () => {});
        return {
          get state() { subscribe(); return radio.getRadioState(); },
          get caps() { subscribe(); return capabilities.getCapabilities(); },
          subscribeControlAuthority(handler: (typeof h.authoritySubscribers extends Set<infer T> ? T : never)) {
            h.authoritySubscribers.add(handler);
            handler({
              state: radio.getRadioState(), caps: capabilities.getCapabilities(),
              session: { state: 'disconnected', epoch: -1 },
              rxAudioTarget: Object.freeze({ muted: h.audio.muted, rxEnabled: h.audio.rxEnabled }),
            });
            return () => { h.authoritySubscribers.delete(handler); };
          },
          get scope() { return h.scope; },
          connectionStatus: 'disconnected',
          controlSession: Object.freeze({ state: 'disconnected', epoch: -1 }) satisfies ControlSessionSnapshot,
          radioPowerOn: null,
          connection: { status: 'disconnected', radioPowerOn: null },
          get audio() { return h.audio; },
          connectionAudio: false,
          defaultScopeStatus: {
            source: null, available: false, resourceSelected: false, demand: 0,
            lifecycle: 'inactive', transport: 'disconnected', frameSeen: false,
          },
          onTxAudioDied: () => () => {},
          bootstrap: async () => () => {},
        };
      })();
      return h.runtimePromise;
    },
  };
});

// The server's capabilities body arrives through the REAL `fetchCapabilities`
// (and so through its own validator); only the HTTP seam is replaced.
vi.mock('$lib/api/api-fetch', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/api/api-fetch')>();
  const { default: fixtures } = await import(
    '$lib/transport/__tests__/fixtures/external-rigctld-recognized-model.json');
  return {
    ...actual,
    // Resolved when the client asks, so each model's session is answered
    // with its own server documents.
    apiFetch: vi.fn(async (path: string) => {
      if (path === '/api/v1/capabilities') {
        const documents = fixtures[h.modelKey as keyof typeof fixtures];
        return {
          ok: true, status: 200, headers: new Headers(),
          json: async () => {
            const capabilities = structuredClone(documents.capabilities);
            if (h.withoutVfo) {
              capabilities.capabilities = capabilities.capabilities.filter((tag) => tag !== 'vfo');
              capabilities.vfoSelect = false;
            }
            return capabilities;
          },
        } as unknown as Response;
      }
      return actual.apiFetch(path);
    }),
  };
});

vi.mock('../../../components/spectrum/SpectrumPanel.svelte', async () => {
  const stub = await import('./SpectrumPanelStub.svelte');
  return { default: stub.default };
});
vi.mock('../../../lib/local-extensions/LocalExtensionsHost.svelte', async () => {
  const stub = await import('./SpectrumPanelStub.svelte');
  return { default: stub.default };
});
vi.mock('$lib/stores/layout.svelte', async (importOriginal) => ({
  // `normalizeLayoutMode` stays real: `skins/registry.ts` resolves through it.
  ...await importOriginal<typeof import('$lib/stores/layout.svelte')>(),
  useLcdLayout: vi.fn(() => h.useLcd),
  getLayoutMode: vi.fn(() => h.layoutMode),
  cycleLayoutMode: vi.fn(),
  setLayoutMode: vi.fn(),
}));
vi.mock('$lib/stores/tuning.svelte', () => ({ applyModeDefault: vi.fn() }));
vi.mock('$lib/stores/lcd-display-mode.svelte', () => ({
  getLcdDisplayMode: vi.fn(() => 'clean'),
  setLcdDisplayMode: vi.fn(),
  LCD_DISPLAY_MODES: ['clean', 'vintage', 'crt', 'flicker'],
}));

vi.mock('../../../lib/runtime/frontend-runtime', async () => ({
  runtime: await h.runtime(), presentationResources: h.presentationResources,
}));
vi.mock('$lib/runtime/frontend-runtime', async () => ({
  runtime: await h.runtime(), presentationResources: h.presentationResources,
}));
vi.mock('$lib/runtime', async () => ({
  runtime: await h.runtime(), presentationResources: h.presentationResources,
}));

vi.mock('$lib/runtime/tx-controller/managed-app-host', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/runtime/tx-controller/managed-app-host')>();
  return { ...actual, getManagedAppTxController: () => txHarness.controller };
});

import { MockWebSocket, instances } from '$lib/transport/__tests__/support/fake-ws-backend';
import fixtures from '$lib/transport/__tests__/fixtures/external-rigctld-recognized-model.json';
import { toRadioViewModel } from '$lib/runtime/adapters/radio-view-model-adapter';
import { loadSkin, resolveSkinId } from '../../../skins/registry';
import HostedRadioLayout from './fixtures/HostedRadioLayoutFixture.svelte';

/** The configured models whose server documents the fixture carries. */
const RECOGNIZED_MODELS = ['FT-991A', 'IC-7610'] as const;

type WsClient = typeof import('$lib/transport/ws-client');
type RadioStore = typeof import('$lib/stores/radio.svelte');
type CapabilitiesStore = typeof import('$lib/stores/capabilities.svelte');

/** The frequency with every separator removed, as one digit run. */
const digits = (element: Element | null | undefined): string =>
  (element?.textContent ?? '').replace(/\D/g, '');

describe.each(RECOGNIZED_MODELS)(
  'an external rigctld configured as %s shows its frequency and mode (MOR-5718)',
  (model) => {
    let wsClient: WsClient;
    let store: RadioStore;
    let capabilities: CapabilitiesStore;
    let originalWebSocket: typeof WebSocket;
    let mounted: ReturnType<typeof mount>[] = [];

    function render(component: Component, props: Record<string, unknown> = {}): HTMLElement {
      const target = document.createElement('div');
      document.body.appendChild(target);
      mounted.push(mount(component, { target, props }));
      flushSync();
      return target;
    }

    beforeAll(async () => {
      originalWebSocket = globalThis.WebSocket;
      // @ts-expect-error install the mock as the global WebSocket constructor
      globalThis.WebSocket = MockWebSocket;
      [wsClient, store, capabilities] = await Promise.all([
        import('$lib/transport/ws-client'),
        import('$lib/stores/radio.svelte'),
        import('$lib/stores/capabilities.svelte'),
      ]);
    });

    afterAll(async () => {
      wsClient.disconnect();
      globalThis.WebSocket = originalWebSocket;
    });

    beforeEach(async () => {
      txHarness.reset();
      mounted = [];
      h.useLcd = false;
      h.layoutMode = 'standard';
      h.modelKey = model;
      h.withoutVfo = false;
      // One control session per model, opened the way the page opens it. The
      // server's registration baseline is the `full` envelope the real server
      // built for this radio; nothing is seeded into the stores by hand — the
      // client fetches the capabilities body itself and commits the state only
      // once it accepted them.
      wsClient.disconnect();
      wsClient.connect('ws://test/api/v1/ws');
      const socket = instances[instances.length - 1];
      socket.simulateOpen();
      socket.simulateMessage(JSON.stringify({
        type: 'state_update', data: structuredClone(fixtures[model].state),
      }));
      await vi.waitFor(() => {
        expect(capabilities.getCapabilities()?.model).toBe(model);
        expect(store.getRadioState()?.main.freqHz).toBe(7_074_000);
      });
      // The amber glass draws into a canvas behind a ResizeObserver; jsdom has
      // neither. Both are inert here — this suite reads text, not pixels.
      vi.stubGlobal('ResizeObserver', class {
        observe() {}
        unobserve() {}
        disconnect() {}
      });
      vi.stubGlobal('requestAnimationFrame', () => 0);
      vi.stubGlobal('cancelAnimationFrame', () => {});
      Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1440 });
      Object.defineProperty(window, 'innerHeight', { writable: true, configurable: true, value: 900 });
    });

    afterEach(() => {
      mounted.forEach((component) => unmount(component));
      expect(h.authoritySubscribers.size).toBe(0);
      document.body.innerHTML = '';
      vi.unstubAllGlobals();
    });

    it('the client accepts both documents and commits the frequency and the mode', () => {
      const state = store.getRadioState();
      const caps = capabilities.getCapabilities();
      expect(caps).not.toBeNull();
      expect(caps!.model).toBe(model);
      // The profile resolved — its mode catalog is served — and the topology
      // is still the provider's: one receiver-level readout.
      expect(caps!.modes.length).toBeGreaterThan(0);
      expect(caps!.vfoScheme).toBe('single');
      expect(caps!.receivers).toBe(1);
      expect(caps).not.toHaveProperty('vfoReadback');
      expect(state?.main.freqHz).toBe(7_074_000);
      expect(state?.main.mode).toBe('PKTUSB');

      const view = toRadioViewModel(state, caps);
      expect(view).not.toBeNull();
      expect(view!.topologyId).toBe('1/single');
      const vfos = view!.vfos.filter((vfo) => vfo.receiver === 'MAIN');
      // One position, and it is the receiver's own unslotted readout — not a
      // pair of A/B slots waiting for readings that never arrive.
      expect(vfos).toHaveLength(1);
      expect(vfos[0]!.slot).toEqual({ kind: 'unslotted' });
      expect(vfos[0]!.display?.frequencyHz).toEqual({ state: 'current', value: 7_074_000 });
      expect(vfos[0]!.display?.mode).toEqual({ state: 'current', value: 'PKTUSB' });
    });

    it('the AUTO preference resolves this radio to desktop-v2', () => {
      expect(resolveSkinId({
        capabilities: capabilities.getCapabilities(), layoutPreference: 'auto',
        isMobile: false, hasAnyScope: false,
      })).toBe('desktop-v2');
    });

    it('the default AUTO layout (desktop-v2) shows the frequency and the mode', () => {
      const target = render(HostedRadioLayout, { skinId: 'desktop-v2' });
      const deck = target.querySelector('.receiver-deck');
      expect(deck, 'the receiver deck mounts').not.toBeNull();
      const surface = deck!.querySelector('[data-testid="vfo-surface"]');
      expect(surface, 'the VFO surface mounts').not.toBeNull();
      const row = surface!.querySelector('[data-vfo-row="main"]');
      expect(row, 'the MAIN VFO readout row mounts').not.toBeNull();
      expect(digits(row!.querySelector('[data-vfo-freq]'))).toContain('7074000');
      // The MODE chip lives in the panel's receiver row, beside the filter chip.
      const receiverRow = surface!.querySelector('[data-vfo-row="receiver"]');
      expect(receiverRow, 'the receiver row mounts').not.toBeNull();
      const mode = receiverRow!.querySelector('[data-chip="mode"]');
      expect(mode, 'the MODE chip is drawn').not.toBeNull();
      expect(mode!.textContent?.trim()).toBe('PKTUSB');
    });

    it('the A/B selection of a daemon that answers its VFO stays (MOR-5718 round 2)', () => {
      // The readout is one (`single`) and the daemon advertises `vfo`: the
      // two facts are gated independently, so the selectors stay.
      expect(capabilities.getCapabilities()!.capabilities).toContain('vfo');
      const target = render(HostedRadioLayout, { skinId: 'desktop-v2' });
      const surface = target.querySelector('[data-testid="vfo-surface"]')!;
      const selectors = surface.querySelector('[data-testid="vfo-identity-selectors"]');
      expect(selectors, 'the A/B selectors mount').not.toBeNull();
      expect(selectors!.querySelector('[data-vfo-select-absolute="A"]')).not.toBeNull();
      expect(selectors!.querySelector('[data-vfo-select-absolute="B"]')).not.toBeNull();
      // ...and the reading is still the one readout, not a blank A/B pair.
      const row = surface.querySelector('[data-vfo-row="main"]')!;
      expect(digits(row.querySelector('[data-vfo-freq]'))).toContain('7074000');
    });

    it('the LCD Cockpit skin shows the frequency and the mode', async () => {
      const LcdCockpit = await loadSkin('lcd-cockpit');
      h.useLcd = true;
      h.layoutMode = 'lcd-cockpit';
      const target = document.createElement('div');
      document.body.appendChild(target);
      mounted.push(mount(LcdCockpit, { target }));
      flushSync();
      expect(target.querySelector('.lcd-frame[data-lcd-variant="cockpit"]')).not.toBeNull();
      const column = target.querySelector('.lcd-vfo-col.lcd-vfo-a');
      expect(column, 'the MAIN VFO cockpit column mounts').not.toBeNull();
      expect(digits(column!.querySelector('.freq-active'))).toBe('7074000');
      const box = column!.querySelector('.vfo-mode-box');
      expect(box, 'the mode box is drawn').not.toBeNull();
      expect(box!.textContent?.trim()).toBe('PKTUSB');
    });
  });

/**
 * MOR-5718 round 2 — the other side of the independent gate. A daemon that
 * refused its VFO probe is published without the `vfo` tag; its readout is
 * the same single one, and there is no A/B to select.
 */
describe('an external rigctld whose daemon has no VFO selection (MOR-5718)', () => {
  let wsClient: WsClient;
  let store: RadioStore;
  let capabilities: CapabilitiesStore;
  let originalWebSocket: typeof WebSocket;
  let mounted: ReturnType<typeof mount>[] = [];

  function render(component: Component, props: Record<string, unknown> = {}): HTMLElement {
    const target = document.createElement('div');
    document.body.appendChild(target);
    mounted.push(mount(component, { target, props }));
    flushSync();
    return target;
  }

  beforeAll(async () => {
    originalWebSocket = globalThis.WebSocket;
    // @ts-expect-error install the mock as the global WebSocket constructor
    globalThis.WebSocket = MockWebSocket;
    [wsClient, store, capabilities] = await Promise.all([
      import('$lib/transport/ws-client'),
      import('$lib/stores/radio.svelte'),
      import('$lib/stores/capabilities.svelte'),
    ]);
  });

  afterAll(() => {
    wsClient.disconnect();
    globalThis.WebSocket = originalWebSocket;
  });

  beforeEach(async () => {
    txHarness.reset();
    mounted = [];
    h.useLcd = false;
    h.layoutMode = 'standard';
    h.modelKey = 'FT-991A';
    h.withoutVfo = true;
    wsClient.disconnect();
    wsClient.connect('ws://test/api/v1/ws');
    const socket = instances[instances.length - 1];
    socket.simulateOpen();
    socket.simulateMessage(JSON.stringify({
      type: 'state_update', data: structuredClone(fixtures['FT-991A'].state),
    }));
    await vi.waitFor(() => {
      expect(capabilities.getCapabilities()?.model).toBe('FT-991A');
      expect(store.getRadioState()?.main.freqHz).toBe(7_074_000);
    });
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1440 });
    Object.defineProperty(window, 'innerHeight', { writable: true, configurable: true, value: 900 });
  });

  afterEach(() => {
    mounted.forEach((component) => unmount(component));
    expect(h.authoritySubscribers.size).toBe(0);
    document.body.innerHTML = '';
  });

  it('shows its readout with no A/B selector', () => {
    const caps = capabilities.getCapabilities()!;
    expect(caps.capabilities).not.toContain('vfo');
    expect(caps.vfoScheme).toBe('single');
    const target = render(HostedRadioLayout, { skinId: 'desktop-v2' });
    const surface = target.querySelector('[data-testid="vfo-surface"]')!;
    expect(surface.querySelector('[data-testid="vfo-identity-selectors"]')).toBeNull();
    expect(surface.querySelector('[data-vfo-select-absolute]')).toBeNull();
    const row = surface.querySelector('[data-vfo-row="main"]')!;
    expect(digits(row.querySelector('[data-vfo-freq]'))).toContain('7074000');
    const mode = surface.querySelector('[data-vfo-row="receiver"] [data-chip="mode"]');
    expect(mode?.textContent?.trim()).toBe('PKTUSB');
  });
});
