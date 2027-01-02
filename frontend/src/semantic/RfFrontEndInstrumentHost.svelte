<!--
  RF front-end finite handles (MOR-2425 RF-B). Relocated here from
  `RfFrontEndSurface.svelte` when preamp/attenuator/DIGI-SEL/IP+ became
  finite-seat-owned, so this host now owns BOTH the continuous RF/SQL
  machinery below AND these four (DSP-shaped: one evolving host file, see
  `DspInstrumentHost.svelte`).

  CARRY-FORWARDS preserved from `RfFrontEndSurface.svelte`'s prior header
  (MOR-1292/MOR-1293 review rulings):

  (2)+(3) THE PREAMP MUTEX. PRE is genuinely disabled while DIGI-SEL is
      unobserved, by design (MOR-479 hardware mutex, IC-7610). Rendered as a
      disabled control WITH AN EXPLANATION, read from `presentation.view`'s
      `disabledReasons` matched on the DOTTED path `'rfFrontEnd.preamp'` —
      never a bespoke `preDisabled` boolean, and never `?? false`. The mutex
      disables the control on TOP of its own field usability.
  (4) The explanation is keyed off `DisabledReasonCode`, not off "DIGI-SEL" —
      `'mutually-exclusive-control'` names the SHAPE of the conflict, never
      this radio's specific peer control.

  PENDING AFFORDANCE (MOR-1441 leg 2). `pendingPreamp` is a plain, command-
  bus-blind display prop. It never touches the choice seat's own invoke
  path; a click while pending still dispatches the CLICKED (explicit) value.
