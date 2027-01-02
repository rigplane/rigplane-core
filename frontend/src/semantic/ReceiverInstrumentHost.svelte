<script module lang="ts">
  import type { Snippet } from 'svelte';
  import type { SignalMeterFrame } from '../components-v2/meters/signal-meter-motion.svelte';
  import type { LowerScaleDescriptor } from '../components-v2/meters/lower-scale';
  import { normalizePower } from '../components-v2/panels/meter-utils';
  import { projectTxMeterPresentation } from './bar-meter-projector';
  import type {
    MeterRfState, MetersViewModel, ReceiverId, TxTargetViewModel,
  } from './radio-view-model';

  export type ReceiverFrequencyMount = Readonly<{ compact?: boolean; vfoFreqHook?: boolean }>;
  export type ReceiverSMeterRenderer = Snippet<[frame: SignalMeterFrame]>;
  export type ReceiverVfoAppearance = 'semantic' | 'sdr' | 'standard';

  export interface ReceiverInstrumentHandles {
    readonly mainFrequency: Snippet<[mount?: ReceiverFrequencyMount]>;
    readonly subFrequency?: Snippet<[mount?: ReceiverFrequencyMount]>;
    readonly mainSMeter: Snippet<[renderer?: ReceiverSMeterRenderer]>;
    readonly subSMeter?: Snippet<[renderer?: ReceiverSMeterRenderer]>;
    /** MOR-2852: the phone meta row's receiver facts (BW/AGC/NB/NR chips),
     *  `sub` only when a SUB owner exists — the same rule as `subSMeter`. */
    readonly mainFacts: Snippet<[facts: readonly VfoFactKind[]]>;
    readonly subFacts?: Snippet<[facts: readonly VfoFactKind[]]>;
    readonly frequencyTunable: (receiver: 'MAIN' | 'SUB') => boolean;
    readonly vfoOperations: Snippet<[appearance: ReceiverVfoAppearance]>;
    /**
     * MOR-2509: the Po (transmit power) lower-scale descriptor for a VFO
     * panel's S-meter, or undefined when the radio has no power meter. The
     * row is structural per radio; the FRACTION is fed only to the
     * TX-target receiver's panel — every other mount gets the row unlit,
     * never a zero-as-a-value. MOR-6630: on a one-receiver radio that
     * panel is always the TX target, unknown target or not.
     */
    readonly powerLowerScaleFor?: (receiver: ReceiverId) => LowerScaleDescriptor | undefined;
  }

  // The Po row's 0/25/50/75/100 labels are face geometry over the radio's
  // own watt scale — the same treatment `MetersSurface.svelte` gives its
  // SWR row and the meter component gives its S-unit marks.
  const POWER_LOWER_SCALE_TICKS = [
    { value: 0, label: '0' },
    { value: 0.25, label: '25' },
    { value: 0.5, label: '50' },
    { value: 0.75, label: '75' },
    { value: 1, label: '100' },
  ] as const;

  export function buildPowerLowerScale(
    meters: MetersViewModel | undefined,
    txTarget: TxTargetViewModel,
    rfState: MeterRfState,
    receiver: ReceiverId,
    structuralReceivers = 2,
  ): LowerScaleDescriptor | undefined {
    // MOR-2509 owner rule: a radio-wide value is shown on the TX-target
    // panel only. A scale that is not this receiver's is not drawn at all —
    // an unlit row on the non-target panel would read as "measured, zero",
    // which the radio never reported; an unknown TX target draws it nowhere.
    // MOR-6630: with exactly ONE structural receiver transmit is always on
    // it, so the scale stays through an unknown target; two keep the rule.
    if (txTarget.status === 'known'
      ? txTarget.receiver !== receiver
      : structuralReceivers !== 1) return undefined;
    const field = meters?.power;
    if (!field?.availability.structural) return undefined;
    const presentation = projectTxMeterPresentation(field, rfState);
    const watts = presentation.value;
    const fraction = watts === null ? null
      : (field.domain === undefined
        ? normalizePower(watts) : normalizePower(watts, field.domain));
    return {
      label: 'Po',
      ticks: POWER_LOWER_SCALE_TICKS,
      valueFraction: fraction === null ? 0 : Math.min(1, Math.max(0, fraction)),
      fault: false,
      relevant: true,
      accessibleDescription: 'Transmit power',
    };
  }
