<script lang="ts">
  import { controlTooltip, type ControlTooltipName } from '$lib/i18n/control-tooltip';
  import { onDestroy, type Snippet } from 'svelte';
  import { t } from '$lib/i18n';
  import type { ScalarAppearance } from '../../component-kit-api/src/index';
  import { ValueControl } from '../components-v2/controls/value-control';
  import type { HBarIssuedStatusPresentation, HBarIssuedStatusSnapshot }
    from '../components-v2/controls/value-control/skin';
  import { bindChoiceInstrument, usable } from '../primitives/control-instruments/control-instrument-behavior';
  import {
    createContinuousScalar,
    createRenderedNativeRangeContinuousScalarPolicy,
    type ContinuousScalarInput,
    type ScalarDomain,
  } from '../primitives/scalar/continuous-scalar.svelte';
  import { rawToPercentDisplay } from '../primitives/scalar/value-control-core';
  import { NOTCH_WIDTH_LABELS, formatAgcTime } from '../components-v2/panels/dsp-panel-logic';
  import { disabledFieldReasonText } from './disabled-reason';
  import InstrumentPlacement from './InstrumentPlacement.svelte';
  import { finiteValue, valueText } from '../primitives/reading-text';
  import type { NotchWidthChoice } from '../lib/types/capabilities';
  import type { RadioViewModel } from './radio-view-model';
  import { DSP_SCALAR_FIELDS, type DspScalarFeedback, type DspScalarField,
    type DspScalarHandles, type DspScalarPresentation } from './dsp-scalars';

  interface Props {
    view: RadioViewModel | null;
    feedback: DspScalarFeedback;
    nbLevelMax?: number;
    nbLevelPercent?: boolean;
    /**
     * MOR-1685 — profile-declared Manual Notch Width choices. A non-empty
     * list renders `manualNotchWidth` as a choice group (labels and values
     * from the list); empty/absent keeps the existing scalar.
     */
    notchWidthChoices?: readonly NotchWidthChoice[];
    pendingNotchWidth?: number | null;
    onLevelChange?: (field: DspScalarField, value: number) => void;
    scalarAppearance?: ScalarAppearance;
    presentationIsCurrent?: () => boolean;
    children: Snippet<[DspScalarHandles]>;
  }

  let { view, feedback, nbLevelMax = 255, nbLevelPercent = false, notchWidthChoices,
    pendingNotchWidth = null, onLevelChange, scalarAppearance, presentationIsCurrent, children }: Props = $props();
  let dsp = $derived(view?.dsp);

  const TOOLTIPS = {
    nbLevel: 'nbLevel', nbDepth: 'nbDepth', nbWidth: 'nbWidth', nrLevel: 'nrLevel',
    notchFreq: 'notchPosition', manualNotchWidth: 'notchWidth', agcTimeConstant: 'agcTimeLevel',
  } as const satisfies Record<DspScalarField, ControlTooltipName>;
  const LABELS = {
    nbLevel: 'NB level', nbDepth: 'NB depth', nbWidth: 'NB width', nrLevel: 'NR level',
    notchFreq: 'Notch position', manualNotchWidth: 'Notch width', agcTimeConstant: 'AGC time',
  } as const;
  const COMMANDS = {
    nbLevel: 'set_nb_level', nbDepth: 'set_nb_depth', nbWidth: 'set_nb_width',
    nrLevel: 'set_nr_level', notchFreq: 'set_notch_filter',
    manualNotchWidth: 'set_manual_notch_width', agcTimeConstant: 'set_agc_time_constant',
  } as const;
  const feedbackIntegratedControl = { 'feedback-policy': 'feedback-integrated' } as const;
  const safeInteger = (value: unknown): value is number =>
    typeof value === 'number' && Number.isSafeInteger(value);

  function domain(field: DspScalarField): Readonly<{ domain: ScalarDomain; valid: boolean }> {
    if (field === 'nrLevel') {
      const nr = dsp?.nrLevelProjection?.domain;
      if (nr === undefined || nr === null || !safeInteger(nr.min) || !safeInteger(nr.max)
        || !safeInteger(nr.step) || !safeInteger(nr.origin) || nr.step <= 0 || nr.max <= nr.min) {
        return {
          valid: false,
          domain: { min: 0, max: 15, step: 1, defaultValue: null, fineStepDivisor: 1 },
        };
      }
      return {
        valid: true,
        domain: {
          min: nr.min, max: nr.max, step: nr.step,
          defaultValue: null, fineStepDivisor: 1,
        },
      };
    }
    // MOR-2475: the fact group's published `notchFreqDomain` when usable;
    // a radio declaring none falls through to the shared 0-255 row below.
    if (field === 'notchFreq') {
      const notch = dsp?.notchFreqDomain;
      if (notch !== undefined && notch !== null && safeInteger(notch.min) && safeInteger(notch.max)
        && safeInteger(notch.step) && notch.step > 0 && notch.max > notch.min) {
        return {
          valid: true,
          domain: {
            min: notch.min, max: notch.max, step: notch.step,
            defaultValue: null, fineStepDivisor: 1,
          },
        };
      }
    }
    const [min, max] = field === 'nbLevel' ? [0, nbLevelMax]
      : field === 'nbDepth' ? [1, 10]
        : field === 'manualNotchWidth' ? [0, 2]
          : field === 'agcTimeConstant' ? [0, 9] : [0, 255];
    const valid = safeInteger(min) && safeInteger(max) && max > min;
    return {
      valid,
      domain: { min, max, step: 1, defaultValue: null, fineStepDivisor: 1 },
    };
  }
  function enabled(field: DspScalarField): boolean {
    const current = domain(field);
    return current.valid && usable(dsp?.[field]) && feedback[field].availability === 'available';
  }
  function input(field: DspScalarField): Readonly<ContinuousScalarInput> {
    const current = domain(field);
    return {
      evidence: 'command-feedback', domain: current.domain,
      enabled: current.valid && usable(dsp?.[field]) && feedback[field].availability === 'available',
      request: (value) => { if (enabled(field)) onLevelChange?.(field, value); },
      feedback: feedback[field], command: COMMANDS[field],
    };
  }

  const bindings: Partial<Record<DspScalarField, ReturnType<typeof createContinuousScalar>>> = {};
  function bindingFor(field: DspScalarField): ReturnType<typeof createContinuousScalar> {
    return bindings[field] ??= createContinuousScalar(
      () => input(field), createRenderedNativeRangeContinuousScalarPolicy(),
    );
  }
  // Preserve the original two-lane host's eager identity/order. Additional
  // disclosure bindings are created only when Standard opens their panel.
  bindingFor('nbLevel');
  bindingFor('nbWidth');

  const record = <T,>(value: T) => Object.fromEntries(
    DSP_SCALAR_FIELDS.map((field) => [field, value]),
  ) as Record<DspScalarField, T>;
  let issuedStatus = $state(record<string | null>(null));
  let issuedStatusKey = $state(record(''));
  function statusPresentation(field: DspScalarField): Readonly<HBarIssuedStatusPresentation> {
    return {
      get text() { return null; },
      format({ view: scalarView, announcement }: Readonly<HBarIssuedStatusSnapshot>) {
        issuedStatusKey[field] = JSON.stringify([
          scalarView.feedback.providerGeneration ?? null, scalarView.feedback.sessionEpoch,
          scalarView.feedback.scope.control, scalarView.feedback.scope.receiver,
          scalarView.feedback.scope.slot ?? null, announcement.transitionId,
        ]);
        return scalarView.error === null
          ? announcement.message
          : `${announcement.message.replace(/[.!?]$/, '')}: ${scalarView.error}`;
      },
      accept(text) { issuedStatus[field] = text; },
    };
  }
  const statusPresentations = Object.fromEntries(DSP_SCALAR_FIELDS.map((field) => [
    field, statusPresentation(field),
  ])) as Record<DspScalarField, Readonly<HBarIssuedStatusPresentation>>;

  function retireHBarStatus(
    _node: HTMLElement,
    placement: Readonly<{ field: DspScalarField; form: 'hbar' | 'knob' }>,
  ) {
    const retire = (next: typeof placement) => {
      if (next.form === 'knob') issuedStatus[next.field] = null;
    };
    retire(placement);
    return { update: retire };
  }
  /** MOR-2527: an unread value renders NO text — an unlit slot with its
   *  reserved width, never a `?` stand-in. MOR-2688 S4b: the NaN/null
   *  guard enters through `finiteValue`; each field's label format is
   *  kept exactly. */
  function formatValue(field: DspScalarField, value: number | null): string {
    if (field === 'manualNotchWidth') {
      return valueText(finiteValue(value), (v) => NOTCH_WIDTH_LABELS[v] ?? String(v));
    }
    if (field === 'agcTimeConstant') {
      return valueText(finiteValue(value), (v) => `${formatAgcTime(v)}s`);
    }
    return valueText(finiteValue(value), (v) => field === 'nbLevel' && nbLevelPercent
      ? rawToPercentDisplay(v, 0, nbLevelMax) : String(v));
  }
  function canonical(field: DspScalarField): number | null {
    const current = feedback[field];
    return current.availability === 'available' ? current.confirmed : null;
  }
  function status(field: DspScalarField): string {
    const current = feedback[field];
    if (current.phase === 'idle') return '';
    const target = current.target ?? current.requestedTarget;
    const requested = target === null ? '' : `; requested ${formatValue(field, target)}`;
    const confirmed = `; confirmed ${formatValue(field, current.confirmed)}`;
    const error = current.outcome?.error === undefined ? '' : `; ${current.outcome.error}`;
    return `${LABELS[field]}: ${current.phase.replaceAll('-', ' ')}${requested}${confirmed}${error}`;
  }
  function disabledReason(field: DspScalarField): string | undefined {
    const current = dsp?.[field];
    return enabled(field) ? undefined : disabledFieldReasonText(current === undefined ? undefined
      : { ...current, availability: { ...current.availability, operational: false } });
  }

  /**
   * MOR-1685 — Manual Notch Width as a profile-derived choice group. The
   * confirmed selection is the `manualNotchWidth` reading; a choice calls
    * the existing `onLevelChange('manualNotchWidth', value)` path.
    * `pendingNotchWidth` is display-only: the confirmed reading stays the
    * group's sole selection source.
   */
  let widthChoiceValues = $derived((notchWidthChoices ?? []).map((choice) => choice.value));
  const widthChoiceBehavior = bindChoiceInstrument<number>(() => ({
    field: dsp?.manualNotchWidth,
    choices: widthChoiceValues,
    invoke: (value) => { if (enabled('manualNotchWidth')) onLevelChange?.('manualNotchWidth', value); },
  }));

  onDestroy(() => {
    for (const binding of Object.values(bindings)) binding.destroy();
  });
