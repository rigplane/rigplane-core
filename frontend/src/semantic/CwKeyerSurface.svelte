<!--
  Semantic CW-keyer surface (MOR-1310, vocabulary slice 9B) — SAFETY-CRITICAL.

  Presentation only. It renders the MOR-1296 `cwKeyer` fact group — break-in
  posture (+delay), keyer speed, CW pitch, reverse paddle, APF and the twin-peak
  filter — and emits control intents as callbacks. It owns only local renderer
  interaction and issued presentation events; it consults no controller and
  owns no TX authority (v3 ADR invariant 11).

  SAFETY. Five rules govern this file and nothing may relax them:

  (1) NOT A KEY PATH. Break-in KEYS THE TRANSMITTER, but this surface never
      keys it: exactly one `<RxTxSurface>` remains the key/unkey authority
      (MOR-1262 decomposition R9). Every intent below is a SETTING intent
      (`set_break_in`, `set_cw_pitch`, …); nothing here takes a TX lease, sends
      a PTT command or asks for a carrier. RX frequency correction is a
      non-TX setting intent when its explicit availability is supplied; it
      carries no key, tuner, break-in, or TX-authority semantics.

  (2) BREAK-IN IS AN ORDINARY SETTING (MOR-5396). It is gated ONLY by its
      own reading and availability, like every other control here. It used
      to be disabled whenever `view.txPermit` was not positively `'allowed'`
      (MOR-1296 O2, fail-closed). The owner ruled on 2026-12-07 that the app
      does not limit transmit — only the radio does — so the static band
      table never disables this setting: a hand-written table per radio
      model, with no region, must not prohibit it when it guesses wrong.
      Nothing here reads a permit: no `getFrequencyPermit` call, no band-plan
      lookup, no `txBands` (MOR-1296 §2, "no second permit").

  (3) AN UNUSABLE CONTROL STATES WHY. A break-in control that is disabled —
      its own reading unobserved, or the control absent on this radio model —
      carries the field's own disabled-reason sentence in its `title`
      (`disabledFieldReasonText`) rather than leaving the operator a dead
      control with no cause.

  (4) THIS GROUP IS NOT UNIFORMLY "CW". `twinPeak` is an RTTY control living in
      the CW family for v2 reasons (MOR-1296 O1), and its
      `mutually-exclusive-control` reason is rendered with RTTY named — as is
      APF's with CW named. Presenting the block as plain "CW" would leave the
      operator a permanently-disabled control with no explanation.

  (5) UNKNOWN IS RENDERED AS EMPTY, NOT AS A SENTENCE (MOR-2690). An
      unreadable break-in state must never present as "the key is safe", so
      `breakInPosture` still groups `unknown` WITH `armed`, never with `off`:
      the keys stay BARE (no `aria-pressed`) and the posture line renders
      EMPTY in its reserved slot. The owner ordered the unknown sentence
      removed: "если нет у радио, не вижу причины оставлять на вебе".
-->
<script module lang="ts">
  import { t } from '$lib/i18n';
  import { CW_CONTINUOUS_LEVELS } from './CwKeyerInstrumentHost.svelte';
  import type { BreakInChoice } from '$lib/types/capabilities';
  import type { BreakInMode, CwKeyerField } from './radio-view-model';
  import { pressedOf } from './pressed-of';
  import { readingText } from '../primitives/reading-text';

  /** MOR-2729: wire int → the reading's decode tag (see `breakInMode` in
   *  `radio-view-model-adapter.ts`), the mirror half of that ONE decode
   *  point, kept surface-local by the import-closure rule below. */
  const WIRE_DECODE: readonly string[] = ['off', 'semi', 'full'];
  /** APF as two ABSOLUTE choices over its ordinal, `[label, on]`. */
  export const APF_CHOICES = [['off', false], ['on', true]] as const;
  /** `[field, label, min, max, step, unit]` in the RAW wire units `CwPanel`
   *  has always used — rescaling here would silently move a setting. */
  export const CW_LEVELS = [
    ...CW_CONTINUOUS_LEVELS.map(([field, label, min, max, step, unit]) =>
      [field, label, min, max, step, unit] as const),
    ['breakInDelay', 'Break-in delay', 0, 255, 1, ''],
  ] as const;
  export type CwLevelField = (typeof CW_LEVELS)[number][0];
  /** Break-in as the operator must read it. `unknown` is NOT 'off' (rule 5).
   *  MOR-2690: the unknown SENTENCE is gone — an unread break-in renders
   *  EMPTY in its reserved line, never the word unknown and never 'off'. */
  export type BreakInPosture = 'off' | 'armed' | 'unknown';
  export const POSTURE_LABEL: Record<BreakInPosture, string> = {
    off: 'break-in off — the key does not transmit',
    armed: 'break-in ARMED — the key transmits',
    unknown: '',
  };
  /** Rule 4 — the mutex reason, per field, with the OTHER mode named. The
   *  `mutually-exclusive-control` code is generic by design (MOR-1293), so the
   *  words have to come from here. */
  export const MUTEX_LABEL = {
    apf: 'audio peak filter works only in CW / CW-R',
    twinPeak: 'twin-peak filter is an RTTY control — works only in RTTY / RTTY-R',
  } as const;

  /** Honest text (MOR-2653): an unread fact reads as EMPTY in its reserved
   *  slot — never a placeholder dash and never a v2 default. MOR-2688 S3: the
   *  ONE unread predicate lives in `readingText`; the on/off boolean wording
   *  stays this surface's own formatter. */
  export const textOf = (f: CwKeyerField<unknown>): string =>
    readingText(f, (v) =>
      typeof v === 'boolean' ? (v ? 'on' : 'off') : String(v));
  /** Rule 5: only a positively-read `'off'` is `'off'`. */
  export const breakInPosture = (f: CwKeyerField<BreakInMode>): BreakInPosture =>
    f.reading.status !== 'known' ? 'unknown' : f.reading.value === 'off' ? 'off' : 'armed';