</script>

<script lang="ts">
  import { onDestroy, onMount, untrack } from 'svelte';
  import type { FrequencyRenderer, MeterAppearance } from '../../component-kit-api/src/index';
  import type { Capabilities } from '$lib/types/capabilities';
  import type { ServerState } from '$lib/types/state';
  import { toRadioViewModel } from '$lib/runtime/adapters/radio-view-model-adapter';
  import { t } from '$lib/i18n';
  import FrequencyRendererSeat from '../primitives/frequency/FrequencyRendererSeat.svelte';
  import MeterRendererSeat from '../component-kits/MeterRendererSeat.svelte';
  import { answerFrequencyDigits } from '../components-v2/layout/keyboard-map';
  import type { VfoSelection } from './VfoSurface.svelte';
  import {
    createFrequencyInstrumentBinding,
    type FrequencyInstrumentBinding,
  } from '../primitives/frequency/frequency-instrument.svelte';
  import {
    createSignalMeterMotion,
    type SignalMeterMotionBinding,
    type SignalMeterMotionInput,
  } from '../components-v2/meters/signal-meter-motion.svelte';
  import { projectSignalMeter } from '../components-v2/meters/smeter-scale';
  import { observationValue } from '../primitives/reading-text';
  import { sMeterStopTitle } from './s-meter-stop-text';
  import type {
    MeterReading, RadioViewModel, ReceiverIndicatorViewModel, ReceiverSMeterField, VfoViewModel,
  } from './radio-view-model';
  import VfoIndicatorRow, { type VfoFactKind } from './VfoIndicatorRow.svelte';

  type ReceiverAuthorityPublication = Readonly<{
    state: ServerState | null; caps: Capabilities | null;
    /** App-owned projection shared by every authority consumer. */
    view?: RadioViewModel | null;
    session: Readonly<{
      state: 'disconnected' | 'connecting' | 'connected' | 'reconnecting'; epoch: number;
    }>;
  }>;

  export type SubscribeReceiverAuthority = (
    handler: (publication: ReceiverAuthorityPublication) => void,
  ) => () => void;

  interface Props {
    subscribeControlAuthority: SubscribeReceiverAuthority;
    pendingFrequencyHz?: Partial<Record<ReceiverId, number>>;
    onTuneFrequency?: (receiver: ReceiverId, frequencyHz: number) => void;
    /** MOR-7237: a digit typed on a frequency that a layout placed by its bare
     *  handle, with no VFO tile around it; the same contract as `VfoSurface`. */
    onFrequencyDigit?: (target: VfoSelection, trigger: HTMLElement, digit: string) => void;
    frequencyRenderer?: FrequencyRenderer;
    signalRenderer?: MeterAppearance['signal'];
    presentationIsCurrent?: () => boolean;
    vfoOperations: Snippet<[appearance: ReceiverVfoAppearance]>;
    children: Snippet<[ReceiverInstrumentHandles]>;
  }

  type ReceiverFrequencyAuthority = Readonly<{
    sessionState: 'connected'; sessionEpoch: number; matchedProviderGeneration: number;
    topologyId: string; activeReceiver: ReceiverId | 'unknown'; receiver: ReceiverId;
    activeSlotIdentity: string;
  }>;

  interface ReceiverOwner {
    readonly receiver: ReceiverId;
    readonly frequency: FrequencyInstrumentBinding;
    readonly motion: SignalMeterMotionBinding;
    readonly model: RadioViewModel | null;
    readonly context: object | null;
    readonly active: boolean;
    readonly tunable: boolean;
    update(model: RadioViewModel | null, authority: ReceiverFrequencyAuthority | null): void;
  }

  let {
    subscribeControlAuthority,
    pendingFrequencyHz,
    onTuneFrequency,
    onFrequencyDigit,
    frequencyRenderer,
    signalRenderer,
    presentationIsCurrent,
    vfoOperations,
    children,
  }: Props = $props();

  let mainOwner = $state.raw<ReceiverOwner | null>(null);
  let subOwner = $state.raw<ReceiverOwner | null>(null);
  let mainOwnerRoot: (() => void) | null = null;
  let subOwnerRoot: (() => void) | null = null;
  let mounted = false;
  let destroyed = false;

  const safeGeneration = (value: unknown): value is number =>
    typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
  const UNKNOWN_METER_READING = Object.freeze({ status: 'unknown' }) satisfies MeterReading;

  function receiverMeter(
    model: RadioViewModel | null, receiver: ReceiverId,
  ): ReceiverSMeterField | undefined {
    return model?.receiverIndicators?.find((item) => item.receiver === receiver)?.sMeter;
  }

  /** MOR-2852: the receiver's whole indicator entry, for the meta-facts
   *  snippets below — same lookup the meter takes, without narrowing. */
  function receiverIndicator(
    model: RadioViewModel | null, receiver: ReceiverId,
  ): ReceiverIndicatorViewModel | undefined {
    return model?.receiverIndicators?.find((item) => item.receiver === receiver);
  }

  function activeRecord(model: RadioViewModel | null, receiver: ReceiverId): VfoViewModel | null {
    const records = model?.vfos.filter((record) => record.receiver === receiver && record.isActiveSlot) ?? [];
    return records.length === 1 ? records[0] : null;
  }

  function displayFrequency(record: VfoViewModel | null): number | null {
    if (record === null) return null;
    // MOR-2688 S4c: the display.state vocabulary (current/stale → the
    // value, anything else → nothing) is `observationValue`'s rule, now
    // taking the legacy `frequencyHz` fallback as its ABSENT argument; the
    // fallback for a record without an observation is unchanged.
    return observationValue(record.display?.frequencyHz, record.frequencyHz);
  }

  function frequencyDisabled(model: RadioViewModel | null, receiver: ReceiverId): boolean {
    const record = activeRecord(model, receiver);
    const indicator = model?.receiverIndicators?.find((item) => item.receiver === receiver);
    return record === null
      || onTuneFrequency === undefined
      || indicator?.availability.operational !== true
      || record.frequencyHz === null
      || !Number.isFinite(record.frequencyHz)
      // MOR-2425/R29+R40: a HELD frequency stays tunable — the same rule
      // `VfoSurface.svelte: readoutDisabled` applies to its own readout;
      // the other clauses above still lock it.
      || (record.display?.frequencyHz.state !== 'current'
        && record.display?.frequencyHz.state !== 'stale');
  }

  function slotIdentity(record: VfoViewModel): string {
    const slot = record.slot;
    if (slot.kind === 'slotted') return `slotted:${slot.id}`;
    if (slot.kind === 'relative') return `relative:${slot.role}`;
    return slot.kind;
  }

  function sameAuthority(
    left: ReceiverFrequencyAuthority | null,
    right: ReceiverFrequencyAuthority | null,
  ): boolean {
    if (left === null || right === null) return left === right;
    return left.sessionEpoch === right.sessionEpoch
      && left.matchedProviderGeneration === right.matchedProviderGeneration
      && left.topologyId === right.topologyId
      && left.activeReceiver === right.activeReceiver
      && left.receiver === right.receiver
      && left.activeSlotIdentity === right.activeSlotIdentity;
  }

  function frequencyAuthority(
    publication: ReceiverAuthorityPublication, model: RadioViewModel | null, receiver: ReceiverId,
  ): ReceiverFrequencyAuthority | null {
    const stateGeneration = publication.state?.providerGeneration;
    const capsGeneration = publication.caps?.providerGeneration;
    if (publication.session.state !== 'connected'
      || !safeGeneration(publication.session.epoch)
      || !safeGeneration(stateGeneration)
      || !safeGeneration(capsGeneration)
      || stateGeneration !== capsGeneration
      || model === null
      || !model.vfos.some((record) => record.receiver === receiver)) return null;
    const active = model.vfos.filter((record) => record.receiver === receiver && record.isActiveSlot);
    return {
      sessionState: 'connected',
      sessionEpoch: publication.session.epoch,
      matchedProviderGeneration: stateGeneration,
      topologyId: model.topologyId,
      activeReceiver: model.activeReceiver.status === 'known'
        ? model.activeReceiver.receiver : 'unknown',
      receiver,
      activeSlotIdentity: active.length === 1 ? slotIdentity(active[0]) : 'unknown',
    };
  }

  function meterMotionInput(
    model: RadioViewModel | null, receiver: ReceiverId,
    authority: ReceiverFrequencyAuthority | null,
  ): SignalMeterMotionInput {
    const meter = model?.receiverIndicators?.find((item) => item.receiver === receiver)?.sMeter;
    const value = meter?.availability.operational === true
      && meter.reading.status === 'known'
      && Number.isFinite(meter.reading.value)
      ? meter.reading.value : null;
    return {
      projection: projectSignalMeter(value, meter?.domain),
      present: meter?.availability.structural ?? false,
      source: meter?.source,
      session: authority === null ? null : { controlSessionEpoch: authority.sessionEpoch },
    };
  }

  function createOwner(
    receiver: ReceiverId, initialModel: RadioViewModel,
    initialAuthority: ReceiverFrequencyAuthority | null,
  ): ReceiverOwner {
    let model = $state.raw<RadioViewModel | null>(initialModel);
    let authority = $state.raw<ReceiverFrequencyAuthority | null>(initialAuthority);
    let context = $state.raw<object | null>(initialAuthority === null ? null : {});
    const receiverKey = receiver === 'SUB' ? 'sub' : 'main';
    // MOR-1331 — the digit widget's clamp at this seam: the band envelope
    // from the LIVE model when both edges are known, else the legacy
    // wide-open clamp exactly. A plain readout bound, never a TX gate
    // (fail-open past the edge stays radio-protected + txPermit fail-closed).
    function tuneBound(which: 'min' | 'max'): number {
      const edge = which === 'min' ? model?.band?.tuneMinHz : model?.band?.tuneMaxHz;
      const other = which === 'min' ? model?.band?.tuneMaxHz : model?.band?.tuneMinHz;
      if (edge == null || other == null || !Number.isFinite(edge) || !Number.isFinite(other)) {
        return which === 'min' ? 0 : 999_000_000;
      }
      return edge;
    }
    const frequency = createFrequencyInstrumentBinding({
      get confirmedHz() { return activeRecord(model, receiver)?.frequencyHz ?? null; },
      get displayHz() { return displayFrequency(activeRecord(model, receiver)); },
      get pendingDisplayHz() { return pendingFrequencyHz?.[receiver]; },
      get pendingAnnouncement() {
        return pendingFrequencyHz?.[receiver] === undefined
          ? undefined : t('core.vfo.freq.pendingAnnouncement');
      },
      get disabled() { return frequencyDisabled(model, receiver); },
      get context() { return context; },
      receiver: receiverKey,
      get minFreq() { return tuneBound('min'); },
      get maxFreq() { return tuneBound('max'); },
      get onFreqChange() {
        return onTuneFrequency === undefined
          ? undefined : (frequencyHz: number) => onTuneFrequency?.(receiver, frequencyHz);
      },
    });
    const motion = createSignalMeterMotion(
      meterMotionInput(initialModel, receiver, initialAuthority),
    );
    return {
      receiver,
      frequency,
      motion,
      get model() { return model; },
      get context() { return context; },
      get active() { return activeRecord(model, receiver)?.isActive ?? false; },
      get tunable() { return context !== null && !frequencyDisabled(model, receiver); },
      update(nextModel, nextAuthority) {
        const topologyChanged = authority !== null && nextAuthority !== null
          && authority.topologyId !== nextAuthority.topologyId;
        if (nextModel !== null) model = nextModel;
        if (!sameAuthority(authority, nextAuthority)) context = nextAuthority === null ? null : {};
        authority = nextAuthority;
        const motionInput = meterMotionInput(model, receiver, authority);
        if (topologyChanged) motion.sync({ ...motionInput, session: null });
        motion.sync(motionInput);
      },
    };
  }

  function stopOwner(receiver: ReceiverId): void {
    const owner = receiver === 'MAIN' ? mainOwner : subOwner;
    owner?.motion.stop();
    if (receiver === 'MAIN') {
      mainOwnerRoot?.(); mainOwnerRoot = null; mainOwner = null;
    } else {
      subOwnerRoot?.(); subOwnerRoot = null; subOwner = null;
    }
  }

  /** No active record, or two of them: the slot is unknown, never guessed. */
  function typeDigit(owner: ReceiverOwner, trigger: HTMLElement, digit: string): void {
    const slot = activeRecord(owner.model, owner.receiver)?.slot ?? { kind: 'unknown' };
    onFrequencyDigit?.({ receiver: owner.receiver, slot }, trigger, digit);
  }

  function frequencyTunable(receiver: ReceiverId): boolean {
    const owner = receiver === 'MAIN' ? mainOwner : subOwner;
    return owner?.tunable ?? false;
  }

  function powerLowerScaleFor(receiver: ReceiverId) {
    const owner = receiver === 'MAIN' ? mainOwner : subOwner;
    const model = owner?.model ?? null;
    if (model === null) return undefined;
    return buildPowerLowerScale(
      model.meters, model.txTarget, model.meters?.rfState ?? 'unknown', receiver,
      new Set(model.vfos.map((record) => record.receiver)).size,
    );
  }

  function installOwner(
    receiver: ReceiverId, model: RadioViewModel, authority: ReceiverFrequencyAuthority | null,
  ): ReceiverOwner {
    let created!: ReceiverOwner;
    const dispose = $effect.root(() => { created = createOwner(receiver, model, authority); });
    if (receiver === 'MAIN') {
      mainOwner = created; mainOwnerRoot = dispose;
    } else {
      subOwner = created; subOwnerRoot = dispose;
    }
    if (mounted) created.motion.start();
    return created;
  }

  function applyPublication(publication: ReceiverAuthorityPublication): void {
    if (destroyed) return;
    const model = publication.view === undefined
      ? toRadioViewModel(publication.state, publication.caps) : publication.view;
    const stateGeneration = publication.state?.providerGeneration;
    const capsGeneration = publication.caps?.providerGeneration;
    const qualifiedModel = safeGeneration(stateGeneration) && safeGeneration(capsGeneration)
      && stateGeneration === capsGeneration ? model : null;
    const ownerModel = qualifiedModel ?? (publication.state === null
      ? model : toRadioViewModel(null, publication.caps));

    if (model !== null && ownerModel !== null) {
      for (const receiver of ['MAIN', 'SUB'] as const) {
        const structural = model.vfos.some((record) => record.receiver === receiver);
        const current = receiver === 'MAIN' ? mainOwner : subOwner;
        if (!structural) {
          if (current !== null) stopOwner(receiver);
          continue;
        }
        if (current === null) {
          installOwner(receiver, ownerModel, frequencyAuthority(publication, qualifiedModel, receiver));
        }
      }
    }

    for (const owner of [mainOwner, subOwner]) {
      if (owner === null) continue;
      const authority = frequencyAuthority(publication, qualifiedModel, owner.receiver);
      owner.update(qualifiedModel, authority);
    }
  }

  const initialSubscribe = untrack(() => subscribeControlAuthority);
  let unsubscribe: () => void = () => undefined;
  unsubscribe = initialSubscribe(applyPublication);

  onMount(() => {
    mounted = true;
    mainOwner?.motion.start();
    subOwner?.motion.start();
  });

  onDestroy(() => {
    destroyed = true;
    unsubscribe();
    mainOwner?.motion.stop();
    subOwner?.motion.stop();
    mainOwnerRoot?.();
    subOwnerRoot?.();
  });

