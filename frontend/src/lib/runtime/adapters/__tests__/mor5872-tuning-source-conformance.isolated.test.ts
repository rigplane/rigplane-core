/**
 * MOR-5872 — the keyboard's V/M switch over the captured profiles
 * (`toggle_tuning_source`, the `v` binding of
 * `rigs/_keyboard-default.toml`).
 *
 * The action is the radio's own switch and nothing else: it reads no
 * receiver, slot or tuning readback, only the tuning source the radio
 * reports (`tuningSource`), and sends the opposite one through
 * `set_memory_mode` with `source` — the request `tests/test_memory_recall.py`
 * drives to the CI-V 07/08 and the Yaesu `VM000;` / `MC0…;` bytes.
 *
 * WHAT THE CAPTURES CAN AND CANNOT SHOW. Neither state capture carries
 * `tuningSource`, and on a CI-V radio the leaf stays unobserved anyway: CI-V
 * has no readback of the VFO/memory state. So on a bare capture the action
 * REFUSES — there is no mode to toggle away from — whatever the capability
 * list holds, which keeps these refusals true once the captures carry the
 * `select_tuning_source` tag. The DISPATCHES below follow the C12 convention
 * (`mor1566-scope-vfo-family-conformance`): a copy of the byte-faithful
 * capture plus exactly the declared tag and the reported source, then the
 * exact frame asserted.
 *
 * The handler's own gates — no frame without the tag, and `memoryTagLeave()`
 * staying `null` for a radio that cannot switch — are pinned with explicit
 * capability lists in
 * `../../commands/__tests__/memory-command-authority.isolated.test.ts`.
 */
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { expectFrames, expectRefusal, fixtureCaps, fixtureState, h } from './conformance/harness';
import { PROFILES } from './conformance/profiles';
import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import { dispatchKeyboardRadioAction, resetTuningSourceToggleForTests } from '../../commands/panel-commands';
import { resetCommandLifecycle } from '$lib/stores/commands.svelte';

const TAG = 'select_tuning_source';
const CAPTURES = ['ic7300', 'ftx1'] as const;
type Capture = (typeof CAPTURES)[number];

const TOGGLE = { action: 'toggle_tuning_source' } as const;

function mounted(profile: Capture): void {
  h.state = fixtureState(PROFILES[profile]);
  h.caps = fixtureCaps(PROFILES[profile]);
}

/** The capture with exactly the declared tag added to its capability list. */
function declared(profile: Capture): Capabilities {
  const caps = fixtureCaps(PROFILES[profile]);
  return { ...caps, capabilities: [...caps.capabilities, TAG] };
}

/** The capture with the radio reporting `tuningSource`. */
function reporting(profile: Capture, tuningSource: string | null): ServerState {
  return { ...fixtureState(PROFILES[profile]), tuningSource } as ServerState;
}

describe('toggle_tuning_source over the captured profiles (MOR-5872)', () => {
  beforeEach(() => {
    resetTuningSourceToggleForTests();
    mounted('ic7300');
    h.sendCommand.mockClear();
  });

  afterEach(() => resetCommandLifecycle());

  for (const capture of CAPTURES) {
    it(`${capture} capture: REFUSES — the radio reports no tuning source, so there is no mode to toggle away from`, () => {
      mounted(capture);
      expectRefusal(() => {
        expect(dispatchKeyboardRadioAction(TOGGLE)).toBe(true);
      });
    });
  }

  it.each([
    ['memory', 'vfo'],
    ['vfo', 'memory'],
  ] as const)('declared tag + tuningSource %s: DISPATCHES the opposite source', (current, opposite) => {
    h.caps = declared('ic7300');
    h.state = reporting('ic7300', current);
    let handled: boolean | undefined;
    expectFrames(() => {
      handled = dispatchKeyboardRadioAction(TOGGLE);
    }, [['set_memory_mode', { source: opposite }]]);
    expect(handled).toBe(true);
  });

  it.each([
    ['an unobserved source', null],
    // Receivers keep a source value a newer server may add; the switch does
    // not guess what sits opposite it.
    ['a source value this client does not know', 'satellite'],
  ] as const)('declared tag + %s: REFUSES', (_case, current) => {
    h.caps = declared('ic7300');
    h.state = reporting('ic7300', current);
    expectRefusal(() => {
      expect(dispatchKeyboardRadioAction(TOGGLE)).toBe(true);
    });
  });
});
