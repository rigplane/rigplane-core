<script lang="ts">
  import { untrack } from 'svelte';
  import { CanvasSurface } from '$lib/canvas/canvas-surface.svelte';
  import { getStageScale } from '../../primitives/stage/stage-scale';
  import { audioScopeFactsRevision, audioScopePassbandView, audioScopeProjection } from '$lib/runtime/adapters/scope-adapter';
  import { runtime } from '$lib/runtime/frontend-runtime';
  import { scopeSubscriptionSurface } from '$lib/runtime/scope-view';
  import type { ScopeStream } from '$lib/runtime/scope-stream';
  import type { ScopeAudioProjection, ScopeFrame, ScopeGeometry } from '$lib/runtime/scope-frame';
  export type LcdAfFftInputState = 'live' | 'missing' | 'stale' | 'unknown' | 'unsupported';

  interface Props {
    /** Typed payload straight from the shared scope stream (MOR-4270). */
    scopeStream?: ScopeStream | null;
    receiver?: 'MAIN' | 'SUB' | null;
    inputState: LcdAfFftInputState;
    receiverActivity: 'active' | 'inactive' | 'unknown';
  }

  let { scopeStream = null, receiver = null, inputState, receiverActivity }: Props = $props();
  let geometry = $state.raw<ScopeGeometry | null>(null);
  let svg = $state<SVGSVGElement>();
  const surface = new CanvasSurface({ stageScale: getStageScale() });
  $effect(() => {
    const element = svg;
    if (element) return untrack(() => surface.attach(element));
  });
  let trace = $state<SVGPathElement>();
  let pixels: Uint8Array | null = null;
  // MOR-5865: the projection belongs to the frame in hand. It is bound once
  // per frame — as the frame arrives, or as a frame the stream already holds
  // is adopted — and never recomputed from a later control-state change: a
  // retune moves the server's follow view, and the retained bins keep the
  // labels they were received with until the next frame lands with its own.
  let projection: ScopeAudioProjection | null = null;
  let boundFrame: ScopeFrame | null = null;

  function adopt(frame: ScopeFrame | null): void {
    if (frame === boundFrame) return;
    boundFrame = frame;
    pixels = frame?.pixels ?? null;
    // The stream publishes a frame's geometry before its pixels, so the
    // geometry in hand is this frame's own view.
    projection = frame !== null && frame.pixels !== null
      ? audioScopeProjection(geometry, runtime.state, runtime.caps, frame) : null;
  }

  const EMPTY_BINS = new Uint8Array(64);
  function paint() {
    if (!svg || !trace) return;
    const viewSpan = geometry ? geometry.view.endHz - geometry.view.startHz : 0;
    const coverageEnd = projection && geometry && viewSpan > 0
      ? Math.max((geometry.coverage.startHz - geometry.view.startHz) / viewSpan - projection.zero,
        (geometry.coverage.endHz - geometry.view.startHz) / viewSpan - projection.zero)
      : 0;
    const coverageStart = projection && geometry && viewSpan > 0
      ? Math.min((geometry.coverage.startHz - geometry.view.startHz) / viewSpan - projection.zero,
        (geometry.coverage.endHz - geometry.view.startHz) / viewSpan - projection.zero)
      : 0;
    const span = projection ? Math.min(projection.spanHz,
      Math.max(coverageStart / projection.perHz, coverageEnd / projection.perHz)) : 0;
    const live = projection !== null && span > 0 && inputState === 'live' && receiverActivity === 'active'
      && geometry?.source === 'audio_fft' && geometry.freshness === 'fresh'
      && !geometry.outOfRange && geometry.hasPixels
      && (geometry.receiver === null || geometry.receiver === (receiver === 'MAIN' ? 0 : receiver === 'SUB' ? 1 : -1))
      && pixels !== null && pixels.length > 1;
    const bins = live ? pixels! : EMPTY_BINS;
    svg.dataset.fftMode = live ? 'live' : 'safe-empty';
    svg.classList.toggle('ghosted', !live);
    trace.setAttribute('d', Array.from(bins, (_, index) => {
      const fraction = index / (bins.length - 1);
      const sampleIndex = live
        ? Math.round((projection!.zero + projection!.perHz * span * fraction) * (bins.length - 1))
        : index;
      const sample = bins[sampleIndex] ?? 0;
      const x = fraction * 500;
      const y = 92 - sample / 255 * 82;
      return `${index === 0 ? 'M' : 'L'}${x.toFixed(2)},${y.toFixed(2)}`;
    }).join(' '));
  }
  $effect(() => {
    const stream = scopeStream;
    geometry = null;
    boundFrame = null;
    projection = null;
    adopt(null);
    if (!stream) { paint(); return; }
    const stopGeometry = stream.geometry.subscribe(value => { geometry = value; });
    const stopFrames = stream.subscribe((frame, slot) => {
      if (slot !== stream.selectedSlot) return;
      adopt(frame);
      paint();
    });
    return () => { stopFrames(); stopGeometry(); };
  });
  $effect(() => {
    void geometry; void receiver; void inputState; void receiverActivity;
    // A frame the stream already holds is adopted here with its projection;
    // the same frame adopted again keeps the projection it was bound with.
    const slot = scopeStream?.selectedSlot;
    adopt(slot ? scopeStream?.latest(slot) ?? null : null);
    paint();
  });
</script>

{#if inputState !== 'unsupported'}
  <svg
    use:scopeSubscriptionSurface={{ stream: scopeStream, receiver: null, view: audioScopePassbandView(runtime.state, runtime.caps),
      revision: audioScopeFactsRevision(runtime.state, runtime.caps), facts: surface.facts }}
    bind:this={svg}
    data-testid="lcd-af-fft"
    data-fft-mode="safe-empty"
    viewBox="0 0 500 100"
    preserveAspectRatio="none"
    aria-hidden="true"
  >
    {#each [25, 50, 75] as y}<line class="grid" x1="0" x2="500" y1={y} y2={y} />{/each}
    {#each [50, 100, 150, 200, 250, 300, 350, 400, 450] as x}
      <line class="grid" x1={x} x2={x} y1="0" y2="100" />
    {/each}
    <path bind:this={trace} class="fft-trace" fill="none" />
  </svg>
{/if}

<style>
  svg { width: 100%; height: 100%; min-height: 0; overflow: visible; }
  .grid { stroke: var(--ink-ghost); stroke-width: 0.5; }
  .fft-trace { stroke: var(--ink-strong); stroke-width: 1; vector-effect: non-scaling-stroke; }
  svg:global(.ghosted) .fft-trace { stroke: var(--ink-ghost); }
</style>
