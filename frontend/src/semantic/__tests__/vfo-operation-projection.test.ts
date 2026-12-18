import { describe, expect, it, vi } from 'vitest';
import type { AtuStatus, DualActionBlockViewModel, TxAuxField } from '../radio-view-model';
import {
  invokeVfoOperation,
  projectVfoOperations,
  vfoMemoryField,
  type VfoOperationCallbacks,
  type VfoOperationIntent,
  type VfoOperationProjectionInput,
  type VfoRadioFunctionsInput,
} from '../vfo-operation-projection';

const REASONS = {
  receiverUnavailable: 'receiver unavailable',
  identityUnknown: 'identity unknown',
  splitUnknown: 'split unknown',
  dualWatchUnknown: 'dual watch unknown',
} as const;

const noCallbacks = (): VfoOperationCallbacks => ({
  onToggleSplit: undefined,
  onToggleDualWatch: undefined,
  onSelectMainReceiver: undefined,
  onSelectSubReceiver: undefined,
  onEqualizeVfos: undefined,
  onSwapVfos: undefined,
});

const spyCallbacks = () => ({
  onToggleSplit: vi.fn(), onToggleDualWatch: vi.fn(),
  onSelectMainReceiver: vi.fn(), onSelectSubReceiver: vi.fn(),
  onEqualizeVfos: vi.fn(), onSwapVfos: vi.fn(),
}) satisfies VfoOperationCallbacks;

const availableActions = (): DualActionBlockViewModel => ({
  main: { structural: true, operational: true },
  sub: { structural: true, operational: true },
  equalize: { structural: true, operational: true },
  swap: { structural: true, operational: true },
});

function input(
  changes: Partial<Omit<VfoOperationProjectionInput, 'callbacks'>> & {
    callbacks?: Partial<VfoOperationCallbacks>;
  } = {},
): VfoOperationProjectionInput {
  return {
    hasVfoPair: true,
    hasDualReceiver: true,
    hasSplit: true,
    hasDualWatch: true,
    relativeIdentityUnknown: false,
    activeReceiver: { status: 'known', receiver: 'MAIN' },
    split: { status: 'known', value: false },
    dualWatch: { status: 'known', value: false },
    actions: availableActions(),
    reasons: REASONS,
    ...changes,
    callbacks: { ...noCallbacks(), ...changes.callbacks },
  };
}

