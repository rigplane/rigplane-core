<script lang="ts">
  import { audioScopeDisplayWindow, audioScopeFactsRevision, audioScopePassband, audioScopePassbandView, audioScopeProjection, audioScopeToneMarkers, audioScopeWindow } from '$lib/runtime/adapters/scope-adapter';
  import { scopeSubscriptionSurface } from '$lib/runtime/scope-view';
  import { presentationResources, runtime } from '$lib/runtime/frontend-runtime';
  import { deriveAudioSpectrumProps } from '$lib/runtime/adapters/panel-adapters';
  import type { CanvasSurfaceFacts } from '$lib/canvas/canvas-surface.svelte';
  import { t } from '$lib/i18n';
  import AudioSpectrumCanvas from './AudioSpectrumCanvas.svelte';

  // ── Radio state extraction (via runtime adapter) ──

  let p = $derived(deriveAudioSpectrumProps());

  // ── Scope WS connection ──

  let fftGeometry = $state.raw<import('$lib/runtime/scope-frame').ScopeGeometry | null>(null);
  // MOR-5865: the projection of the frame in hand, taken when its bins
  // arrived (below), never from the latest control state: a retune moves the
  // server's follow view, and until the next frame lands the retained bins
  // keep the labels they were received with.
  let fftProjection = $state.raw<import('$lib/runtime/scope-frame').ScopeAudioProjection | null>(null);
  let fftBandwidth = $state(48000);
  let fftPush: ((data: Uint8Array | null) => void) | null = null;
  // MOR-4604: subscribe to the RF window the panel actually draws (the audio
  // passband plus a small margin) so the hub's no-upsample grant delivers
  // native FFT bins; while the passband facts are unobserved the helper keeps
  // the full-band follow view.
  let audioView = $derived(audioScopePassbandView(runtime.state, runtime.caps));
  // MOR-5865: the passband the receiver passes, as audio frequencies — the
  // outline of the spectrum the frame carries (CW pitch ± BW/2, SSB 0..BW).
  let fftPassband = $derived(audioScopePassband(runtime.state, runtime.caps));
  let edgesUnknown = $derived(audioScopeWindow(runtime.state, runtime.caps)?.outline === null);
  // MOR-5865: the CW pitch, or RTTY mark/space, marked on the axis.
  let fftTones = $derived(audioScopeToneMarkers(runtime.state, runtime.caps));
  // MOR-5865 (R7): the audio the canvas shows — 0..4 kHz by default on one
  // side of the dial — read out of the whole-range frame; the data is not cropped.
  let fftDisplay = $derived(audioScopeDisplayWindow(runtime.state, runtime.caps));
  // MOR-4271: the canvas surface (IntersectionObserver ∧ !document.hidden)
  // is the one visibility mechanism; the panel gates its demand lease and
  // its streaming attribute on the facts the canvas reports.
  let surfaceFacts = $state<CanvasSurfaceFacts | null>(null);
  let visible = $derived(surfaceFacts?.visible === true);

  // Scope frames and resource demand have separate lifetimes (ADR INV-2, INV-5).
  $effect(() => {
    runtime.scope.registerPresentationDriver(presentationResources);
    if (!visible) return;
    const lease = presentationResources.acquire('audio-fft', 'AudioSpectrumPanel');
    // MOR-4270: one stream sink — pixels go straight to the canvas push;
    // the rarely-changing bandwidth is a geometry fact (F15 double
    // scheduling is gone: no per-frame `$state` pixels).
    const stream = runtime.scope.stream('audio_fft');
    let hasPixels = false;
    const clearPixels = () => { if (hasPixels) fftPush?.(null); hasPixels = false; };
    const stopGeometry = stream.geometry.subscribe((geometry) => {
      fftGeometry = geometry;
      if (geometry === null) { clearPixels(); fftProjection = null; }
      if (geometry && geometry.view.endHz > geometry.view.startHz) {
        fftBandwidth = geometry.view.endHz - geometry.view.startHz;
      }
    });
    const unsubscribe = stream.subscribe((frame) => {
      if (!visible) return;
      hasPixels = frame.pixels !== null; fftPush?.(frame.pixels);
      // The stream publishes a frame's geometry before its pixels, so the
      // geometry in hand is this frame's own view.
      fftProjection = audioScopeProjection(fftGeometry, runtime.state, runtime.caps, frame);
    });
    let released = false;
    return () => {
      if (released) return;
      released = true;
      clearPixels();
      unsubscribe();
      stopGeometry();
      presentationResources.release(lease);
    };
  });
</script>

<div class="audio-spectrum-panel" data-streaming={visible} use:scopeSubscriptionSurface={{
  stream: runtime.scope.stream('audio_fft'), receiver: null, facts: surfaceFacts,
  view: audioView, revision: audioScopeFactsRevision(runtime.state, runtime.caps),
}}>
  {#if edgesUnknown}
    <span class="edges-not-reported">{t('core.scope.filterEdgesNotReported')}</span>
  {/if}
  <AudioSpectrumCanvas
    projection={fftProjection}
    data={null}
    onRegisterPush={(fn) => { fftPush = fn; }}
    onSurfaceChange={(facts) => { surfaceFacts = facts; }}
    bandwidth={fftBandwidth}
    filterWidth={p.filterWidth}
    filterWidthMax={p.filterWidthMax}
    ifShift={p.ifShift}
    pbtInner={p.pbtInner}
    pbtOuter={p.pbtOuter}
    pbtRange={p.pbtRange}
    pbtStepHz={p.pbtStepHz}
    manualNotch={p.manualNotch}
    notchFreq={p.notchFreq}
    notchFreqDomain={p.notchFreqDomain}
    contour={p.contour}
    contourFreq={p.contourFreq}
    passband={fftPassband}
    tones={fftTones}
    display={fftDisplay}
  />
</div>

<style>
  .audio-spectrum-panel {
    position: relative;
    width: 100%;
    aspect-ratio: 2 / 1;
    height: auto;
    min-height: 80px;
    max-height: 180px;
    background: var(--panel, #121922);
    border: 1px solid var(--panel-border, #1e293b);
    border-radius: var(--radius, 8px);
    overflow: hidden;
  }
  .edges-not-reported {
    position: absolute;
    right: 6px;
    top: 4px;
    z-index: 1;
    font: 11px system-ui, sans-serif;
    color: var(--text-muted, #94a3b8);
    pointer-events: none;
  }
</style>
