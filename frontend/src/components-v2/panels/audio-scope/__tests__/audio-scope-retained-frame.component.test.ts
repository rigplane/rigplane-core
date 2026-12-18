/**
 * MOR-5865: the projection of a retained binary frame is bound to the frame
 * that produced the bins — the facts as they were when it arrived — not to
 * the latest control state. Moving the dial 100 Hz used to relabel an already
 * received CW bin from 600 to 500 Hz; the next frame brings its own view and
 * its own projection.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { createSubscriber } from 'svelte/reactivity';
import { ScopeController } from '$lib/runtime/scope-controller.svelte';
import { PresentationResourceHost } from '$lib/runtime/resource-host';
import { IC7300_CAPABILITIES, IC7300_STATE } from '$lib/runtime/adapters/__tests__/fixtures/ic7300-profile';
import { scopeWire } from '$lib/runtime/__tests__/scope-wire-fixture';
import type { SpectrumState } from '../audio-spectrum-renderer';
import { WsChannel } from '$lib/transport/ws-client';
import { controllerClient } from '$lib/transport/controller-client';
import { MockWebSocket, instances as wsInstances } from '$lib/transport/__tests__/support/fake-ws-backend';
import AudioSpectrumPanel from '../AudioSpectrumPanel.svelte';

const h = vi.hoisted(() => ({
  scope: null as unknown,
  host: null as unknown as PresentationResourceHost<unknown>,
  state: null as unknown,
  caps: null as unknown,
  renders: [] as SpectrumState[],
}));
vi.mock('$lib/runtime/frontend-runtime', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/runtime/frontend-runtime')>();
  return {
    ...actual,
    get presentationResources() { return h.host; },
    runtime: new Proxy(actual.runtime, {
      get(target, key) {
        if (key === 'scope') return h.scope;
        if (key === 'state') { readState(); return h.state; }
        if (key === 'caps') return h.caps;
        return Reflect.get(target, key, target);
      },
    }),
  };
});
// A state change must reach mounted components the way the real `runtime.state`
// (a live `$state`) does. A plain hoisted object would swap unnoticed, and the
// old derived projection would never re-run on a retune.
const stateReaders = new Set<() => void>();
const readState = createSubscriber((update) => {
  stateReaders.add(update);
  return () => { stateReaders.delete(update); };
});
// The renderer's input is the observation point: the canvas is fed the
// projection the panel bound to the frame in hand.
vi.mock('../audio-spectrum-renderer', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../audio-spectrum-renderer')>();
  return { ...actual, renderAudioSpectrum: (ctx: CanvasRenderingContext2D, width: number, height: number, state: SpectrumState, rs = new actual.AudioSpectrumRendererState()) => {
    h.renders.push(state);
    return actual.renderAudioSpectrum(ctx, width, height, state, rs);
  } };
});

const DIAL = IC7300_STATE.main!.freqHz!;
let raf: Map<number, FrameRequestCallback>;
let resizeObserver: { element: Element; callback: (rect: DOMRectReadOnly) => void } | undefined;
let instance: ReturnType<typeof mount> | undefined;
let target: HTMLDivElement;
let hidden = false;
let originalHiddenDescriptor: PropertyDescriptor | undefined;

function draw(): void {
  flushSync();
  const tasks = [...raf.values()]; raf.clear();
  for (const callback of tasks) callback(0);
}

function patchAudioState(patch: { freqHz?: number; mode?: string; filterWidth?: number; cwPitch?: number }): void {
  const state = structuredClone(IC7300_STATE);
  if (patch.freqHz !== undefined) state.main.freqHz = patch.freqHz;
  if (patch.mode !== undefined) state.main.mode = patch.mode;
  if (patch.filterWidth !== undefined) state.main.filterWidth = patch.filterWidth;
  if (patch.cwPitch !== undefined) state.cwPitch = patch.cwPitch;
  for (const path of ['main.freqHz', 'main.mode', 'main.filterWidth', 'cwPitch']) {
    state.fieldStatus![path] = { ...state.fieldStatus!['main.freqHz']!,
      observed: true, freshness: 'fresh', availability: 'available' };
  }
  h.state = state;
  for (const update of stateReaders) update();
}

/** The server's follow grant and frame for the CW window: 600 Hz pitch, 500 Hz filter, the margin. */
function fireCwFrame(dial: number): void {
  const socket = wsInstances.find((ws) => ws.url.includes('/api/v1/scope'))!;
  const low = dial - 312.5, high = dial + 312.5;
  socket.simulateMessage(JSON.stringify({ type: 'granted', sourceId: 'audio_fft', receiver: null,
    view: { startHz: low, endHz: high }, coverage: { startHz: low, endHz: high }, width: 50, fps: 20 }));
  socket.simulateMessage(scopeWire({ source: 'audio_fft', sourceId: 'audio_fft', receiver: null,
    viewStartHz: low, viewEndHz: high, pixels: new Uint8Array(50).fill(8) }));
  draw();
}

/** The audio frequency a frame column is labelled with, by the renderer's own axis. */
function labelledHz(rendered: SpectrumState, column: number, columns: number): number {
  const { zero, perHz } = rendered.projection!;
  return (column / columns - zero) / perHz;
}

