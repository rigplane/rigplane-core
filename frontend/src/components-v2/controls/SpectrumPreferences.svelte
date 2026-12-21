<script lang="ts">
  // MOR-5791 C2 — the spectrum and 3D preferences that are kept for the
  // browser, as rows of Settings → Appearance and tuning.
  //
  // Every row is bound to the store the panorama's More menu writes: the
  // tuning step (`stores/tuning.svelte.ts`), the band-plan region
  // (`stores/band-plan-region.svelte.ts`) and the 3D view with its ten display
  // adjustments (`stores/stacked-trace.svelte.ts`). One owner per value and no
  // copy of the state: a change made here shows in the panorama at once, and
  // the other way round. The More menu keeps the controls that only inspect or
  // adjust the current reception (average, peak, smoothing, brightness, the
  // overlay and the rest); none of them is repeated here.
  //
  // The waterfall colours are listed but read-only: that choice has no stored
  // preference yet, so the row says so instead of offering a selection that
  // would be forgotten on reload.
  import { onMount } from 'svelte';
  import { t } from '$lib/i18n';
  import { readPanelCollapsed, savePanelCollapsed } from '$lib/stores/panel-collapse';
  import {
    TUNING_STEPS, getTuningStep, isAutoStep, setAutoStep, setTuningStep,
  } from '$lib/stores/tuning.svelte';
  import {
    getAvailableBandPlanRegions, getBandPlanRegion, loadBandPlanConfig, selectBandPlanRegion,
  } from '$lib/stores/band-plan-region.svelte';
  import {
    isStackedTraceEnabled, isStackedTraceUnavailable, setStackedTraceEnabled, setStackedTraceSettings,
    stackedTraceSettings,
  } from '$lib/stores/stacked-trace.svelte';
  import { stackedTraceTunables } from '$lib/renderers/stacked-trace-geometry';
  import ConfirmDialog from '../dialogs/ConfirmDialog.svelte';

  type GroupId = 'step' | 'scope' | 'depth';
  /** The short groups start open; the ten 3D adjustments start folded. */
  const GROUP_DEFAULT_COLLAPSED: Record<GroupId, boolean> = { step: false, scope: false, depth: true };
  /** The regions the catalog names. Any other id the server offers is shown as it is. */
  const NAMED_REGIONS: readonly string[] = ['US', 'IARU-R1', 'IARU-R2', 'IARU-R3'];
  /**
   * MOR-1713 control-feedback policy: the 3D sliders keep their value in the
   * browser and show it beside the track. Nothing is sent to a radio.
   */
  const FEEDBACK_INTEGRATED = { 'feedback-policy': 'feedback-integrated' } as const;

  const uid = $props.id();

  let stepHz = $derived(getTuningStep());
  let autoStep = $derived(isAutoStep());
  let settings = $derived(stackedTraceSettings());
  let stacked = $derived(isStackedTraceEnabled());
  let stackedUnavailable = $derived(isStackedTraceUnavailable());
  let region = $derived(getBandPlanRegion());
  /** The offered regions, each once, with the region in effect kept first when the list does not name it. */
  let regionChoices = $derived.by(() => {
    const offered = [...new Set(getAvailableBandPlanRegions().filter((id) => id !== ''))];
    return region !== null && !offered.includes(region) ? [region, ...offered] : offered;
  });
  let regionStatus = $state<'loading' | 'failed'>('loading');
  let regionBusy = $state(false);
  let regionError = $state<string | null>(null);
  let resetOpen = $state(false);

  onMount(() => {
    // The panorama loads the region too, and concurrent callers share one
    // request. Loading it here keeps the row truthful when no panorama is mounted.
    void loadBandPlanConfig().then(() => {
      if (getBandPlanRegion() === null) regionStatus = 'failed';
    });
  });

  const panelId = (id: GroupId): string => `settings-spectrum-${id}`;

  function groupOpen(id: GroupId): boolean {
    return !readPanelCollapsed(panelId(id), GROUP_DEFAULT_COLLAPSED[id]);
  }

  function toggleGroup(event: MouseEvent, id: GroupId): void {
    const details = (event.currentTarget as HTMLElement).closest('details');
    if (!details) return;
    event.preventDefault();
    details.open = !details.open;
    savePanelCollapsed(panelId(id), !details.open);
  }

  function stepLabel(hz: number): string {
    return t(hz >= 1000 ? 'core.scope.more.step.khz' : 'core.scope.more.step.hz',
      { value: hz >= 1000 ? hz / 1000 : hz });
  }

  function chooseStep(event: Event): void {
    // A manual step turns the automatic one off, exactly as the More menu's stepper does.
    setTuningStep(Number((event.currentTarget as HTMLSelectElement).value));
  }

  function setAuto(event: Event): void {
    setAutoStep((event.currentTarget as HTMLInputElement).checked);
  }

  function setStacked(event: Event): void {
    setStackedTraceEnabled((event.currentTarget as HTMLInputElement).checked);
  }

  function regionLabel(id: string): string {
    return NAMED_REGIONS.includes(id)
      ? t(`core.scope.more.region.option.${id}`)
      : t('core.scope.more.value', { value: id });
  }

  async function chooseRegion(event: Event): Promise<void> {
    // `currentTarget` is gone once the first await yields: keep the element.
    const select = event.currentTarget as HTMLSelectElement;
    const next = select.value;
    if (next === '') return;
    // One change at a time. Two requests in flight together can be answered
    // out of order, and the row would then show a region the server did not keep.
    regionBusy = true;
    regionError = null;
    const changed = await selectBandPlanRegion(next);
    regionBusy = false;
    // The row shows the region the server confirmed, never the one just picked.
    select.value = getBandPlanRegion() ?? '';
    regionError = changed ? null : t('core.scope.preferences.regionChangeFailed');
    if (!changed) console.error(`[settings] band plan region change to ${next} was refused`);
  }

  function confirmReset(): void {
    setStackedTraceSettings(null);
    resetOpen = false;
  }

  function keepEscapeHere(event: KeyboardEvent): void {
    if (!resetOpen || event.key !== 'Escape') return;
    // The Settings dialog around this component closes on any Escape that
    // reaches it. While the reset confirmation is open, the key cancels that
    // confirmation alone, so it stops here and never reaches the dialog.
    event.preventDefault();
    event.stopPropagation();
    resetOpen = false;
  }
