<!--
  Semantic scope-controls surface (MOR-1311, vocabulary slice 11B — the scope
  toolbar, the LAST B-slice of the vocabulary program; MOR-2545 PR1 — one row
  plus a More panel for the radio-held controls).

  Presentation only. Renders `scopeControls` facts and the granted
  subscription span (`spanHz`), emitting control callbacks.

  MOR-2545 PR1 SHAPE (owner-approved design, ticket comments 2026-09-23),
  restyled in PR3 round 4 to the owner's style B "raised keys" ("variant B,
  owner, 2026-09-24 07:43 EDT") — HOSTED MOUNTS ONLY (round-2 finding 3):
  the capsule markup and the row stylesheet
  (`components/spectrum/scope-capsule.css`, scoped under
  `.spectrum-toolbar.hosted`) apply only when the host toolbar hands over a
  `rowTail` — the desktop-v2 Standard face and sdr-test. Every other
  native mount (the LCD skins, mobile, bare zone mounts) renders PR1's
  flat-key grammar — same keys, reserved widths and ⋯ More glyph as before
  the restyle (the only markup difference: a shared grouped More panel). HOSTED: the
  NATIVE presentation is ONE always-visible row of Standard-face raised
  keys — [CTR|FIX] (S-C/S-F stay in More; neither segment lights there and
  the full mode choice shows the mode), [SPAN ‹value›], [REF ‹value›],
  [HOLD], [MAIN|SUB] (only with the structural receiver fact), the host's
  `rowTail` (STEP · BANDS · spacer · the wide-only AVG/PEAK quick keys,
  moved inside this row in PR3 for the spec's left-to-right order), and
  the [MORE ▾] key. Every control in the row AND in the More panel is the
  ONE family (control-button.css); lit = the cyan edge-left bar, never
  colour-only.

  BINDING CARRY-FORWARDS (11A/11A′/11A″ verify reports):
  (1) Renders radio controls from `view.scopeControls` and the subscription
      span from `spanHz`, without reading raw state.
  (2) "receiver/source" is ONE field (`scopeControls.receiver`) — the
      MAIN/SUB keys below, never a second invented source control.
  (3) EDGE actions use `isEdgeApplicable` (FIX/S-F). SPAN displays the subscription
      grant in every mode. Without a grant, legacy mode applicability retains
      the unlit slot for CTR/S-C or unread mode. An unread mode keeps its
      actions inert.
  (5) The four popover-only leaves (duringTx/centerType/vbwNarrow/rbw) are
      rendered from facts exactly like the eight toolbar leaves.
      `fixedEdge` stays excluded (no fact-layer home, MOR-1354).

  Two-level availability (MOR-977/1256): `structural: false` renders
  nothing on the toolbar. More explains unavailable settings. An unread toggle omits `aria-pressed`; unselected
  radio choices expose `aria-checked="false"`.
-->
<script module lang="ts">
  import type { ScopeControlsField } from './radio-view-model';
  import { readingText } from '../primitives/reading-text';
  import {
    MODE_BUTTONS, formatSpanHz, SPEED_LABELS,
    isSpanApplicable, isEdgeApplicable, clampSpeed, stepRef, type MoreScreenSnippet, type ScopeRefOffset,
  } from '../components/spectrum/spectrum-toolbar-logic';

  /** On/off leaves, `[field, label, reservedWidth]`. */
  export const TOGGLES = [
    ['hold', 'HOLD', '52px'], ['dual', 'DUAL', '52px'],
    ['duringTx', 'During TX', '78px'], ['vbwNarrow', 'VBW narrow', '88px'],
  ] as const;
  export type ScopeToggleField = (typeof TOGGLES)[number][0];

  /** Choice-group leaves (excluding `mode`, which uses the imported
   *  `MODE_BUTTONS` table directly), `[field, ariaLabel, shortName, choices]`. */
  export const CHOICES = [
    ['edge', 'Scope edge', 'EDGE', [[1, '1'], [2, '2'], [3, '3'], [4, '4']]],
    ['centerType', 'Scope center type', 'CENTRE', [[0, 'Filter'], [1, 'Carrier'], [2, 'Abs']]],
    ['rbw', 'Scope RBW', 'RBW', [[0, 'W'], [1, 'M'], [2, 'N']]],
    ['receiver', 'Scope receiver', '', [[0, 'MAIN'], [1, 'SUB']]],
  ] as const;
  export type ScopeChoiceField = 'mode' | (typeof CHOICES)[number][0];

  const MORE_TOGGLES = ['vbwNarrow', 'duringTx', 'dual'] as const;
  const SHEET_TOGGLES = ['hold', ...MORE_TOGGLES] as const;
  const MORE_CHOICES = [
    ['mode', MODE_BUTTONS],
    ...CHOICES.filter(([field]) => field !== 'receiver').map(([field, , , options]) => [field, options] as const),
  ] as const;
  /** The row's two-key mode choice (CTR/FIX); S-C/S-F live in More only. */
  const QUICK_MODE = MODE_BUTTONS.slice(0, 2);

  /** MOR-2703 D3: reads WITHOUT a fallback — every call site proves a read
   *  value before invoking (the step actions run only through
   *  `bindActionInstrument` → `canInvoke`, which requires
   *  `reading.status === 'known'`), so the old `fallback` argument was
   *  unreachable on every one of them (`0` is defensive only). */
  export const numberOf = (f: ScopeControlsField<number>): number =>
    f.reading.status === 'known' ? f.reading.value : 0;
  /** The observed value, or `undefined` when unread — drives a flat key's
   *  `lit` (`undefined` → `null` → drawn unlit with its label, no value). */
  const valueOf = <T>(f: ScopeControlsField<T> | undefined): T | undefined =>
    f !== undefined && f.reading.status === 'known' ? f.reading.value : undefined;
</script>

<script lang="ts">
  import { controlTooltip } from '$lib/i18n/control-tooltip';
  import { onDestroy } from 'svelte';
  import { keepMoreOpenThroughHold, takeHeldMoreOpen } from '../lib/stores/scope-hold.svelte';
  import type { Snippet } from 'svelte';
  import { t } from '$lib/i18n';
  import { blockedReasonLabel } from '$lib/i18n/blocked-reasons';
  import { HardwareButton } from '$lib/Button';
  import BottomSheet from '../components-v2/controls/BottomSheet.svelte';
  import { disabledFieldReasonText } from './disabled-reason';
  import ScopeFlatKey from '../components/spectrum/ScopeFlatKey.svelte';
  import ScopeMorePanel, { moreCopy, moreSection, moreText } from '../components/spectrum/ScopeMorePanel.svelte';
  import {
    bindActionInstrument, bindChoiceInstrument, bindToggleInstrument,
  } from '../primitives/control-instruments/control-instrument-behavior';
  import ControlInstrumentRendererHost from '../primitives/control-instruments/ControlInstrumentRendererHost.svelte';
  import {
    createActionRendererSeat, createChoiceRendererSeat, createToggleRendererSeat,
    type ActionRendererSeat, type ChoiceRendererSeat, type FiniteControlAppearance,
    type FiniteRendererContext, type ToggleRendererSeat,
  } from '../primitives/control-instruments/control-instrument-renderer.svelte';
  import type { RadioViewModel } from './radio-view-model';

  /** MOR-6159: a row key explains itself with the hint its MORE row shows,
   *  followed by the reason while it is unavailable. */
  const scopeRowTooltip = (field: 'mode' | 'span' | 'ref' | 'hold' | 'receiver', reason?: string): string =>
    [moreText(`${field}.hint`), reason].filter(Boolean).join('\n');

  interface ExistingProps {
    view: RadioViewModel;
    onToggleChange?: (field: ScopeToggleField, next: boolean) => void;
    onChoiceChange?: (field: ScopeChoiceField, value: number) => void;
    spanHz?: number | null;
    onSpanChange?: (delta: -1 | 1) => void;
    onSpeedChange?: (speed: number) => void;
    onRefChange?: (ref: number) => void;
    /** MOR-4605: set while the toolbar's AUTO waterfall floor is on — the REF
     *  slot then shows and steps this local offset and never calls onRefChange. */
    refOffset?: ScopeRefOffset;
    /** MOR-7061: the payload's `receiveOnly` key, read at the wiring seam
     *  (this contract carries no capabilities field). Hides the radio-held
     *  More section — every row in it writes to the radio — while the
     *  browser-side screen groups stay. Defaults to false, so every mount
     *  that does not pass it renders exactly as before. */
    receiveOnly?: boolean;
    /**
     * MOR-2545 PR2 — the toolbar's screen-only control group (VIEW, AUTO,
     * AVG/PEAK, BRT, palette, band-plan layers, the STEP overflow copy),
     * rendered inside the More panel BELOW the radio-held group. The host
     * (SpectrumToolbar, via SemanticRadioSurfaces) hands it over through the
     * `scopeControls` snippet's second parameter; the markup and handlers
     * stay the host's — this surface only places the group. The snippet
     * receives a close callback for EiBi and the optional steppers for the
     * local waterfall offset when Auto floor is active.
     */
    moreScreen?: MoreScreenSnippet;
    /**
     * MOR-2545 PR3 — the host toolbar's row tail (STEP, BANDS, spacer,
     * AVG/PEAK quick keys), rendered between the receiver capsule and
     * [MORE ▾]; same channel as `moreScreen`. Renders bare (without the
     * scope row) when the fact group is absent, so the controls survive.
     */
    rowTail?: Snippet;
    /**
     * MOR-2987 — the phone layout opts the ⋯ menu into a full-width
     * BottomSheet (one labelled setting per row, HardwareButton keys)
     * instead of the anchored popover. Default false: desktop keeps the
     * popover exactly.
     */
    moreAsSheet?: boolean;
  }
  type RendererSelection =
    | { finiteAppearance?: undefined; rendererContext?: undefined }
    | { finiteAppearance: FiniteControlAppearance<number>; rendererContext: FiniteRendererContext | null };
  type Props = ExistingProps & RendererSelection;
  let {
    view, onToggleChange, onChoiceChange, spanHz = null, onSpanChange, onSpeedChange, onRefChange, refOffset,
    moreScreen, rowTail, moreAsSheet = false, finiteAppearance, rendererContext, receiveOnly = false,
  }: Props = $props();

  /** Absent group ⇒ this surface renders nothing (S0 optional-group doctrine). */
  let sc = $derived(view.scopeControls);
  /** PR3 round 2 (finding 3): the capsule family renders ONLY when the host
   *  toolbar handed over a rowTail — the hosted Standard-face/sdr-test row.
   *  Every other mount keeps PR1's flat-key grammar exactly. */
  let hosted = $derived(rowTail !== undefined);
  let modeKnown = $derived(
    sc?.mode.reading.status === 'known' ? sc.mode.reading.value : undefined,
  );
  // A grant keeps SPAN visible in every mode; without one, retain the
  // legacy toolbar slot rules.
  let spanApplicable = $derived(spanHz !== null || modeKnown === undefined || isSpanApplicable(modeKnown));
  let edgeApplicable = $derived(isEdgeApplicable(modeKnown));
  let spanField = $derived(sc?.span ? { ...sc.span,
    reading: spanHz === null ? { status: 'unknown' as const } : { status: 'known' as const, value: spanHz },
  } : undefined);
  let spanText = $derived(modeKnown !== undefined && spanHz !== null ? formatSpanHz(spanHz) : '');
  // MOR-4387 (owner build-4): in FIX/S-F the window is wire-owned and the
  // span keys are disabled by design (MOR-4392). A disabled control that
  // says nothing reads as "SPAN stopped working", so the blocked stepper
  // names the reason and offers the one-tap return to CTR through the
  // ordinary mode choice — no new command path.
  let spanFixedBlocked = $derived(modeKnown !== undefined && !isSpanApplicable(modeKnown));

  // MOR-5983: a socket drop unmounts this surface for a moment (no state); the MORE panel comes back open.
  let moreOpen = $state(takeHeldMoreOpen());
  let moreKeyEl = $state<HTMLElement | null>(null);
  let moreLabel = $derived(moreText(hosted ? 'button' : 'glyph.more'));
  let sheetTitle = $derived(t('core.mobile.chip.scope'));

  function moreReason(field: ScopeControlsField<unknown> | undefined): string | undefined {
    if (!field?.availability.message) return disabledFieldReasonText(field);
    return blockedReasonLabel(field.availability.message) ?? disabledFieldReasonText(field);
  }

  function toggleLabel(confirmed: boolean | undefined): string {
    return t(confirmed === undefined ? 'core.spectrum.toggleUnknown'
      : confirmed ? 'core.spectrum.toggleOn' : 'core.spectrum.toggleOff');
  }

  function toggleInstrument(field: ScopeToggleField) {
    return bindToggleInstrument(() => ({
      field: sc?.[field],
      invoke: (next) => onToggleChange?.(field, next),
    }));
  }
  function choiceInstrument(field: ScopeChoiceField, choices: readonly number[]) {
    return bindChoiceInstrument(() => ({
      field: sc?.[field], choices,
      invoke: (value) => onChoiceChange?.(field, value),
    }));
  }
  function spanInstrument(delta: -1 | 1) {
    return bindActionInstrument(() => {
      const field = spanField;
      // MOR-2565: unread mode ⇒ the keys stay inert even with a read span.
      // MOR-4392 (coordinator ruling 2026-11-10): span is a CENTER-mode
      // setting — in a fixed-edges mode (FIX/S-F) the window is wire-owned,
      // so the keys render DISABLED rather than stepping into a no-op.
      return {
        field,
        blocked: modeKnown === undefined || !isSpanApplicable(modeKnown),
        invoke: () => onSpanChange?.(delta),
      };
    });
  }
  function speedInstrument(delta: -1 | 1) {
    return bindActionInstrument(() => {
      const field = sc?.speed;
      return { field, invoke: () => onSpeedChange?.(clampSpeed(numberOf(field!), delta)) };
    });
  }
  /* MOR-3694: REF steps on the 5 dB grid against the DECLARED range
   *  (`sc.refRange`, from capabilities). No declared range ⇒ blocked —
   *  the keys render disabled and invoke is a no-op (fail closed, never
   *  a fallback range). */
  const LOCAL_OFFSET_AVAILABILITY = { structural: true, operational: true } as const;
  function refInstrument(delta: -5 | 5) {
    return bindActionInstrument(() => {
      // AUTO (MOR-4605): the local offset is live with or without a radio
      // REF readback, so availability replaces the field's reading gate.
      if (refOffset) {
        return { availability: LOCAL_OFFSET_AVAILABILITY, invoke: () => refOffset.step(delta) };
      }
      const field = sc?.refDb;
      const range = sc?.refRange ?? null;
      return {
        field,
        blocked: range === null,
        invoke: () => onRefChange?.(stepRef(numberOf(field!), delta === -5 ? -1 : 1, range!)),
      };
    });
  }

  /** The REF slot's text: the local AUTO offset when the toolbar supplies it
   *  (MOR-4605), else the radio's own reading. */
  let refText = $derived(refOffset
    ? `${refOffset.db > 0 ? '+' : ''}${refOffset.db}`
    : sc ? readingText(sc.refDb) : '');

  const toggleSeats = new Map<ScopeToggleField, ToggleRendererSeat>();
  const choiceSeats = new Map<ScopeChoiceField, ChoiceRendererSeat<number>>();
  const actionSeats = new Map<string, ActionRendererSeat>();
  function toggleSeat(field: ScopeToggleField, label: string): ToggleRendererSeat {
    let seat = toggleSeats.get(field);
    if (!seat) {
      seat = createToggleRendererSeat(() => ({
        context: rendererContext ?? null, field: sc?.[field], title: disabledFieldReasonText(sc?.[field]), label,
        invoke: (next) => onToggleChange?.(field, next),
      }));
      toggleSeats.set(field, seat);
    }
    return seat;
  }
  function choiceSeat(field: ScopeChoiceField, label: string, options: readonly (readonly [number, string])[]) {
    let seat = choiceSeats.get(field);
    if (!seat) {
      seat = createChoiceRendererSeat(() => ({
        context: rendererContext ?? null, field: sc?.[field], title: disabledFieldReasonText(sc?.[field]), label,
        options: options.map(([value, optionLabel]) => ({ value, label: optionLabel, disabledReason: disabledFieldReasonText(sc?.[field]) })),
        invoke: (value) => onChoiceChange?.(field, value),
      }));
      choiceSeats.set(field, seat);
    }
    return seat;
  }
  function actionSeat(field: 'span' | 'speed' | 'refDb', delta: -5 | -1 | 1 | 5, label: string) {
    const key = `${field}:${delta}`;
    let seat = actionSeats.get(key);
    if (!seat) {
      seat = createActionRendererSeat(() => field === 'refDb' && refOffset ? {
        context: rendererContext ?? null, availability: LOCAL_OFFSET_AVAILABILITY, label: delta < 0 ? '−' : '+',
        accessibleLabel: `${delta < 0 ? 'Decrease' : 'Increase'} ${label}`,
        invoke: () => refOffset.step(delta as -5 | 5),
      } : ({
        context: rendererContext ?? null, field: field === 'span' ? spanField : sc?.[field],
        title: field === 'span' && spanFixedBlocked ? t('core.scope.spanWorksInCtr') : disabledFieldReasonText(sc?.[field]), label: delta < 0 ? '−' : '+',
        accessibleLabel: `${delta < 0 ? 'Decrease' : 'Increase'} ${label}`,
        // MOR-2565: the span keys stay inert while the mode is unread.
        // MOR-3694: the REF keys stay inert without a declared range.
        blocked: field === 'span'
          ? modeKnown === undefined
          : field === 'refDb'
            ? (sc?.refRange ?? null) === null
            : undefined,
        invoke: () => {
          if (field === 'span') onSpanChange?.(delta as -1 | 1);
          else {
            const current = numberOf(sc![field]);
            if (field === 'speed') onSpeedChange?.(clampSpeed(current, delta as -1 | 1));
            else onRefChange?.(stepRef(current, (delta as -5 | 5) === -5 ? -1 : 1, sc!.refRange!));
          }
        },
      }));
      actionSeats.set(key, seat);
    }
    return seat;
  }
  onDestroy(() => {
    if (moreOpen) keepMoreOpenThroughHold();
    for (const seat of [...toggleSeats.values(), ...choiceSeats.values(), ...actionSeats.values()]) seat.destroy();
  });
</script>

{#snippet moreChoice(field: ScopeChoiceField, values: readonly number[], testid: string, overflow?: string)}
  {@const choice = choiceInstrument(field, values)}
  {@const current = valueOf(sc?.[field])}
  {@const blocked = field === 'edge' && !edgeApplicable}
  {@const fact = sc?.[field]}
  {@const reason = blocked && fact?.availability.structural && !fact.availability.message
    ? modeKnown === undefined ? moreReason(sc?.mode) : moreText('reason.fixedEdges')
    : moreReason(fact)}
  {@const title = reason ?? moreText(`${field}.hint`)}
  <div class="scope-more-row" class:scope-sheet-row={moreAsSheet} role="radiogroup" aria-label={moreText(field)} data-testid={testid} data-overflow={overflow}>
    {@render moreCopy(field, reason)}
    <div class="scope-sheet-options">
      {#each values as value (value)}
        {@const label = field === 'edge' ? moreText('value', { value })
          : moreText(`${moreAsSheet && field === 'mode' ? 'mode.sheet' : field}.option.${value}`)}
        {#if moreAsSheet}
          <HardwareButton active={current === value} {title} disabled={blocked || !choice.available}
            indicator="edge-left" color="cyan" role="radio"
            ariaChecked={current === undefined ? undefined : current === value}
            data={{ testid: `${testid}-${value}` }}
            onclick={() => { if (!blocked) choice.invoke(value); }}>
            <span class="scope-sheet-option-label">{label}</span>
          </HardwareButton>
        {:else}
          <ScopeFlatKey kind="choice" {label} testid={`${testid}-${value}`}
            lit={current === undefined ? null : current === value} {title}
            disabled={blocked || !choice.available} onclick={() => { if (!blocked) choice.invoke(value); }} />
        {/if}
      {/each}
    </div>
  </div>
{/snippet}

{#snippet moreStepper(field: string, testid: string, text: string,
  down: ReturnType<typeof spanInstrument>, up: ReturnType<typeof spanInstrument>, reason?: string, overflow?: string)}
  {@const title = reason ?? moreText(`${field}.hint`)}
  <div class="scope-more-row" class:scope-sheet-row={moreAsSheet} data-testid={testid} data-overflow={overflow} title={reason}>
    {@render moreCopy(field, reason)}
    <div class="scope-sheet-options">
      {#each [down, up] as action, index (index)}
        {@const label = moreText(index === 0 ? 'decrease' : 'increase', { control: moreText(field) })}
        {@const glyph = moreText(index === 0 ? 'glyph.previous' : 'glyph.next')}
        {#if index === 1}
          <output class="scope-step-value" data-testid={`${testid}-value`}>{field === 'speed' || !text ? text : moreText('value', { value: text })}</output>
        {/if}
        {#if moreAsSheet}
          <HardwareButton {title} disabled={!action.available} indicator="edge-left" color="cyan"
            ariaLabel={label} onclick={() => action.invoke()}>{glyph}</HardwareButton>
        {:else}
          <button type="button" class="scope-step-key" aria-label={label} {title}
            disabled={!action.available} onclick={() => action.invoke()}>{glyph}</button>
        {/if}
      {/each}
      {#if field === 'span' && spanFixedBlocked}
        <button type="button" class="scope-flat-key" data-testid="scope-overflow-span-ctr" title={controlTooltip('scopeSwitchToCtr')}
          aria-label={t('core.overlay.scopeSwitchToCtr')} onclick={() => onChoiceChange?.('mode', 0)}>{moreText('mode.option.0')}</button>
      {/if}
    </div>
  </div>
{/snippet}

{#if sc}
  <section class="scope-controls-surface" data-testid="scope-controls-surface" aria-label="Scope controls">
    {#if finiteAppearance}
      <!-- External finite appearance: the kit's renderers own the layout —
           the pre-MOR-2545 stacked groups, hosts only, never native keys. -->
      {#if sc.mode.availability.structural}
        <div class="scope-row" aria-label="Scope mode" data-testid="scope-mode">
          {#key rendererContext}{#key finiteAppearance.choice}<ControlInstrumentRendererHost
            seat={choiceSeat('mode', 'Scope mode', MODE_BUTTONS)} renderer={finiteAppearance.choice}
          />{/key}{/key}
        </div>
      {/if}

      {#each CHOICES as [field, label, , options] (field)}
        {#if (field !== 'edge' || edgeApplicable) && sc[field].availability.structural}
          <div class="scope-row" aria-label={label} data-testid={`scope-${field}`}>
            {#key rendererContext}{#key finiteAppearance.choice}<ControlInstrumentRendererHost
              seat={choiceSeat(field, label, options)} renderer={finiteAppearance.choice}
            />{/key}{/key}
          </div>
        {/if}
      {/each}

      {#if spanApplicable && sc.span.availability.structural}
        <div class="scope-stepper" data-testid="scope-span">
          <span class="scope-finite-name">SPAN</span>
          {#key rendererContext}{#key finiteAppearance.action}<ControlInstrumentRendererHost
            seat={actionSeat('span', -1, 'scope span')} renderer={finiteAppearance.action}
          />{/key}{/key}
          <output class="scope-finite-slot" data-testid="scope-span-value">
            {spanText}
          </output>
          {#key rendererContext}{#key finiteAppearance.action}<ControlInstrumentRendererHost
            seat={actionSeat('span', 1, 'scope span')} renderer={finiteAppearance.action}
          />{/key}{/key}
        </div>
      {/if}

      {#if sc.speed.availability.structural}
        <div class="scope-stepper" data-testid="scope-speed">
          <span class="scope-finite-name">SPEED</span>
          {#key rendererContext}{#key finiteAppearance.action}<ControlInstrumentRendererHost
            seat={actionSeat('speed', -1, 'scope speed')} renderer={finiteAppearance.action}
          />{/key}{/key}
          <output class="scope-finite-slot" data-testid="scope-speed-value">
            {readingText(sc.speed, (speed) => SPEED_LABELS[speed] ?? '')}
          </output>
          {#key rendererContext}{#key finiteAppearance.action}<ControlInstrumentRendererHost
            seat={actionSeat('speed', 1, 'scope speed')} renderer={finiteAppearance.action}
          />{/key}{/key}
        </div>
      {/if}

      {#if refOffset || sc.refDb.availability.structural}
        <div class="scope-stepper" data-testid="scope-ref">
          <span class="scope-finite-name">{refOffset ? moreText('waterfallOffset') : 'REF'}</span>
          {#key rendererContext}{#key finiteAppearance.action}<ControlInstrumentRendererHost
            seat={actionSeat('refDb', -5, 'scope reference')} renderer={finiteAppearance.action}
          />{/key}{/key}
          <output class="scope-finite-value" data-testid="scope-ref-value">{refText}</output>
          {#key rendererContext}{#key finiteAppearance.action}<ControlInstrumentRendererHost
            seat={actionSeat('refDb', 5, 'scope reference')} renderer={finiteAppearance.action}
          />{/key}{/key}
        </div>
      {/if}

      {#each TOGGLES as [field, label] (field)}
        {#if sc[field].availability.structural}
          {#key rendererContext}{#key finiteAppearance.toggle}<ControlInstrumentRendererHost
            seat={toggleSeat(field, label)} renderer={finiteAppearance.toggle}
          />{/key}{/key}
        {/if}
      {/each}
    {:else}
      <!-- Native appearance: ONE always-visible capsule row + the [MORE ▾]
           panel. The host toolbar's rowTail (STEP · BANDS · spacer ·
           AVG/PEAK) rides between the receiver capsule and MORE. -->
      <div class="scope-controls-row" data-testid="scope-controls-row">
        {#if sc.mode.availability.structural}
          {@const modeQuick = choiceInstrument('mode', QUICK_MODE.map(([v]) => v))}
          <span class={hosted ? 'scope-capsule' : 'scope-key-group'} role="radiogroup" aria-label="Scope mode" data-overflow="mode" data-testid="scope-mode-row">
            {#each QUICK_MODE as [v, label] (v)}
              <ScopeFlatKey kind="choice" {label} testid="scope-mode-row-{v}"
                width={hosted ? undefined : '42px'}
                lit={modeKnown === undefined ? null : modeKnown === v}
                title={scopeRowTooltip('mode', disabledFieldReasonText(sc.mode))} disabled={!modeQuick.available} onclick={() => modeQuick.invoke(v)} />
            {/each}
          </span>
        {/if}

        {#if spanApplicable && sc.span.availability.structural}
          {@const spanDown = spanInstrument(-1)}
          {@const spanUp = spanInstrument(1)}
          <span class="scope-stepper" class:scope-capsule={hosted} data-overflow="span" data-testid="scope-span"
            title={scopeRowTooltip('span', spanFixedBlocked ? t('core.scope.spanWorksInCtr') : undefined)}>
            <span class="scope-name">SPAN</span>
            <button type="button" class="scope-step-key" aria-label="Decrease scope span"
              title={scopeRowTooltip('span', spanFixedBlocked ? t('core.scope.spanWorksInCtr') : disabledFieldReasonText(sc.span))} disabled={!spanDown.available} onclick={() => spanDown.invoke()}>&#8249;</button>
            <output class="scope-step-value" data-testid="scope-span-value">{spanText}</output>
            <button type="button" class="scope-step-key" aria-label="Increase scope span"
              title={scopeRowTooltip('span', spanFixedBlocked ? t('core.scope.spanWorksInCtr') : disabledFieldReasonText(sc.span))} disabled={!spanUp.available} onclick={() => spanUp.invoke()}>&#8250;</button>
          </span>
          {#if spanFixedBlocked}
            <button type="button" class="scope-step-key" data-testid="scope-span-ctr"
              title={controlTooltip('scopeSwitchToCtr')}
              aria-label={t('core.overlay.scopeSwitchToCtr')}
              onclick={() => onChoiceChange?.('mode', 0)}>CTR</button>
          {/if}
        {/if}

        {#if refOffset || sc.refDb.availability.structural}
          {@const refDown = refInstrument(-5)}
          {@const refUp = refInstrument(5)}
          <span class="scope-stepper" class:scope-capsule={hosted} class:scope-offset={!!refOffset} data-overflow="ref" data-testid="scope-ref">
            <span class="scope-name" title={moreText(refOffset ? 'waterfallOffset' : 'ref.hint')}>
              {refOffset ? moreText('waterfallOffset.short') : 'REF'}
            </span>
            <button type="button" class="scope-step-key" aria-label={refOffset ? moreText('decrease', { control: moreText('waterfallOffset') }) : 'Decrease scope reference'}
              title={refOffset ? moreText('waterfallOffset.hint') : scopeRowTooltip('ref', disabledFieldReasonText(sc.refDb))} disabled={!refDown.available} onclick={() => refDown.invoke()}>&#8249;</button>
            <output class="scope-step-value" data-testid="scope-ref-value">{refText}</output>
            <button type="button" class="scope-step-key" aria-label={refOffset ? moreText('increase', { control: moreText('waterfallOffset') }) : 'Increase scope reference'}
              title={refOffset ? moreText('waterfallOffset.hint') : scopeRowTooltip('ref', disabledFieldReasonText(sc.refDb))} disabled={!refUp.available} onclick={() => refUp.invoke()}>&#8250;</button>
          </span>
        {/if}

        {#if sc.hold.availability.structural}
          {@const hold = toggleInstrument('hold')}
          <span class="scope-key-group" data-overflow="hold">
            <ScopeFlatKey label="HOLD" testid="scope-hold" width={hosted ? undefined : '52px'}
              lit={hold.confirmed ?? null} title={scopeRowTooltip('hold', disabledFieldReasonText(sc.hold))} disabled={!hold.available} onclick={() => hold.invoke()} />
          </span>
        {/if}

        {#if sc.receiver.availability.structural}
          {@const receiverChoice = choiceInstrument('receiver', [0, 1])}
          {@const receiverValue = valueOf(sc.receiver)}
          <span class={hosted ? 'scope-capsule' : 'scope-key-group'} role="radiogroup" aria-label="Scope receiver" data-overflow="receiver" data-testid="scope-receiver">
            {#each [[0, 'MAIN'], [1, 'SUB']] as const as [v, label] (v)}
              <ScopeFlatKey kind="choice" {label} testid="scope-receiver-{v}"
                width={hosted ? undefined : '48px'}
                lit={receiverValue === undefined ? null : receiverValue === v}
                title={scopeRowTooltip('receiver', disabledFieldReasonText(sc.receiver))} disabled={!receiverChoice.available} onclick={() => receiverChoice.invoke(v)} />
            {/each}
          </span>
        {/if}

        {@render rowTail?.()}

        <span class="scope-more-anchor">
          <ScopeFlatKey kind="action" label={moreLabel} ariaLabel={moreText('title')}
            title={moreText('title')} ariaExpanded={moreOpen} lit={moreOpen ? true : null}
            testid="scope-more" width={hosted ? undefined : '30px'}
            bind:element={moreKeyEl} onclick={() => { moreOpen = !moreOpen; }} />
          {#snippet menu()}
            {#if !receiveOnly}{@render moreSection('radio', radioHeld)}{/if}
            {#if moreScreen}
              <div data-testid="scope-more-screen">
                {@render moreScreen(() => { moreOpen = false; }, refOffset && !moreAsSheet ? waterfallOffset : undefined)}
              </div>
            {:else if refOffset && !moreAsSheet}
              {@render moreSection('waterfall', waterfallOffset)}
            {/if}
          {/snippet}
          {#snippet waterfallOffset()}
            <div class="scope-more-overflow">
              {@render moreStepper('waterfallOffset', 'scope-overflow-ref', refText, refInstrument(-5), refInstrument(5), undefined, 'ref')}
            </div>
          {/snippet}
          {#if moreOpen && moreAsSheet}
            <BottomSheet bind:open={moreOpen} title={sheetTitle} onclose={() => moreKeyEl?.focus()}>
              <div class="scope-sheet" data-testid="scope-more-sheet">{@render menu()}</div>
            </BottomSheet>
          {:else if moreOpen}
            <ScopeMorePanel onClose={() => { moreOpen = false; }} anchor={moreKeyEl}>
              {@render menu()}
            </ScopeMorePanel>
          {/if}
          {#snippet radioHeld()}
            {@const hasSubReceiver = view.vfos.some((vfo) => vfo.receiver === 'SUB')}
            {@const subUnavailable = view.disabledReasons.some(
              (reason) => reason.field === 'receiver.SUB' && reason.code === 'capability-unavailable')}
            <div data-testid="scope-more-radio-held">
              {#if !moreAsSheet}
                {@const hold = toggleInstrument('hold')}
                {@const holdValue = hold.confirmed}
                {@const holdReason = moreReason(sc.hold)}
                <div class="scope-more-overflow" data-testid="scope-more-overflow">
                  {@render moreChoice('receiver', [0, 1], 'scope-overflow-receiver', 'receiver')}
                  <div class="scope-more-row" data-overflow="hold" data-testid="scope-overflow-hold">
                    {@render moreCopy('hold', holdReason)}
                    <ScopeFlatKey label={toggleLabel(holdValue)} title={holdReason ?? moreText('hold.hint')}
                      ariaLabel={moreText('hold')} testid="scope-overflow-hold-key" lit={holdValue ?? null}
                      disabled={!hold.available} onclick={() => hold.invoke()} />
                  </div>
                  {#if !refOffset}
                    {@render moreStepper('ref', 'scope-overflow-ref', refText, refInstrument(-5), refInstrument(5),
                      sc.refRange == null ? moreReason(sc.refDb) ?? moreText('reason.refRange') : moreReason(sc.refDb), 'ref')}
                  {/if}
                  {@render moreStepper('span', 'scope-overflow-span', spanText, spanInstrument(-1), spanInstrument(1),
                    spanFixedBlocked ? moreText('reason.spanModes') : moreReason(modeKnown === undefined ? sc?.mode : spanField), 'span')}
                </div>
              {/if}
              {#each MORE_CHOICES as [field, options] (field)}
                {@render moreChoice(field, options.map(([value]) => value), `scope-${field}`)}
              {/each}
              {@render moreStepper('speed', 'scope-speed', readingText(sc.speed, (speed) =>
                speed in SPEED_LABELS ? moreText(`speed.option.${speed}`) : ''),
                speedInstrument(-1), speedInstrument(1), moreReason(sc.speed))}
              {#each (moreAsSheet ? SHEET_TOGGLES : MORE_TOGGLES) as field (field)}
                {@const toggle = toggleInstrument(field)}
                {@const supported = sc[field].availability.structural}
                {@const displayValue = toggle.confirmed}
                {@const reason = field === 'dual' && !supported && (!hasSubReceiver || subUnavailable)
                  ? moreText(hasSubReceiver ? 'reason.subUnavailable' : 'reason.singleReceiver')
                  : moreReason(sc[field])}
                {@const title = reason ?? moreText(`${field}.hint`)}
                <div class="scope-more-row" class:scope-sheet-row={moreAsSheet} data-testid={`scope-${field}-row`}>
                  {@render moreCopy(field, reason, moreAsSheet && displayValue === undefined ? toggleLabel(undefined) : undefined)}
                  {#if moreAsSheet}
                    <div class="scope-sheet-options" role="radiogroup" aria-label={moreText(field)}>
                      {#each [false, true] as next (next)}
                        {@const side = next ? 'on' : 'off'}
                        <HardwareButton active={displayValue === next} {title} disabled={!toggle.available}
                          indicator="edge-left" color="cyan" role="radio"
                          ariaChecked={displayValue === undefined ? undefined : displayValue === next}
                          data={{ testid: `scope-${field}-${side}` }}
                          onclick={() => { if (toggle.confirmed !== next) toggle.invoke(); }}
                        >{t(next ? 'core.spectrum.toggleOn' : 'core.spectrum.toggleOff')}</HardwareButton>
                      {/each}
                    </div>
                  {:else}
                    <ScopeFlatKey label={toggleLabel(displayValue)}
                      ariaLabel={moreText(field)} testid={`scope-${field}`} lit={displayValue ?? null}
                      {title} disabled={!toggle.available} onclick={() => toggle.invoke()} />
                  {/if}
                </div>
              {/each}
            </div>
          {/snippet}
        </span>
      </div>
    {/if}
  </section>
{:else if rowTail}
  <!-- No scope fact group: the host toolbar's tail still renders bare, so
       STEP, BANDS and the quick keys never vanish with the radio-held row
       (the PR2 hosted-vs-rendered gap, partly closed by PR3's move). -->
  <section class="scope-controls-surface" data-testid="scope-controls-surface">
    <div class="scope-controls-row" data-testid="scope-controls-row">{@render rowTail()}</div>
  </section>
{/if}

<style>
  /* Structure only — colour lives in the design language / theme tokens
     (MOR-977, forced-colors). These are the PR1/PR2 rules every mount
     shares; the HOSTED raised-key family is layered on top from
     control-button.css plus the geometry sheet
     `components/spectrum/scope-capsule.css` (0,3,0+ beats these 0,2,0). */
  /* Query container for the row's overflow below; contain-intrinsic-inline-size
     keeps shrink-to-fit hosts from collapsing to 0. 530 = the PR1 flat-key
     full row; the hosted row overrides it from the row sheet. */
  .scope-controls-surface { display: block; min-width: 0; container-type: inline-size; container-name: scope-controls; contain-intrinsic-inline-size: 530px; }

  /* The ONE always-visible row: never wraps, never reflows a key's box. */
  .scope-controls-row {
    display: flex;
    flex-wrap: nowrap;
    align-items: center;
    gap: 2px;
    min-width: 0;
  }

  /* Narrow-width overflow (MOR-2545, coordinator decision): below each band
     the row's DIRECT child (`>` — the More panel sits inside the row's More
     anchor) with that hook hides and its More copy shows. Hide-first:
     MAIN/SUB, HOLD, REF, SPAN; on these UNHOSTED bands CTR/FIX and the More
     key always stay. Bands measured in Chromium at the widest case (dual
     receiver, CTR). The REF band is 372: the no-HOLD row fits at 371.3 px,
     and a 390 px phone's content width is exactly 374 — 372 keeps REF on
     the row there. Hosted rows use the capsule sheet's own bands instead —
     its last band retires CTR|FIX too (More's MODE row carries it). */
  .scope-more-overflow { display: contents; }
  .scope-more-overflow > [data-overflow] { display: none; }
  @container scope-controls (max-width: 529px) { .scope-controls-row > [data-overflow='receiver'] { display: none; } .scope-more-overflow > [data-overflow='receiver'] { display: flex; } }
  @container scope-controls (max-width: 429px) { .scope-controls-row > [data-overflow='hold'] { display: none; } .scope-more-overflow > [data-overflow='hold'] { display: flex; } }
  @container scope-controls (max-width: 372px) { .scope-controls-row > [data-overflow='ref'] { display: none; } .scope-more-overflow > [data-overflow='ref'] { display: flex; } }
  @container scope-controls (max-width: 299px) { .scope-controls-row > [data-overflow='span'] { display: none; } .scope-more-overflow > [data-overflow='span'] { display: flex; } }

  .scope-key-group { display: inline-flex; flex: none; align-items: center; }

  /* Finite (external renderer) hosts keep PR1's flat label look; the native
     row's labels are the capsule css (hosted) or the rules below (unhosted). */
  .scope-finite-name {
    flex: none;
    padding: 0 3px;
    font-size: 10px;
    font-weight: 600;
    letter-spacing: 0.05em;
    white-space: nowrap;
    color: var(--dl-vfo-unlit-text, var(--v2-text-muted, #5a6875));
  }

  .scope-stepper {
    display: inline-flex;
    flex: none;
    align-items: center;
    gap: 1px;
    white-space: nowrap;
  }

  /* MOR-2653: the finite SPAN/SPEED label slots keep their width unread →
     known — 5ch covers the widest label ('±500k'); an unread value renders
     EMPTY, never a placeholder dash, and a known value with no label in
     the table renders EMPTY too, never a dash. Digits are tabular. */
  .scope-finite-slot {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex: none;
    min-width: 5ch;
    font-variant-numeric: tabular-nums;
  }

  .scope-name {
    flex: none;
    padding: 0 3px;
    font-size: 10px;
    font-weight: 600;
    letter-spacing: 0.05em;
    white-space: nowrap;
    color: var(--dl-vfo-unlit-text, var(--v2-text-muted, #5a6875));
  }

  /* MOR-2653: the finite-appearance REF slot keeps its width unread → known.
     4ch covers the widest rendered value ('-30'); an unread value renders
     EMPTY, never a placeholder. Digits are tabular. */
  .scope-finite-value {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex: none;
    min-width: 4ch;
    font-variant-numeric: tabular-nums;
  }

  .scope-step-key {
    appearance: none;
    background: transparent;
    border: none;
    padding: 0;
    margin: 0;
    flex: none;
    width: 18px;
    height: 22px;
    font-family: inherit;
    font-size: 13px;
    font-variant-numeric: tabular-nums;
    color: var(--dl-vfo-unlit-text, var(--v2-text-muted, #5a6875));
    cursor: pointer;
  }

  .scope-step-key:disabled { cursor: not-allowed; }

  /* Reserved width in EVERY state: an unread value is EMPTY, never a
     placeholder, and the stepper's box does not change size. */
  .scope-step-value {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex: none;
    min-width: 7ch;
    height: 22px;
    font-size: 12px;
    font-variant-numeric: tabular-nums;
    color: var(--vfo-lamp-color, var(--dl-vfo-red-text, var(--dl-vfo-red, #e2362c)));
  }

  /* The local offset reads −30…+30. Keep the wider radio readback slot
     for REF while fitting the longer offset label in the same row bands. */
  .scope-stepper.scope-offset .scope-step-value { min-width: 3ch; }

  /* The More key's anchor: the More panel positions itself against this. */
  .scope-more-anchor {
    position: relative;
    display: inline-flex;
    flex: none;
  }

  .scope-more-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 4px 10px;
    padding: 5px 0;
  }

  :global(.m-sheet:has(.scope-sheet)) { display: flex; flex-direction: column; }
  :global(.m-sheet:has(.scope-sheet) > :not(.m-sheet-content)) { flex: none; }
  :global(.m-sheet-content:has(> .scope-sheet)) { overflow-y: auto; touch-action: pan-y; }
  .scope-sheet { display: flex; flex-direction: column; gap: 4px; padding: 8px 12px 12px; }
  .scope-sheet-row {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    min-height: 52px;
  }
  .scope-sheet-options {
    display: flex;
    justify-content: flex-end;
    align-items: center;
    gap: 4px;
    flex-wrap: wrap;
    min-width: 0;
  }
  .scope-sheet-row > .scope-sheet-options {
    flex-wrap: nowrap;
  }
  .scope-sheet-row > .scope-sheet-options > :global(.v2-control-button) {
    flex: 1 1 0;
    min-width: 0;
    min-height: 44px;
    padding-inline: 4px;
    font-family: var(--font-sans);
    font-size: 16px;
    font-weight: 500;
    letter-spacing: normal;
    text-transform: none;
  }
  .scope-sheet-row > .scope-sheet-options > :global(.v2-control-button:not([data-active='true'])) {
    color: var(--v2-text-white);
    transition-property: background-color, border-color, box-shadow;
  }
  .scope-sheet-row > .scope-sheet-options > :global(.v2-control-button:not([data-active='true']):is(:disabled, [aria-disabled='true'])) {
    opacity: 0.85;
  }
  .scope-sheet-option-label {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .scope-more-row :global(.scope-flat-key) {
    width: auto;
    height: auto;
    min-height: 24px;
    max-width: 100%;
    padding: 2px 6px;
    white-space: normal;
    text-transform: none;
  }
  :global(.scope-sheet) .scope-step-value {
    min-height: 44px;
    font-size: 16px;
  }

  /* External finite appearance (pre-MOR-2545 stacked groups). */
  .scope-row { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0.5rem; margin: 0; }
</style>
