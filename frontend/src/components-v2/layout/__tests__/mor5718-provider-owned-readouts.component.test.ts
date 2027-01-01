/**
 * MOR-5718 — a provider-owned backend (an external rigctld with no RigPlane
 * profile) shows its frequency and mode on the default AUTO layout and on
 * the LCD Cockpit skin.
 *
 * The two documents in
 * `lib/transport/__tests__/fixtures/external-rigctld-capabilities.json` come
 * from the real web server serving a connected external rigctld: its
 * capabilities body and the `full` state envelope with the frequency, mode
 * and filter width the daemon answered. `tests/test_mor2901_rigctld_profileless_state.py`
 * keeps the file equal to the server's output. Here both go through the
 * REAL client chain — `fetchCapabilities` (its own validator), the real
 * ws-client, the real radio and capabilities stores, the view-model adapter —
 * and then through the two skins an operator reaches for this radio:
 *
 *   - `desktop-v2`, the skin the AUTO preference resolves to
 *     (`resolveSkinId`), mounted the way the App composes it: the persistent
 *     `SemanticRadioSurfaces` host feeding `RadioLayout` its instruments;
 *   - `lcd-cockpit`, mounted through the canonical loader (`loadSkin`), the
 *     amber cockpit glass that draws its own frequency and mode box.
 *
 * Reported on 3.6.6 with a Hamlib dummy rig: the page showed only BANDS and
 * MEMORY although `/api/v1/state` carried the frequency and the mode. Two
 * independent causes, each killed by one of the cases below:
 *
 *   - the profile-less capabilities body lacked keys the client's contract
 *     requires (`vfoScheme`, `freqRanges`, `modes`, `filters`, `txBands`), so
 *     `validateCapabilities` threw and the ws-client, which commits no state
 *     without same-generation capabilities, rendered no radio surface. The
 *     pipeline case is the guard: a body the client rejects fails it.
 *   - the mode READOUT was tied to a mode CATALOG: the LCD cockpit draws
 *     its mode box only when `caps.modes` is non-empty, and the desktop VFO
 *     chip disappears when the mode/filter group exists without a mode
 *     choice set. A provider that declares no catalog still reports a mode.
 *
 * Not covered here: the `lcd-scope` skin's face (`AmberScope.svelte`) has
 * the same catalog gate as the cockpit and still hides the mode for a
 * provider without a catalog.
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
  const { default: fixture } = await import('$lib/transport/__tests__/fixtures/external-rigctld-capabilities.json');
  return {
    ...actual,
    apiFetch: vi.fn(async (path: string) => {
      if (path === '/api/v1/capabilities') {
        return {
          ok: true, status: 200, headers: new Headers(),
          json: async () => structuredClone(fixture.capabilities),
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
import fixture from '$lib/transport/__tests__/fixtures/external-rigctld-capabilities.json';
import { toRadioViewModel } from '$lib/runtime/adapters/radio-view-model-adapter';
import { loadSkin, resolveSkinId } from '../../../skins/registry';
import HostedRadioLayout from './fixtures/HostedRadioLayoutFixture.svelte';

type WsClient = typeof import('$lib/transport/ws-client');
type RadioStore = typeof import('$lib/stores/radio.svelte');
type CapabilitiesStore = typeof import('$lib/stores/capabilities.svelte');

/** The frequency with every separator removed, as one digit run. */
const digits = (element: Element | null | undefined): string =>
  (element?.textContent ?? '').replace(/\D/g, '');

describe('an external rigctld shows its frequency and mode (MOR-5718)', () => {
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
    wsClient.connect('ws://test/api/v1/ws');
    instances[0].simulateOpen();
    // The server's registration baseline: the `full` envelope the real
    // server built for the connected external rigctld. Nothing is seeded
    // into the stores by hand — the client fetches the capabilities body
    // itself and commits the state only once it accepted them.
    instances[0].simulateMessage(JSON.stringify({
      type: 'state_update', data: structuredClone(fixture.state),
    }));
    await vi.waitFor(() => expect(store.getRadioState()).not.toBeNull());
  });

  afterAll(async () => {
    wsClient.disconnect();
    globalThis.WebSocket = originalWebSocket;
  });

  beforeEach(() => {
    txHarness.reset();
    mounted = [];
    h.useLcd = false;
    h.layoutMode = 'standard';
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
    expect(caps!.model).toBe('External rigctld');
    expect(caps!.vfoScheme).toBe('single');
    // The provider declares no mode catalog — and the reading still arrives.
    expect(caps!.modes).toEqual([]);
    expect(state?.main.freqHz).toBe(145_000_000);
    expect(state?.main.mode).toBe('FM');

    const view = toRadioViewModel(state, caps);
    expect(view).not.toBeNull();
    const main = view!.vfos.find((vfo) => vfo.receiver === 'MAIN')!;
    expect(main.display?.frequencyHz).toEqual({ state: 'current', value: 145_000_000 });
    expect(main.display?.mode).toEqual({ state: 'current', value: 'FM' });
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
    expect(digits(row!.querySelector('[data-vfo-freq]'))).toContain('145000000');
    // The MODE chip lives in the panel's receiver row, beside the filter chip.
    const receiverRow = surface!.querySelector('[data-vfo-row="receiver"]');
    expect(receiverRow, 'the receiver row mounts').not.toBeNull();
    const mode = receiverRow!.querySelector('[data-chip="mode"]');
    expect(mode, 'the MODE chip is drawn').not.toBeNull();
    expect(mode!.textContent?.trim()).toBe('FM');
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
    expect(digits(column!.querySelector('.freq-active'))).toBe('145000000');
    const box = column!.querySelector('.vfo-mode-box');
    expect(box, 'the mode box is drawn without a mode catalog').not.toBeNull();
    expect(box!.textContent?.trim()).toBe('FM');
  });
});
