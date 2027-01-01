/**
 * MOR-3139 — the FreeDV cell's armed signal rides the shared mode grid.
 *
 * A `set_digital_voice` enable races toward `FreeDV`, not toward a radio
 * mode, so `modeArmed` reports it as the in-flight `FreeDV` target (same
 * honesty rules as the `set_mode` path: newest non-superseded record wins,
 * a terminal record is a barrier). The disable side needs no marker: it
 * always rides with a `set_mode` to the next radio mode, which arms that
 * cell instead. Same harness shape as
 * `mor1519-mode-armed.isolated.test.ts`.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';

type FakeCommand = {
  name: string;
  status: string;
  createdAt: number;
  updatedAt?: number;
  params: Record<string, unknown>;
};
type FakeState = {
  active: 'MAIN' | 'SUB';
  main: Record<string, unknown>;
  sub: Record<string, unknown>;
  observationSeq?: number;
};

const state: { commands: FakeCommand[] } = { commands: [] };
const runtimeState: { state: FakeState | null } = { state: null };

vi.mock('$lib/stores/commands.svelte', () => ({
  getCommandLifecycles: () => state.commands,
}));
vi.mock('$lib/runtime/frontend-runtime', () => ({
  runtime: { get state() { return runtimeState.state; }, get caps() { return null; } },
}));
vi.mock('$lib/runtime/adapters/radio-view-model-adapter', () => ({
  toRadioViewModel: () => null,
}));

import { getModeArmed } from '../panel-adapters';

const modeCmd = (over: Partial<FakeCommand> = {}): FakeCommand => ({
  name: 'set_mode',
  status: 'pending',
  createdAt: 0,
  params: { mode: 'CW', receiver: 0 },
  ...over,
});
const dvCmd = (over: Partial<FakeCommand> = {}): FakeCommand => ({
  name: 'set_digital_voice',
  status: 'pending',
  createdAt: 0,
  params: { enabled: true, receiver: 0 },
  ...over,
});

function mainUsb(): FakeState {
  return { active: 'MAIN', main: { mode: 'USB' }, sub: {} };
}

describe('getModeArmed FreeDV (MOR-3139)', () => {
  afterEach(() => {
    runtimeState.state = null;
    state.commands = [];
  });

  it('arms the FreeDV cell on a pending enable for the active receiver', () => {
    runtimeState.state = mainUsb();
    state.commands = [dvCmd()];
    expect(getModeArmed()).toEqual({ armed: true, value: 'FreeDV' });
  });

  it('prefers a pending set_mode over the enable', () => {
    runtimeState.state = mainUsb();
    state.commands = [dvCmd(), modeCmd({ createdAt: 1 })];
    expect(getModeArmed()).toEqual({ armed: true, value: 'CW' });
  });

  it('shows no marker for the disable side', () => {
    runtimeState.state = mainUsb();
    state.commands = [dvCmd({ params: { enabled: false, receiver: 0 } })];
    expect(getModeArmed()).toEqual({ armed: false, value: null });
  });

  it.each(['failed', 'cancelled', 'timed-out'])('clears armed for a %s enable', (status) => {
    runtimeState.state = mainUsb();
    state.commands = [dvCmd({ status })];
    expect(getModeArmed()).toEqual({ armed: false, value: null });
  });

  it('ignores an enable for the inactive receiver', () => {
    runtimeState.state = mainUsb();
    state.commands = [dvCmd({ params: { enabled: true, receiver: 1 } })];
    expect(getModeArmed()).toEqual({ armed: false, value: null });
  });
});
