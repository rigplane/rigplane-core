<script module lang="ts">
  import type { TxAuxField } from './radio-view-model';
  import { disabledFieldReasonText } from './disabled-reason';
  import { usable } from '../primitives/control-instruments/control-instrument-behavior';

  const reasonOf = (field: TxAuxField<unknown>): 'field-not-observed' | undefined =>
    usable(field) ? undefined : 'field-not-observed';

  const reasonTextOf = disabledFieldReasonText;

  // MOR-2647: a key carries no value text. The only reading that still
  // needs words is ATU `tuning`, and that lives in the title, not the label.
  const tuningTitle = (field: TxAuxField<unknown>): string | undefined =>
    field.reading.status === 'known' && field.reading.value === 'tuning'
      ? 'ATU: tuning' : undefined;
</script>

<script lang="ts">
  import { controlTooltip } from '$lib/i18n/control-tooltip';
  import { CAPABILITY_ATTRIBUTE, TRANSMIT_CAPABILITIES } from '$lib/transmit-capabilities';
  import { onDestroy, type Snippet } from 'svelte';
  import '../components-v2/controls/control-button.css';
  import {
    bindActionInstrument, bindToggleInstrument, type InstrumentField,
  } from '../primitives/control-instruments/control-instrument-behavior';
  import ControlInstrumentRendererHost from '../primitives/control-instruments/ControlInstrumentRendererHost.svelte';
  import {
    createActionRendererSeat, createToggleRendererSeat,
    type ActionRendererInput, type ActionRendererSeat, type FiniteControlAppearance,
    type FiniteRendererContext, type ToggleRendererInput, type ToggleRendererSeat,
  } from '../primitives/control-instruments/control-instrument-renderer.svelte';
  import type { AtuStatus, RadioViewModel } from './radio-view-model';
  import { blockedLabel, keyBlockedReasons, type TxAuthoritySnapshot } from './rx-tx-surface';
  import {
    TX_AUX_TOGGLES, type TxAuxFiniteHandles, type TxAuxToggleField,
  } from './tx-aux-finite';
  import InstrumentPlacement from './InstrumentPlacement.svelte';

  interface ExistingProps {
    view: RadioViewModel | null;
    tx: TxAuthoritySnapshot;
    onToggle?: (field: TxAuxToggleField) => void;
    onAtuTune?: () => void;
    children: Snippet<[TxAuxFiniteHandles]>;
  }
  type RendererSelection =
    | { finiteAppearance?: undefined; rendererContext?: undefined }
    | { finiteAppearance: FiniteControlAppearance<string | number>; rendererContext: FiniteRendererContext | null };
  type Props = ExistingProps & RendererSelection;

  let {
    view, tx, onToggle, onAtuTune, children, finiteAppearance, rendererContext,
  }: Props = $props();
  let txAux = $derived(view?.txAux);
  const capabilityOf = (field: TxAuxToggleField) => field === 'atu'
    ? TRANSMIT_CAPABILITIES.atu.id : field === 'vox'
      ? TRANSMIT_CAPABILITIES.vox.id : TRANSMIT_CAPABILITIES.txSettings.id;
  let tuneBlocked = $derived(view === null ? [] : keyBlockedReasons(view, tx));

  // Reason/announcement ids are per rendered placement (see
  // `InstrumentPlacement`): each handle snippet below derives its own from
  // the placement id it receives, so a repeated handle never repeats an id.

  function sourceField(field: TxAuxToggleField): TxAuxField<boolean | AtuStatus> | undefined {
    return txAux?.[field];
  }

  function booleanField(field: TxAuxToggleField): InstrumentField<boolean> | undefined {
    const source = sourceField(field);
    if (!source) return undefined;
    if (field !== 'atu') return source as TxAuxField<boolean>;
    return {
      availability: source.availability,
      reading: source.reading.status === 'known'
        ? { status: 'known', value: source.reading.value !== 'off' }
        : { status: 'unknown' },
    };
  }

  function toggleInput(field: TxAuxToggleField, label: string): ToggleRendererInput {
    const source = sourceField(field);
    const reason = source ? reasonTextOf(source) : undefined;
    const tuning = source ? tuningTitle(source) : undefined;
    return {
      context: rendererContext ?? null,
      field: booleanField(field),
      label,
      accessibleLabel: label,
      ...(reason !== undefined ? { title: reason }
        : tuning !== undefined ? { title: tuning } : {}),
      invoke: () => onToggle?.(field),
    };
  }

  function tuneInput(): ActionRendererInput<AtuStatus> {
    const atuReason = txAux ? reasonTextOf(txAux.atu) : undefined;
    const authorityReason = tuneBlocked.length > 0
      ? tuneBlocked.map((code) => blockedLabel(code)).join('; ')
      : undefined;
    const title = atuReason ?? authorityReason;
    return {
      context: rendererContext ?? null,
      field: txAux?.atu,
      blocked: view === null || tuneBlocked.length > 0,
      label: 'TUNE',
      accessibleLabel: 'TUNE',
      ...(title === undefined ? {} : { title }),
      invoke: () => onAtuTune?.(),
    };
  }

  const toggleBehaviors = Object.fromEntries(TX_AUX_TOGGLES.map(([field, label]) => [
    field, bindToggleInstrument(() => toggleInput(field, label)),
  ])) as Record<TxAuxToggleField, ReturnType<typeof bindToggleInstrument>>;
  const tuneBehavior = bindActionInstrument(() => tuneInput());
  const toggleSeats = Object.fromEntries(TX_AUX_TOGGLES.map(([field, label]) => [
    field, createToggleRendererSeat(() => toggleInput(field, label)),
  ])) as unknown as Record<TxAuxToggleField, ToggleRendererSeat>;
  const tuneSeat: ActionRendererSeat = createActionRendererSeat(() => tuneInput());

  onDestroy(() => {
    for (const seat of Object.values(toggleSeats)) seat.destroy();
    tuneSeat.destroy();
  });

  const reasonIdOf = (field: TxAuxToggleField, placementId: string): string | undefined => {
    const source = sourceField(field);
    return source && reasonTextOf(source) !== undefined ? `${placementId}-${field}` : undefined;
  };
