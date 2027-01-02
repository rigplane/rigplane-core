<script lang="ts">
  import { controlTooltip } from '$lib/i18n/control-tooltip';
  import type { Snippet } from 'svelte';
  import { getTuningStep, adjustTuningStep, isAutoStep, setAutoStep, formatStep } from '../../lib/stores/tuning.svelte';
  import { t } from '$lib/i18n';
  import { type ColorSchemeName } from '../../lib/renderers/waterfall-renderer';
  import { hasCapability, hasDualReceiver } from '../../lib/stores/capabilities.svelte';
  import { runtime } from '$lib/runtime/frontend-runtime';
  import { toSpectrumAuthority } from '$lib/runtime/adapters/scope-adapter';
  import { bindSemanticSurfaceHandlers } from '$lib/runtime/adapters/panel-adapters';
  import { getAuthHeaders } from '$lib/auth';
  import { apiFetch } from '$lib/api/api-fetch';
  import {
    getBandPlanRegion, getAvailableBandPlanRegions, loadBandPlanConfig, selectBandPlanRegion,
  } from '$lib/stores/band-plan-region.svelte';
  import { moreCopy, moreSection, moreText } from './ScopeMorePanel.svelte';
  import ScopeSettingsPopover from './ScopeSettingsPopover.svelte';
  import {
    isStackedTraceEnabled, isStackedTraceUnavailable, setStackedTraceEnabled,
  } from '../../lib/stores/stacked-trace.svelte';
  import {
    formatSpanHz, SPEED_LABELS, SPEED_STATIC_LABEL, MODE_BUTTONS,
    toggleLayer as toggleLayerFn, isLayerVisible,
    isSpanApplicable, isEdgeApplicable,
    clampSpeed, clampBrt, stepRef, stepWaterfallRef, type MoreScreenSnippet, type ScopeRefOffset,
  } from './spectrum-toolbar-logic';
  import { acceptedBoolean, acceptedLevel, acceptedNumber } from '../../semantic/accepted-scope-values';

  interface LayerInfo {
    name: string;
    layer: string;
    file: string;
  }

  interface BandPlanLayersResponse {
    layers: LayerInfo[];
  }

  interface Props {
    enableAvg?: boolean;
    enablePeakHold?: boolean;
    enableSmooth?: boolean;
    autoFloor?: boolean;
    autoFloorEnabled?: boolean;
    /** MOR-4605: while AUTO is on, REF steps THIS client-side offset from
     * the tracked floor (dB, −30..30 like BRT) instead of the radio REF;
     * owned by the panel, which feeds it to the waterfall renderer only. */
    autoFloorRef?: number;
    brtLevel?: number;
    colorScheme?: ColorSchemeName;
    fullscreen?: boolean;
    showBandPlan?: boolean;
    hiddenLayers?: string[];
    showEiBi?: boolean;
    scopeDemandOn?: boolean;
    onScopeDemandChange?: (enabled: boolean) => void;
    hideSourceControls?: boolean;
    hideScopeControls?: boolean;
    hideAutoStepToggle?: boolean;
    scopeControls?: Snippet<[
      allowBare?: boolean, screenGroup?: MoreScreenSnippet, rowTail?: Snippet, moreAsSheet?: boolean,
      refOffset?: ScopeRefOffset,
    ]>;
    /** MOR-2545 PR2 — the compact scope-display indicator, mounted at the
     *  row's right end (the standalone status line row is gone). Named
     * `scopeStatusIndicator` so no source pin can confuse it with the dead
     * VfoHeader `scopeStatus` bridge (MOR-1409 A13b keeps that name dead). */
    scopeStatusIndicator?: Snippet;
  }

  let {
    enableAvg = $bindable(true),
    enablePeakHold = $bindable(true),
    enableSmooth = $bindable(true),
    autoFloor = $bindable(false),
    autoFloorEnabled,
    autoFloorRef = $bindable(0),
    brtLevel = $bindable(0),
    colorScheme = $bindable('classic' as ColorSchemeName),
    fullscreen = $bindable(false),
    showBandPlan = $bindable(true),
    hiddenLayers = $bindable([] as string[]),
    showEiBi = $bindable(false),
    scopeDemandOn = true,
    onScopeDemandChange = (_enabled: boolean) => {},
    /**
     * Hide the DUAL + MAIN/SUB scope-source controls. Set by layouts that
     * surface these controls elsewhere (e.g. v2 desktop VfoHeader bridge,
     * issue #832). Other layouts (v1 desktop/mobile, v2 mobile chip view)
     * leave this `false` so the scope source remains reachable (#832 follow-up).
     */
    hideSourceControls = false,
    /**
     * MOR-1369 (v3-rework S6b-1) — hides the FACT-BACKED half of this
     * toolbar: the scope MODE/EDGE buttons, the SPAN/SPEED/HOLD/REF/DUAL/
     * receiver controls, and the settings-gear popover (the four
     * `ScopeSettingsPopover` leaves — centerType/rbw/duringTx/vbwNarrow).
     * Every one of those reads a `scopeControls.*` field the backend gives a
     * field-status entry for (the MOR-1311 `ScopeControlsSurface`
     * vocabulary). Set by a layout whose manifest declares a `scopeControls`
     * zone (S6b-2) — the semantic surface then owns that half.
     *
     * The client-side VIEW OPTIONS below — AVG/PEAK, BRT, color scheme,
     * fullscreen, BANDS/layers, EiBi — have no wire field and no
     * field-status entry (they configure the browser session, not the
     * radio). Per the S10 boundary ruling
     * (docs/plans/2026-08-06-settings-modal-boundary.md, category (b) — the
     * same category as `LANGUAGE`/`WORKSPACE`), they stay legacy and are
     * NEVER gated on this prop, in either direction. `VIEW ON/OFF`
     * (`scopeDemandOn`) is client-side scope-streaming demand, not a
     * `scopeControls.*` field either, and also stays unconditional.
     *
     * Landed INERT with MOR-1369 (S6b-1) and is LIVE now: MOR-1370 (S6b-2)
     * declared the `scopeControls` zone on `desktop-v2`, so
     * `RadioLayout.svelte` forwards
     * `hideScopeControls={declared.has('scopeControls')}` — `true` on the
     * flagship skin, pinned by "passes hideScopeControls=true on real
     * desktop-v2, which declares the scope-controls zone" in
     * `components-v2/layout/__tests__/RadioLayout.isolated.test.ts`. It still
     * defaults `false`, which is what keeps an omitting caller safe — the same
     * shape as `hideSourceControls` above and the MOR-1364 `hideTxPanel`/
     * `declared` channel (S5-N3: safe because the surface degrades to a bare
     * render when unzoned, a guarantee that lives in
     * `SemanticRadioSurfaces.svelte`, not here).
     */
    hideScopeControls = false,
    /**
     * MOR-1486 ruling B (owner, session 19): the AUTO toggle re-enables
     * mode-follow, which only does anything ongoing when the active layout
     * actually drives `applyModeDefault()` on mode changes (currently only
     * `RadioLayout.svelte` — see its `$effect` — and, per ruling A,
     * `LcdLayout.svelte`). `MobileRadioLayout.svelte` has no such driver
     * AND its own STEP picker is disconnected local state that can
     * disagree with this shared store on the same screen (defect tracked
     * as MOR-1509). The right mobile step UX is an owner-commissioned
     * design-research ticket, MOR-1513, not solved by this ticket. Showing
     * a toggle that silently does nothing on subsequent mode changes would
     * be exactly the invisible-state-change dishonesty this ticket exists
     * to close, so the gate is structural — a prop the
     * owning layout passes — NOT a skin-name string check. Defaults
     * `false` (toggle shown) so `RadioLayout`, which does have the driver,
     * needs no change; `MobileRadioLayout` passes `true` explicitly.
     */
    hideAutoStepToggle = false,
    scopeControls,
    scopeStatusIndicator,
  }: Props = $props();

  const scopeHandlers = bindSemanticSurfaceHandlers().scopeControls;

  /**
   * MOR-2545 PR2 — the toolbar-hosted mode (desktop-v2 and sdr-test with a
   * declared `scopeControls` zone, the PR1 radio-held row rendered through
   * the `scopeControls` snippet). In this mode the toolbar IS the one row:
   * [radio-held row + ⋯] · STEP ‹ › · BANDS · … · status · fullscreen, and
   * every screen-only control (VIEW, AUTO, AVG/PEAK, BRT, palette, layers,
   * plus STEP's overflow copy) lives in the More panel's screen group,
   * handed to the semantic surface through the snippet's SECOND argument.
   * The unhosted paths (v1 desktop, mobile, flagship-probe) keep today's
   * layout until PR3's parity pass.
   */
  let hosted = $derived(hasCapability('scope') && hideScopeControls && scopeControls !== undefined);

  let showSettings = $state(false);
  let showDisplayGear = $state(false);
  let layerDropdownOpen = $state(false);
  // MOR-4463: the stacked-trace ("3D") spectrum view — off by default, the
  // user's own choice, shared with the spectrum pane through its store.
  let stackedTrace = $derived(isStackedTraceEnabled() && !isStackedTraceUnavailable());
  let stackedTraceUnavailable = $derived(isStackedTraceUnavailable());
  let stackedTraceTitle = $derived(t(stackedTraceUnavailable
    ? 'core.scope.stackedTrace.unavailable' : 'core.scope.stackedTrace.title'));
  /* MOR-5789: the corner key never calls the browser Fullscreen API — it
   * only toggles SpectrumPanel's `.fullscreen` class, which grows this one
   * panel to cover the app view inside the window. The name says what THIS
   * click does, so it cannot be mistaken for the desktop window's own
   * "Toggle Full Screen". */
  let fullscreenTitle = $derived(t(fullscreen
    ? 'core.spectrum.restoreTitle' : 'core.spectrum.expandTitle'));
  let layerToggleBtn = $state<HTMLElement | null>(null);
  let dropdownStyle = $derived.by(() => {
    if (!layerDropdownOpen || !layerToggleBtn) return '';
    const rect = layerToggleBtn.getBoundingClientRect();
    const top = rect.bottom + 4;
    const right = window.innerWidth - rect.right;
    return `top: ${top}px; right: ${right}px;`;
  });
  let availableLayers = $state<LayerInfo[]>([]);
  let bandPlanStatus = $state<'loading' | 'failed' | 'ready'>('loading');
  let hasBandPlan = $derived(availableLayers.some(({ layer }) => layer !== 'broadcast-eibi'));
  // The effective region and the selectable regions are the shared
  // band-plan-region state (the panel loads it too, toolbar or not).
  let currentRegion = $derived(getBandPlanRegion());
  let availableRegions = $derived(getAvailableBandPlanRegions());

  // Fetch available layers and the region config from the REST API
  async function fetchLayers() {
    bandPlanStatus = 'loading';
    try {
      const [layerResp] = await Promise.all([
        apiFetch('/api/v1/band-plan/layers', { headers: getAuthHeaders() }),
        loadBandPlanConfig(),
      ]);
      if (!layerResp.ok) {
        bandPlanStatus = 'failed';
        return;
      }
      const data: BandPlanLayersResponse = await layerResp.json();
      if (!Array.isArray(data.layers)) {
        bandPlanStatus = 'failed';
        return;
      }
      availableLayers = data.layers;
      bandPlanStatus = 'ready';
    } catch {
      bandPlanStatus = 'failed';
    }
  }

  async function setRegion(region: string) {
    if (await selectBandPlanRegion(region)) {
      // Refetch layers (they may change with region)
      await fetchLayers();
    }
  }

  // Load on mount
  if (typeof window !== 'undefined') {
    fetchLayers();
  }

  function toggleLayer(layer: string) {
    hiddenLayers = toggleLayerFn(hiddenLayers, layer);
  }

  let stepHz = $derived(getTuningStep());
  let stepLabel = $derived(formatStep(stepHz));
  let autoStep = $derived(isAutoStep());

  function cycleStep(e: MouseEvent) {
    e.preventDefault();
    adjustTuningStep('up');
  }

  function cycleStepDown(e: MouseEvent) {
    e.preventDefault();
    adjustTuningStep('down');
  }

  /**
   * MOR-1486: the 'A' badge used to be a passive, non-interactive glyph —
   * `setAutoStep(true)` was unreachable from any control once a manual step
   * change (this control, ArrowUp/Down, or the RC-28 companion) disabled
   * it; only a fresh browser profile ever restored it. This makes the
   * state a real toggle: `aria-pressed` + a title explaining both states
   * (see `core.spectrum.autoStep.*` in the i18n catalog) so the operator
   * can always find their way back.
   */
  function toggleAutoStep(e: MouseEvent) {
    e.preventDefault();
    setAutoStep(!autoStep);
  }

  let scopeFacts = $derived(toSpectrumAuthority(runtime.state, runtime.caps)?.scopeControls ?? null);
  let scopeMode = $derived(acceptedNumber(scopeFacts?.['mode'], 0, 3));
  let scopeEdge = $derived(acceptedNumber(scopeFacts?.edge, 1, 4));
  let scopeSpan = $derived(runtime.scope?.spanControl?.spanHz ?? null);
  let scopeSpeed = $derived(acceptedNumber(scopeFacts?.speed, 0, 2));
  let scopeHold = $derived(acceptedBoolean(scopeFacts?.hold));
  /* MOR-3694: the radio's declared REF range (view model, from caps). No
   *  declared range ⇒ REF −/+/0 fail closed (`scopeRef` stays null); a
   *  half-dB readback stays usable — the level gate accepts decimals. */
  let scopeRefRange = $derived(scopeFacts?.refRange ?? null);
  let scopeRef = $derived(
    scopeRefRange === null
      ? null
      : acceptedLevel(scopeFacts?.refDb, scopeRefRange.min, scopeRefRange.max),
  );
  let scopeDual = $derived(acceptedBoolean(scopeFacts?.dual));
  let scopeReceiver = $derived(acceptedNumber(scopeFacts?.receiver, 0, 1));

  // A subscription grant keeps SPAN visible in FIXED modes too. Without
  // a grant, preserve the legacy mode slot, unlit while mode is unread.
  let spanApplicable = $derived(scopeSpan !== null || scopeMode === null || isSpanApplicable(scopeMode));
  let spanText = $derived(scopeMode !== null && scopeSpan !== null ? formatSpanHz(scopeSpan) : '');
  // MOR-4392 (coordinator ruling 2026-11-10): span is a CENTER-mode setting —
  // in a fixed-edges mode (FIX/S-F) the window is wire-owned and a step
  // writes nothing, so the keys DISABLE on the observed mode (never silently
  // inert) while the granted width stays on display.
  let spanUsable = $derived(scopeMode !== null && scopeSpan !== null && isSpanApplicable(scopeMode));
  // The component knows the disabled reason only for an observed fixed-edges
  // mode (FIX/S-F): the window is wire-owned there, so a span step writes
  // nothing. An unread mode or span leaves the reason unknown.
  let spanFixedEdges = $derived(scopeMode !== null && !isSpanApplicable(scopeMode));
  let edgeApplicable = $derived(scopeMode !== null && isEdgeApplicable(scopeMode));

  function selectMode(mode: number) {
    if (scopeMode === null || !Number.isSafeInteger(mode) || mode < 0 || mode > 3) return;
    scopeHandlers.onModeChange(mode);
  }

  function selectEdge(edge: number) {
    if (scopeEdge === null || !Number.isSafeInteger(edge) || edge < 1 || edge > 4) return;
    scopeHandlers.onEdgeChange(edge);
  }

  function cycleSpan(delta: -1 | 1) {
    if (scopeMode === null || scopeSpan === null) return;
    scopeHandlers.onSpanChange(delta);
  }

  function cycleSpeed(delta: -1 | 1) {
    if (scopeSpeed === null) return;
    scopeHandlers.onSpeedChange(clampSpeed(scopeSpeed, delta));
  }

  function toggleHold() {
    if (scopeHold === null) return;
    scopeHandlers.onHoldChange(!scopeHold);
  }

  /* MOR-3694: REF steps on the 5 dB grid against the DECLARED range —
   *  from an off-grid or half-dB readback the value snaps to the
   *  neighbouring grid point and never leaves the declared range.
   *  MOR-4605: while AUTO is on, REF is the waterfall's offset from the
   *  tracked floor instead — a client-side step on the same ±30 dB display
   *  range BRT uses, never a scope intent: a radio REF write shifts the
   *  wire data, which the floor tracker subtracts again, so only the
   *  local offset changes what the user asked for. */
  let useAutoFloor = $derived(autoFloorEnabled ?? autoFloor);
  function changeRef(delta: -5 | 0 | 5) {
    if (useAutoFloor) {
      autoFloorRef = stepWaterfallRef(autoFloorRef, delta);
      return;
    }
    if (scopeRef === null || scopeRefRange === null) return;
    scopeHandlers.onRefChange(
      delta === 0 ? 0 : stepRef(scopeRef, delta === -5 ? -1 : 1, scopeRefRange),
    );
  }

  /* While AUTO is on the REF slot shows the local offset from the tracked
   * floor (live without any radio REF readback); otherwise the radio's own
   * readback, EMPTY while unread (MOR-2658). */
  let refText = $derived(useAutoFloor
    ? `${autoFloorRef > 0 ? '+' : ''}${autoFloorRef}`
    : scopeRef === null ? '' : `${scopeRef > 0 ? '+' : ''}${scopeRef}`);
  let refDisabled = $derived(!useAutoFloor && scopeRef === null);
  /* The hosted semantic REF slot follows the same AUTO mode and the same
   * local offset as the unhosted keys above (one binding, two faces). */
  let hostedRefOffset = $derived<ScopeRefOffset | undefined>(useAutoFloor
    ? { db: autoFloorRef, step: (delta) => changeRef(delta) }
    : undefined);

  function toggleDual() {
    if (scopeDual === null) return;
    scopeHandlers.onDualChange(!scopeDual);
  }

  function switchReceiver() {
    if (scopeReceiver === null) return;
    scopeHandlers.onReceiverChange(scopeReceiver === 1 ? 0 : 1);
  }
