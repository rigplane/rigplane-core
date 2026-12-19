import type {
  ActiveRx,
  AtuStatus,
  BooleanFact,
  DualActionBlockViewModel,
  ReceiverId,
  TxAuxField,
} from './radio-view-model';
import { usable } from '../primitives/control-instruments/control-instrument-behavior';
export type VfoOperationReceiver = Extract<ReceiverId, 'MAIN' | 'SUB'>;
export type VfoOperationIntent =
  | Readonly<{ kind: 'select-receiver'; receiver: VfoOperationReceiver }>
  | Readonly<{ kind: 'toggle-split' | 'toggle-dual-watch' }>
  | Readonly<{ kind: 'equalize' | 'swap' }>
  | Readonly<{ kind: 'toggle-tuner' | 'toggle-vox' | 'toggle-dial-lock' }>
  | Readonly<{ kind: 'toggle-vfo-memory' }>;

export type VfoOperationAvailability = Readonly<{
  structural: boolean;
  operational: boolean;
  reason: string | undefined;
  message?: TxAuxField<unknown>['availability']['message'];
}>;

export type VfoOperationCallbacks = Readonly<{
  onToggleSplit: (() => void) | undefined; onToggleDualWatch: (() => void) | undefined;
  onSelectMainReceiver: (() => void) | undefined; onSelectSubReceiver: (() => void) | undefined;
  onEqualizeVfos: (() => void) | undefined; onSwapVfos: (() => void) | undefined;
}>;

export type VfoOperationReasonText = Readonly<{
  receiverUnavailable: string; identityUnknown: string;
  splitUnknown: string; dualWatchUnknown: string;
}>;

/** Radio-function facts for the MOR-2509 bridge keys: the SAME view-model
 *  fields the TX panel reads (`radioWideIndicators.atu`/`dialLock`,
 *  `txAux.vox`), so two control points can never disagree. `undefined`
 *  means the profile does not carry the fact at all — the key is not
 *  drawn, never rendered disabled.
 *
 *  MOR-5872: `vfoMemory` is the V/M key, built by `vfoMemoryField` below
 *  from the tuning source the radio reports and handed over only for a
 *  radio that publishes `select_tuning_source`. A caller that knows neither
 *  (the capability-blind `VfoSurface` input) passes `undefined`, which
 *  draws no key. */
export type VfoRadioFunctionsInput = Readonly<{
  tuner: TxAuxField<AtuStatus> | undefined;
  vox: TxAuxField<boolean> | undefined;
  dialLock: TxAuxField<boolean> | undefined;
  vfoMemory: TxAuxField<boolean> | undefined;
  onToggleTuner: (() => void) | undefined;
  onToggleVox: (() => void) | undefined;
  onToggleDialLock: (() => void) | undefined;
  onToggleVfoMemory: (() => void) | undefined;
}>;

/**
 * MOR-5872 — the V/M key's fact from the tuning source the radio reports
 * (`ServerState.tuningSource`): `true` in the memory mode, `false` in the
 * VFO mode, and unknown for anything else — a radio that reports no source
 * (CI-V has no readback of it) or a value this client does not know. An
 * unknown source leaves the key present but not operational, the rule
 * `makeMemoryHandlers().onToggleTuningSource` follows before it sends. The
 * caller decides whether the radio has the switch at all: without the
 * `select_tuning_source` tag it hands over no field.
 */
export function vfoMemoryField(source: string | null | undefined): TxAuxField<boolean> {
  const known = source === 'vfo' || source === 'memory';
  const reading: BooleanFact = known
    ? { status: 'known', value: source === 'memory' } : { status: 'unknown' };
  return { reading, availability: { structural: true, operational: known } };
}

