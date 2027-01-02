<script lang="ts">
  // MOR-5791 C2 — the spectrum and 3D preferences that are kept for the
  // browser, as cards of Settings → Appearance and tuning.
  //
  // Every row is bound to the store the panorama's More menu writes: the
  // tuning step (`stores/tuning.svelte.ts`), the band-plan region
  // (`stores/band-plan-region.svelte.ts`) and the 3D view with its ten display
  // adjustments (`stores/stacked-trace.svelte.ts`). One owner per value and no
  // copy of the state: a change made here shows in the panorama at once, and
  // the other way round. The More menu keeps the controls that only inspect or
  // adjust the current reception (average, peak, smoothing, brightness, the
  // waterfall colours, the overlay and the rest); none of them is repeated
  // here.
  //
  // MOR-6325 — the card layout of the rebuilt desktop Settings dialog: the
  // step and scope cards stay open, the 3D detail card stays folded by
  // default, through the same shared collapse store as before.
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
  import UiSelect, { type UiSelectOption } from '../ui/UiSelect.svelte';
  import UiCheckbox from '../ui/UiCheckbox.svelte';
  import UiButton from '../ui/UiButton.svelte';

  /** The short cards stay open; the ten 3D adjustments start folded. */
  const GROUP_DEFAULT_COLLAPSED: Record<'depth', boolean> = { depth: true };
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
  /** The picked-but-unconfirmed region, shown while the server answers. */
  let regionDraft = $state<string | null>(null);
  let resetOpen = $state(false);

  onMount(() => {
    // The panorama loads the region too, and concurrent callers share one
    // request. Loading it here keeps the row truthful when no panorama is mounted.
    void loadBandPlanConfig().then(() => {
      if (getBandPlanRegion() === null) regionStatus = 'failed';
    });
  });

  const depthPanelId = 'settings-spectrum-depth';

  function depthOpen(): boolean {
    return !readPanelCollapsed(depthPanelId, GROUP_DEFAULT_COLLAPSED.depth);
  }

  function toggleDepth(event: MouseEvent): void {
    const details = (event.currentTarget as HTMLElement).closest('details');
    if (!details) return;
    event.preventDefault();
    details.open = !details.open;
    savePanelCollapsed(depthPanelId, !details.open);
  }

  function stepLabel(hz: number): string {
    return t(hz >= 1000 ? 'core.scope.more.step.khz' : 'core.scope.more.step.hz',
      { value: hz >= 1000 ? hz / 1000 : hz });
  }

  const stepOptions = $derived<UiSelectOption[]>(
    TUNING_STEPS.map((hz) => ({ value: String(hz), label: stepLabel(hz) })),
  );

  function chooseStep(value: string): void {
    // A manual step is remembered for the band class and mode family; it no
    // longer turns the automatic step off (MOR-7236).
    setTuningStep(Number(value));
  }

  function setAuto(checked: boolean): void {
    setAutoStep(checked);
  }

  function setStacked(checked: boolean): void {
    setStackedTraceEnabled(checked);
  }

  function regionLabel(id: string): string {
    return NAMED_REGIONS.includes(id)
      ? t(`core.scope.more.region.option.${id}`)
      : t('core.scope.more.value', { value: id });
  }

  const regionOptions = $derived<UiSelectOption[]>([
    ...(region === null
      ? [{
        value: '',
        label: t(regionStatus === 'loading' ? 'core.scope.more.bands.loading' : 'core.scope.more.bands.failed'),
      }]
      : []),
    ...regionChoices.map((id) => ({ value: id, label: regionLabel(id) })),
  ]);

  async function chooseRegion(value: string): Promise<void> {
    if (value === '') return;
    // One change at a time. Two requests in flight together can be answered
    // out of order, and the row would then show a region the server did not keep.
    regionDraft = value;
    regionBusy = true;
    regionError = null;
    const changed = await selectBandPlanRegion(value);
    regionBusy = false;
    // The draft clears only once the server answered: a refusal falls back to
    // the confirmed region on view (the prop changes, so the shared select
    // follows), never the one just picked.
    regionDraft = null;
    regionError = changed ? null : t('core.scope.preferences.regionChangeFailed');
    if (!changed) console.error(`[settings] band plan region change to ${value} was refused`);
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
  <section class="sp-card" data-testid="spectrum-pref-group-step" aria-labelledby={`${uid}-step-title`}>
    <h3 class="sp-card-title" id={`${uid}-step-title`}>{t('core.scope.preferences.group.step')}</h3>
    <div class="sp-rows">
      <div class="sp-row is-switch-row">
        <div class="sp-copy" title={t('core.scope.more.autoStep.hint')}>
          <span class="sp-row-title">{t('core.scope.more.autoStep')}</span>
        </div>
        <div class="sp-control sp-control-switch">
          <UiCheckbox
            appearance="switch"
            label={t('core.scope.more.autoStep')}
            title={t('core.scope.more.autoStep.hint')}
            checked={autoStep}
            testid="spectrum-pref-auto-step"
            onchange={setAuto}
          />
        </div>
      </div>
      <div class="sp-row">
        <div class="sp-copy" title={t('core.scope.more.step.hint')}>
          <span class="sp-row-title" id={`${uid}-step-label`}>{t('core.scope.more.step')}</span>
        </div>
        <div class="sp-control">
          <UiSelect
            ariaLabel={t('core.scope.more.step')}
            title={t('core.scope.more.step.hint')}
            options={stepOptions}
            value={String(stepHz)}
            testid="spectrum-pref-step"
            onchange={chooseStep}
          />
        </div>
      </div>
    </div>
  </section>

  <section class="sp-card" data-testid="spectrum-pref-group-scope" aria-labelledby={`${uid}-scope-title`}>
    <h3 class="sp-card-title" id={`${uid}-scope-title`}>{t('core.scope.preferences.group.scope')}</h3>
    <div class="sp-rows">
      <div class="sp-row">
        <div class="sp-copy" title={t('core.scope.more.region.hint')}>
          <span class="sp-row-title" id={`${uid}-region-label`}>{t('core.scope.more.region')}</span>
        </div>
        <div class="sp-control">
          <UiSelect
            ariaLabel={t('core.scope.more.region')}
            title={t('core.scope.more.region.hint')}
            options={regionOptions}
            value={regionDraft ?? region ?? ''}
            disabled={regionBusy || regionChoices.length === 0}
            describedby={regionError ? `${uid}-region-error` : undefined}
            testid="spectrum-pref-region"
            onchange={chooseRegion}
          />
          {#if regionError}
            <p class="sp-error" id={`${uid}-region-error`} role="alert" data-testid="spectrum-pref-region-error">{regionError}</p>
          {/if}
        </div>
      </div>
      <div class="sp-row is-switch-row">
        <div class="sp-copy" title={t('core.scope.more.stacked.hint')}>
          <span class="sp-row-title">{t('core.scope.more.stacked')}</span>
        </div>
        <div class="sp-control sp-control-switch">
          <UiCheckbox
            appearance="switch"
            label={t('core.scope.more.stacked')}
            title={t('core.scope.more.stacked.hint')}
            checked={stacked}
            disabled={stackedUnavailable}
            describedby={stackedUnavailable ? `${uid}-stacked-reason` : undefined}
            testid="spectrum-pref-stacked"
            onchange={setStacked}
          />
        </div>
        {#if stackedUnavailable}
          <p class="sp-reason" id={`${uid}-stacked-reason`} data-testid="spectrum-pref-stacked-reason">{t('core.scope.stackedTrace.unavailable')}</p>
        {/if}
      </div>
    </div>
  </section>

  <details class="sp-card" data-testid="spectrum-pref-group-depth" open={depthOpen()}>
    <summary class="sp-fold ui-focus-ring" title={t('core.scope.preferences.group.depth.hint')} onclick={(event) => toggleDepth(event)}>
      <h3 class="sp-card-title">{t('core.scope.preferences.group.depth')}</h3>
      <svg class="sp-chevron" viewBox="0 0 12 7" aria-hidden="true"><path d="M1 1l5 5 5-5" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" /></svg>
    </summary>
    <div class="sp-rows">
      {#each stackedTraceTunables as item (item.key)}
        {@const inputId = `${uid}-tune-${item.key}`}
        <div class="sp-row">
          <div class="sp-copy" title={t(`core.scope.stackedTrace.tune.${item.key}.hint`)}>
            <label class="sp-row-title" for={inputId}>{t(`core.scope.stackedTrace.tune.${item.key}`)}</label>
          </div>
          <div class="sp-control">
            <div class="sp-range">
              <input {...FEEDBACK_INTEGRATED} type="range" id={inputId} title={t(`core.scope.stackedTrace.tune.${item.key}.hint`)} data-testid={`spectrum-pref-tune-${item.key}`}
                data-setting={item.key} min={item.min} max={item.max} step={item.step} value={settings[item.key]}
                oninput={(event) => setStackedTraceSettings({ [item.key]: Number(event.currentTarget.value) })} />
              <output for={inputId}>{Number(settings[item.key].toFixed(2))}</output>
            </div>
          </div>
        </div>
      {/each}
      <div class="sp-actions">
        <UiButton testid="spectrum-pref-reset" title={t('core.scope.preferences.depth.reset.hint')} onclick={() => (resetOpen = true)}>
          {#snippet children()}{t('core.scope.preferences.depth.reset')}{/snippet}
        </UiButton>
      </div>
    </div>
  </details>

  <ConfirmDialog open={resetOpen} message={t('core.scope.preferences.depth.resetConfirm')}
    confirmLabel={t('core.scope.preferences.depth.reset')} cancelLabel={t('common.action.cancel')}
    onConfirm={confirmReset} onCancel={() => (resetOpen = false)} />
</div>

<style>
  /* MOR-6325: every group is a card of the dialog — a box with a header strip
     and rows (the title on the left, the control in one fixed column on
     the right), separated by lines. On/off settings are switches. */
  .spectrum-preferences {
    display: flex;
    flex-direction: column;
    gap: 14px;
    min-width: 0;
  }

  .sp-card {
    min-width: 0;
    border: 1px solid var(--ui-line);
    border-radius: var(--ui-radius);
    background: var(--ui-surface);
    overflow: clip;
  }

  .sp-card-title {
    margin: 0;
    font-size: 19px;
    font-weight: 700;
    color: var(--ui-text);
    overflow-wrap: anywhere;
  }

  section.sp-card > .sp-card-title {
    background: var(--ui-surface-soft);
    padding: 14px 18px;
  }

  .sp-fold {
    display: flex;
    align-items: center;
    gap: 8px;
    background: var(--ui-surface-soft);
    padding: 14px 18px;
    cursor: pointer;
    list-style: none;
    user-select: none;
  }

  .sp-fold::-webkit-details-marker {
    display: none;
  }

  .sp-fold > .sp-card-title {
    flex: 1;
  }

  .sp-chevron {
    flex: none;
    width: 12px;
    height: 7px;
    color: var(--ui-text-soft);
  }

  details[open] > .sp-fold > .sp-chevron {
    transform: rotate(180deg);
  }

  .sp-rows {
    display: flex;
    flex-direction: column;
    min-width: 0;
  }

  .sp-row {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(200px, 38%);
    gap: 4px 16px;
    align-items: center;
    min-width: 0;
    padding: 13px 18px;
    border-top: 1px solid var(--ui-line);
  }

  .sp-copy {
    min-width: 0;
  }

  .sp-row-title {
    font-size: 16px;
    font-weight: 650;
    color: var(--ui-text);
    overflow-wrap: anywhere;
  }

  label.sp-row-title {
    cursor: pointer;
  }

  .sp-reason {
    margin: 0;
    font-size: 13px;
    line-height: 1.4;
    color: var(--ui-accent);
    grid-column: 1 / -1;
  }

  .sp-error {
    margin: 4px 0 0;
    font-size: 13px;
    line-height: 1.4;
    color: var(--ui-danger);
  }

  .sp-control {
    min-width: 0;
  }

  .sp-control-switch {
    justify-self: end;
  }

  .sp-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    padding: 13px 18px;
    border-top: 1px solid var(--ui-line);
  }

  .sp-range {
    display: flex;
    align-items: center;
    gap: 8px;
    width: 100%;
  }

  /* The keyboard focus ring of a range slider is the shared app.css rule (MOR-2522). */
  .sp-range input {
    flex: 1;
    min-width: 0;
    accent-color: var(--ui-accent);
  }

  .sp-range output {
    flex: none;
    min-width: 3.5em;
    text-align: right;
    font-size: 12px;
    font-variant-numeric: tabular-nums;
    color: var(--ui-text);
  }

  @container settings-page (max-width: 600px) {
    .sp-row {
      grid-template-columns: minmax(0, 1fr);
    }

    .sp-row.is-switch-row {
      grid-template-columns: minmax(0, 1fr) auto;
    }
  }
</style>
