import { recordCanvasLayers } from '$lib/renderers/__tests__/canvas-layers-fixture';
import { webglFixture } from '$lib/renderers/__tests__/webgl-fixture';
import { loadAudioPassbandReplay, scopeWire } from '$lib/runtime/__tests__/scope-wire-fixture';
import { audioAxisTraceSample } from '../../panels/audio-scope/audio-spectrum-renderer';
import { audioScopeDisplayWindow, audioScopeProjection } from '$lib/runtime/adapters/scope-adapter';
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { get } from 'svelte/store';
import { t } from '$lib/i18n';
import { ScopeController } from '$lib/runtime/scope-controller.svelte';
import { PresentationResourceHost } from '$lib/runtime/resource-host';
import { setCapabilities, clearCapabilities, getCapabilities } from '$lib/stores/capabilities.svelte';
import { radio } from '$lib/stores/radio.svelte';
import { IC7300_CAPABILITIES, IC7300_STATE } from '$lib/runtime/adapters/__tests__/fixtures/ic7300-profile';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';
import { SpectrumRenderer, defaultSpectrumOptions } from '$lib/renderers/spectrum-renderer';
import { WaterfallRenderer, defaultWaterfallOptions } from '$lib/renderers/waterfall-renderer';
import type { WsChannel } from '$lib/transport/ws-client';
import * as componentKitActivation from '../../../component-kits/activation';
import FiniteControlRendererFixture from '../../../primitives/control-instruments/__tests__/support/FiniteControlRendererFixture.svelte';
import type { FiniteControlAppearance } from '../../../primitives/control-instruments/control-instrument-renderer.svelte';
import bandPlanGoldens from '../../../components/spectrum/__tests__/fixtures/band-plan-responses.json';
import producerFixtures from './fixtures/audio-fft-producer-frames.json';

const h = vi.hoisted(() => ({ scope: null as unknown, host: null as unknown }));
vi.mock('$lib/runtime/frontend-runtime', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/runtime/frontend-runtime')>();
  return {
    ...actual,
    get presentationResources() { return h.host; },
    runtime: new Proxy(actual.runtime, {
      get(target, key) {
        if (key === 'scope') return h.scope;
        if (key === 'acquireHardwareScope') return (consumer: string) =>
          (h.host as PresentationResourceHost<unknown>).acquire('hardware-scope', consumer);
        if (key === 'releaseHardwareScope') return (lease: Parameters<PresentationResourceHost<unknown>['release']>[0]) =>
          (h.host as PresentationResourceHost<unknown>).release(lease);
        return Reflect.get(target, key, target);
      },
    }),
  };
});
const txHarness = new ManagedAppTxHarness({ stale: true });
vi.mock('$lib/runtime/tx-controller/managed-app-host', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/runtime/tx-controller/managed-app-host')>(),
  getManagedAppTxController: () => txHarness.controller,
}));
import RadioLayout from './fixtures/HostedRadioLayoutFixture.svelte';
import SpectrumPanel from '../../../components/spectrum/SpectrumPanel.svelte';
import { requestWaterfallRefStep } from '../../../components/spectrum/waterfall-ref-step';
import * as transport from '$lib/transport/ws-client';
import { getVfoHandlers, getFilterHandlers } from '$lib/runtime/adapters/panel-adapters';

function channel() {
  const binary = new Set<(data: ArrayBuffer) => void>();
  const text = new Set<(message: Record<string, unknown>) => void>();
  // A send is an event a test awaits. `vi.waitFor` polls on the clock under a
  // 1 s cap of its own, which a starved runner misses while the send is still
  // a few microtasks away (MOR-5212).
  const waiters = new Set<(message: Record<string, unknown>) => void>();
  const sendRaw = vi.fn((message: Record<string, unknown>) => {
    for (const waiter of waiters) waiter(message);
    return true;
  });
  const sent = (matches: (message: Record<string, unknown>) => boolean): Promise<void> => {
    if (sendRaw.mock.calls.some(([message]) => matches(message))) return Promise.resolve();
    return new Promise((resolveSent) => {
      const waiter = (message: Record<string, unknown>) => {
        if (!matches(message)) return;
        waiters.delete(waiter);
        resolveSent();
      };
      waiters.add(waiter);
      onTestFinished(() => { waiters.delete(waiter); });
    });
  };
  return {
    state: 'connected', sessionEpoch: 1,
    connect: vi.fn(), disconnect: vi.fn(),
    sendRaw, sent,
    onMessage: (handler: (message: Record<string, unknown>) => void) => {
      text.add(handler); return () => { text.delete(handler); };
    },
    fireMessage: (message: Record<string, unknown>) => { for (const handler of text) handler(message); },
    onBinary: (handler: (data: ArrayBuffer) => void) => {
      binary.add(handler); return () => { binary.delete(handler); };
    },
    onStateChange: () => () => {}, onSessionTransition: () => () => {},
    fire: (data: ArrayBuffer) => { for (const handler of binary) handler(data); },
    handlerCount: () => binary.size,
  };
}
function producerFrame(name = 'uncropped') {
  const fixture = producerFixtures.frames.find(frame => frame.name === name)!;
  const pixels = Uint8Array.from(atob(fixture.wireBase64), char => char.charCodeAt(0)).slice(16);
  const data = scopeWire({ source: 'audio_fft', sourceId: 'audio_fft', receiver: null, viewStartHz: fixture.startHz, viewEndHz: fixture.endHz, pixels });
  return { data, pixels: new Uint8Array(data, 56 + 'audio_fft'.length), fixture };
}
/** `toEqual` as a predicate, to await one particular send. */
function carries(message: Record<string, unknown>, expected: Record<string, unknown>): boolean {
  try { expect(message).toEqual(expected); return true; } catch { return false; }
}
function frame(start = 14176000, end = 14200000, pixels = new Uint8Array([0, 16, 48, 80, 24, 8, 0, 32]), source: 'radio' | 'audio_fft' = 'audio_fft') {
  const data = scopeWire({ source, sourceId: source === 'radio' ? 'radio' : 'audio_fft', receiver: source === 'radio' ? 0 : null, viewStartHz: start, viewEndHz: end, pixels });
  return { data, pixels };
}
let host: PresentationResourceHost<unknown>;
let scope: ScopeController;
let audio: ReturnType<typeof channel>;
let hardware: ReturnType<typeof channel>;
let instance: ReturnType<typeof mount> | undefined;
let target: HTMLDivElement;
let raf: Map<number, FrameRequestCallback>;
let nextRaf: number;
const context = new Proxy({
  canvas: { width: 640, height: 240 },
  lineTo: vi.fn(),
  putImageData: vi.fn(),
  createImageData: (w: number, height: number) => ({ data: new Uint8ClampedArray(w * height * 4), width: w, height }),
  getImageData: (_x: number, _y: number, w: number, height: number) => ({ data: new Uint8ClampedArray(w * height * 4), width: w, height }),
  createLinearGradient: () => ({ addColorStop: () => {} }),
  measureText: () => ({ width: 20 }),
}, { get: (obj, key) => Reflect.get(obj, key) ?? (() => {}) });

