/**
 * MOR-4271 (R2, GREEN-B RED): AudioSpectrumPanel gates its audio-fft demand
 * lease and its `data-streaming` attribute on the CANVAS SURFACE facts
 * (CanvasSurface: IntersectionObserver ∧ !document.hidden) via the canvas's
 * `onSurfaceChange`. On the old code the panel watches only its own
 * IntersectionObserver — `document.hidden` never reaches it — so a hidden
 * document keeps `data-streaming="true"` and holds the lease: this test is
 * RED until GREEN-B lands.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { ScopeController } from '$lib/runtime/scope-controller.svelte';
import { PresentationResourceHost } from '$lib/runtime/resource-host';
import { scopeWire } from '$lib/runtime/__tests__/scope-wire-fixture';
import { recordCanvasLayers } from '$lib/renderers/__tests__/canvas-layers-fixture';
import { audioState, IC7300_AUDIO_CAPS, IC7300_AUDIO_STATE } from './audio-scope-fixture';
import { WsChannel } from '$lib/transport/ws-client';
import { controllerClient } from '$lib/transport/controller-client';
import { MockWebSocket, instances as wsInstances } from '$lib/transport/__tests__/support/fake-ws-backend';
import AudioSpectrumPanel from '../AudioSpectrumPanel.svelte';

const h = vi.hoisted(() => ({
  scope: null as unknown,
  host: null as unknown as PresentationResourceHost<unknown>,
  state: null as unknown,
  caps: null as unknown,
}));
vi.mock('$lib/runtime/frontend-runtime', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/runtime/frontend-runtime')>();
  return {
    ...actual,
    get presentationResources() { return h.host; },
    runtime: new Proxy(actual.runtime, {
      get(target, key) {
        if (key === 'scope') return h.scope;
        if (key === 'state') return h.state;
        if (key === 'caps') return h.caps;
        return Reflect.get(target, key, target);
      },
    }),
  };
});

// Producer-faithful transport — the same seam the scope-surface integration
// harness uses: real WsChannel objects over the shared MockWebSocket backend,
// never a hand-rolled channel fake.
let channels: Record<string, WsChannel>;
let scope: ScopeController;
let target: HTMLDivElement;
let instance: ReturnType<typeof mount> | undefined;
let intersectionCallbacks: Array<{ element: Element; cb: IntersectionObserverCallback }>;
let hidden: boolean;
let originalHiddenDescriptor: PropertyDescriptor | undefined;

function intersectAll(isIntersecting: boolean): void {
  for (const record of intersectionCallbacks) {
    record.cb([{ target: record.element, isIntersecting } as IntersectionObserverEntry],
      {} as IntersectionObserver);
  }
}

beforeEach(() => {
  localStorage.clear();
  intersectionCallbacks = [];
  hidden = false;
  // Scope channels are plain local sockets (no controller session handshake).
  wsInstances.length = 0;
  vi.stubGlobal('WebSocket', MockWebSocket);
  vi.spyOn(controllerClient, 'sessionMode', 'get').mockReturnValue(false);
  vi.spyOn(controllerClient, 'protocols').mockReturnValue([]);
  channels = {};
  scope = new ScopeController((name: string) => {
    channels[name] ??= new WsChannel(false);
    return channels[name]!;
  });
  h.scope = scope;
  h.state = structuredClone(IC7300_AUDIO_STATE);
  h.caps = structuredClone(IC7300_AUDIO_CAPS);
  h.host = new PresentationResourceHost('mor4271');
  h.host.configure('audio-fft', { available: true, selected: true, driver: scope.audioFftDriver });
  scope.registerPresentationDriver(h.host);
  target = document.createElement('div');
  document.body.append(target);
  Object.defineProperty(HTMLElement.prototype, 'setPointerCapture', { configurable: true, value: vi.fn() });
  Object.defineProperty(HTMLElement.prototype, 'releasePointerCapture', { configurable: true, value: vi.fn() });
  vi.stubGlobal('ResizeObserver', class {
    constructor(_cb: ResizeObserverCallback) {}
    observe() {}
    unobserve() {}
    disconnect() {}
  });
  vi.stubGlobal('IntersectionObserver', class {
    constructor(cb: IntersectionObserverCallback) { this.cb = cb; }
    observe(element: Element) { intersectionCallbacks.push({ element, cb: this.cb }); }
    unobserve() {}
    disconnect() {}
    private cb: IntersectionObserverCallback;
  });
  vi.stubGlobal('requestAnimationFrame', () => 1);
  vi.stubGlobal('cancelAnimationFrame', () => {});
  originalHiddenDescriptor = Object.getOwnPropertyDescriptor(document, 'hidden');
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden });
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({
    setTransform: () => {}, clearRect: () => {}, fillRect: () => {}, drawImage: () => {},
    createImageData: (w: number, height: number) => ({ data: new Uint8ClampedArray(w * height * 4), width: w, height }),
    getImageData: (_x: number, _y: number, w: number, height: number) => ({ data: new Uint8ClampedArray(w * height * 4), width: w, height }),
  } as unknown as CanvasRenderingContext2D);
});

afterEach(async () => {
  if (instance) await unmount(instance);
  instance = undefined;
  await h.host.teardown();
  for (const channel of Object.values(channels)) channel.disconnect();
  target.remove();
  if (originalHiddenDescriptor) Object.defineProperty(document, 'hidden', originalHiddenDescriptor);
  Reflect.deleteProperty(HTMLElement.prototype, 'setPointerCapture');
  Reflect.deleteProperty(HTMLElement.prototype, 'releasePointerCapture');
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('AudioSpectrumPanel passband view subscription (MOR-4604)', () => {
  function sizeCanvas() {
    vi.stubGlobal('ResizeObserver', class {
      constructor(private callback: ResizeObserverCallback) {}
      observe(element: Element) {
        this.callback([{ target: element, contentRect: new DOMRect(0, 0, 400, 160) } as ResizeObserverEntry],
          this as unknown as ResizeObserver);
      }
      unobserve() {}
      disconnect() {}
    });
  }

  function patchAudioState(patch: Parameters<typeof audioState>[1]): void {
    h.state = audioState(IC7300_AUDIO_STATE, patch);
  }

  function audioSubscribe(): Record<string, unknown> | undefined {
    const socket = wsInstances.find((ws) => ws.url.includes('/api/v1/scope'));
    return socket?.sent
      .map((raw) => { try { return JSON.parse(raw) as Record<string, unknown>; } catch { return undefined; } })
      .filter((msg): msg is Record<string, unknown> => msg?.['type'] === 'subscribe' && msg?.['sourceId'] === 'audio_fft')
      .at(-1);
  }

  async function mountAndSubscribe(): Promise<void> {
    sizeCanvas();
    instance = mount(AudioSpectrumPanel, { target, props: {} });
    flushSync();
    intersectAll(true);
    flushSync();
    const socket = wsInstances.find((ws) => ws.url.includes('/api/v1/scope'));
    expect(socket).toBeDefined();
    socket!.simulateOpen();
    await vi.waitFor(() => expect(audioSubscribe()).toBeDefined());
  }

  it('requests the drawn passband width plus margin instead of the 48 kHz view', async () => {
    // CW: 500 Hz drawn at a 600 Hz pitch, 62.5 Hz margin each side; the source
    // anchors it on the passband.
    patchAudioState({ mode: 'CW', filterWidth: 500, cwPitch: 600 });
    await mountAndSubscribe();
    expect(audioSubscribe()?.['view']).toEqual({ follow: 'vfo', spanHz: 625 });
  });

  it('sends the same request for the plain reverse CW name: no side is assumed (MOR-5865)', async () => {
    patchAudioState({ mode: 'CW-R', filterWidth: 500, cwPitch: 700 });
    await mountAndSubscribe();
    expect(audioSubscribe()?.['view']).toEqual({ follow: 'vfo', spanHz: 625 });
  });

  it.each(['USB', 'LSB'])('SSB (%s) still subscribes to the whole audio range of the sideband', async (mode) => {
    patchAudioState({ mode, filterWidth: 2400 });
    await mountAndSubscribe();
    // Nyquist is the whole audio range on one side of the dial; a 48 kHz span
    // would spend half the granted columns on RF that carries no audio.
    expect(audioSubscribe()?.['view']).toEqual({ follow: 'vfo', spanHz: 24000 });
  });

  it.each(['USB', 'LSB', 'RTTY', 'DSB'])('shows the unknown-edge notice only outside SSB (%s)', async (mode) => {
    patchAudioState({ mode, filterWidth: 2400 });
    await mountAndSubscribe();
    const label = mode === 'USB' || mode === 'LSB' ? null : 'Radio does not report filter edges';
    expect(target.querySelector('canvas')?.getAttribute('aria-label')).toBe(label);
  });

  it.each(['USB', 'LSB', 'DATA-U', 'DATA-L'])('%s suppresses the edge notice while the width and PBT are unread', async (mode) => {
    patchAudioState({ mode, filterWidth: null, pbtInner: null, pbtOuter: null });
    await mountAndSubscribe();
    expect(target.querySelector('canvas')?.getAttribute('aria-label')).toBeNull();
  });

  it('draws the LSB 2400 Hz overlap with centred PBT and no edge notice', async () => {
    const pending = new Map<number, FrameRequestCallback>();
    let id = 0;
    vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
      pending.set(++id, callback);
      return id;
    });
    vi.stubGlobal('cancelAnimationFrame', (handle: number) => pending.delete(handle));
    const outlines: number[][] = [];
    const writtenText = vi.fn();
    let style = '';
    let xs: number[] = [];
    const clip = vi.fn();
    const noop = () => {};
    recordCanvasLayers({
      setTransform: noop, clearRect: noop, fillRect: noop, drawImage: noop,
      beginPath: () => { xs = []; },
      moveTo: (x: number) => xs.push(x),
      lineTo: (x: number) => xs.push(x),
      closePath: noop, fill: noop, clip,
      stroke: () => { if (style === 'rgba(240, 240, 240, 0.8)') outlines.push(xs); },
      set strokeStyle(value: string) { style = value; },
      fillText: writtenText, measureText: (label: string) => ({ width: label.length * 7 }),
      createLinearGradient: () => ({ addColorStop: noop }),
    } as unknown as CanvasRenderingContext2D);

    const dial = IC7300_AUDIO_STATE.main.freqHz!;
    patchAudioState({ mode: 'LSB', filterWidth: 2400, pbtInner: 128, pbtOuter: 128 });
    await mountAndSubscribe();
    const socket = wsInstances.find((ws) => ws.url.includes('/api/v1/scope'))!;
    const view = { startHz: dial - 24000, endHz: dial };
    socket.simulateMessage(JSON.stringify({ type: 'granted', sourceId: 'audio_fft', receiver: null,
      view, coverage: view, width: 800, fps: 20 }));
    socket.simulateMessage(scopeWire({ source: 'audio_fft', sourceId: 'audio_fft', receiver: null,
      viewStartHz: view.startHz, viewEndHz: view.endHz, pixels: new Uint8Array(800).fill(20) }));
    flushSync();
    for (const callback of [...pending.values()]) callback(0);

    expect(outlines).toHaveLength(1);
    // The sidebar shows 4000..0 Hz across 400 px, so 2400..0 Hz spans x=160..400.
    expect(outlines[0][1]).toBeCloseTo(160);
    expect(outlines[0][4]).toBeCloseTo(400);
    expect(clip).not.toHaveBeenCalled();
    expect(target.querySelector('canvas')?.getAttribute('aria-label')).toBeNull();
    expect(writtenText.mock.calls.flat().join(' ')).not.toContain('Radio does not report filter edges');
  });

  it('does not show the unknown-edge notice for a known CW passband', async () => {
    patchAudioState({ mode: 'CW', filterWidth: 500, cwPitch: 600 });
    await mountAndSubscribe();
    expect(target.querySelector('canvas')?.getAttribute('aria-label')).toBeNull();
  });

  it('requests the whole audio range while the filter width is unobserved', async () => {
    await mountAndSubscribe();
    expect(audioSubscribe()?.['view']).toEqual({ follow: 'vfo', spanHz: 24000 });
  });
});

describe('AudioSpectrumPanel visibility follows the canvas surface facts (MOR-4271)', () => {
  it('a hidden document releases the audio-fft demand lease and clears data-streaming', async () => {
    instance = mount(AudioSpectrumPanel, { target, props: {} });
    flushSync();
    intersectAll(true);
    flushSync();
    await vi.waitFor(() => expect(h.host.snapshot('audio-fft').demand).toBe(1));
    const panel = target.querySelector<HTMLElement>('.audio-spectrum-panel')!;
    expect(panel.dataset.streaming).toBe('true');

    // Hidden: the canvas surface goes not-visible, the panel releases the
    // lease and stops advertising streaming.
    hidden = true;
    document.dispatchEvent(new Event('visibilitychange'));
    flushSync();
    expect(panel.dataset.streaming).toBe('false');
    await vi.waitFor(() => expect(h.host.snapshot('audio-fft').demand).toBe(0));

    // Visible again: the lease is re-acquired from the same surface facts.
    hidden = false;
    document.dispatchEvent(new Event('visibilitychange'));
    flushSync();
    expect(panel.dataset.streaming).toBe('true');
    await vi.waitFor(() => expect(h.host.snapshot('audio-fft').demand).toBe(1));
  });
});