export type VfoOperationProjectionInput = Readonly<{
  hasVfoPair: boolean; hasDualReceiver: boolean; relativeIdentityUnknown: boolean;
  /** Capability gates (MOR-2509 review): a radio without the `split`
   *  (resp. `dual_watch`) capability renders no SPLIT (resp. DW) key at
   *  all — the caller reads them off the caps, the same one mechanism
   *  `hasDualReceiver` uses; defaults exist only on the capability-blind
   *  surface's own props. */
  hasSplit: boolean; hasDualWatch: boolean;
  activeReceiver: ActiveRx;
  split: BooleanFact; dualWatch: BooleanFact;
  actions: DualActionBlockViewModel | undefined;
  callbacks: VfoOperationCallbacks;
  reasons: VfoOperationReasonText;
  radioFunctions?: VfoRadioFunctionsInput;
}>;

export type VfoToggleOperation = Readonly<{
  kind: 'toggle';
  reading: BooleanFact;
  availability: VfoOperationAvailability;
}>;

export type VfoActionOperation = Readonly<{
  kind: 'action';
  availability: VfoOperationAvailability;
}>;

export type VfoReceiverOption = Readonly<{
  value: VfoOperationReceiver;
  availability: VfoOperationAvailability;
}>;

export type VfoReceiverChoiceOperation = Readonly<{
  kind: 'choice';
  reading: ActiveRx;
  availability: VfoOperationAvailability;
  options: readonly [VfoReceiverOption, VfoReceiverOption];
}>;

export type VfoRadioFunctionOperation = Readonly<{
  availability: VfoOperationAvailability;
  reading: BooleanFact | { status: 'known'; value: AtuStatus } | { status: 'unknown' };
}>;

export type VfoRadioFunctionsProjection = Readonly<{
  tuner: VfoRadioFunctionOperation;
  vox: VfoRadioFunctionOperation;
  dialLock: VfoRadioFunctionOperation;
  vfoMemory: VfoRadioFunctionOperation;
}>;

export type VfoOperationProjection = Readonly<{
  split: VfoToggleOperation; dualWatch: VfoToggleOperation;
  activeReceiver: VfoReceiverChoiceOperation;
  equalize: VfoActionOperation; swap: VfoActionOperation;
  radioFunctions: VfoRadioFunctionsProjection;
  groupReason: string | undefined;
}>;

const availability = (
  structural: boolean,
  operational: boolean,
  reason: string | undefined,
): VfoOperationAvailability => ({ structural, operational, reason });

function fallbackActions(input: VfoOperationProjectionInput): DualActionBlockViewModel {
  const absent = { structural: false, operational: false };
  return {
    main: absent, sub: absent,
    equalize: { structural: input.hasVfoPair, operational: input.callbacks.onEqualizeVfos !== undefined },
    swap: { structural: input.hasVfoPair, operational: input.callbacks.onSwapVfos !== undefined },
  };
}