</script>

<script lang="ts">
  import { disabledFieldReasonText } from './disabled-reason';
  import { CAPABILITY_ATTRIBUTE, TRANSMIT_CAPABILITIES } from '$lib/transmit-capabilities';
  import {
    breakInDelayMsForRaw,
    breakInDelayMsText,
    breakInDelayRawForMs,
  } from '$lib/radio/break-in-delay';
  import type { ControlDomain } from '$lib/types/capabilities';
  import { onDestroy, untrack } from 'svelte';
  import {
    type ControlFeedbackPresentationInput,
    type PresentationPhase,
  } from '../primitives/control-feedback/control-feedback-presentation';
  import { createCommittedScalar } from '../primitives/scalar/committed-scalar.svelte';
  import { clamp, snapToStep } from '../primitives/scalar/value-control-core';
  import {
    bindChoiceInstrument,
    bindToggleInstrument,
    usable,
  } from '../primitives/control-instruments/control-instrument-behavior';
  import type { CwKeyerInstrumentHandles } from './CwKeyerInstrumentHost.svelte';
  import type { RadioViewModel } from './radio-view-model';

  type BreakInDelayFeedback = ControlFeedbackPresentationInput<number> & {
    readonly sessionEpoch?: number;
    readonly scope?: Readonly<{ control: string; receiver: number; slot?: string }>;
  };

  interface Props {
    view: RadioViewModel;
    continuousHandles: CwKeyerInstrumentHandles;
    showKeyerSpeed?: boolean;
    showPitchHz?: boolean;
    standard?: boolean;
    onBreakInMode?: (mode: number) => void;
    onLevelChange?: (field: CwLevelField, value: number) => void;
    onApfOn?: (on: boolean) => void;
    onTwinPeakToggle?: () => void;
    onReversePaddleToggle?: () => void;
    breakInDelayFeedback?: Readonly<BreakInDelayFeedback>;
    /** MOR-2729: the profile's published break-in choices — exactly these
     *  values, exactly these labels, `[]` ⇒ NO break-in block at all
     *  (X6100, X6200). Absent (`undefined`) means no break-in control,
     *  the same no-choice treatment `notchWidthChoices` takes. */
    breakInChoices?: readonly BreakInChoice[];
    /** MOR-6253: the published break-in delay table (raw codes to ms);
     *  `null`/`undefined` keeps the legacy 0..255 wire-unit behaviour. */
    breakInDelayDomain?: ControlDomain | null;
    autoTuneAvailable?: boolean;
    onAutoTune?: () => void;
  }
  let {
    view, continuousHandles, showKeyerSpeed = true, showPitchHz = true, standard = false,
    onBreakInMode, onLevelChange, onApfOn, onTwinPeakToggle, onReversePaddleToggle,
    breakInDelayFeedback,
    breakInChoices,
    breakInDelayDomain,
    autoTuneAvailable = false, onAutoTune,
  }: Props = $props();

  /** Absent group ⇒ this surface renders nothing (S0 optional-group doctrine). */
  let cw = $derived(view.cwKeyer);
  let extraOpen = $state(false);
  /** MOR-2653: an unread mode renders EMPTY in its reserved slot.
   *  MOR-2688 S3: the group is optional, so its presence is guarded at the
   *  call site; the unread predicate itself lives in `readingText`. */
  let rxMode = $derived(view.modeFilter ? readingText(view.modeFilter.currentMode) : '');
  /** MOR-2706: the RX-mode slot's reserved width derives from the mounted
   *  profile's own mode catalog (`modeFilter.modeChoices`) — the widest
   *  label it can print (FTX-1 'DATA-FM-N' = 9ch, IC-7300 'RTTY-R' = 6ch),
   *  the #3751 LCD mode-box treatment, never a raised constant. Fixed when
   *  the capabilities load; a reading never changes it. The stylesheet's
   *  5ch stays the floor for a catalog no longer than that. */
  let rxModeMinWidth = $derived.by(() => {
    let longest = 0;
    for (const mode of view.modeFilter?.modeChoices ?? []) {
      if (mode.length > longest) longest = mode.length;
    }
    return longest > 5 ? `${longest}ch` : undefined;
  });
  /** Rule 2: break-in has no permit gate. Its ONLY gate is its own field
   *  (`usable(cw.breakIn)` — present on this radio model and read), exactly
   *  like every other setting here; the renderer and the handler below read
   *  that one predicate so both are the same decision. */
  const breakInId = $props.id();
  const breakInPostureId = `${breakInId}-posture`;
  const mutexed = (field: 'apf' | 'twinPeak'): boolean =>
    view.disabledReasons.some((r) => r.field === `cwKeyer.${field}`);
  const reversePaddleToggle = bindToggleInstrument(() => ({
    field: cw?.reversePaddle,
    // The handler owns its zero-argument inversion; the binding's next value
    // is intentionally not forwarded.
    invoke: () => onReversePaddleToggle?.(),
  }));
  const twinPeakToggle = bindToggleInstrument(() => ({
    field: cw?.twinPeak,
    blocked: mutexed('twinPeak'),
    // The handler owns its zero-argument inversion; the binding's next value
    // is intentionally not forwarded.
    invoke: () => onTwinPeakToggle?.(),
  }));
  const apfChoice = bindChoiceInstrument(() => {
    const field = cw?.apf;
    return {
      field: field === undefined ? undefined : {
        availability: field.availability,
        reading: field.reading.status === 'known'
          ? { status: 'known' as const, value: field.reading.value > 0 }
          : { status: 'unknown' as const },
      },
      blocked: mutexed('apf'),
      choices: APF_CHOICES.map(([, on]) => on),
      invoke: (on: boolean) => onApfOn?.(on),
    };
  });

  /** MOR-2729: the drawn choice list — exactly the profile's published
   *  values. Absent and empty both draw NO break-in block. */
  let breakInList = $derived(breakInChoices ?? []);
  /** The handler half of every gate. `disabled` alone is not enough: a design
   *  language may restyle these controls, and a programmatic click must not
   *  set what the widget refused. */
  function setBreakIn(mode: number): void {
    if (cw && usable(cw.breakIn)) onBreakInMode?.(mode);
  }
  function toggleBreakIn(decode: string, mode: number): void {
    setBreakIn(
      cw?.breakIn.reading.status === 'known' && cw.breakIn.reading.value === decode ? 0 : mode,
    );
  }
  function setLevel(field: CwLevelField, value: number): void {
    if (cw && usable(cw[field])) onLevelChange?.(field, value);
  }
  onDestroy(() => {
    breakInDelayScalar.destroy();
  });
  const BUSY_BREAK_IN_DELAY_PHASES: ReadonlySet<PresentationPhase> = new Set([
    'submitted', 'queued', 'dispatched', 'awaiting-confirmation',
  ]);
  const TERMINAL_BREAK_IN_DELAY_PHASES: ReadonlySet<PresentationPhase> = new Set([
    'confirmed', 'failed', 'timed-out', 'cancelled', 'superseded',
  ]);
  const BREAK_IN_DELAY_PHASES: ReadonlySet<PresentationPhase> = new Set([
    'unavailable', 'idle', ...BUSY_BREAK_IN_DELAY_PHASES, ...TERMINAL_BREAK_IN_DELAY_PHASES,
  ]);
  const unavailableFeedback: Readonly<ControlFeedbackPresentationInput<number>> = Object.freeze({
    confirmed: null, target: null, requestedTarget: null, phase: 'unavailable',
    transitionId: null, outcome: null,
  });
  const breakInDelayRange = CW_LEVELS.find(([field]) => field === 'breakInDelay')!;
  // MOR-6253: the published break-in delay table (FTX-1 raw codes 0..33 to
  // ms); null keeps the legacy 0..255 wire-unit behaviour (every Icom).
  let delayTable = $derived(breakInDelayDomain ?? null);
  const validLevel = (value: unknown): value is number =>
    typeof value === 'number' && Number.isSafeInteger(value)
      && (delayTable === null
        ? value >= breakInDelayRange[2] && value <= breakInDelayRange[3]
          && (value - breakInDelayRange[2]) % breakInDelayRange[4] === 0
        : breakInDelayRawForMs(delayTable, value) !== null);
  /** The slider position: the raw code in table mode, the value itself otherwise. */
  const delaySliderValue = (ms: number | null): number | null => {
    if (ms === null) return null;
    if (delayTable === null) return ms;
    return breakInDelayRawForMs(delayTable, ms);
  };
  function validFeedback(value: Readonly<ControlFeedbackPresentationInput<number>>): boolean {
    const { confirmed, target, requestedTarget, phase, transitionId, outcome } = value;
    if (!BREAK_IN_DELAY_PHASES.has(phase)) return false;
    if (phase === 'unavailable') {
      return confirmed === null && target === null && requestedTarget === null && outcome === null;
    }
    if (!validLevel(confirmed) || (target !== null && !validLevel(target))
      || (requestedTarget !== null && !validLevel(requestedTarget))) return false;
    if (phase === 'idle') return target === null && requestedTarget === null && outcome === null;
    if (BUSY_BREAK_IN_DELAY_PHASES.has(phase)) {
      return target !== null && requestedTarget !== null && outcome === null
        && typeof transitionId === 'string' && transitionId.length > 0;
    }
    return target === null && requestedTarget !== null && outcome?.phase === phase
      && typeof transitionId === 'string' && transitionId.length > 0;
  }
  let effectiveBreakInDelayFeedback = $derived.by<Readonly<BreakInDelayFeedback>>(() => {
    let candidate: Readonly<BreakInDelayFeedback>;
    if (breakInDelayFeedback !== undefined) candidate = breakInDelayFeedback;
    else {
      const field = cw?.breakInDelay;
      const confirmed = field?.reading.status === 'known' ? field.reading.value : null;
      const phase = field !== undefined && usable(field) ? 'idle' : 'unavailable';
      candidate = {
        confirmed, target: null, requestedTarget: null, phase,
        transitionId: null, outcome: null,
      };
    }
    try { return validFeedback(candidate) ? candidate : unavailableFeedback; }
    catch { return unavailableFeedback; }
  });
  let hasBreakInDelayFeedback = $derived(breakInDelayFeedback !== undefined);
  let breakInDelayContextKey = $derived(JSON.stringify([
    'cw-keyer.break-in-delay',
    breakInDelayFeedback?.sessionEpoch ?? null,
    breakInDelayFeedback?.scope?.control ?? null,
    breakInDelayFeedback?.scope?.receiver ?? null,
    breakInDelayFeedback?.scope?.slot ?? null,
  ]));
  const INTEGRATED_RANGE_POLICY = { 'feedback-policy': 'feedback-integrated' } as const;
  let breakInDelayEditable = $derived(
    cw !== undefined && usable(cw.breakInDelay)
      && effectiveBreakInDelayFeedback.phase !== 'unavailable',
  );
  const breakInDelayScalar = createCommittedScalar(
    () => ({
      feedback: effectiveBreakInDelayFeedback,
      editable: breakInDelayEditable,
      contextKey: breakInDelayContextKey,
    }),
    {
      accepts: validLevel,
      normalize: (value) => delayTable === null
        ? snapToStep(clamp(
          value, breakInDelayRange[2], breakInDelayRange[3],
        ), breakInDelayRange[4], breakInDelayRange[2])
        : (breakInDelayRawForMs(delayTable, value) === null ? null : value),
      draftPolicy: 'reject-invalid',
      describeTarget: (value) => delayTable === null
        ? String(value) : breakInDelayMsText(value),
    },
    (value) => setLevel('breakInDelay', value),
  );
  const breakInDelayLease = breakInDelayScalar.attachRenderer();
  let breakInDelayView = $state(untrack(() => breakInDelayLease.view));
  $effect.pre(() => { breakInDelayView = breakInDelayLease.view; });
  let breakInDelayBusy = $derived(
    breakInDelayView.presentation.attributes['aria-busy'] === 'true',
  );
  let breakInDelayPhaseLabel = $derived(
    breakInDelayView.editing
      ? 'draft'
      : breakInDelayView.feedback.phase.replaceAll('-', ' '),
  );
  let breakInDelayValueText = $derived.by(() => {
    const confirmed = breakInDelayView.confirmed;
    if (confirmed === null) {
      return t('core.cwKeyer.breakInDelay.valueText.unavailable');
    }
    // MOR-6253: table-mode numbers read in milliseconds.
    const fmt = (value: number): string | number =>
      delayTable === null ? value : breakInDelayMsText(value);
    const draft = breakInDelayView.draft;
    if (draft !== null) {
      return t('core.cwKeyer.breakInDelay.valueText.draft', {
        draft: fmt(draft),
        confirmed: fmt(confirmed),
      });
    }
    if (breakInDelayBusy) {
      return t('core.cwKeyer.breakInDelay.valueText.requested', {
        displayed: fmt(breakInDelayView.displayed ?? confirmed),
        confirmed: fmt(confirmed),
      });
    }
    const requested = breakInDelayView.feedback.requestedTarget;
    if (breakInDelayView.feedback.outcome !== null && requested !== null
      && breakInDelayView.feedback.outcome.phase !== 'confirmed') {
      return t('core.cwKeyer.breakInDelay.valueText.outcome', {
        confirmed: fmt(confirmed),
        requested: fmt(requested),
        phase: breakInDelayView.feedback.outcome.phase,
      });
    }
    return t('core.cwKeyer.breakInDelay.valueText.confirmed', { confirmed: fmt(confirmed) });
  });
  /** The slider carries raw codes in table mode; the scalar carries ms. */
  function delayInputMs(raw: number): number | null {
    return delayTable === null ? raw : breakInDelayMsForRaw(delayTable, raw);
  }
  function delayRestoreRaw(restored: number, fallback: number): number {
    return delayTable === null ? restored
      : (breakInDelayRawForMs(delayTable, restored) ?? fallback);
  }
  function noteBreakInDelayInput(target: HTMLInputElement): void {
    const ms = delayInputMs(target.valueAsNumber);
    if (ms !== null) breakInDelayLease.input(ms);
  }
  function commitBreakInDelay(target: HTMLInputElement): void {
    const ms = delayInputMs(target.valueAsNumber);
    if (ms === null) return;
    const restored = breakInDelayLease.commit(ms);
    if (restored !== null) target.value = String(delayRestoreRaw(restored, target.valueAsNumber));
  }
  function cancelBreakInDelay(target: HTMLInputElement): void {
    const restored = breakInDelayLease.cancel();
    if (restored !== null) target.value = String(delayRestoreRaw(restored, restored));
  }
  function keyBreakInDelay(event: KeyboardEvent & { currentTarget: HTMLInputElement }): void {
    if (event.key !== 'Escape') return;
    event.preventDefault();
    cancelBreakInDelay(event.currentTarget);
  }
  function requestRxFrequencyCorrection(): void {
    if (autoTuneAvailable) onAutoTune?.();
  }
