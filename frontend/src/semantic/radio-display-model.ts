import type {
  DisplayObservedMeterField, MeterRfState, MeterField, MeterValueDomain,
  RadioViewModel, ReceiverId, ReceiverIndicatorViewModel, ReceiverSMeterField, TxAuxField,
  VfoSlot, VfoSlotId, VfoViewModel,
} from './radio-view-model';
import type { MemoryChannelTag } from '$lib/types/state';
import { projectTxMeterDisplay, type TxMeterDisplay } from './tx-meter-display';

export type DisplayValue<T> =
  | { readonly state: 'known'; readonly value: T }
  | { readonly state: 'unknown' }
  | { readonly state: 'unsupported' };

export type DisplayIndicator =
  | { readonly state: 'active' }
  | { readonly state: 'inactive' }
  | { readonly state: 'unknown' }
  | { readonly state: 'unsupported' };

export type DisplayOffset =
  | { readonly state: 'active'; readonly offsetHz: number }
  | { readonly state: 'inactive'; readonly offsetHz?: number }
  | { readonly state: 'unknown' | 'unsupported' };

export type DisplayTelemetry = DisplayValue<number> & {
  readonly relevant: boolean;
  readonly txDisplay?: TxMeterDisplay;
  // MOR-2722 part B: the meter's own value domain, the same fact the
  // meter-utils formatters decide by. `raw`/`unknown` means the value is
  // not calibrated — no number may be drawn from it in any skin.
  readonly domain?: MeterValueDomain;
};

export type DisplaySMeter = DisplayValue<number> & Pick<ReceiverSMeterField, 'stoppedBy'>;

type DisplayVfo = VfoSlotId | Extract<VfoSlot, { kind: 'relative' }>['role'];
export type DisplaySlotId = ReceiverId | DisplayVfo;

export interface PeerSplitReceiverDisplay {
  readonly receiver: ReceiverId;
  readonly vfoSlot?: DisplayVfo;
  readonly label: string;
  readonly activity: 'active' | 'inactive' | 'unknown';
  readonly operational: boolean;
  readonly frequency: DisplayValue<number>;
  readonly mode: DisplayValue<string>;
  readonly filter: DisplayValue<string>;
  readonly band: DisplayValue<string>;
  readonly sMeter: DisplaySMeter;
  readonly bandwidthHz: DisplayValue<number>;
  readonly ifShiftHz: DisplayValue<number>;
  readonly pbtInnerHz: DisplayValue<number>;
  readonly pbtOuterHz: DisplayValue<number>;
  readonly spectrum: 'inactive' | 'waiting' | 'unsupported' | 'unknown';
  /** MOR-5759: the memory channel the readout is tuned to — on MAIN's
   *  selected slot only while the radio tunes a memory; absent in VFO mode. */
  readonly memoryTag?: MemoryChannelTag;
  readonly dsp: {
    readonly agc: DisplayValue<number | string>;
    readonly nb: DisplayIndicator;
    readonly nr: DisplayIndicator;
    readonly notch: DisplayValue<'off' | 'auto' | 'manual'>;
  };
  readonly front: {
    readonly preamp: DisplayValue<number>;
    readonly attenuator: DisplayValue<number>;
    readonly rfGain: DisplayValue<number>;
    readonly digiSel: DisplayIndicator;
    readonly ipPlus: DisplayIndicator;
  };
}

export interface PeerSplitDisplayModel {
  readonly kind: 'peer-split';
  readonly rfState: 'receiving' | 'transmitting' | 'uncertain' | 'unknown';
  readonly receivers: readonly [PeerSplitReceiverDisplay, PeerSplitReceiverDisplay];
  readonly activeReceiver: PeerSplitReceiverDisplay | null;
  readonly top: {
    readonly vox: DisplayIndicator;
    readonly compressor: DisplayIndicator;
    readonly split: DisplayIndicator;
    readonly rit: DisplayIndicator;
    readonly tx: DisplayIndicator;
    readonly tune: DisplayIndicator;
    readonly atu: DisplayIndicator;
    readonly antenna: DisplayValue<number>;
  };
  readonly offsets: {
    readonly rit: DisplayOffset;
    readonly xit: DisplayOffset;
    readonly split: DisplayOffset;
  };
  readonly telemetry: {
    readonly drainVoltage: DisplayTelemetry;
    readonly drainCurrent: DisplayTelemetry;
    readonly power: DisplayTelemetry;
    readonly swr: DisplayTelemetry;
    readonly alc: DisplayTelemetry;
    readonly compression: DisplayTelemetry;
  };
}

type Fact<T> = Pick<TxAuxField<T>, 'reading' | 'availability'>;

function displayValue<T>(field: Fact<T> | undefined, observed = true): DisplayValue<T> {
  if (!field || !field.availability.structural) return { state: 'unsupported' };
  if (!observed || !field.availability.operational || field.reading.status === 'unknown') return { state: 'unknown' };
  return { state: 'known', value: field.reading.value };
}