</script>

<!--
  MOR-2545 PR2 — the hosted screen-only group, rendered inside the More
  panel BELOW the radio-held group (the surface places it). Same handlers
  and state bindings as the unhosted row: this is a mount move, not a fork.
  `closeMore` lets entries that open their own surface (EiBi) close the
  panel. The STEP row is the narrow-width overflow copy, shown only while
  the row's own STEP is hidden by the `scope-controls` container's step
  band (scope-capsule.css). MOR-2545 round 4 — every control here is the
  Standard-face raised-key family (control-button.css): lit keys carry the
  cyan edge-left bar, the stepper and select take the family `--hw-*`
  surface from scope-capsule.css; AVG/PEAK render through the SAME
  `avgPeakKeys` snippet the row's quick keys use.
-->
{#snippet displayKey(id: string, quick: string, pressed: boolean, toggle: (event: MouseEvent) => void,
  inMore: boolean, testid?: string, unavailable?: boolean)}
  {@const reason = id === 'stacked' && unavailable ? stackedTraceTitle : undefined}
  {@const title = reason ?? (!inMore && id === 'stacked' ? stackedTraceTitle : moreText(`${id}.hint`))}
  <div class:more-screen-row={inMore} class:more-quick-key={!inMore}>
    {#if inMore}{@render moreCopy(id, reason)}{/if}
    <button type="button" class="scope-flat-key" class:stacked-trace-key={id === 'stacked'} class:scope-demand-toggle={id === 'live'}
      data-testid={testid} data-lit={pressed} aria-pressed={pressed} disabled={unavailable}
      aria-label={inMore ? moreText(id) : undefined} {title}
      onclick={toggle}>{inMore ? t(pressed ? 'core.spectrum.toggleOn' : 'core.spectrum.toggleOff') : quick}</button>
  </div>
{/snippet}

{#snippet avgPeakKeys(inMore = false)}
  {@render displayKey('stacked', '3D', stackedTrace, () => setStackedTraceEnabled(!stackedTrace),
    inMore, 'scope-3d-toggle', stackedTraceUnavailable)}
  {#if !stackedTrace}
    {@render displayKey('average', 'AVG', enableAvg, () => (enableAvg = !enableAvg), inMore)}
    {@render displayKey('peak', 'PEAK', enablePeakHold, () => (enablePeakHold = !enablePeakHold), inMore)}
  {/if}
{/snippet}

{#snippet rowTail()}
  <!-- MOR-2545 PR3 — the host's row tail, placed by the surface between the
       receiver capsule and [MORE ▾]: STEP · BANDS · spacer · the wide-only
       AVG/PEAK quick keys (hidden FIRST by the container query, before the
       receiver). BANDS keeps its lit state; its layers stay in More. -->
  <span class="scope-stepper scope-capsule" data-overflow="step" data-testid="toolbar-row-step">
    <button type="button" class="scope-step-key" onclick={cycleStepDown}
      title={moreText('decrease', { control: moreText('step') })} aria-label="Decrease tuning step">&#8249;</button>
    <button type="button" class="scope-step-key step-cycler" onclick={cycleStep}
      oncontextmenu={cycleStepDown} title={`${moreText('step.hint')} ${moreText('step.cycle')}`}>
      <span class="scope-name">STEP</span>
      <span class="scope-step-value step-wide-value">{stepLabel}</span>
    </button>
    <button type="button" class="scope-step-key" onclick={cycleStep}
      title={moreText('increase', { control: moreText('step') })} aria-label="Increase tuning step">&#8250;</button>
  </span>
  <button type="button" class="scope-flat-key" data-lit={showBandPlan} aria-pressed={showBandPlan}
    onclick={() => (showBandPlan = !showBandPlan)} title={controlTooltip('bandPlan')}>BANDS</button>
  <div class="toolbar-spacer"></div>
  <div class="toolbar-group" data-overflow="quick" data-testid="toolbar-quick-keys">
    {@render avgPeakKeys()}
    {@render displayKey('smooth', 'SMTH', enableSmooth, () => (enableSmooth = !enableSmooth), false)}
  </div>
{/snippet}

{#snippet screenGroup(closeMore?: Parameters<MoreScreenSnippet>[0], waterfallOffset?: Parameters<MoreScreenSnippet>[1])}
  {#snippet trace()}{@render avgPeakKeys(true)}{/snippet}
  {#snippet waterfall()}
    {@render displayKey('floor', '', autoFloor, () => (autoFloor = !autoFloor), true, 'scope-auto-floor-toggle')}
    {@render waterfallOffset?.()}
    <div class="more-screen-row" data-testid="scope-more-brt">
      {@render moreCopy('brightness')}
      <span class="scope-stepper scope-capsule">
        <button type="button" class="scope-step-key" onclick={() => (brtLevel = clampBrt(brtLevel, -5))}
          title={moreText('brightness.hint')} aria-label={moreText('decrease', { control: moreText('brightness') })}>{moreText('glyph.minus')}</button>
        <span class="scope-step-value">{moreText('value', { value: brtLevel > 0 ? `+${brtLevel}` : brtLevel })}</span>
        <button type="button" class="scope-step-key" onclick={() => (brtLevel = clampBrt(brtLevel, 5))}
          title={moreText('brightness.hint')} aria-label={moreText('increase', { control: moreText('brightness') })}>{moreText('glyph.plus')}</button>
      </span>
    </div>
    {@render displayKey('smooth', '', enableSmooth, () => (enableSmooth = !enableSmooth), true)}
    <div class="more-screen-row">
      {@render moreCopy('colours')}
      <select class="scope-capsule-select" bind:value={colorScheme} aria-label={moreText('colours')} title={moreText('colours.hint')}>
        <option value="classic">{moreText('colours.option.classic')}</option>
        <option value="thermal">{moreText('colours.option.thermal')}</option>
        <option value="grayscale">{moreText('colours.option.grayscale')}</option>
      </select>
    </div>
  {/snippet}
  {#snippet tuning()}
    <div class="toolbar-group toolbar-step-copy more-screen-row" data-testid="scope-more-step">
      {@render moreCopy('step')}
      <span class="scope-stepper scope-capsule">
        <button type="button" class="scope-step-key" onclick={cycleStepDown}
          title={moreText('decrease', { control: moreText('step') })} aria-label={moreText('decrease', { control: moreText('step') })}>{moreText('glyph.previous')}</button>
        <button type="button" class="scope-step-key step-cycler" onclick={cycleStep}
          oncontextmenu={cycleStepDown} title={`${moreText('step.hint')} ${moreText('step.cycle')}`}>
          <span class="scope-step-value step-wide-value">{moreText(stepHz >= 1000 ? 'step.khz' : 'step.hz', { value: stepHz >= 1000 ? stepHz / 1000 : stepHz })}</span>
        </button>
        <button type="button" class="scope-step-key" onclick={cycleStep}
          title={moreText('increase', { control: moreText('step') })} aria-label={moreText('increase', { control: moreText('step') })}>{moreText('glyph.next')}</button>
      </span>
    </div>
    {#if !hideAutoStepToggle}
      {@render displayKey('autoStep', '', autoStep, toggleAutoStep, true)}
    {/if}
  {/snippet}
  {#snippet bands()}
    {#if hasBandPlan}
      <div class="more-layers" data-testid="scope-more-layers">
        {#if availableRegions.length > 1}
          {@render moreCopy('region')}
          <div class="region-selector">
            {#each availableRegions as region}
              <button type="button" class="scope-flat-key region-key" data-lit={region === currentRegion}
                aria-pressed={region === currentRegion} title={moreText('region.hint')} onclick={() => setRegion(region)}
              >{['US', 'IARU-R1', 'IARU-R2', 'IARU-R3'].includes(region) ? moreText(`region.option.${region}`) : moreText('value', { value: region })}</button>
            {/each}
          </div>
        {/if}
        {@render moreCopy('layers')}
        <div class="region-selector">
          {#each availableLayers as layer}
            <button type="button" class="scope-flat-key layer-key" data-lit={isLayerVisible(hiddenLayers, layer.layer)}
              aria-pressed={isLayerVisible(hiddenLayers, layer.layer)} title={moreText('layers.hint')} onclick={() => toggleLayer(layer.layer)}
            >{['ham', 'broadcast', 'utility', 'broadcast-eibi'].includes(layer.layer) ? moreText(`layers.option.${layer.layer}`) : moreText('value', { value: layer.name })}</button>
          {/each}
        </div>
        <div class="more-screen-row">
          {@render moreCopy('eibi')}
          <button type="button" class="scope-flat-key eibi-key" aria-label={moreText('eibi')} title={moreText('eibi.hint')}
            onclick={() => { showEiBi = true; closeMore?.(); }}>{moreText('eibi.open')}</button>
        </div>
      </div>
    {:else}
      <small>{moreText(`bands.${bandPlanStatus === 'ready' ? 'empty' : bandPlanStatus}`)}</small>
    {/if}
  {/snippet}
  {#snippet data()}
    {@render displayKey('live', '', scopeDemandOn, () => onScopeDemandChange(!scopeDemandOn), true)}
  {/snippet}

  {@render moreSection('trace', trace)}
  {@render moreSection('waterfall', waterfall)}
  {@render moreSection('tuning', tuning)}
  {@render moreSection('bands', bands)}
  {@render moreSection('data', data)}
{/snippet}

<!-- MOR-2545 round 4 (owner style B): the hosted root carries the family's
     own anchor classes. desktop-v2 already has them on the layout root;
     sdr-test does NOT (its root class is `.sdr-test`), and without an
     anchor the Standard-face command family's selectors
     (`.desktop-control-face.standard-face :is(…)` in control-button.css)
     never reach the row there. Scoping the anchors to `hosted` — the only
     mode where this toolbar renders the semantic row — extends the FAMILY,
     not a copy: no other `.standard-face` rule in the tree matches anything
     inside this toolbar's subtree (verified by grep over every
     `.standard-face` selector: the rest key on the band-tab, rx-tx-*,
     .desktop-station-meters, VFO/status-bar parts, none of which render
     here), so the toolbar is display-identical on desktop-v2 and keys-only
     on sdr-test. -->
<div
  class="spectrum-toolbar"
  class:hosted={hosted}
  class:standard-face={hosted}
  class:desktop-control-face={hosted}
>  {#if hasCapability('scope') && hideScopeControls && scopeControls}
    <!-- MOR-2545 PR3: the semantic row IS the one row — the toolbar hands it
         the screen group (2nd arg, into More) and the row tail (3rd arg,
         before [MORE ▾]). No separators, no cyan wash; token ground. -->
    <div class="semantic-scope-controls-host">
      {@render scopeControls(undefined, screenGroup, rowTail, undefined, hostedRefOffset)}
    </div>
  {:else}
  <!-- Group A: Tuning (no wash) — the UNHOSTED faces only (v1 desktop,
       mobile, flagship probe); their look is out of MOR-2545 PR3 scope. -->
  <div class="toolbar-group step-group">
    <button
      class="toolbar-btn small step-arrow"
      onclick={cycleStepDown}
      title={moreText('decrease', { control: moreText('step') })}
    >◀</button>
    <button
      class="toolbar-btn step-control"
      onclick={cycleStep}
      oncontextmenu={cycleStepDown}
      title={`${moreText('step.hint')} ${moreText('step.cycle')}`}
    >
      <span class="toolbar-label">STEP</span>
      <span class="toolbar-value">{stepLabel}</span>
    </button>
    <button
      class="toolbar-btn small step-arrow"
      onclick={cycleStep}
      title={moreText('increase', { control: moreText('step') })}
    >▶</button>
    {#if !hideAutoStepToggle}
      <button
        class="toolbar-btn small auto-step-toggle"
        class:active={autoStep}
        aria-pressed={autoStep}
        onclick={toggleAutoStep}
        title={autoStep ? t('core.spectrum.autoStep.onTitle') : t('core.spectrum.autoStep.offTitle')}
      >AUTO</button>
    {/if}
  </div>
  {#if hasCapability('scope')}
    <div class="toolbar-separator"></div>
    <!-- Group B: Scope mode (cyan wash) -->
    <div class="toolbar-group-b">
      <button
        class="toolbar-btn scope-demand-toggle"
        class:active={scopeDemandOn}
        aria-pressed={scopeDemandOn}
        onclick={() => onScopeDemandChange(!scopeDemandOn)}
        title={moreText('live.hint')}
      >VIEW {scopeDemandOn ? 'ON' : 'OFF'}</button>
      {#if !hideScopeControls}
        <div class="toolbar-sub-separator"></div>
        <div class="toolbar-group">
          {#each MODE_BUTTONS as [m, label]}
            <button
              class="toolbar-btn small"
              class:active={scopeMode !== null && scopeMode === m}
              disabled={scopeMode === null}
              onclick={() => selectMode(m)}
              title={moreText('mode.hint')}
            >{label}</button>
          {/each}
        </div>
        {#if edgeApplicable}
          <div class="toolbar-sub-separator"></div>
          <div class="toolbar-group">
            <span class="toolbar-label">EDGE</span>
            {#each [1, 2, 3, 4] as e}
              <button
                class="toolbar-btn small"
                class:active={scopeEdge !== null && scopeEdge === e}
                disabled={scopeEdge === null}
                onclick={() => selectEdge(e)}
              >{e}</button>
            {/each}
          </div>
        {/if}
      {/if}
    </div>
    {#if !hideScopeControls}
      <div class="toolbar-separator"></div>
      <!-- Group C: Scope data (cyan wash) -->
      <div class="toolbar-group-c">
      {#if spanApplicable}
        <div class="toolbar-group step-group">
          <button class="toolbar-btn small step-arrow" disabled={!spanUsable} onclick={() => cycleSpan(-1)} title={spanFixedEdges ? `${moreText('decrease', { control: moreText('span') })}
${moreText('reason.spanModes')}` : moreText('decrease', { control: moreText('span') })}>◀</button>
          <button class="toolbar-btn step-control" disabled={!spanUsable} onclick={() => cycleSpan(1)} title={moreText('span.hint')}>
            <span class="toolbar-label">SPAN</span>
            <span class="toolbar-value">{spanText}</span>
          </button>
          <button class="toolbar-btn small step-arrow" disabled={!spanUsable} onclick={() => cycleSpan(1)} title={spanFixedEdges ? `${moreText('increase', { control: moreText('span') })}
${moreText('reason.spanModes')}` : moreText('increase', { control: moreText('span') })}>▶</button>
        </div>
        <div class="toolbar-sub-separator"></div>
      {/if}
      <div class="toolbar-group step-group">
        <button class="toolbar-btn small step-arrow" disabled={scopeSpeed === null} onclick={() => cycleSpeed(-1)} title={moreText('decrease', { control: moreText('speed') })}>◀</button>
        <button class="toolbar-btn step-control" disabled={scopeSpeed === null} onclick={() => cycleSpeed(1)} title={moreText('speed.hint')}>
          <span class="toolbar-label">{SPEED_STATIC_LABEL}</span>
          <!-- MOR-2658: an unread speed renders EMPTY in the reserved
               `.toolbar-value` slot (min-width below) — never a '—'. -->
          <span class="toolbar-value">{scopeSpeed === null ? '' : (SPEED_LABELS[scopeSpeed] ?? '')}</span>
        </button>
        <button class="toolbar-btn small step-arrow" disabled={scopeSpeed === null} onclick={() => cycleSpeed(1)} title={moreText('increase', { control: moreText('speed') })}>▶</button>
      </div>
      <div class="toolbar-sub-separator"></div>
      <div class="toolbar-group">
        <button class="toolbar-btn" class:active={scopeHold === true} disabled={scopeHold === null} onclick={toggleHold} title={moreText('hold.hint')}>HOLD</button>
      </div>
      <div class="toolbar-sub-separator hide-mobile"></div>
      <div class="toolbar-group hide-mobile" data-testid="scope-toolbar-ref-offset">
        <span class="toolbar-label">{useAutoFloor ? moreText('waterfallOffset') : 'REF'}</span>
        <button class="toolbar-btn small" disabled={refDisabled} onclick={() => changeRef(-5)} title={moreText(useAutoFloor ? 'waterfallOffset.hint' : 'ref.hint')}>−</button>
        <!-- MOR-2658: an unread REF renders EMPTY in the reserved `.ref-value`
             slot — never a '—'. MOR-4605: while AUTO is on the slot carries
             the local offset from the tracked floor, not the radio readback. -->
        <span class="toolbar-value ref-value">{refText}</span>
        <button class="toolbar-btn small" disabled={refDisabled} onclick={() => changeRef(5)} title={moreText(useAutoFloor ? 'waterfallOffset.hint' : 'ref.hint')}>+</button>
        <!-- MOR-4605: AUTO tracks the waterfall noise floor; REF is then an
             offset from that floor, adjusted client-side. View option,
             never a scope intent — it stays live with REF unread. -->
        <button type="button" class="toolbar-btn small" class:active={autoFloor} aria-pressed={autoFloor}
          data-testid="scope-auto-floor-toggle"
          onclick={() => (autoFloor = !autoFloor)}
          title={moreText('floor.hint')}>AUTO</button>
      </div>
      {#if !hideSourceControls && hasDualReceiver()}
        <div class="toolbar-sub-separator"></div>
        <div class="toolbar-group">
          <button class="toolbar-btn" class:active={scopeDual === true} disabled={scopeDual === null} onclick={toggleDual} title={moreText('dual.hint')}>DUAL</button>
          <!-- MOR-2658: the receiver button keeps its `receiver-value` slot
               (`4ch` covers `MAIN`/`SUB`) so a first reading cannot shift it. -->
          <button class="toolbar-btn receiver-value" disabled={scopeReceiver === null} onclick={switchReceiver} title={moreText('receiver.hint')}>
            <!-- MOR-2658: an unread receiver renders EMPTY — never a '—'. -->
            {scopeReceiver === null ? '' : (scopeReceiver === 1 ? 'SUB' : 'MAIN')}
          </button>
        </div>
      {/if}
    </div>
    {/if}
  {/if}
  <div class="toolbar-separator"></div>
  <!-- Group D: Display (neutral wash) -->
  <div class="toolbar-group-d">
    <div class="toolbar-group">
      <button class="toolbar-btn stacked-trace-key" class:active={stackedTrace} data-testid="scope-3d-toggle" aria-pressed={stackedTrace}
        disabled={stackedTraceUnavailable} title={stackedTraceTitle}
        onclick={() => setStackedTraceEnabled(!stackedTrace)}>3D</button>
      {#if !stackedTrace}
        <button class="toolbar-btn" class:active={enableAvg} title={moreText('average.hint')} onclick={() => (enableAvg = !enableAvg)}>AVG</button>
        <button class="toolbar-btn" class:active={enablePeakHold} title={moreText('peak.hint')} onclick={() => (enablePeakHold = !enablePeakHold)}>PEAK</button>
      {/if}
      <button class="toolbar-btn" class:active={enableSmooth} title={moreText('smooth.hint')} onclick={() => (enableSmooth = !enableSmooth)}>SMTH</button>
    </div>
    <div class="toolbar-sub-separator hide-mobile"></div>
    <div class="toolbar-group hide-mobile">
      <span class="toolbar-label">BRT</span>
      <button class="toolbar-btn small" title={moreText('brightness.hint')} onclick={() => (brtLevel = clampBrt(brtLevel, -5))}>−</button>
      <span class="toolbar-value ref-value">{brtLevel > 0 ? '+' : ''}{brtLevel}</span>
      <button class="toolbar-btn small" title={moreText('brightness.hint')} onclick={() => (brtLevel = clampBrt(brtLevel, 5))}>+</button>
    </div>
    <div class="toolbar-group display-gear-group show-mobile">
      <button
        class="toolbar-btn small"
        onclick={() => (showDisplayGear = !showDisplayGear)}
        title={hasCapability('scope') && !hideScopeControls ? moreText('display.hint') : moreText('display.brightnessHint')}
        aria-label="Display settings"
      >&#9881;</button>
      {#if showDisplayGear}
        <button type="button" class="popover-backdrop" onclick={() => (showDisplayGear = false)} aria-label="Close display settings"></button>
        <div class="display-gear-popover">
          <div class="gear-header">
            <span>Display</span>
            <button class="gear-close" onclick={() => (showDisplayGear = false)} aria-label="Close">×</button>
          </div>
          <div class="gear-row">
            <span class="gear-label">BRT</span>
            <button class="gear-btn" title={moreText('brightness.hint')} onclick={() => (brtLevel = clampBrt(brtLevel, -5))} aria-label="Decrease brightness">−</button>
            <span class="gear-value">{brtLevel > 0 ? '+' : ''}{brtLevel}</span>
            <button class="gear-btn" title={moreText('brightness.hint')} onclick={() => (brtLevel = clampBrt(brtLevel, 5))} aria-label="Increase brightness">+</button>
            <button class="gear-btn gear-btn-zero" title={moreText('brightness.hint')} onclick={() => (brtLevel = 0)} aria-label="Reset brightness">0</button>
          </div>
          {#if hasCapability('scope') && !hideScopeControls}
            <div class="gear-row">
              <span class="gear-label" title={useAutoFloor ? moreText('waterfallOffset') : undefined}>
                {useAutoFloor ? moreText('waterfallOffset.short') : 'REF'}
              </span>
              <button class="gear-btn" disabled={refDisabled} title={moreText(useAutoFloor ? 'waterfallOffset.hint' : 'ref.hint')} onclick={() => changeRef(-5)} aria-label="Decrease reference">−</button>
              <!-- MOR-2658: an unread REF renders EMPTY in the reserved
                   `.gear-value` slot — never a '—'. MOR-4605: while AUTO is
                   on the slot carries the local offset from the tracked
                   floor, not the radio readback. -->
              <span class="gear-value">{refText}</span>
              <button class="gear-btn" disabled={refDisabled} title={moreText(useAutoFloor ? 'waterfallOffset.hint' : 'ref.hint')} onclick={() => changeRef(5)} aria-label="Increase reference">+</button>
              <button class="gear-btn gear-btn-zero" disabled={refDisabled} title={moreText(useAutoFloor ? 'waterfallOffset.hint' : 'ref.hint')} onclick={() => changeRef(0)} aria-label="Reset reference">0</button>
              <!-- MOR-4605: the same client-side AUTO floor toggle as the
                   desktop REF cluster. -->
              <button type="button" class="gear-btn" class:active={autoFloor} aria-pressed={autoFloor}
                data-testid="scope-auto-floor-toggle-mobile"
                title={moreText('floor.hint')}
                onclick={() => (autoFloor = !autoFloor)} aria-label="Automatic waterfall noise floor">AUTO</button>
            </div>
          {/if}
        </div>
      {/if}
    </div>
    <div class="toolbar-sub-separator"></div>
    <div class="toolbar-group">
        <select class="toolbar-select" title={moreText('colours.hint')} bind:value={colorScheme}>
        <option value="classic">Classic</option>
        <option value="thermal">Thermal</option>
        <option value="grayscale">Gray</option>
      </select>
    </div>
    <div class="toolbar-sub-separator"></div>
    <div class="toolbar-group bands-group">
    <button class="toolbar-btn" class:active={showBandPlan} onclick={() => (showBandPlan = !showBandPlan)} title={controlTooltip('bandPlan')}>
      BANDS
    </button>
    {#if showBandPlan && availableLayers.length > 1}
      <button
        class="toolbar-btn small layer-toggle-btn"
        bind:this={layerToggleBtn}
        onclick={() => (layerDropdownOpen = !layerDropdownOpen)}
        title={moreText('layers.open')}
      >▾</button>
      {#if layerDropdownOpen}
        <button type="button" class="layer-dropdown-backdrop" onclick={() => (layerDropdownOpen = false)} aria-label="Close layer menu"></button>
        <!-- svelte-ignore a11y_no_static_element_interactions -->
        <div class="layer-dropdown" style={dropdownStyle}>
          {#if availableRegions.length > 1}
            <div class="dropdown-section-label">Region</div>
            <div class="region-selector">
              {#each availableRegions as region}
                <button
                  class="region-btn"
                  class:active={region === currentRegion}
                  title={moreText('region.hint')}
                  onclick={() => setRegion(region)}
                >{region}</button>
              {/each}
            </div>
            <div class="dropdown-divider"></div>
          {/if}
          <div class="dropdown-section-label">Layers</div>
          {#each availableLayers as layer}
            <label class="layer-option">
              <input
                type="checkbox"
                checked={isLayerVisible(hiddenLayers, layer.layer)}
                title={moreText('layers.hint')}
                onchange={() => toggleLayer(layer.layer)}
              />
              <span class="layer-name">{layer.name}</span>
            </label>
          {/each}
          <div class="dropdown-divider"></div>
          <button
            class="eibi-browser-btn"
            title={moreText('eibi.hint')}
            onclick={() => { showEiBi = true; layerDropdownOpen = false; }}
          >📻 EiBi Stations...</button>
        </div>
      {/if}
    {/if}
    </div>
  </div>
  {#if hasCapability('scope') && !hideScopeControls}
    <div class="toolbar-separator"></div>
    <!-- Group E: Settings (no wash) -->
    <div class="toolbar-group settings-group">
      <button class="toolbar-btn small" onclick={() => showSettings = !showSettings} title={moreText('title')}>&#9881;</button>
      {#if showSettings}
        <ScopeSettingsPopover onClose={() => showSettings = false} />
      {/if}
    </div>
  {/if}
  <div class="toolbar-spacer"></div>
  {/if}
  {#if scopeStatusIndicator}
    <!-- MOR-2545 PR2: the compact scope status indicator (tooltip carries
         the old status line's text, unread parts omitted). -->
    <span class="scope-status-host" data-testid="toolbar-scope-status">{@render scopeStatusIndicator()}</span>
  {/if}
  <!-- Group F: Actions (no wash) -->
  <button class="toolbar-btn icon-btn" onclick={() => (fullscreen = !fullscreen)}
    title={fullscreenTitle} aria-label={fullscreenTitle}>
    {fullscreen ? '✕' : '⛶'}
  </button>
</div>

<style>
  .spectrum-toolbar {
    display: flex;
    align-items: center;
    height: 32px;
    padding: 0 8px;
    background: linear-gradient(180deg, #2a2a2a 0%, #1e1e1e 100%);
    border-bottom: 1px solid var(--panel-border);
    gap: 4px;
    flex-shrink: 0;
    font-family: 'Roboto Mono', monospace;
    font-size: 11px;
    user-select: none;
  }

  .toolbar-group {
    display: flex;
    align-items: center;
    gap: 3px;
  }

  /* Group containers with wash backgrounds (visual grouping) */
  .toolbar-group-b,
  .toolbar-group-c,
  .toolbar-group-d {
    display: flex;
    align-items: center;
    gap: 3px;
    padding: 0 4px;
    border-radius: 3px;
    height: 24px;
  }

  .toolbar-group-b,
  .toolbar-group-c {
    /* Scope state — cyan wash */
    background: rgba(0, 212, 255, 0.03);
  }

  .toolbar-group-d {
    /* Display only — neutral wash */
    background: rgba(255, 255, 255, 0.02);
  }

  .semantic-scope-controls-host {
    min-width: 0;
    max-width: 100%;
    height: auto;
    flex: 1 1 auto;
    flex-wrap: wrap;
  }
  .semantic-scope-controls-host :global(.surface-zone),
  .semantic-scope-controls-host :global(.semantic-control-panel) { display: contents; }

  .semantic-scope-controls-host :global(.scope-controls-surface) {
    min-width: 0;
    max-width: 100%;
  }

  /* MOR-2545: the native surface is ONE nowrap row; the legacy
     external-appearance groups keep their former treatment. */
  .semantic-scope-controls-host :global(.scope-controls-row),
  .semantic-scope-controls-host :global(.scope-row),
  .semantic-scope-controls-host :global(.scope-stepper) {
    flex-wrap: nowrap;
    flex-shrink: 0;
    white-space: nowrap;
  }

  /* MOR-2545 PR3 — hosted one-row layout: the semantic row spans the strip
      (flex growth above) and its `scope-controls` query container owns
      EVERY overflow band (see scope-capsule.css). The strip's ONE ground is
      the scope section's own card token --v2-bg-card (round-2 finding 7:
      the row sheet also switches the surface's own card paint off, so the
      keys, SRC and ⛶ share it); the unhosted faces keep today's
      gradient. */
  .spectrum-toolbar.hosted { background: var(--v2-bg-card); }

  /* The raised-key family owns hover and lit text inside the hosted row: the
      PR1 lamp grammar's glow and brightness filter never reach it. */
  .semantic-scope-controls-host :global(.scope-flat-key[data-lit='true']) { text-shadow: none; }
  .semantic-scope-controls-host :global(.scope-flat-key:hover:not(:disabled)) { filter: none; }

  /* The row's STEP cycler: label + reserved-width value in the stepper's
     middle (click up / context-menu down). The capsule sheet sizes only
     the arrow keys (`:not(.step-cycler)`), so this natural width and the
     inherited 11 px stand unopposed (round-3 finding 1: the cycler sized
     16 px collapsed across both arrows and ‹ could not be clicked). */
  .step-cycler {
    width: auto;
    font-size: inherit;
    gap: 3px;
  }

  .step-cycler .step-wide-value {
    min-width: 48px;
  }

  /* The compact scope-status indicator seat: the zoned wrapper renders via
      display:contents so the indicator sits in the row itself. */
  .scope-status-host { display: contents; }
  .scope-status-host :global(.surface-zone) { display: contents; }
  /* Only the toolbar row uses the compact form: the surface's visible text
      readout span is hidden here; every other mount keeps it (see
      `ScopeDisplaySurface.svelte`). */
  .scope-status-host :global(.scope-display-text) { display: none; }
  /* PR #3598 finding 2, measured by the independent reviewer: the desktop-v2
      skin gives `.semantic-control-panel` `min-width: 0`, so the status chip
      shrank below its content and painted over the fullscreen key. The
      status slot must not shrink. */
  .scope-status-host :global(.semantic-control-panel) { flex-shrink: 0; }

  /* Band-plan layers block inside the More screen group (the unhosted row
     keeps its fixed-position layer dropdown above). */
  .more-layers { display: grid; gap: 4px; }
  .more-quick-key { display: contents; }
  .more-layers .region-selector { padding: 0; }
  .more-screen-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 4px 10px; padding: 5px 0; }
  /* The More STEP copy shows only while the row's STEP is hidden by the
      surface container's step band — the SAME literal scope-capsule.css
      hides the row's STEP with (container queries resolve on DOM ancestry,
      so the fixed-position panel still sees the container; the band value
      is pinned together with the sheet's by the component tests). */
  .toolbar-step-copy { display: none; }

  @container scope-controls (max-width: 320px) {
    .toolbar-step-copy { display: flex; }
  }

  .more-screen-row .scope-flat-key, .more-layers .scope-flat-key { white-space: normal; height: auto; min-height: 24px; text-transform: none; }

  .toolbar-separator {
    width: 2px;
    height: 20px;
    background: var(--panel-border);
    margin: 0 6px;
  }

  .toolbar-sub-separator {
    width: 1px;
    height: 14px;
    background: var(--panel-border);
    opacity: 0.5;
    margin: 0 4px;
  }

  .toolbar-spacer {
    flex: 1;
  }

  .toolbar-btn {
    display: flex;
    align-items: center;
    gap: 3px;
    padding: 2px 6px;
    background: transparent;
    border: 1px solid transparent;
    border-radius: 3px;
    color: var(--text-muted);
    font-family: inherit;
    font-size: inherit;
    cursor: pointer;
    white-space: nowrap;
    line-height: 1;
    height: 22px;
  }

  .toolbar-btn:hover {
    background: rgba(255, 255, 255, 0.08);
    color: var(--text);
  }

  .toolbar-btn.active {
    color: #00d4ff;
    border-color: rgba(0, 212, 255, 0.3);
    background: rgba(0, 212, 255, 0.1);
  }

  .toolbar-btn.small {
    padding: 2px 4px;
    min-width: 18px;
    justify-content: center;
  }

  .toolbar-label {
    color: var(--text-muted);
    text-transform: uppercase;
    letter-spacing: 0.05em;
    font-weight: 500;
  }

  .toolbar-value {
    color: var(--text);
    font-variant-numeric: tabular-nums;
    font-weight: 600;
  }

  .ref-value {
    /* MOR-2658: the value boxes stay reserved for unread AND each known
       value — `4ch` covers the widest text (`-30`, `+10`, `SLO`), so a
       first reading cannot shift the row. */
    display: inline-block;
    min-width: 4ch;
    text-align: center;
  }

  /* MOR-2658: the receiver button keeps its own reserved slot (`MAIN` is
     the widest text) so a first reading cannot shift the row. */
  .receiver-value {
    display: inline-block;
    min-width: 4ch;
    font-variant-numeric: tabular-nums;
    justify-content: center;
  }

  .step-control .toolbar-value {
    min-width: 48px;
    text-align: center;
  }

  /* Auto-step toggle keeps the amber tone the old passive badge used, so
     the "this is following the mode automatically" association carries
     over even though it is now a real, clickable control. */
  .auto-step-toggle.active {
    color: #fbbf24;
    border-color: rgba(251, 191, 36, 0.4);
    background: rgba(251, 191, 36, 0.12);
  }

  :global(.desktop-control-face.standard-face) .auto-step-toggle.active {
    color: var(--v2-text-bright, #fff);
    border-color: var(--v2-accent-cyan, #00d4ff);
    background: linear-gradient(180deg,
      var(--hw-gradient-top-1) 0%,
      var(--hw-gradient-top-2) 14%,
      var(--hw-gradient-mid) 52%,
      var(--hw-gradient-bottom) 100%);
  }

  .step-group {
    gap: 0 !important;
  }

  .step-arrow {
    font-size: 8px !important;
    padding: 2px 3px !important;
    min-width: 16px !important;
    color: var(--text-muted) !important;
    opacity: 0.6;
    transition: opacity 0.15s;
  }

  .step-arrow:hover {
    opacity: 1;
    color: #00d4ff !important;
  }

  :global(.desktop-control-face.standard-face) .step-arrow {
    color: var(--v2-text-subdued, var(--text-muted)) !important;
  }

  :global(.desktop-control-face.standard-face) .step-arrow:hover:not(:disabled) {
    color: var(--v2-text-bright, var(--text)) !important;
  }

  .toolbar-select {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 3px;
    color: var(--text-muted);
    font-family: inherit;
    font-size: inherit;
    cursor: pointer;
    padding: 2px 4px;
    height: 22px;
  }

  .toolbar-select:hover {
    background: rgba(255, 255, 255, 0.08);
    color: var(--text);
  }

  .icon-btn {
    font-size: 14px;
    width: 22px;
    height: 22px;
    justify-content: center;
    padding: 0;
  }

  .settings-group {
    position: relative;
  }

  .bands-group {
    position: relative;
  }

  .layer-toggle-btn {
    padding: 2px 3px !important;
    min-width: 16px !important;
    font-size: 9px !important;
  }

  .layer-dropdown-backdrop {
    position: fixed;
    inset: 0;
    top: var(--rp-chrome-top, 0px); /* MOR-3845 */
    z-index: 999;
    background: none;
    border: none;
    padding: 0;
    cursor: default;
  }

  .layer-dropdown {
    position: fixed;
    z-index: 1000;
    min-width: 180px;
    max-height: 70vh;
    overflow-y: auto;
    background: var(--v2-bg-darkest, #0a0a0f);
    border: 1px solid var(--v2-border, #2a2a3e);
    border-radius: 6px;
    padding: 4px 0;
    box-shadow: 0 8px 32px rgba(0, 0, 0, 0.6);
  }

  .layer-option {
    display: flex;
    align-items: center;
    gap: 6px;
    padding: 4px 10px;
    cursor: pointer;
    color: var(--v2-text-primary, #e0e0e0);
    font-size: 10px;
    white-space: nowrap;
  }

  .layer-option:hover {
    background: rgba(255, 255, 255, 0.08);
  }

  .layer-option input[type="checkbox"] {
    accent-color: #00d4ff;
    width: 12px;
    height: 12px;
  }

  .layer-name {
    font-family: 'Roboto Mono', monospace;
  }

  .dropdown-section-label {
    padding: 4px 10px 2px;
    color: var(--v2-text-dim, #666);
    font-size: 8px;
    text-transform: uppercase;
    letter-spacing: 0.1em;
    font-weight: 600;
  }

  .dropdown-divider {
    height: 1px;
    background: var(--v2-border, #2a2a3e);
    margin: 4px 0;
  }

  .region-selector {
    display: flex;
    gap: 2px;
    padding: 2px 8px 4px;
    flex-wrap: wrap;
  }

  .region-btn {
    padding: 2px 6px;
    font-size: 9px;
    font-family: 'Roboto Mono', monospace;
    background: transparent;
    border: 1px solid var(--v2-border, #2a2a3e);
    border-radius: 3px;
    color: var(--v2-text-dim, #888);
    cursor: pointer;
    white-space: nowrap;
  }

  .region-btn:hover {
    background: rgba(255, 255, 255, 0.08);
    color: var(--v2-text-primary, #e0e0e0);
  }

  .region-btn.active {
    /* MOR-6436 follow-up: the fixed cyan is 1.1-1.5:1 on the light popover
     * surfaces; the themed selected colour keeps dark themes on cyan. */
    color: var(--v2-text-selected, #00d4ff);
    border-color: rgba(0, 212, 255, 0.4);
    background: rgba(0, 212, 255, 0.1);
  }

  .eibi-browser-btn {
    display: block;
    width: calc(100% - 16px);
    margin: 4px 8px;
    padding: 5px 8px;
    font-size: 11px;
    font-family: 'Roboto Mono', monospace;
    background: rgba(192, 132, 252, 0.1);
    border: 1px solid rgba(192, 132, 252, 0.3);
    border-radius: 4px;
    color: var(--v2-text-violet);
    cursor: pointer;
    text-align: left;
  }

  .eibi-browser-btn:hover {
    background: rgba(192, 132, 252, 0.2);
  }

  /* ── Mobile: collapse BRT/REF into gear popover (issue #812) ── */
  .display-gear-group {
    position: relative;
  }

  .show-mobile {
    display: none;
  }

  @media (max-width: 640px) {
    .hide-mobile {
      display: none !important;
    }
    .show-mobile {
      display: flex;
    }
  }

  .popover-backdrop {
    position: fixed;
    inset: 0;
    top: var(--rp-chrome-top, 0px); /* MOR-3845 */
    z-index: 999;
    background: none;
    border: none;
    padding: 0;
    cursor: default;
  }

  .display-gear-popover {
    position: absolute;
    top: calc(100% + 4px);
    right: 0;
    z-index: 1000;
    min-width: 220px;
    background: var(--v2-bg-darkest, #0a0a0f);
    border: 1px solid var(--v2-border, #2a2a3e);
    border-radius: 6px;
    padding: 8px;
    box-shadow: 0 8px 32px rgba(0, 0, 0, 0.6);
    display: flex;
    flex-direction: column;
    gap: 8px;
  }

  .gear-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 2px 4px 6px;
    border-bottom: 1px solid var(--v2-border, #2a2a3e);
    color: var(--v2-text-primary, #e0e0e0);
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 0.08em;
  }

  .gear-close {
    min-width: 44px;
    min-height: 44px;
    background: transparent;
    border: none;
    color: var(--v2-text-dim, #888);
    font-size: 20px;
    cursor: pointer;
    line-height: 1;
  }

  .gear-row {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .gear-label {
    flex: 0 0 40px;
    color: var(--v2-text-popover-muted);
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    font-weight: 500;
  }

  .gear-btn {
    min-width: 44px;
    min-height: 44px;
    background: transparent;
    border: 1px solid var(--v2-border, #2a2a3e);
    border-radius: 4px;
    color: var(--v2-text-primary, #e0e0e0);
    font-family: inherit;
    font-size: 14px;
    font-weight: 600;
    cursor: pointer;
  }

  .gear-btn:hover,
  .gear-btn:active {
    background: rgba(0, 212, 255, 0.1);
    border-color: rgba(0, 212, 255, 0.4);
    /* MOR-6436 follow-up: the fixed cyan is 1.1-1.5:1 on the light popover
     * surfaces; the themed selected colour keeps dark themes on cyan. */
    color: var(--v2-text-selected, #00d4ff);
  }

  /* MOR-4605: the latched AUTO state mirrors the toolbar's active key. */
  .gear-btn.active {
    /* MOR-6436 follow-up: same themed selected colour as above. */
    color: var(--v2-text-selected, #00d4ff);
    border-color: rgba(0, 212, 255, 0.3);
    background: rgba(0, 212, 255, 0.1);
  }

  .gear-btn-zero {
    font-size: 12px;
    opacity: 0.75;
  }

  .gear-value {
    flex: 1;
    text-align: center;
    color: var(--v2-text-primary, #e0e0e0);
    font-variant-numeric: tabular-nums;
    font-weight: 600;
    font-size: 13px;
    min-width: 36px;
  }
</style>