</script>

{#snippet toggleControl(field: TxAuxToggleField, label: string)}
  {@const source = sourceField(field)}
  {#if source?.availability.structural}
    <InstrumentPlacement>
      {#snippet children(placementId)}
        {@const behavior = toggleBehaviors[field]}
        {#if finiteAppearance}
          {#key rendererContext}{#key finiteAppearance.toggle}<ControlInstrumentRendererHost
            seat={toggleSeats[field]} renderer={finiteAppearance.toggle}
            capability={capabilityOf(field)}
          />{/key}{/key}
        {:else}
          <button
            type="button" class="tx-aux-toggle v2-control-button v2-control-button--compact"
            data-testid={`tx-aux-${field}`} data-field={field}
            {...{ [CAPABILITY_ATTRIBUTE]: capabilityOf(field) }}
            data-surface="hardware" data-indicator-style="dot" data-indicator-color="cyan"
            data-active={behavior.confirmed} data-disabled-reason={reasonOf(source)}
            title={controlTooltip(field === 'atu' ? 'tuner' : field, reasonTextOf(source) ?? tuningTitle(source))} aria-label={label}
            aria-describedby={reasonIdOf(field, placementId)} aria-pressed={behavior.confirmed}
            disabled={!behavior.available} onclick={() => behavior.invoke()}
          >{label}</button>
          {#if reasonTextOf(source) !== undefined}
            <span id={reasonIdOf(field, placementId)} class="sr-only">{reasonTextOf(source)}</span>
          {/if}
        {/if}
      {/snippet}
    </InstrumentPlacement>
  {/if}
{/snippet}

{#snippet atu()}{@render toggleControl('atu', 'ATU')}{/snippet}
{#snippet vox()}{@render toggleControl('vox', 'VOX')}{/snippet}
{#snippet compressor()}{@render toggleControl('compressor', 'COMP')}{/snippet}
{#snippet monitor()}{@render toggleControl('monitor', 'MON')}{/snippet}
{#snippet atuTune()}
  {#if txAux?.atu.availability.structural}
    <InstrumentPlacement>
      {#snippet children(placementId)}
        {@const tuneAtuReasonId = `${placementId}-tune-atu`}
        {@const blockedId = `${placementId}-blocked`}
        {@const atuReason = reasonTextOf(txAux.atu)}
        {@const tuneReason = tuneInput().title}
        {@const tuneDescribedBy = atuReason !== undefined
          ? tuneAtuReasonId : tuneBlocked.length > 0 ? blockedId : undefined}
        {#if finiteAppearance}
          {#key rendererContext}{#key finiteAppearance.action}<ControlInstrumentRendererHost
            seat={tuneSeat} renderer={finiteAppearance.action}
            capability={TRANSMIT_CAPABILITIES.tune.id}
          />{/key}{/key}
        {:else}
          <button
            type="button" class="tx-aux-tune v2-control-button v2-control-button--compact"
            data-surface="hardware" data-testid="tx-aux-atu-tune"
            {...{ [CAPABILITY_ATTRIBUTE]: TRANSMIT_CAPABILITIES.tune.id }}
            title={controlTooltip('atuTune', tuneReason)} aria-describedby={tuneDescribedBy}
            disabled={!tuneBehavior.available} onclick={() => tuneBehavior.invoke()}
          >TUNE</button>
          {#if atuReason !== undefined}
            <span id={tuneAtuReasonId} class="sr-only">{atuReason}</span>
          {/if}
        {/if}
        {#if tuneBlocked.length > 0}
          <span id={blockedId} class="sr-only">{tuneBlocked.map((code) => blockedLabel(code)).join('; ')}</span>
        {/if}
      {/snippet}
    </InstrumentPlacement>
  {/if}
{/snippet}

{@render children({ atu, vox, compressor, monitor, atuTune })}

<style>
  .sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }
  /* MOR-2647: the key shows its label only, so its box is reserved at the
     widest label (`ATU`, 3ch). A first reading lights the key; it never
     grows it. */
  .tx-aux-toggle { min-width: 3ch; font-variant-numeric: tabular-nums; }
  .tx-aux-toggle[aria-pressed='true'] { font-weight: 700; }
  .tx-aux-toggle:disabled, .tx-aux-tune:disabled { cursor: not-allowed; }
</style>