describe('projectVfoOperations', () => {
  it('keeps the exact five named operation groups and excludes unrelated mechanisms', () => {
    const projected = projectVfoOperations(input());
    expect(Object.keys(projected)).toEqual([
      'split', 'dualWatch', 'activeReceiver', 'equalize', 'swap',
      'radioFunctions', 'groupReason',
    ]);
    for (const key of ['digest', 'frequency', 'slot', 'ptt', 'tune', 'context', 'lease', 'feedback']) {
      expect(projected).not.toHaveProperty(key);
    }
    expect(projected.activeReceiver.options.map(({ value }) => value)).toEqual(['MAIN', 'SUB']);
  });

  it('preserves the no-action-block fallback without making receiver actions live', () => {
    const projected = projectVfoOperations(input({
      actions: undefined,
      callbacks: { onEqualizeVfos: vi.fn(), onSwapVfos: vi.fn() },
    }));
    expect(projected.equalize.availability).toMatchObject({ structural: true, operational: true });
    expect(projected.swap.availability).toMatchObject({ structural: true, operational: true });
    expect(projected.activeReceiver.availability).toMatchObject({ structural: false, operational: false });
  });

  it('keeps unknown facts honest and reports unresolved identity at group level', () => {
    const callbacks = spyCallbacks();
    const projected = projectVfoOperations(input({
      relativeIdentityUnknown: true,
      activeReceiver: { status: 'unknown' },
      split: { status: 'unknown' },
      dualWatch: { status: 'unknown' },
      callbacks,
    }));
    expect(projected.split).toMatchObject({
      reading: { status: 'unknown' },
      availability: { structural: true, operational: false, reason: REASONS.splitUnknown },
    });
    expect(projected.dualWatch.availability).toMatchObject({ operational: false, reason: REASONS.dualWatchUnknown });
    expect(projected.equalize.availability.operational).toBe(true);
    expect(projected.swap.availability.operational).toBe(true);
    expect(projected.groupReason).toBe(REASONS.identityUnknown);
    expect(projected.activeReceiver.reading).toEqual({ status: 'unknown' });
    expect(projected.activeReceiver.availability.operational).toBe(true);
  });

  it.each([
    ['split capability absent', { hasSplit: false }, 'split', 'onToggleSplit', { kind: 'toggle-split' }],
    ['dual_watch capability absent', { hasDualWatch: false }, 'dualWatch', 'onToggleDualWatch', { kind: 'toggle-dual-watch' }],
  ] as const)('renders no key and rejects invocation when the %s', (_name, change, field, callbackName, intent) => {
    const callbacks = spyCallbacks();
    const projected = projectVfoOperations(input({ ...change, callbacks }));
    expect(projected[field].availability).toMatchObject({ structural: false, operational: false });
    invokeVfoOperation(() => input({ ...change, callbacks }), intent);
    expect(callbacks[callbackName]).not.toHaveBeenCalled();
  });

  it('keeps option reasons source-owned and callback absence reasonless', () => {
    const actions = availableActions();
    actions.main = { structural: true, operational: false };
    const projected = projectVfoOperations(input({
      actions,
      callbacks: { onSelectMainReceiver: vi.fn() },
    }));
    expect(projected.activeReceiver.options[0].availability).toEqual({
      structural: true, operational: false, reason: REASONS.receiverUnavailable,
    });
    expect(projected.activeReceiver.options[1].availability).toEqual({
      structural: true, operational: false, reason: undefined,
    });
  });

  it('preserves accepted toggle DOM admission when callbacks are absent', () => {
    const projected = projectVfoOperations(input({ callbacks: {} }));
    expect(projected.split.availability.operational).toBe(true);
    expect(projected.dualWatch.availability.operational).toBe(true);
  });
});