function directValue<T>(value: T | null | undefined): DisplayValue<T> {
  return value === null || value === undefined ? { state: 'unknown' } : { state: 'known', value };
}

function displayIndicator(field: Fact<boolean> | undefined, observed = true): DisplayIndicator {
  const value = displayValue(field, observed);
  if (value.state !== 'known') return value;
  return { state: value.value ? 'active' : 'inactive' };
}

function booleanIndicator(value: RadioViewModel['split']): DisplayIndicator {
  return value.status === 'known'
    ? { state: value.value ? 'active' : 'inactive' }
    : { state: 'unknown' };
}

function selectedVfo(view: RadioViewModel, receiver: ReceiverId): VfoViewModel | undefined {
  const receiverVfos = view.vfos.filter((vfo) => vfo.receiver === receiver);
  return receiverVfos.find((vfo) => vfo.isActiveSlot) ?? receiverVfos[0];
}

function receiverIndicator(
  view: RadioViewModel, receiver: ReceiverId,
): ReceiverIndicatorViewModel | undefined {
  return view.receiverIndicators?.find((indicator) => indicator.receiver === receiver);
}

/**
 * MOR-5853: the ONE show rule for the memory tag. The tag is the radio's
 * (`view.memoryTag`, absent in VFO mode) and belongs to the readout of
 * MAIN's selected slot — the sub receiver and the unselected slot of an A/B
 * pair draw nothing. Every face that reads the view model directly calls
 * this; `projectPeerSplitDisplay` applies it for the faces that read the
 * display projection.
 */
export function slotMemoryTag(
  view: RadioViewModel, receiver: ReceiverId, vfo: VfoViewModel | undefined,
): MemoryChannelTag | undefined {
  return receiver === 'MAIN' && vfo?.isActiveSlot ? view.memoryTag : undefined;
}

function receiverDisplay(
  view: RadioViewModel, receiver: ReceiverId, vfoSlot?: DisplayVfo,
): PeerSplitReceiverDisplay {
  const vfo = vfoSlot
    ? view.vfos.find((candidate) => candidate.receiver === receiver
      && (candidate.slot.kind === 'slotted' ? candidate.slot.id === vfoSlot
        : candidate.slot.kind === 'relative' && candidate.slot.role === vfoSlot))
    : selectedVfo(view, receiver);
  const indicator = receiverIndicator(view, receiver);
  const slotKind = vfoSlot === 'selected' || vfoSlot === 'unselected' ? 'relative' : 'slotted';
  const selectedSlots = view.vfos.filter((candidate) => candidate.receiver === receiver
    && candidate.slot.kind === slotKind && candidate.isActiveSlot);
  const selectedSlot = selectedSlots.length === 1 ? selectedSlots[0] : undefined;
  const activity = view.activeReceiver.status === 'unknown'
    || (vfoSlot !== undefined && selectedSlot === undefined)
    ? 'unknown'
    : view.activeReceiver.receiver === receiver && (!vfoSlot || vfo === selectedSlot)
      ? 'active' : 'inactive';
  const isActive = activity === 'active';
  const observed = vfoSlot === undefined || isActive;
  const scopeStructural = view.scope.audioFftScope.structural;
  const spectrum = !scopeStructural ? 'unsupported'
    : activity === 'unknown' ? 'unknown'
      : isActive ? 'waiting' : 'inactive';
  const memoryTag = slotMemoryTag(view, receiver, vfo);

  return {
    receiver,
    ...(vfoSlot ? { vfoSlot } : {}),
    label: vfoSlot === 'A' || vfoSlot === 'B' ? `VFO ${vfoSlot}` : view.vfoScheme === 'ab_shared'
      ? (receiver === 'MAIN' ? 'VFO A' : 'VFO B')
      : vfo?.label || receiver,
    activity,
    operational: observed && (indicator?.availability.operational ?? false),
    frequency: directValue(vfo?.frequencyHz),
    mode: directValue(vfo?.mode),
    filter: directValue(vfo?.filter),
    band: isActive ? displayValue(view.band?.currentBand) : { state: 'unsupported' },
    sMeter: {
      ...displayValue(indicator?.sMeter, observed),
      ...(observed && indicator?.sMeter.stoppedBy !== undefined
        ? { stoppedBy: indicator.sMeter.stoppedBy } : {}),
    },
    bandwidthHz: displayValue(indicator?.bandwidthHz, observed),
    ifShiftHz: isActive ? displayValue(view.filterPassband?.ifShift) : { state: 'unsupported' },
    pbtInnerHz: isActive ? displayValue(view.filterPassband?.pbtInner) : { state: 'unsupported' },
    pbtOuterHz: isActive ? displayValue(view.filterPassband?.pbtOuter) : { state: 'unsupported' },
    spectrum,
    // MOR-5759: the one view-model tag, through the one show rule.
    ...(memoryTag !== undefined ? { memoryTag } : {}),
    dsp: {
      agc: displayValue(indicator?.agcMode, observed),
      nb: displayIndicator(indicator?.nbActive, observed),
      nr: displayIndicator(indicator?.nrActive, observed),
      notch: displayValue(indicator?.notchMode, observed),
    },
    front: {
      preamp: displayValue(indicator?.preamp, observed),
      attenuator: displayValue(indicator?.attenuator, observed),
      rfGain: displayValue(indicator?.rfGain, observed),
      digiSel: displayIndicator(indicator?.digiSel, observed),
      ipPlus: displayIndicator(indicator?.ipPlus, observed),
    },
  };
}