beforeEach(() => {
  localStorage.clear();
  h.renders = [];
  hidden = false;
  raf = new Map();
  wsInstances.length = 0;
  vi.stubGlobal('WebSocket', MockWebSocket);
  vi.spyOn(controllerClient, 'sessionMode', 'get').mockReturnValue(false);
  vi.spyOn(controllerClient, 'protocols').mockReturnValue([]);
  const scope = new ScopeController((name: string) => {
    void name;
    return new WsChannel(false);
  });
  h.scope = scope;
  h.caps = structuredClone(IC7300_CAPABILITIES);
  h.host = new PresentationResourceHost('mor5865');
  h.host.configure('audio-fft', { available: true, selected: true, driver: scope.audioFftDriver });
  scope.registerPresentationDriver(h.host);
  target = document.createElement('div');
  document.body.append(target);
  Object.defineProperty(HTMLElement.prototype, 'setPointerCapture', { configurable: true, value: vi.fn() });
  Object.defineProperty(HTMLElement.prototype, 'releasePointerCapture', { configurable: true, value: vi.fn() });
  vi.stubGlobal('ResizeObserver', class {
    constructor(private callback: ResizeObserverCallback) {}
    observe(element: Element) {
      const callback = (rect: DOMRectReadOnly) => {
        this.callback([{ target: element, contentRect: rect } as ResizeObserverEntry], this as unknown as ResizeObserver);
      };
      resizeObserver = { element, callback };
      callback(new DOMRect(0, 0, 400, 160));
    }
    unobserve() {}
    disconnect() {}
  });
  vi.stubGlobal('IntersectionObserver', class {
    constructor(private cb: IntersectionObserverCallback) {}
    observe(element: Element) {
      this.cb([{ target: element, isIntersecting: true } as IntersectionObserverEntry], {} as IntersectionObserver);
    }
    unobserve() {}
    disconnect() {}
  });
  let handle = 0;
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => { raf.set(++handle, callback); return handle; });
  vi.stubGlobal('cancelAnimationFrame', (id: number) => { raf.delete(id); });
  originalHiddenDescriptor = Object.getOwnPropertyDescriptor(document, 'hidden');
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden });
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockImplementation(function (this: HTMLCanvasElement) {
    // The renderer's offscreen layers reach their own canvas through the
    // context; any method this harness does not model is a no-op.
    const model = {
      canvas: this,
      setTransform() {}, clearRect() {}, fillRect() {}, drawImage() {}, putImageData() {},
      createLinearGradient: () => ({ addColorStop() {} }),
      createImageData: (w: number, height: number) => ({ data: new Uint8ClampedArray(w * height * 4), width: w, height }),
      getImageData: (_x: number, _y: number, w: number, height: number) => ({ data: new Uint8ClampedArray(w * height * 4), width: w, height }),
      measureText: () => ({ width: 8 }),
    };
    return new Proxy(model, { get: (target, key) => key in target ? Reflect.get(target, key) : () => {} }) as unknown as CanvasRenderingContext2D;
  });
});

afterEach(async () => {
  if (instance) await unmount(instance);
  instance = undefined;
  await h.host.teardown();
  for (const ws of wsInstances) ws.close();
  target.remove();
  if (originalHiddenDescriptor) Object.defineProperty(document, 'hidden', originalHiddenDescriptor);
  Reflect.deleteProperty(HTMLElement.prototype, 'setPointerCapture');
  Reflect.deleteProperty(HTMLElement.prototype, 'releasePointerCapture');
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("AudioSpectrumPanel keeps the labels of a retained frame through a retune (MOR-5865)", () => {
  it('moving the dial 100 Hz does not relabel a received CW bin from 600 to 500 Hz', async () => {
    patchAudioState({ mode: 'CW', filterWidth: 500, cwPitch: 600 });
    instance = mount(AudioSpectrumPanel, { target, props: {} });
    flushSync();
    const socket = wsInstances.find((ws) => ws.url.includes('/api/v1/scope'))!;
    socket.simulateOpen();
    await vi.waitFor(() => expect(socket.sent.some((raw) => raw.includes('"audio_fft"'))).toBe(true));
    fireCwFrame(DIAL);
    // The stream took the frame, so the canvas renders it.
    expect((h.scope as ScopeController).stream('audio_fft').latest('audio_fft:*')?.pixels).toHaveLength(50);
    expect(h.renders.length).toBeGreaterThan(0);
    // The frame in hand: its middle column is the 600 Hz station, the axis
    // runs audio 287.5..912.5 Hz across the canvas.
    const received = h.renders.at(-1)!;
    expect(received.projection).not.toBeNull();
    expect(labelledHz(received, 25, 50)).toBeCloseTo(600, 1);

    // The operator retunes 100 Hz up. The server re-anchors its follow view,
    // but no frame has arrived for it: whatever the canvas paints meanwhile
    // (the filter-width tween still asks for frames) keeps the labels the
    // retained bins were received with. Derived from the latest state, the
    // same column read 500 Hz.
    patchAudioState({ freqHz: DIAL + 100, mode: 'CW', filterWidth: 500, cwPitch: 600 });
    h.renders.length = 0;
    // The canvas is resized while no frame has arrived for the new dial: it
    // repaints the bins it still holds.
    resizeObserver!.callback(new DOMRect(0, 0, 410, 160));
    draw();
    expect(h.renders.length).toBeGreaterThan(0);
    for (const rendered of h.renders) expect(labelledHz(rendered, 25, 50)).toBeCloseTo(600, 1);

    // The next frame carries the re-anchored view: the station is on its pitch in it.
    fireCwFrame(DIAL + 100);
    expect(labelledHz(h.renders.at(-1)!, 25, 50)).toBeCloseTo(600, 1);
  });
});