const paintSpectrum = SpectrumRenderer.prototype.render;
const paintWaterfall = WaterfallRenderer.prototype.pushRow;
function expectCentralOutput(input: { pixels: Uint8Array }, options: Parameters<SpectrumRenderer['render']>[4]) {
  expect(options.sampleOffset).toBe(0);
  expect(options.sampleWindow).toEqual({ start: 0.5, end: 1 });
  const offset = Math.floor(input.pixels.length / 2);
  const converted = input.pixels.slice(offset).map(value => Math.round(Math.min(value, 160) / 2));
  const makeContext = () => new Proxy({
    ...context, canvas: { width: 640, height: 240 }, lineTo: vi.fn(), moveTo: vi.fn(), putImageData: vi.fn(),
  }, { get: (obj, key) => Reflect.get(obj, key) ?? (() => {}) });
  const actual = makeContext(); const expected = makeContext();
  // An odd RF raster straddles AF zero inside its DC bin. Preserve that
  // fractional position when comparing with the independently cropped bins.
  const expectedOptions = { ...options, sampleOffset: 0, sampleAmplitudeMax: 80,
    sampleWindow: { start: (input.pixels.length / 2 - offset) / converted.length, end: 1 } };
  recordCanvasLayers(actual as unknown as CanvasRenderingContext2D);
  paintSpectrum.call(new SpectrumRenderer(), actual as unknown as CanvasRenderingContext2D, input.pixels, 640, 240, options);
  recordCanvasLayers(expected as unknown as CanvasRenderingContext2D);
  paintSpectrum.call(new SpectrumRenderer(), expected as unknown as CanvasRenderingContext2D, converted, 640, 240, expectedOptions);
  // Inverting the cropped coordinate system can change peak X by ~1e-13.
  // Keep Y/amplitude exact, and compare X to sub-pixel machine precision.
  const positions = (calls: number[][]) => calls.map(([x, y]) => [Number(x.toFixed(9)), y]);
  expect(positions(actual.lineTo.mock.calls)).toEqual(positions(expected.lineTo.mock.calls));
  expect(positions(actual.moveTo.mock.calls)).toEqual(positions(expected.moveTo.mock.calls));
  const f = webglFixture(640, 240);
  paintWaterfall.call(new WaterfallRenderer(f.canvas, { ...defaultWaterfallOptions, ...options }), input.pixels);
  const uploaded = f.named('texSubImage2D').at(-1)!;
  const bins = input.pixels;
  expect((uploaded.args[8] as Uint8Array).subarray(0, bins.length)).toEqual(bins);
  expect(uploaded.args[4]).toBe(input.pixels.length);
  return converted;
}

function select(audioFft: boolean, generation = 1) {
  setCapabilities({ ...IC7300_CAPABILITIES, providerGeneration: generation,
    scope: !audioFft, scopeSource: audioFft ? 'audio_fft' : 'hardware', audioFftAvailable: true });
  radio.current = { ...IC7300_STATE, providerGeneration: generation };
  host.configure('hardware-scope', { available: !audioFft, selected: !audioFft, driver: scope.hardwareScopeDriver });
  scope.registerPresentationDriver(host);
  host.configure('audio-fft', { available: true, selected: true });
  flushSync();
}
function draw() {
  flushSync();
  const tasks = [...raf.values()]; raf.clear();
  for (const callback of tasks) callback(0);
}
function mountPanel(layout = true) {
  instance = layout ? mount(RadioLayout, { target, props: { skinId: 'sdr-test' } }) : mount(SpectrumPanel, { target });
  flushSync();
}

