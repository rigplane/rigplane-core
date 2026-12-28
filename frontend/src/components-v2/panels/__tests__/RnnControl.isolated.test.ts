import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { mount, unmount, flushSync } from 'svelte';
import { t as translate } from '$lib/i18n';
import {
  bindRxNoiseSuppression, DEFAULT_RX_NOISE_SUPPRESSION_SETTINGS, RX_NOISE_SUPPRESSION_TAG,
  type RxNoiseSuppressionState,
} from '$lib/audio/rx-noise-suppression';
import RnnControl from '../RnnControl.svelte';

// ---------------------------------------------------------------------------
// Mock runtime + button so the key's hint is pinned on its title text.
// ---------------------------------------------------------------------------

const mockRuntime = vi.hoisted(() => ({
  rxAudioStreaming: false, rxEnabled: false, rxAttemptFailed: false,
  caps: null as unknown, state: null as unknown,
}));
vi.mock('$lib/runtime/frontend-runtime', () => ({ runtime: {
  get caps() { return mockRuntime.caps; },
  get state() { return mockRuntime.state; },
  get audioRouting() { return undefined; },
  get rxAudioStreaming() { return mockRuntime.rxAudioStreaming; },
  get audio() { return { rxEnabled: mockRuntime.rxEnabled, rxAttemptFailed: mockRuntime.rxAttemptFailed }; },
} }));
vi.mock('$lib/Button', async () => ({
  HardwareButton: (await import('./RnnHardwareButtonStub.svelte')).default,
}));

const setListener = bindRxNoiseSuppression(() => undefined, () => undefined);
const listenerState = (over: Partial<RxNoiseSuppressionState>): RxNoiseSuppressionState => ({
  requested: false, pending: false, active: false, storageFailed: false,
  supported: null, applied: false, error: null, sampleRate: null, channels: null,
  settings: DEFAULT_RX_NOISE_SUPPRESSION_SETTINGS, ...over,
});

let components: ReturnType<typeof mount>[] = [];
function mountKey() {
  const t = document.createElement('div');
  document.body.appendChild(t);
  const component = mount(RnnControl, { target: t });
  flushSync();
  components.push(component);
  return t;
}
const keyTitle = (t: HTMLElement) =>
  t.querySelector('button[title]')?.getAttribute('title') ?? '';

beforeEach(() => {
  components = [];
  mockRuntime.caps = {
    capabilities: [RX_NOISE_SUPPRESSION_TAG], receivers: 1,
    modeFamilies: { voice: ['USB'] },
  };
  mockRuntime.state = { active: 'MAIN', main: { mode: 'USB', dataMode: 0 } };
  mockRuntime.rxAudioStreaming = false;
  mockRuntime.rxEnabled = false;
  mockRuntime.rxAttemptFailed = false;
  setListener(listenerState({}));
  flushSync();
});

afterEach(() => {
  components.forEach((c) => unmount(c));
  document.body.innerHTML = '';
});

// MOR-1822: LIVE is on and the first frame has not arrived — the hint says
// the channel is connecting, never "turn LIVE on". MOR-5917: a recorded Core
// refusal is terminal knowledge about this build, so it wins over the
// transient connecting read. A connecting hint over a refusal is a false
// status: the operator waits for audio that Core already refused.
describe('RnnControl hint: a recorded Core refusal beats a connecting channel', () => {
  it('says connecting while LIVE waits for its first frame and Core said nothing yet', () => {
    mockRuntime.rxEnabled = true;
    setListener(listenerState({ requested: true, active: true }));
    flushSync();
    const t = mountKey();
    expect(keyTitle(t)).toContain(translate('core.statusbar.audio.connecting'));
    expect(keyTitle(t)).not.toContain(translate('listening.noise.inactive'));
  });

  it('says the build lacks the key once Core refused, even while the channel is still connecting', () => {
    mockRuntime.rxEnabled = true;
    setListener(listenerState({ requested: true, active: true, supported: false }));
    flushSync();
    const t = mountKey();
    expect(keyTitle(t)).toContain(translate('listening.noise.notIncluded'));
    expect(keyTitle(t)).not.toContain(translate('core.statusbar.audio.connecting'));
  });

  it('still says to turn LIVE on when LIVE is off and Core said nothing', () => {
    const t = mountKey();
    expect(keyTitle(t)).toContain(translate('listening.noise.inactive'));
  });

  // MOR-1822: the station gave up rebuilding receive audio while the browser
  // socket stayed open. The request will never get its first frame — the
  // hint stops saying the channel is connecting.
  it('stops saying connecting once the station reports the restore failure', () => {
    mockRuntime.rxEnabled = true;
    mockRuntime.state = {
      ...(mockRuntime.state as object),
      audioReceive: { schemaVersion: 1, failure: {
        stage: 'rx_recovery', code: 'core_rx_restore_failed', reason: 'retries_exhausted',
      } },
    };
    setListener(listenerState({ requested: true, active: true }));
    flushSync();
    const t = mountKey();
    expect(keyTitle(t)).not.toContain(translate('core.statusbar.audio.connecting'));
  });
});