describe('invokeVfoOperation', () => {
  it('maps all six intents one-to-one', () => {
    const callbacks = spyCallbacks();
    const cases: readonly [VfoOperationIntent, keyof VfoOperationCallbacks][] = [
      [{ kind: 'toggle-split' }, 'onToggleSplit'],
      [{ kind: 'toggle-dual-watch' }, 'onToggleDualWatch'],
      [{ kind: 'select-receiver', receiver: 'MAIN' }, 'onSelectMainReceiver'],
      [{ kind: 'select-receiver', receiver: 'SUB' }, 'onSelectSubReceiver'],
      [{ kind: 'equalize' }, 'onEqualizeVfos'],
      [{ kind: 'swap' }, 'onSwapVfos'],
    ];
    const current = input({ callbacks });

    for (const [intent, expected] of cases) {
      Object.values(callbacks).forEach((callback) => callback.mockClear());
      invokeVfoOperation(() => current, intent);
      for (const [name, callback] of Object.entries(callbacks)) {
        expect(callback, `${intent.kind} -> ${name}`).toHaveBeenCalledTimes(name === expected ? 1 : 0);
      }
    }
  });

  type GateChange = Partial<Pick<VfoOperationProjectionInput,
    'split' | 'dualWatch' | 'hasDualReceiver'>> & {
      action?: keyof DualActionBlockViewModel; structural?: boolean; operational?: boolean;
    };
  const rejected: readonly [string, VfoOperationIntent, keyof VfoOperationCallbacks, GateChange][] = [
    ['split unknown', { kind: 'toggle-split' }, 'onToggleSplit', { split: { status: 'unknown' } }],
    ['dual absent', { kind: 'toggle-dual-watch' }, 'onToggleDualWatch', { hasDualReceiver: false }],
    ['MAIN absent', { kind: 'select-receiver', receiver: 'MAIN' }, 'onSelectMainReceiver', { action: 'main', structural: false }],
    ['SUB disabled', { kind: 'select-receiver', receiver: 'SUB' }, 'onSelectSubReceiver', { action: 'sub', operational: false }],
    ['equalize absent', { kind: 'equalize' }, 'onEqualizeVfos', { action: 'equalize', structural: false }],
    ['swap disabled', { kind: 'swap' }, 'onSwapVfos', { action: 'swap', operational: false }],
  ];
  it.each(rejected)('rejects %s even when invocation is forced', (_name, intent, callbackName, change) => {
    const callback = vi.fn();
    const actions = availableActions();
    if (change.action !== undefined) actions[change.action] = {
      structural: change.structural ?? true,
      operational: change.operational ?? true,
    };
    const current = input({
      actions,
      ...('split' in change ? { split: change.split } : {}),
      ...('dualWatch' in change ? { dualWatch: change.dualWatch } : {}),
      ...('hasDualReceiver' in change ? { hasDualReceiver: change.hasDualReceiver } : {}),
      callbacks: { [callbackName]: callback },
    });
    invokeVfoOperation(() => current, intent);
    expect(callback).not.toHaveBeenCalled();
  });

  it('reads current input exactly once and uses only the replacement callback', () => {
    const stale = vi.fn();
    const replacement = vi.fn();
    let current = input({ callbacks: { onEqualizeVfos: stale } });
    expect(projectVfoOperations(current).equalize.availability.operational).toBe(true);
    current = input({ callbacks: { onEqualizeVfos: replacement } });
    let reads = 0;
    invokeVfoOperation(() => { reads += 1; return current; }, { kind: 'equalize' });
    expect(reads).toBe(1);
    expect(stale).not.toHaveBeenCalled();
    expect(replacement).toHaveBeenCalledOnce();

    const actions = availableActions();
    actions.equalize = { structural: true, operational: false };
    current = input({ actions, callbacks: { onEqualizeVfos: replacement } });
    invokeVfoOperation(() => current, { kind: 'equalize' });
    expect(replacement).toHaveBeenCalledOnce();
    current = input({ callbacks: { onEqualizeVfos: undefined } });
    invokeVfoOperation(() => current, { kind: 'equalize' });
    expect(replacement).toHaveBeenCalledOnce();
  });
});

/** MOR-2509 bridge radio functions — the facts are the same view-model
 * fields the TX aux surface reads; availability mirrors the MOR-977 gate. */
const knownField = <T>(value: T): TxAuxField<T> => ({
  reading: { status: 'known', value },
  availability: { structural: true, operational: true },
});
const unknownField = <T>(): TxAuxField<T> => ({
  reading: { status: 'unknown' },
  availability: { structural: true, operational: true },
});
const structuralOnlyField = <T>(value: T): TxAuxField<T> => ({
  reading: { status: 'known', value },
  availability: { structural: true, operational: false },
});

const functionSpies = () => ({
  onToggleTuner: vi.fn(), onToggleVox: vi.fn(), onToggleDialLock: vi.fn(),
  onToggleVfoMemory: vi.fn(),
});
type FunctionSpies = ReturnType<typeof functionSpies>;

const functionsInput = (
  facts: Partial<VfoRadioFunctionsInput>,
  callbacks: FunctionSpies,
): VfoRadioFunctionsInput => ({
  tuner: undefined, vox: undefined, dialLock: undefined, vfoMemory: undefined,
  ...facts,
  onToggleTuner: callbacks.onToggleTuner,
  onToggleVox: callbacks.onToggleVox,
  onToggleDialLock: callbacks.onToggleDialLock,
  onToggleVfoMemory: callbacks.onToggleVfoMemory,
});