</script>

<!-- svelte-ignore a11y_no_static_element_interactions -->
<div class="spectrum-preferences" data-testid="spectrum-preferences" onkeydown={keepEscapeHere}>
  <details class="pref-group" data-testid="spectrum-pref-group-step" open={groupOpen('step')}>
    <summary onclick={(event) => toggleGroup(event, 'step')}>
      <span class="pref-group-title">{t('core.scope.preferences.group.step')}</span>
    </summary>
    <div class="pref-rows">
      <div class="pref-row">
        <div class="pref-copy">
          <label class="pref-check">
            <input type="checkbox" data-testid="spectrum-pref-auto-step" checked={autoStep} onchange={setAuto} />
            <span>{t('core.scope.more.autoStep')}</span>
          </label>
          <p class="pref-hint">{t('core.scope.more.autoStep.hint')}</p>
        </div>
      </div>
      <div class="pref-row">
        <div class="pref-copy">
          <label class="pref-label" for={`${uid}-step`}>{t('core.scope.more.step')}</label>
          <p class="pref-hint" id={`${uid}-step-hint`}>{t('core.scope.more.step.hint')}</p>
        </div>
        <select class="pref-select" id={`${uid}-step`} data-testid="spectrum-pref-step"
          aria-describedby={`${uid}-step-hint`} value={stepHz} onchange={chooseStep}>
          {#each TUNING_STEPS as hz (hz)}
            <option value={hz}>{stepLabel(hz)}</option>
          {/each}
        </select>
      </div>
    </div>
  </details>

  <details class="pref-group" data-testid="spectrum-pref-group-scope" open={groupOpen('scope')}>
    <summary onclick={(event) => toggleGroup(event, 'scope')}>
      <span class="pref-group-title">{t('core.scope.preferences.group.scope')}</span>
    </summary>
    <div class="pref-rows">
      <div class="pref-row" data-testid="spectrum-pref-colours">
        <div class="pref-copy">
          <span class="pref-label">{t('core.scope.more.colours')}</span>
          <p class="pref-hint">{t('core.scope.more.colours.hint')}</p>
        </div>
        <p class="pref-reason" data-testid="spectrum-pref-colours-reason">{t('core.scope.preferences.colours.notSaved')}</p>
      </div>
      <div class="pref-row">
        <div class="pref-copy">
          <label class="pref-label" for={`${uid}-region`}>{t('core.scope.more.region')}</label>
          <p class="pref-hint" id={`${uid}-region-hint`}>{t('core.scope.more.region.hint')}</p>
        </div>
        <div class="pref-control">
          <select class="pref-select" id={`${uid}-region`} data-testid="spectrum-pref-region"
            aria-describedby={`${uid}-region-hint${regionError ? ` ${uid}-region-error` : ''}`}
            disabled={regionBusy || regionChoices.length === 0} value={region ?? ''} onchange={chooseRegion}>
            {#if region === null}
              <option value="">{t(regionStatus === 'loading' ? 'core.scope.more.bands.loading' : 'core.scope.more.bands.failed')}</option>
            {/if}
            {#each regionChoices as id (id)}
              <option value={id}>{regionLabel(id)}</option>
            {/each}
          </select>
          {#if regionError}
            <p class="pref-error" id={`${uid}-region-error`} role="alert" data-testid="spectrum-pref-region-error">{regionError}</p>
          {/if}
        </div>
      </div>
      <div class="pref-row">
        <div class="pref-copy">
          <label class="pref-check">
            <input type="checkbox" data-testid="spectrum-pref-stacked" checked={stacked}
              disabled={stackedUnavailable}
              aria-describedby={stackedUnavailable ? `${uid}-stacked-reason` : undefined}
              onchange={setStacked} />
            <span>{t('core.scope.more.stacked')}</span>
          </label>
          <p class="pref-hint">{t('core.scope.more.stacked.hint')}</p>
          {#if stackedUnavailable}
            <p class="pref-reason" id={`${uid}-stacked-reason`} data-testid="spectrum-pref-stacked-reason">{t('core.scope.stackedTrace.unavailable')}</p>
          {/if}
        </div>
      </div>
    </div>
  </details>

  <details class="pref-group" data-testid="spectrum-pref-group-depth" open={groupOpen('depth')}>
    <summary onclick={(event) => toggleGroup(event, 'depth')}>
      <span class="pref-group-title">{t('core.scope.preferences.group.depth')}</span>
    </summary>
    <div class="pref-rows">
      {#each stackedTraceTunables as item (item.key)}
        {@const inputId = `${uid}-tune-${item.key}`}
        <div class="pref-row">
          <label class="pref-label" for={inputId}>{t(`core.scope.stackedTrace.tune.${item.key}`)}</label>
          <div class="pref-range">
            <input {...FEEDBACK_INTEGRATED} type="range" id={inputId} data-testid={`spectrum-pref-tune-${item.key}`}
              data-setting={item.key} min={item.min} max={item.max} step={item.step} value={settings[item.key]}
              oninput={(event) => setStackedTraceSettings({ [item.key]: Number(event.currentTarget.value) })} />
            <output for={inputId}>{Number(settings[item.key].toFixed(2))}</output>
          </div>
        </div>
      {/each}
      <div class="pref-footer">
        <button type="button" class="pref-button" data-testid="spectrum-pref-reset" onclick={() => (resetOpen = true)}>
          {t('core.scope.preferences.depth.reset')}
        </button>
      </div>
    </div>
  </details>

  <ConfirmDialog open={resetOpen} message={t('core.scope.preferences.depth.resetConfirm')}
    confirmLabel={t('core.scope.preferences.depth.reset')} cancelLabel={t('common.action.cancel')}
    onConfirm={confirmReset} onCancel={() => (resetOpen = false)} />
</div>

<style>
  .spectrum-preferences {
    display: flex;
    flex-direction: column;
    gap: 10px;
    margin: 10px 0;
    padding: 10px 0;
    border-block: 1px solid var(--v2-collapsible-border);
    font-family: 'Roboto Mono', monospace;
    font-size: 11px;
    color: var(--v2-text-secondary, #aaa);
  }

  .pref-group {
    border: 1px solid var(--v2-collapsible-border);
    border-radius: 4px;
    background: var(--v2-collapsible-bg);
    overflow: hidden;
  }

  .pref-group > summary {
    display: flex;
    align-items: center;
    gap: 6px;
    padding: 5px 8px;
    background: var(--v2-collapsible-header-bg);
    border-bottom: 1px solid var(--v2-collapsible-border);
    color: var(--v2-collapsible-header-text);
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    cursor: pointer;
    list-style: none;
    user-select: none;
  }

  .pref-group > summary::-webkit-details-marker {
    display: none;
  }

  .pref-group > summary::after {
    content: '▸';
    margin-left: auto;
    color: var(--v2-collapsible-chevron);
    font-size: 10px;
  }

  .pref-group[open] > summary::after {
    content: '▾';
  }

  .pref-group > summary:hover {
    background: var(--v2-collapsible-header-hover-bg);
  }

  .pref-rows {
    display: flex;
    flex-direction: column;
    gap: 10px;
    padding: 10px 8px;
  }

  .pref-row {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 6px 12px;
  }

  .pref-copy {
    flex: 1 1 12rem;
    min-width: 0;
  }

  .pref-label {
    font-size: 11px;
    font-weight: 600;
    color: var(--v2-text-secondary, #aaa);
  }

  .pref-check {
    display: flex;
    align-items: center;
    gap: 8px;
    min-height: 24px;
    font-size: 12px;
    color: var(--v2-text-primary, #fff);
    cursor: pointer;
  }

  .pref-hint {
    margin: 2px 0 0;
    font-size: 10px;
    line-height: 1.4;
    color: var(--v2-text-dim, #888);
  }

  .pref-reason {
    margin: 2px 0 0;
    font-size: 10px;
    line-height: 1.4;
    color: var(--v2-accent-yellow, #eab308);
  }

  .pref-error {
    margin: 4px 0 0;
    font-size: 10px;
    line-height: 1.4;
    color: var(--v2-accent-red, #ef4444);
  }

  .pref-control {
    display: flex;
    flex-direction: column;
    align-items: flex-end;
    flex: 0 1 auto;
    max-width: 100%;
  }

  .pref-select {
    min-width: 0;
    max-width: 100%;
    padding: 5px 8px;
    background: var(--v2-bg-input, #1a1a2e);
    border: 1px solid var(--v2-border, #2a2a3e);
    border-radius: 3px;
    color: var(--v2-text-primary, #fff);
    font: inherit;
    font-size: 12px;
  }

  .pref-select option {
    background: var(--v2-bg-input, #1a1a2e);
    color: var(--v2-text-primary, #fff);
  }

  .pref-range {
    display: flex;
    align-items: center;
    gap: 8px;
    flex: 0 1 auto;
  }

  /* The keyboard focus ring of a range slider is the shared app.css rule (MOR-2522). */
  .pref-range input {
    width: 9rem;
    accent-color: var(--v2-accent-cyan, #06b6d4);
  }

  .pref-range output {
    min-width: 3.5em;
    text-align: right;
    font-variant-numeric: tabular-nums;
    color: var(--v2-text-primary, #fff);
  }

  .pref-footer {
    display: flex;
    justify-content: flex-end;
  }

  .pref-button {
    background: var(--v2-bg-input, #1a1a2e);
    border: 1px solid var(--v2-border, #2a2a3e);
    border-radius: 3px;
    color: var(--v2-text-primary, #fff);
    padding: 5px 10px;
    font: inherit;
    font-size: 11px;
    cursor: pointer;
  }

  .pref-button:hover {
    border-color: var(--v2-accent-cyan, #06b6d4);
  }

  /* Keyboard focus lights the text. app.css removes outlines everywhere and
     the focus ring token belongs to the value controls (MOR-2522); the range
     sliders light from the shared app.css rule. */
  .pref-group > summary:focus-visible .pref-group-title,
  .pref-button:focus-visible,
  .pref-select:focus-visible,
  .pref-check:focus-within {
    color: var(--v2-accent-cyan, #06b6d4);
    text-decoration: underline;
  }
</style>
