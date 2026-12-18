/**
 * ISOLATED POOL (MOR-1272 naming convention): module-scopes a `vi.mock` of
 * `$lib/transport/ws-client` (its `sendCommand` only) and drives the REAL
 * radio, capabilities and command-lifecycle stores.
 *
 * MOR-5860: in memory mode a relative tuning gesture (arrows, step keys,
 * wheel ticks) steps the memory channel instead of sending a frequency the
 * radio refuses. Every such gesture goes through the VFO step paths of
 * `makeVfoHandlers`, so they are exercised here the way their call sites
 * call them:
 *   - `onFreqChange(freq, receiver, 'step')`: the phone layout's arrows
 *     (`MobileRadioLayout.svelte: tuneBy`), the media keys
 *     (`lib/media/media-session.ts: tuneStep`), the keyboard `tune` action
 *     and the spectrum wheel (`SpectrumPanel.svelte: handleWheel`);
 *   - `onMainFreqChange` / `onSubFreqChange`: the frequency display's digit
 *     arrows and wheel (`SemanticRadioSurfaces.svelte: tuneFrequency`).
 *
 * The radio facts come from the state-wire goldens, which
 * `scripts/gen_state_wire_goldens.py` builds from the real server over the
 * shipped profiles and `tests/test_memory_capability.py` keeps equal to
 * what `/api/v1/capabilities` serves: the FTX-1 (channels 1-99) and the
 * IC-7610 (channels 1-101) are the two ranges stepped here.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import enUS from '$lib/i18n/locales/en-US.json';
import { validateCapabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import goldens from '$lib/transport/__tests__/fixtures/state-wire-goldens.json';

vi.mock('$lib/transport/ws-client', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/transport/ws-client')>(),
  sendCommand: vi.fn(() => true),
}));

import { onMessage, sendCommand } from '$lib/transport/ws-client';
import { setCapabilities, clearCapabilities } from '$lib/stores/capabilities.svelte';
import { resetRadioState, setRadioState } from '$lib/stores/radio.svelte';
import { resetCommandLifecycle } from '$lib/stores/commands.svelte';
import { dispatchKeyboardRadioAction, makeVfoHandlers, resetMemoryStepForTests } from '../panel-commands';
import { resetSharedTuningAccumulatorForTests } from '../tuning-accumulator';

type GoldenModel = 'FTX-1' | 'IC-7610' | 'IC-705' | 'IC-9700' | 'TX-500';
type Model = Exclude<GoldenModel, 'TX-500'>;
interface GoldenEntry {
  capabilities: Record<string, unknown>;
  allObserved: { data: ServerState };
}
const byModel = goldens as unknown as Record<GoldenModel, GoldenEntry>;
type GoldenCaps = GoldenEntry['capabilities'];

/** The confirmed frequency every golden's MAIN receiver is observed on. */
const FREQ = 1_825_000;
const STEP = 1_000;

const notices: Array<Record<string, unknown>> = [];
// The real notification bus: a refusal the operator never sees is no refusal.
onMessage((message) => {
  if (message.type === 'notification') notices.push(message as unknown as Record<string, unknown>);
});

/** The golden radio on `model`, with `facts` laid over its observed state. */
function useRadio(
  model: Model, facts: Partial<ServerState>, capabilities: GoldenCaps = byModel[model].capabilities,
): void {
  resetRadioState();
  resetCommandLifecycle();
  resetSharedTuningAccumulatorForTests();
  resetMemoryStepForTests();
  // Capabilities or a state the stores refuse would leave the previous
  // test's radio in place and make every expectation below vacuous.
  expect(setCapabilities(validateCapabilities(capabilities))).toBe(true);
  expect(setRadioState({ ...byModel[model].allObserved.data, ...facts })).toBe(true);
}

function sent(): Array<[string, Record<string, unknown>]> {
  return vi.mocked(sendCommand).mock.calls.map(
    ([name, params]): [string, Record<string, unknown>] => [name, params ?? {}],
  );
}

function stepUp(): void {
  makeVfoHandlers().onFreqChange(FREQ + STEP, 0, 'step');
}

beforeEach(() => {
  vi.mocked(sendCommand).mockClear();
  notices.length = 0;
});

afterEach(() => {
  vi.useRealTimers();
  clearCapabilities();
  resetCommandLifecycle();
  resetSharedTuningAccumulatorForTests();
});

