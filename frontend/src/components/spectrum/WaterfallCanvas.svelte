<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import {
    WaterfallRenderer, WaterfallRenderError,
    defaultWaterfallOptions,
    type WaterfallFrameIdentity,
    type WaterfallOptions,
  } from '../../lib/renderers/waterfall-renderer';
  import { t } from '$lib/i18n';
  import type { View } from '$lib/runtime/scope-view';
  import { gesture } from '../../lib/gestures/use-gesture';
  import { vibrate } from '../../lib/utils/haptics';
  import { CanvasSurface } from '../../lib/canvas/canvas-surface.svelte';
  import { ScopeRenderScheduler } from '../../lib/canvas/scope-render-scheduler';
  import { getStageScale } from '../../primitives/stage/stage-scale';
  import type { ScopeRenderTrace, TraceToken } from '../../lib/runtime/scope-render-trace';
  import type { PanoramaLayer } from '../../lib/canvas/panorama-snapshot';

  interface Props {
    options?: WaterfallOptions;
    onFreqClick?: (hz: number) => void;
    trace?: ScopeRenderTrace | null;
    waiting?: boolean;
    onRegisterPush?: (fn: (data: Uint8Array, options?: WaterfallOptions, token?: TraceToken | null, identity?: WaterfallFrameIdentity) => void) => void;
    onRegisterClear?: (clear: (options?: { repaint?: boolean }) => void) => void;
    /** Receives the panorama-snapshot reader of this pane (MOR-5011). */
    onRegisterSnapshot?: (fn: () => PanoramaLayer | null) => void;
  }

  let { options = defaultWaterfallOptions, onFreqClick, onRegisterPush, onRegisterClear, onRegisterSnapshot,
    trace = null, waiting = false }: Props = $props();

  let canvas: HTMLCanvasElement;
  let renderer: WaterfallRenderer | null = null;
  let failure = $state<WaterfallRenderError | null>(null);
  let restorationView: View | null = null;
  function failed(error: unknown): void {
    if (!(error instanceof WaterfallRenderError)) throw error;
    failure = error; renderer?.destroy(); renderer = null;
  }
  // `renderer` is a plain variable, so the options effect below would not
  // re-run after mount without reading this flag.
  let rendererReady = $state(false);

  // MOR-4271: one surface + one scheduler. Frames pushed while the surface
  // is inactive (hidden, off-screen, unsized) are CACHED, never dropped —
  // the visibility wake repaints the latest cached frame. The renderer owns
  // the canvas dimensions through the surface's `applyBacking` override.
  const surface = new CanvasSurface({
    stageScale: getStageScale(),
    applyBacking: (_target, backing) => {
      if (!renderer) {
        // MOR-4342: a size-limit failure destroyed the renderer; a later
        // resize that fits the GPU limits must bring it back instead of
        // waiting for a context restore that never comes. Before mount
        // (failure unset) the mount path still owns initialization.
        if (failure !== null) initializeRenderer();
        return;
      }
      try { renderer.resize(backing.width, backing.height); } catch (error) { failed(error); }
    },
  });
  const scheduler = new ScopeRenderScheduler(paint, { active: () => surface.visible && surface.sized && renderer !== null });

  const frame = { pixels: null as Uint8Array | null, options: undefined as WaterfallOptions | undefined,
    token: null as TraceToken | null, identity: null as WaterfallFrameIdentity | null };
  const paintOptions = { ...defaultWaterfallOptions };
  let pending = false;

  function paint(): void {
    if (!renderer) return;
    if (waiting) pending = false;
    const measuring = trace?.status === 'recording';
    if (measuring) trace?.recordGeometry('waterfall', surface.cssW, surface.cssH, canvas.width, canvas.height, window.devicePixelRatio || 1);
    const optionsStart = measuring ? performance.now() : 0;
    try {
      if (pending && frame.options) {
        Object.assign(paintOptions, options);
        paintOptions.sampleSpanHz = frame.options.sampleSpanHz || frame.options.spanHz;
        paintOptions.sampleWindow = frame.options.sampleWindow;
        paintOptions.sampleOffset = frame.options.sampleOffset;
        paintOptions.sampleAmplitudeMax = frame.options.sampleAmplitudeMax;
        paintOptions.coverage = frame.options.coverage;
        paintOptions.panoramaShiftHz = options.centerHz - (frame.options.centerHz - frame.options.panoramaShiftHz);
        renderer.updateOptions(paintOptions);
      } else renderer.updateOptions(options);
      if (measuring) trace?.record('waterfall_options', frame.token, performance.now() - optionsStart);
      const pushStart = measuring ? performance.now() : 0;
      if (pending && frame.pixels) renderer.pushRow(frame.pixels, frame.identity ?? undefined);
      else renderer.draw();
      pending = false;
      if (measuring) trace?.record('waterfall_push', frame.token, performance.now() - pushStart);
    } catch (error) { failed(error); }
  }

  $effect(() => { if (waiting) pending = false; });

  function clearHistory(options?: { repaint?: boolean }): void {
    frame.pixels = null;
    frame.options = undefined;
    frame.token = null;
    frame.identity = null;
    pending = false;
    try { renderer?.clear(options); } catch (error) { failed(error); }
  }

  function directPush(pixels: Uint8Array, frameOptions?: WaterfallOptions, token?: TraceToken | null, identity?: WaterfallFrameIdentity): void {
    if (!rendererReady) return;
    if (trace?.status === 'recording' && scheduler.pending && pending) trace.record('coalesced', frame.token, 0, true);
    frame.pixels = pixels; frame.options = frameOptions ?? options; frame.token = token ?? null;
    frame.identity = identity ?? null;
    pending = true;
    scheduler.wake('frame');
  }

  $effect(() => {
    if (rendererReady && renderer && options) {
      if (renderer.updateOptions(options)) scheduler.wake('view');
    }
  });

  $effect(() => untrack(() => surface.attach(canvas)));
  const stopSizeListener = surface.onSizeChanged(() => scheduler.wake('size'));
  $effect(() => {
    if (surface.visible) untrack(() => {
      scheduler.wake('visibility');
    });
  });

  // Tap-to-tune only — drag-to-pan handled by SpectrumPanel (parent).
  const waterfallGestures = {
    onTap(x: number, _y: number): void {
      if (!renderer || !onFreqClick) return;
      // Map the tap in CSS pixels, then into the backing store by the pixel
      // ratio only. The stage scale enlarges the store and the painted rect by
      // the same factor, so it cancels; folding the store width in here would
      // move the tuned frequency (MOR-1161).
      const rect = canvas.getBoundingClientRect();
      const dpr = window.devicePixelRatio || 1;
      const freq = renderer.pixelToFreq((x - rect.left) * dpr);
      if (freq > 0) {
        vibrate('tap');
        onFreqClick(freq);
      }
    },
  };

  $effect(() => {
    if (onFreqClick === undefined || waiting) return;
    return gesture(canvas, waterfallGestures).destroy;
  });

  // A snapshot error goes to the capture, which reports it; it never ends the
  // live pane through failed().
  function snapshot(): PanoramaLayer | null {
    if (!renderer || !surface.visible || !surface.sized) return null;
    const frame = renderer.snapshot();
    return frame ? { width: frame.width, height: frame.height, images: [frame] } : null;
  }

  function contextLost(event: Event): void {
    event.preventDefault(); restorationView = renderer?.paintedView ?? null;
    failed(new WaterfallRenderError());
  }
  function initializeRenderer(): void {
    renderer?.destroy(); renderer = null;
    try {
      const initial = { ...options };
      if (!(initial.spanHz > 0)) {
        const saved = restorationView;
        if (saved) { initial.centerHz = (saved.startHz + saved.endHz) / 2; initial.spanHz = saved.endHz - saved.startHz; }
        else if (frame.options && frame.options.spanHz > 0) {
          initial.centerHz = frame.options.centerHz; initial.spanHz = frame.options.spanHz;
        }
      }
      // MOR-4342: the failed oversized resize left the canvas beyond the GPU
      // limits (a real resize writes the canvas before checking them), and
      // the constructor sizes itself from the CURRENT canvas -- so the
      // recovered backing must reach the canvas before construction, or
      // construction throws again and the waterfall stays failed instead of
      // recovering.
      const facts = surface.facts;
      if (facts.backingW > 0 && facts.backingH > 0) {
        canvas.width = facts.backingW;
        canvas.height = facts.backingH;
      }
      renderer = new WaterfallRenderer(canvas, initial);
      if (facts.backingW > 0 && facts.backingH > 0) renderer.resize(facts.backingW, facts.backingH);
      failure = null; restorationView = null;
      pending = frame.pixels !== null;
      scheduler.wake('size');
    } catch (error) { failed(error); }
  }

  onMount(() => {
    canvas.addEventListener('webglcontextlost', contextLost);
    canvas.addEventListener('webglcontextrestored', initializeRenderer);
    initializeRenderer();
    rendererReady = true;
    onRegisterPush?.(directPush);
    onRegisterClear?.(clearHistory);
    onRegisterSnapshot?.(snapshot);
    return () => {
      canvas.removeEventListener('webglcontextlost', contextLost);
      canvas.removeEventListener('webglcontextrestored', initializeRenderer);
      stopSizeListener();
      scheduler.dispose();
      renderer?.destroy();
      renderer = null;
      rendererReady = false;
    };
  });
</script>

<canvas bind:this={canvas} data-error={failure?.code}></canvas>
{#if failure}<div class="waterfall-error" role="alert" data-error={failure.code}>{t('core.scope.webglRequired')}</div>{/if}

<style>
  .waterfall-error { position: absolute; inset: 0; display: grid; place-items: center; color: var(--text-secondary); background: #001020; padding: 8px; }

  canvas {
    display: block;
    width: 100%;
    height: 100%;
    cursor: crosshair;
    touch-action: none;
    background: #001020;
  }
</style>