describe('radioFunctions projection (MOR-2509 bridge)', () => {
  it('without the group every function is structurally absent and inert', () => {
    const projected = projectVfoOperations(input());
    expect(projected.radioFunctions.tuner.availability).toMatchObject({ structural: false });
    expect(projected.radioFunctions.vox.availability).toMatchObject({ structural: false });
    expect(projected.radioFunctions.dialLock.availability).toMatchObject({ structural: false });
    expect(projected.radioFunctions.vfoMemory.availability).toMatchObject({ structural: false });
  });

  it('a known reading with a callback is structural and operational', () => {
    const spies = functionSpies();
    const projected = projectVfoOperations(input({
      radioFunctions: functionsInput({
        tuner: knownField('on'), vox: knownField(true), dialLock: knownField(false),
      }, spies),
    }));
    expect(projected.radioFunctions.tuner).toMatchObject({
      availability: { structural: true, operational: true },
      reading: { status: 'known', value: 'on' },
    });
    expect(projected.radioFunctions.vox.availability).toMatchObject({
      structural: true, operational: true,
    });
    expect(projected.radioFunctions.dialLock.availability).toMatchObject({
      structural: true, operational: true,
    });
  });

  it.each([
    ['tuner', 'onToggleTuner'],
    ['vox', 'onToggleVox'],
    ['dialLock', 'onToggleDialLock'],
  ] as const)('an unknown %s reading is present but not operational', (field, callbackName) => {
    const spies = functionSpies();
    const unknown = { tuner: unknownField<'on'>(), vox: unknownField<boolean>(), dialLock: unknownField<boolean>() };
    const projected = projectVfoOperations(input({
      radioFunctions: functionsInput(unknown, spies),
    }));
    expect(projected.radioFunctions[field].availability).toMatchObject({
      structural: true, operational: false,
    });
    invokeVfoOperation(() => input({ radioFunctions: functionsInput(unknown, spies) }), {
      kind: `toggle-${field === 'tuner' ? 'tuner' : field === 'vox' ? 'vox' : 'dial-lock'}`,
    } as VfoOperationIntent);
    expect(spies[callbackName]).not.toHaveBeenCalled();
  });

  it.each([
    ['tuner', 'onToggleTuner', { kind: 'toggle-tuner' }],
    ['vox', 'onToggleVox', { kind: 'toggle-vox' }],
    ['dialLock', 'onToggleDialLock', { kind: 'toggle-dial-lock' }],
    ['vfoMemory', 'onToggleVfoMemory', { kind: 'toggle-vfo-memory' }],
  ] as const)('invoking toggle on a known %s fires exactly its callback', (field, callbackName, intent) => {
    const spies = functionSpies();
    const known: VfoRadioFunctionsInput = {
      tuner: knownField<AtuStatus>('off'),
      vox: knownField<boolean>(false),
      dialLock: knownField<boolean>(false),
      vfoMemory: knownField<boolean>(false),
      onToggleTuner: spies.onToggleTuner,
      onToggleVox: spies.onToggleVox,
      onToggleDialLock: spies.onToggleDialLock,
      onToggleVfoMemory: spies.onToggleVfoMemory,
    };
    const current = input({ radioFunctions: known });
    invokeVfoOperation(() => current, intent);
    expect(spies[callbackName]).toHaveBeenCalledOnce();
    for (const [name, callback] of Object.entries(spies)) {
      if (name !== callbackName) expect(callback).not.toHaveBeenCalled();
    }
    void field;
  });

  it('a structurally absent field is not operational even with a callback', () => {
    const spies = functionSpies();
    const projected = projectVfoOperations(input({
      radioFunctions: functionsInput({
        tuner: structuralOnlyField('off'), vox: knownField(true), dialLock: undefined,
      }, spies),
    }));
    expect(projected.radioFunctions.tuner.availability).toMatchObject({
      structural: true, operational: false,
    });
    expect(projected.radioFunctions.dialLock.availability).toMatchObject({ structural: false });
  });

  // MOR-2704 G6: the function-operation gate is the shared `usable` — a
  // field that is read (known reading) but not operational is reported not
  // operational and never dispatches.
  it('a read but not operational vox is not operational and does not dispatch', () => {
    const spies = functionSpies();
    const projected = projectVfoOperations(input({
      radioFunctions: functionsInput({ vox: structuralOnlyField(true), tuner: undefined, dialLock: undefined }, spies),
    }));
    expect(projected.radioFunctions.vox).toMatchObject({
      availability: { structural: true, operational: false },
      reading: { status: 'known', value: true },
    });
    invokeVfoOperation(() => input({
      radioFunctions: functionsInput({ vox: structuralOnlyField(true), tuner: undefined, dialLock: undefined }, spies),
    }), { kind: 'toggle-vox' });
    expect(spies.onToggleVox).not.toHaveBeenCalled();
  });
});