describe('MOR-5860 — in memory mode a relative gesture steps the memory channel', () => {
  type Step = [channel: number, direction: 1 | -1, expected: number];
  const ftx1Steps: Step[] = [
    [7, 1, 8],
    [7, -1, 6],
    [98, 1, 99],
    [2, -1, 1],
    // The FTX-1's list is 1-99 (rigs/ftx1.toml): it is a ring.
    [99, 1, 1],
    [1, -1, 99],
  ];
  it.each(ftx1Steps)('FTX-1: channel %i, step %i recalls channel %i and sends no frequency', (channel, direction, expected) => {
    useRadio('FTX-1', { memoryChannel: channel });
    makeVfoHandlers().onFreqChange(FREQ + direction * STEP, 0, 'step');
    expect(sent()).toEqual([['set_memory_mode', { channel: expected, group: 0 }]]);
    expect(notices).toEqual([]);
  });

  const ic7610Steps: Step[] = [
    [99, 1, 100],
    [100, 1, 101],
    // The IC-7610's list runs to 101 (rigs/ic7610.toml): 99 is not its end.
    [101, 1, 1],
    [1, -1, 101],
  ];
  it.each(ic7610Steps)('IC-7610: channel %i, step %i recalls channel %i', (channel, direction, expected) => {
    // No Icom CI-V backend reports the memory mode today (MOR-5861); this
    // is the state a radio that reports it publishes.
    useRadio('IC-7610', { tuningSource: 'memory', memoryChannel: channel });
    makeVfoHandlers().onFreqChange(FREQ + direction * STEP, 0, 'step');
    expect(sent()).toEqual([['set_memory_mode', { channel: expected, group: 0 }]]);
    expect(notices).toEqual([]);
  });

  const gestures: Array<[site: string, run: () => void]> = [
    ['onFreqChange(…, "step") — phone arrows, media keys, keyboard, spectrum wheel', () => stepUp()],
    ['onMainFreqChange — the MAIN frequency display digits', () => { makeVfoHandlers().onMainFreqChange(FREQ + STEP); }],
    ['the keyboard "tune" action', () => { dispatchKeyboardRadioAction({ action: 'tune', params: { direction: 'up' } }); }],
  ];
  it.each(gestures)('%s recalls the next channel and sends no frequency', (_site, run) => {
    useRadio('FTX-1', { memoryChannel: 7 });
    run();
    expect(sent()).toEqual([['set_memory_mode', { channel: 8, group: 0 }]]);
    expect(notices).toEqual([]);
  });

  function stepDown(): void {
    makeVfoHandlers().onFreqChange(FREQ - STEP, 0, 'step');
  }
  const recall = (channel: number): [string, Record<string, unknown>] =>
    ['set_memory_mode', { channel, group: 0 }];

  it('two taps before the radio reads the channel back step twice (7 → 8 → 9), not to 8 twice', () => {
    useRadio('FTX-1', { memoryChannel: 7 });
    stepUp();
    stepUp();
    expect(sent()).toEqual([recall(8), recall(9)]);
  });

  it('an up tap and a down tap before the readback end on the first channel (7 → 8 → 7)', () => {
    useRadio('FTX-1', { memoryChannel: 7 });
    stepUp();
    stepDown();
    expect(sent()).toEqual([recall(8), recall(7)]);
  });

  it('a readback that reached the target is the new start: 7 → 8, readback 8, then 9', () => {
    useRadio('FTX-1', { memoryChannel: 7 });
    stepUp();
    // The poll answers: the state store takes a fresh observation (the pending target is not reset).
    resetRadioState();
    expect(setRadioState({ ...byModel['FTX-1'].allObserved.data, memoryChannel: 8 })).toBe(true);
    stepUp();
    expect(sent()).toEqual([recall(8), recall(9)]);
  });

  it('a channel chosen elsewhere ends the burst: 7 → 8, readback 8, Memory list recalls 12, then Up gives 13', () => {
    useRadio('FTX-1', { memoryChannel: 7 });
    stepUp();
    resetRadioState();
    expect(setRadioState({ ...byModel['FTX-1'].allObserved.data, memoryChannel: 8 })).toBe(true);
    resetRadioState();
    expect(setRadioState({ ...byModel['FTX-1'].allObserved.data, memoryChannel: 12 })).toBe(true);
    stepUp();
    expect(sent()).toEqual([recall(8), recall(13)]);
  });

  it('a burst of three taps tolerates a readback of an intermediate channel: 7 → 8 → 9, readback 8, then 10', () => {
    useRadio('FTX-1', { memoryChannel: 7 });
    stepUp();
    stepUp();
    resetRadioState();
    expect(setRadioState({ ...byModel['FTX-1'].allObserved.data, memoryChannel: 8 })).toBe(true);
    stepUp();
    expect(sent()).toEqual([recall(8), recall(9), recall(10)]);
  });

  it('a target the radio never reached expires: a tap after the window starts from the read channel again', () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-12-18T10:00:00Z'));
    useRadio('FTX-1', { memoryChannel: 7 });
    stepUp();
    vi.setSystemTime(new Date('2026-12-18T10:00:03Z'));
    stepUp();
    expect(sent()).toEqual([recall(8), recall(8)]);
  });

  it('onSubFreqChange — the SUB frequency display digits — stays a SUB frequency step while MAIN is in memory mode', () => {
    // SUB is addressable only where the radio reports dual_rx, which the
    // golden's no-radio capabilities body does not carry.
    const { capabilities, ...rest } = byModel['FTX-1'].capabilities;
    useRadio('FTX-1', { memoryChannel: 7 }, {
      ...rest,
      capabilities: [...(capabilities as string[]), 'dual_rx'],
    });
    makeVfoHandlers().onSubFreqChange(FREQ + STEP);
    expect(sent()).toEqual([['set_freq', { freq: FREQ + STEP, receiver: 1 }]]);
    expect(notices).toEqual([]);
  });

  type NotMemory = [tuningSource: string | null | undefined, channel: number | null | undefined];
  const notMemory: NotMemory[] = [
    ['vfo', 7],
    ['vfo', null],
    [null, null],
    [undefined, undefined],
  ];
  it.each(notMemory)('tuningSource %s with channel %s: the gesture is the frequency step it always was', (tuningSource, memoryChannel) => {
    useRadio('FTX-1', { tuningSource, memoryChannel });
    stepUp();
    expect(sent()).toEqual([['set_freq', { freq: FREQ + STEP, receiver: 0 }]]);
    expect(notices).toEqual([]);
  });

  it.each([null, undefined])('memory mode without a reported channel (%s): nothing is sent and the operator is told', (memoryChannel) => {
    useRadio('FTX-1', { memoryChannel });
    stepUp();
    expect(sent()).toEqual([]);
    expect(notices).toEqual([{
      type: 'notification', level: 'warning', code: 'memoryChannelUnknown', category: 'command',
      message: enUS['core.toast.memoryChannelUnknown'],
    }]);
  });

  it('IC-9700 in memory mode (its profile declares no recall): nothing is sent and the operator is told', () => {
    useRadio('IC-9700', { tuningSource: 'memory', memoryChannel: 7 });
    stepUp();
    expect(sent()).toEqual([]);
    expect(notices).toEqual([{
      type: 'notification', level: 'warning', code: 'memoryStepUnsupported', category: 'command',
      message: enUS['core.toast.memoryStepUnsupported'],
    }]);
  });

  it('IC-705 in memory mode (channels addressed by group and channel, and the group is not in the state): nothing is sent and the operator is told', () => {
    useRadio('IC-705', { tuningSource: 'memory', memoryChannel: 7 });
    stepUp();
    expect(sent()).toEqual([]);
    expect(notices).toEqual([expect.objectContaining({ level: 'warning', code: 'memoryStepUnsupported' })]);
  });

  it('an older server that publishes no memory section: nothing is sent and the operator is told', () => {
    const { memory: _unpublished, ...older } = byModel['FTX-1'].capabilities;
    useRadio('FTX-1', { memoryChannel: 7 }, older);
    stepUp();
    expect(sent()).toEqual([]);
    expect(notices).toEqual([expect.objectContaining({ level: 'warning', code: 'memoryStepUnsupported' })]);
  });
});