</script>

<!-- MOR-7237: a bare handle has no VFO tile around it, so the wrapper is the
     readout's keyboard hook and answers its digits, whatever renderer draws it. -->
{#snippet receiverFrequency(owner: ReceiverOwner, mount?: ReceiverFrequencyMount)}
  {#snippet readout()}
    <FrequencyRendererSeat binding={owner.frequency} presentation="interactive"
      compact={mount?.compact ?? false} active={owner.active}
      receiver={owner.receiver === 'SUB' ? 'sub' : 'main'}
      vfoFreqHook={false} renderer={frequencyRenderer}
      {presentationIsCurrent} />
  {/snippet}
  {#if mount?.vfoFreqHook ?? true}
    <span class="frequency-seat" data-vfo-freq data-freq-tunable={owner.tunable} data-vfo-active={owner.active}
      {@attach answerFrequencyDigits((trigger, digit) => typeDigit(owner, trigger, digit))}
    >{@render readout()}</span>
  {:else}{@render readout()}{/if}
{/snippet}

{#snippet mainFrequency(mount?: ReceiverFrequencyMount)}
  {#if mainOwner !== null}{@render receiverFrequency(mainOwner, mount)}{/if}
{/snippet}

{#snippet subFrequency(mount?: ReceiverFrequencyMount)}
  {#if subOwner !== null}{@render receiverFrequency(subOwner, mount)}{/if}
{/snippet}

{#snippet mainSMeter(renderer?: ReceiverSMeterRenderer)}
  {#if mainOwner !== null}
    {@const meter = receiverMeter(mainOwner.model, 'MAIN')}
    <div class="s-meter-seat" title={sMeterStopTitle(meter?.stoppedBy)}>
      <MeterRendererSeat frame={mainOwner.motion.frame}
        reading={meter?.reading ?? UNKNOWN_METER_READING} domain={meter?.domain}
        fallback={renderer} {signalRenderer} />
    </div>
  {/if}
{/snippet}

{#snippet subSMeter(renderer?: ReceiverSMeterRenderer)}
  {#if subOwner !== null}
    {@const meter = receiverMeter(subOwner.model, 'SUB')}
    <div class="s-meter-seat" title={sMeterStopTitle(meter?.stoppedBy)}>
      <MeterRendererSeat frame={subOwner.motion.frame}
        reading={meter?.reading ?? UNKNOWN_METER_READING} domain={meter?.domain}
        fallback={renderer} {signalRenderer} />
    </div>
  {/if}
{/snippet}

{#snippet mainFacts(facts: readonly VfoFactKind[])}
  {#if mainOwner !== null}
    <VfoIndicatorRow indicator={receiverIndicator(mainOwner.model, 'MAIN')} appearance="chips" {facts} />
  {/if}
{/snippet}

{#snippet subFacts(facts: readonly VfoFactKind[])}
  {#if subOwner !== null}
    <VfoIndicatorRow indicator={receiverIndicator(subOwner.model, 'SUB')} appearance="chips" {facts} />
  {/if}
{/snippet}

{#if subOwner === null}
  {@render children({ mainFrequency, mainSMeter, mainFacts, frequencyTunable, powerLowerScaleFor, vfoOperations })}
{:else}
  {@render children({
    mainFrequency, subFrequency, mainSMeter, subSMeter, mainFacts, subFacts, frequencyTunable, powerLowerScaleFor, vfoOperations,
  })}
{/if}

<style>
  /* The seat only carries the tooltip; the meter keeps its parent's layout. */
  .s-meter-seat { display: contents; }
  /* Only a keyboard hook: the readout keeps the layout it has without it. */
  .frequency-seat { display: contents; }
</style>