-->
<script lang="ts">
  import { controlTooltip } from '$lib/i18n/control-tooltip';
  import { onDestroy, onMount, untrack, type Snippet } from 'svelte';
  import { t } from '$lib/i18n';
  import { toRadioViewModel } from '$lib/runtime/adapters/radio-view-model-adapter';
  import DualParamRenderer from '../components-v2/controls/value-control/DualParamRenderer.svelte';
  import { ValueControl } from '../components-v2/controls/value-control';
  import AttenuatorControl from '../components-v2/controls/AttenuatorControl.svelte';
  import { getShortcutHint } from '../components-v2/layout/shortcut-hints';
  import { formatPreLabel } from '../components-v2/panels/rf-frontend-utils';
  import type {
    DualParamIssuedStatusPresentation,
    DualParamIssuedStatusSnapshot,
    DualParamLane,
  } from '../components-v2/controls/value-control/dual-param-issued-status';
  import type {
    HBarIssuedStatusPresentation,
    HBarIssuedStatusSnapshot,
  } from '../components-v2/controls/value-control/skin';
  import { bindChoiceInstrument, bindToggleInstrument, usable } from '../primitives/control-instruments/control-instrument-behavior';
  import ControlInstrumentRendererHost from '../primitives/control-instruments/ControlInstrumentRendererHost.svelte';
  import {
    createChoiceRendererSeat, createToggleRendererSeat,
    type FiniteControlAppearance, type FiniteRendererContext,
  } from '../primitives/control-instruments/control-instrument-renderer.svelte';
  import {
    createContinuousPair,
    createRenderedNativeRangeContinuousPairPolicy,
    type ContinuousPairInput,
    type ContinuousPairView,
  } from '../primitives/scalar/continuous-pair.svelte';
  import {
    createContinuousScalar,
    createRenderedNativeRangeContinuousScalarPolicy,
    type CommandScalarFeedback,
    type ContinuousScalarInput,
    type ContinuousScalarView,
  } from '../primitives/scalar/continuous-scalar.svelte';
  import { disabledFieldReasonText } from './disabled-reason';
  import InstrumentPlacement from './InstrumentPlacement.svelte';
  import { formatKnownLevel } from './format-level';
  import { readingText, valueText } from '../primitives/reading-text';
  import type { RadioViewModel, RfFrontEndField, DisabledReason, DisabledReasonCode } from './radio-view-model';
  import {
    DISABLED_REASON_LABEL,
    RF_FRONT_END_LEVELS,
    RF_FRONT_END_RAW_CONTROL_KEY,
    RF_FRONT_END_TOGGLES,
    type RfFrontEndAuthorityPublication,
    type RfFrontEndFiniteChoiceValue,
    type RfFrontEndInstrumentPresentation,
    type RfFrontEndLevelField,
    type RfFrontEndLevelHandles,
    type RfFrontEndToggleField,
    type RfSqlControlModel,
    type SubscribeRfFrontEndAuthority,
  } from './rf-front-end-instruments';

  interface ExistingProps {
    presentation: RfFrontEndInstrumentPresentation;
    subscribeControlAuthority: SubscribeRfFrontEndAuthority;
    onLevelChange?: (field: RfFrontEndLevelField, value: number) => void;
    pendingPreamp?: number | null;
    pendingAtt?: number | null;
    onPreChange?: (level: number) => void;
    onAttChange?: (db: number) => void;
    onDigiSelToggle?: (on: boolean) => void;
    onIpPlusToggle?: (on: boolean) => void;
    children: Snippet<[RfFrontEndLevelHandles]>;
  }
  type FiniteRendererSelection = { finiteAppearance?: undefined; rendererContext?: undefined } | {
    finiteAppearance: FiniteControlAppearance<RfFrontEndFiniteChoiceValue>;
    rendererContext: FiniteRendererContext | null;
  };
  type Props = ExistingProps & FiniteRendererSelection;

  type Receiver = 'MAIN' | 'SUB';
  interface RfAuthority {
    readonly epoch: number;
    readonly generation: number;
    readonly topologyId: string;
    readonly receiver: Receiver;
    readonly form: RfSqlControlModel;
  }

  let {
    presentation, subscribeControlAuthority, onLevelChange,
    pendingPreamp = null, pendingAtt = null,
    onPreChange, onAttChange, onDigiSelToggle, onIpPlusToggle,
    finiteAppearance, rendererContext, children,
  }: Props = $props();
  let published = $state.raw<RfFrontEndAuthorityPublication | null>(null);
  let lastAuthority: RfAuthority | null | undefined;
  let stop: (() => void) | null = null;
  let rf = $derived(presentation.view?.rfFrontEnd);
  /** Carry-forwards 2/3: matched on the DOTTED field path, never re-derived
   *  from a raw DIGI-SEL read — the fact layer already decided this. */
  let preMutex = $derived(
    presentation.view?.disabledReasons.find((reason) => reason.field === 'rfFrontEnd.preamp') ?? null,
  );
  // Every description id is derived inside its handle snippet from the
  // `InstrumentPlacement` id, so a handle drawn twice repeats no id.

  const safeGeneration = (value: unknown): value is number =>
    typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
  function formOf(view: RadioViewModel, requested: RfSqlControlModel): RfSqlControlModel {
    return requested === 'combined'
      && view.rfFrontEnd?.rfGain.availability.structural === true
      && view.rfFrontEnd.squelch.availability.structural
      ? 'combined' : 'separate';
  }
  function authority(
    source: RfFrontEndAuthorityPublication,
    requested = source.caps?.rfSqlControlModel ?? 'separate',
  ): RfAuthority | null {
    const stateGeneration = source.state?.providerGeneration;
    const capsGeneration = source.caps?.providerGeneration;
    if (source.session.state !== 'connected'
      || !safeGeneration(source.session.epoch)
      || !safeGeneration(stateGeneration)
      || !safeGeneration(capsGeneration)
      || stateGeneration !== capsGeneration) return null;
    const view = source.view === undefined
      ? toRadioViewModel(source.state, source.caps) : source.view;
    if (view === null || view.activeReceiver.status !== 'known') return null;
    return {
      epoch: source.session.epoch,
      generation: stateGeneration,
      topologyId: view.topologyId,
      receiver: view.activeReceiver.receiver,
      form: formOf(view, requested),
    };
  }
  function same(left: RfAuthority | null, right: RfAuthority | null): boolean {
    if (left === null || right === null) return left === right;
    return left.epoch === right.epoch
      && left.generation === right.generation
      && left.topologyId === right.topologyId
      && left.receiver === right.receiver
      && left.form === right.form;
  }
  const authorityKey = (value: RfAuthority | null, field?: RfFrontEndLevelField): string =>
    value === null ? `rf-front-end:inactive:${field ?? 'pair'}` : JSON.stringify([
      'rf-front-end', field ?? 'pair', value.epoch, value.generation,
      value.topologyId, value.receiver, value.form,
    ]);

  let currentForm = $derived(presentation.view === null
    ? 'separate' : formOf(presentation.view, presentation.controlModel));
  const laneFor = (field: RfFrontEndLevelField): DualParamLane =>
    field === 'rfGain' ? 'rf' : 'sql';
  const PAIR_LANES: readonly DualParamLane[] = ['rf', 'sql'];
  const row = (field: RfFrontEndLevelField) =>
    RF_FRONT_END_LEVELS.find(([candidate]) => candidate === field)!;
  /** MOR-1676 part R: the slider domain comes from the published raw range
   *  (`caps.controls.rf_gain` / `caps.controls.squelch`), read the same way
   *  other controls read their ranges (`SemanticRadioSurfaces.svelte`'s
   *  `nbLevelRange` precedent: `runtime.caps?.controls?.<key> ?? null`).
   *  With the entry published the slider moves on the radio's raw integer
   *  lattice (step 1); without it the slider keeps the legacy normalized
   *  domain. The reading text stays a percentage either way. */
  const safeRawBound = (value: unknown): number | null =>
    typeof value === 'number' && Number.isSafeInteger(value) ? value : null;
  function rawRangeOf(key: string): { rawMin: number; rawMax: number } | null {
    const entry = (presentation.caps?.controls as
      Record<string, { raw_min?: unknown; raw_max?: unknown }> | undefined)?.[key];
    const rawMin = safeRawBound(entry?.raw_min);
    const rawMax = safeRawBound(entry?.raw_max);
    return rawMin !== null && rawMax !== null && rawMax > rawMin
      ? { rawMin, rawMax } : null;
  }
  function levelDomain(field: RfFrontEndLevelField): {
    min: number; max: number; step: number; defaultValue: null; fineStepDivisor: number;
  } {
    const raw = rawRangeOf(RF_FRONT_END_RAW_CONTROL_KEY[field]);
    if (raw !== null) {
      return { min: raw.rawMin, max: raw.rawMax, step: 1, defaultValue: null, fineStepDivisor: 1 };
    }
    return {
      min: RF_FRONT_END_LEVELS[0][2], max: RF_FRONT_END_LEVELS[0][3],
      step: RF_FRONT_END_LEVELS[0][4], defaultValue: null, fineStepDivisor: 10,
    };
  }
  const normalizedToRaw = (field: RfFrontEndLevelField, normalized: number): number | null => {
    const raw = rawRangeOf(RF_FRONT_END_RAW_CONTROL_KEY[field]);
    if (raw === null || !Number.isFinite(normalized)) return null;
    return Math.round(normalized * raw.rawMax);
  };
  const rawToPercent = (field: RfFrontEndLevelField, raw: number): string => {
    const range = rawRangeOf(RF_FRONT_END_RAW_CONTROL_KEY[field]);
    if (range === null) return formatKnownLevel(raw, 0, 1);
    const span = range.rawMax - range.rawMin;
    return span <= 0 ? '0%' : `${Math.round(((raw - range.rawMin) / span) * 100)}%`;
  };
  const readingOf = (field: RfFrontEndLevelField): { status: 'known'; value: number } | { status: 'unknown' } => {
    const reading = rf?.[field].reading;
    if (reading?.status !== 'known' || typeof reading.value !== 'number'
      || !Number.isFinite(reading.value)) return { status: 'unknown' };
    const raw = normalizedToRaw(field, reading.value);
    return raw === null ? reading : { status: 'known', value: raw };
  };
  /** MOR-1676 part R: command-feedback lanes carry normalized 0..1
   *  `confirmed`/`target`/`requestedTarget` (the `set_rf_gain` /
   *  `set_squelch` descriptors' own unit — the snapshot contract is
   *  unchanged). On the raw lattice they project to raw ints with the same
   *  `Math.round(normalized * raw_max)` rule as the reading; without a
   *  published range the lane passes through untouched. */
  function feedbackLaneOf(
    field: RfFrontEndLevelField,
    lane: Readonly<{ command: string; feedback: Readonly<CommandScalarFeedback> }>,
  ): Readonly<{ command: string; feedback: Readonly<CommandScalarFeedback> }> {
    const raw = rawRangeOf(RF_FRONT_END_RAW_CONTROL_KEY[field]);
    if (raw === null) return lane;
    const project = (value: number | null): number | null =>
      value === null || !Number.isFinite(value) ? value : Math.round(value * raw.rawMax);
    const feedback = lane.feedback;
    return {
      command: lane.command,
      feedback: {
        ...feedback,
        confirmed: project(feedback.confirmed),
        target: project(feedback.target),
        requestedTarget: project(feedback.requestedTarget),
      },
    };
  };
  const feedbackIntegratedControl = { 'feedback-policy': 'feedback-integrated' } as const;
  const currentAuthority = (): RfAuthority | null => published === null ? null : authority(published);
  const presentedAuthority = (): RfAuthority | null => authority(
    { ...presentation, view: undefined }, presentation.controlModel,
  );
  const authorityCurrent = (): boolean => {
    const current = currentAuthority();
    return current !== null && same(current, presentedAuthority());
  };

  function request(field: RfFrontEndLevelField, value: number): void {
    if (!authorityCurrent()) return;
    if (presentation.rfSqlFeedback === undefined) {
      if (usable(rf?.[field])) onLevelChange?.(field, value);
    } else if (presentation.rfSqlFeedback !== null) {
      onLevelChange?.(field, value);
    }
  }
  function pairInput(): Readonly<ContinuousPairInput> {
    const common = {
      domain: levelDomain('rfGain'),
      requestRf: (value: number) => request('rfGain', value),
      requestSql: (value: number) => request('squelch', value),
    };
    const feedback = presentation.rfSqlFeedback;
    if (feedback === null) return {
      ...common, evidence: 'reading', enabled: false,
      ownerKey: authorityKey(currentAuthority()),
      rf: { reading: { status: 'unknown' }, availability: 'unavailable' },
      sql: { reading: { status: 'unknown' }, availability: 'unavailable' },
    };
    if (feedback !== undefined) return {
      ...common, evidence: 'command-feedback',
      rf: feedbackLaneOf('rfGain', feedback.rf), sql: feedbackLaneOf('squelch', feedback.sql),
      enabled: authorityCurrent() && currentForm === 'combined' && onLevelChange !== undefined,
    };
    const availability = (field: RfFrontEndField<number> | undefined) =>
      field?.availability.structural && field.availability.operational
        ? 'available' as const : 'unavailable' as const;
    return {
      ...common, evidence: 'reading', ownerKey: authorityKey(currentAuthority()),
      enabled: authorityCurrent() && currentForm === 'combined' && onLevelChange !== undefined,
      rf: {
        reading: readingOf('rfGain'),
        availability: availability(rf?.rfGain),
      },
      sql: {
        reading: readingOf('squelch'),
        availability: availability(rf?.squelch),
      },
    };
  }
  function scalarInput(field: RfFrontEndLevelField): Readonly<ContinuousScalarInput> {
    const common = { domain: levelDomain(field), request: (value: number) => request(field, value) };
    const feedback = presentation.rfSqlFeedback;
    if (feedback === null) return {
      ...common, evidence: 'reading', enabled: false,
      ownerKey: authorityKey(currentAuthority(), field), reading: { status: 'unknown' },
    };
    if (feedback !== undefined) {
      const lane = feedbackLaneOf(field, feedback[laneFor(field)]);
      return {
        ...common, evidence: 'command-feedback', command: lane.command, feedback: lane.feedback,
        enabled: authorityCurrent() && currentForm === 'separate'
          && rf?.[field].availability.structural === true && onLevelChange !== undefined,
      };
    }
    const fact = rf?.[field];
    return {
      ...common, evidence: 'reading', ownerKey: authorityKey(currentAuthority(), field),
      enabled: authorityCurrent() && currentForm === 'separate'
        && usable(fact) && onLevelChange !== undefined,
      reading: readingOf(field),
    };
  }

  const pair = createContinuousPair(pairInput, createRenderedNativeRangeContinuousPairPolicy());
  const scalars = {
    rfGain: createContinuousScalar(
      () => scalarInput('rfGain'), createRenderedNativeRangeContinuousScalarPolicy(),
    ),
    squelch: createContinuousScalar(
      () => scalarInput('squelch'), createRenderedNativeRangeContinuousScalarPolicy(),
    ),
  } satisfies Record<RfFrontEndLevelField, ReturnType<typeof createContinuousScalar>>;
  let pairView = $state.raw<Readonly<ContinuousPairView>>(untrack(() => pair.view));
  let scalarViews = $state.raw<Record<RfFrontEndLevelField, Readonly<ContinuousScalarView>>>({
    rfGain: untrack(() => scalars.rfGain.view),
    squelch: untrack(() => scalars.squelch.view),
  });
  $effect(() => { pairView = pair.view; });
  $effect(() => {
    scalarViews = { rfGain: scalars.rfGain.view, squelch: scalars.squelch.view };
  });

  let issuedStatus = $state<Record<RfFrontEndLevelField, string | null>>({
    rfGain: null, squelch: null,
  });
  let rendererEpoch = $state(0);
  let issuedStatusKey = $state<Record<RfFrontEndLevelField, string>>({
    rfGain: '', squelch: '',
  });
  function acceptStatus(
    field: RfFrontEndLevelField,
    feedback: Readonly<CommandScalarFeedback>,
    transitionId: string,
    message: string,
    error: string | null,
  ): string {
    issuedStatusKey[field] = JSON.stringify([
      feedback.providerGeneration ?? null, feedback.sessionEpoch, feedback.scope.control,
      feedback.scope.receiver, feedback.scope.slot ?? null, transitionId,
    ]);
    return error === null ? message : `${message.replace(/[.!?]$/, '')}: ${error}`;
  }
  const pairIssuedStatus: Readonly<DualParamIssuedStatusPresentation> = Object.freeze({
    rf: {
      get text() { return null; },
      format: ({ laneView, announcement }: Readonly<DualParamIssuedStatusSnapshot>) => acceptStatus(
        'rfGain', laneView.feedback, announcement.transitionId,
        announcement.message, laneView.error,
      ),
      accept: (text: string | null) => { issuedStatus.rfGain = text; },
    },
    sql: {
      get text() { return null; },
      format: ({ laneView, announcement }: Readonly<DualParamIssuedStatusSnapshot>) => acceptStatus(
        'squelch', laneView.feedback, announcement.transitionId,
        announcement.message, laneView.error,
      ),
      accept: (text: string | null) => { issuedStatus.squelch = text; },
    },
  });
  function scalarIssuedStatus(field: RfFrontEndLevelField): Readonly<HBarIssuedStatusPresentation> {
    return {
      get text() { return null; },
      format({ view, announcement }: Readonly<HBarIssuedStatusSnapshot>) {
        return acceptStatus(
          field, view.feedback, announcement.transitionId, announcement.message, view.error,
        );
      },
      accept(text) { issuedStatus[field] = text; },
    };
  }
  const scalarIssuedStatuses = {
    rfGain: scalarIssuedStatus('rfGain'), squelch: scalarIssuedStatus('squelch'),
  } satisfies Record<RfFrontEndLevelField, Readonly<HBarIssuedStatusPresentation>>;

  const feedbackIntegration = (): string => presentation.rfSqlFeedback === undefined
    ? 'compatibility-reading'
    : presentation.rfSqlFeedback === null ? 'authority-unresolved' : 'command-feedback';
  function pairLaneValue(view: Readonly<ContinuousPairView>, lane: DualParamLane): number | null {
    const laneView = view.lanes[lane];
    return view.draft?.[lane]
      ?? (laneView.evidence === 'command-feedback' ? laneView.feedback.target : null)
      ?? laneView.canonical;
  }
  function scalarValue(view: Readonly<ContinuousScalarView>): number | null {
    return view.draft
      ?? (view.evidence === 'command-feedback' ? view.feedback.target : null)
      ?? view.canonical;
  }
  function status(view: Readonly<ContinuousScalarView>): string {
    return view.evidence === 'command-feedback' ? view.error ?? '' : '';
  }
  function pairStatus(view: Readonly<ContinuousPairView>, lane: DualParamLane): string {
    const laneView = view.lanes[lane];
    return laneView.evidence === 'command-feedback' ? laneView.error ?? '' : '';
  }

  const preampChoices = (): readonly number[] => rf?.preValues ?? [];
  const attenuatorChoices = (): readonly number[] => rf?.attValues ?? [];
  const preampChoiceText = (value: number): string => formatPreLabel(value, rf?.preLabels);
  const attenuatorChoiceText = (value: number): string => value === 0 ? 'OFF' : `${value} dB`;
  // Same hint hosts RfFrontEnd exposes (MOR-2793).
  const rfGainShortcut = (): string | null => getShortcutHint('adjust_rf_gain');
  const attShortcut = (): string | null => getShortcutHint('cycle_att');
  const preShortcut = (): string | null => getShortcutHint('cycle_preamp');
  const preampBehavior = bindChoiceInstrument<number>(() => ({
    field: rf?.preamp, choices: preampChoices(), blocked: preMutex !== null,
    invoke: (level) => onPreChange?.(level),
  }));
  const attenuatorBehavior = bindChoiceInstrument<number>(() => ({
    field: rf?.attenuator, choices: attenuatorChoices(),
    invoke: (db) => onAttChange?.(db),
  }));
  const digiSelBehavior = bindToggleInstrument(() => ({
    field: rf?.digiSel, invoke: (next) => onDigiSelToggle?.(next),
  }));
  const ipPlusBehavior = bindToggleInstrument(() => ({
    field: rf?.ipPlus, invoke: (next) => onIpPlusToggle?.(next),
  }));

  /** MOR-2511 B2: matches any disabled reason on 'rfFrontEnd.preamp' (mutex or receiver-lacks-control). */
  const preampDisabledReason = (): DisabledReason | undefined =>
    presentation.view?.disabledReasons.find((reason) => reason.field === 'rfFrontEnd.preamp');
  const preampReasonText = (): string | undefined => {
    const reason = preampDisabledReason();
    return reason === undefined ? disabledFieldReasonText(rf?.preamp)
      : reason.code === 'field-not-observed' ? disabledFieldReasonText(rf?.preamp) ?? reasonLabel(reason.code) : reasonLabel(reason.code);
  };

  /** MOR-5710: the profile-supplied availability message (e.g. ATT above
   *  60 MHz) — the DATA-driven reason a greyed control shows when no coded
   *  `DisabledReason` covers it. `availability.message` only rides a
   *  structural-but-not-operational field (`txAuxField`), so its presence
   *  already means "greyed for a stated reason". */
  const availabilityNote = (field: RfFrontEndField<unknown> | undefined): string | undefined =>
    field?.availability.message?.trim() ? field.availability.message : undefined;

  /** MOR-5710: every greyed PRE/ATT says why — the coded disabled reason
   *  first, then the profile-supplied availability message. */
  const preampNoteText = (): string | undefined =>
    reasonLabel(preampDisabledReason()?.code) ?? availabilityNote(rf?.preamp);

  /** MOR-2511 B2: safe lookup of disabled reason label — returns undefined if code not in map. */
  const reasonLabel = (code: DisabledReasonCode | undefined): string | undefined =>
    code === undefined ? undefined : (DISABLED_REASON_LABEL[code] ? t(DISABLED_REASON_LABEL[code]!) : undefined);

  const preampSeat = createChoiceRendererSeat<number>(() => {
    const reason = preampReasonText();
    return {
      context: rendererContext ?? null, title: preampReasonText(), field: rf?.preamp, label: 'Preamp', blocked: preampDisabledReason() !== undefined,
      options: preampChoices().map((value) => ({
        value, label: preampChoiceText(value),
        ...(reason === undefined ? {} : { disabledReason: reason }),
      })),
      ...(pendingPreamp === null ? {} : {
        requested: { kind: 'requested-target' as const, target: pendingPreamp },
      }),
      invoke: (level) => onPreChange?.(level),
    };
  });

  /** MOR-2511 B2: matches any disabled reason on 'rfFrontEnd.attenuator' (receiver-lacks-control today; lookup by field so future reasons on this field are picked up too). */
  const attenuatorDisabledReason = (): DisabledReason | undefined =>
    presentation.view?.disabledReasons.find((reason) => reason.field === 'rfFrontEnd.attenuator');
  const attenuatorReasonText = (): string | undefined => {
    const reason = attenuatorDisabledReason();
    return reason === undefined ? disabledFieldReasonText(rf?.attenuator)
      : reason.code === 'field-not-observed' ? disabledFieldReasonText(rf?.attenuator) ?? reasonLabel(reason.code) : reasonLabel(reason.code);
  };
  /** MOR-5710: see `preampNoteText`. */
  const attenuatorNoteText = (): string | undefined =>
    reasonLabel(attenuatorDisabledReason()?.code) ?? availabilityNote(rf?.attenuator);
  const attenuatorSeat = createChoiceRendererSeat<number>(() => {
    const reason = attenuatorReasonText();
    return {
      context: rendererContext ?? null, title: attenuatorReasonText(), field: rf?.attenuator, label: 'Attenuator', blocked: attenuatorDisabledReason() !== undefined,
      options: attenuatorChoices().map((value) => ({
        value, label: attenuatorChoiceText(value),
        ...(reason === undefined ? {} : { disabledReason: reason }),
      })),
      ...(pendingAtt === null ? {} : {
        requested: { kind: 'requested-target' as const, target: pendingAtt },
      }),
      invoke: (db) => onAttChange?.(db),
    };
  });
  const digiSelSeat = createToggleRendererSeat(() => ({
    context: rendererContext ?? null, title: disabledFieldReasonText(rf?.digiSel), field: rf?.digiSel, label: RF_FRONT_END_TOGGLES[0][1],
    invoke: (next) => onDigiSelToggle?.(next),
  }));
  const ipPlusSeat = createToggleRendererSeat(() => ({
    context: rendererContext ?? null, title: disabledFieldReasonText(rf?.ipPlus), field: rf?.ipPlus, label: RF_FRONT_END_TOGGLES[1][1],
    invoke: (next) => onIpPlusToggle?.(next),
  }));

  onMount(() => {
    stop = subscribeControlAuthority((next) => {
      const nextAuthority = authority(next);
      if (lastAuthority !== undefined && !same(lastAuthority, nextAuthority)) {
        pair.cancel('authority');
        scalars.rfGain.cancel('authority');
        scalars.squelch.cancel('authority');
        pair.attachRenderer().dispose();
        scalars.rfGain.attachRenderer().dispose();
        scalars.squelch.attachRenderer().dispose();
        issuedStatus = { rfGain: null, squelch: null };
        rendererEpoch += 1;
      }
      lastAuthority = nextAuthority;
      published = next;
    });
  });
  onDestroy(() => {
    try { stop?.(); } finally {
      pair.destroy();
      scalars.rfGain.destroy();
      scalars.squelch.destroy();
      preampSeat.destroy();
      attenuatorSeat.destroy();
      digiSelSeat.destroy();
      ipPlusSeat.destroy();
    }
  });