describe('MOR-5860 — the capabilities contract carries the profile [memory] section', () => {
  const served: Array<[model: Model, expected: unknown]> = [
    ['FTX-1', { addressing: 'channel', firstGroup: 0, lastGroup: 0, firstChannel: 1, lastChannel: 99, recall: true }],
    ['IC-7610', { addressing: 'channel', firstGroup: 0, lastGroup: 0, firstChannel: 1, lastChannel: 101, recall: true }],
    ['IC-705', { addressing: 'group_channel', firstGroup: 0, lastGroup: 99, firstChannel: 0, lastChannel: 99, recall: true }],
    ['IC-9700', { addressing: 'band_channel', firstGroup: 1, lastGroup: 3, firstChannel: 1, lastChannel: 99, recall: false }],
  ];
  it.each(served)('%s: the served goldens publish %o', (model, expected) => {
    expect(validateCapabilities(byModel[model].capabilities).memory).toEqual(expected);
  });

  it('a profile without the section publishes none', () => {
    expect(byModel['TX-500'].capabilities).not.toHaveProperty('memory');
    expect(validateCapabilities(byModel['TX-500'].capabilities).memory).toBeUndefined();
  });

  const malformed: Array<[memory: unknown, message: RegExp]> = [
    [{ addressing: 'channel', firstGroup: 0, lastGroup: 0, firstChannel: 1, lastChannel: 99 }, /\$\.memory\.recall/],
    [{ addressing: 'list', firstGroup: 0, lastGroup: 0, firstChannel: 1, lastChannel: 99, recall: true }, /\$\.memory\.addressing/],
    [{ addressing: 'channel', firstGroup: 0, lastGroup: 0, firstChannel: -1, lastChannel: 99, recall: true }, /\$\.memory\.firstChannel/],
    [{ addressing: 'channel', firstGroup: 0, lastGroup: 0, firstChannel: 100, lastChannel: 99, recall: true }, /\$\.memory\.firstChannel/],
    [{ addressing: 'channel', firstGroup: 1, lastGroup: 0, firstChannel: 1, lastChannel: 99, recall: true }, /\$\.memory\.firstGroup/],
    [{ addressing: 'channel', firstGroup: 0, lastGroup: 0, firstChannel: 1, lastChannel: 99, recall: 'yes' }, /\$\.memory\.recall/],
    [null, /\$\.memory: expected an object/],
  ];
  it.each(malformed)('rejects a malformed memory section %o', (memory, message) => {
    expect(() => validateCapabilities({ ...byModel['FTX-1'].capabilities, memory })).toThrow(message);
  });
});
