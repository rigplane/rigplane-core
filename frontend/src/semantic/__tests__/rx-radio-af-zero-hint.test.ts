/**
 * MOR-6872 — RADIO selected while the radio's own AF reads zero is silence
 * with no visible way back. The RX audio surface then says how to listen
 * again, beside the monitor choice it explains.
 *
 * Pins the reused sentence in English (`listening.noise.inactive`, the RNN
 * control's "Turn on LIVE to hear it."), the way the digital-silence notice
 * pins its own.
 */
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import Fixture from './fixtures/RxAudioInstrumentHostFixture.svelte';
import { topologyFixtures, withRxAudio } from '../fixtures/topologies';
import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import type { RxAudioField, RadioViewModel, RxAudioViewModel } from '../radio-view-model';
import type { RxAudioAuthorityPublication } from '../rx-audio-instruments';

const LISTEN_AGAIN = 'Turn on LIVE to hear it.';

const AUTHORITY_STATE = { providerGeneration: 1 } as ServerState;
const AUTHORITY_CAPS = {
  model: 'TEST', receivers: 1, vfoScheme: 'single', providerGeneration: 1,
  capabilities: ['audio', 'af_level'], scope: false, audio: true, tx: false,
  freqRanges: [], modes: [], filters: [],
  audioConfig: { sampleRate: 48_000, channels: 1, codecs: [] },
  webrtc: { available: false, enabled: false }, txBands: null, stateContractVersion: 1,
} as Capabilities;

const available = { structural: true, operational: true } as const;
const known = (value: number): RxAudioField<number> => ({ reading: { status: 'known', value }, availability: available });
const unread: RxAudioField<number> = { reading: { status: 'unknown' }, availability: available };

function viewWith(over: Partial<RxAudioViewModel>): RadioViewModel {
  const base = withRxAudio(topologyFixtures['1/single']);
  return { ...base, rxAudio: { ...base.rxAudio!, ...over } };
}

function render(view: RadioViewModel) {
  const publication: RxAudioAuthorityPublication = {
    state: AUTHORITY_STATE,
    caps: AUTHORITY_CAPS,
    session: { state: 'connected', epoch: 1 },
    rxAudioTarget: { muted: false, rxEnabled: false },
  };
  const component = mount(Fixture, {
    target,
    props: {
      view,
      publication,
      subscribeControlAuthority: (handler) => {
        handler(publication);
        return () => undefined;
      },
    },
  });
  flushSync();
  return {
    dispose: () => unmount(component),
    text: () => target.textContent ?? '',
    hint: () => target.querySelector('[data-testid="rx-audio-listen"]'),
  };
}

let target: HTMLDivElement;
beforeEach(() => {
  target = document.createElement('div');
  document.body.appendChild(target);
});
afterEach(() => target.remove());

describe('MOR-6872 listen-again hint beside the monitor choice', () => {
  it('says how to listen again when RADIO is selected and the radio AF reads zero', () => {
    const r = render(viewWith({ monitorMode: 'local', afLevel: known(0) }));
    expect(r.hint()).not.toBeNull();
    expect(r.hint()!.textContent?.trim()).toBe(LISTEN_AGAIN);
    r.dispose();
  });

  it('says nothing while the radio speaker can be heard', () => {
    const r = render(viewWith({ monitorMode: 'local', afLevel: known(0.2) }));
    expect(r.hint()).toBeNull();
    expect(r.text()).not.toContain('Turn on LIVE');
    r.dispose();
  });

  it('says nothing for an AF level that was never observed: zero must be a reading', () => {
    const r = render(viewWith({ monitorMode: 'local', afLevel: unread }));
    expect(r.hint()).toBeNull();
    expect(r.text()).not.toContain('Turn on LIVE');
    r.dispose();
  });

  it('says nothing when this radio offers no LIVE to choose', () => {
    const r = render(viewWith({
      monitorMode: 'local', afLevel: known(0),
      liveAudio: { structural: false, operational: false },
    }));
    expect(r.hint()).toBeNull();
    expect(r.text()).not.toContain('Turn on LIVE');
    r.dispose();
  });

  it.each(['live', 'mute'] as const)('says nothing while %s is selected', (mode) => {
    const r = render(viewWith({ monitorMode: mode, afLevel: known(0) }));
    expect(r.hint()).toBeNull();
    expect(r.text()).not.toContain('Turn on LIVE');
    r.dispose();
  });
});