beforeEach(() => {
  localStorage.clear();
  context.lineTo.mockClear(); context.putImageData.mockClear();
  Object.defineProperty(HTMLElement.prototype, 'setPointerCapture', { configurable: true, value: vi.fn() });
  Object.defineProperty(HTMLElement.prototype, 'releasePointerCapture', { configurable: true, value: vi.fn() });
  vi.stubGlobal('PointerEvent', class extends MouseEvent { pointerId = 1; pointerType = 'mouse'; });
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: 1440 });
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: 900 });
  Object.defineProperty(document, 'hidden', { configurable: true, value: false });
  recordCanvasLayers(context as unknown as CanvasRenderingContext2D);
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue({ x: 0, y: 0, left: 0, top: 0, right: 640, bottom: 240, width: 640, height: 240, toJSON: () => ({}) });
  vi.stubGlobal('ResizeObserver', class {
    constructor(private callback: ResizeObserverCallback) {}
    observe(element: Element) { this.callback([{ target: element, contentRect: element.getBoundingClientRect() } as ResizeObserverEntry], this as unknown as ResizeObserver); }
    unobserve() {} disconnect() {}
  });
  raf = new Map(); nextRaf = 0;
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => { raf.set(++nextRaf, callback); return nextRaf; });
  vi.stubGlobal('cancelAnimationFrame', (id: number) => { raf.delete(id); });
  hardware = channel(); audio = hardware;
  scope = new ScopeController(name => (name === 'scope' ? hardware : audio) as unknown as WsChannel);
  host = new PresentationResourceHost('mor2355'); h.host = host; h.scope = scope;
  target = document.createElement('div'); document.body.append(target);
  txHarness.reset({ stale: true });
});
afterEach(async () => {
  if (instance) await unmount(instance); instance = undefined;
  await host.teardown(); clearCapabilities(); radio.current = null;
  target.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  Reflect.deleteProperty(HTMLElement.prototype, 'setPointerCapture');
  Reflect.deleteProperty(HTMLElement.prototype, 'releasePointerCapture');
});

// Every case mounts the REAL RadioLayout (about 1000 DOM nodes under jsdom
// with the Svelte dev runtime). Measured on a healthy host that is 0.1-0.5 s
// per case, and a CPU profile of the mount shows no single hot spot: the time
// is spread over jsdom tree walks and Svelte effect flushes, so there is no
// one cost to cut without mounting less of the layout, which these tests
// exist to exercise. The cost scales with machine speed (11 cases take 1 s
// here, 4 s on a normal CI runner, 14-16 s on a starved one), so vitest's
// 5 s default left a starved runner no margin (MOR-4533). The budget is a
// machine-speed ceiling, not a behaviour bound; a real hang still fails.
const LAYOUT_MOUNT_TIMEOUT_MS = 30_000;

it.each([false, true])('desktop waterfall adapts and REF uses the available controls (finite appearance: %s)', async (finite) => {
  const appearance: FiniteControlAppearance = {
    action: FiniteControlRendererFixture as FiniteControlAppearance['action'],
    toggle: FiniteControlRendererFixture as FiniteControlAppearance['toggle'],
    choice: FiniteControlRendererFixture as FiniteControlAppearance['choice'],
  };
  vi.spyOn(componentKitActivation, 'getSelectedFiniteControlAppearance').mockReturnValue(finite ? appearance : undefined);
  vi.spyOn(transport, 'getControlSession').mockReturnValue({ state: 'connected', epoch: 1 });
  const options = vi.spyOn(WaterfallRenderer.prototype, 'updateOptions');
  const send = vi.spyOn(transport, 'sendCommand').mockReturnValue(true);
  select(false);
  instance = mount(RadioLayout, { target, props: { skinId: 'desktop-v2' } });
  flushSync();
  await vi.waitFor(() => expect(hardware.connect).toHaveBeenCalledWith('/api/v1/scope'));
  hardware.fire(frame(14100000, 14200000, undefined, 'radio').data);
  draw();
  expect(options).toHaveBeenLastCalledWith(expect.objectContaining({ autoFloor: true, refLevel: 0 }));
  const ref = target.querySelector('[data-testid="scope-ref"]')!;
  expect(ref.querySelector('[data-testid="scope-ref-value"]')?.textContent).toBe(finite ? '5' : '0');
  if (finite) {
    expect(target.querySelector('[data-testid="scope-auto-floor-toggle"]')).toBeNull();
    expect(requestWaterfallRefStep(1)).toBe(false);
    ref.querySelector<HTMLButtonElement>('[data-testid="external-+"]')!.click();
  } else {
    target.querySelector<HTMLButtonElement>('[data-testid="scope-more"]')!.click();
    flushSync();
    expect(target.querySelector('[data-testid="scope-auto-floor-toggle"]')?.getAttribute('aria-pressed')).toBe('true');
    const increaseOffset = t('core.scope.more.increase', { control: t('core.scope.more.waterfallOffset') });
    ref.querySelector<HTMLButtonElement>(`[aria-label="${increaseOffset}"]`)!.click();
    draw();
    expect(ref.querySelector('[data-testid="scope-ref-value"]')?.textContent).toBe('+5');
  }
  expect(send.mock.calls.filter(([name]) => name === 'set_scope_ref').map(([, params]) => params))
    .toEqual(finite ? [{ ref: 10 }] : []);
}, LAYOUT_MOUNT_TIMEOUT_MS);

