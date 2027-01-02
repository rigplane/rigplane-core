<script module lang="ts">
  import type { ControlOutcomePhase, ControlOutcomeView } from '$lib/runtime/adapters/pending-intent-table';

  /** One `ControlOutcomeView` per DSP on/off command for the receiver the
   *  host renders from; `null` members mean no waiting and no failure (the
   *  receiver is unknown). Every drawn copy reads this same object. */
  export interface DspControlOutcomes {
    readonly nb: ControlOutcomeView | null;
    readonly nr: ControlOutcomeView | null;
    readonly agc: ControlOutcomeView | null;
  }
</script>

<script lang="ts">
  import { controlTooltip } from '$lib/i18n/control-tooltip';
  import RnnControl from '../components-v2/panels/RnnControl.svelte';
  import { onDestroy, type Snippet } from 'svelte';
  import { ControlButton, HardwareButton } from '$lib/Button';
  import { t } from '$lib/i18n';
  import { disabledFieldReasonText } from './disabled-reason';
  import InstrumentPlacement from './InstrumentPlacement.svelte';
  import { buildAgcOptions } from '../components-v2/panels/agc-utils';
  import {
    bindChoiceInstrument, bindToggleInstrument, usable as fieldUsable,
  } from '../primitives/control-instruments/control-instrument-behavior';
  import ControlInstrumentRendererHost from '../primitives/control-instruments/ControlInstrumentRendererHost.svelte';
  import { createChoiceRendererSeat, createToggleRendererSeat,
    type FiniteControlAppearance, type FiniteRendererContext } from '../primitives/control-instruments/control-instrument-renderer.svelte';
  import { DSP_NOTCH_MODES, DSP_TOGGLES, type DspFiniteChoiceValue,
    type DspFiniteHandles, type DspNotchMode, type DspSettingsPanel,
    type DspToggleField } from './dsp-instruments';
  import type { RadioViewModel } from './radio-view-model';

  interface ExistingProps {
    view: RadioViewModel | null;
    agcLabels?: Record<string, string>;
    outcomes?: DspControlOutcomes | null;
    pendingNotch?: DspNotchMode | null;
    onToggle?: (field: DspToggleField, next: boolean) => void;
    onNotchModeChange?: (mode: DspNotchMode) => void;
    onAgcModeChange?: (mode: number) => void;
    settingsPanel?: DspSettingsPanel | null;
    onOpenSettings?: (panel: DspSettingsPanel | null) => void;
    children: Snippet<[DspFiniteHandles]>;
  }
  type RendererSelection = { finiteAppearance?: undefined; rendererContext?: undefined } | {
    finiteAppearance: FiniteControlAppearance<DspFiniteChoiceValue>; rendererContext: FiniteRendererContext | null;
  };
  type Props = ExistingProps & RendererSelection;

  let {
    view, agcLabels = {}, outcomes = null, pendingNotch = null,
    onToggle, onNotchModeChange, onAgcModeChange, settingsPanel = null, onOpenSettings,
    finiteAppearance, rendererContext, children,
  }: Props = $props();

  let dsp = $derived(view?.dsp);
  let agcOptions = $derived(dsp ? buildAgcOptions([...dsp.agcModes], agcLabels) : []);
  type OutcomeControl = keyof DspControlOutcomes;
  const OUTCOME_CONTROL_NAME: Record<OutcomeControl, string> = { nb: 'NB', nr: 'NR', agc: 'AGC' };
  const phaseOf = (control: OutcomeControl): ControlOutcomePhase => outcomes?.[control]?.phase ?? 'idle';
  const waitingOf = (control: OutcomeControl): boolean =>
    phaseOf(control) === 'queued' || phaseOf(control) === 'pending';
  const requestedOf = (control: OutcomeControl): boolean | number | null =>
    outcomes?.[control]?.requested ?? null;
  /** Operator text for a failed command; null while it waits or when there is none. */
  const failureTextOf = (control: OutcomeControl): string | null => {
    const textKey = outcomes?.[control]?.textKey;
    return textKey ? t(textKey, { control: OUTCOME_CONTROL_NAME[control] }) : null;
  };
  const fieldControlOf = (field: DspToggleField): 'nb' | 'nr' =>
    field === 'nrActive' ? 'nr' : 'nb';
  const usable = (field: DspToggleField): boolean => fieldUsable(dsp?.[field]);
  const toggleBehavior = (field: DspToggleField) => bindToggleInstrument(() => ({
    field: dsp?.[field], invoke: (next) => onToggle?.(field, next),
  }));
  const nrBehavior = toggleBehavior('nrActive');
  const nbBehavior = toggleBehavior('nbActive');
  const notchBehavior = bindChoiceInstrument(() => ({
    field: dsp?.notchMode, choices: DSP_NOTCH_MODES,
    invoke: (mode) => onNotchModeChange?.(mode),
  }));
  const agcBehavior = bindChoiceInstrument<number>(() => ({
    field: dsp?.agcMode, choices: agcOptions.map(option => option.value),
    invoke: (mode) => onAgcModeChange?.(mode),
  }));

  // The kit seats keep their contract: only `requested`, only while the
  // command is queued or pending — never a failure phase or text.
  const requested = (field: DspToggleField) => {
    const control = fieldControlOf(field);
    if (!waitingOf(control)) return undefined;
    const target = requestedOf(control);
    return typeof target !== 'boolean'
      ? undefined : { kind: 'requested-target' as const, target };
  };
  const requestedNotch = () => pendingNotch === null
    ? undefined : { kind: 'requested-target' as const, target: pendingNotch };
  /** MOR-2907 F3: the compact NOTCH/A-NOTCH toggle pair views the notch-mode
   *  choice as two keys; a pending target arms the key the click targets —
   *  `manual`/`auto` directly, and `off` the key whose confirmed reading the
   *  click asked to leave (the exact inversion `compactNotch` invokes). */
  const notchTogglePending = (mode: 'manual' | 'auto'): boolean =>
    pendingNotch === mode || (pendingNotch === 'off' && notchBehavior.isSelected(mode));
  const nrSeat = createToggleRendererSeat(() => ({
    context: rendererContext ?? null, title: disabledFieldReasonText(dsp?.nrActive), field: dsp?.nrActive, label: 'NR',
    requested: requested('nrActive'), invoke: (next) => onToggle?.('nrActive', next),
  }));
  const nbSeat = createToggleRendererSeat(() => ({
    context: rendererContext ?? null, title: disabledFieldReasonText(dsp?.nbActive), field: dsp?.nbActive, label: 'NB',
    requested: requested('nbActive'), invoke: (next) => onToggle?.('nbActive', next),
  }));
  const notchSeat = createChoiceRendererSeat<DspFiniteChoiceValue>(() => ({
    context: rendererContext ?? null, title: disabledFieldReasonText(dsp?.notchMode), field: dsp?.notchMode, label: 'Notch mode',
    options: DSP_NOTCH_MODES.map(value => ({ value, label: value, disabledReason: disabledFieldReasonText(dsp?.notchMode) })),
    requested: requestedNotch(),
    invoke: (mode) => onNotchModeChange?.(mode as DspNotchMode),
  }));
  const notchToggleField = (mode: 'manual' | 'auto') => {
    const field = dsp?.notchMode;
    return field === undefined ? undefined : {
      availability: field.availability,
      reading: field.reading.status === 'known'
        ? { status: 'known' as const, value: field.reading.value === mode }
        : { status: 'unknown' as const },
    };
  };
  const manualNotchSeat = createToggleRendererSeat(() => ({
    context: rendererContext ?? null, title: disabledFieldReasonText(dsp?.notchMode), field: notchToggleField('manual'), label: 'NOTCH',
    invoke: (next) => onNotchModeChange?.(next ? 'manual' : 'off'),
  }));
  const autoNotchSeat = createToggleRendererSeat(() => ({
    context: rendererContext ?? null, title: disabledFieldReasonText(dsp?.notchMode), field: notchToggleField('auto'), label: 'A-NOTCH',
    invoke: (next) => onNotchModeChange?.(next ? 'auto' : 'off'),
  }));
  const toggleSettings = (panel: DspSettingsPanel): void =>
    onOpenSettings?.(settingsPanel === panel ? null : panel);
  function compactToggle(field: DspToggleField): void {
    const behavior = field === 'nrActive' ? nrBehavior : nbBehavior;
    behavior.invoke();
  }
  // Each rendered copy owns its timer and its held mark, so a hold on one copy
  // swallows only that copy's click.
  function settingsHold(node: HTMLElement, panel: DspSettingsPanel) {
    let timer: ReturnType<typeof setTimeout> | null = null;
    let held = false;
    const start = (): void => {
      held = false;
      if (timer !== null) clearTimeout(timer);
      timer = setTimeout(() => {
        timer = null; held = true; toggleSettings(panel);
      }, 500);
    };
    const end = (): void => {
      if (timer !== null) clearTimeout(timer);
      timer = null;
    };
    const pointerDown = () => start();
    const keyDown = (event: KeyboardEvent) => {
      if (event.key === ' ' && !event.repeat && timer === null) start();
    };
    const keyUp = (event: KeyboardEvent) => { if (event.key === ' ') end(); };
    const suppressHeldClick = (event: MouseEvent): void => {
      if (!held) return;
      event.preventDefault(); event.stopPropagation(); held = false;
    };
    node.addEventListener('pointerdown', pointerDown);
    node.addEventListener('pointerup', end);
    node.addEventListener('pointercancel', end);
    node.addEventListener('pointerleave', end);
    node.addEventListener('keydown', keyDown);
    node.addEventListener('keyup', keyUp);
    node.addEventListener('click', suppressHeldClick, { capture: true });
    return {
      destroy() {
        end();
        node.removeEventListener('pointerdown', pointerDown);
        node.removeEventListener('pointerup', end);
        node.removeEventListener('pointercancel', end);
        node.removeEventListener('pointerleave', end);
        node.removeEventListener('keydown', keyDown);
        node.removeEventListener('keyup', keyUp);
        node.removeEventListener('click', suppressHeldClick, { capture: true });
      },
    };
  }
  function compactNotch(mode: 'manual' | 'auto'): void {
    notchBehavior.invoke(notchBehavior.isSelected(mode) ? 'off' : mode);
  }
  const agcSeat = createChoiceRendererSeat<DspFiniteChoiceValue>(() => {
    const target = waitingOf('agc') ? requestedOf('agc') : null;
    return {
      context: rendererContext ?? null, title: disabledFieldReasonText(dsp?.agcMode), field: dsp?.agcMode, label: 'AGC mode',
      options: agcOptions.map(option => ({ value: option.value, label: option.label, disabledReason: disabledFieldReasonText(dsp?.agcMode) })),
      ...(typeof target !== 'number' ? {} : {
        requested: { kind: 'requested-target' as const, target },
      }),
      invoke: (mode) => onAgcModeChange?.(mode as number),
    };
  });
  onDestroy(() => {
    nrSeat.destroy(); nbSeat.destroy(); notchSeat.destroy(); manualNotchSeat.destroy();
    autoNotchSeat.destroy(); agcSeat.destroy();
  });