function offset(
  active: Fact<boolean> | undefined, value: Fact<number> | undefined,
): DisplayOffset {
  const activeValue = displayValue(active);
  const offsetValue = displayValue(value);
  if (activeValue.state === 'unsupported' && offsetValue.state === 'unsupported') {
    return { state: 'unsupported' };
  }
  if (activeValue.state !== 'known' || offsetValue.state !== 'known') return { state: 'unknown' };
  return { state: activeValue.value ? 'active' : 'inactive', offsetHz: offsetValue.value };
}

function splitOffset(
  view: RadioViewModel, active: PeerSplitReceiverDisplay | null,
): DisplayOffset {
  if (!active) return { state: 'unknown' };
  if (view.split.status === 'unknown') return { state: 'unknown' };
  if (!view.split.value) return { state: 'inactive' };
  if (view.txTarget.status === 'unknown'
    || view.txTarget.frequencyHz === null
    || active.frequency.state !== 'known') return { state: 'unknown' };
  return { state: 'active', offsetHz: view.txTarget.frequencyHz - active.frequency.value };
}

function atuIndicator(
  field: TxAuxField<'off' | 'on' | 'tuning'> | undefined, mode: 'atu' | 'tune',
): DisplayIndicator {
  const value = displayValue(field);
  if (value.state !== 'known') return value;
  return { state: mode === 'tune'
    ? (value.value === 'tuning' ? 'active' : 'inactive')
    : (value.value === 'off' ? 'inactive' : 'active') };
}

function telemetry(field: MeterField | undefined): DisplayTelemetry {
  const value = displayValue(field);
  return { ...value, relevant: field?.relevant ?? false, domain: field?.domain };
}

function txTelemetry(field: DisplayObservedMeterField | undefined, rfState: MeterRfState): DisplayTelemetry {
  return { ...telemetry(field), txDisplay: projectTxMeterDisplay(field, rfState) };
}

export function projectPeerSplitDisplay(view: RadioViewModel): PeerSplitDisplayModel {
  const singleAb = view.topologyId === '1/ab' && view.vfoScheme === 'ab';
  // Preserve the fixed A/B columns when a provider also reports absolute frequencies.
  const relative = singleAb && view.vfos.length > 0 && view.vfos.every((vfo) => vfo.slot.kind === 'relative');
  const main = receiverDisplay(view, 'MAIN', relative ? 'selected' : singleAb ? 'A' : undefined);
  const sub = singleAb ? receiverDisplay(view, 'MAIN', relative ? 'unselected' : 'B')
    : receiverDisplay(view, 'SUB');
  const receivers = [main, sub] as const;
  const activeReceiver = receivers.find((receiver) => receiver.activity === 'active') ?? null;
  const shared = view.radioWideIndicators;
  const rfState = shared?.rfState ?? view.meters?.rfState ?? 'unknown';
  const atu = shared?.atu ?? view.txAux?.atu;

  return {
    kind: 'peer-split',
    rfState,
    receivers,
    activeReceiver,
    top: {
      vox: displayIndicator(view.txAux?.vox),
      compressor: displayIndicator(view.txAux?.compressor),
      split: booleanIndicator(view.split),
      rit: displayIndicator(shared?.ritActive),
      tx: rfState === 'transmitting' ? { state: 'active' }
        : rfState === 'receiving' ? { state: 'inactive' } : { state: 'unknown' },
      tune: atuIndicator(atu, 'tune'),
      atu: atuIndicator(atu, 'atu'),
      antenna: displayValue(shared?.antenna),
    },
    offsets: {
      rit: offset(shared?.ritActive, shared?.ritOffset),
      xit: offset(shared?.xitActive, shared?.xitOffset),
      split: splitOffset(view, activeReceiver),
    },
    telemetry: {
      drainVoltage: telemetry(view.meters?.drainVoltage),
      drainCurrent: telemetry(view.meters?.drainCurrent),
      power: txTelemetry(view.meters?.power, view.meters?.rfState ?? 'unknown'),
      swr: txTelemetry(view.meters?.swr, view.meters?.rfState ?? 'unknown'),
      alc: txTelemetry(view.meters?.alc, view.meters?.rfState ?? 'unknown'),
      compression: telemetry(view.meters?.compression),
    },
  };
}
