<script lang="ts">
  import { CAPABILITY_ATTRIBUTE, CAPABILITY_DATA_KEY, TRANSMIT_CAPABILITIES } from '$lib/transmit-capabilities';
  import { onDestroy, untrack } from 'svelte';
  import '../controls/control-button.css';
  import { HardwareButton } from '$lib/Button';
  import { ValueControl } from '../controls/value-control';
  import { clamp, rawToPercentDisplay, snapToStep } from '../../primitives/scalar/value-control-core';
  import {
    breakInDelayMsForRaw,
    breakInDelayMsText,
    breakInDelayRawForMs,
  } from '$lib/radio/break-in-delay';
  import { finiteValue, valueText } from '../../primitives/reading-text';
  import { getLocale, t } from '$lib/i18n';
  import type { PresentationPhase } from '../../primitives/control-feedback/control-feedback-presentation';
  import { createCommittedScalar } from '../../primitives/scalar/committed-scalar.svelte';
  import {
    createContinuousScalar, createDiscreteContinuousScalarPolicy,
    createHBarContinuousScalarPolicy,
  } from '../../primitives/scalar/continuous-scalar.svelte';

  import { isApfActive } from './cw-panel-logic';
  import {
    deriveCwProps,
    getBreakInDelayControlFeedback,
    getCwPitchControlFeedback,
    getCwHandlers,
    getKeySpeedControlFeedback,
  } from '$lib/runtime/adapters/panel-adapters';

  const handlers = getCwHandlers();
  let p = $derived(deriveCwProps());

  // MOR-2729: an unread break-in stays null — a fabricated 0 would light
  // the OFF choice before the radio reports anything. `null === choice.value`
  // is false, so no button is lit while unread.
  let breakIn = $derived(p.breakIn);
  let apfMode = $derived(p.apfMode ?? 0);
  let twinPeak = $derived(p.twinPeak ?? false);
  let currentMode = $derived(p.currentMode ?? 'CW');
  let apfDisabled = $derived(p.apfDisabled ?? false);
  let tpfDisabled = $derived(p.tpfDisabled ?? false);
  const onCwPitchChange = handlers.onCwPitchChange;
  const onKeySpeedChange = handlers.onKeySpeedChange;
  const onBreakInToggle = handlers.onBreakInToggle;
  const onBreakInModeChange = handlers.onBreakInModeChange;
  const onBreakInDelayChange = handlers.onBreakInDelayChange;
  const onApfChange = handlers.onApfChange;
  const onTwinPeakToggle = handlers.onTwinPeakToggle;
  const onAutoTune = handlers.onAutoTune;
  let showCw = $derived(p.hasCw);
  let showBreakIn = $derived(p.hasBreakIn);
  let showApf = $derived(p.hasApf);
  let showTwinPeak = $derived(p.hasTwinPeak);
  let showAutoTune = $derived(p.autoTuneAvailable);
  let apfActive = $derived(isApfActive(apfMode));
  const BUSY_DELAY_PHASES = new Set(['submitted', 'queued', 'dispatched', 'awaiting-confirmation']);
  const TERMINAL_DELAY_PHASES = new Set(['confirmed', 'failed', 'timed-out', 'cancelled', 'superseded']);
  // MOR-6253: the published break-in delay table (FTX-1 raw codes 0..33 to
  // ms); null keeps the legacy 0..255 percent behaviour (every Icom).
  let breakInDelayTable = $derived(p.breakInDelayDomain ?? null);
  const validDelay = (value: unknown): value is number =>
    typeof value === 'number' && Number.isSafeInteger(value)
      && (breakInDelayTable === null
        ? value >= 0 && value <= 255
        : breakInDelayRawForMs(breakInDelayTable, value) !== null);
  /** The slider position: the raw code in table mode, the value itself otherwise. */
  const delaySliderValue = (ms: number | null): number | null => {
    if (ms === null) return null;
    if (breakInDelayTable === null) return ms;
    return breakInDelayRawForMs(breakInDelayTable, ms);
  };
  /** The reserved output slot widens for the table's longest text (`3000 ms`). */
  let delaySlotMinWidth = $derived(breakInDelayTable === null
    ? undefined : `${breakInDelayTable.display_max} ms`.length + 'ch');
  function validDelayFeedback(feedback: ReturnType<typeof getBreakInDelayControlFeedback>): boolean {
    if (feedback.availability === 'unavailable') return feedback.phase === 'unavailable'
      && feedback.confirmed === null && feedback.target === null && feedback.requestedTarget === null
      && !feedback.busy && feedback.outcome === null;
    if (feedback.availability !== 'available' || !validDelay(feedback.confirmed)) return false;
    const busy = BUSY_DELAY_PHASES.has(feedback.phase);
    if (feedback.busy !== busy) return false;
    if (busy) return validDelay(feedback.target) && validDelay(feedback.requestedTarget)
      && feedback.outcome === null;
    if (feedback.phase === 'idle') return feedback.target === null
      && feedback.requestedTarget === null && feedback.outcome === null;
    return TERMINAL_DELAY_PHASES.has(feedback.phase) && feedback.target === null
      && validDelay(feedback.requestedTarget) && feedback.outcome?.phase === feedback.phase;
  }
  let candidateBreakInDelayFeedback = $derived(getBreakInDelayControlFeedback());
  let breakInDelayFeedback = $derived(validDelayFeedback(candidateBreakInDelayFeedback)
    ? candidateBreakInDelayFeedback : { ...candidateBreakInDelayFeedback,
      confirmed: null, target: null, requestedTarget: null, phase: 'unavailable' as const,
      busy: false, availability: 'unavailable' as const, outcome: null, transitionId: null });
  let breakInDelayEditable = $derived(
    breakInDelayFeedback.availability === 'available'
      && breakInDelayFeedback.confirmed !== null,
  );
  const feedbackIntegratedRange = { 'feedback-policy': 'feedback-integrated' } as const;
  const breakInDelayScalar = createCommittedScalar(
    () => ({
      feedback: breakInDelayFeedback,
      editable: breakInDelayEditable,
      contextKey: JSON.stringify([
        breakInDelayFeedback.sessionEpoch,
        breakInDelayFeedback.scope.control,
        breakInDelayFeedback.scope.receiver,
        breakInDelayFeedback.scope.slot ?? null,
      ]),
    }),
    {
      accepts: validDelay,
      normalize: (value) => breakInDelayTable === null
        ? snapToStep(clamp(value, 0, 255), 1, 0)
        : (breakInDelayRawForMs(breakInDelayTable, value) === null ? null : value),
      draftPolicy: 'normalize',
      describeTarget: (value) => breakInDelayTable === null
        ? rawToPercentDisplay(value) : breakInDelayMsText(value),
    },
    onBreakInDelayChange,
  );
  const breakInDelayLease = breakInDelayScalar.attachRenderer();
  let breakInDelayView = $state(untrack(() => breakInDelayLease.view));
  $effect.pre(() => { breakInDelayView = breakInDelayLease.view; });
  // MOR-2658: unread is an empty reserved slot — never the '—' placeholder,
  // and never a '%' without its number.
  const delayText = (value: number | null): string =>
    value === null ? ''
      : breakInDelayTable === null ? rawToPercentDisplay(value) : breakInDelayMsText(value);
  const delayLabel = (): string =>
    getLocale() === 'ru-RU' ? 'Задержка break-in' : 'Break-in Delay';
  const DELAY_PHASE_COPY: Record<'en' | 'ru', Record<PresentationPhase, string>> = {
    en: { unavailable: 'Control unavailable', idle: 'Confirmed', submitted: 'Requested',
      queued: 'Queued', dispatched: 'Dispatched', 'awaiting-confirmation': 'Awaiting',
      confirmed: 'Radio confirmed', failed: 'Failed', 'timed-out': 'Timed out',
      cancelled: 'Cancelled', superseded: 'Superseded' },
    ru: { unavailable: 'Управление недоступно', idle: 'Подтверждено', submitted: 'Запрошено',
      queued: 'В очереди', dispatched: 'Отправлено', 'awaiting-confirmation': 'Ожидание',
      confirmed: 'Радио подтвердило', failed: 'Ошибка', 'timed-out': 'Время истекло',
      cancelled: 'Запрос отменён', superseded: 'Запрос заменён' },
  };
  function breakInDelayMessage(phase: PresentationPhase, target: number | null,
    confirmed: number | null): string {
    const ru = getLocale() === 'ru-RU';
    const label = DELAY_PHASE_COPY[ru ? 'ru' : 'en'][phase], canonical = delayText(confirmed);
    if (phase === 'unavailable') return label;
    if (phase === 'idle' || phase === 'confirmed') return `${label}: ${canonical}`;
    return `${label} ${delayText(target)}; ${ru ? 'подтверждено' : 'confirmed'} ${canonical}`;
  }
  let retainedBreakInDelayAnnouncement: string | null = null;
  let breakInDelayAnnouncement = $derived.by(() => {
    const transition = breakInDelayView.presentation.politeAnnouncement;
    if (transition !== null) {
      retainedBreakInDelayAnnouncement = breakInDelayMessage(
        transition.phase,
        breakInDelayView.feedback.requestedTarget,
        breakInDelayView.confirmed,
      );
    }
    return retainedBreakInDelayAnnouncement;
  });
  let breakInDelayValueText = $derived(
    !breakInDelayView.editable
      ? breakInDelayMessage('unavailable', null, null)
      : breakInDelayView.editing
        ? `${getLocale() === 'ru-RU' ? 'Черновик' : 'Draft'} ${delayText(breakInDelayView.draft)}; ${getLocale() === 'ru-RU' ? 'подтверждено' : 'last confirmed'} ${delayText(breakInDelayView.confirmed)}`
        : breakInDelayMessage(
          breakInDelayView.feedback.phase,
          breakInDelayView.feedback.target ?? breakInDelayView.feedback.requestedTarget,
          breakInDelayView.confirmed,
        ),
  );
  function updateBreakInDelayDraft(event: Event): void {
    const raw = (event.currentTarget as HTMLInputElement).valueAsNumber;
    if (breakInDelayTable === null) {
      breakInDelayLease.input(raw);
      return;
    }
    const ms = breakInDelayMsForRaw(breakInDelayTable, raw);
    if (ms !== null) breakInDelayLease.input(ms);
  }
  function commitBreakInDelay(event: Event): void {
    const target = event.currentTarget as HTMLInputElement;
    if (breakInDelayTable === null) {
      const restored = breakInDelayLease.commit(target.valueAsNumber);
      if (restored !== null) target.value = String(restored);
      return;
    }
    const ms = breakInDelayMsForRaw(breakInDelayTable, target.valueAsNumber);
    if (ms === null) return;
    const restored = breakInDelayLease.commit(ms);
    if (restored !== null) {
      target.value = String(breakInDelayRawForMs(breakInDelayTable, restored)
        ?? target.valueAsNumber);
    }
  }
  function cancelBreakInDelay(event?: Event): void {
    const restored = breakInDelayLease.cancel();
    if (event?.currentTarget instanceof HTMLInputElement) {
      if (restored !== null) {
        event.currentTarget.value = String(breakInDelayTable === null ? restored
          : (breakInDelayRawForMs(breakInDelayTable, restored) ?? restored));
      }
    }
  }
  function handleBreakInDelayKeydown(event: KeyboardEvent): void {
    if (event.key !== 'Escape') return;
    event.preventDefault();
    cancelBreakInDelay(event);
  }

  // MOR-2658: an unread value renders EMPTY in its reserved slot — never
  // the '--- Hz' / '--- WPM' family, and never a unit without its number.
  // An empty slot fabricates nothing, so MOR-1409 A12 is satisfied by
  // empty, not by dashes. The renderers call these with Number.NaN for an
  // unread value; finite values render exactly as before.
  function formatCwPitchDisplay(hz: number): string {
    return valueText(finiteValue(hz), (value) => `${value} Hz`);
  }
  function formatKeySpeedDisplay(wpm: number): string {
    return valueText(finiteValue(wpm), (value) => `${value} WPM`);
  }
  let cwPitchFeedback = $derived(getCwPitchControlFeedback());
  let keySpeedFeedback = $derived(getKeySpeedControlFeedback());
  // MOR-1682: the pitch domain comes from the profile's `controls.cw_pitch`
  // entry when it publishes a usable one; 300/900/5 is the explicit
  // today-behaviour fallback for a radio that publishes none.
  let cwPitchDomain = $derived(p.cwPitchDomain ?? { min: 300, max: 900, step: 5 });
  // MOR-2475 F1: same derivation for key speed from `controls.key_speed`;
  // 6/48/1 is the fallback for a radio that publishes none.
  let keySpeedDomain = $derived(p.keySpeedDomain ?? { min: 6, max: 48, step: 1 });
  // MOR-2706: each value slot's reserved width derives from the profile's
  // published control domain — the widest text the readout can print is the
  // domain max in its own unit (FTX-1 cw_pitch 300..1050 → '1050 Hz' = 7ch;
  // the legacy fallback 300..900 → '900 Hz' = 6ch; key speed 6..48 →
  // '48 WPM' = 6ch), never a raised constant. The stylesheet's 6ch is the
  // floor for a radio that publishes no domain.
  let pitchSlotMinWidth = $derived(`${cwPitchDomain.max} Hz`.length + 'ch');
  let speedSlotMinWidth = $derived(`${keySpeedDomain.max} WPM`.length + 'ch');
  const cwPitchBinding = createContinuousScalar(
    () => ({
      evidence: 'command-feedback', feedback: cwPitchFeedback, command: 'set_cw_pitch',
      domain: {
        min: cwPitchDomain.min, max: cwPitchDomain.max, step: cwPitchDomain.step,
        defaultValue: null, fineStepDivisor: 10,
      },
      enabled: showCw, request: onCwPitchChange,
    }),
    createHBarContinuousScalarPolicy({
      preview: 'optimistic', debounceMs: 50, describeTarget: formatCwPitchDisplay,
    }),
  );
  const keySpeedBinding = createContinuousScalar(
    () => ({
      evidence: 'command-feedback', feedback: keySpeedFeedback, command: 'set_key_speed',
      domain: {
        min: keySpeedDomain.min, max: keySpeedDomain.max, step: keySpeedDomain.step,
        defaultValue: null, fineStepDivisor: 10,
      },
      enabled: showCw, request: onKeySpeedChange,
    }),
    createDiscreteContinuousScalarPolicy({
      debounceMs: 50, describeTarget: formatKeySpeedDisplay,
    }),
  );
  onDestroy(() => {
    breakInDelayScalar.destroy();
    cwPitchBinding.destroy();
    keySpeedBinding.destroy();
  });
  const feedbackIntegratedControl = { 'feedback-policy': 'feedback-integrated' } as const;