</script>

{#snippet rfSql(hardware = false)}
  {@const view = pairView}
  <div
    class="rf-front-end-level" data-testid="rf-front-end-rf-sql"
    data-feedback-integration={feedbackIntegration()}
    data-observed={view.lanes.rf.availability === 'available'
      && view.lanes.sql.availability === 'available'
      && view.canonical.rf !== null && view.canonical.sql !== null}
    data-rf-command-phase={view.lanes.rf.phase ?? undefined}
    data-sql-command-phase={view.lanes.sql.phase ?? undefined}
    aria-busy={view.busy}
  >
    <div class="rf-front-end-heading">
      <span class="rf-front-end-reading">RF <output data-testid="rf-front-end-rf-sql-rf-value">{valueText(pairLaneValue(view, 'rf'), (v) => rawToPercent('rfGain', v))}</output></span>
      <span class="rf-front-end-reading">SQL <output data-testid="rf-front-end-rf-sql-sql-value">{valueText(pairLaneValue(view, 'sql'), (v) => rawToPercent('squelch', v))}</output></span>
    </div>
    <div class="rf-front-end-slider">
      {#key rendererEpoch}
        <DualParamRenderer binding={pair} showValues={false}
          variant={hardware ? 'hardware-illuminated' : 'modern'}
          issuedStatusPresentation={pairIssuedStatus}
          title={controlTooltip('rfSql', disabledFieldReasonText(rf?.rfGain) ?? disabledFieldReasonText(rf?.squelch), rfGainShortcut())} />
      {/key}
    </div>
    {#each PAIR_LANES as lane (lane)}
      {@const currentStatus = pairStatus(view, lane)}
      {#if currentStatus !== ''}
        <output data-testid={`rf-front-end-rf-sql-${lane}-status`}>{currentStatus}</output>
      {/if}
    {/each}
  </div>
{/snippet}

{#snippet scalar(field: RfFrontEndLevelField, hardware: boolean)}
  {@const current = rf?.[field]}
  {#if current?.availability.structural}
    {@const binding = scalars[field]}
    {@const view = scalarViews[field]}
    {@const [, label] = row(field)}
    {@const currentStatus = status(view)}
    <div
      class="rf-front-end-level" data-testid={`rf-front-end-${field}`}
      data-feedback-integration={feedbackIntegration()}
      data-observed={view.canonical !== null}
      data-command-phase={view.phase ?? undefined}
      aria-busy={view.busy}
    >
      <div class="rf-front-end-heading">
        <span class="rf-front-end-reading">{label} <output>{valueText(scalarValue(view), (v) => rawToPercent(field, v))}</output></span>
      </div>
      <div class="rf-front-end-slider">
        {#key rendererEpoch}
          <ValueControl
            {...feedbackIntegratedControl}
            binding={binding} {label} renderer="hbar" showLabel={false} showValue={false} compact={true}
            variant={hardware ? 'hardware-illuminated' : 'modern'}
            accentColor={hardware ? 'var(--v2-accent-cyan-alt)' : 'var(--v2-accent-cyan)'}
            displayFn={(value) => valueText(value, (v) => rawToPercent(field, v))} issuedStatusPresentation={scalarIssuedStatuses[field]}
            shortcutHint={field === 'rfGain' ? rfGainShortcut() : undefined}
            title={controlTooltip(field, disabledFieldReasonText(current), field === 'rfGain' ? rfGainShortcut() : null)}
            accessibility={{ description: disabledFieldReasonText(current) ?? null }}
          />
        {/key}
      </div>
      {#if currentStatus !== ''}
        <output data-testid={`rf-front-end-${field}-status`}>{currentStatus}</output>
      {/if}
    </div>
  {/if}
{/snippet}

{#snippet rfGain(hardware = false)}{@render scalar('rfGain', hardware)}{/snippet}
{#snippet squelch(hardware = false)}{@render scalar('squelch', hardware)}{/snippet}

{#snippet preamp()}
  {#if rf?.preamp.availability.structural}
    <InstrumentPlacement>
      {#snippet children(placementId)}
        {@const pendingPreampId = `${placementId}-pending`}
        {@const preampMutexId = `${placementId}-mutex`}
        {#if finiteAppearance}
          {#key rendererContext}{#key finiteAppearance.choice}<ControlInstrumentRendererHost
            seat={preampSeat} renderer={finiteAppearance.choice}
          />{/key}{/key}
        {:else}
          <div
            class="rf-front-end-row" role="radiogroup" aria-label="Preamp"
            data-testid="rf-front-end-preamp"
            data-shortcut-hint={preShortcut() ?? undefined} title={controlTooltip('preamp', preampReasonText(), preShortcut())}
            data-observed={usable(rf.preamp)}
            data-disabled-reason={preampDisabledReason()?.code}
            data-preamp-status={pendingPreamp !== null ? 'pending' : 'confirmed'}
            aria-describedby={[
              preampNoteText() === undefined ? null : preampMutexId,
              pendingPreamp === null ? null : pendingPreampId,
            ].filter(Boolean).join(' ') || undefined}
          >
            <span class="rf-front-end-row-label">PRE</span>
            <div class="rf-front-end-choices">
              {#each rf.preValues as value (value)}
                <button
                  type="button" role="radio" class="rf-front-end-choice"
                  data-testid={`rf-front-end-preamp-${value}`}
                  data-shortcut-hint={preShortcut() ?? undefined}
                  aria-checked={preampBehavior.isSelected(value)} title={controlTooltip('preamp', preampReasonText(), preShortcut())}
                  data-pending={pendingPreamp === value}
                  disabled={!preampBehavior.available}
                  onclick={() => preampBehavior.invoke(value)}
                >{preampChoiceText(value)}</button>
              {/each}
            </div>
            {#if preampDisabledReason()?.code !== 'receiver-lacks-control'}
              {#if rf.preamp.reading.status === 'known' && !rf.preValues.includes(rf.preamp.reading.value)}
                <!-- MOR-2527: a KNOWN level the model does not list shows its
                     true code in the visible slot — never a fabricated choice
                     name, never a `?`. -->
                <output class="rf-front-end-unknown" aria-label="PRE value" data-testid="rf-front-end-preamp-value">{preampChoiceText(rf.preamp.reading.value)}</output>
              {:else}
                <!-- MOR-2527: an unread reading renders the SAME sr-only output
                     a known reading renders, EMPTY — no value text and no extra
                     grid row, so the row's element set, row count and height are
                     identical unread vs known. -->
                <output class="sr-only" aria-label="PRE value" data-testid="rf-front-end-preamp-value">{readingText(rf.preamp, preampChoiceText)}</output>
              {/if}
            {/if}
            {#if preampNoteText() !== undefined}
              <p id={preampMutexId} class="rf-front-end-reason" data-testid="rf-front-end-preamp-mutex-reason">{preampNoteText()}</p>
            {/if}
            {#if pendingPreamp !== null}
              <span id={pendingPreampId} class="sr-only">{t('core.rfFrontEnd.preamp.pendingAnnouncement')}</span>
            {/if}
          </div>
        {/if}
      {/snippet}
    </InstrumentPlacement>
  {/if}
{/snippet}

{#snippet attenuator(compact = false)}
  {#if rf?.attenuator.availability.structural}
    <InstrumentPlacement>
      {#snippet children(placementId)}
        {@const pendingAttId = `${placementId}-att-pending`}
        {@const attenuatorMutexId = `${placementId}-att-mutex`}
        {#if finiteAppearance}
          {#key rendererContext}{#key finiteAppearance.choice}<ControlInstrumentRendererHost
            seat={attenuatorSeat} renderer={finiteAppearance.choice}
          />{/key}{/key}
        {:else}
          <div
            class="rf-front-end-row" role={compact ? undefined : 'radiogroup'} aria-label="Attenuator"
            data-testid="rf-front-end-attenuator"
            data-observed={usable(rf.attenuator)}
            data-shortcut-hint={attShortcut() ?? undefined} title={controlTooltip('attenuator', attenuatorReasonText(), attShortcut())}
            data-disabled-reason={attenuatorDisabledReason()?.code}
            data-att-status={pendingAtt !== null ? 'pending' : 'confirmed'}
            aria-describedby={[
              attenuatorNoteText() === undefined ? null : attenuatorMutexId,
              pendingAtt === null ? null : pendingAttId,
            ].filter(Boolean).join(' ') || undefined}
          >
            <span class="rf-front-end-row-label">ATT</span>
            {#if compact}
              <fieldset class="rf-front-end-att-control" disabled={!attenuatorBehavior.available || attenuatorDisabledReason() !== undefined}>
                <AttenuatorControl
                  values={[...rf.attValues]}
                  selected={rf.attenuator.reading.status === 'known' ? rf.attenuator.reading.value : Number.NaN}
                  pendingValue={pendingAtt}
                  onchange={(value) => attenuatorBehavior.invoke(value)}
                  testIdPrefix="rf-front-end-attenuator"
                  ariaLabel="Attenuator"
                  shortcutHint={attShortcut()}
                  title={controlTooltip('attenuator', attenuatorReasonText(), attShortcut())}
                />
              </fieldset>
            {:else}
              <div class="rf-front-end-choices">
                {#each rf.attValues as value (value)}
                  <button
                    type="button" role="radio" class="rf-front-end-choice"
                    data-testid={`rf-front-end-attenuator-${value}`}
                    data-shortcut-hint={attShortcut() ?? undefined}
                    aria-checked={attenuatorBehavior.isSelected(value)} title={controlTooltip('attenuator', attenuatorReasonText(), attShortcut())}
                    disabled={!attenuatorBehavior.available || attenuatorDisabledReason() !== undefined}
                    onclick={() => attenuatorBehavior.invoke(value)}
                  >{attenuatorChoiceText(value)}</button>
                {/each}
              </div>
            {/if}
            {#if attenuatorDisabledReason()?.code !== 'receiver-lacks-control'}
              {#if rf.attenuator.reading.status === 'known' && !rf.attValues.includes(rf.attenuator.reading.value)}
                <!-- MOR-2527: a KNOWN level the model does not list shows its
                     true code in the visible slot — never a fabricated choice
                     name, never a `?`. -->
                <output class="rf-front-end-unknown" aria-label="ATT value" data-testid="rf-front-end-attenuator-value">{attenuatorChoiceText(rf.attenuator.reading.value)}</output>
              {:else}
                <!-- MOR-2527: an unread reading renders the SAME sr-only output
                     a known reading renders, EMPTY — no value text and no extra
                     grid row, so the row's element set, row count and height are
                     identical unread vs known. -->
                <output class="sr-only" aria-label="ATT value" data-testid="rf-front-end-attenuator-value">{readingText(rf.attenuator, attenuatorChoiceText)}</output>
              {/if}
            {/if}
            {#if attenuatorNoteText() !== undefined}
              <p id={attenuatorMutexId} class="rf-front-end-reason" data-testid="rf-front-end-attenuator-mutex-reason">{attenuatorNoteText()}</p>
            {/if}
            {#if pendingAtt !== null}
              <span id={pendingAttId} class="sr-only">{t('core.rfFrontEnd.att.pendingAnnouncement')}</span>
            {/if}
          </div>
        {/if}
      {/snippet}
    </InstrumentPlacement>
  {/if}
{/snippet}

{#snippet toggleControl(field: RfFrontEndToggleField, label: string)}
  {@const current = rf?.[field]}
  {#if current?.availability.structural}
    {@const behavior = field === 'digiSel' ? digiSelBehavior : ipPlusBehavior}
    {@const seat = field === 'digiSel' ? digiSelSeat : ipPlusSeat}
    {#if finiteAppearance}
      {#key rendererContext}{#key finiteAppearance.toggle}<ControlInstrumentRendererHost
        seat={seat} renderer={finiteAppearance.toggle}
      />{/key}{/key}
    {:else}
      <!-- MOR-2527 owner rule: a toggle is a KEY, not a `NAME: value` row.
           The label only, lit by `aria-pressed`: an unread reading draws the
           unlit label with no `: ?` text and no `aria-pressed` at all, so
           nothing claims ON or OFF about a reading the radio never
           reported. -->
      <button
        type="button" class="rf-front-end-toggle"
        data-testid={`rf-front-end-${field}`} data-observed={usable(current)}
        title={controlTooltip(field, disabledFieldReasonText(current))}
        aria-pressed={behavior.confirmed}
        disabled={!behavior.available}
        onclick={() => behavior.invoke()}
      >{label}</button>
    {/if}
  {/if}
{/snippet}
{#snippet digiSel()}{@render toggleControl('digiSel', RF_FRONT_END_TOGGLES[0][1])}{/snippet}
{#snippet ipPlus()}{@render toggleControl('ipPlus', RF_FRONT_END_TOGGLES[1][1])}{/snippet}

{@render children(currentForm === 'combined'
  ? { kind: 'combined', rfSql, preamp, attenuator, digiSel, ipPlus }
  : { kind: 'separate', rfGain, squelch, preamp, attenuator, digiSel, ipPlus })}

{#each RF_FRONT_END_LEVELS as [field] (field)}
  {#if issuedStatus[field] !== null}
    {#key issuedStatusKey[field]}
      <span class="sr-only" role="status" aria-live="polite" aria-atomic="true"
        data-control-feedback-status data-feedback-lane={laneFor(field)}>{issuedStatus[field]}</span>
    {/key}
  {/if}
{/each}

<style>
  .rf-front-end-level { display: grid; grid-template-columns: minmax(0, 1fr); gap: 0.25rem; min-width: 0; }
  .rf-front-end-heading { grid-column: 1 / -1; display: flex; justify-content: space-between; gap: 1rem; min-width: 0; }
  .rf-front-end-reading { color: var(--v2-text-dim); font-size: 9px; text-transform: uppercase; }
  /* MOR-2527: the value box stays reserved — `min-width: 4ch` covers the
     widest rendered value (`100%`), and `inline-block` is what makes the
     min-width apply to the inline <output>, so the heading's other label
     cannot shift when a value arrives. */
  .rf-front-end-reading output { display: inline-block; min-width: 4ch; color: var(--v2-text-primary); font-size: 10px; }
  .rf-front-end-slider { grid-column: 1 / -1; width: 100%; min-width: 0; }
  .rf-front-end-level :global(.vc-hbar),
  .rf-front-end-level :global(.vc-dual) { width: 100%; min-width: 0; }
  :global(.rf-front-end-row) { display: grid; grid-template-columns: 34px minmax(0, 1fr); align-items: center; gap: 0.5rem; margin: 0; min-width: 0; }
  :global(.rf-front-end-row-label) { color: var(--v2-text-dim); font-size: 11px; font-weight: 700; letter-spacing: 0.06em; }
  .rf-front-end-choices { display: flex; flex-wrap: wrap; gap: 4px; min-width: 0; }
  .rf-front-end-choices > button { flex: 1 1 4.5ch; }
  .rf-front-end-att-control { min-width: 0; margin: 0; padding: 0; border: 0; }
  .rf-front-end-unknown { grid-column: 2; color: var(--v2-text-primary); }
  /* MOR-5710: the reason note is a BLOCK ROW spanning the FULL panel width
     (`1 / -1` across `.rf-front-end-row`'s 34px+1fr grid). Plain auto-
     placement dropped it into the 34px label column and squeezed it to one
     syllable per line. `break-word` wraps at word boundaries and only
     splits a word that alone exceeds the row. */
  .rf-front-end-reason {
    grid-column: 1 / -1;
    display: block;
    margin: 0;
    min-width: 0;
    overflow-wrap: break-word;
  }
  .rf-front-end-choice[aria-checked='true'] { font-weight: 700; }
  /* MOR-2527: the toggle key's light — the same structural (forced-colors
     safe) weight the preamp choices use, on the state attribute itself. */
  .rf-front-end-toggle[aria-pressed='true'] { font-weight: 700; }
  [data-observed='false'] { font-style: italic; }
  button:disabled { cursor: not-allowed; }
  /* MOR-1441 leg 2 — same pending doctrine as `FilterSurface`'s
     `.filter-choice[data-pending='true']`: structural marker, never
     color-only. */
  .rf-front-end-choice[data-pending='true'] { font-style: italic; opacity: 0.75; }
  .sr-only {
    position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
    overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0;
  }
</style>
