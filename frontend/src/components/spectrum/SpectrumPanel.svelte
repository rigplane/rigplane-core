<script lang="ts">
  import { controlTooltip } from '$lib/i18n/control-tooltip';
  import { resolveScopeSourceId, audioScopeFactsRevision, audioScopePassbandView, audioScopeProjection, audioScopeWindow } from '$lib/runtime/adapters/scope-adapter';
  import { heldScopeFacts } from '$lib/stores/scope-hold.svelte';
  import { onDestroy, untrack, type Snippet } from 'svelte';
  import { ScopeRenderTrace, type TraceToken, type TraceSource, type TraceStatus } from '../../lib/runtime/scope-render-trace';
  import SpectrumCanvas from './SpectrumCanvas.svelte';
  import { audioTrapezoidGeometry, type AudioTrapezoid } from '../../components-v2/panels/audio-scope/audio-spectrum-renderer';
  import { clampFilterWidth } from '$lib/radio/filter-controls';
  import WaterfallCanvas from './WaterfallCanvas.svelte';
  import DxOverlay from './DxOverlay.svelte';
  import {
    defaultSpectrumOptions,
    resolveSpectrumColorRoles,
    spectrumColorRolesToOptions,
    type SpectrumColorRoles,
    type SpectrumOptions,
  } from '../../lib/renderers/spectrum-renderer';
  import {
    defaultWaterfallOptions,
    type WaterfallFrameIdentity,
    type WaterfallOptions,
    type ColorSchemeName,
  } from '../../lib/renderers/waterfall-renderer';
  import { presentationResources, runtime } from '../../lib/runtime/frontend-runtime';
  import { type DxSpot } from '../../lib/types/protocol';
  import { getTuningStep } from '../../lib/stores/tuning.svelte';
  import { hasCapability } from '../../lib/stores/capabilities.svelte';
  import {
    getFilterHandlers,
    getFilterWidthCommandLifecycle,
    getPendingFrequencyHz,
    hasPendingScopeModeChange,
    getTuningBurstFrequencyHz,
    holdTuningGesture,
    isTuningBurstObservation,
    getVfoHandlers,
    bindSemanticSurfaceHandlers,
  } from '../../lib/runtime/adapters/panel-adapters';
  import {
    snapSpectrumFilterWidth,
    toSpectrumAuthority,
    type SpectrumAuthority,
  } from '../../lib/runtime/adapters/scope-adapter';
  import type { ScopePassbandDiagnostics } from '../../lib/runtime/adapters/scope-passband-display';
  import type { ManagedScopeRegion } from '../../lib/runtime/adapters/scope-display-projection';
  import type { ScopeFrame, ScopeGeometry } from '../../lib/runtime/scope-frame';
  import type { ScopePanoramaState } from '../../lib/runtime/scope-stream';
  import { projectScopeCoverage, type ScopeCoverageProjection } from '../../lib/runtime/scope-frame';
  import { scopeSlotKey } from '../../lib/runtime/adapters/scope-adapter';
  import {
    createScopeView, confirmedFollowLegView, panView, viewCenterHz, zoomView, scopeSubscription, scopeSubscriptionSurface,
    scopeRequestedMaxFps, scopeSpanLimits, viewSpanHz, type ScopeSpanLimits,
    type View, type ScopeGranted,
  } from '../../lib/runtime/scope-view';
  import type { ScopeSourceCap } from '../../lib/types/capabilities';
  import { ScopeRenderScheduler } from '../../lib/canvas/scope-render-scheduler';
  import { CanvasSurface } from '../../lib/canvas/canvas-surface.svelte';
  import { bindPanoramaSnapshotSource, type PanoramaLayer } from '../../lib/canvas/panorama-snapshot';
  import { getStageScale } from '../../primitives/stage/stage-scale';
  import { followScopePreset, scopeOverlayTargets, scopePresets, type ScopePreset } from '../../lib/runtime/scope-presets';
  import SpectrumZoomOverlay from './SpectrumZoomOverlay.svelte';
  import { getManagedAppTxController } from '../../lib/runtime/tx-controller/managed-app-host';
  import type { ManagedTxState } from '../../lib/runtime/tx-controller/managed-state';
  import SpectrumToolbar from './SpectrumToolbar.svelte';
  import { REF_STEP_DB, stepWaterfallRef, type MoreScreenSnippet, type ScopeRefOffset } from './spectrum-toolbar-logic';
  import { subscribeWaterfallRefStep } from './waterfall-ref-step';
  import StatusIndicator from '../../lib/Button/StatusIndicator.svelte';
  import { getBandPlanRegion, loadBandPlanConfig } from '$lib/stores/band-plan-region.svelte';
  import BandPlanOverlay from './BandPlanOverlay.svelte';
  import EiBiBrowser from './EiBiBrowser.svelte';
  import { t } from '$lib/i18n';
  import {
    canResizeFromRightEdge, canResizePassbandInMode, getFilterWidthFromLeftEdgeHz, getFilterWidthFromRightEdgeHz, getPassbandEdgesHz, type PassbandShift,
  } from '$lib/radio/passband';
  import { getPassbandGeometry } from './passband-geometry';
  import {
    advanceWheel,
    freqTickDecimals,
    idleWheel,
    isRadioOwnedWindowScope as isRadioOwnedWindowScopeFn,
    isSpanDisabledScope,
    nativeWidthFromSpanChoice,
    startsWheelSequence,
    wheelPacket,
  } from './spectrum-logic';
  import { PanoramaViewportCenter } from './panorama-motion';
  import { hasCommandModifier } from '../../components-v2/layout/keyboard-map';
  import ScopeSourceBadge, { type ScopeSourceId } from '../../components-v2/spectrum/ScopeSourceBadge.svelte';
  import ScopeSourceSelector from '../../components-v2/spectrum/ScopeSourceSelector.svelte';
  import SdrTxFrozenIndicator from '../../components-v2/spectrum/SdrTxFrozenIndicator.svelte';

  // --- Props ---
  // `hideSourceControls` is forwarded to SpectrumToolbar so layouts that surface
  // the DUAL + MAIN/SUB scope-source controls elsewhere (v2 desktop VfoHeader
  // bridge, issue #832) can suppress the duplicate in the toolbar. Layouts that
  // do not surface them (v1 desktop/mobile, v2 mobile chip view) omit the prop
  // and keep the controls reachable (#832 mobile/v1 fallback).
  //
  // `hideScopeControls` is forwarded the same way (MOR-1369, v3-rework
  // S6b-1): it hides the toolbar's fact-backed `scopeControls.*` half once a
  // layout's manifest declares a `scopeControls` zone (S6b-2). Landed INERT
  // with S6b-1 and LIVE since MOR-1370 (S6b-2) declared that zone on
  // `desktop-v2`: `RadioLayout` forwards
  // `hideScopeControls={declared.has('scopeControls')}`, which is `true`
  // there. This prop stays a pure pass-through, no logic of its own.
  //
  // `hideAutoStepToggle` is forwarded the same way (MOR-1486 ruling B,
  // owner session 19): it hides the toolbar's AUTO (mode-follow) toggle on
  // layouts that have no `applyModeDefault()` driver for the shared
  // tuning-step store. `MobileRadioLayout` passes `true`; `RadioLayout`
  // omits it (defaults `false`, toggle shown) because it owns the driver.
  //
  // MOR-2545 PR2: `scopeControls` may take a second optional argument — the
  // toolbar's screen-only More group — and `scopeStatusIndicator` is the
  // compact scope-display indicator snippet the toolbar mounts at the row's
  // right end (the standalone status line row is gone). Both are pure
  // pass-throughs to `SpectrumToolbar`, no logic of their own.
  //
  // MOR-2851: `hideToolbar` suppresses the whole unhosted `SpectrumToolbar`
  // row above the panorama. Only the portrait phone passes it (`MobileRadioLayout`)
  // — its controls move to the SCOPE chip tab; every other layout keeps the
  // toolbar. Pure pass-through, no logic of its own.
  //
  // MOR-2851: `enableAvg`, `enablePeakHold` and `showBandPlan` were local
  // `$state` and become `$bindable` props with unchanged defaults, so the
  // phone layout can own them from its SCOPE chip tab. Callers that do not
  // bind them behave exactly as before. MOR-4383 adds `enableSmooth` (the
  // waterfall temporal-smoothing toggle, default ON) to the same mechanism.
  // `colorRoles` is resolved over the defaults once, and the one resolved
  // record feeds the canvas renderer options, the CSS custom properties the
  // DOM overlay below reads, and the `data-scope-color-roles` JSON on the
  // panel root — one resolution for all three, pinned by `resolves the roles
  // once per mount for both the root attribute and the renderer options`.
  let { hideSourceControls = false, hideScopeControls = false, hideAutoStepToggle = false, hideToolbar = false,
    enableAvg = $bindable(true), enablePeakHold = $bindable(true), enableSmooth = $bindable(true), autoFloor = $bindable(true), showBandPlan = $bindable(true), scopeControls,
    scopeControlsHasAutoFloor = false,
    scopeStatusIndicator, scopeRegion, scopeDemanded = true, onScopeDemandChange, colorRoles,
    captureTraceTimeline = false, onTraceComplete, defaultSplitRatio = 0.3, messageLayer = false }: {
    hideSourceControls?: boolean; hideScopeControls?: boolean; hideAutoStepToggle?: boolean; hideToolbar?: boolean;
    /** MOR-6056 web part: the phone's landscape mount. The scope messages
     *  (the `.scope-disconnected-overlay` family) render from a layer over the
     *  spectrum row instead of inside `.spectrum-area`, where the row's clip
     *  would cut them: pushed below the status-line column, a message may
     *  reach over the divider into the waterfall. */
    messageLayer?: boolean;
    enableAvg?: boolean; enablePeakHold?: boolean; enableSmooth?: boolean; autoFloor?: boolean; showBandPlan?: boolean;
    scopeControlsHasAutoFloor?: boolean;
    scopeControls?: Snippet<[
      allowBare?: boolean, screenGroup?: MoreScreenSnippet, rowTail?: Snippet, moreAsSheet?: boolean,
      refOffset?: ScopeRefOffset,
    ]>;
    scopeStatusIndicator?: Snippet;
    scopeRegion?: ManagedScopeRegion | null;
    scopeDemanded?: boolean; onScopeDemandChange?: (enabled: boolean) => void;
    colorRoles?: Partial<SpectrumColorRoles>;
    /** Spectrum share of the split until the user drags it (MOR-4463: the phone gives the spectrum more). */
    defaultSplitRatio?: number;
    /** Diagnostic candidates only; ordinary rendering never invokes these hooks. */
    captureTraceTimeline?: boolean;
    onTraceComplete?: (contents: string) => void;
  } = $props();

  let resolvedColorRoles = $derived(resolveSpectrumColorRoles(colorRoles));

  const vfoHandlers = getVfoHandlers();
  const filterHandlers = getFilterHandlers();
  const scopeHandlers = bindSemanticSurfaceHandlers().scopeControls;
  // This lifecycle is presentation-only: it never replaces radio-confirmed
  // state. It preserves the release target while the existing command
  // lifecycle is busy, then returns to the confirmed radio observation.
  let filterWidthLifecycle = $derived(getFilterWidthCommandLifecycle());
  // --- Component state ---
  // MOR-5983: through a socket drop the held source keeps the panel's identity;
  // stream authority stays with the live capabilities.
  let selectedScopeId = $derived(resolveScopeSourceId(runtime.caps ?? heldScopeFacts()));
  let audioFft = $derived(selectedScopeId === 'audio_fft');
  // MOR-3158: the SDR source rides the same hardware rendering path —
  // RF-center geometry, the existing set-frequency click-to-tune, the
  // hardware scope stream and leases — because the backend feeds the
  // IQ-derived ScopeFrames through that channel. The SDR-specific surface
  // is additive: the toolbar badge/selector and the TX-frozen waterfall
  // hold. The public `sdr` leaf is the generated `SdrStatusPublic`
  // (MOR-3201); an absent leaf reads as null, never a fabricated default.
  let sdrSource = $derived(selectedScopeId === 'iq_fft');
  let sdrState = $derived(sdrSource ? runtime.state?.sdr ?? null : null);
  function sdrReasonKey(reason: string | null | undefined): string {
    switch (reason) {
      case 'binding_missing':
      case 'native_loader_failed':
      case 'module_missing':
      case 'vendor_api_missing':
      case 'vendor_api_unavailable':
      case 'remote_connection_refused':
      case 'no_device':
      case 'device_busy':
      case 'invalid_setting':
      case 'stream_stalled':
      case 'unknown':
        return `core.overlay.sdrReason.${reason}`;
      default:
        return 'core.overlay.sdrUnavailable';
    }
  }
  const sdrPlacementMessages = {
    frequencyOutOfRange: 'core.overlay.sdrFrequencyOutOfRange',
    retuning: 'core.overlay.sdrRetuning',
    timeout: 'core.overlay.sdrRetuneTimeout',
  } as const;
  let sdrTxFrozen = $derived(sdrState?.txFrozen === true);
  // Every source the info payload advertises next to the selected SDR
  // source; the selector renders itself only when more than one exists.
  let sdrOtherSources = $derived.by(() => {
    if (!sdrSource) return [] as const;
    const others: ScopeSourceId[] = [];
    if (runtime.caps?.scope === true) others.push('hardware');
    if (runtime.caps?.audioFftAvailable === true) others.push('audio_fft');
    return others;
  });
  let scopeDemandOn = $state(true);
  let managed = $derived(scopeRegion !== undefined);
  // MOR-4270: the stream's geometry store is the one reactive scope surface;
  // pixels reach the renderers through the stream sinks, never `$state`.
  let frameGeometry = $state.raw<ScopeGeometry | null>(null);
  let frameGrant = $state.raw<ScopeGranted | null>(null);
  let selectedSlot = $state<string | null>(null);
  let panorama = $state.raw<ReadonlyMap<string, ScopePanoramaState>>(new Map());
  let heldViewport = $state.raw<{ centerHz: number; spanHz: number } | null>(null);
  let panoramaState = $derived(selectedSlot === null ? undefined : panorama.get(selectedSlot));
  let scopeAttached = $derived(audioFft
    ? runtime.defaultScopeStatus.transport === 'connected'
    : runtime.scope.hardwareScopeConnected);
  let scopeWaiting = $derived(scopeDemandOn && panoramaState?.phase === 'waiting');
  let scopeFramePaused = $derived(panoramaState?.phase === 'waiting' || panoramaState?.phase === 'stalled');
  let scopeConnected = $derived(scopeAttached && !scopeFramePaused && (audioFft
    || (runtime.scope.hardwareScopeFrameLive
      && frameGeometry !== null)) && (!managed || (scopeDemandOn
      && scopeRegion?.geometryAdmitted !== false)));
  let managedUnavailable = $derived(managed && (!scopeDemandOn || !scopeConnected));
  let scopeGestureBlocked = $derived(managedUnavailable || scopeFramePaused);
  let scopeTraceVisible = $derived(scopeWaiting || scopeConnected || (!managed && audioFft && !scopeFramePaused));
  let displayGeometry = $derived(panoramaState?.phase === 'waiting' && scopeWaiting
    ? panoramaState.geometry : scopeTraceVisible ? frameGeometry : null);
  // Q3 (MOR-4241): out-of-range keeps its typed state end to end — an OOR
  // frame with retained pixels stays live content (SDR TX freeze).
  let scopeContentState = $derived(displayGeometry?.outOfRange === true && displayGeometry.hasPixels === false
    ? 'out-of-range' as const : undefined);
  let waterfallHidden = $derived((!scopeWaiting && (managedUnavailable || scopeFramePaused)) || scopeContentState === 'out-of-range');
  // MOR-2859: the managed TX snapshot is the only TX truth (invariant R9,
  // the same source as the global TX lamp) — never `state.ptt`. The lookup
  // is optional: mounts without the provider read as "TX not known".
  let txSnapshot = $state.raw<ManagedTxState | null>(null);
  try {
    const txCtl = getManagedAppTxController();
    txSnapshot = txCtl.snapshot();
    const stopWatchingTx = txCtl.subscribe((next) => { txSnapshot = next; });
    onDestroy(() => stopWatchingTx());
  } catch {
    // No provider — scopeTxKnown stays false.
  }
  // "TX known" is the `transmitting` case of `rfState` (rx-tx-surface.ts):
  // a positively observed ON or a confirmed-on risk. `uncertain` is doubt,
  // not knowledge, and keeps the disconnected overlay.
  let scopeTxKnown = $derived(
    txSnapshot !== null && (txSnapshot.radioTx === 'on' || txSnapshot.txRisk === 'confirmed-on'),
  );
  // MOR-4014: the server judges the radio's scope screen hidden while the
  // operator is on a front-panel menu (`radioHealth.scopeHidden`, MOR-3690).
  // Say so instead of the generic disconnect overlay. Only the native radio
  // scope is the radio's display: the menu says nothing about an audio-FFT
  // or IQ-FFT stream.
  // MOR-5640: `radioHealth.scopeHiddenCause` says WHY — the panel scope
  // reads OFF (0x27 0x10), the waveform output reads OFF (0x27 0x11), or
  // both read ON while frames stop ('silent'). Each gets its own message,
  // and the overlay offers the operator's explicit "turn the panorama on":
  // the server reads both settings back and re-sends the enable only for
  // what reads OFF, so a radio in its menu (both read ON) gets no write.
  let scopeHiddenOnRadio = $derived(!audioFft && !sdrSource && runtime.radioHealth?.scopeHidden === true);
  let scopeHiddenCause = $derived(runtime.radioHealth?.scopeHiddenCause ?? null);
  let scopeHiddenMessage = $derived(
    scopeHiddenCause === 'scope_paused' ? t('core.overlay.scopePausedOnRadio')
      : scopeHiddenCause === 'scope_off' ? t('core.overlay.scopeOffOnRadio')
      : scopeHiddenCause === 'output_off' ? t('core.overlay.scopeOutputOffOnRadio')
      : scopeHiddenCause === 'silent' ? t('core.overlay.scopeSilentOnRadio')
      : t('core.overlay.scopeHiddenOnRadio'),
  );
  let scopeStatusOverlay = $derived.by(() => {
    if (!scopeDemandOn) return 'off';
    if (scopeAttached && sdrState?.frequencyInRange === false) return 'sdr-frequency-unavailable';
    // An active provider failure outranks placement progress/timeout: a
    // connection that dies mid-retune leaves the waiting frame stuck at
    // "timeout", which would hide the actionable reason forever.
    if (scopeAttached && sdrState?.retuneStatus != null) {
      return sdrState?.reasonCode != null ? 'sdr-reason' : 'sdr-retune-status';
    }
    if (sdrSource && !scopeConnected) {
      if (!scopeAttached) return 'disconnected';
      if (sdrState?.reasonCode != null) return 'sdr-reason';
      if (sdrState?.state === 'reconnecting') return 'sdr-reconnecting';
      if (sdrState?.state === 'starting') return 'sdr-starting';
      return scopeWaiting ? 'waiting' : null;
    }
    if (scopeWaiting) return 'waiting';
    if (scopeConnected) return scopeContentState === 'out-of-range' ? 'out-of-range' : null;
    if (scopeTxKnown) return 'transmitting';
    if (scopeHiddenOnRadio) return 'hidden';
    if (runtime.caps !== null && runtime.caps.scope !== true && selectedScopeId === null) return 'no-source';
    return 'disconnected';
  });
  // MOR-6056 web part: whether a scope MESSAGE shows — a state the
  // `scopeStatusMessage` snippet draws. The waiting dot and the transmit
  // overlay are not messages (they stay inside the area in every mount),
  // and no state at all is the live scope. The landscape message layer
  // (`.scope-message-layer`, mounted for the panel's whole life) paints
  // its dark background only for a message.
  let scopeMessageShown = $derived(
    scopeStatusOverlay !== null && scopeStatusOverlay !== 'waiting' && scopeStatusOverlay !== 'transmitting',
  );
  let scopeLease: ReturnType<typeof runtime.acquireHardwareScope> | null = null;
  let brtLevel = $state(0);
  let autoFloorRef = $state(0);
  let { autoFloorEnabled, adaptiveLevels } = $derived.by(() => {
    const autoFloorReachable = !audioFft && !hideToolbar && hasCapability('scope')
      && (!hideScopeControls || (scopeControls !== undefined && scopeControlsHasAutoFloor));
    return {
      autoFloorEnabled: autoFloorReachable && autoFloor,
      // The user's AUTO choice holds wherever the toggle is hidden; the AF panorama stays fixed (its padding is not yet excluded from the estimate), and an SDR scope keeps the server's own level mapping.
      adaptiveLevels: autoFloor && !audioFft && !sdrSource,
    };
  });

  $effect(() => {
    if (!autoFloorEnabled) return;
    return subscribeWaterfallRefStep((direction) => {
      if (!autoFloorEnabled) return false;
      autoFloorRef = stepWaterfallRef(autoFloorRef, direction * REF_STEP_DB);
      return true;
    });
  });
  let colorScheme = $state<ColorSchemeName>('classic');
  let spectrumPush: ((data: Uint8Array, token?: TraceToken | null, sentAtMs?: number) => void) | null = null;
  let waterfallPush: ((data: Uint8Array, options?: WaterfallOptions, token?: TraceToken | null, identity?: WaterfallFrameIdentity) => void) | null = null;
  let waterfallClear: ((options?: { repaint?: boolean }) => void) | null = null;
  let spectrumSnapshot: (() => PanoramaLayer | null) | null = null;
  let waterfallSnapshot: (() => PanoramaLayer | null) | null = null;
  const traceCandidate = import.meta.env.VITE_SCOPE_TRACE_CANDIDATE === '1';
  let trace: ScopeRenderTrace | null = $state(null);
  let traceStatus: 'idle' | TraceStatus = $state('idle');
  let traceError = $state('');
  let traceSource: TraceSource | null = null;
  type TraceSelection = Readonly<{
    selectedSource: string | null;
    providerGeneration: number | null;
    activeReceiver: string | null;
    managed: boolean;
    projectionSource: string | null;
    projectionReceiver: string | null;
  }>;
  let traceSelection: TraceSelection | null = null;
  let unsubscribeTrace: (() => void) | null = null;

  function selectedTraceIdentity(): TraceSelection {
    const caps = runtime.caps;
    const state = runtime.state;
    return {
      selectedSource: selectedScopeId ?? null,
      providerGeneration: typeof state?.providerGeneration === 'number' && Number.isSafeInteger(state.providerGeneration)
        ? state.providerGeneration : null,
      activeReceiver: typeof state?.active === 'string' ? state.active : null,
      managed,
      projectionSource: managed ? displayGeometry?.source === 'audio_fft' ? 'audio-fft'
        : displayGeometry?.source === 'radio' ? 'hardware' : null : null,
      projectionReceiver: managed ? displayGeometry?.receiver === 0 ? 'MAIN'
        : displayGeometry?.receiver === 1 ? 'SUB' : null : null,
    };
  }

  function startTrace(captureTransition = false): void {
    if (!traceCandidate || traceStatus === 'recording' || !scopeDemandOn || !scopeConnected) return;
    unsubscribeTrace?.();
    trace?.dispose();
    traceError = '';
    traceSource = audioFft ? 'audio_fft' : 'hardware';
    traceSelection = selectedTraceIdentity();
    // An already-hidden constructor can stop synchronously. Export that
    // session only after assignment, avoiding an uninitialized closure read.
    let completedDuringConstruction = false;
    let session: ScopeRenderTrace | null = null;
    const completed = () => {
      const contents = session?.export();
      if (contents && onTraceComplete) {
        try { onTraceComplete(contents); } catch { traceError = 'Trace export callback failed'; }
      }
    };
    session = new ScopeRenderTrace((status) => {
      traceStatus = status;
      traceSelection = null;
      unsubscribeTrace?.();
      unsubscribeTrace = null;
      if (session) completed();
      else completedDuringConstruction = true;
    }, undefined, undefined, { captureTimeline: captureTraceTimeline, captureTransition });
    trace = session;
    traceStatus = session.status;
    if (completedDuringConstruction) completed();
    if (session.status === 'recording') {
      const recordingSession = session;
      unsubscribeTrace = runtime.scope.subscribeTraceReceipt((receipt) => {
        const source = receipt.kind === 'accepted' ? receipt.token.source : receipt.source;
        if (source !== traceSource) return;
        try { recordingSession.observe(receipt); } catch {
          traceError = 'Trace collector stopped after an error';
          recordingSession.stop('observer_error');
        }
      });
    }
  }

  function stopTrace(): void { trace?.stop('operator'); }

  function downloadTrace(): void {
    const contents = trace?.export();
    if (!contents) return;
    try {
      const url = URL.createObjectURL(new Blob([contents], { type: 'application/json' }));
      const link = document.createElement('a');
      link.href = url;
      link.download = `scope-render-trace-${trace?.runId}.json`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1_000);
    } catch {
      traceError = 'Local trace download failed';
    }
  }

  // MOR-5011: the panes as shown, spectrum above waterfall; a hidden pane
  // is left out.
  const unbindPanoramaSnapshot = bindPanoramaSnapshotSource({
    receiver: () => scopeSubscriptionValue.receiver,
    layers: () => [spectrumSnapshot?.() ?? null, waterfallHidden ? null : waterfallSnapshot?.() ?? null]
      .filter((layer): layer is PanoramaLayer => layer !== null),
  });

  onDestroy(() => {
    endTuningHold();
    unbindPanoramaSnapshot();
    unsubscribeTrace?.();
    trace?.dispose();
    panoramaScheduler.dispose();
    if (zoomFixedHintTimer !== null) clearTimeout(zoomFixedHintTimer);
  });
  // RF geometry stays wire-owned. AF axes use observed carrier/polarity;
  // the legacy symmetric fallback is presentation-only.
  // MOR-5865: taken when an audio frame arrives (`acceptFrame`), and kept
  // with it — see `audioScopeProjection`.
  let audioProjection = $state.raw<import('$lib/runtime/scope-frame').ScopeAudioProjection | null>(null);
  // MOR-5865: the window belongs to the audio frame, and to audio mode only —
  // an RF source never renders a mirrored audio sample window.
  let audioWindow = $derived(audioFft ? audioScopeWindow(runtime.state, runtime.caps) : null);
  // The producer-cropped CW frame already carries the audio window.
  let audioSampleWindow = $derived(audioFft && audioProjection ? audioWindow?.cropped
    ? { start: audioProjection.perHz < 0 ? 1 : 0, end: audioProjection.perHz < 0 ? 0 : 1 }
    : { start: audioProjection.zero, end: audioProjection.zero + audioProjection.perHz * audioProjection.spanHz } : undefined);
  let audioSpectrumWidth = $state(0);
  let audioSpectrumHeight = $state(0);
  let audioWaterfallWidth = $state(0);
  let audioWaterfallHeight = $state(0);
  function centreAudioPolygon(width: number, height: number): AudioTrapezoid | null {
    const window = audioWindow;
    if (!window?.outline) return null;
    const passband = window.outline;
    const projection = audioProjection;
    const sample = audioSampleWindow;
    if (passband.lowHz >= passband.highHz || !projection || !sample || !width || !height
      || sample.start === sample.end) return null;
    const polygon = audioTrapezoidGeometry((hz) => width * (projection.zero + hz * projection.perHz - sample.start)
      / (sample.end - sample.start), passband, height * 0.35);
    // A double-sided frame includes negative audio, but this panel samples only 0 Hz and above.
    if (window.fromHz >= 0) return polygon;
    const [bl, tl, tr, br] = polygon;
    if (br <= 0 || bl >= width) return null;
    const visibleX = (x: number) => Math.max(0, Math.min(width, x));
    return [visibleX(bl), visibleX(tl), visibleX(tr), visibleX(br)];
  }
  function centreAudioClip(polygon: AudioTrapezoid | null, width: number): string | undefined {
    const outline = audioWindow?.outline;
    if (!width || !audioProjection || outline?.position !== 'observed') return undefined;
    if (outline.highHz <= outline.lowHz) return 'polygon(0 0, 0 0, 0 0)';
    if (!polygon) return undefined;
    const [bl, tl, tr, br] = polygon;
    return `polygon(${bl / width * 100}% 100%, ${tl / width * 100}% 0%, ${tr / width * 100}% 0%, ${br / width * 100}% 100%)`;
  }
  let centreSpectrumPolygon = $derived(centreAudioPolygon(audioSpectrumWidth, audioSpectrumHeight));
  let centreWaterfallPolygon = $derived(centreAudioPolygon(audioWaterfallWidth, audioWaterfallHeight));
  let startFreq = $derived(audioFft ? audioWindow?.cropped && audioProjection && audioSampleWindow
    ? (audioSampleWindow.start - audioProjection.zero) / audioProjection.perHz : 0
    : displayGeometry?.view.startHz ?? 0);
  let endFreq = $derived(audioFft
    ? audioWindow?.cropped && audioProjection && audioSampleWindow
      ? (audioSampleWindow.end - audioProjection.zero) / audioProjection.perHz
      : audioProjection?.spanHz ?? ((displayGeometry?.view.endHz ?? 0) - (displayGeometry?.view.startHz ?? 0)) / 2
    : displayGeometry?.view.endHz ?? 0);
  // The runtime qualifies observed control mode into geometry; zero is a presentation fallback.
  let frameScopeMode = $derived(displayGeometry?.mode ?? 0);
  let fullscreen = $state(false);
  let showEiBi = $state(false);
  // Effective band-plan region: one shared state (band-plan-region store, read
  // from /api/v1/band-plan/config), loaded here so it exists even when the
  // toolbar is hidden (portrait layout). The SpectrumToolbar region selector
  // reads and changes the same state; the overlay gets it so a region switch
  // refetches segments even when the viewport did not move. `null` = unknown.
  let bandPlanRegion = $derived(getBandPlanRegion());
  void loadBandPlanConfig();
  let hiddenLayers = $state<string[]>(
    typeof localStorage !== 'undefined'
      ? JSON.parse(localStorage.getItem('rigplane-hidden-layers') || '[]')
      : []
  );
  // Persist hidden layers to localStorage
  $effect(() => {
    if (typeof localStorage !== 'undefined') {
      localStorage.setItem('rigplane-hidden-layers', JSON.stringify(hiddenLayers));
    }
  });
  // The user's AUTO choice outlives this panel instance: a workspace import can rebuild the panel and a
  // reload starts a new page, and an explicit choice must stick. One saved flag, the same localStorage
  // mechanism as the hidden layers; it is written only when the choice changes, never on mount.
  const AUTO_FLOOR_KEY = 'rigplane-auto-floor';
  if (typeof localStorage !== 'undefined') {
    const saved = localStorage.getItem(AUTO_FLOOR_KEY);
    if (saved === 'on' || saved === 'off') autoFloor = saved === 'on';
  }
  let autoFloorMounted = false;
  $effect(() => {
    const choice = autoFloor;
    if (!autoFloorMounted) { autoFloorMounted = true; return; }
    try {
      if (typeof localStorage !== 'undefined') localStorage.setItem(AUTO_FLOOR_KEY, choice ? 'on' : 'off');
    } catch {
      // A full or blocked store only costs the saved choice; the toggle itself keeps working.
    }
  });
  let dxSpots = $state<DxSpot[]>([]);
  let spectrumArea = $state<HTMLDivElement | null>(null);
  let waterfallContent = $state<HTMLDivElement | null>(null);
  let splitRegion = $state<HTMLDivElement | null>(null);
  let splitRegionHeight = $state(0);
  // MOR-6056 web part (messageLayer): the layer over the spectrum row.
  let scopeMessageLayer = $state<HTMLDivElement | null>(null);
  const SPLIT_STORAGE_KEY = 'rigplane-spectrum-split-ratio';
  const MIN_SPLIT_RATIO = 0.2;
  const MAX_SPLIT_RATIO = 0.8;
  const SPLIT_KEY_STEP = 0.05;
  const SPLIT_AXIS_HEIGHT = 20;
  const SPLIT_SEPARATOR_HEIGHT = 8;
  const MIN_SPECTRUM_HEIGHT = 64;
  const MIN_WATERFALL_HEIGHT = 80;

  function normalizeSplitRatio(value: number): number {
    return Math.max(MIN_SPLIT_RATIO, Math.min(MAX_SPLIT_RATIO, value));
  }

  function readSplitRatio(fallback: number): number {
    if (typeof localStorage === 'undefined') return fallback;
    try {
      const stored = localStorage.getItem(SPLIT_STORAGE_KEY);
      if (stored === null || stored.trim() === '') return fallback;
      const value = Number(stored);
      return Number.isFinite(value) ? normalizeSplitRatio(value) : fallback;
    } catch {
      return fallback;
    }
  }

  let splitRatio = $state(readSplitRatio(normalizeSplitRatio(untrack(() => defaultSplitRatio))));
  type SplitBounds = Readonly<{ min: number; max: number }>;

  function resolveSplitBounds(regionHeight: number): SplitBounds {
    const paneHeight = regionHeight - SPLIT_AXIS_HEIGHT - SPLIT_SEPARATOR_HEIGHT;
    if (!Number.isFinite(paneHeight) || paneHeight <= 0) {
      return Object.freeze({ min: MIN_SPLIT_RATIO, max: MAX_SPLIT_RATIO });
    }
    const floorTotal = MIN_SPECTRUM_HEIGHT + MIN_WATERFALL_HEIGHT;
    if (paneHeight < floorTotal) {
      const compressed = MIN_SPECTRUM_HEIGHT / floorTotal;
      return Object.freeze({ min: compressed, max: compressed });
    }
    return Object.freeze({
      min: Math.max(MIN_SPLIT_RATIO, MIN_SPECTRUM_HEIGHT / paneHeight),
      max: Math.min(MAX_SPLIT_RATIO, 1 - MIN_WATERFALL_HEIGHT / paneHeight),
    });
  }

  function clampSplitRatio(value: number, bounds: SplitBounds): number {
    return Math.max(bounds.min, Math.min(bounds.max, value));
  }

  let splitBounds = $derived(resolveSplitBounds(splitRegionHeight));
  let renderedSplitRatio = $derived(clampSplitRatio(splitRatio, splitBounds));
  let splitRows = $derived(
    `${renderedSplitRatio}fr ${SPLIT_AXIS_HEIGHT}px ${SPLIT_SEPARATOR_HEIGHT}px ${1 - renderedSplitRatio}fr`,
  );
  // MOR-6056 web part: publishes where the spectrum row starts, in viewport
  // pixels, as `--scope-area-top` on the message layer. The landscape rule
  // (the styles at the end) keeps every scope message 6 px below the lower
  // edge of the layout's header (`--m-header-bottom`, also a
  // viewport pixel), so it needs both ends. Re-read whenever the split
  // region or the spectrum row is resized — a toolbar that wraps grows or
  // shrinks above them. No fixed number for either: the layout publishes
  // its header's live height the same way.
  $effect(() => {
    const layer = scopeMessageLayer;
    if (!layer) return;
    void splitRegionHeight;
    void audioSpectrumHeight;
    layer.style.setProperty('--scope-area-top', `${layer.getBoundingClientRect().top}px`);
  });
  type SplitCapture = Readonly<{ pointerId: number; target: HTMLElement }>;
  let splitCapture = $state<SplitCapture | null>(null);

  function setSplitRatio(value: number): void {
    splitRatio = normalizeSplitRatio(value);
    if (typeof localStorage === 'undefined') return;
    try {
      localStorage.setItem(SPLIT_STORAGE_KEY, String(splitRatio));
    } catch {
      // Storage availability must not disable the separator.
    }
  }

  function updateSplitFromPointer(event: PointerEvent): void {
    if (!splitRegion) return;
    const regionRect = splitRegion.getBoundingClientRect();
    splitRegionHeight = regionRect.height;
    const availableHeight = regionRect.height - SPLIT_AXIS_HEIGHT - SPLIT_SEPARATOR_HEIGHT;
    if (!Number.isFinite(availableHeight) || availableHeight <= 0) return;
    const spectrumHeight = event.clientY - regionRect.top
      - SPLIT_AXIS_HEIGHT - SPLIT_SEPARATOR_HEIGHT / 2;
    setSplitRatio(clampSplitRatio(
      spectrumHeight / availableHeight,
      resolveSplitBounds(regionRect.height),
    ));
  }

  function handleSplitStart(event: PointerEvent): void {
    if (event.button !== 0) return;
    event.preventDefault();
    event.stopPropagation();
    const target = event.currentTarget as HTMLElement;
    splitCapture = Object.freeze({ pointerId: event.pointerId, target });
    target.setPointerCapture(event.pointerId);
    updateSplitFromPointer(event);
  }

  function handleSplitMove(event: PointerEvent): void {
    if (splitCapture?.pointerId !== event.pointerId) return;
    event.preventDefault();
    event.stopPropagation();
    updateSplitFromPointer(event);
  }

  function releaseSplitCapture(event: PointerEvent, update: boolean): void {
    const capture = splitCapture;
    if (!capture || capture.pointerId !== event.pointerId) return;
    event.preventDefault();
    event.stopPropagation();
    if (update) updateSplitFromPointer(event);
    splitCapture = null;
    try {
      capture.target.releasePointerCapture(event.pointerId);
    } catch {
      // A browser may already have released capture during cancellation.
    }
  }

  function handleSplitLostCapture(event: PointerEvent): void {
    if (splitCapture?.pointerId !== event.pointerId) return;
    event.stopPropagation();
    splitCapture = null;
  }

  function handleSplitKeydown(event: KeyboardEvent): void {
    if (hasCommandModifier(event)) return;
    if (splitRegion) splitRegionHeight = splitRegion.getBoundingClientRect().height;
    const bounds = resolveSplitBounds(splitRegionHeight);
    const current = clampSplitRatio(splitRatio, bounds);
    let next: number;
    if (event.key === 'ArrowUp') next = current - SPLIT_KEY_STEP;
    else if (event.key === 'ArrowDown') next = current + SPLIT_KEY_STEP;
    else if (event.key === 'Home') next = bounds.min;
    else if (event.key === 'End') next = bounds.max;
    else return;
    event.preventDefault();
    event.stopPropagation();
    setSplitRatio(clampSplitRatio(next, bounds));
  }

  function isolateSplitWheel(event: WheelEvent): void {
    event.preventDefault();
    event.stopPropagation();
  }
  type SampleGeometry = Readonly<{
    frameMode: number;
    startFreq: number;
    endFreq: number;
    elementWidth: number;
  }>;
  type GestureCapture = Readonly<{
    pointerId: number;
    startX: number;
    elementLeft: number;
    authority: SpectrumAuthority;
    geometry: SampleGeometry;
    view: View;
    carrierPx?: number;
    requestedView?: View | null;
  }>;

  type ResizeCapture = GestureCapture & { readonly shift: PassbandShift };
  let resizeCapture = $state<ResizeCapture | null>(null);
  let resizeCandidate = $state<number | null>(null);
  let dragCapture = $state<GestureCapture | null>(null);
  let dragSurface: HTMLElement | null = null;
  let dragCandidate: number | null = null;
  let gestureCandidateHz = $state<number | null>(null);
  let dragging = $state(false);
  // MOR-6039: while the pointer is held, this gesture's own sends stay recognised.
  let releaseTuningHold: (() => void) | null = null;
  function endTuningHold(): void {
    releaseTuningHold?.();
    releaseTuningHold = null;
  }

  let centerHz = $derived(
    startFreq >= 0 && endFreq > startFreq ? (startFreq + endFreq) / 2 : 0,
  );
  let spanHz = $derived(endFreq > startFreq ? endFreq - startFreq : 0);
  let spectrumAuthority = $derived(audioFft ? null : toSpectrumAuthority(runtime.state, runtime.caps));
  // Control fields can age out before scope frames resume. Keep the display
  // subscribed to its qualified receiver while tuning authority is absent.
  let scopeReceiver = $derived(spectrumAuthority?.receiver ?? (frameGeometry?.receiver === 1 ? 1 : 0));
  let scopeControlsMode = $derived.by(() => {
    if (audioFft || sdrSource) return null;
    const reading = spectrumAuthority?.scopeControls?.mode.reading;
    return reading?.status === 'known' && typeof reading.value === 'number' ? reading.value : null;
  });
  // MOR-1497: the grab cursor must not promise a drag the gate will refuse.
  // Mirrors the FULL drag-start gate: frequency authority AND usable sample
  // geometry (before the first scope frame endFreq <= startFreq, so
  // handleDragStart bails — the cursor must not claim otherwise).
  let canPan = $derived(
    !scopeGestureBlocked && spectrumAuthority !== null && spectrumAuthority.frequencyHz !== null && spanHz > 0,
  );
  // MOR-4214: the radio-owned window is an OBSERVED radio fact. The
  // frame-stream context mode reads 0 through a reconnect's clearMode()
  // while the radio is still in FIX — keying `fixed` on it let the panel
  // wipe the user's FIX crop and repaint the follow window with a CENTER
  // zoom's leftover requested width (merge-group run 44770631929, the
  // MOR-4392 journey row). The tune-line doctrine applies: only observed
  // scope-control facts establish CENTER; the frame mode stays the
  // fallback while the readback is unobserved.
  let scopeMode = $derived(scopeControlsMode ?? frameScopeMode);
  let isRadioOwnedWindow = $derived(isRadioOwnedWindowScopeFn(scopeMode));
  let displayTuple = $derived(!managedUnavailable && scopeRegion
    && scopeContentState !== 'out-of-range'
    && (scopeRegion.passband.state === 'current' || scopeRegion.passband.state === 'stale')
    ? scopeRegion.passband.tuple : null);
  let displayStale = $derived(displayTuple !== null && scopeRegion?.passband.state === 'stale');
  // MOR-2464: in CENTER the anchor stays at 50%, the panorama glides under it.
  let explicitView = $state<View | null>(null);
  let requestedView = $state.raw<View | null>(null);
  let panAnchorHz = $state<number | null>(null);
  let pictureIsCurrent = $derived(frameGeometry?.hasPixels === true && frameGeometry.freshness === 'fresh');
  // parseCurrentScopeFrame requires wire coverage to lie inside the view.
  let panBounds = $derived(pictureIsCurrent && !frameGeometry!.outOfRange ? frameGeometry!.coverage : null);
  let useProducerView = $derived(managed && !audioFft && displayGeometry?.receiver === null
    && displayGeometry.source !== 'radio');
  let proportionalIndicator = $derived(isRadioOwnedWindow || requestedView !== null || useProducerView);
  let displayFrequencyHz = $derived(managed ? displayTuple?.frequencyHz : spectrumAuthority?.frequencyHz);
  // FIX and SCROLL-F have an independent carrier observation even when the
  // filter facts cannot form a passband tuple. Use it on the live radio frame
  // for that receiver so a missing filter observation cannot hide the line.
  let tuneFrequencyHz = $derived(displayFrequencyHz ?? (
    scopeConnected && isSpanDisabledScope(scopeMode)
      && displayGeometry?.source === 'radio' && displayGeometry.hasPixels
      && displayGeometry.receiver === spectrumAuthority?.receiver
      ? spectrumAuthority.frequencyHz : null
  ));
  // MOR-4256/MOR-4270: the preview survives only while the captured gesture
  // context still matches — a receiver/provider switch, a retune from
  // another client or a new frame window retires it immediately instead of
  // holding a stale target until release (the release-side
  // `captureFrequencyStillCurrent` already rejects the commit then).
  let activeDragPreviewHz = $derived.by(() => {
    const capture = dragCapture;
    if (gestureCandidateHz === null || capture === null) return null;
    const authority = spectrumAuthority;
    const ownReadback = authority !== null && authority.frequencyHz !== null
      && isTuningBurstObservation(authority.receiver, authority.frequencyHz);
    if (authority?.providerGeneration !== capture.authority.providerGeneration
      || authority.receiver !== capture.authority.receiver
      || (authority.frequencyHz !== capture.authority.frequencyHz
        && (authority.frequencyHz === null || !isTuningBurstObservation(authority.receiver, authority.frequencyHz)))
      || frameScopeMode !== capture.geometry.frameMode
      || (ownReadback
        ? endFreq - startFreq !== capture.geometry.endFreq - capture.geometry.startFreq
        : startFreq !== capture.geometry.startFreq || endFreq !== capture.geometry.endFreq)) return null;
    return gestureCandidateHz;
  });
  let tuneVisible = $derived(
    tuneFrequencyHz !== null
      && (!proportionalIndicator || (
        frequencyInView(tuneFrequencyHz)
        // MOR-4256: a FIX drag pulling the candidate INTO the window shows
        // its marker/passband preview even while the confirmed frequency
        // still sits outside the window.
        || (activeDragPreviewHz !== null
          && frequencyInView(activeDragPreviewHz))
      )),
  );
  // MOR-4256: in FIX scope there is no panorama glide, so the drag preview
  // moves the tune marker and the passband through this shared input
  // instead (in CENTER the renderer anchors the marker at 50% and ignores
  // it — the preview reaches that mode through `panoramaTargetHz`).
  let tuneHz = $derived(tuneVisible ? (activeDragPreviewHz ?? tuneFrequencyHz ?? 0) : 0);
  function readPassbandShift(authority: SpectrumAuthority | null): PassbandShift | null {
    if (!authority) return null;
    const tags = runtime.caps?.capabilities;
    if (tags?.includes('pbt') && !tags.includes('if_shift')) {
      const { pbtInnerHz: innerHz, pbtOuterHz: outerHz } = authority;
      return innerHz !== null && outerHz !== null ? { kind: 'twin-pbt', innerHz, outerHz } : null;
    }
    return authority.ifShiftHz === null ? null : { kind: 'if-shift', hz: authority.ifShiftHz };
  }

  let authorityShift = $derived(readPassbandShift(spectrumAuthority));
  let confirmedPassband = $derived(
    tuneVisible
      && spectrumAuthority?.mode !== null
      && spectrumAuthority?.mode !== undefined
      && spectrumAuthority.filterWidthHz !== null
      && authorityShift !== null,
  );
  let rxMode = $derived(managed ? displayTuple?.mode ?? '' : confirmedPassband ? spectrumAuthority!.mode! : '');
  let lifecyclePassbandHz = $derived(
    resizeCapture === null
      && filterWidthLifecycle.busy
      && filterWidthLifecycle.presentation?.receiver === spectrumAuthority?.receiver
      && typeof filterWidthLifecycle.target === 'number'
      && Number.isFinite(filterWidthLifecycle.target)
      ? filterWidthLifecycle.target
      : null,
  );
  let activeResizePassbandHz = $derived(
    resizeCapture !== null
      && resizeCandidate !== null
      && spectrumAuthority !== null
      && sameResizeAuthority(resizeCapture, spectrumAuthority)
      ? resizeCandidate
      : null,
  );
  // The active drag gets an immediate local projection. Once released, only
  // the command lifecycle's busy target may hold that projection; confirmed
  // radio state remains the source of truth for every other state.
  let passbandHz = $derived(
    scopeFramePaused ? 0 : managed
      ? displayTuple ? ((!displayStale && confirmedPassband
        ? activeResizePassbandHz ?? lifecyclePassbandHz : null) ?? displayTuple.widthHz) : 0
      : confirmedPassband ? (activeResizePassbandHz ?? lifecyclePassbandHz ?? spectrumAuthority!.filterWidthHz!) : 0,
  );
  let passbandShift = $derived(managed ? displayTuple?.shift ?? null : authorityShift);
  let passbandEdges = $derived(passbandShift ? getPassbandEdgesHz(rxMode, passbandHz, passbandShift) : null);
  // MOR-3677: the Hz-less width states say WHY on the scope itself — a text
  // chip, never geometry. Known/unobserved/unsupported draw nothing (a known
  // width draws the real overlay; an unobserved one has nothing honest to
  // say that the disabled control does not). Not gated on `tuneVisible`:
  // the chip explains the passband's absence even when the carrier marker
  // itself is out of the sample plane. This works on the managed and
  // unmanaged paths alike — `spectrumAuthority` is computed for both.
  let passbandMarker = $derived.by(() => {
    const display = spectrumAuthority?.filterWidthDisplay ?? null;
    if (display === null) return null;
    if (display.state === 'radio-default') return 'radio-default';
    if (display.state === 'narrow') return 'narrow';
    if (display.state === 'unknown' && display.reason === 'not-reported') return 'not-reported';
    return null;
  });
  let passbandMarkerText = $derived(
    passbandMarker === 'radio-default' ? t('core.filter.width.value.radioDefault')
      : passbandMarker === 'narrow' ? t('core.filter.width.value.narrow')
      : passbandMarker === 'not-reported' ? t('core.filter.width.reason.notReported')
      : '',
  );
  let passbandMarkerTitle = $derived(
    passbandMarker === 'radio-default' ? t('core.filter.width.reason.radioDefault')
      : passbandMarker === 'narrow' ? t('core.filter.width.reason.narrow')
      : passbandMarker === 'not-reported' ? t('core.filter.width.reason.notReported')
      : undefined,
  );
  let canResizePassband = $derived(
    confirmedPassband && !displayStale
      && spectrumAuthority !== null
      && spectrumAuthority.rule !== null
      && canResizePassbandInMode(spectrumAuthority.mode!),
  );
  // Clamped: the FIX-mode drag preview (MOR-4256) may point outside the
  // fixed sample window, where the marker pins to the edge exactly like the
  // canvas renderer's own clamp does.
  // MOR-2464 focus-gap defect: in CENTER scope mode the carrier reference
  // is stationary at 50% by construction — showing it needs neither a live
  // frame's span nor the evidence-bound passband tuple, only the radio's
  // own observed frequency. During a projection/tuple recovery gap
  // (browser refocus) the reference stays visible immediately instead of
  // returning >1s later with the frame. FIX keeps its frame-bound
  // proportional line, audio FFT shows none, and viewer OFF hides it.
  // Only observed scope-control facts establish CENTER. The numeric
  // presentation fallback on v2 geometry is not mode evidence.
  let centerReferenceMode = $derived(scopeControlsMode !== null && !isRadioOwnedWindowScopeFn(scopeControlsMode));
  // Remember CENTER/FIX per identity; the static ruler carries no RF geometry.
  let provenCenterMode = $state<{ providerGeneration: number; receiver: 0 | 1; sessionEpoch: number } | null>(null);
  let rememberedCenterReference = $derived.by(() => {
    if (audioFft || sdrSource) return false;
    const memory = provenCenterMode;
    if (memory === null) return false;
    const state = runtime.state;
    if (!state || state.providerGeneration !== memory.providerGeneration) return false;
    if (runtime.controlSession.epoch !== memory.sessionEpoch) return false;
    // Receiver identity via the raw field; on a single-receiver radio
    // `active` is structurally unobservable and tautologically MAIN
    // (MOR-1418 doctrine shared with panel-commands).
    const active = state.active;
    const receiver = active === 'SUB' ? 1 : active === 'MAIN' ? 0
      : runtime.caps?.receivers === 1 ? 0 : null;
    return receiver === memory.receiver;
  });
  let tuneLineVisible = $derived(
    (tuneVisible && spanHz > 0)
    || (!audioFft && scopeDemandOn && !proportionalIndicator && (centerReferenceMode || rememberedCenterReference))
  );
  // The spectrum canvas draws its own carrier marker from renderer
  // options whenever the frame+tuple legs hold; this DOM reference stands
  // in only when they cannot (span 0 or tuple unavailable).
  let spectrumCenterReferenceVisible = $derived(tuneLineVisible && !(tuneVisible && spanHz > 0));

  // --- Center panorama motion (MOR-2464): display-only, absolute Hz ---
  let panoramaCenter = new PanoramaViewportCenter(0);  let visualCenterHz = $state(0);
  // MOR-4271: the one redraw scheduler paces the panorama glide too — woken
  // while the center is settling, cancelled when it settles or on retarget.
  const panoramaScheduler = new ScopeRenderScheduler((now) => {
    visualCenterHz = panoramaCenter.sample(now);
    if (panoramaCenter.settling(now)) panoramaScheduler.wake('view');
  });
  let panoramaKeyApplied = $state<string | null>(null);
  let panoramaTargetApplied: number | null = null;

  let panoramaActive = $derived(!audioFft && !isRadioOwnedWindow && !useProducerView
    && panAnchorHz === null && spanHz > 0);
  // MOR-2464 follow-up: the panorama target takes the freshest display-only
  // leg available. (1) The local tuning burst — the accumulator's per-gesture
  // target, paced-unsent steps included — shields the glide from the
  // intermediate confirmed observations and the pending accessor's post-ack
  // drop that made rapid arrow tuning jerk. It self-retires shortly after
  // input ends. (2) A pending/acknowledged set_freq target. (3) Confirmed
  // `displayFrequencyHz`, which stays the authority. None of the legs emit
  // commands.
  // ── Source-independent View model (MOR-4270, scope-view.ts) ──
  // The effective view is `gesture > tuningBurst > pending > confirmed`;
  // the drag writes `gesture`, the tuning legs write their own. Pan/zoom
  // presets edit the View directly (display-only until R4 grants views).
  // MOR-4534: a panel mounting on a key that already carries a follow request
  // (a presentation switch or a phone rotation on the same socket) continues
  // it, width and requestSeq, instead of the default; no new request is made.
  const mountFollow = untrack(() => audioFft || sdrSource ? null
    : runtime.scope.stream('hardware').followContext(spectrumAuthority?.receiver ?? 0));
  let followSpanHz = $state<number | null>(mountFollow?.spanHz ?? null);
  // MOR-4532: `followSpanHz` is a REQUEST, not a width, and it changes ONLY
  // on a user action (requestFollowSpan) or with the continued request above. Each request carries a
  // per-connection `requestSeq` (1, 2, …) the ScopeController allocates, so
  // a remounted panel continues it; a fresh scope connection starts at 0,
  // which is not a request. A grant settles every request up to its
  // `requestSeq`. While the newest request is unsettled, the displayed follow
  // width and the SPAN step base come from the request, so fast presses
  // accumulate; once it is settled they come from the frame geometry — the
  // display and the step base only: no frame width ever reaches the
  // subscription. "Settled" comes ONLY from the grant (re-sent before the
  // frame that settles it) — never from scopeControls.span, field status or
  // widths.
  let followRequestTracked = $derived(!audioFft && !sdrSource && explicitView === null);
  let followRequest = $state({ epoch: mountFollow ? untrack(() => runtime.scope.connectionEpoch) : 0, seq: mountFollow?.requestSeq ?? 0 });
  let followRequestSeq = $derived(followRequest.epoch === runtime.scope.connectionEpoch ? followRequest.seq : 0);
  // The newest requestSeq a settled grant carried, and the newest one a frame
  // after that grant confirmed (the frame is the settled geometry), each with
  // its connection.
  // MOR-4534: kept per subscription target (source + receiver), as the server
  // settles per target: one receiver's settled grant says nothing of another's.
  type Settlement = Readonly<{ epoch: number; seq: number }>;
  let settledGrant: Readonly<Record<string, Settlement>> = {};
  let settledFollow = $state.raw<Readonly<Record<string, Settlement>>>({});
  let followTargetKey = $derived(`${runtime.scope.stream('hardware').sourceId}:${spectrumAuthority?.receiver ?? 0}`);
  let followSettled = $derived(followRequestTracked && (followRequestSeq === 0
    || (settledFollow[followTargetKey]?.epoch === runtime.scope.connectionEpoch
      && settledFollow[followTargetKey]!.seq >= followRequestSeq)));
  function requestFollowSpan(widthHz: number): void {
    panAnchorHz = null;
    followRequest = { epoch: runtime.scope.connectionEpoch, seq: runtime.scope.nextRequestSeq() };
    followSpanHz = widthHz;
  }
  // The base width a SPAN step or a CENTER ZOOM starts from: a CENTER crop
  // when one is shown, else the unsettled request (fast gestures
  // accumulate), else the displayed frame geometry. SCROLL-C never starts
  // from a client crop (it would re-pick the existing width and write
  // nothing).
  function followGestureBaseHz(observedHz: number | null): number | null {
    if (requestedView !== null && !isRadioOwnedWindow) return requestedView.endHz - requestedView.startHz;
    return observedHz !== null ? followViewWidthHz(observedHz) : followSpanHz;
  }
  // The width the follow view shows: the frame geometry once the request is
  // settled, the request while it is pending (or not tracked at all).
  function followViewWidthHz(geometryWidthHz: number): number {
    return followSettled ? geometryWidthHz : followSpanHz ?? geometryWidthHz;
  }
  // This panel's own radio frame width (the SPAN readout), or null.
  function radioFrameWidthHz(): number | null {
    const geometry = frameGeometry;
    return geometry?.source === 'radio' && geometry.receiver === (spectrumAuthority?.receiver ?? 0)
      ? geometry.view.endHz - geometry.view.startHz : null;
  }
  const scopeView = createScopeView({ startHz: 0, endHz: 0 });
  let coordinatingView = false;
  let effectiveView = $state.raw<View>({ startHz: 0, endHz: 0 });
  $effect(() => {
    const stop = scopeView.subscribe((view) => {
      effectiveView = view;
      if (!coordinatingView) untrack(() => syncPanoramaMotion(panoramaResetKey, panoramaTargetHz));
    });
    return stop;
  });
  // MOR-4451: one source of truth for the radio's NATIVE width in Hz for the
  // hatch input while a follow request is pending. span_choices_hz[i] is
  // already the FULL view width (CENTER: 2 × the radio's ±half-width
  // preset — the server publishes view widths since #4565), so the observed
  // scope-span index names the native width with no client ×2. The cached
  // grant coverage is only a subscription-time intersection the server
  // republishes on pixel-width changes — after a front-panel span reduction
  // it still claims the old width — so it is the fallback only while the
  // observed span is unknown. Unknown both ways keeps today's hatch, as before.
  let nativeScopeWidthHz = $derived.by(() => {
    if (!audioFft && !sdrSource) {
      const widthHz = nativeWidthFromSpanChoice(
        runtime.caps?.span_choices_hz, spectrumAuthority?.scopeControls?.span.reading);
      if (widthHz !== null) return widthHz;
    }
    if (frameGrant !== null && displayGeometry !== null
      && frameGrant.receiver === displayGeometry.receiver
      && Math.abs(frameGrant.view.endHz - frameGrant.view.startHz
        - (effectiveView.endHz - effectiveView.startHz)) < 1
      && frameGrant.coverage !== null) {
      return frameGrant.coverage.endHz - frameGrant.coverage.startHz;
    }
    return null;
  });
  function releasePan(): void {
    if (panAnchorHz === null) return;
    panAnchorHz = null;
    requestedView = explicitView;
  }

  // Recheck the crop against new samples. Only a changed radio observation
  // can page it to the carrier, which may already be outside after a pan.
  $effect.pre(() => {
    const anchor = panAnchorHz;
    const crop = requestedView;
    const bounds = panBounds;
    if (anchor === null || !crop || !bounds) return;
    const span = viewSpanHz(crop);
    if (viewSpanHz(bounds) <= span) {
      releasePan();
      return;
    }
    const hz = spectrumAuthority?.frequencyHz;
    let delta = 0;
    if (hz != null && hz !== anchor && !dragging) {
      if (hz < crop.startHz || hz > crop.endHz) {
        const fraction = Math.abs(hz - anchor) > span ? 0.5 : hz < crop.startHz ? 0.35 : 0.65;
        delta = hz - fraction * span - crop.startHz;
      }
      panAnchorHz = hz;
    }
    if (delta || crop.startHz < bounds.startHz || crop.endHz > bounds.endHz) {
      const next = panView(crop, delta, bounds);
      if (next.startHz !== crop.startHz) requestedView = next;
    }
  });

  $effect(() => {
    const geometry = frameGeometry;
    const frequency = displayFrequencyHz;
    const authority = spectrumAuthority;
    const nativeRadio = !audioFft && !sdrSource;
    const center = scopeControlsMode !== null ? !isRadioOwnedWindowScopeFn(scopeControlsMode) : null;
    const sessionEpoch = runtime.controlSession.epoch;
    const fixed = isRadioOwnedWindow;
    const producerView = useProducerView;
    const changingMode = authority !== null && hasPendingScopeModeChange(authority.providerGeneration, sessionEpoch);
    const manual = panAnchorHz !== null;
    const follow = followSpanHz;
    const settled = followSettled;
    const requested = requestedView;
    const fixedCrop = fixed && !manual && !producerView && requested !== null && (explicitView === null
      || requested.startHz !== explicitView.startHz || requested.endHz !== explicitView.endHz);
    const active = (panoramaActive && requested === null) || fixedCrop;
    const burst = active && authority !== null ? getTuningBurstFrequencyHz(authority.receiver) : null;
    const pending = active && authority !== null ? getPendingFrequencyHz(authority.receiver) : null;
    const key = panoramaResetKey;
    untrack(() => {
      coordinatingView = true;
      try {
        if (!nativeRadio) provenCenterMode = null;
        else if (authority !== null && center !== null) {
          provenCenterMode = center ? {
            providerGeneration: authority.providerGeneration,
            receiver: authority.receiver,
            sessionEpoch,
          } : null;
        }
        // MOR-4387: the view follows the VFO unless the user explicitly
        // pinned a window. A pinned band/segment preset stops serving its
        // purpose the moment the confirmed VFO lies outside it — every path
        // that moves the VFO beyond the edge (arrow/wheel/digit tuning,
        // click-to-tune, band change, another client) needs follow back, so
        // the pin retires on POSITION, not on which action moved it. The
        // confirmed VFO is the authority frequency, falling back to the
        // managed tuple. CENTER scope only: in FIX the radio itself owns
        // the fixed window.
        const confirmedHz = authority?.frequencyHz ?? frequency;
        if (!manual && !fixed && requested !== null && (explicitView === null
          || requested.startHz !== explicitView.startHz || requested.endHz !== explicitView.endHz)) {
          // Retire a leftover FIX zoom crop when returning to CENTER.
          requestedView = null;
          explicitView = null;
        }
        if (!manual && !fixed && requestedView !== null && confirmedHz !== null && confirmedHz !== undefined
          && (confirmedHz < requestedView.startHz || confirmedHz > requestedView.endHz)) {
          requestedView = null;
          explicitView = null;
        }
        if (geometry && geometry.view.endHz > geometry.view.startHz) {
          // MOR-4532: a settled request shows the frame geometry; the
          // subscription keeps the requested width.
          const geometryWidthHz = geometry.view.endHz - geometry.view.startHz;
          const span = settled ? geometryWidthHz : follow ?? geometryWidthHz;
          // MOR-4392: in FIX the displayed window is the fixed window (or a
          // requested crop inside it) — a leftover CENTER follow width must
          // never replace it, or marker/passband/click math runs against a
          // window that is not the one drawn.
          const crop = producerView ? null : fixedCrop && confirmedHz !== null && confirmedHz !== undefined
            ? panView(requested!, confirmedHz - viewCenterHz(requested!), geometry.view) : requestedView;
          // MOR-4451: the follow view's confirmed leg centres on the
          // radio's CONFIRMED frequency (the spectrum authority), not the
          // passband tuple's frequency — the tuple deliberately holds the
          // last proven frequency (stale/held for seconds during a burst),
          // so centring on it retargets the glide backwards every time the
          // pending leg clears. Marker/overlay keep using the tuple.
          scopeView.set('confirmed', confirmedFollowLegView({
            fixed: fixed || producerView,
            authorityFrequencyHz: authority?.frequencyHz, displayFrequencyHz: frequency,
            spanHz: span, geometryView: geometry.view, crop,
          }));
        }
        const confirmed = scopeView.confirmed;
        const panFrom = (hz: number | null) => hz === null || confirmed.endHz <= confirmed.startHz
          ? null : panView(confirmed, hz - viewCenterHz(confirmed), fixedCrop ? geometry?.view : undefined);
        if (producerView) scopeView.set('gesture', null);
        scopeView.set('tuningBurst', panFrom(burst));
        scopeView.set('pending', panFrom(pending));
      } finally {
        coordinatingView = false;
      }
      syncPanoramaMotion(key, panoramaTargetHz);
    });
  });
  // MOR-4256/MOR-4270: the View's effective center leads while the pointer
  // is down — the viewport follows the gesture from the cached last frame,
  let panoramaTargetHz = $derived(panoramaActive ? viewCenterHz(effectiveView) : null);
  // Receiver/provider/span/mode identity resets the motion on change.
  let panoramaResetKey = $derived(panoramaActive
    ? [spectrumAuthority?.providerGeneration ?? 'x', spectrumAuthority?.receiver ?? 'x',
      displayGeometry?.receiver ?? 'legacy', frameScopeMode, spanHz].join('|') : '');
  // Visibility restore: the document gate may have paused the glide while
  // hidden — resample the (now elapsed) motion and re-arm if it is still
  // settling, so the visual center never freezes mid-glide.
  $effect(() => {
    if (spectrumFacts?.visible) {
      untrack(() => syncPanoramaMotion(panoramaResetKey, panoramaTargetHz));
    }
  });
  function syncPanoramaMotion(key: string, target: number | null): void {
    const now = performance.now();
    if (key !== panoramaKeyApplied) {
      panoramaKeyApplied = key;
      panoramaTargetApplied = null;
      panoramaCenter.reset(panoramaActive ? centerHz : 0, now);
    }
    if (target !== null && target !== panoramaTargetApplied) {
      panoramaTargetApplied = target;
      if (Math.abs(target - centerHz) >= spanHz) panoramaCenter.reset(target, now);
      else panoramaCenter.retarget(target, now);
    }
    visualCenterHz = panoramaCenter.sample(now);
    if (panoramaCenter.settling(now)) {
      panoramaScheduler.wake('view');
    } else {
      panoramaScheduler.cancel();
    }
  }


  // Effective viewport: until the motion state synchronizes to the context
  // key (first frame or a context change), the frame's own center is the
  // viewport — a stale visual center never reaches the renderers.
  let panoramaViewportHz = $derived(
    scopeWaiting && heldViewport ? heldViewport.centerHz
      : panoramaActive && panoramaKeyApplied === panoramaResetKey ? visualCenterHz
      : !audioFft && spanHz > 0 && effectiveView.endHz > effectiveView.startHz ? viewCenterHz(effectiveView) : centerHz,
  );
  let viewportSpanHz = $derived(scopeWaiting && heldViewport ? heldViewport.spanHz
    : spanHz > 0 && !audioFft && effectiveView.endHz > effectiveView.startHz
      ? effectiveView.endHz - effectiveView.startHz : spanHz);
  let viewportShiftHz = $derived(!audioFft ? panoramaViewportHz - centerHz : 0);
  let viewportStartFreq = $derived(!audioFft && spanHz > 0 ? panoramaViewportHz - viewportSpanHz / 2 : startFreq);
  let viewportEndFreq = $derived(!audioFft && spanHz > 0 ? panoramaViewportHz + viewportSpanHz / 2 : endFreq);
  function frequencyInView(hz: number): boolean {
    return hz >= viewportStartFreq && hz <= viewportEndFreq;
  }
  let tuneLinePct = $derived(
    proportionalIndicator && viewportSpanHz > 0 && tuneVisible
      ? Math.min(100, Math.max(0, ((tuneHz - viewportStartFreq) / viewportSpanHz) * 100))
      : 50
  );
  let spectrumGeometryKey = $derived(`${spectrumAuthority?.providerGeneration ?? 'x'}|${displayGeometry?.receiver ?? 'legacy'}|${startFreq}|${endFreq}|${displayGeometry?.width ?? 0}|${audioProjection?.zero ?? 'legacy'}|${audioProjection?.perHz ?? 0}`);
  // MOR-4270: the coverage projection hatches the requested view's
  // uncovered columns with the typed reason — never stretched pixels.
  // MOR-4451: the hatch reads the native width above (the reviewer's P2:
  // the cached grant coverage is a stale
  // subscription-time intersection, not the current native window). Only the
  // span feeds the gap decision, so the width rides a span-only view here.
  // An uncovered column against an as-wide-or-wider native is a transient lag
  // (plain background, the waterfall's treatment), never a hatch block; only
  // a truly narrower native hatches.
  let nativeScopeCoverage = $derived(nativeScopeWidthHz !== null
    ? { startHz: 0, endHz: nativeScopeWidthHz } : null);
  // MOR-4532: a settled CENTER follow view IS the window the radio delivers
  // (the server clips it to a narrower native); the hatch reads that settled
  // geometry width in the same tick the frame lands, never the follow width
  // the post-render effect has yet to write.
  let settledFollowHatch = $derived(followSettled && !isRadioOwnedWindow && requestedView === null
    && frameGeometry !== null && frameGeometry.view.endHz > frameGeometry.view.startHz
    && effectiveView.endHz > effectiveView.startHz);
  let hatchRequestedView = $derived.by(() => {
    if (!settledFollowHatch || frameGeometry === null) return effectiveView;
    const widthHz = frameGeometry.view.endHz - frameGeometry.view.startHz;
    const centerHz = viewCenterHz(effectiveView);
    return { startHz: centerHz - widthHz / 2, endHz: centerHz + widthHz / 2 };
  });
  let coverageProjection = $derived(!audioFft && displayGeometry !== null && scopeDemandOn
    ? projectScopeCoverage(displayGeometry, hatchRequestedView, nativeScopeCoverage) : null);
  let coverageHatched = $derived(coverageProjection?.hatched.filter(
    (range) => range.end - range.start > 0.001) ?? []);
  function hatchReasonText(reason: ScopeCoverageProjection['hatched'][number]['reason']): string {
    if (reason === 'outOfRange') return t('core.scope.hatch.outOfRange');
    if (reason === 'no pixels') return t('core.scope.hatch.noPixels');
    return t('core.scope.hatch.widerThanCoverage');
  }
  const spectrumSurface = new CanvasSurface({ stageScale: getStageScale() });
  // MOR-5711: a phone scrolls the spectrum out while the waterfall below it is
  // still on screen; either one in view keeps the frames coming.
  const waterfallSurface = new CanvasSurface();
  let spectrumFacts = $derived({
    ...spectrumSurface.facts, visible: spectrumSurface.visible || waterfallSurface.visible,
  });
  $effect(() => {
    const host = spectrumArea;
    if (host) return untrack(() => spectrumSurface.attach(host));
  });
  $effect(() => {
    const host = waterfallContent;
    if (host) return untrack(() => waterfallSurface.attach(host));
  });
  let scopeSubscriptionValue = $derived.by(() => {
    const stream = runtime.scope.stream(audioFft ? 'audio_fft' : 'hardware');
    // MOR-4392: in FIX the zoom crop stays client-side — the subscription
    // must not carry it: an absolute view in FIX makes the server rewrite
    // the radio's fixed edges (a radio write for a pure display crop). An
    // explicit band/segment preset keeps the absolute subscription — there
    // the fixed-window change IS the user's intent.
    // MOR-4604: every audio_fft surface requests the one passband view
    // (scope-adapter `audioScopePassbandView`), so the shared stream's
    // widest-surface grant serves the Audio Scope at native resolution too.
    const view = audioFft ? audioScopePassbandView(runtime.state, runtime.caps)
      : explicitView !== null ? explicitView
      : { follow: 'vfo' as const, spanHz: followSpanHz ?? 100000 };
    const facts = spectrumFacts;
    const requestSeq = followRequestSeq;
    return scopeSubscription({
      sourceId: stream.sourceId,
      receiver: audioFft || sdrSource ? null : scopeReceiver,
      // MOR-5509 S1 (design 3.10, Revision 5): the rate asked for is min(20, the source's own ceiling) —
      // 20 unless the source delivers less; never a literal for every source.
      view, width: facts?.backingW ?? 0, visible: facts?.visible ?? false, maxFps: scopeRequestedMaxFps(runtime.caps, stream.sourceId),
      requestSeq: followRequestTracked ? requestSeq : undefined,
    });
  });
  $effect(() => {
    const mode = spectrumAuthority?.scopeControls?.mode.reading;
    if (mode?.status === 'known') runtime.scope.stream(audioFft ? 'audio_fft' : 'hardware').setMode(mode.value);
  });
  // MOR-5509 S1 (design 3.10): the selected source's own published facts. A server that
  // publishes no `scopeSourceCaps` (an older Core) offers only the radio's global preset
  // list, which is the radio scope's and no other source's.
  let sourceCap = $derived.by((): ScopeSourceCap | null => selectedScopeId === null
    ? null : runtime.caps?.scopeSourceCaps?.[selectedScopeId] ?? null);
  /** The selected source's span presets — the list SPAN steps and the zoom ends read. */
  let sourceSpanChoices = $derived(sourceCap !== null ? sourceCap.spanChoicesHz
    : selectedScopeId === 'radio' ? runtime.caps?.span_choices_hz : undefined);
  $effect(() => {
    if (audioFft || !sourceSpanChoices?.length) return;
    const control = {
      get spanHz(): number | null { return radioFrameWidthHz(); },
      step(delta: -1 | 1): void {
        // MOR-4392 (coordinator ruling 2026-11-10): SPAN applies in CENTER and
        // SCROLL-C. In FIX/SCROLL-F the edges are wire-owned and a step writes
        // nothing, so it is refused outright (the keys render disabled).
        // MOR-4451: SCROLL-C owns its window but still accepts SPAN.
        if (isSpanDisabledScope(scopeMode)) return;
        // MOR-4532: CENTER and SCROLL-C step from followGestureBaseHz.
        const current = followGestureBaseHz(control.spanHz);
        const choices = sourceSpanChoices ?? [];
        if (current === null) return;
        const next = delta > 0 ? choices.find(span => span > current)
          : [...choices].reverse().find(span => span < current);
        if (next === undefined) return;
        explicitView = null;
        requestedView = null;
        requestFollowSpan(next);
        scopeView.set('gesture', null);
      },
    };
    runtime.scope.spanControl = control;
    return () => { if (runtime.scope.spanControl === control) runtime.scope.spanControl = null; };
  });
  // Band-plan presets (MOR-4270 item 3) derived from profile data.
  let scopePresetOptions = $derived.by(() => {
    if (audioFft) return [];
    const frequencyHz = spectrumAuthority?.frequencyHz ?? displayFrequencyHz ?? null;
    if (frequencyHz === null) return [];
    return scopePresets(runtime.caps?.freqRanges ?? [], frequencyHz, bandPlanRegion, undefined,
      spanHz > 0 ? spanHz : 100_000);
  });
  // MOR-4386: the overlay's [S] / [B] targets come from the same presets.
  let scopeOverlay = $derived(scopeOverlayTargets(
    scopePresetOptions, spectrumAuthority?.frequencyHz ?? displayFrequencyHz ?? null));
  // MOR-4386: S/B pin an absolute view and the radio answers in a window it
  // owns (FIX). Returning the radio to CTR is the way back to following the
  // VFO, so leaving a radio-owned window retires the pin.
  let wasRadioOwnedWindow = false;
  $effect(() => {
    const owned = isRadioOwnedWindow;
    untrack(() => {
      if (wasRadioOwnedWindow && !owned && explicitView !== null) {
        explicitView = null;
        requestedView = null;
        scopeView.set('gesture', null);
      }
      wasRadioOwnedWindow = owned;
    });
  });
  function applyScopePreset(preset: ScopePreset): void {
    panAnchorHz = null;
    if (preset.kind === 'follow') {
      explicitView = null;
      requestedView = null;
      requestFollowSpan('spanHz' in preset.view ? preset.view.spanHz : spanHz);
      scopeView.set('gesture', null);
      // MOR-4386 (review P1): a pinned S/B segment leaves the radio in a
      // window it owns (FIX on the IC-7610); pressing the lit key again
      // must hand the window back, which is the radio's CTR mode — the
      // same scope-controls path the out-of-range overlay's CTR button
      // already uses, not a new mechanism.
      if (isRadioOwnedWindow) scopeHandlers.onModeChange(0);
      return;
    }
    if ('startHz' in preset.view && 'endHz' in preset.view) {
      requestedView = { startHz: preset.view.startHz, endHz: preset.view.endHz };
      explicitView = requestedView;
      scopeView.set('gesture', null);
    }
  }
  // MOR-4392: ZOOM is a client crop of the requested visible width, never a
  // bare radio SPAN write. Below the narrowest preset the crop keeps going
  // down to a floor of a few native bins — fewer bins than that interpolate
  // to a single smeared peak with no shape left to inspect.
  const ZOOM_FLOOR_BINS = 4;

  // MOR-4387 (owner build-4): the ZOOM−-at-fixed-edges no-op explains
  // itself — one transient chip with the reason and the one-tap CTR return
  // (the same vocabulary as the out-of-range overlay's CTR button). The
  // chip also dies on its own after a few seconds; leaving FIX hides it
  // via the render condition.
  let zoomFixedHint = $state(false);
  let zoomFixedHintTimer: ReturnType<typeof setTimeout> | null = null;
  function showZoomFixedHint(): void {
    zoomFixedHint = true;
    if (zoomFixedHintTimer !== null) clearTimeout(zoomFixedHintTimer);
    zoomFixedHintTimer = setTimeout(() => { zoomFixedHint = false; zoomFixedHintTimer = null; }, 6000);
  }

  // MOR-4451: the declared zoom floor in Hz — a few bins of the NARROWEST
  // span choice. Below it the radio cannot deliver more bins, and the wire
  // view may already be the clipped crop (never the native coverage) on
  // either grant contract, so the narrowest published choice is the honest
  // source. Shared by the CENTER and FIX zoom branches; 0 while unknown.
  function zoomFloorHz(choices: readonly number[] | undefined): number {
    const geometry = frameGeometry;
    const narrowestHz = choices?.length ? Math.min(...choices)
      : (geometry !== null ? geometry.view.endHz - geometry.view.startHz : 0);
    const binHz = geometry !== null && geometry.width > 0 && narrowestHz > 0
      ? narrowestHz / geometry.width : 0;
    return binHz > 0 ? ZOOM_FLOOR_BINS * binHz : 0;
  }

  // MOR-5509 S1 (design 3.10): zoom floor and ceiling are the selected
  // source's own facts (`scopeSourceCaps`: `minSpanHz` / `maxSpanHz`, or its
  // presets). An IQ source therefore zooms out past the radio's widest
  // preset, and zooms in only as far as it can render.
  let spanLimits = $derived.by((): ScopeSpanLimits => scopeSpanLimits(sourceCap,
    { choicesHz: sourceSpanChoices, binFloorHz: zoomFloorHz(sourceSpanChoices) }));

  function nudgeScopeZoom(factor: number): void {
    if (effectiveView.endHz <= effectiveView.startHz) return;
    if (isRadioOwnedWindow || panAnchorHz !== null) {
      // A manual crop zooms about its own centre inside the delivered data.
      // Automatic FIX zoom keeps following the carrier.
      const geometry = frameGeometry;
      if (!geometry || geometry.view.endHz <= geometry.view.startHz) return;
      const bounds = panAnchorHz === null ? geometry.view : panBounds;
      if (!bounds) return;
      const zoomed = zoomView(effectiveView, factor);
      const frequency = spectrumAuthority?.frequencyHz ?? displayFrequencyHz ?? viewCenterHz(effectiveView);
      const clipped = panView(zoomed, panAnchorHz === null ? frequency - viewCenterHz(zoomed) : 0, bounds);
      // MOR-4451: the declared floor binds FIX crops too — a crop narrower
      // than the floor recentres a floor-wide window on the same centre
      // (still clipped to the fixed edges). Reaching the floor is an exact
      // no-op: without it repeated ZOOM+ collapses the crop until float
      // rounding equalises both edges and ZOOM− sticks.
      let crop = clipped;
      const floorHz = spanLimits.floorHz;
      if (floorHz !== null && clipped.endHz - clipped.startHz < floorHz) {
        const centerHz = viewCenterHz(clipped);
        crop = panView({ startHz: centerHz - floorHz / 2, endHz: centerHz + floorHz / 2 }, 0, bounds);
      }
      const coversWindow = crop.startHz <= bounds.startHz && crop.endHz >= bounds.endHz;
      if (coversWindow && panAnchorHz !== null) {
        releasePan();
        scopeView.set('gesture', null);
        return;
      }
      // MOR-4387 (owner build-4): ZOOM− already AT the fixed edges changes
      // nothing — say so instead of reading as "ZOOM stopped working". The
      // hint fires before the exact no-op return below: it is the press's
      // only observable effect on a settled window.
      if (factor > 1 && coversWindow && requestedView === null) showZoomFixedHint();
      const nextCrop = coversWindow && explicitView === null ? null : crop;
      if (nextCrop === null ? requestedView === null : requestedView !== null
        && nextCrop.startHz === requestedView.startHz && nextCrop.endHz === requestedView.endHz) return;
      requestedView = nextCrop;
      // Preserve the negotiated preset (if any); only its display crop moves.
      scopeView.set('gesture', null);
      return;
    }
    // MOR-4387 + MOR-4392: zoom edits ONE state — the requested visible
    // width centred on the VFO. It drives the subscription (the server
    // picks the smallest covering preset) and the crop alike, so a press
    // inside one preset is a pure client crop with no radio write. The
    // chain reads the exact requested width, not the freq±span/2 view
    // reconstruction, so the floor/cap no-op is exact (1-ulp idempotence).
    const current = followGestureBaseHz(radioFrameWidthHz()) ?? effectiveView.endHz - effectiveView.startHz;
    let next = current * factor;
    // MOR-5509 S1: the floor and the widest preset (or the source's own
    // `maxSpanHz`) are the exact no-ops at both ends (1-ulp idempotence).
    const { floorHz, ceilingHz } = spanLimits;
    if (factor < 1) {
      if (floorHz !== null) next = Math.max(next, floorHz);
    } else if (ceilingHz !== null) next = Math.min(next, ceilingHz);
    if (next === current) return; // the floor / ceiling is a no-op
    requestedView = null;
    explicitView = null;
    requestFollowSpan(next);
    scopeView.set('gesture', null);
  }

  // Local brightness only — the radio REF command (0x27/0x19) shifts the
  // scope data that the IC-7610 sends over LAN, so applying refDb here
  // would double-shift. BRT is the frontend-only display adjustment.
  let refLevel = $derived(brtLevel);
  let waterfallRefLevel = $derived(autoFloorEnabled ? brtLevel + autoFloorRef : refLevel);

  // MOR-5509 S1 (design 3.10): a frame's levels TLV states its own scale —
  // `levelMax` is the byte value at the top of it — so the SDR's 0..160
  // bytes are no longer drawn against 0..80. The newest frame's value
  // (`frameLevelMax`) feeds both renderer option sets; the dB pair stays on
  // the frame for a later grid. Without a TLV the legacy guess per source
  // kind stays: 160 for audio FFT, 80 for the rest.
  let frameLevelMax = $state.raw<number | null>(null);
  // A zero maximum is a degenerate scale: zero stays at the floor, with a
  // one-byte rendering denominator so neither renderer divides by zero.
  let sampleAmplitudeMax = $derived(Math.max(1, frameLevelMax ?? (audioFft ? 160 : 80)));

  let spectrumOptions = $derived<SpectrumOptions>({
    ...defaultSpectrumOptions,
    ...spectrumColorRolesToOptions(resolvedColorRoles),
    spanHz: viewportSpanHz,
    sampleSpanHz: spanHz,
    coverage: audioFft ? undefined : displayGeometry?.coverage,
    // MOR-4451: the ONE hatch decision — the same projectScopeCoverage
    // ranges the DOM overlay renders (empty when the native is as wide as
    // the view, whatever the offset). The renderer paints only these; its
    // private outside-coverage fill is deleted, so coverage above feeds the
    // trace gap alone and can never hatch a second time.
    hatchRanges: coverageHatched.length > 0
      ? coverageHatched.map(({ start, end }) => ({ start, end }))
      : null,
    sampleOffset: audioFft && !audioProjection ? Math.floor((displayGeometry?.width ?? 0) / 2) : 0,
    sampleWindow: audioSampleWindow,
    sampleAmplitudeMax,
    audioTrace: audioFft,
    showRfOverlays: !audioFft,
    showTuneIndicator: !audioFft && tuneVisible,
    centerHz: panoramaViewportHz,
    panoramaShiftHz: viewportShiftHz,
    geometryKey: spectrumGeometryKey,
    tuneHz,
    passband: tuneVisible ? passbandEdges : null,
    adaptiveLevels,
    refLevel: adaptiveLevels ? waterfallRefLevel : refLevel,
    scopeMode: proportionalIndicator ? 1 : scopeMode,
  });

  let waterfallOptions = $derived<WaterfallOptions>({
    ...defaultWaterfallOptions,
    temporalSmoothing: enableSmooth,
    autoFloor: adaptiveLevels,
    spanHz: viewportSpanHz,
    sampleSpanHz: spanHz,
    coverage: audioFft ? undefined : displayGeometry?.coverage,
    sampleOffset: audioFft && !audioProjection ? Math.floor((displayGeometry?.width ?? 0) / 2) : 0,
    sampleWindow: audioSampleWindow,
    sampleAmplitudeMax,
    centerHz: panoramaViewportHz,
    panoramaShiftHz: viewportShiftHz,
    refLevel: waterfallRefLevel,
    colorScheme,
  });

  const DB_TICKS = [
    { position: 0, label: '0' },
    { position: 33, label: '-20' },
    { position: 67, label: '-40' },
    { position: 100, label: '-60' },
  ];

  let freqTicks = $derived(audioFft && spanHz > 0
    ? Array.from({ length: 5 }, (_, index) => ({
        position: index * 25,
        label: `${Number(((startFreq + spanHz * index / 4) / 1000).toFixed(2))} kHz`,
      }))
    : viewportSpanHz > 0 ? Array.from({ length: 5 }, (_, index) => ({
        position: index * 25,
        label: ((viewportStartFreq + viewportSpanHz * index / 4) / 1e6).toFixed(freqTickDecimals(viewportSpanHz / 4)),
      })) : []);

  // Passband overlay position derived from the same geometry as the spectrum renderer.
  let passbandOverlay = $derived(
    getPassbandGeometry(passbandEdges, viewportSpanHz, 100,
      proportionalIndicator ? tuneLinePct : undefined),
  );
  let pbWidthPct = $derived(passbandOverlay?.widthPx ?? 0);
  let pbLeftPct = $derived(passbandOverlay?.leftPx ?? 0);
  let pbResizePct = $derived(canResizeFromRightEdge(rxMode) ? passbandOverlay?.rightPx ?? 0 : pbLeftPct);

  // MOR-4387 owner build-4: the passband overlay blinked ~1 s during a
  // tuning burst and across a ZOOM preset switch. The overlay renders only
  // while `tuneVisible && spanHz > 0 && pbWidthPct > 0`, each of which
  // gates on a chain of derived facts (authority mode/width/shift, the
  // managed passband tuple state, the viewport containment). This JSON
  // diagnostic attribute is the one place the whole gate chain is
  // observable per frame — the panorama passband-hold spec samples it on
  // every animation frame to pin WHICH gate drops instead of guessing.
  // Same diagnostic family as `data-passband-state` /
  // `data-scope-subscription` on the panel root below.
  let passbandGatesJson = $derived(JSON.stringify({
    tuneVisible,
    confirmed: confirmedPassband,
    freqHz: tuneFrequencyHz,
    viewStartHz: viewportStartFreq,
    viewEndHz: viewportEndFreq,
    inView: !proportionalIndicator
      || (tuneFrequencyHz !== null && frequencyInView(tuneFrequencyHz)),
    proportional: proportionalIndicator,
    mode: spectrumAuthority?.mode ?? null,
    widthHz: spectrumAuthority?.filterWidthHz ?? null,
    shiftHz: spectrumAuthority?.ifShiftHz ?? null,
    tuple: displayTuple !== null,
    tupleState: managed ? scopeRegion?.passband.state ?? 'unavailable' : 'legacy',
    tupleFrameMode: displayTuple?.frameMode ?? null,
    tupleReason: (() => {
      const passband = managed ? scopeRegion?.passband : undefined;
      return passband?.state === 'unknown' ? passband.reason : null;
    })(),
    tupleStale: displayStale,
    passbandHz,
    spanPositive: spanHz > 0,
    overlay: tuneVisible && spanHz > 0 && pbWidthPct > 0,
  } satisfies ScopePassbandDiagnostics));

  function readAuthority(): SpectrumAuthority | null {
    return audioFft ? null : toSpectrumAuthority(runtime.state, runtime.caps);
  }

  function completeGestureAuthority(requireRule: boolean): SpectrumAuthority | null {
    const current = readAuthority();
    if (scopeGestureBlocked || (managed && scopeRegion?.passband.state !== 'current')) return null;
    if (!current || current.frequencyHz === null || current.mode === null
      || current.filterWidthHz === null || readPassbandShift(current) === null
      || (requireRule && current.rule === null)) return null;
    return current;
  }

  // MOR-1497: plain drag-to-pan only moves frequency — it must not be gated
  // on passband fields (mode/filterWidthHz/ifShiftHz) it never reads. On
  // Icom radios ifShiftHz is structurally unobservable (no IF-shift command,
  // PBT-only), so completeGestureAuthority(false) returned null forever and
  // silently disabled the drag gesture while the grab cursor kept implying
  // it worked. Passband-resize (handlePassbandResizeStart) keeps the full
  // gate — it genuinely needs mode/filterWidthHz/ifShiftHz/rule.
  function completeFrequencyAuthority(): SpectrumAuthority | null {
    const current = readAuthority();
    return current && current.frequencyHz !== null ? current : null;
  }

  function readSampleGeometry(element: HTMLElement, heldPan = false): SampleGeometry | null {
    if (scopeGestureBlocked && !heldPan) return null;
    const { width } = element.getBoundingClientRect();
    if (!Number.isFinite(width) || width <= 0 || !Number.isFinite(startFreq)
      || !Number.isFinite(endFreq) || endFreq <= startFreq
      || !Number.isSafeInteger(frameScopeMode)) return null;
    return Object.freeze({
      frameMode: frameScopeMode,
      startFreq,
      endFreq,
      elementWidth: width,
    });
  }

  function captureStillCurrent(capture: ResizeCapture, element: HTMLElement): boolean {
    const current = readAuthority();
    const geometry = readSampleGeometry(element);
    return current !== null && sameResizeAuthority(capture, current)
      && geometry?.frameMode === capture.geometry.frameMode
      && geometry.startFreq === capture.geometry.startFreq
      && geometry.endFreq === capture.geometry.endFreq
      && geometry.elementWidth === capture.geometry.elementWidth
      && capture.view.startHz === viewportStartFreq
      && capture.view.endHz === viewportEndFreq
      && capture.carrierPx === (proportionalIndicator
        ? (current.frequencyHz! - viewportStartFreq) / viewportSpanHz * geometry.elementWidth
        : geometry.elementWidth / 2);
  }

  /**
   * Resizing depends on the active receiver/filter, its passband geometry,
   * and the mode/DATA-specific width rule. Twin PBT can change the edges
   * even when its average stays fixed.
   */
  function sameResizeAuthority(capture: ResizeCapture, current: SpectrumAuthority): boolean {
    const captured = capture.authority;
    return current.providerGeneration === captured.providerGeneration
      && current.receiver === captured.receiver
      && current.frequencyHz === captured.frequencyHz
      && current.mode === captured.mode
      && current.filter === captured.filter
      && current.filterWidthHz === captured.filterWidthHz
      && current.ifShiftHz === captured.ifShiftHz
      && readPassbandShift(current)?.kind === capture.shift.kind
      && (capture.shift.kind !== 'twin-pbt'
        || (current.pbtInnerHz === captured.pbtInnerHz && current.pbtOuterHz === captured.pbtOuterHz))
      && current.dataMode === captured.dataMode
      && JSON.stringify(current.rule) === JSON.stringify(captured.rule);
  }

  // MOR-1497: freq-only counterpart of captureStillCurrent for plain
  // drag-to-pan. The full digest includes passband fields (mode/
  // filterWidthHz/ifShiftHz/rule/scopeControls/...) the pan gesture never
  // reads, so re-checking it would spuriously abort a completed pan whenever
  // any of those unrelated fields changed mid-drag. Re-check only the
  // identity/geometry the gesture actually depends on.
  function captureFrequencyStillCurrent(capture: GestureCapture, element: HTMLElement): boolean {
    const current = readAuthority();
    // MOR-5192: a pan already under way continues through the short frame gap
    // the panel holds its picture through (MOR-5086). Its maths read only the
    // values captured at pointerdown.
    const geometry = readSampleGeometry(element, dragging && scopeWaiting);
    const ownReadback = current !== null && current.frequencyHz !== null
      && isTuningBurstObservation(current.receiver, current.frequencyHz);
    return current?.providerGeneration === capture.authority.providerGeneration
      && current.receiver === capture.authority.receiver
      && (current.frequencyHz === capture.authority.frequencyHz
        || (current.frequencyHz !== null && isTuningBurstObservation(current.receiver, current.frequencyHz)))
      && geometry?.frameMode === capture.geometry.frameMode
      && (ownReadback
        ? geometry.endFreq - geometry.startFreq === capture.geometry.endFreq - capture.geometry.startFreq
        : geometry.startFreq === capture.geometry.startFreq && geometry.endFreq === capture.geometry.endFreq)
      && geometry.elementWidth === capture.geometry.elementWidth
      && capture.requestedView === requestedView;
  }

  function handlePassbandResizeStart(event: PointerEvent): void {
    if (!waterfallContent) return;
    const accepted = completeGestureAuthority(true);
    const geometry = readSampleGeometry(waterfallContent);
    const shift = readPassbandShift(accepted);
    if (!accepted || !accepted.rule || !geometry || !shift
      || !canResizePassbandInMode(accepted.mode!)) return;
    if (!frequencyInView(accepted.frequencyHz!)) return;
    const rect = waterfallContent.getBoundingClientRect();
    event.preventDefault();
    event.stopPropagation();
    resizeCandidate = null;
    resizeCapture = Object.freeze({
      view: { startHz: viewportStartFreq, endHz: viewportEndFreq },
      carrierPx: proportionalIndicator
        ? (accepted.frequencyHz! - viewportStartFreq) / viewportSpanHz * geometry.elementWidth
        : geometry.elementWidth / 2,
      pointerId: event.pointerId,
      startX: event.clientX,
      elementLeft: rect.left,
      authority: accepted,
      geometry,
      shift,
    });
    (event.currentTarget as HTMLElement | null)?.setPointerCapture?.(event.pointerId);
  }

  function handleResizeMove(event: PointerEvent): void {
    const capture = resizeCapture;
    if (!capture || capture.pointerId !== event.pointerId) return;
    const { authority, geometry } = capture;
    const span = capture.view.endHz - capture.view.startHz;
    const hzPerPx = span / geometry.elementWidth;
    const mode = authority.mode!;
    const modeName = mode.trim().toUpperCase();
    const shift = capture.shift;
    const fromRightEdge = canResizeFromRightEdge(mode);
    const unequalPbt = shift.kind === 'twin-pbt' && shift.innerHz !== shift.outerHz;
    const pointerDeltaHz = (event.clientX - capture.startX) * hzPerPx;
    let widthHz: number | null;
    if (unequalPbt && fromRightEdge && modeName !== 'USB' && modeName !== 'DATA-U') {
      // With no shift the rule turns an edge distance into a width change: twice the distance in centred modes.
      widthHz = authority.filterWidthHz! + (getFilterWidthFromRightEdgeHz(mode, 0, pointerDeltaHz) ?? 0);
    } else {
      const sampleX = Math.max(0, Math.min(geometry.elementWidth, event.clientX - capture.elementLeft));
      const carrierX = capture.carrierPx ?? geometry.elementWidth / 2;
      // The smaller audio shift bounds the outer edge of the overlap on either side of the dial.
      const audioShiftHz = shift.kind === 'twin-pbt' ? Math.min(shift.innerHz, shift.outerHz)
        : shift.kind === 'if-shift' ? shift.hz : 0;
      const capturedEdges = unequalPbt || !fromRightEdge ? getPassbandEdgesHz(mode, authority.filterWidthHz, shift) : null;
      const edgeHz = capturedEdges ? (fromRightEdge ? capturedEdges.highHz : capturedEdges.lowHz) + pointerDeltaHz
        : (sampleX - carrierX) * hzPerPx;
      const width = fromRightEdge ? getFilterWidthFromRightEdgeHz(mode, audioShiftHz, edgeHz)
        : getFilterWidthFromLeftEdgeHz(mode, audioShiftHz, edgeHz);
      widthHz = width !== null && fromRightEdge ? clampFilterWidth(width, authority.rule!.maxHz) : width;
    }
    const snapped = widthHz === null ? null : snapSpectrumFilterWidth(widthHz, authority.rule);
    resizeCandidate = snapped !== null && snapped !== authority.filterWidthHz ? snapped : null;
  }

  function handleResizeEnd(event: PointerEvent): void {
    const capture = resizeCapture;
    if (!capture || capture.pointerId !== event.pointerId || !waterfallContent) return;
    const candidate = resizeCandidate;
    const stable = completeGestureAuthority(true) !== null && captureStillCurrent(capture, waterfallContent);
    resizeCapture = null;
    resizeCandidate = null;
    if (!stable || candidate === null || candidate === capture.authority.filterWidthHz) return;
    filterHandlers.onFilterWidthCommit(
      candidate,
      capture.authority.receiver,
      capture.authority.providerGeneration,
    );
  }

  function handleResizeCancel(event: PointerEvent): void {
    if (!resizeCapture || resizeCapture.pointerId !== event.pointerId) return;
    resizeCapture = null;
    resizeCandidate = null;
  }

  function acquireScopeDemand(): void {
    if (managed || scopeLease) return;
    scopeLease = audioFft
      ? presentationResources.acquire('audio-fft', 'SpectrumPanel')
      : runtime.acquireHardwareScope('SpectrumPanel');
  }

  function releaseScopeDemand(): void {
    const lease = scopeLease;
    scopeLease = null;
    if (lease?.resource === 'audio-fft') presentationResources.release(lease);
    else if (lease) runtime.releaseHardwareScope(lease);
  }

  function setScopeDemand(enabled: boolean): void {
    if (scopeDemandOn === enabled) return;
    scopeDemandOn = enabled;
    if (managed) {
      if (!enabled) clearSample();
      onScopeDemandChange?.(enabled);
      return;
    }
    if (enabled) acquireScopeDemand();
    else releaseScopeDemand();
  }

  // --- Click-to-tune ---
  function snapFrequency(raw: number): number | null {
    const step = getTuningStep();
    if (!Number.isFinite(raw) || !Number.isSafeInteger(step) || step <= 0) return null;
    const candidate = Math.round(raw / step) * step;
    return Number.isSafeInteger(candidate) && candidate > 0 ? candidate : null;
  }

  function handleTune(hz: number): void {
    if (scopeGestureBlocked) return;
    const current = readAuthority();
    const frequency = snapFrequency(Math.round(hz));
    if (current?.frequencyHz === null || current?.frequencyHz === undefined || frequency === null) return;
    vfoHandlers.onFreqChange(frequency, current.receiver);
  }

  // A click on the spectrum or the waterfall names a position on the picture,
  // so it needs pixels of the current grant that are still fresh. A DX spot
  // carries its own frequency and calls handleTune directly.
  function handlePictureTune(hz: number): void {
    if (pictureIsCurrent) handleTune(hz);
  }

  // The canvas reports a tap at the release. Like a click on the spectrum, it
  // belongs to the receiver of the press: another or an unknown one gets nothing.
  function handleWaterfallTap(hz: number): void {
    if (dragCapture !== null && dragCapture.authority.receiver === readAuthority()?.receiver) handlePictureTune(hz);
  }

  // --- Wheel tuning and local pan ---
  let wheel = idleWheel;
  let wheelOrigin: HTMLElement | null = null;
  let wheelIdentity = '';

  function wheelKey(current: SpectrumAuthority | null): string {
    return JSON.stringify([selectedScopeId, current?.providerGeneration, current?.receiver,
      runtime.controlSession.epoch, current?.mode, scopeMode]);
  }

  function dropWheel(time = wheel.time): void {
    wheel = { ...idleWheel, phase: 'drop', time };
  }

  let wheelContext = $derived(wheelKey(spectrumAuthority));
  $effect.pre(() => {
    const key = wheelContext;
    if (wheelOrigin && key !== wheelIdentity) dropWheel();
    untrack(releasePan);
  });

  function panPlot(dx: number, width: number, receiver: 0 | 1, frequencyHz: number): void {
    const bounds = panBounds;
    if (!dx || width <= 0 || !bounds || !scopeConnected || !scopeDemandOn || frameGeometry?.receiver !== receiver) return;
    const view = panAnchorHz !== null && requestedView ? requestedView : effectiveView;
    const span = viewSpanHz(view);
    if (span <= 0 || span >= viewSpanHz(bounds)) return;
    if ((followRequestTracked && !followSettled)
      || getPendingFrequencyHz(receiver) !== null || getTuningBurstFrequencyHz(receiver) !== null
      || (panoramaActive && panoramaCenter.settling(performance.now()))) return;
    const next = panView(view, dx * span / width, bounds);
    // A crop may start outside the covered data; the clamp must not move it against the gesture.
    if (Math.sign(next.startHz - view.startHz) !== Math.sign(dx)) return;
    requestedView = next;
    panAnchorHz = frequencyHz;
  }

  function wheelPlot(target: EventTarget | null): HTMLElement | null {
    if (!(target instanceof Element) || target.closest('button, select, input, a, [role="dialog"]')) return null;
    if (spectrumArea?.contains(target)) return spectrumArea;
    if (waterfallContent?.contains(target)) return waterfallContent;
    return null;
  }

  function captureWheel(event: WheelEvent): void {
    const packet = wheelPacket(event);
    if (!packet) return;
    const plot = wheelPlot(event.target);
    if (startsWheelSequence(wheel, packet.time)) {
      wheel = idleWheel;
      wheelOrigin = plot;
      wheelIdentity = plot ? wheelKey(spectrumAuthority) : '';
    }
    if (!plot || plot !== wheelOrigin || wheel.phase === 'drop'
      || event.buttons !== 0 || dragCapture || resizeCapture || splitCapture) {
      dropWheel(packet.time);
    }
  }

  function handleWheel(event: WheelEvent): void {
    const packet = wheelPacket(event);
    if (!packet || !wheelOrigin || event.currentTarget !== wheelOrigin || wheel.phase === 'drop') return;
    const rect = wheelOrigin.getBoundingClientRect();
    const current = readAuthority();
    if (wheelKey(current) !== wheelIdentity || (rect.width > 0 && rect.height > 0
      && (event.clientX < rect.left || event.clientX >= rect.right
        || event.clientY < rect.top || event.clientY >= rect.bottom))) {
      dropWheel(packet.time);
      return;
    }
    if (event.cancelable) event.preventDefault();
    wheel = advanceWheel(wheel, packet);
    if ((!wheel.step && wheel.phase !== 'x') || scopeGestureBlocked || current?.frequencyHz == null) return;
    const step = getTuningStep();
    if (!Number.isSafeInteger(step) || step <= 0) return;
    if (wheel.phase === 'x') return panPlot(packet.x, wheelOrigin.clientWidth, current.receiver, current.frequencyHz);
    const frequency = snapFrequency(current.frequencyHz + wheel.step * step);
    // MOR-1425 review B1: a fixed one-step relative gesture (like digit-tuning
    // wheel ticks), not an absolute target — keep the accumulate path.
    if (frequency !== null) vfoHandlers.onFreqChange(frequency, current.receiver, 'step');
  }

  $effect(() => {
    const plots = [spectrumArea, waterfallContent];
    const onBlur = () => dropWheel();
    const onVisibility = () => { if (document.hidden) dropWheel(); };
    window.addEventListener('wheel', captureWheel, { capture: true, passive: true });
    window.addEventListener('blur', onBlur);
    document.addEventListener('visibilitychange', onVisibility);
    for (const plot of plots) plot?.addEventListener('wheel', handleWheel, { passive: false });
    return () => {
      window.removeEventListener('wheel', captureWheel, true);
      window.removeEventListener('blur', onBlur);
      document.removeEventListener('visibilitychange', onVisibility);
      for (const plot of plots) plot?.removeEventListener('wheel', handleWheel);
    };
  });

  // --- Drag-to-pan (grab and slide the spectrum window) ---
  function handleDragStart(event: PointerEvent): void {
    if (event.button !== 0 || resizeCapture) return;
    // Interactive controls and the band-plan popup dialog stay inert: a
    // press inside them must neither pan nor resolve as a click-to-tune.
    if (event.target instanceof Element
      && event.target.closest('button, select, input, [role="dialog"]')) return;
    const surface = event.currentTarget as HTMLElement | null;
    const accepted = completeFrequencyAuthority();
    const geometry = surface ? readSampleGeometry(surface) : null;
    if (!surface || !accepted || !geometry) return;
    const rect = surface.getBoundingClientRect();
    dragSurface = surface;
    dragCandidate = null;
    dragging = false;
    dragCapture = Object.freeze({
      view: { startHz: viewportStartFreq, endHz: viewportEndFreq },
      requestedView,
      pointerId: event.pointerId,
      startX: event.clientX,
      elementLeft: rect.left,
      authority: accepted,
      geometry,
    });
    endTuningHold();
    releaseTuningHold = holdTuningGesture(accepted.receiver);
  }

  const DRAG_THRESHOLD_PX = 5;

  function clearDragPreview(): void {
    gestureCandidateHz = null;
    scopeView.set('gesture', null);
  }

  // MOR-4256 retirement rules on the View leg: a gesture whose captured
  // identity/geometry no longer matches publishes nothing (the same check
  // the release commit applies).
  $effect(() => {
    const capture = dragCapture;
    if (capture === null || gestureCandidateHz === null) return;
    const authority = spectrumAuthority;
    const geometry = frameGeometry;
    if (authority?.providerGeneration !== capture.authority.providerGeneration
      || authority.receiver !== capture.authority.receiver
      || authority.frequencyHz !== capture.authority.frequencyHz
      || geometry?.mode !== capture.geometry.frameMode
      || geometry?.view.startHz !== capture.geometry.startFreq
      || geometry?.view.endHz !== capture.geometry.endFreq) clearDragPreview();
  });

  function handleDragMove(event: PointerEvent): void {
    const capture = dragCapture;
    if (!capture || capture.pointerId !== event.pointerId) return;
    // MOR-4256: a gesture whose captured identity/geometry (element width
    // included) no longer matches publishes nothing — the same check the
    // release commit applies.
    if (dragSurface !== null && !captureFrequencyStillCurrent(capture, dragSurface)) {
      clearDragPreview();
      return;
    }
    const dx = event.clientX - capture.startX;
    if (!dragging) {
      if (Math.abs(dx) < DRAG_THRESHOLD_PX) return;
      dragging = true;
      dragSurface?.setPointerCapture?.(event.pointerId);
    }
    const hzPerPx = (capture.view ? capture.view.endHz - capture.view.startHz
      : capture.geometry.endFreq - capture.geometry.startFreq)
      / capture.geometry.elementWidth;
    const deltaHz = -dx * hzPerPx;
    const candidate = snapFrequency(Math.round(capture.authority.frequencyHz! + deltaHz));
    dragCandidate = candidate !== capture.authority.frequencyHz ? candidate : null;
    // One View update per move: the gesture leg pans the confirmed window
    // to the SNAPPED candidate (MOR-4256) and the candidate Hz leads the
    // FIX marker.
    const changed = dragCandidate !== null || gestureCandidateHz !== null;
    gestureCandidateHz = dragCandidate;
    if (changed && candidate !== null) vfoHandlers.onFreqChange(candidate, capture.authority.receiver, 'drag');
    if (!useProducerView && (panoramaActive || panAnchorHz !== null || (isRadioOwnedWindow && requestedView !== null))) {
      const base = capture.view ?? untrack(() => scopeView.confirmed);
      const origin = isRadioOwnedWindow && panAnchorHz === null ? viewCenterHz(base) : capture.authority.frequencyHz!;
      const bounds = panAnchorHz !== null ? panBounds ?? undefined : isRadioOwnedWindow ? frameGeometry?.view : undefined;
      scopeView.set('gesture', dragCandidate !== null && base.endHz > base.startHz
        ? panView(base, dragCandidate - origin, bounds) : base);
    }
  }

  function handleDragEnd(event: PointerEvent): void {
    const capture = dragCapture;
    if (!capture || capture.pointerId !== event.pointerId || !dragSurface) return;
    const candidate = dragCandidate;
    const stable = captureFrequencyStillCurrent(capture, dragSurface);
    endTuningHold();
    // MOR-2464 click-to-tune: a release that never crossed the drag
    // threshold on the spectrum area is a click. The upper canvas has no
    // tap recognizer of its own (unlike WaterfallCanvas, whose gesture
    // already tunes exactly once — hence the surface check), so the click
    // resolves here through the same release-driven path: map the release
    // point through the CURRENT visual viewport (the animated panorama
    // window; the fixed sample window in FIX) into the actual radio
    // command via handleTune. An above-threshold release is a pan and
    // must never also tune, and the browser's follow-up native click
    // event has no listener, so one physical click emits one command.
    const clickTune = !dragging && candidate === null && stable && dragSurface === spectrumArea;
    const clickView = capture.view;
    dragging = false;
    dragCapture = null;
    dragSurface = null;
    dragCandidate = null;
    // The pending set_freq leg (or the confirmed frequency) takes over the
    // viewport from here; the preview belongs to the gesture only.
    clearDragPreview();
    if (clickTune) {
      const fraction = Math.min(1, Math.max(0,
        (event.clientX - capture.elementLeft) / capture.geometry.elementWidth));
      handlePictureTune(clickView ? clickView.startHz + fraction * (clickView.endHz - clickView.startHz)
        : viewportStartFreq + fraction * viewportSpanHz);
      return;
    }
    if (!stable || candidate === null || candidate === capture.authority.frequencyHz) return;
    vfoHandlers.onFreqChange(candidate, capture.authority.receiver);
  }

  function handleDragCancel(event: PointerEvent): void {
    if (!dragCapture || dragCapture.pointerId !== event.pointerId) return;
    endTuningHold();
    dragging = false;
    dragCapture = null;
    dragSurface = null;
    dragCandidate = null;
    clearDragPreview();
  }

  // The waterfall canvas's own tap recognizer captures the pointer on
  // pointerdown; when the drag crosses its threshold the panel re-captures
  // the pointer on the drag surface and the canvas's `lostpointercapture`
  // BUBBLES through this handler. That transfer is not a loss — cancel
  // only when the capture the drag itself took on its surface is revoked.
  function handleDragLostCapture(event: PointerEvent): void {
    if (event.target !== dragSurface) return;
    handleDragCancel(event);
  }

  let samplePlaneLive = false;
  let paintedSlot: string | null = null;
  let sampleIdentity = $state(0);
  let scopeError = $state<string | null>(null);
  let cachedWhileOff = false;
  let acceptScopeFrame: ((frame: ScopeFrame, slotKey: string) => void) | null = null;

  function cancelScopeGestures(): void {
    endTuningHold();
    resizeCapture = null;
    resizeCandidate = null;
    dragCapture = null;
    dragSurface = null;
    dragCandidate = null;
    clearDragPreview();
    dragging = false;
  }

  function clearSample(): void {
    const hadSample = samplePlaneLive;
    samplePlaneLive = false;
    cancelScopeGestures();
    dxSpots = [];
    if (hadSample) spectrumPush = null;
  }

  function retirePanorama(options?: { repaint?: boolean }): void {
    if (paintedSlot === null) return;
    paintedSlot = null;
    frameLevelMax = null;
    clearSample();
    waterfallClear?.(options);
    sampleIdentity += 1;
  }

  $effect(() => {
    if (!scopeTraceVisible) untrack(clearSample);
    // A pan under way survives the wait; a press not yet panned and a resize do not.
    else if (scopeWaiting) untrack(() => { if (!dragging) cancelScopeGestures(); });
  });

  $effect(() => { if (managed) scopeDemandOn = scopeDemanded; });
  $effect(() => { if (!scopeDemandOn && traceStatus === 'recording') trace?.stop('source_changed'); });
  $effect(() => {
    if (traceStatus !== 'recording') return;
    const selected = selectedTraceIdentity();
    const initial = traceSelection;
    if (!initial) return;
    if (selected.selectedSource !== initial.selectedSource
      || selected.providerGeneration !== initial.providerGeneration
      || selected.activeReceiver !== initial.activeReceiver
      || selected.managed !== initial.managed
      || (selected.projectionSource !== null && selected.projectionSource !== initial.projectionSource)
      || (selected.projectionReceiver !== null && selected.projectionReceiver !== initial.projectionReceiver)) {
      trace?.stop('source_changed');
    }
  });
  // MOR-4270: ONE frame path for every mount — managed and raw alike.
  // Pixels flow from the shared stream sink straight into the renderer
  // pushes; the geometry store drives overlays. The managed-vs-raw dual
  // delivery is gone: a managed mount simply does not own the demand lease.
  $effect(() => {
    const sourceIsAudio = audioFft;
    const sourceIsManaged = managed;
    return untrack(() => {
      fullscreen = false;
      retirePanorama();
      clearSample();
      // MOR-5865: the source boundary — an audio frame's axis stops here.
      audioProjection = null;
      if (sourceIsAudio) runtime.scope.registerPresentationDriver(presentationResources);
      const scopeStream = runtime.scope.stream(sourceIsAudio ? 'audio_fft' : 'hardware');
      const stopError = scopeStream.error.subscribe(error => { scopeError = error; });
      const stopGrant = scopeStream.granted.subscribe((grant) => {
        frameGrant = grant;
        const epoch = runtime.scope.connectionEpoch;
        if (grant?.requestState === 'settled' && grant.requestSeq !== undefined
          && (settledGrant[`${grant.sourceId}:${grant.receiver}`]?.epoch !== epoch
            || grant.requestSeq > settledGrant[`${grant.sourceId}:${grant.receiver}`]!.seq)) {
          settledGrant = { ...settledGrant, [`${grant.sourceId}:${grant.receiver}`]: { epoch, seq: grant.requestSeq } };
        }
      });
      const stopGeometry = scopeStream.geometry.subscribe((geometry) => {
        frameGeometry = geometry;
        selectedSlot = scopeStream.selectedSlot;
      });
      const stopPanorama = scopeStream.panorama.subscribe(states => untrack(() => {
        const selectedPhase = selectedSlot === null ? undefined : states.get(selectedSlot)?.phase;
        if (selectedPhase === 'waiting') {
          heldViewport ??= { centerHz: panoramaViewportHz, spanHz: viewportSpanHz };
        } else heldViewport = null;
        panorama = states;
        const phase = paintedSlot === null ? undefined : states.get(paintedSlot)?.phase;
        if (phase === undefined) retirePanorama();
        // Hidden history can reset its rows without painting the empty canvas.
        else if (phase === 'stalled') retirePanorama({ repaint: !waterfallHidden });
      }));
      cachedWhileOff = false;
      const acceptFrame = (frame: ScopeFrame, slotKey: string) => {
        const geometry = frameGeometry;
        if (geometry === null) return;
        // MOR-5865: the audio projection belongs to the frame in hand — the
        // facts as they were when its bins arrived, never the latest control
        // state, so a retune does not relabel a retained bin.
        if (audioFft) audioProjection = audioScopeProjection(geometry, runtime.state, runtime.caps, frame);
        // Follow the qualified display slot (the geometry's own slot).
        if (slotKey !== scopeSlotKey(geometry.sourceId, geometry.receiver)) return;
        // MOR-4532: a frame after a settled grant is the settled geometry
        // (the grant is re-sent before the frame that settles it).
        const target = `${geometry.sourceId}:${geometry.receiver}`;
        const grant = settledGrant[target], shown = settledFollow[target];
        if (grant !== undefined && (shown === undefined || shown.epoch !== grant.epoch || shown.seq < grant.seq)) {
          settledFollow = { ...settledFollow, [target]: grant };
        }
        if (geometry.outOfRange && !geometry.hasPixels) return;
        if (!scopeDemandOn) { cachedWhileOff = true; return; }
        const traceStart = trace?.status === 'recording' ? performance.now() : 0;
        if (traceStart && (sourceIsAudio ? 'audio_fft' : 'hardware') !== traceSource) trace?.stop('source_changed');
        const token = trace?.tokenForFrame(frame) ?? null;
        const pixels = frame.pixels;
        if (paintedSlot !== null && paintedSlot !== slotKey) retirePanorama();
        if (pixels === null) { clearSample(); return; }
        paintedSlot = slotKey;
        samplePlaneLive = true;
        // MOR-5509 S1: the frame's own level scale reaches both renderer option sets above.
        if (frame.levels !== undefined && frameLevelMax !== frame.levels.levelMax) frameLevelMax = frame.levels.levelMax;
        // MOR-3158: a TX-frozen SDR source adds no waterfall row — the
        // panorama holds its last pre-transmit image under the TX marker;
        // only the paint is withheld.
        // MOR-4383: the delivery carries the frame identity so the renderer
        // paints one row group per NEW frame (registration replays dedupe).
        // Field names come straight from the ScopeFrame contract.
        const identity: WaterfallFrameIdentity = {
          slot: slotKey, seq: frame.seq, epoch: frame.epoch, sentAtMs: frame.sentAtMs ?? Date.now(),
        };
        spectrumPush?.(pixels, token, identity.sentAtMs ?? undefined);
        if (!sdrTxFrozen) waterfallPush?.(pixels, waterfallOptions, token, identity);
        else trace?.record('waterfall_suppressed', token, 0, true);
        if (traceStart) trace?.record('fanout', token, performance.now() - traceStart);
      };
      acceptScopeFrame = acceptFrame;
      const stopFrames = scopeStream.subscribe(acceptFrame);
      if (!sourceIsManaged && scopeDemandOn) acquireScopeDemand();
      const unsubDx = sourceIsAudio ? () => {} : runtime.subscribeDx((msg) => {
        if (managedUnavailable) return;
        if (msg.type === 'dx_spot') {
          const spot = (msg as unknown as { spot: DxSpot }).spot;
          if (spot) dxSpots = [...dxSpots.slice(-49), spot];
        } else if (msg.type === 'dx_spots') {
          const list = (msg as unknown as { spots: DxSpot[] }).spots;
          if (Array.isArray(list)) dxSpots = list.slice(-50);
        }
      });
      return () => {
        acceptScopeFrame = null;
        cachedWhileOff = false;
        stopError();
        stopGeometry();
        stopPanorama();
        stopGrant();
        stopFrames();
        unsubDx();
        releaseScopeDemand();
        // The scheduler belongs to the component, not this effect: cancel
        // the pending frame so a rerun (audioFft/managed transition) starts
        // clean, but keep it usable — later CENTER retargets must still
        // receive animation ticks. dispose() is reserved for destruction.
        panoramaScheduler.cancel();
      };
    });
  });
  $effect(() => {
    if (!scopeDemandOn) return;
    untrack(() => {
      if (!cachedWhileOff) return;
      cachedWhileOff = false;
      const stream = runtime.scope.stream(audioFft ? 'audio_fft' : 'hardware');
      const slot = stream.selectedSlot;
      const frame = slot ? stream.latest(slot) : null;
      if (frame && slot && panorama.get(slot)?.phase === 'live' && frameGeometry?.freshness === 'fresh') {
        acceptScopeFrame?.(frame, slot);
      }
    });
  });
