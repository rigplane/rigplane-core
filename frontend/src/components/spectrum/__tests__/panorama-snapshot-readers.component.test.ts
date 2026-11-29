/**
 * MOR-5011: each panorama pane hands its parent a snapshot reader. The
 * waterfall reader goes through the renderer's own snapshot (the WebGL
 * readback), the flat spectrum reader hands over its 2D canvas, and both
 * read nothing while their surface is hidden or after unmount.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { webglFixture } from '$lib/renderers/__tests__/webgl-fixture';
import { WaterfallRenderer } from '../../../lib/renderers/waterfall-renderer';
import type { PanoramaLayer, PixelFrame } from '../../../lib/canvas/panorama-snapshot';
import WaterfallCanvas from '../WaterfallCanvas.svelte';
import SpectrumCanvas from '../SpectrumCanvas.svelte';

let target: HTMLDivElement;
let component: ReturnType<typeof mount> | undefined;
let resize: ResizeObserverCallback[];
let intersect: IntersectionObserverCallback[];
let observed: Element[];

const noop2d = () => new Proxy({}, {
  get: (_target, key) => key === 'canvas' ? undefined : () => undefined,
}) as unknown as CanvasRenderingContext2D;

beforeEach(() => {
  target = document.createElement('div');
  document.body.appendChild(target);
  resize = []; intersect = []; observed = [];
  vi.stubGlobal('requestAnimationFrame', () => 1);
  vi.stubGlobal('cancelAnimationFrame', () => {});
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: ResizeObserverCallback) { resize.push(callback); }
    observe(element: Element) { observed.push(element); }
    unobserve() {}
    disconnect() {}
  });
  vi.stubGlobal('IntersectionObserver', class {
    constructor(callback: IntersectionObserverCallback) { intersect.push(callback); }
    observe() {}
    unobserve() {}
    disconnect() {}
  });
  HTMLElement.prototype.setPointerCapture = vi.fn();
  HTMLElement.prototype.releasePointerCapture = vi.fn();
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockImplementation(function (this: HTMLCanvasElement, kind: string) {
    return kind === 'webgl2' ? webglFixture(this.width, this.height).gl : noop2d();
  } as typeof HTMLCanvasElement.prototype.getContext);
});

afterEach(() => {
  if (component) unmount(component);
  component = undefined;
  target.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function show(visible: boolean): void {
  for (const callback of resize) {
    callback([{ target: observed[0], contentRect: { width: 300, height: 150 } } as ResizeObserverEntry], {} as ResizeObserver);
  }
  for (const callback of intersect) {
    callback([{ target: observed[0], isIntersecting: visible } as IntersectionObserverEntry], {} as IntersectionObserver);
  }
  flushSync();
}

describe('panorama snapshot readers', () => {
  it('reads the waterfall through the renderer snapshot', () => {
    const pixels: PixelFrame = { width: 300, height: 150, data: new Uint8ClampedArray(300 * 150 * 4) };
    const snapshot = vi.spyOn(WaterfallRenderer.prototype, 'snapshot').mockReturnValue(pixels);
    let read: (() => PanoramaLayer | null) | undefined;
    component = mount(WaterfallCanvas, { target, props: { onRegisterSnapshot: (fn: () => PanoramaLayer | null) => { read = fn; } } });
    flushSync();
    expect(read).toBeTypeOf('function');
    show(false);
    expect(read!()).toBeNull();
    expect(snapshot).not.toHaveBeenCalled();
    show(true);
    expect(read!()).toEqual({ width: 300, height: 150, images: [pixels] });
    expect(snapshot).toHaveBeenCalledTimes(1);
    unmount(component); component = undefined;
    expect(read!()).toBeNull();
  });

  it('hands over the painted spectrum canvas as it is', () => {
    let read: (() => PanoramaLayer | null) | undefined;
    component = mount(SpectrumCanvas, { target, props: { data: null, onRegisterSnapshot: (fn: () => PanoramaLayer | null) => { read = fn; } } });
    flushSync();
    show(false);
    expect(read!()).toBeNull();
    show(true);
    const canvas = target.querySelector('canvas')!;
    expect(canvas.width).toBeGreaterThan(0);
    expect(read!()).toEqual({ width: canvas.width, height: canvas.height, images: [canvas] });
    unmount(component); component = undefined;
    expect(read!()).toBeNull();
  });
});