describe('MOR-2545 PR2 — the scope status renders exactly once on both desktop faces', { timeout: LAYOUT_MOUNT_TIMEOUT_MS }, () => {
  // Composed regression for the review finding: the head handed the status
  // to the toolbar for EVERY scope source, but SpectrumPanel never mounts
  // SpectrumToolbar for audio_fft, so the status silently vanished. Each
  // case must show exactly ONE surface: removing the toolbar seat OR the
  // audio_fft standalone fallback drops the count to zero; rendering both
  // (the old duplicate-row shape) raises it to two.
  it.each([
    ['desktop-v2', false],
    ['sdr-test', false],
    ['desktop-v2', true],
    ['sdr-test', true],
  ] as const)('%s / audio_fft=%s renders exactly one scope-display surface', (skinId, audioFft) => {
    select(audioFft);
    instance = mount(RadioLayout, { target, props: { skinId } });
    flushSync();
    const surfaces = target.querySelectorAll('[data-testid="scope-display-surface"]');
    expect(surfaces).toHaveLength(1);
    if (audioFft) {
      // No toolbar exists for audio_fft: the surface stays standalone in
      // the center column, docked in its semantic panel.
      expect(surfaces[0]!.closest('.spectrum-toolbar')).toBeNull();
      expect(surfaces[0]!.closest('.desktop-controls-center')).not.toBeNull();
    } else {
      // The hosted row carries the indicator at its right end.
      expect(surfaces[0]!.closest('.spectrum-toolbar')).not.toBeNull();
      expect(surfaces[0]!.closest('[data-testid="toolbar-scope-status"]')).not.toBeNull();
    }
  });

  // MOR-2545 PR2 review (coordinator decision): the compact form is ONLY
  // for the toolbar row. jsdom cannot compute the cascade, so the toolbar
  // side asserts the span carrying the class the host rule targets (the
  // rule itself is pinned in SpectrumToolbar.component.test.ts); the
  // audio_fft standalone mount asserts the visible text itself.
  it('keeps the readout text visible on the standalone mount and hidden only inside the toolbar host', async () => {
    select(false);
    instance = mount(RadioLayout, { target, props: { skinId: 'desktop-v2' } });
    flushSync();
    const hosted = target.querySelector('[data-testid="toolbar-scope-status"] .scope-display-text');
    expect(hosted).not.toBeNull();
    select(true, 2);
    await vi.waitFor(() => {
      const standalone = target.querySelector('.desktop-controls-center .scope-display-text');
      expect(standalone).not.toBeNull();
      // The mocked runtime facade never runs bootstrap(), so its private
      // `_defaultScopeSource` stays null no matter what `select()` writes to
      // the capabilities store — the fixture's honest standalone readout is
      // the sourceless idle string. What this test pins is VISIBILITY: the
      // text is rendered (non-empty, exact, placeholder-free) on the
      // standalone mount while the toolbar host hides it.
      expect(standalone!.textContent).toBe('inactive · HW off');
    });
    const standalone = target.querySelector('.desktop-controls-center .scope-display-text')!;
    expect(standalone.textContent).not.toMatch(/—|\?|UNKNOWN/);
  });

  // PR #3598 report item 7: clicking EiBi in the More panel closes the
  // panel, as the old layer dropdown closed itself. Composed end-to-end:
  // real SpectrumToolbar, real ScopeControlsSurface, real More panel.
  it('closes the More panel when EiBi opens from it', async () => {
    const jsonOk = (body: unknown) =>
      ({ ok: true, json: () => Promise.resolve(body) }) as Response;
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/v1/band-plan/layers')) return jsonOk(bandPlanGoldens.layers);
      if (url.includes('/api/v1/band-plan/config')) return jsonOk(bandPlanGoldens.config.US);
      return jsonOk({});
    }));
    select(false);
    mountPanel();
    target.querySelector<HTMLButtonElement>('[data-testid="scope-more"]')!.click();
    // MOR-2545 PR3: the EiBi entry is a capsule key of the More screen
    // group (`eibi-key`), not the old chrome `eibi-browser-btn` button.
    await vi.waitFor(() => expect(target.querySelector('.eibi-key')).not.toBeNull());
    expect(target.querySelector('[data-testid="scope-more-panel"]')).not.toBeNull();
    target.querySelector<HTMLButtonElement>('.eibi-key')!.click();
    flushSync();
    expect(target.querySelector('[data-testid="scope-more-panel"]')).toBeNull();
    expect(target.querySelector('.eibi-modal')).not.toBeNull();
  });
});