export function projectVfoOperations(
  input: VfoOperationProjectionInput,
): VfoOperationProjection {
  const actions = input.actions ?? fallbackActions(input);
  const admitted = (
    action: keyof DualActionBlockViewModel,
    callback: (() => void) | undefined,
  ): VfoActionOperation => ({ kind: 'action', availability: availability(
    actions[action].structural, actions[action].operational && callback !== undefined, undefined,
  ) });
  const receiverOption = (
    value: VfoOperationReceiver,
    action: 'main' | 'sub',
    callback: (() => void) | undefined,
  ): VfoReceiverOption => ({
    value,
    availability: availability(
      actions[action].structural,
      actions[action].operational && callback !== undefined,
      actions[action].structural && !actions[action].operational
        ? input.reasons.receiverUnavailable
        : undefined,
    ),
  });
  const main = receiverOption('MAIN', 'main', input.callbacks.onSelectMainReceiver);
  const sub = receiverOption('SUB', 'sub', input.callbacks.onSelectSubReceiver);
  const functionOperation = (
    field: TxAuxField<AtuStatus> | TxAuxField<boolean> | undefined,
    callback: (() => void) | undefined,
  ): VfoRadioFunctionOperation => {
    const structural = field !== undefined && field.availability.structural;
    return {
      availability: {
        ...availability(structural, usable<AtuStatus | boolean>(field) && callback !== undefined, undefined),
        ...(structural && !usable<AtuStatus | boolean>(field) && field?.availability.message
          ? { message: field.availability.message } : {}),
      },
      reading: field === undefined ? { status: 'unknown' } : field.reading,
    };
  };
  const functions = input.radioFunctions;
  const splitUnknown = input.split.status === 'unknown';
  const dualWatchUnknown = input.dualWatch.status === 'unknown';
  return {
    split: {
      kind: 'toggle',
      reading: input.split,
      availability: availability(
        input.hasSplit,
        input.hasSplit && !splitUnknown,
        splitUnknown ? input.reasons.splitUnknown : undefined,
      ),
    },
    dualWatch: {
      kind: 'toggle',
      reading: input.dualWatch,
      availability: availability(
        input.hasDualWatch && input.hasDualReceiver,
        input.hasDualWatch && input.hasDualReceiver && !dualWatchUnknown,
        dualWatchUnknown ? input.reasons.dualWatchUnknown : undefined,
      ),
    },
    activeReceiver: {
      kind: 'choice',
      reading: input.activeReceiver,
      availability: availability(
        main.availability.structural || sub.availability.structural,
        (main.availability.structural && main.availability.operational)
          || (sub.availability.structural && sub.availability.operational),
        undefined,
      ),
      options: [main, sub],
    },
    equalize: admitted('equalize', input.callbacks.onEqualizeVfos),
    swap: admitted('swap', input.callbacks.onSwapVfos),
    radioFunctions: {
      tuner: functionOperation(functions?.tuner, functions?.onToggleTuner),
      vox: functionOperation(functions?.vox, functions?.onToggleVox),
      dialLock: functionOperation(functions?.dialLock, functions?.onToggleDialLock),
      vfoMemory: functionOperation(functions?.vfoMemory, functions?.onToggleVfoMemory),
    },
    groupReason: input.relativeIdentityUnknown ? input.reasons.identityUnknown : undefined,
  };
}

export function invokeVfoOperation(
  readCurrent: () => VfoOperationProjectionInput,
  intent: VfoOperationIntent,
): void {
  const input = readCurrent();
  const projected = projectVfoOperations(input);
  let current: VfoOperationAvailability;
  let callback: (() => void) | undefined;

  switch (intent.kind) {
    case 'select-receiver': {
      const index = intent.receiver === 'MAIN' ? 0 : 1;
      current = projected.activeReceiver.options[index].availability;
      callback = intent.receiver === 'MAIN'
        ? input.callbacks.onSelectMainReceiver
        : input.callbacks.onSelectSubReceiver;
      break;
    }
    case 'toggle-split':
      current = projected.split.availability;
      callback = input.callbacks.onToggleSplit;
      break;
    case 'toggle-dual-watch':
      current = projected.dualWatch.availability;
      callback = input.callbacks.onToggleDualWatch;
      break;
    case 'equalize':
      current = projected.equalize.availability;
      callback = input.callbacks.onEqualizeVfos;
      break;
    case 'swap':
      current = projected.swap.availability;
      callback = input.callbacks.onSwapVfos;
      break;
    case 'toggle-tuner':
      current = projected.radioFunctions.tuner.availability;
      callback = input.radioFunctions?.onToggleTuner;
      break;
    case 'toggle-vox':
      current = projected.radioFunctions.vox.availability;
      callback = input.radioFunctions?.onToggleVox;
      break;
    case 'toggle-dial-lock':
      current = projected.radioFunctions.dialLock.availability;
      callback = input.radioFunctions?.onToggleDialLock;
      break;
    case 'toggle-vfo-memory':
      current = projected.radioFunctions.vfoMemory.availability;
      callback = input.radioFunctions?.onToggleVfoMemory;
      break;
  }

  if (current.structural && current.operational) callback?.();
}