</script>

{#if showCw}
  <div class="panel-body">
    <div class="cw-mode-line">
      <span class="cw-mode-label">RX mode</span>
      <span class="cw-mode-value">{currentMode}</span>
    </div>

    <!-- MOR-2658: each value keeps its own reserved slot (MOR-2706: derived
         from the profile's control domain, 6ch the floor — covers `900 Hz`)
         so a first reading cannot shift the row. -->
    <div class="cw-value-slot" style:--cw-value-min-width={pitchSlotMinWidth}>
      <ValueControl
        {...feedbackIntegratedControl}
        label="CW Pitch"
        binding={cwPitchBinding}
        unit="Hz"
        renderer="hbar"
        accentColor="var(--v2-accent-cyan)"
        variant="hardware-illuminated"
        displayFn={formatCwPitchDisplay}
      />
    </div>

    <div class="cw-value-slot" style:--cw-value-min-width={speedSlotMinWidth}
      {...{ [CAPABILITY_ATTRIBUTE]: TRANSMIT_CAPABILITIES.txSettings.id }}>
      <ValueControl
        {...feedbackIntegratedControl}
        label="Key Speed"
        binding={keySpeedBinding}
        unit="WPM"
        renderer="discrete"
        tickStyle="notch"
        accentColor="var(--v2-accent-orange)"
        variant="hardware-illuminated"
        displayFn={formatKeySpeedDisplay}
      />
    </div>

    <div class="toggle-row">
      <!-- MOR-2729: the break-in control draws exactly the profile's
           published choices (`breakInChoices` off `deriveCwProps`, empty on
           X6100/X6200 ⇒ no key at all), never the v2 hard-coded trio. -->
      {#if showBreakIn && p.breakInChoices.length > 0}
        <!-- MOR-2797: the same visible row label the Standard face's
             break-in row has — the bare OFF / ON choice labels read as
             "something is on", not as break-in. -->
        <span class="toggle-row-label" data-testid="cw-break-in-label"
        >{t('core.cwKeyer.breakIn.label')}</span>
        {#each p.breakInChoices as choice (choice.value)}
          <HardwareButton
            indicator="edge-left" active={breakIn === choice.value}
            color={choice.value === 0 ? 'cyan' : 'orange'}
            onclick={() => onBreakInModeChange(choice.value)}
            data={{ [CAPABILITY_DATA_KEY]: TRANSMIT_CAPABILITIES.cwBreakIn.id }}
          >
            {choice.label}
          </HardwareButton>
        {/each}
      {/if}
      {#if showApf}
        <HardwareButton indicator="edge-left" active={apfActive} disabled={apfDisabled} title={apfDisabled ? 'APF only works in CW/CW-R' : null} color="cyan" onclick={() => onApfChange(apfMode > 0 ? 0 : 1)}>
          APF
        </HardwareButton>
      {/if}
      {#if showTwinPeak}
        <HardwareButton indicator="edge-left" active={twinPeak} disabled={tpfDisabled} title={tpfDisabled ? 'Twin Peak Filter only works in RTTY/RTTY-R' : null} color="cyan" onclick={() => onTwinPeakToggle()}>
          TPF
        </HardwareButton>
      {/if}
    </div>

    {#if showBreakIn && breakIn === 1}
      <label class="break-in-delay-control" data-testid="cw-break-in-delay-control">
        <span class="break-in-delay-header">
          <span>{delayLabel()}</span>
          <!-- MOR-2658: an unread delay renders EMPTY in the reserved output
               slot below — never a '—' placeholder. -->
          <output data-testid="cw-break-in-delay-value" style:min-width={delaySlotMinWidth}>
            {breakInDelayView.editable ? delayText(breakInDelayView.displayed) : ''}
          </output>
        </span>
        <input
          data-testid="cw-break-in-delay"
          {...{ [CAPABILITY_ATTRIBUTE]: TRANSMIT_CAPABILITIES.cwBreakIn.id }}
          type="range"
          min={breakInDelayTable?.raw_min ?? 0}
          max={breakInDelayTable?.raw_max ?? 255}
          step={breakInDelayTable?.raw_step ?? 1}
          value={delaySliderValue(breakInDelayView.displayed) ?? undefined}
          {...feedbackIntegratedRange}
          disabled={!breakInDelayView.editable}
          aria-label={delayLabel()}
          aria-valuenow={delaySliderValue(breakInDelayView.displayed) ?? undefined}
          aria-valuetext={breakInDelayValueText}
          aria-busy={breakInDelayView.presentation.attributes['aria-busy']}
          data-command-phase={breakInDelayView.presentation.attributes['data-command-phase']}
          oninput={updateBreakInDelayDraft}
          onchange={commitBreakInDelay}
          onpointercancel={cancelBreakInDelay}
          onkeydown={handleBreakInDelayKeydown}
        />
        <span class="break-in-delay-phase" aria-hidden="true">
          ● {breakInDelayView.feedback.phase}
        </span>
        {#if breakInDelayAnnouncement}
          <span
            class="sr-only" role="status" aria-live="polite" aria-atomic="true"
            data-testid="cw-break-in-delay-live"
          >{breakInDelayAnnouncement}</span>
        {/if}
      </label>
    {/if}

    {#if showAutoTune}
      <div class="toggle-row">
        <HardwareButton indicator="edge-left" color="green" onclick={() => onAutoTune()}>
          AUTO TUNE
        </HardwareButton>
      </div>
    {/if}
  </div>
{/if}

<style>
  .panel-body {
    display: flex;
    flex-direction: column;
    gap: 8px;
    padding: 8px 8px;
  }

  .cw-mode-line {
    display: flex;
    flex-direction: row;
    align-items: baseline;
    justify-content: space-between;
    gap: 8px;
  }

  .cw-mode-label {
    color: var(--v2-text-subdued);
    font-family: 'Roboto Mono', monospace;
    font-size: 9px;
    font-weight: 700;
    letter-spacing: 0.08em;
    text-transform: uppercase;
  }

  .cw-mode-value {
    color: var(--v2-text-header);
    font-family: 'Roboto Mono', monospace;
    font-size: 11px;
    font-weight: 700;
  }

  .toggle-row {
    display: flex;
    align-items: center;
    gap: 8px;
  }

  /* MOR-2797: the break-in buttons' visible row label, styled like the
     panel's own RX-mode label — upper-case comes from the stylesheet, so
     the catalog text stays per-locale. */
  .toggle-row-label {
    color: var(--v2-text-subdued);
    font-family: 'Roboto Mono', monospace;
    font-size: 9px;
    font-weight: 700;
    letter-spacing: 0.08em;
    text-transform: uppercase;
  }

  .break-in-delay-control {
    display: grid;
    gap: 4px;
    color: var(--v2-text-label, var(--v2-text-dim));
    font: 700 10px/1.4 'Roboto Mono', monospace;
  }

  .break-in-delay-header {
    display: flex;
    justify-content: space-between;
  }

  /* MOR-2658: the pitch/speed value box stays reserved for unread AND
     each known value — the reservation derives from the profile's control
     domain via the per-slot `--cw-value-min-width` inline custom property
     (MOR-2706; 6ch is the floor, covering the legacy fallback '900 Hz'),
     and `inline-block` is what makes the min-width apply to the renderer's
     inline value span, so a first reading cannot shift the row.
     `min-height: 1lh` keeps the box one text line tall when EMPTY, and
     `align-self: center` takes it out of the header's baseline alignment:
     an empty inline-block has no text baseline, so baseline-aligned it
     pulls the row up by 3px (caught by the visual run on this change).
     Both known and unknown states then share the same box. */
  .cw-value-slot :global(.vc-value) {
    display: inline-block;
    min-width: var(--cw-value-min-width, 6ch);
    min-height: 1lh;
    align-self: center;
    font-variant-numeric: tabular-nums;
  }

  /* MOR-2658: the delay value box stays reserved for unread AND each known
     value — `4ch` covers the widest text (`100%`), and `inline-block` is
     what makes the min-width apply to the inline <output>, so a first
     reading cannot shift the row. */
  .break-in-delay-header output {
    display: inline-block;
    min-width: 4ch;
    text-align: right;
    font-variant-numeric: tabular-nums;
  }

  .break-in-delay-control input { width: 100%; accent-color: var(--v2-accent-cyan); }
  .break-in-delay-phase { font-size: 9px; text-transform: uppercase; opacity: 0.8; }
  .sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }

  @media (forced-colors: active) {
    .break-in-delay-control input { border: 1px solid CanvasText; }
    .break-in-delay-phase { forced-color-adjust: none; color: CanvasText; }
  }

  @media (prefers-reduced-motion: reduce) {
    .break-in-delay-control, .break-in-delay-control * { transition: none !important; }
  }

</style>