</script>

{#snippet widthChoices(presentation?: Readonly<DspScalarPresentation>)}
  {#if dsp?.manualNotchWidth.availability.structural}
    <InstrumentPlacement>
      {#snippet children(placementId)}
        {@const explicit = presentation !== undefined}
        {@const label = LABELS.manualNotchWidth}
        {@const current = feedback.manualNotchWidth}
        {@const reason = disabledReason('manualNotchWidth')}
        {@const currentStatus = status('manualNotchWidth')}
        {@const widthPendingId = `${placementId}-notchWidth`}
        <div class="dsp-scalar" class:dsp-scalar--presented={explicit}
          role="radiogroup" aria-label={label}
          data-testid="dsp-manualNotchWidth" data-scalar-field="manualNotchWidth"
          data-notch-width-status={pendingNotchWidth !== null ? 'pending' : 'confirmed'}
          aria-describedby={pendingNotchWidth !== null ? widthPendingId : undefined}
          data-feedback-control={current.scope.control} data-feedback-receiver={current.scope.receiver}
          data-disabled-reason={reason === undefined ? undefined : 'field-not-observed'}
          aria-busy={current.busy} title={controlTooltip('notchWidth', reason)}>
          <span class="dsp-scalar-name" class:sr-only={explicit}
            aria-hidden={explicit ? 'true' : undefined}>{label}</span>
          {#each notchWidthChoices ?? [] as choice (choice.value)}
            <button type="button" class="dsp-choice"
              data-testid={`dsp-manualNotchWidth-${choice.value}`}
              role="radio"
              aria-checked={widthChoiceBehavior.selected === undefined
                ? undefined : widthChoiceBehavior.isSelected(choice.value)}
              data-pending={pendingNotchWidth === choice.value}
              disabled={!widthChoiceBehavior.available}
              title={controlTooltip('notchWidth', reason)}
              onclick={() => widthChoiceBehavior.invoke(choice.value)}>{choice.label}</button>
          {/each}
          {#if pendingNotchWidth !== null}<span id={widthPendingId} class="sr-only">{t('core.dsp.notch.pendingAnnouncement')}</span>{/if}
          {#if currentStatus !== ''}
            <span data-command-status class:command-pending={current.busy}
              class:sr-only={explicit || current.phase === 'unavailable'}>{currentStatus}</span>
          {/if}
        </div>
      {/snippet}
    </InstrumentPlacement>
  {/if}
{/snippet}

{#snippet scalar(field: DspScalarField, presentation?: Readonly<DspScalarPresentation>)}
  {#if dsp?.[field].availability.structural}
    {@const explicit = presentation !== undefined}
    {@const form = presentation?.form ?? 'hbar'}
    {@const label = LABELS[field]}
    {@const current = feedback[field]}
    {@const currentStatus = status(field)}
    {@const reason = disabledReason(field)}
    {@const tooltip = controlTooltip(TOOLTIPS[field], reason)}
    {@const accessibility = {
      description: reason ?? null,
      valueText: `${label}: ${formatValue(field, canonical(field))}${currentStatus === '' ? '' : `; ${currentStatus}`}`,
    }}
    <div class="dsp-scalar" class:dsp-scalar--presented={explicit}
      data-testid={`dsp-${field}`} data-scalar-field={field} data-scalar-form={form}
      data-feedback-control={current.scope.control} data-feedback-receiver={current.scope.receiver}
      data-disabled-reason={reason === undefined ? undefined : 'field-not-observed'}
      aria-busy={current.busy} title={tooltip} use:retireHBarStatus={{ field, form }}>
      <span class="dsp-scalar-name" class:sr-only={explicit}
        aria-hidden={explicit ? 'true' : undefined}>{label}</span>
      <ValueControl {...feedbackIntegratedControl} binding={bindingFor(field)} {label} renderer={form}
        displayFn={(value) => formatValue(field, value)}
        showLabel={explicit ? presentation?.showLabel ?? true : false}
        showValue={explicit ? presentation?.showValue ?? true : false}
        compact={explicit ? presentation?.compact ?? false : true}
        variant={presentation?.variant ?? 'modern'}
        title={tooltip} {accessibility}
        skin={scalarAppearance} {presentationIsCurrent}
        issuedStatusPresentation={form === 'hbar' ? statusPresentations[field] : undefined} />
      <output data-canonical-value class:sr-only={explicit}
        aria-hidden={explicit ? 'true' : undefined}>{formatValue(field, canonical(field))}</output>
      {#if currentStatus !== ''}
        <span data-command-status class:command-pending={current.busy}
          class:sr-only={explicit || current.phase === 'unavailable'}>{currentStatus}</span>
      {/if}
    </div>
  {/if}
{/snippet}

{#snippet nbLevel(presentation?: Readonly<DspScalarPresentation>)}
  {@render scalar('nbLevel', presentation)}
{/snippet}
{#snippet nbWidth(presentation?: Readonly<DspScalarPresentation>)}
  {@render scalar('nbWidth', presentation)}
{/snippet}
{#snippet nbDepth(presentation?: Readonly<DspScalarPresentation>)}
  {@render scalar('nbDepth', presentation)}
{/snippet}
{#snippet nrLevel(presentation?: Readonly<DspScalarPresentation>)}
  {@render scalar('nrLevel', presentation)}
{/snippet}
{#snippet notchFreq(presentation?: Readonly<DspScalarPresentation>)}
  {@render scalar('notchFreq', presentation)}
{/snippet}
{#snippet manualNotchWidth(presentation?: Readonly<DspScalarPresentation>)}
  {#if (notchWidthChoices?.length ?? 0) > 0}
    {@render widthChoices(presentation)}
  {:else}
    {@render scalar('manualNotchWidth', presentation)}
  {/if}
{/snippet}
{#snippet agcTimeConstant(presentation?: Readonly<DspScalarPresentation>)}
  {@render scalar('agcTimeConstant', presentation)}
{/snippet}

{@render children({
  nbLevel, nbDepth, nbWidth, nrLevel, notchFreq, manualNotchWidth, agcTimeConstant,
})}

{#each DSP_SCALAR_FIELDS as field (field)}
  {#if issuedStatus[field] !== null}
    {#key issuedStatusKey[field]}
      <span class="sr-only" role="status" aria-live="polite" aria-atomic="true"
        data-control-feedback-status data-feedback-lane={field}>{issuedStatus[field]}</span>
    {/key}
  {/if}
{/each}

<style>
  .dsp-scalar { display: grid; grid-template-columns: 9ch 8rem auto; align-items: center; gap: 0.5rem; }
  .dsp-scalar--presented { display: flex; width: 100%; min-width: 0; max-width: 100%; }
  .dsp-scalar-name { white-space: nowrap; }
  /* MOR-2527: the canonical value slot keeps its width while the reading is
     unknown — the row must not shift when the value arrives (6ch covers
     'NARROW', the widest declared value label). */
  .dsp-scalar > output { min-width: 6ch; font-variant-numeric: tabular-nums; }
  .dsp-scalar :global(.vc-hbar) { width: 100%; min-width: 0; }
  .dsp-choice[data-pending='true'] { font-style: italic; opacity: 0.75; }
  .sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }
</style>