describe('MOR-2355 central default scope source', { timeout: LAYOUT_MOUNT_TIMEOUT_MS }, () => {
  it('renders parsed audio FFT in the real SDR center with AF bounds and no RF actions', async () => {
    select(true);
    const render = vi.spyOn(SpectrumRenderer.prototype, 'render');
    const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    const options = vi.spyOn(WaterfallRenderer.prototype, 'updateOptions');
    const tune = vi.spyOn(getVfoHandlers(), 'onFreqChange');
    const filter = vi.spyOn(getFilterHandlers(), 'onFilterWidthCommit');
    const send = vi.spyOn(transport, 'sendCommand');
    mountPanel();
    const panel = target.querySelector('.content-center .spectrum-panel');
    expect(panel).not.toBeNull();
    await vi.waitFor(() => expect(audio.connect).toHaveBeenCalledWith('/api/v1/scope'));
    expect(host.snapshot('hardware-scope').demand).toBe(0);
    expect(host.snapshot('hardware-scope').demand).toBe(0);
    expect(host.snapshot('audio-fft').demand).toBe(2);
    expect(audio.connect).toHaveBeenCalledTimes(1);
    const input = producerFrame();
    expect(input.pixels).toHaveLength(2049);
    expect(input.fixture.startHz).toBe(14176000);
    const expectedPixels = input.pixels.slice(1024).map(value => Math.round(value / 2));
    audio.fire(input.data); draw();
    const renderCountAfterFrame = render.mock.calls.length;
    draw();
    expect(render).toHaveBeenCalledTimes(renderCountAfterFrame);
    expect(get(scope.stream('audio_fft').geometry)?.view.startHz).toBe(14176000);
    const latest = scope.stream('audio_fft').latest('audio_fft:*');
    expect(latest?.pixels).toHaveLength(2049);
    expect(Math.max(...latest!.pixels!)).toBe(160);
    const rendered = render.mock.calls.at(-1)!;
    expect(rendered[0]).toBe(context);
    expect(rendered[1]).toBe(latest!.pixels);
    expect(rendered.slice(2, 4)).toEqual([640, 240]);
    expect(rendered[4]).toMatchObject({ spanHz: 12000, sampleSpanHz: 12000, centerHz: 6000,
      showRfOverlays: false, tuneHz: 0, passbandHz: 0, sampleOffset: 0,
      sampleWindow: { start: 0.5, end: 1 }, sampleAmplitudeMax: 160 });
    expect(render.mock.calls.at(-1)![1].buffer).toBe(input.data);
    expect(render.mock.calls.at(-1)![1].byteOffset).toBe(56 + 'audio_fft'.length);
    expect(push.mock.calls.at(-1)![0]).toBe(render.mock.calls.at(-1)![1]);
    expect(expectCentralOutput(input, render.mock.calls.at(-1)![4])).toEqual(expectedPixels);
    expect(options).toHaveBeenLastCalledWith(expect.objectContaining({ centerHz: 6000, spanHz: 12000 }));
    expect(panel!.textContent).toContain('Audio FFT · AF');
    expect(panel!.querySelector('.freq-axis')!.textContent).toContain('0 kHz');
    expect(panel!.querySelector('.freq-axis')!.textContent).toContain('12 kHz');
    expect(panel!.querySelector('.spectrum-toolbar')).toBeNull();
    expect(panel!.querySelector('.passband-resize-zone, .tune-line, .span-indicators')).toBeNull();
    panel!.dispatchEvent(new WheelEvent('wheel', { deltaY: 100, bubbles: true }));
    const area = panel!.querySelector('.waterfall-content')!;
    area.dispatchEvent(new PointerEvent('pointerdown', { button: 0, clientX: 100, bubbles: true }));
    window.dispatchEvent(new PointerEvent('pointermove', { clientX: 180, bubbles: true }));
    window.dispatchEvent(new PointerEvent('pointerup', { clientX: 180, bubbles: true }));
    const canvas = area.querySelector('canvas')!;
    canvas.dispatchEvent(new PointerEvent('pointerdown', { button: 0, clientX: 100, bubbles: true }));
    canvas.dispatchEvent(new PointerEvent('pointerup', { button: 0, clientX: 100, bubbles: true }));
    const toggle = panel!.querySelector<HTMLButtonElement>('[aria-label="Scope viewer"]')!;
    toggle.click(); flushSync();
    expect(host.snapshot('audio-fft').demand).toBe(1);
    expect(panel!.textContent).toContain('Scope viewer OFF');
    toggle.click(); flushSync();
    expect(host.snapshot('audio-fft').demand).toBe(2);
    expect(audio.connect).toHaveBeenCalledTimes(1);
    expect(tune).not.toHaveBeenCalled(); expect(filter).not.toHaveBeenCalled(); expect(send).not.toHaveBeenCalled();
    await unmount(instance!); instance = undefined;
    await vi.waitFor(() => expect(host.snapshot('audio-fft').demand).toBe(0));
    expect(audio.handlerCount()).toBe(0);
  });

  it('does not demand or paint the sidebar audio scope while it is outside the viewport', async () => {
    const callbacks = new Map<Element, IntersectionObserverCallback>();
    const observer = {
      observe: vi.fn(), unobserve: vi.fn(), disconnect: vi.fn(), takeRecords: vi.fn(() => []),
      root: null, rootMargin: '64px', thresholds: [0],
    } as unknown as IntersectionObserver;
    vi.stubGlobal('IntersectionObserver', class {
      constructor(private notify: IntersectionObserverCallback) {}
      observe = (element: Element) => { callbacks.set(element, this.notify); observer.observe(element); };
      unobserve = observer.unobserve;
      disconnect = observer.disconnect;
      takeRecords = observer.takeRecords;
      root = null;
      rootMargin = '64px';
      thresholds = [0];
    });
    select(true);
    mountPanel();

    await vi.waitFor(() => expect(host.snapshot('audio-fft').demand).toBe(1));
    expect(observer.observe).toHaveBeenCalled();
    const panel = target.querySelector<HTMLElement>('.audio-spectrum-panel')!;
    expect(panel.dataset.streaming).toBe('false');

    callbacks.get(panel.querySelector('canvas')!)?.([{
      isIntersecting: true, target: panel,
    } as unknown as IntersectionObserverEntry], observer);
    flushSync();
    expect(host.snapshot('audio-fft').demand).toBe(2);
    expect(panel.dataset.streaming).toBe('true');

    callbacks.get(panel.querySelector('canvas')!)?.([{
      isIntersecting: false, target: panel,
    } as unknown as IntersectionObserverEntry], observer);
    flushSync();
    expect(host.snapshot('audio-fft').demand).toBe(1);
    expect(panel.dataset.streaming).toBe('false');
  });

  it('uses observed carrier and frame-local geometry for positive-frequency bins in cropped and recentered output', async () => {
    select(true); mountPanel(false);
    const render = vi.spyOn(SpectrumRenderer.prototype, 'render');
    const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    await vi.waitFor(() => expect(audio.connect).toHaveBeenCalledTimes(1));
    for (const [name, count, span, center] of [
      ['uncropped', 1025, 12000, 6000],
      ['recentered', 1025, 12000, 6000],
      ['cropped', 257, 3000, 1500],
    ] as const) {
      // MOR-3471: the waterfall freshness gate collapses sub-40ms-spaced
      // deliveries as a replay burst; the producer cadence is fps=20
      // (50 ms), so pace the frames to live spacing before firing.
      await new Promise(resolve => setTimeout(resolve, 50));
      const input = producerFrame(name);
      // A recentered RF frame accompanies the observed QSY; its carrier is
      // control-plane evidence, never inferred from the binary frame.
      radio.current = { ...radio.current!, main: { ...radio.current!.main!, freqHz: input.fixture.centerHz } };
      flushSync();
      audio.fire(input.data); draw();
      const projected = render.mock.calls.at(-1)![1];
      expect(projected).toHaveLength(count * 2 - 1);
      expect(projected).toEqual(input.pixels);
      expect(projected.buffer).toBe(input.data);
      expect(projected.byteOffset).toBe(56 + 'audio_fft'.length);
      const renderOptions = render.mock.calls.at(-1)![4];
      expect(renderOptions).toMatchObject({ spanHz: span, sampleSpanHz: span, centerHz: center, sampleOffset: 0,
        sampleWindow: { start: 0.5, end: 1 }, sampleAmplitudeMax: 160 });
      // MOR-4383: the delivery carries the frame identity (scopeWire
      // defaults seq 0, epoch 1); same-seq redeliveries dedupe by design.
      expect(push).toHaveBeenLastCalledWith(projected, { slot: 'audio_fft:*', seq: 0, epoch: 1, sentAtMs: expect.any(Number) });
      expect(target.querySelector('.freq-axis')!.textContent).toContain(`${span / 1000} kHz`);
      const displayed = expectCentralOutput(input, renderOptions);
      expect(displayed).toHaveLength(count);
      expect(displayed).toEqual(input.pixels.slice((input.pixels.length - 1) / 2).map(value => Math.round(value / 2)));
      expect(displayed[64]).toBeGreaterThan(displayed[40]);
      expect(displayed[192]).toBeGreaterThan(displayed[160]);
    }
  });

  it('preserves distinct 80/120/160 producer levels in the trace, peak hold and waterfall', async () => {
    select(true); mountPanel(false);
    const render = vi.spyOn(SpectrumRenderer.prototype, 'render');
    const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    await vi.waitFor(() => expect(audio.connect).toHaveBeenCalledTimes(1));
    const input = frame(14176000, 14200000, new Uint8Array([160, 120, 80, 0, 80, 120, 160]));
    audio.fire(input.data); draw();
    const projected = render.mock.calls.at(-1)![1];
    expect(projected).toEqual(new Uint8Array([160, 120, 80, 0, 80, 120, 160]));
    expect(projected.buffer).toBe(input.data);
    expect(projected.byteOffset).toBe(56 + 'audio_fft'.length);
    const renderOptions = render.mock.calls.at(-1)![4];
    expect(renderOptions).toMatchObject({ sampleOffset: 0, sampleWindow: { start: 0.5, end: 1 }, sampleAmplitudeMax: 160 });
    expect(expectCentralOutput(input, renderOptions)).toEqual(new Uint8Array([0, 40, 60, 80]));
    // MOR-4383: the delivery carries the frame identity (scopeWire defaults).
    expect(push).toHaveBeenLastCalledWith(projected, { slot: 'audio_fft:*', seq: 0, epoch: 1, sentAtMs: expect.any(Number) });

    const renderer = new SpectrumRenderer();
    renderer.setAvgEnabled(false);
    renderer.setPeakHoldEnabled(true);
    context.lineTo.mockClear();
    renderer.render(context as unknown as CanvasRenderingContext2D, projected, 4, 100,
      { ...defaultSpectrumOptions, showRfOverlays: false, sampleOffset: 0, sampleWindow: { start: 0.5, end: 1 }, sampleAmplitudeMax: 160 });
    // The affine AF window contains three positive peak bins; the DC bin
    // straddles its left edge. These are the three current trace levels.
    const positiveTraceY = context.lineTo.mock.calls.slice(-6, -3).map(call => call[1]);
    expect(positiveTraceY[0]).toBeGreaterThan(positiveTraceY[1]);
    expect(positiveTraceY[1]).toBeGreaterThan(positiveTraceY[2]);
    context.lineTo.mockClear();
    renderer.render(context as unknown as CanvasRenderingContext2D, new Uint8Array(7), 4, 100,
      { ...defaultSpectrumOptions, showRfOverlays: false, sampleOffset: 0, sampleWindow: { start: 0.5, end: 1 }, sampleAmplitudeMax: 160 });
    const peakYs = context.lineTo.mock.calls.slice(-4).map(call => call[1]);
    expect(new Set(peakYs).size).toBe(4);
  });

  it('preserves hardware rendering and switches source with one demand and clean canvases', async () => {
    select(false); mountPanel(false);
    const push = vi.spyOn(WaterfallRenderer.prototype, 'pushRow');
    await vi.waitFor(() => expect(hardware.connect).toHaveBeenCalledWith('/api/v1/scope'));
    expect(host.snapshot('audio-fft').demand).toBe(0);
    const input = frame(14100000, 14200000, undefined, 'radio'); hardware.fire(input.data); draw();
    // MOR-4383: the raw pixels flow unfiltered; the delivery carries the
    // frame identity (scopeWire defaults seq 0, epoch 1).
    expect(push).toHaveBeenCalledWith(input.pixels, { slot: 'radio:0', seq: 0, epoch: 1, sentAtMs: expect.any(Number) });
    expect(target.querySelector('.spectrum-toolbar')).not.toBeNull();
    target.querySelector<HTMLButtonElement>('[title="Expand spectrum"]')!.click(); flushSync();
    expect(target.querySelector('.spectrum-panel.fullscreen')).not.toBeNull();
    const original = target.querySelector('canvas');
    select(true, 2);
    await vi.waitFor(() => expect(audio.connect).toHaveBeenCalledTimes(2));
    expect(host.snapshot('hardware-scope').demand).toBe(0);
    expect(host.snapshot('audio-fft').demand).toBe(1);
    expect(hardware.handlerCount()).toBe(1);
    expect(target.querySelector('canvas')).not.toBe(original);
    expect(target.querySelector('.spectrum-panel.fullscreen')).toBeNull();
    expect(target.querySelector('.freq-axis')).toBeNull();
    audio.fire(producerFrame().data); draw();
    expect(target.textContent).toContain('12 kHz');
    select(false, 3);
    await vi.waitFor(() => expect(audio.disconnect).toHaveBeenCalledTimes(2));
    expect(host.snapshot('audio-fft').demand).toBe(0);
    expect(host.snapshot('hardware-scope').demand).toBe(1);
    expect(audio.handlerCount()).toBe(1);
    await unmount(instance!); instance = undefined;
    await vi.waitFor(() => expect(host.snapshot('hardware-scope').demand).toBe(0));
    expect(hardware.handlerCount()).toBe(0);
    expect(getCapabilities()?.scopeSource).toBe('hardware');
  });
});

