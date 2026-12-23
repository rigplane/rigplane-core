import { ScopeStream } from '$lib/runtime/scope-stream';
import { getPassbandEdgesHz } from '$lib/radio/passband';
import { scopeWire } from '$lib/runtime/__tests__/scope-wire-fixture';
import { readFileSync } from 'node:fs';
import { afterEach, describe, expect, it, beforeEach, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { lcdStreamFixture } from './scope-stream-fixture';
import { spectrumDisplayAmplitude } from '../../../lib/renderers/spectrum-renderer';
import type { LcdSpectrumFrame } from './scope-stream-fixture';
import LcdRfPanadapter, {
  type LcdRfPanadapterPassband,
} from '../LcdRfPanadapter.svelte';

let component: ReturnType<typeof mount> | null = null;
let renderedStream: ReturnType<typeof lcdStreamFixture> = null;
const usbPassband = {
  mode: 'USB', widthHz: 2_400, shiftHz: 0, shift: { kind: 'none' },
} as const satisfies LcdRfPanadapterPassband;

afterEach(() => {
  if (component) unmount(component);
  component = null;
  document.body.innerHTML = '';
});

function hardwareFrame(overrides: Partial<LcdSpectrumFrame> = {}): LcdSpectrumFrame {
  return {
    source: 'hardware',
    receiver: 'MAIN',
    freshness: 'fresh',
    startHz: 14_200_000,
    endHz: 14_300_000,
    pixels: Uint8Array.from([0.15, 0.7, 0.35], value => Math.round(value * 255)),
    ...overrides,
  };
}

function render(
  frame?: unknown,
  receiver: 'MAIN' | 'SUB' | null = 'MAIN',
  carrierHz?: number,
  passband?: LcdRfPanadapterPassband,
): HTMLElement {
  const target = document.createElement('div');
  document.body.appendChild(target);
  renderedStream = lcdStreamFixture(frame);
  component = mount(LcdRfPanadapter, {
    target, props: { receiver, scopeStream: renderedStream, carrierHz, passband },
  });
  flushSync();
  return target;
}

function numberAttribute(target: Element, selector: string, attribute: string): number {
  const value = target.querySelector(selector)?.getAttribute(attribute);
  if (value === null || value === undefined) throw new Error(`${selector} lacks ${attribute}`);
  return Number(value);
}

describe('LcdRfPanadapter', () => {
  it('renders frame-only ghost geometry when no hardware frame is supplied', () => {
    const target = render();
    const scope = target.querySelector('[data-testid="lcd-rf-panadapter"]');

    expect(scope?.getAttribute('data-rf-mode')).toBe('ghost');
    expect(scope?.getAttribute('data-frame-reason')).toBe('missing');
    expect(target.querySelectorAll(
      '[data-rf-bin],.rf-axis,.rf-grid,.rf-carrier,.rf-passband',
    )).toHaveLength(0);
    expect(target.querySelector('.rf-frame')).not.toBeNull();
  });

  it.each([
    ['stale', hardwareFrame({ freshness: 'stale' })],
    ['source-mismatch', hardwareFrame({ source: 'audio-fft' })],
    ['receiver-mismatch', hardwareFrame({ receiver: 'SUB' })],
    ['invalid', hardwareFrame({ endHz: 14_200_000 })],
    ['invalid', hardwareFrame({ pixels: new Uint8Array(1) })],
    ['invalid', hardwareFrame({ pixels: null })],
    ['invalid', { state: 'unsupported' }],
  ] as const)('fails closed for a %s frame', (reason, frame) => {
    const target = render(frame, 'MAIN', 14_250_000, usbPassband);
    const scope = target.querySelector('[data-testid="lcd-rf-panadapter"]');

    expect(scope?.getAttribute('data-rf-mode')).toBe('ghost');
    expect(scope?.getAttribute('data-frame-reason')).toBe(reason === 'invalid' && !(frame && 'pixels' in frame && frame.pixels instanceof Uint8Array && frame.pixels.length === 1) ? 'missing' : reason);
    expect(target.querySelectorAll(
      '[data-rf-bin],.rf-axis,.rf-grid,.rf-carrier,.rf-passband',
    )).toHaveLength(0);
  });

  it('fails closed when receiver identity is unavailable', () => {
    const target = render(hardwareFrame(), null, 14_250_000);

    expect(target.querySelector('[data-testid="lcd-rf-panadapter"]')
      ?.getAttribute('data-frame-reason')).toBe('receiver-unknown');
    expect(target.querySelectorAll('[data-rf-bin],.rf-axis,.rf-carrier')).toHaveLength(0);
  });

  it('takes RF pixels and the absolute frequency axis only from the live frame', () => {
    const pixels = Uint8Array.from([38, 179, 89, 230]);
    const target = render(hardwareFrame({
      startHz: 7_000_000,
      endHz: 7_200_000,
      pixels,
    }));
    const scope = target.querySelector('[data-testid="lcd-rf-panadapter"]');

    expect(scope?.getAttribute('data-rf-mode')).toBe('live');
    expect(scope?.getAttribute('data-start-hz')).toBe('7000000');
    expect(scope?.getAttribute('data-end-hz')).toBe('7200000');
    expect([...target.querySelectorAll('[data-axis-frequency]')]
      .map((node) => Number(node.getAttribute('data-axis-frequency'))))
      .toEqual([7_000_000, 7_050_000, 7_100_000, 7_150_000, 7_200_000]);
    expect([...target.querySelectorAll('[data-rf-bin]')]
      .map((node) => Number(node.getAttribute('data-rf-sample')))).toEqual([...pixels]);
  });

  it.each([
    ['fixed/off-centre', hardwareFrame(), 14_240_000, 240],
    ['scrolling/centred', hardwareFrame({ startHz: 14_245_000, endHz: 14_255_000 }), 14_250_000, 300],
  ] as const)('places a real carrier for a %s frame', (_label, frame, frequencyHz, expectedX) => {
    const target = render(frame, 'MAIN', frequencyHz);

    expect(numberAttribute(target, '.rf-carrier', 'x1')).toBeCloseTo(expectedX, 6);
    expect(numberAttribute(target, '.rf-carrier', 'data-carrier-hz')).toBe(frequencyHz);
  });

  it('does not clamp an out-of-frame carrier into a false edge marker', () => {
    const target = render(hardwareFrame(), 'MAIN', 14_350_000, usbPassband);

    expect(target.querySelector('.rf-carrier')).toBeNull();
    expect(target.querySelector('.rf-passband')).toBeNull();
  });

  it.each([
    usbPassband,
    { mode: 'LSB', widthHz: 2_400, shiftHz: 1_000, shift: { kind: 'if-shift', hz: 1_000 } },
    { mode: 'LSB', widthHz: 2_400, shiftHz: 200, shift: { kind: 'twin-pbt', innerHz: -200, outerHz: 600 } },
    { mode: 'CW', widthHz: 500, shiftHz: 50, shift: { kind: 'if-shift', hz: 50 } },
    { mode: 'AM', widthHz: 6_000, shiftHz: 0, shift: { kind: 'none' } },
    { mode: 'FM', widthHz: 2_400, shiftHz: 0, shift: { kind: 'none' } },
  ] satisfies LcdRfPanadapterPassband[])('projects $mode ($shift.kind) from the shared RF edges', (passband) => {
    const target = render(hardwareFrame(), 'MAIN', 14_250_000, passband);
    const { mode, widthHz, shift } = passband;
    const edges = getPassbandEdgesHz(mode, widthHz, shift)!;
    const hzToPx = 600 / 100_000;

    expect(numberAttribute(target, '.rf-passband', 'x')).toBeCloseTo(300 + edges.lowHz * hzToPx, 6);
    expect(numberAttribute(target, '.rf-passband', 'width')).toBeCloseTo((edges.highHz - edges.lowHz) * hzToPx, 6);
  });

  it.each([
    undefined,
    { ...usbPassband, mode: '' },
    { ...usbPassband, widthHz: Number.NaN },
    { ...usbPassband, shiftHz: Number.NaN, shift: { kind: 'if-shift', hz: Number.NaN } },
    { ...usbPassband, shift: { kind: 'twin-pbt', innerHz: -1_200, outerHz: 1_200 } },
  ] satisfies (LcdRfPanadapterPassband | undefined)[])('shows no passband without a usable window', (passband) => {
    const target = render(hardwareFrame(), 'MAIN', 14_250_000, passband);

    expect(target.querySelector('.rf-carrier')).not.toBeNull();
    expect(target.querySelector('.rf-passband')).toBeNull();
  });

  it('is passive and keeps resource ownership outside the renderer', () => {
    const target = render(hardwareFrame(), 'MAIN', 14_250_000);
    const source = readFileSync('src/skins/segmentline/LcdRfPanadapter.svelte', 'utf8');

    expect(target.querySelectorAll(
      'button,input,select,a[href],[tabindex],[role="button"],[role="switch"]',
    )).toHaveLength(0);
    expect(target.innerHTML).not.toMatch(/onclick|onpointer|onwheel/i);
    expect(source.replace(/^\s*import type .*;$/gm, '').replace(/^\s*import \{ scopeSubscriptionSurface \} from '\$lib\/runtime\/scope-view';$/gm, '')).not.toMatch(/(?:lib\/runtime|stores?\/|controller|transport|socket|demand)/i);
  });
});

describe('LcdRfPanadapter hardware amplitude parity', () => {
  it('keeps raw pixels immutable while applying the shared display transfer', () => {
    const pixels = new Uint8Array([0, 40, 80, 255]);
    const target = render(hardwareFrame({ pixels }));
    const rendered = [...target.querySelectorAll('[data-rf-bin]')];

    expect([...pixels]).toEqual([0, 40, 80, 255]);
    expect(renderedStream?.latest('scope:0')?.pixels).toEqual(new Uint8Array([0, 40, 80, 255]));
    expect(rendered.map((node) => Number(node.getAttribute('data-rf-sample')))).toEqual([...pixels]);
    expect(rendered.map((node) => Number(node.getAttribute('height')))).toEqual([
      0,
      spectrumDisplayAmplitude(40, 0) * 94,
      94,
      94,
    ]);
  });

  it('continues to reject audio FFT frames instead of applying RF transfer to them', () => {
    const target = render(hardwareFrame({ source: 'audio-fft' }));

    expect(target.querySelector('[data-testid="lcd-rf-panadapter"]')
      ?.getAttribute('data-frame-reason')).toBe('source-mismatch');
    expect(target.querySelectorAll('[data-rf-bin]')).toHaveLength(0);
  });
});


beforeEach(() => { vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} }); });
afterEach(() => { vi.unstubAllGlobals(); });