</script>

<svelte:window
  onpointermove={(e) => { handleResizeMove(e); handleDragMove(e); }}
  onpointerup={(e) => { handleResizeEnd(e); handleDragEnd(e); }}
  onpointercancel={(e) => { handleResizeCancel(e); handleDragCancel(e); }}
/>

<!--
  MOR-1456: `data-waterfall` + `tabindex="-1"` make this region a real,
  program-focusable landing spot for the "Go to Waterfall" (`g w`) keyboard
  shortcut (`panel-commands.ts`'s `focus_target` dispatch). Neither the
  spectrum `<canvas>` nor the waterfall `<canvas>` (`WaterfallCanvas.svelte`)
  is natively focusable, and `ScopeDisplaySurface.svelte` is a bare readout
  with ZERO focusable elements by construction (MOR-1069) — this panel root
  is the one stable anchor the shortcut can jump to. `tabindex="-1"` keeps it
  OUT of normal Tab order (it is a jump target, not a tab stop) — unlike the
  other `g <key>` targets, which land on a real form control that was already
  in the tab order.
-->
{#key `${audioFft}:${managed}`}
<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
<div
  class="spectrum-panel"
  class:audio-fft={audioFft}
  class:fullscreen
  data-waterfall
  data-scope-color-roles={JSON.stringify(resolvedColorRoles)}
  data-passband-state={managed ? scopeRegion?.passband?.state ?? 'unavailable' : 'legacy'}
  data-scope-subscription={JSON.stringify(scopeSubscriptionValue)}
  data-passband-resizable={canResizePassband}
  data-passband-gates={passbandGatesJson}
  data-filter-rule={spectrumAuthority?.rule?.kind ?? 'none'}
  tabindex="-1"
  style:--scope-tune-line={resolvedColorRoles.tuneLine}
  style:--scope-passband-fill={resolvedColorRoles.passbandFill}
  style:--scope-passband-edge={resolvedColorRoles.passbandEdge}
>
  <!-- MOR-3158: the SDR toolbar status wraps whatever indicator snippet the
       layout supplied (unchanged for every other source) and adds the
       source badge plus, when more than one source is advertised, the
       display-only source selector — mounted only for `scopeSource ===
       'sdr'` so hardware and audio-FFT sessions render unchanged. -->
  {#snippet sdrToolbarStatus()}
    {#if scopeStatusIndicator}{@render scopeStatusIndicator()}{/if}
    <ScopeSourceBadge source="sdr" sdr={sdrState} />
    <ScopeSourceSelector sources={[...sdrOtherSources, 'sdr']} active="sdr" />
  {/snippet}
  {#snippet panelScopeStatus()}
    {#if sdrSource}{@render sdrToolbarStatus()}
    {:else if scopeStatusIndicator}{@render scopeStatusIndicator()}{/if}
    {#if scopeError}
      <span class="scope-refusal" role="status" title={scopeError}>
        <StatusIndicator active color="amber" label={t('core.scope.viewRefused', { reason: scopeError })} />
      </span>
    {/if}
  {/snippet}
  <!-- MOR-6056 web part: the scope MESSAGES — the
       `.scope-disconnected-overlay` family, one definition. They render
       inside `.spectrum-area` in every mount but the phone's landscape one
       (`messageLayer`), where they come from the layer over the spectrum row
       (see `.scope-message-layer` in the styles). -->
  {#snippet scopeStatusMessage()}
    {#if scopeStatusOverlay === 'off'}
      <div class="scope-disconnected-overlay scope-demand-off-overlay">Scope viewer OFF</div>
    {:else if scopeStatusOverlay === 'hidden'}
      <div class="scope-disconnected-overlay scope-hidden" data-testid="scope-hidden-overlay">
        <span>{scopeHiddenMessage}</span>
        <button type="button" data-testid="scope-turn-on" title={controlTooltip('scopeTurnOn')} onpointerdown={(event) => event.stopPropagation()}
          onclick={() => runtime.scope.requestPanoramaEnable()}>{t(
            scopeHiddenCause === 'scope_paused' ? 'core.overlay.scopeResume' : 'core.overlay.scopeTurnOn',
          )}</button>
      </div>
    {:else if scopeStatusOverlay === 'no-source'}
      <div class="scope-disconnected-overlay" data-testid="scope-no-source-overlay">{t('core.overlay.scopeNoSource')}</div>
    {:else if scopeStatusOverlay === 'disconnected'}
      <div class="scope-disconnected-overlay">{t('core.overlay.scopeDisconnected')}</div>
    {:else if scopeStatusOverlay === 'sdr-frequency-unavailable'}
      <div class="scope-disconnected-overlay" role="status">{t(sdrPlacementMessages.frequencyOutOfRange)}</div>
    {:else if scopeStatusOverlay === 'sdr-retune-status'}
      <div class="scope-disconnected-overlay" role="status">{t(sdrPlacementMessages[sdrState?.retuneStatus ?? 'retuning'])}</div>
    {:else if scopeStatusOverlay === 'sdr-reason'}
      <div class="scope-disconnected-overlay" data-testid="scope-sdr-reason-overlay">{t(sdrReasonKey(sdrState?.reasonCode))}</div>
    {:else if scopeStatusOverlay === 'sdr-reconnecting'}
      <div class="scope-disconnected-overlay" data-testid="scope-sdr-reconnecting-overlay">{t('core.overlay.sdrReconnecting')}</div>
    {:else if scopeStatusOverlay === 'sdr-starting'}
      <div class="scope-disconnected-overlay" data-testid="scope-sdr-starting-overlay">{t('core.overlay.sdrStarting')}</div>
    {:else if scopeStatusOverlay === 'out-of-range'}
      <div class="scope-disconnected-overlay scope-out-of-range" data-testid="scope-out-of-range">
        <span>{t('core.overlay.scopeOutOfRange', {
          start: (startFreq / 1e6).toFixed(3), end: (endFreq / 1e6).toFixed(3),
        })}</span>
        <button type="button" title={controlTooltip('scopeSwitchToCtr')} onpointerdown={(event) => event.stopPropagation()}
          onclick={() => scopeHandlers.onModeChange(0)}>{t('core.overlay.scopeSwitchToCtr')}</button>
      </div>
    {/if}
  {/snippet}
  {#if traceCandidate}
    <div class="scope-trace-controls" aria-label="Scope render trace">
      <button type="button" title={controlTooltip('scopeTraceStart')} onclick={() => startTrace()} disabled={traceStatus === 'recording' || !scopeDemandOn || !scopeConnected}>Start trace</button>
      <button type="button" title={controlTooltip('scopeTraceStartTransition')} onclick={() => startTrace(true)} disabled={traceStatus === 'recording' || !scopeDemandOn || !scopeConnected}>Start transition trace</button>
      {#if traceStatus === 'recording'}<button type="button" title={controlTooltip('scopeTraceStop')} onclick={stopTrace}>Stop trace</button>{/if}
      {#if traceStatus === 'stopped' || traceStatus === 'overflow'}<button type="button" title={controlTooltip('scopeTraceDownload')} onclick={downloadTrace}>Download trace</button>{/if}
      <span role="status">{traceStatus}{trace?.reason ? ` (${trace.reason})` : ''}{traceError ? ` · ${traceError}` : ''}</span>
    </div>
  {/if}
  {#if audioFft}
    <div class="audio-source-label">
      <span>Audio FFT · AF</span>
      <button type="button" aria-label="Scope viewer" title={t('core.scope.more.live.hint')} aria-pressed={scopeDemandOn} onclick={() => setScopeDemand(!scopeDemandOn)}>
        Viewer {scopeDemandOn ? 'ON' : 'OFF'}
      </button>
    </div>
  <!-- MOR-2851: `hideToolbar` (portrait phone only) suppresses the toolbar
       for non-audio sources — the controls live in the phone's SCOPE chip
       tab instead. An audio-FFT source keeps its original no-toolbar
       branch. -->
  {:else if !hideToolbar}
    <SpectrumToolbar bind:enableAvg bind:enablePeakHold bind:enableSmooth bind:autoFloor bind:autoFloorRef {autoFloorEnabled} bind:brtLevel bind:colorScheme bind:fullscreen bind:showBandPlan bind:hiddenLayers bind:showEiBi {scopeDemandOn} onScopeDemandChange={setScopeDemand} {hideSourceControls} {hideScopeControls} {hideAutoStepToggle} {scopeControls} scopeStatusIndicator={sdrSource || scopeStatusIndicator || scopeError ? panelScopeStatus : undefined} />
  {/if}
  {#if (audioFft || hideToolbar) && scopeError}{@render panelScopeStatus()}{/if}
  <div
    class="spectrum-split-region"
    bind:this={splitRegion}
    bind:clientHeight={splitRegionHeight}
    style:grid-template-rows={splitRows}
  >
  <div class="spectrum-with-scales">
    <div class="db-scale">
      {#each audioFft ? [] : DB_TICKS as tick}
        <div class="tick" class:hidden={adaptiveLevels} style="top: {tick.position}%">{tick.label}</div>
      {/each}
    </div>
    <div class="spectrum-area" class:panning={dragging} class:draggable={canPan} bind:this={spectrumArea} bind:clientWidth={audioSpectrumWidth} bind:clientHeight={audioSpectrumHeight} use:scopeSubscriptionSurface={{
      stream: runtime.scope.stream(audioFft ? 'audio_fft' : 'hardware'),
      receiver: scopeSubscriptionValue.receiver, view: scopeSubscriptionValue.view, facts: spectrumFacts,
      requestSeq: scopeSubscriptionValue.requestSeq,
      revision: audioFft ? audioScopeFactsRevision(runtime.state, runtime.caps) : spectrumAuthority?.digest,
    }} onpointerdown={handleDragStart} onlostpointercapture={handleDragLostCapture} role="presentation">
      <!-- The waiting dot and the transmit overlay are not messages: they
           stay in the area in every mount. -->
      {#if scopeStatusOverlay === 'waiting'}
        <span class="scope-waiting-dot" role="status" aria-label={t('core.statusbar.indicator.scope', { state: 'waiting' })}
          title={controlTooltip('scopeWaiting')}></span>
      {:else if scopeStatusOverlay === 'transmitting'}
        <div class="scope-tx-overlay" data-testid="scope-tx-overlay">{t('core.overlay.scopeTransmitting')}</div>
      {/if}
      {#if !messageLayer}{@render scopeStatusMessage()}{/if}
      {#if !audioFft}<BandPlanOverlay startFreq={viewportStartFreq} endFreq={viewportEndFreq} visible={showBandPlan} {hiddenLayers} region={bandPlanRegion} />{/if}
      {#if scopeTraceVisible && scopeContentState !== 'out-of-range' && displayGeometry?.hasPixels !== false}
      {#key sampleIdentity}
      <div class="audio-clip-layer" data-testid="centre-audio-trace-clip" style:clip-path={centreAudioClip(centreSpectrumPolygon, audioSpectrumWidth)}>
      <SpectrumCanvas data={null} options={spectrumOptions} spanHz={viewportSpanHz} absoluteLabels={explicitView !== null || isRadioOwnedWindow || panAnchorHz !== null} {enableAvg} {enablePeakHold} trace={traceStatus === 'recording' ? trace : null} surface={spectrumSurface} onRegisterPush={(fn) => {
        spectrumPush = fn;
        const geometry = displayGeometry;
        const frame = geometry && scopeDemandOn && samplePlaneLive && (scopeWaiting || geometry.freshness === 'fresh')
          ? runtime.scope.stream(audioFft ? 'audio_fft' : 'hardware')
            .latest(scopeSlotKey(geometry.sourceId, geometry.receiver)) : null;
        if (frame?.pixels) fn(frame.pixels, null, frame.sentAtMs ?? Date.now());
      }} onRegisterSnapshot={(fn) => { spectrumSnapshot = fn; }} {colorScheme} {waterfallOptions} />
      </div>
      {#if centreSpectrumPolygon}
        <svg class="audio-outlines" viewBox="0 0 {audioSpectrumWidth} {audioSpectrumHeight}" preserveAspectRatio="none" aria-hidden="true">
          <polygon points="{centreSpectrumPolygon[0]},{audioSpectrumHeight} {centreSpectrumPolygon[1]},0 {centreSpectrumPolygon[2]},0 {centreSpectrumPolygon[3]},{audioSpectrumHeight}" />
        </svg>
      {/if}
      {/key}
      {/if}
      {#if scopeTraceVisible && scopeContentState !== 'out-of-range'}
      {#each coverageHatched as hatched (hatched.reason + hatched.start)}
        <div
          class="scope-hatch"
          data-reason={hatched.reason}
          title={hatchReasonText(hatched.reason)}
          style="left:{hatched.start * 100}%;width:{(hatched.end - hatched.start) * 100}%"
        ></div>
      {/each}
      {/if}
      {#if spectrumCenterReferenceVisible}
        <div class="tune-line" style="left:{tuneLinePct}%"></div>
      {/if}
      {#if scopePresetOptions.length > 0}
        <SpectrumZoomOverlay targets={scopeOverlay} pinnedView={explicitView}
          onZoom={nudgeScopeZoom} onPreset={applyScopePreset}
          onFollow={() => { const follow = followScopePreset(scopePresetOptions); if (follow) applyScopePreset(follow); }} />
      {/if}
      {#if tuneVisible && spanHz > 0 && pbWidthPct > 0 && canResizePassband}
        <button
          type="button"
          class="passband-resize-zone"
          class:active={resizeCapture !== null}
          style="left:{pbResizePct}%"
          onpointerdown={handlePassbandResizeStart}
          aria-label="Resize filter width"
          title={controlTooltip('filterEdgeDrag')}
        ></button>
      {/if}
    </div>
  </div>
  {#if freqTicks.length > 0}
    <div class="freq-axis">
      {#each freqTicks as tick}
        <div class="tick" style="left: {tick.position}%">{tick.label}</div>
      {/each}
    </div>
  {/if}
  <!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
  <div
    class="spectrum-split-separator"
    class:active={splitCapture !== null}
    role="separator"
    data-owns-arrows="vertical"
    aria-label="Resize spectrum and waterfall"
    title={controlTooltip('scopeSplit')}
    aria-orientation="horizontal"
    aria-valuemin={Math.round(splitBounds.min * 100)}
    aria-valuemax={Math.round(splitBounds.max * 100)}
    aria-valuenow={Math.round(renderedSplitRatio * 100)}
    tabindex="0"
    onpointerdown={handleSplitStart}
    onpointermove={handleSplitMove}
    onpointerup={(event) => releaseSplitCapture(event, true)}
    onpointercancel={(event) => releaseSplitCapture(event, false)}
    onlostpointercapture={handleSplitLostCapture}
    onkeydown={handleSplitKeydown}
    onwheel={isolateSplitWheel}
  ></div>
  <div class="waterfall-area">
    <div class="waterfall-scale"></div>
    <div class="waterfall-content" class:panning={dragging} class:draggable={canPan} bind:this={waterfallContent} bind:clientWidth={audioWaterfallWidth} bind:clientHeight={audioWaterfallHeight} onpointerdown={handleDragStart} onlostpointercapture={handleDragLostCapture} role="presentation">
      {#key runtime.state?.providerGeneration}
      <div class="waterfall-history" data-testid="centre-audio-waterfall-clip" style:clip-path={centreAudioClip(centreWaterfallPolygon, audioWaterfallWidth)} style:visibility={waterfallHidden ? 'hidden' : 'visible'} aria-hidden={waterfallHidden}>
        <WaterfallCanvas
          options={waterfallOptions}
          trace={traceStatus === 'recording' ? trace : null}
          waiting={scopeWaiting}
          onFreqClick={audioFft || scopeGestureBlocked || !pictureIsCurrent ? undefined : handleWaterfallTap}
          onRegisterClear={(fn) => { waterfallClear = fn; }}
          onRegisterSnapshot={(fn) => { waterfallSnapshot = fn; }}
          onRegisterPush={(fn) => {
            // MOR-4206: backlog handling is consolidated into the canvas's
            // latest-wins rAF pump — every delivery reaches the pump
            // unfiltered and replaces the pending frame, so one animation
            // frame paints only the latest delivery. No spacing-based
            // suppression sits upstream of the pump (review round 2: the
            // MOR-3471 freshness gate painted the FIRST frame of a fresh
            // registration or post-gap burst, defeating latest-wins). This
            // wiring is pinned by the 'consolidates backlog handling into
            // the rAF pump' case in SpectrumPanel.component.test.ts; the
            // delayed case of scope-hidden-delivery.characterization.component.test.ts
            // mirrors this registration. The registration replay below is a
            // canvas repaint of the current sample, not a delivery.
            waterfallPush = fn;
            const geometry = frameGeometry;
            const slot = geometry ? scopeSlotKey(geometry.sourceId, geometry.receiver) : null;
            const frame = slot !== null && scopeDemandOn && samplePlaneLive && geometry?.freshness === 'fresh' && !sdrTxFrozen
              ? runtime.scope.stream(audioFft ? 'audio_fft' : 'hardware').latest(slot) : null;
            if (slot !== null && frame?.pixels) fn(frame.pixels, waterfallOptions, null, {
              slot, seq: frame.seq, epoch: frame.epoch });
          }}
        />
        <!-- MOR-3158: the TX-frozen veil rides inside the history wrapper so
             it dims the painted rows without hiding the tune-line/passband
             overlays stacked above the canvas; it hides together with the
             history while the sample plane is unavailable. -->
        {#if sdrSource}<SdrTxFrozenIndicator active={sdrTxFrozen} />{/if}
      </div>
      {/key}
      {#if !audioFft}<DxOverlay spots={dxSpots} startFreq={viewportStartFreq} endFreq={viewportEndFreq} onTune={handleTune} />{/if}
      <!-- Tuning + passband indicator overlays the waterfall -->
      {#if tuneVisible && spanHz > 0}
        {#if pbWidthPct > 0}
          <div class="passband-overlay" style="left:{pbLeftPct}%;width:{pbWidthPct}%"></div>
          {#if canResizePassband}
            <button
              type="button"
              class="passband-resize-zone"
              class:active={resizeCapture !== null}
              style="left:{pbResizePct}%"
              onpointerdown={handlePassbandResizeStart}
              aria-label="Resize filter width"
              title={controlTooltip('filterEdgeDrag')}
            ></button>
          {/if}
        {/if}
      {/if}
      {#if tuneLineVisible}
        <div class="tune-line" style="left:{tuneLinePct}%"></div>
      {/if}
      <!-- MOR-3677: the Hz-less width chip — the spectrum's honest "why
           there is no passband marker", next to the overlay block and
           independent of it: no geometry, no shaded region, no full-width
           fill is ever drawn for these states. -->
      {#if passbandMarker !== null}
        <div
          class="passband-unknown"
          data-testid="passband-unknown"
          data-state={passbandMarker}
          title={passbandMarkerTitle}
        >{passbandMarkerText}</div>
      {/if}
      <!-- MOR-4387 (owner build-4): a ZOOM− that is a no-op at the fixed
           edges says why and offers the one-tap CTR return — the same
           reason the disabled SPAN keys carry in FIX. -->
      {#if zoomFixedHint && isSpanDisabledScope(scopeMode)}
        <div class="passband-unknown scope-zoom-hint" data-testid="zoom-fixed-hint" role="status">
          <span>{t('core.scope.spanWorksInCtr')}</span>
          <button
            type="button"
            data-testid="zoom-fixed-ctr"
            title={controlTooltip('scopeSwitchToCtr')}
            onclick={() => { zoomFixedHint = false; scopeHandlers.onModeChange(0); }}
          >{t('core.overlay.scopeSwitchToCtr')}</button>
        </div>
      {/if}
    </div>
  </div>
  {#if messageLayer}
    <div class="scope-message-layer" class:scope-message-painted={scopeMessageShown} bind:this={scopeMessageLayer}>{@render scopeStatusMessage()}</div>
  {/if}
  </div>
</div>

{#if !audioFft}<EiBiBrowser bind:visible={showEiBi} />{/if}
{/key}

<style>
  .scope-refusal { min-width: 0; max-width: 280px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .waterfall-history { position: absolute; inset: 0; }
  .scope-hatch {
    position: absolute;
    top: 0;
    bottom: 0;
    pointer-events: none;
  }
  .scope-hatch[data-reason="no pixels"] {
    background: repeating-linear-gradient(45deg, transparent 0 6px, rgba(255, 255, 255, 0.08) 6px 12px);
    border-inline: 1px dashed rgba(255, 255, 255, 0.25);
  }
  .audio-source-label { display: flex; align-items: center; justify-content: space-between; padding: 6px 12px; color: var(--text-muted); font-size: 12px; }
  .audio-fft :global(canvas) { cursor: default; }
  .spectrum-panel {
    /* MOR-6056 web part: the ONE value of the dB scale's width — read by
       the scale itself and by the message layer's two offsets, so the
       layer starts exactly where the spectrum part does at every width
       (the media rule at the end is the one place it changes). */
    --db-scale-w: 44px;
    position: relative;
    display: flex;
    flex-direction: column;
    width: 100%;
    height: 100%;
    background: var(--panel);
    border: 1px solid var(--panel-border);
    border-radius: var(--radius);
    overflow: hidden;
  }

  .spectrum-panel.fullscreen {
    position: fixed;
    inset: 0;
    top: var(--rp-chrome-top, 0px); /* MOR-3845 */
    height: auto;
    z-index: 100;
    border-radius: 0;
    border: none;
  }

  .spectrum-split-region {
    flex: 1 1 auto;
    min-height: 0;
    display: grid;
    overflow: hidden;
  }

  .spectrum-with-scales {
    grid-row: 1;
    /* MOR-6056 web part: explicit, so the message layer (also row 1,
       column 1, messageLayer) stacks with it instead of pushing it into
       an implicit second column by auto-placement. */
    grid-column: 1;
    min-height: 0;
    display: flex;
    overflow: hidden;
  }

  .db-scale {
    flex: 0 0 var(--db-scale-w);
    position: relative;
    background: var(--panel);
    border-right: 1px solid var(--panel-border);
  }

  .db-scale .tick.hidden {
    visibility: hidden;
  }

  .db-scale .tick {
    position: absolute;
    right: 6px;
    transform: translateY(-50%);
    font-size: 10px;
    color: var(--text-muted);
    line-height: 1;
    white-space: nowrap;
  }

  .audio-clip-layer { position: absolute; inset: 0; }
  .audio-outlines { position: absolute; inset: 0; width: 100%; height: 100%; pointer-events: none; fill: none; stroke: var(--accent, #5eb8ff); stroke-width: 1; }

  .spectrum-area {
    flex: 1;
    min-width: 0;
    min-height: 0;
    position: relative;
    cursor: default;
  }

  .spectrum-area.draggable {
    cursor: grab;
  }

  .spectrum-area.panning {
    cursor: grabbing;
  }

  .freq-axis {
    grid-row: 2;
    position: relative;
    background: var(--panel);
  }

  .spectrum-split-separator {
    grid-row: 3;
    position: relative;
    z-index: 20;
    width: 100%;
    min-height: 8px;
    padding: 0;
    border: 0;
    background: linear-gradient(
      to bottom,
      transparent 3px,
      var(--panel-border) 3px,
      var(--panel-border) 5px,
      transparent 5px
    );
    cursor: ns-resize;
    touch-action: none;
    user-select: none;
  }

  /* MOR-4463: a finger cannot hit an 8px line. On touch screens the divider
     takes a 32px band around itself and shows a grip, so it can be found
     and dragged. */
  @media (pointer: coarse) {
    .spectrum-split-separator::before {
      content: '';
      position: absolute;
      left: 0;
      right: 0;
      top: -12px;
      bottom: -12px;
      background:
        linear-gradient(var(--accent, var(--panel-border)), var(--accent, var(--panel-border)))
        center / 44px 4px no-repeat;
      border-radius: 2px;
      opacity: 0.7;
    }
  }

  /* MOR-2562: hover-intent overlay. A thin translucent accent line appears
     only after the pointer rests on the divider (~200 ms) and brightens
     instantly while dragging. The delay lives on the hover state only, so
     entering waits and leaving is immediate. The faint rest stripe above
     stays as the structural boundary. */
  .spectrum-split-separator::after {
    content: '';
    position: absolute;
    left: 0;
    right: 0;
    /* Pinned to the rest stripe (3px-5px) on whole pixels, no transform:
       top: 50% + translateY(-50%) landed the 1px line on a half pixel and
       rendered two blurry rows on standard-density screens. */
    top: 4px;
    height: 1px;
    background: var(--accent, var(--panel-border));
    opacity: 0;
    transition: opacity 0.15s ease;
  }

  .spectrum-split-separator:hover::after {
    opacity: 0.45;
    transition-delay: 200ms;
  }

  .spectrum-split-separator.active::after {
    top: 3px;
    height: 2px;
    opacity: 0.8;
    transition-delay: 0s;
  }

  .freq-axis .tick {
    position: absolute;
    transform: translateX(-50%);
    font-size: 10px;
    color: var(--text-muted);
    line-height: 20px;
    white-space: nowrap;
    padding-left: 44px; /* offset for db-scale width */
  }

  .freq-axis .tick:first-child {
    transform: translateX(0);
  }

  .freq-axis .tick:last-child {
    transform: translateX(-100%);
  }

  .waterfall-area {
    grid-row: 4;
    min-height: 0;
    position: relative;
    display: flex;
    overflow: hidden;
  }

  .waterfall-scale {
    flex: 0 0 44px;
    background: var(--panel);
    border-right: 1px solid var(--panel-border);
  }

  .waterfall-content {
    flex: 1 1 auto;
    min-width: 0;
    position: relative;
    cursor: default;
  }

  .waterfall-content.draggable {
    cursor: grab;
  }

  .waterfall-content.panning {
    cursor: grabbing;
  }

  /* Tuning line + passband overlay on waterfall */
  .tune-line {
    position: absolute;
    top: 0;
    bottom: 0;
    width: 1px;
    background: var(--scope-tune-line, rgba(239, 68, 68, 0.75));
    pointer-events: none;
    z-index: 5;
    transform: translateX(-0.5px);
  }

  .passband-overlay {
    position: absolute;
    top: 0;
    bottom: 0;
    background: var(--scope-passband-fill, rgba(59, 130, 246, 0.15));
    border-left: 1px dashed var(--scope-passband-edge, rgba(59, 130, 246, 0.4));
    border-right: 1px dashed var(--scope-passband-edge, rgba(59, 130, 246, 0.4));
    pointer-events: none;
    z-index: 4;
  }

  /* MOR-3677: the Hz-less width chip — a text label in the scope overlay
     area, structurally reserved and inert; it never draws passband
     geometry. */
  .passband-unknown {
    position: absolute;
    top: 4px;
    right: 8px;
    z-index: 5;
    padding: 1px 6px;
    font-size: 11px;
    color: var(--text-muted);
    background: var(--panel);
    border: 1px solid var(--panel-border);
    border-radius: var(--radius);
    pointer-events: none;
  }
  /* MOR-4387: the ZOOM hint is the same chip, but its CTR return key is
     interactive. */
  .scope-zoom-hint {
    pointer-events: auto;
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .scope-zoom-hint button {
    pointer-events: auto;
    font: inherit;
    color: var(--text);
    background: transparent;
    border: 1px solid var(--panel-border);
    border-radius: var(--radius);
    padding: 0 6px;
    cursor: pointer;
  }

  .passband-resize-zone {
    position: absolute;
    top: 0;
    bottom: 0;
    width: 14px;
    transform: translateX(-50%);
    cursor: ew-resize;
    z-index: 6;
    pointer-events: auto;
    padding: 0;
    margin: 0;
    border: 0;
    background: transparent;
  }

  /* MOR-2562: nothing drawn at rest — the passband overlay's dashed edges
     already mark the filter edge. The 14 px hit zone and the ew-resize
     cursor stay; the line lights only after hover intent (~200 ms) and
     while dragging. No outline, glow or brightness filter. */
  .passband-resize-zone::before {
    content: '';
    position: absolute;
    top: 0;
    bottom: 0;
    left: 50%;
    width: 1px;
    transform: translateX(-50%);
    background: var(--scope-passband-edge, rgba(59, 130, 246, 0.75));
    opacity: 0;
    transition: opacity 0.15s ease;
  }

  .passband-resize-zone:hover::before {
    opacity: 0.45;
    transition-delay: 200ms;
  }

  .passband-resize-zone.active::before {
    width: 2px;
    opacity: 0.8;
    transition-delay: 0s;
  }

  .scope-disconnected-overlay, .scope-tx-overlay {
    position: absolute;
    inset: 0;
    z-index: 10;
    display: flex;
    align-items: center;
    justify-content: center;
    background: rgba(10, 10, 15, 0.72);
    color: var(--text-muted, #888);
    font-size: 12px;
    font-family: 'Roboto Mono', monospace;
    letter-spacing: 0.05em;
    pointer-events: none;
  }

  /* MOR-6056: on the phone in landscape the bar and a status line float
     over the top of the scope while the scope's own message area is only
     ~95-100 px tall — centred, the message sat half under the line. Anchor
     every scope message to the LOWER part of its area, always, with or
     without a line, so nothing is hidden and nothing jumps when a line
     comes or goes. Button messages turn from a column into a row: measured
     at 844x390 and 667x375 the space below a one-line status line is
     ~36-40 px — a 50 px column would not fit, a <=24 px row does. The
     scope canvas is untouched; portrait and desktop keep the centred
     layout (the rule is scoped to the landscape layout). */
  :global(.m-landscape) .scope-disconnected-overlay {
    flex-direction: row;
    flex-wrap: wrap;
    align-content: flex-end;
    /* MOR-6056: within a row the items centre on each other — with
       align-items: flex-end the text of a button message sat ~3 px below
       the button's text. The rows themselves stay anchored to the lower
       part of the area by align-content: flex-end above. */
    align-items: center;
    justify-content: center;
    padding-bottom: 6px;
  }

  /* MOR-6431: on the narrow landscape phones the bar wraps and reaches
     down to the middle of this area; the transmit sentence stands in the
     lower part there, like the messages above, and starts right of the TX
     badge (AppGlobalHost: 8 px from the safe area, ~57 px wide). */
  @media (max-width: 800px) {
    :global(.m-landscape) .scope-tx-overlay {
      align-items: flex-end;
      padding-bottom: 6px;
      padding-left: calc(72px + env(safe-area-inset-left, 0px));
    }
  }

  /* MOR-6056 web part (`messageLayer`, the phone's landscape mount): the
     messages come from a LAYER over the spectrum row — a second in-flow
     item of the split region's row 1 (it holds nothing in flow, so it
     never sizes the row), with the spectrum row's own area as its box.
     Being outside `.spectrum-with-scales`, the row's clip no longer cuts
     them: a message pushed below the status-line column may reach over the
     frequency axis and the divider into the waterfall. While a message
     shows, the layer carries the dark message background over exactly
     the spectrum part (the 44 px dB scale and the divider excluded); with
     no message it paints nothing over the live scope. The layer sits
     above the divider (z-index 20) so a message's button wins the tap,
     and catches nothing itself — the button does.
     The message's place is ONE rule for every message of the family: its
     top edge is at least 6 px below the lower edge of the layout's header
     (the landscape bar plus status line, at its live height: the layout
     publishes that edge as `--m-header-bottom`; the panel publishes its
     own row top as `--scope-area-top`; both are viewport pixels). The
     present place
     — bottom-anchored, 6 px above the divider — stays whenever it is
     already lower: the padding-top is 0 then, and `min-height: 100%` with
     `align-content: flex-end` keeps the message where it was, to the pixel.
     When the two cannot both hold (the panorama at its minimum under a
     line), the height grows past the row and the message runs on over the
     divider. */
  .scope-message-layer {
    grid-row: 1;
    grid-column: 1;
    position: relative;
    min-height: 0;
    z-index: 30;
    pointer-events: none;
    padding-left: var(--db-scale-w);
  }

  /* The dark message background comes with a message and leaves with it
     (the markup's `scope-message-painted`): the layer itself is mounted
     for the panel's whole life, and with no message nothing may be
     painted over the live spectrum. */
  .scope-message-layer.scope-message-painted {
    background: rgba(10, 10, 15, 0.72);
    background-clip: content-box;
  }

  /* The message fills the layer (the spectrum row) from its top; its
     height follows its content and is never less than the row. */
  .scope-message-layer .scope-disconnected-overlay {
    bottom: auto;
    left: var(--db-scale-w);
    min-height: 100%;
    box-sizing: border-box;
    background: none;
  }

  /* MOR-6352: landscape only — the portrait header publishes the same
     property, but no portrait rule reads it, so the portrait look is
     unchanged. */
  :global(.m-landscape) .scope-message-layer .scope-disconnected-overlay {
    padding-top: max(0px, calc(var(--m-header-bottom, 0px) - var(--scope-area-top, 0px) + 6px));
  }

  .scope-out-of-range {
    flex-direction: column;
    gap: 8px;
  }
  .scope-out-of-range button {
    pointer-events: auto;
  }

  /* MOR-5640: the hidden overlay carries the operator's "turn the
     panorama on" button; the base overlay is pointer-inert, so the
     button opts back in like the out-of-range one above. */
  .scope-hidden {
    flex-direction: column;
    gap: 8px;
  }
  .scope-hidden button {
    pointer-events: auto;
    background: none;
    border: 1px solid var(--text-muted, #888);
    border-radius: 3px;
    color: inherit;
    font: inherit;
    padding: 2px 10px;
    cursor: pointer;
  }

  /* Mobile: hide dB scale and waterfall scale to maximize spectrum width */
  @media (max-width: 640px) {
    /* The scale's width (`.spectrum-panel` above) goes to 0 here — one
       value for the scale and for the message layer's two offsets. */
    .spectrum-panel {
      --db-scale-w: 0px;
    }

    .db-scale {
      overflow: hidden;
      border: none;
    }

    .waterfall-scale {
      flex: 0 0 0px;
      width: 0;
      overflow: hidden;
      border: none;
    }

    .freq-axis .tick {
      padding-left: 0;
    }
  }
</style>