/**
 * MOR-4604 (gate round 1, P1-1/P1-2): the Audio Scope and an audio-mode
 * SpectrumPanel share one audio_fft wire subscription (ScopeStream keeps the
 * widest surface's request). Both real panels are mounted at different widths;
 * the subscription the browser sends and every reply it gets come from
 * tests/test_audio_scope_passband_replay.py, which drives the real
 * ScopeHandler, ScopeHub and the server-built AudioFftSource (production FFT
 * size) and asserts tests/fixtures/audio-scope-passband/usb-tone.{json,bin}.
 */
describe('MOR-4604 Audio Scope beside the audio SpectrumPanel', { timeout: LAYOUT_MOUNT_TIMEOUT_MS }, () => {
  const TRACE_STYLE = 'rgba(0, 220, 220, 0.9)';

  async function expectLatestAudioFftSubscription(expected: Record<string, unknown>) {
    const isAudioFftSubscribe = (message: Record<string, unknown>) =>
      message['type'] === 'subscribe' && message['sourceId'] === 'audio_fft';
    const subscriptions = () => audio.sendRaw.mock.calls.map(([message]) => message).filter(isAudioFftSubscribe);

    await audio.sent(message => isAudioFftSubscribe(message) && carries(message, expected));
    expect(subscriptions().at(-1)).toEqual(expected);
  }

  it('rejects a conflicting subscription sent after the recorded request', async () => {
    const { replay } = loadAudioPassbandReplay('usb-tone');
    const expected = replay.case.subscribe;
    const conflicting = { ...expected, width: 400 };

    const check = expectLatestAudioFftSubscription(expected);
    audio.sendRaw(expected);
    audio.sendRaw(conflicting);

    await expect(check).rejects.toMatchObject({ actual: conflicting, expected });
  });

  function audioCapture() {
    let style = '';
    let path: [number, number][] = [];
    const strokes: { style: string; points: [number, number][] }[] = [];
    const texts: { text: string; x: number }[] = [];
    const ctx = new Proxy({
      canvas: { width: 400, height: 160 },
      beginPath() { path = []; },
      moveTo(x: number, y: number) { path.push([x, y]); },
      lineTo(x: number, y: number) { path.push([x, y]); },
      stroke() { strokes.push({ style, points: [...path] }); },
      fill() {},
      fillText(value: string, x: number) { texts.push({ text: String(value), x }); },
      createLinearGradient: () => ({ addColorStop: () => {} }),
      measureText: () => ({ width: 20 }),
      set strokeStyle(value: string) { style = value; },
    }, { get: (obj, key) => Reflect.get(obj, key) ?? (() => {}) }) as unknown as CanvasRenderingContext2D;
    return { ctx, strokes, texts };
  }

  it('both panels request one passband view; the Audio Scope renders the native grant with the tone at its own frequency', async () => {
    const { replay, frame: wire } = loadAudioPassbandReplay('usb-tone');
    select(true);
    const fieldStatus = { ...IC7300_STATE.fieldStatus! };
    for (const path of ['main.freqHz', 'main.mode', 'main.filterWidth']) {
      fieldStatus[path] = { ...IC7300_STATE.fieldStatus!['main.freqHz']!,
        observed: true, freshness: 'fresh', availability: 'available' };
    }
    radio.current = { ...radio.current!, fieldStatus,
      main: { ...radio.current!.main!, freqHz: replay.case.tunedHz, mode: replay.case.mode,
        filterWidth: replay.case.filterWidthHz } };
    flushSync();
    // The sidebar Audio Scope is 400 px wide, the central SpectrumPanel 800.
    const rect = (width: number, height: number) => ({ x: 0, y: 0, left: 0, top: 0, right: width, bottom: height,
      width, height, toJSON: () => ({}) });
    vi.mocked(HTMLElement.prototype.getBoundingClientRect).mockImplementation(function (this: HTMLElement) {
      return this.closest('.audio-spectrum-panel') ? rect(400, 160) : rect(800, 240);
    });
    const audioDraw = audioCapture();
    recordCanvasLayers(audioDraw.ctx);
    vi.mocked(HTMLCanvasElement.prototype.getContext).mockImplementation(function (this: HTMLCanvasElement, kind: string) {
      if (kind === 'webgl2') return webglFixture(this.width, this.height).gl;
      // The Audio Scope's own canvas and its offscreen layer caches.
      return this.closest('.audio-spectrum-panel') || !this.isConnected ? audioDraw.ctx : context;
    } as typeof HTMLCanvasElement.prototype.getContext);
    const render = vi.spyOn(SpectrumRenderer.prototype, 'render');
    mountPanel();
    expect(target.querySelector('.content-center .spectrum-panel')).not.toBeNull();
    expect(target.querySelector('.audio-spectrum-panel')).not.toBeNull();
    // The widest surface's width, the shared passband view: exactly the
    // document the server replay was produced from. The send comes after the
    // mount's async hops, so it is awaited, not polled for.
    await expectLatestAudioFftSubscription(replay.case.subscribe);

    for (const message of replay.messages) audio.fireMessage(message);
    const stream = scope.stream('audio_fft');
    const finalGrant = replay.messages.at(-1)!;
    expect(get(stream.granted)?.width).toBe(finalGrant['width']);
    // The filter-width tween and the trace smoothing settle over repeated frames.
    for (let i = 0; i < 40; i += 1) { audio.fire(wire.slice(0)); draw(); }

    const latest = stream.latest('audio_fft:*');
    expect(latest?.pixels).toHaveLength(finalGrant['width'] as number);
    const geometry = get(stream.geometry)!;
    expect(geometry.view).toEqual(finalGrant['view']);
    // The central SpectrumPanel renders the same frame.
    expect(render.mock.calls.at(-1)![1]).toHaveLength(finalGrant['width'] as number);

    const trace = audioDraw.strokes.filter(stroke => stroke.style === TRACE_STYLE).at(-1);
    expect(trace).toBeDefined();
    const projection = audioScopeProjection(geometry, radio.current as Parameters<typeof audioScopeProjection>[1], null)!;
    expect(projection).not.toBeNull();
    // MOR-5865 (R7): the canvas shows audio 0..4 kHz of the whole-range frame
    // (`audioScopeDisplayWindow`): each trace column reads the frame columns
    // at its own place in that window, holding the tallest.
    const display = audioScopeDisplayWindow(radio.current as Parameters<typeof audioScopeDisplayWindow>[0], null)!;
    expect(display).toEqual({ fromHz: 0, toHz: 4000 });
    const frameAt = (x: number) => projection.zero + (display.fromHz + (x / 400) * (display.toHz - display.fromHz)) * projection.perHz;
    const bins = new Set<number>();
    for (const [x] of trace!.points) {
      const sample = audioAxisTraceSample(x, 400, latest!.pixels!.length, frameAt);
      for (let column = sample.first; column <= sample.last; column += 1) bins.add(column);
    }
    // Every frame column inside the window is read, and none outside it.
    const windowColumns = latest!.pixels!.length * 4000 / 24000;
    expect(bins.size).toBeGreaterThanOrEqual(Math.floor(windowColumns));
    expect(Math.max(...bins)).toBeLessThan(Math.ceil(windowColumns));
    // MOR-5865 (R1, R2): SSB has no observed low/high cuts, so the server
    // crops nothing: the native columns span the whole 24 kHz audio range and
    // the 1 kHz test tone peaks at its own place on the 0..4 kHz axis. (The
    // adaptive level scale saturates on the synthetic tone, so its top is a
    // plateau: compare the centre of that top, within one source column.)
    const top = Math.min(...trace!.points.map(([, y]) => y));
    const plateau = trace!.points.filter(([, y]) => y <= top + 1e-6).map(([x]) => x);
    const peakX = plateau.reduce((sum, x) => sum + x, 0) / plateau.length;
    const toneX = 400 * (replay.case.toneHz - display.fromHz) / (display.toHz - display.fromHz);
    expect(Math.abs(toneX - peakX)).toBeLessThanOrEqual(Math.ceil(400 * 30 / (display.toHz - display.fromHz)) + 1);
  });
});