it('subscribes to receiver-neutral IQ initially and after replacing a radio source', async () => {
  vi.stubGlobal('ResizeObserver', class {
    constructor(private callback: ResizeObserverCallback) {}
    observe() { this.callback([{ contentRect: { width: 600 } } as ResizeObserverEntry], this as unknown as ResizeObserver); }
    disconnect() {}
  });
  for (const initial of ['iq_fft', 'radio'] as const) {
    const publish = vi.fn(); let receive = (_buffer: ArrayBuffer) => {};
    const stream = new ScopeStream({ subscribe(sink) { receive = sink; return () => {}; }, close() {} },
      { source: initial, sourceId: initial, epoch: 1 }, 'borrowed', undefined, publish);
    const target = document.createElement('div'); document.body.append(target);
    component = mount(LcdRfPanadapter, { target, props: { receiver: 'MAIN', scopeStream: stream } });
    flushSync();
    expect(stream.subscription?.receiver).toBe(initial === 'radio' ? 0 : null);
    stream.setSource('iq_fft', 'iq_fft');
    receive(scopeWire({ source: 'iq_fft', sourceId: 'iq_fft', receiver: null }));
    flushSync();
    expect(stream.subscription?.receiver).toBeNull();
    expect(target.querySelector('[data-rf-mode="live"]')).not.toBeNull();
    await unmount(component); component = null; target.remove(); stream.dispose();
  }
});