/** MOR-5872 — the V/M key, one more bridge function of the MOR-2509 kind.
 * Whether the radio has the switch at all is the caller's gate (the
 * `select_tuning_source` tag decides whether a field is handed over at all);
 * these tests pin the fact the key draws from and the gate the projection
 * applies to it. */
describe('the V/M key (MOR-5872)', () => {
  it.each([
    ['memory', { status: 'known', value: true }],
    ['vfo', { status: 'known', value: false }],
  ] as const)('reads a reported %s source as the lit memory state or the plain VFO state', (source, reading) => {
    expect(vfoMemoryField(source)).toEqual({
      reading, availability: { structural: true, operational: true },
    });
  });

  it.each([
    ['an unreported source', null],
    ['an absent leaf', undefined],
    ['a source this client does not know', 'satellite'],
  ] as const)('reads %s as unknown and not operational', (_case, source) => {
    expect(vfoMemoryField(source)).toEqual({
      reading: { status: 'unknown' }, availability: { structural: true, operational: false },
    });
  });

  it('draws no key when the caller hands over no fact, whatever the callback', () => {
    const spies = functionSpies();
    const current = () => input({ radioFunctions: functionsInput({}, spies) });
    expect(projectVfoOperations(current()).radioFunctions.vfoMemory).toMatchObject({
      availability: { structural: false, operational: false },
      reading: { status: 'unknown' },
    });
    invokeVfoOperation(current, { kind: 'toggle-vfo-memory' });
    expect(spies.onToggleVfoMemory).not.toHaveBeenCalled();
  });

  it('is lit in the memory mode and plain in the VFO mode', () => {
    const project = (source: string) => projectVfoOperations(input({
      radioFunctions: functionsInput({ vfoMemory: vfoMemoryField(source) }, functionSpies()),
    })).radioFunctions.vfoMemory;
    expect(project('memory')).toMatchObject({
      availability: { structural: true, operational: true },
      reading: { status: 'known', value: true },
    });
    expect(project('vfo')).toMatchObject({
      availability: { structural: true, operational: true },
      reading: { status: 'known', value: false },
    });
  });

  it('stays present but not operational, and never dispatches, while the tuning source is unknown', () => {
    const spies = functionSpies();
    const current = () => input({
      radioFunctions: functionsInput({ vfoMemory: vfoMemoryField(null) }, spies),
    });
    expect(projectVfoOperations(current()).radioFunctions.vfoMemory.availability).toMatchObject({
      structural: true, operational: false,
    });
    invokeVfoOperation(current, { kind: 'toggle-vfo-memory' });
    expect(spies.onToggleVfoMemory).not.toHaveBeenCalled();
  });

  it('stays present but not operational without a callback', () => {
    const functions = functionsInput({ vfoMemory: vfoMemoryField('vfo') }, functionSpies());
    const projected = projectVfoOperations(input({
      radioFunctions: { ...functions, onToggleVfoMemory: undefined },
    }));
    expect(projected.radioFunctions.vfoMemory.availability).toMatchObject({
      structural: true, operational: false,
    });
  });
});