</script>

{#snippet toggle(field: DspToggleField, label: string)}
  {@const current = dsp?.[field]}
  {#if current?.availability.structural}
    <InstrumentPlacement>
      {#snippet children(placementId)}
        {@const control = fieldControlOf(field)}
        {@const phase = phaseOf(control)}
        {@const waiting = waitingOf(control)}
        {@const failureText = failureTextOf(control)}
        {@const statusText = waiting ? t('core.dsp.pendingAnnouncement') : failureText}
        {@const behavior = field === 'nrActive' ? nrBehavior : nbBehavior}
        {@const id = `${placementId}-${field}`}
        {@const reasonText = disabledFieldReasonText(current)}
        {@const reasonId = `${id}-reason`}
        {@const describedIds = [statusText ? id : '', reasonText ? reasonId : ''].filter(Boolean).join(' ') || undefined}
        {#if finiteAppearance}
          {#key rendererContext}{#key finiteAppearance.toggle}<ControlInstrumentRendererHost
            seat={field === 'nrActive' ? nrSeat : nbSeat} renderer={finiteAppearance.toggle}
          />{/key}{/key}
        {:else}
          <!-- MOR-2527 owner rule (round 2): a toggle is a KEY, not a
               `NAME: value` row — the same doctrine as
               `RfFrontEndInstrumentHost`'s toggle keys and this file's own
               compact/notch keys. The label only, lit by `aria-pressed`; an
               unread reading draws the unlit label with no `: ?`/`: on`/
               `: off` text at all. -->
          <button
            type="button" class="dsp-toggle" data-testid={`dsp-${field}`} data-field={field}
            data-disabled-reason={usable(field) ? undefined : 'field-not-observed'}
            title={controlTooltip(field === 'nrActive' ? 'noiseReduction' : 'noiseBlanker',
              [reasonText, failureText].filter(Boolean).join('\n') || undefined)}
            aria-pressed={behavior.confirmed}
            data-pending-status={waiting ? 'pending' : 'confirmed'}
            data-outcome={phase}
            aria-describedby={describedIds}
            disabled={!behavior.available} onclick={() => behavior.invoke()}
          >{label}</button>
          {#if reasonText}<span id={reasonId} class="sr-only">{reasonText}</span>{/if}
          {#if statusText}<span {id} class="sr-only">{statusText}</span>{/if}
        {/if}
      {/snippet}
    </InstrumentPlacement>
  {/if}
{/snippet}
{#snippet compactDspButton(kind: 'nb' | 'nr' | 'notch', label: string)}
  {@const field = kind === 'nb' ? 'nbActive' : 'nrActive'}
  {@const current = kind === 'notch' ? dsp?.notchMode : dsp?.[field]}
  {#if current?.availability.structural}
    <InstrumentPlacement>
      {#snippet children(placementId)}
        {@const available = kind === 'notch' ? notchBehavior.available
          : (kind === 'nr' ? nrBehavior.available : nbBehavior.available)}
        {@const behavior = kind === 'nr' ? nrBehavior : nbBehavior}
        <!-- MOR-2907 F7: the pressed state comes from the same shared honest
             forms `toggle()` and `notchToggle()` below already use — never a
             re-derived reading comparison. Unread means no `aria-pressed`. -->
        {@const pressed = kind === 'notch'
          ? (notchBehavior.selected === undefined ? undefined : notchBehavior.isSelected('manual'))
          : behavior.confirmed}
        <!-- MOR-2907 F3: the pending marker `toggle()`/`notchMode()` render,
             dropped by the compact keys before — display-only, the confirmed
             reading stays the sole pressed state. -->
        {@const outcomeControl = kind === 'notch' ? null : (kind === 'nr' ? 'nr' : 'nb')}
        {@const phase = outcomeControl === null ? 'idle' : phaseOf(outcomeControl)}
        {@const waiting = outcomeControl === null ? false : waitingOf(outcomeControl)}
        {@const failureText = outcomeControl === null ? null : failureTextOf(outcomeControl)}
        {@const statusText = kind === 'notch'
          ? (notchTogglePending('manual') ? t('core.dsp.pendingAnnouncement') : null)
          : (waiting ? t('core.dsp.pendingAnnouncement') : failureText)}
        {@const pending = kind === 'notch' ? notchTogglePending('manual') : waiting}
        {@const id = `${placementId}-compact-${kind}`}
        {@const reasonText = outcomeControl === null ? null : disabledFieldReasonText(current)}
        {@const reasonId = `${id}-reason`}
        {@const describedIds = [statusText ? id : '', reasonText ? reasonId : ''].filter(Boolean).join(' ') || undefined}
        <div class="compact-dsp-button" role="group" aria-label={`${label} control`}
          data-expanded={settingsPanel === kind}
          use:settingsHold={kind}>
          {#if finiteAppearance}
            {#key rendererContext}{#key finiteAppearance.toggle}<ControlInstrumentRendererHost
              seat={kind === 'notch' ? manualNotchSeat : (kind === 'nr' ? nrSeat : nbSeat)}
              renderer={finiteAppearance.toggle}
            />{/key}{/key}
          {:else}
            <button type="button" class="dsp-toggle" data-testid={`dsp-compact-${kind}`}
              aria-pressed={pressed} disabled={!available}
              data-pending-status={pending ? 'pending' : 'confirmed'}
              data-outcome={outcomeControl === null ? undefined : phase}
              aria-describedby={describedIds}
              title={controlTooltip(kind === 'nb' ? 'noiseBlanker' : kind === 'nr' ? 'noiseReduction' : 'manualNotch',
                [(disabledFieldReasonText(current) ?? controlTooltip('holdForSettings')), failureText]
                  .filter(Boolean).join('\n') || undefined)}
              onclick={() => kind === 'notch' ? compactNotch('manual') : compactToggle(field)}>{label}</button>
            {#if reasonText}<span id={reasonId} class="sr-only">{reasonText}</span>{/if}
            {#if statusText}<span {id} class="sr-only">{statusText}</span>{/if}
          {/if}
          <span class="dsp-settings-chevron">
            <HardwareButton compact={true} indicator="edge-left" active={settingsPanel === kind}
              color="cyan" title={controlTooltip('dspSettings')}
              ariaLabel={`${label} settings`} ariaExpanded={settingsPanel === kind}
              ariaControls={`dsp-${kind}-settings`}
              onclick={() => toggleSettings(kind)}>{settingsPanel === kind ? '▴' : '▾'}</HardwareButton>
          </span>
        </div>
      {/snippet}
    </InstrumentPlacement>
  {/if}
{/snippet}
{#snippet compactNb()}{@render compactDspButton('nb', 'NB')}{/snippet}
{#snippet compactNr()}{@render compactDspButton('nr', 'NR')}{/snippet}
{#snippet compactManualNotch()}{@render compactDspButton('notch', 'NOTCH')}{/snippet}
{#snippet compactRnn()}<RnnControl />{/snippet}
{#snippet compactAutoNotch()}
  {#if dsp?.notchMode.availability.structural}
    <InstrumentPlacement>
      {#snippet children(placementId)}
        {@const pending = notchTogglePending('auto')}
        {@const id = `${placementId}-compact-autoNotch`}
        {#if finiteAppearance}
          {#key rendererContext}{#key finiteAppearance.toggle}<ControlInstrumentRendererHost
            seat={autoNotchSeat} renderer={finiteAppearance.toggle}
          />{/key}{/key}
        {:else}
          <button type="button" class="dsp-toggle" data-testid="dsp-compact-autoNotch"
            title={controlTooltip('autoNotch', disabledFieldReasonText(dsp.notchMode))}
            aria-pressed={notchBehavior.selected === undefined ? undefined : notchBehavior.isSelected('auto')}
            disabled={!notchBehavior.available}
            data-pending-status={pending ? 'pending' : 'confirmed'}
            aria-describedby={pending ? id : undefined}
            onclick={() => compactNotch('auto')}>A-NOTCH</button>
          {#if pending}<span {id} class="sr-only">{t('core.dsp.pendingAnnouncement')}</span>{/if}
        {/if}
      {/snippet}
    </InstrumentPlacement>
  {/if}
{/snippet}
{#snippet notchToggle(mode: 'manual' | 'auto', label: string)}
  {#if dsp?.notchMode.availability.structural}
    {#if finiteAppearance}
      {#key rendererContext}{#key finiteAppearance.toggle}<ControlInstrumentRendererHost
        seat={mode === 'manual' ? manualNotchSeat : autoNotchSeat}
        renderer={finiteAppearance.toggle}
      />{/key}{/key}
    {:else}
      <button type="button" class="dsp-toggle" data-testid={`dsp-${mode}Notch`}
        title={controlTooltip(mode === 'manual' ? 'manualNotch' : 'autoNotch', disabledFieldReasonText(dsp.notchMode))}
        aria-pressed={notchBehavior.selected === undefined ? undefined : notchBehavior.isSelected(mode)}
        disabled={!notchBehavior.available}
        onclick={() => notchBehavior.invoke(notchBehavior.isSelected(mode) ? 'off' : mode)}>{label}</button>
    {/if}
  {/if}
{/snippet}
{#snippet manualNotch()}{@render notchToggle('manual', 'NOTCH')}{/snippet}
{#snippet autoNotch()}{@render notchToggle('auto', 'A-NOTCH')}{/snippet}

{#snippet nrActive()}{@render toggle('nrActive', DSP_TOGGLES[0][1])}{/snippet}
{#snippet nbActive()}{@render toggle('nbActive', DSP_TOGGLES[1][1])}{/snippet}
{#snippet notchMode()}
  {#if dsp?.notchMode.availability.structural}
    <InstrumentPlacement>
      {#snippet children(placementId)}
        {@const notchPendingId = `${placementId}-notchMode`}
        {#if finiteAppearance}
          {#key rendererContext}{#key finiteAppearance.choice}<ControlInstrumentRendererHost
            seat={notchSeat} renderer={finiteAppearance.choice}
          />{/key}{/key}
        {:else}
          <div class="dsp-row" data-testid="dsp-notchMode"
            data-disabled-reason={notchBehavior.available ? undefined : 'field-not-observed'}
            data-notch-status={pendingNotch !== null ? 'pending' : 'confirmed'}
            aria-describedby={pendingNotch !== null ? notchPendingId : undefined}>
            {#each DSP_NOTCH_MODES as mode (mode)}
              <button type="button" class="dsp-choice" data-testid={`dsp-notchMode-${mode}`}
                title={controlTooltip('notchMode', disabledFieldReasonText(dsp.notchMode))}
                aria-pressed={notchBehavior.selected === undefined ? undefined : notchBehavior.isSelected(mode)}
                data-pending={pendingNotch === mode}
                disabled={!notchBehavior.available} onclick={() => notchBehavior.invoke(mode)}>{mode}</button>
            {/each}
            {#if pendingNotch !== null}<span id={notchPendingId} class="sr-only">{t('core.dsp.notch.pendingAnnouncement')}</span>{/if}
          </div>
        {/if}
      {/snippet}
    </InstrumentPlacement>
  {/if}
{/snippet}
{#snippet agcKeys(placementId: string)}
  {@const phase = phaseOf('agc')}
  {@const waiting = waitingOf('agc')}
  {@const requested = requestedOf('agc')}
  {@const failureText = failureTextOf('agc')}
  {@const reasonText = disabledFieldReasonText(dsp?.agcMode)}
  {@const reasonId = `${placementId}-agcMode-reason`}
  {#each agcOptions as option (option.value)}
    {@const isAuto = option.value === dsp?.agcMode.autoMode}
    <!-- MOR-2907 F3: the AGC key's own armed fact (set_agc), same seat and
         vocabulary `standardDataMode`'s keys use — display-only; the
         confirmed reading below stays the sole selection source. A failed
         command arms nothing: the requested key carries the failure text. -->
    {@const isArmed = waiting && requested === option.value}
    {@const isFailedTarget = !waiting && failureText !== null && requested === option.value}
    {@const statusText = isArmed ? t('core.agcPanel.pendingAnnouncement') : (isFailedTarget ? failureText : null)}
    {@const statusId = `${placementId}-agcMode-${option.value}`}
    {@const describedIds = [statusText ? statusId : '', reasonText ? reasonId : ''].filter(Boolean).join(' ') || undefined}
    <div class="agc-key">
      <ControlButton surface="hardware" indicatorStyle="edge-left" indicatorColor="cyan"
        active={agcBehavior.isSelected(option.value)} disabled={!agcBehavior.available}
        title={controlTooltip('agcMode',
          [reasonText, isFailedTarget ? failureText : null].filter(Boolean).join('\n') || undefined)}
        data={{ testid: `dsp-agcMode-${option.value}`, outcome: phase }}
        role="radio" ariaChecked={agcBehavior.isSelected(option.value)}
        armed={isArmed} describedBy={describedIds}
        ariaLabel={isAuto && dsp?.agcMode.autoSelectedSpeed
          ? `${option.label} ${dsp.agcMode.autoSelectedSpeed}` : option.label}
        onclick={() => agcBehavior.invoke(option.value)}>
        <span class="agc-key-stack">
          <span class="agc-key-label">{option.label}</span>
          {#if isAuto}<span class="agc-auto-speed">{dsp?.agcMode.autoSelectedSpeed ?? ''}</span>{/if}
        </span>
      </ControlButton>
      {#if statusText}<span id={statusId} class="sr-only">{statusText}</span>{/if}
    </div>
  {/each}
  {#if reasonText && !finiteAppearance}<span id={reasonId} class="sr-only">{reasonText}</span>{/if}
{/snippet}
{#snippet agcMode(rfFrontEndRow = false)}
  {#if dsp?.agcMode.availability.structural}
    <InstrumentPlacement>
      {#snippet children(placementId)}
        {#if finiteAppearance}
          {#key rendererContext}{#key finiteAppearance.choice}<ControlInstrumentRendererHost
            seat={agcSeat} renderer={finiteAppearance.choice}
          />{/key}{/key}
        {:else if rfFrontEndRow}
          <div class="rf-front-end-row" role="radiogroup" aria-label="AGC"
            data-testid="dsp-agcMode"
            style={`--agc-columns: ${Math.min(3, agcOptions.length)}`}
            data-disabled-reason={agcBehavior.available ? undefined : 'field-not-observed'}>
            <span class="rf-front-end-row-label">AGC</span>
            <div class="dsp-agc-grid">
              {@render agcKeys(placementId)}
            </div>
          </div>
        {:else}
          <div class="dsp-agc-grid" role="radiogroup" aria-label="AGC" data-testid="dsp-agcMode"
            style={`--agc-columns: ${Math.min(3, agcOptions.length)}`}
            data-disabled-reason={agcBehavior.available ? undefined : 'field-not-observed'}>
            {@render agcKeys(placementId)}
          </div>
        {/if}
      {/snippet}
    </InstrumentPlacement>
  {/if}
{/snippet}

{@render children({
  nrActive, nbActive, notchMode, manualNotch, autoNotch,
  compactNb, compactNr, compactManualNotch, compactAutoNotch, compactRnn, agcMode,
})}

<style>
  .dsp-row { display: flex; flex-wrap: wrap; gap: 0.5rem; }
  .dsp-agc-grid {
    display: grid;
    grid-template-columns: repeat(var(--agc-columns), minmax(28px, 1fr));
    gap: var(--dl-studioline-gap-micro, var(--dl-fieldline-gap, 6px));
    width: 100%;
  }
  .agc-key { display: flex; min-width: 0; }
  .agc-key :global(button) {
    flex: 1 1 auto; min-height: 28px;
  }
  /* The button lays its children out as a flex row, so the label and the
   * AUTO speed line only stack vertically inside this single wrapper. */
  .agc-key-stack {
    display: flex; flex-direction: column; align-items: center;
    justify-content: center; min-width: 0; max-width: 100%;
  }
  .agc-key-label, .agc-auto-speed { display: block; max-width: 100%; }
  .agc-auto-speed {
    min-height: 1em;
    color: var(--dl-studioline-muted, var(--dl-fieldline-muted, var(--dl-segmentline-ink-soft, currentcolor)));
    font-size: 0.75em;
    line-height: 1;
  }
  .compact-dsp-button {
    display: grid; grid-template-columns: minmax(0, 1fr) 24px; gap: 2px; min-width: 0;
  }
  .compact-dsp-button > :global(button) { min-width: 0; }
  .dsp-settings-chevron { display: flex; min-width: 0; }
  .dsp-settings-chevron :global(button) { flex: 1 1 auto; min-width: 0; padding-inline: 2px; }
  .dsp-toggle[aria-pressed='true'], .dsp-choice[aria-pressed='true'] { font-weight: 700; }
  .dsp-toggle:disabled, .dsp-choice:disabled { cursor: not-allowed; }
  .dsp-toggle[data-pending-status='pending'] { font-style: italic; opacity: 0.75; }
  .dsp-choice[data-pending='true'] { font-style: italic; opacity: 0.75; }
  .sr-only {
    position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
    overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0;
  }
</style>