</script>

{#if cw}
  <!-- Rule 4: named for what it actually holds, not "CW". -->
  <section
    class="cw-keyer-surface" class:standard data-testid="cw-keyer-surface"
    aria-label="CW keyer and audio peak filters"
  >
    {#if standard}
      <div class="cw-mode-line" data-testid="cw-keyer-rx-mode">
        <span>RX MODE</span><output style:min-width={rxModeMinWidth}>{rxMode}</output>
      </div>
      {#if showPitchHz}
        {@render continuousHandles.pitchHz({
          form: 'hbar', compact: false, showLabel: true, showValue: true,
          variant: 'hardware-illuminated',
        })}
      {/if}
      {#if showKeyerSpeed}
        {@render continuousHandles.keyerSpeed({
          form: 'hbar', compact: false, showLabel: true, showValue: true,
          variant: 'hardware-illuminated',
        })}
      {/if}
    {/if}
    {#if cw.breakIn.availability.structural && breakInList.length > 0}
      <div
        class="cw-keyer-block" data-testid="cw-keyer-break-in"
        data-posture={breakInPosture(cw.breakIn)}
      >
        <div class="cw-keyer-row" role="group" aria-label="Break-in">
          {#if standard}
            <!-- MOR-2797: the row's visible label — the FTX-1's
                 OFF/ON domain left this row as a lone 'ON' button that read
                 as "something is on", not as break-in. Upper-case comes from
                 the stylesheet, never from upper-casing the catalog text. -->
            <span class="cw-keyer-row-label" data-testid="cw-keyer-break-in-label"
            >{t('core.cwKeyer.breakIn.label')}</span>
          {/if}
          <!-- MOR-2729: the keys draw exactly the profile's published
               choices; `standard` still drops the `off` key for its 2-col
               grid, FTX-1 ([OFF, ON]) ⇒ only ON. -->
          {#each (standard ? breakInList.filter((c) => WIRE_DECODE[c.value] !== 'off')
            : breakInList) as choice (choice.value)}
            {@const decode = WIRE_DECODE[choice.value]}
            <!-- MOR-2690: a KEY, not a radio. `role="radio"` REQUIRES
                 `aria-checked`, and on an unread reading a missing or `false`
                 value reads as OFF — a claim about a reading the radio never
                 reported. `aria-pressed` appears only when the state is
                 KNOWN. The ONLY gate is the field's own (rule 2). -->
            <button
              type="button" class="cw-keyer-choice"
              {...{ [CAPABILITY_ATTRIBUTE]: TRANSMIT_CAPABILITIES.cwBreakIn.id }}
              data-testid={`cw-keyer-break-in-${decode ?? String(choice.value)}`}
              aria-pressed={cw.breakIn.reading.status === 'known'
                ? cw.breakIn.reading.value === decode : undefined}
              aria-describedby={breakInPosture(cw.breakIn) === 'unknown' ? undefined : breakInPostureId}
              title={disabledFieldReasonText(cw.breakIn)}
              disabled={!usable(cw.breakIn)}
              onclick={() => (standard && decode !== 'off'
                ? toggleBreakIn(decode!, choice.value) : setBreakIn(choice.value))}
            >{standard ? choice.label.toUpperCase() : choice.label}</button>
          {/each}
        </div>
        <!-- Rule 5: the posture is TEXT, so it survives forced-colors and so
             "armed" reads differently from "off". It is a SENTENCE, so it
             gets its own line below the keys and may wrap.
             MOR-2690: an UNREAD posture renders EMPTY on that reserved line —
             the line keeps its box (nothing moves when the reading arrives),
             and an empty line is referenced by no `aria-describedby`. -->
        <p id={breakInPostureId} class="cw-keyer-sentence cw-keyer-posture-line" class:sr-only={standard}>
          <output data-testid="cw-keyer-posture">{POSTURE_LABEL[breakInPosture(cw.breakIn)]}</output>
        </p>
      </div>
    {/if}

    {#if !standard}
      {#if showKeyerSpeed}{@render continuousHandles.keyerSpeed()}{/if}
      {#if showPitchHz}{@render continuousHandles.pitchHz()}{/if}
    {/if}

    {#snippet cwSettings()}
    {#each CW_LEVELS.filter(([field]) => field !== 'keyerSpeed' && field !== 'pitchHz') as [field, label, min, max, step, unit] (field)}
      {@const f = cw[field]}
      {#if f.availability.structural && (!standard || field !== 'breakInDelay'
        || (cw.breakIn.reading.status === 'known' && cw.breakIn.reading.value === 'semi'))}
        <label
          class="cw-keyer-level" data-testid={`cw-keyer-${field}`}
          {...{ [CAPABILITY_ATTRIBUTE]: field === 'breakInDelay' ? TRANSMIT_CAPABILITIES.cwBreakIn.id : undefined }}
          data-observed={usable(f)}
        >
          <span class="cw-keyer-name">{label}</span>
          {#if field === 'breakInDelay'}
            <input
              {...INTEGRATED_RANGE_POLICY} type="range"
              min={delayTable?.raw_min ?? min} max={delayTable?.raw_max ?? max}
              step={delayTable?.raw_step ?? step}
              value={delaySliderValue(breakInDelayView.displayed)
                ?? (hasBreakInDelayFeedback ? undefined : (delayTable?.raw_min ?? min))}
              title={disabledFieldReasonText(f)}
              disabled={hasBreakInDelayFeedback ? !breakInDelayView.editable : !usable(f)}
              data-command-phase={hasBreakInDelayFeedback
                ? breakInDelayView.presentation.attributes['data-command-phase'] : undefined}
              aria-busy={hasBreakInDelayFeedback
                ? breakInDelayView.presentation.attributes['aria-busy'] : undefined}
              aria-valuenow={hasBreakInDelayFeedback
                ? (delaySliderValue(breakInDelayView.displayed) ?? undefined) : undefined}
              aria-valuetext={hasBreakInDelayFeedback ? breakInDelayValueText : undefined}
              oninput={(event) => noteBreakInDelayInput(event.currentTarget)}
              onchange={(event) => commitBreakInDelay(event.currentTarget)}
              onpointercancel={(event) => cancelBreakInDelay(event.currentTarget)}
              onkeydown={keyBreakInDelay}
            />
            {#if hasBreakInDelayFeedback}
            <output
              class="cw-keyer-readout"
              data-testid="cw-keyer-breakInDelay-value"
              data-command-phase={breakInDelayView.feedback.phase}
            >{breakInDelayView.displayed === null ? ''
                : delayTable === null ? breakInDelayView.displayed
                : breakInDelayMsText(breakInDelayView.displayed)}
              <span class:command-pending={breakInDelayBusy}>{breakInDelayPhaseLabel}</span>
            </output>
            {#if breakInDelayView.announcement !== null}
              <span
                class="sr-only" role="status" aria-live="polite" aria-atomic="true"
                data-control-feedback-status
              >{breakInDelayView.announcement}</span>
            {/if}
            {:else}
              <!-- MOR-2705 part 2: the unit suffix renders only WITH a value
                   — the same treatment #3746 (MOR-2667) gave the offsets and
                   widths. An unread value shows neither number nor unit in
                   the `.cw-keyer-readout` slot reserved by its 3ch rule. -->
              {@const rawDelayText = textOf(f)}
              <output
                class="cw-keyer-readout"
                data-testid="cw-keyer-breakInDelay-value"
              >{delayTable === null
                ? `${rawDelayText}${rawDelayText !== '' && unit !== '' ? ` ${unit}` : ''}`
                : (rawDelayText === '' ? '' : `${rawDelayText} ms`)}</output>
            {/if}
          {/if}
        </label>
      {/if}
    {/each}

    {#if cw.reversePaddle.availability.structural}
      <button
        type="button" class="cw-keyer-toggle" data-testid="cw-keyer-reverse-paddle"
        {...{ [CAPABILITY_ATTRIBUTE]: TRANSMIT_CAPABILITIES.txSettings.id }}
        aria-pressed={pressedOf(cw.reversePaddle)}
        title={disabledFieldReasonText(cw.reversePaddle)}
        disabled={!reversePaddleToggle.available}
        onclick={() => reversePaddleToggle.invoke()}
      >Reverse paddle</button>
    {/if}
    {/snippet}

    {#if standard}
      <div id="cw-extra-settings" class="cw-extra-settings" role="group"
        aria-label="CW additional settings" hidden={!extraOpen}>
        {@render cwSettings()}
        {#if view.txAux}
          <p class="cw-keyer-row" data-testid="cw-keyer-sidetone"
            data-observed={usable(view.txAux.monitorLevel)}>
            Sidetone level: <output class="cw-keyer-readout">{textOf(view.txAux.monitorLevel)}</output>
          </p>
        {/if}
      </div>
    {:else}
      {@render cwSettings()}
    {/if}

    {#if cw.apf.availability.structural}
      <!-- `apf` is an ORDINAL (0 = off, >0 = a filter type this contract does
           not enumerate). The two choices below are ABSOLUTE on/off over that
           ordinal and the ordinal itself is shown verbatim; "which type" would
           need an `apfOn`/`apfType` fact that slice 9A deliberately did not
           promote (MOR-1296 open question 2) — flagged, not guessed. -->
      <div class="cw-keyer-block" class:cw-standard-filter={standard}>
        <div
          class="cw-keyer-row" role={standard ? undefined : 'radiogroup'} aria-label="Audio peak filter"
          data-testid="cw-keyer-apf" data-observed={usable(cw.apf)}
        >
          {#if standard}
            <!-- MOR-2907 F7: the same honest form the break-in keys above
                 use (MOR-2690) — `aria-pressed` only when the choice is
                 KNOWN, never a fabricated "false" on an unread reading. -->
            <button
              type="button" class="cw-keyer-toggle" data-testid="cw-keyer-apf-on"
              aria-pressed={apfChoice.selected === undefined ? undefined : apfChoice.isSelected(true)}
              aria-describedby={mutexed('apf') ? 'cw-keyer-apf-reason' : undefined}
              title={mutexed('apf') ? MUTEX_LABEL.apf : disabledFieldReasonText(cw.apf)}
              disabled={!apfChoice.available}
              onclick={() => apfChoice.invoke(!apfChoice.isSelected(true))}
            >APF</button>
          {:else}
            {#each APF_CHOICES as [label, on] (label)}
              <button
                type="button" role="radio" class="cw-keyer-choice"
                data-testid={`cw-keyer-apf-${label}`}
                aria-checked={apfChoice.isSelected(on)}
                aria-describedby={mutexed('apf') ? 'cw-keyer-apf-reason' : undefined}
                title={mutexed('apf') ? MUTEX_LABEL.apf : disabledFieldReasonText(cw.apf)}
                disabled={!apfChoice.available}
                onclick={() => apfChoice.invoke(on)}
              >APF {label}</button>
            {/each}
          {/if}
          <output class="cw-keyer-readout" class:sr-only={standard} data-testid="cw-keyer-apf-value">{textOf(cw.apf)}</output>
        </div>
        {#if mutexed('apf')}
          <p class="cw-keyer-sentence" class:sr-only={standard}>
            <output id="cw-keyer-apf-reason" data-testid="cw-keyer-apf-mutex" data-reason="mutually-exclusive-control"
            >{MUTEX_LABEL.apf}</output>
          </p>
        {/if}
      </div>
    {/if}

    {#if cw.twinPeak.availability.structural}
      <div class="cw-keyer-block" class:cw-standard-filter={standard}>
        <div class="cw-keyer-row" data-testid="cw-keyer-twin-peak" data-observed={usable(cw.twinPeak)}>
          <button
            type="button" class="cw-keyer-toggle" data-testid="cw-keyer-twin-peak-toggle"
            aria-pressed={pressedOf(cw.twinPeak)}
            aria-describedby={mutexed('twinPeak') ? 'cw-keyer-twin-peak-reason' : undefined}
            title={mutexed('twinPeak') ? MUTEX_LABEL.twinPeak : disabledFieldReasonText(cw.twinPeak)}
            disabled={!twinPeakToggle.available}
            onclick={() => twinPeakToggle.invoke()}
          >TPF</button>
        </div>
        {#if mutexed('twinPeak')}
          <!-- Rule 4: RTTY is named, so a permanently-disabled control in a
               block the operator reads as "CW" is never unexplained. It is a
               SENTENCE, so it leaves the keys row for its own line. -->
          <p class="cw-keyer-sentence" class:sr-only={standard}>
            <output id="cw-keyer-twin-peak-reason" data-testid="cw-keyer-twin-peak-mutex" data-reason="mutually-exclusive-control"
            >{MUTEX_LABEL.twinPeak}</output>
          </p>
        {/if}
      </div>
    {/if}

    {#if autoTuneAvailable}
      <button
        type="button" class="cw-keyer-toggle" data-testid="cw-keyer-auto-tune"
        onclick={requestRxFrequencyCorrection}
      >{standard ? 'AUTO TUNE' : 'RX frequency correction'}</button>
    {/if}

    {#if view.txAux && !standard}
      <!-- Sidetone level IS `txAux.monitorLevel` (MOR-1296 §4): read there,
           never duplicated as a second fact and never given a second control —
           the one control lives in `TxAuxSurface`. Readout only. -->
      <p class="cw-keyer-row" data-testid="cw-keyer-sidetone" data-observed={usable(view.txAux.monitorLevel)}>
        Sidetone level: <output class="cw-keyer-readout">{textOf(view.txAux.monitorLevel)}</output>
      </p>
    {/if}

    {#if standard && (cw.reversePaddle.availability.structural
      || cw.breakInDelay.availability.structural || view.txAux !== undefined)}
      <button type="button" class="cw-keyer-toggle cw-extra-toggle"
        aria-label="CW additional settings" aria-expanded={extraOpen}
        aria-controls="cw-extra-settings"
        onclick={() => (extraOpen = !extraOpen)}
      >SETTINGS {extraOpen ? '▴' : '▾'}</button>
    {/if}
  </section>
{/if}

<style>
  /* Structure only — a design language owns colour and must never become the
     sole state channel (MOR-977, forced-colors). Nothing here animates. */
  .cw-keyer-surface, .cw-keyer-block { display: flex; flex-direction: column; gap: 0.25rem; }
  .cw-keyer-row { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0.5rem; margin: 0; }
  .cw-keyer-sentence { margin: 0; }
  .cw-keyer-level { display: flex; align-items: baseline; gap: 0.5rem; }
  .cw-keyer-name { min-width: 12ch; }
  /* MOR-2653: reserved width in EVERY state — an unread value renders EMPTY
     in its slot, never a placeholder, and the slot's box never changes size
     when a first reading arrives. 3ch covers the widest rendered value of
     every readout using the slot (break-in delay 255, sidetone monitor level
     0–255, APF ordinal). Digits are tabular. */
  .cw-keyer-readout {
    display: inline-block;
    min-width: 3ch;
    font-variant-numeric: tabular-nums;
  }
  .cw-keyer-choice[aria-checked='true'], .cw-keyer-choice[aria-pressed='true'],
  .cw-keyer-toggle[aria-pressed='true'] { font-weight: 700; }
  /* MOR-2690: the posture sentence's line keeps its box in EVERY state — an
     unread posture renders EMPTY, and the first reading must not move the
     layout. 1lh reserves exactly the one line the widest sentence needs. */
  .cw-keyer-posture-line:not(.sr-only) { min-height: 1lh; }
  .cw-keyer-surface.standard {
    display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 6px;
  }
  .standard .cw-mode-line {
    grid-column: 1 / -1; display: flex; justify-content: space-between; align-items: baseline;
  }
  .standard .cw-mode-line span { color: var(--v2-text-dim); }
  .standard .cw-mode-line output { color: var(--v2-text-bright); }
  /* MOR-2653: the RX-mode slot keeps its width unread → known — 5ch is the
      FLOOR; the reservation itself derives inline from the mounted profile's
      mode catalog (`rxModeMinWidth`, MOR-2706). An unread mode renders EMPTY,
      never a placeholder. */
  .cw-mode-line output {
    display: inline-block;
    min-width: 5ch;
    font-variant-numeric: tabular-nums;
  }
  .standard :global(.cw-keyer-level--presented) { grid-column: 1 / -1; }
  .standard [data-testid='cw-keyer-break-in'] { grid-column: span 2; }
  /* MOR-2797: the Standard break-in row's visible label — its own full grid
     line above the keys, upper-case like the neighbouring rows' labels
     (which uppercase in the hardware-illuminated renderer the same way). */
  .standard .cw-keyer-row-label {
    grid-column: 1 / -1;
    color: var(--v2-text-dim);
    text-transform: uppercase;
  }
  .standard [data-testid='cw-keyer-break-in'] .cw-keyer-row {
    display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px;
  }
  .standard [data-testid='cw-keyer-apf'],
  .standard [data-testid='cw-keyer-twin-peak'] { display: contents; }
  .standard .cw-standard-filter { display: contents; }
  .standard [data-testid='cw-keyer-auto-tune'], .standard .cw-extra-toggle { grid-column: span 2; }
  .standard .cw-extra-settings {
    grid-column: 1 / -1; display: flex; flex-direction: column; gap: 6px;
  }
  .standard .cw-extra-settings[hidden] { display: none; }
  .standard .cw-keyer-level, .standard [data-testid='cw-keyer-reverse-paddle'],
  .standard [data-testid='cw-keyer-sidetone'] { grid-column: 1 / -1; }
  .standard button { min-width: 0; }
  /* Second channel beside the unknown TEXT, never the only one. */
  [data-observed='false'] { font-style: italic; }
  .command-pending { font-style: italic; }
  .sr-only {
    position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
    overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0;
  }
  button:disabled, input:disabled { cursor: not-allowed; }
</style>
