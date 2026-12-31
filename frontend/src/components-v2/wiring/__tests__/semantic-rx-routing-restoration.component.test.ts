import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { t } from '$lib/i18n';
import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import stateWireGoldens from '$lib/transport/__tests__/fixtures/state-wire-goldens.json';
import type { ManagedAppTxController } from '$lib/runtime/tx-controller/managed-app-host';
import {
  AUDIO_HEADER_SIZE, CODEC_PCM16, FRAME_DURATION_MS, MSG_TYPE_RX, SAMPLE_RATE,
} from '$lib/audio/constants';
import { LINK_LOST_TEXT } from '../../../semantic/rx-audio-instruments';

const h = vi.hoisted(() => ({ tx: null as ManagedAppTxController | null }));
vi.mock('$lib/transport/http-client', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/transport/http-client')>(),
  fetchInfo: vi.fn().mockResolvedValue({}),
}));
vi.mock('$lib/transport/ws-client', () => ({
  connect: vi.fn(), sendRaw: vi.fn(), sendCommand: vi.fn(),
  disconnectAll: vi.fn(), reconnectAll: vi.fn(), emitLocalNotification: vi.fn(),
  getControlSession: () => ({ state: 'connected', epoch: 1 }),
  onControlSessionTransition: () => () => undefined,
  onCommandDelivery: () => () => undefined,
  onMessage: () => () => undefined,
  getChannel: vi.fn(),
}));
vi.mock('$lib/runtime/tx-controller/managed-app-host', () => ({
  getManagedAppTxController: () => h.tx,
}));

class FakeWebSocket {
  static OPEN = 1;
  static CONNECTING = 0;
  static instances: FakeWebSocket[] = [];
  readyState = FakeWebSocket.CONNECTING;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  onclose: (() => void) | null = null;
  send = vi.fn();
  constructor(readonly url: string) { FakeWebSocket.instances.push(this); }
  close() { this.readyState = 3; }
  open() { this.readyState = FakeWebSocket.OPEN; this.onopen?.(); }
}

/** One silent mono PCM16 RX frame: the smallest packet the RX parser accepts. */
function rxFrame(): ArrayBuffer {
  const buf = new ArrayBuffer(AUDIO_HEADER_SIZE + 2);
  const v = new DataView(buf);
  v.setUint8(0, MSG_TYPE_RX);
  v.setUint8(1, CODEC_PCM16);
  v.setUint16(4, SAMPLE_RATE / 100, true);
  v.setUint8(6, 1);
  v.setUint8(7, FRAME_DURATION_MS);
  return buf;
}

const dualCaps = {
  stateContractVersion: 1, providerGeneration: 1,
  model: 'routing-fixture', scope: false, audio: true, tx: false,
  capabilities: ['audio', 'dual_rx', 'af_level', 'lan_dual_rx_audio_routing'],
  receivers: 2, vfoScheme: 'main_sub', freqRanges: [], modes: [], filters: [],
  audioConfig: { sampleRate: 48000, channels: 2, codecs: ['pcm16'] },
  webrtc: { available: false, enabled: false }, txBands: [],
  scopeSource: null, audioFftAvailable: false,
} as unknown as Capabilities;

let svelte: typeof import('svelte');
let runtime: typeof import('$lib/runtime/frontend-runtime')['runtime'];
let audioManager: typeof import('$lib/audio/audio-manager')['audioManager'];
let SemanticRadioSurfaces: typeof import('../SemanticRadioSurfaces.svelte')['default'];
let AudioRoutingControl: typeof import('../../panels/AudioRoutingControl.svelte')['default'];
let setCapabilities: typeof import('$lib/stores/capabilities.svelte')['setCapabilities'];
let cleanup: (() => void) | undefined;
let components: ReturnType<typeof import('svelte')['mount']>[];
let target: HTMLDivElement;
let startRx: ReturnType<typeof vi.spyOn>;
let setConfig: ReturnType<typeof vi.spyOn>;

beforeEach(async () => {
  vi.resetModules();
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
    expect(url).toBe('/api/v1/controller');
    expect(init.method ?? 'GET').toBe('GET');
    expect(init.redirect).toBe('error');
    return { ok: true, status: 200, json: async () => ({ protocol_version: 1, mode: 'local' }) };
  }));
  vi.stubGlobal('WebSocket', FakeWebSocket);
  vi.stubGlobal('AudioContext', vi.fn(() => { throw new Error('Unexpected audio startup'); }));
  FakeWebSocket.instances = [];
  localStorage.clear();
  svelte = await import('svelte');
  const { ManagedAppTxHarness } = await import('$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness');
  h.tx = new ManagedAppTxHarness().controller;
  ({ runtime } = await import('$lib/runtime/frontend-runtime'));
  ({ audioManager } = await import('$lib/audio/audio-manager'));
  ({ setCapabilities } = await import('$lib/stores/capabilities.svelte'));
  ({ default: SemanticRadioSurfaces } = await import('../SemanticRadioSurfaces.svelte'));
  ({ default: AudioRoutingControl } = await import('../../panels/AudioRoutingControl.svelte'));
  startRx = vi.spyOn(audioManager, 'startRx');
  setConfig = vi.spyOn(audioManager, 'setAudioConfig');
  setCapabilities(dualCaps);
  target = document.createElement('div');
  document.body.appendChild(target);
  components = [];
  cleanup = undefined;
});

afterEach(async () => {
  for (const component of components) await svelte.unmount(component);
  await cleanup?.();
  audioManager?.destroy();
  document.body.innerHTML = '';
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function renderSemantic() {
  components.push(svelte.mount(SemanticRadioSurfaces, { target }));
  svelte.flushSync();
}
function el(id: string) {
  return target.querySelector<HTMLElement>(`[data-testid="rx-audio-${id}"]`)!;
}
function checked(id: string) { return el(id).getAttribute('aria-checked'); }
function click(id: string) { el(id).click(); svelte.flushSync(); }

async function clearPresentation() {
  for (const component of components) await svelte.unmount(component);
  components = [];
  target.replaceChildren();
}

describe('MOR-2333 App routing restoration reaches mounted controls', () => {
  it('restores and applies saved routing once, confirms commands, and survives presentation replacement', async () => {
    localStorage.setItem('icom.audio.focus', 'sub');
    localStorage.setItem('icom.audio.split_stereo', '1');
    localStorage.setItem('icom.audio.main_gain_db', '-6');
    localStorage.setItem('icom.audio.sub_gain_db', '2');
    renderSemantic();
    expect(el('focus').dataset.observed).toBe('false');
    expect(el('split').dataset.observed).toBe('false');
    expect(setConfig).not.toHaveBeenCalled();
    expect(FakeWebSocket.instances).toHaveLength(0);

    cleanup = await runtime.bootstrap();
    svelte.flushSync();
    expect(checked('focus-sub')).toBe('true');
    expect(checked('split-on')).toBe('true');
    expect(audioManager.getAudioConfig()).toEqual({
      focus: 'sub', split_stereo: true, main_gain_db: -6, sub_gain_db: 2,
    });
    expect(setConfig).toHaveBeenCalledExactlyOnceWith({
      focus: 'sub', split_stereo: true, main_gain_db: -6, sub_gain_db: 2,
    });
    const ws = FakeWebSocket.instances[0];
    expect(ws.url).toContain('/api/v1/audio');
    ws.open();
    expect(ws.send).toHaveBeenCalledWith(JSON.stringify({
      type: 'audio_config', focus: 'sub', split_stereo: true, rx_noise_suppression: false,
    }));

    click('focus-main');
    click('split-off');
    expect(checked('focus-main')).toBe('true');
    expect(checked('focus-sub')).toBe('false');
    expect(checked('split-off')).toBe('true');
    expect(audioManager.getAudioConfig()).toMatchObject({ focus: 'main', split_stereo: false });
    expect(localStorage.getItem('icom.audio.focus')).toBe('main');
    expect(localStorage.getItem('icom.audio.split_stereo')).toBe('0');
    expect(ws.send).toHaveBeenLastCalledWith(JSON.stringify({
      type: 'audio_config', focus: 'main', split_stereo: false, rx_noise_suppression: false,
    }));

    const calls = setConfig.mock.calls.length;
    const storageRead = vi.spyOn(localStorage, 'getItem');
    await clearPresentation();
    components.push(svelte.mount(AudioRoutingControl, { target }));
    svelte.flushSync();
    expect(target.querySelectorAll('[role="radio"]')[0].getAttribute('aria-checked')).toBe('true');
    expect(target.querySelector<HTMLInputElement>('[aria-label="MAIN gain in decibels"]')!.value).toBe('-6');
    await clearPresentation();
    renderSemantic();
    expect(checked('focus-main')).toBe('true');
    expect(checked('split-off')).toBe('true');
    expect(await runtime.bootstrap()).toBe(cleanup);
    expect(setConfig).toHaveBeenCalledTimes(calls);
    expect(storageRead.mock.calls.filter(([key]) => String(key).startsWith('icom.audio.'))).toEqual([]);
    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(startRx).not.toHaveBeenCalled();
    expect(AudioContext).not.toHaveBeenCalled();

    await clearPresentation();
    setCapabilities({ ...dualCaps, receivers: 1, vfoScheme: 'ab', capabilities: ['audio', 'af_level'] });
    renderSemantic();
    expect(el('focus')).toBeNull();
    expect(el('split')).toBeNull();
  });

  it('keeps missing fields unknown through partial restore and confirms each explicit application', async () => {
    localStorage.setItem('icom.audio.focus', 'sub');
    renderSemantic();
    cleanup = await runtime.bootstrap();
    svelte.flushSync();
    expect(checked('focus-sub')).toBe('true');
    expect(el('split').dataset.observed).toBe('false');
    expect(checked('split-off')).toBe('false');
    click('split-off');
    expect(checked('split-off')).toBe('true');
    expect(checked('focus-sub')).toBe('true');
    expect(startRx).not.toHaveBeenCalled();
  });

  it('does not turn player defaults into observed routing when storage is empty', async () => {
    cleanup = await runtime.bootstrap();
    renderSemantic();
    expect(el('focus').dataset.observed).toBe('false');
    expect(el('split').dataset.observed).toBe('false');
    expect(FakeWebSocket.instances).toHaveLength(0);
    click('focus-main');
    expect(checked('focus-main')).toBe('true');
    expect(el('split').dataset.observed).toBe('false');
    expect(startRx).not.toHaveBeenCalled();
  });

  it('moves RNN to DSP, follows the routed mode and offers sliders only with provider support', async () => {
    const { setRadioState } = await import('$lib/stores/radio.svelte');
    const { RX_NOISE_SUPPRESSION_STORAGE_KEY } = await import('$lib/audio/rx-noise-suppression');
    vi.stubGlobal('AudioContext', undefined);
    cleanup = await runtime.bootstrap();
    const caps = {
      ...dualCaps, modes: ['USB', 'FM', 'CW'],
      modeFamilies: { voice: ['USB', 'FM'], cw: ['CW'] },
      capabilities: [...dualCaps.capabilities, 'rx_noise_suppression'],
    };
    setCapabilities(caps);
    const fixture = stateWireGoldens['IC-7610'].allObserved.data as unknown as ServerState;
    let revision = fixture.revision;
    const publish = (mode: string | null, dataMode: number | null = 0) => {
      revision += 1;
      expect(setRadioState({
        ...fixture, providerGeneration: 1, revision, stateRevision: revision,
        observationSeq: revision, sub: { ...fixture.sub, mode, dataMode },
      })).toBe(true);
      svelte.flushSync();
    };
    publish('CW');
    audioManager.setAudioConfig({ focus: 'sub' });
    renderSemantic();

    // The title's first line says what the key is; the state is the second line.
    const about = 'Neural-network noise reduction for voice. Removes music, CW and digital signals.';
    const rnn = target.querySelector<HTMLButtonElement>('[data-testid="dsp-surface"] button[title$="Voice only: SSB, AM, FM"]')!;
    expect(rnn.title).toBe(`${about}\nVoice only: SSB, AM, FM`);
    const settings = () => target.querySelector<HTMLButtonElement>('button[aria-label="RNN settings"]');
    expect(el('monitor')).not.toBeNull();
    expect(el('monitor').parentElement?.querySelector('input[role="switch"]')).toBeNull();
    expect(rnn.disabled).toBe(true);
    // A provider without settings gets the key alone.
    expect(settings()).toBeNull();

    publish('FM');
    expect(rnn.disabled).toBe(false);
    expect(rnn.title).toBe(`${about}\nTurn on LIVE to hear it.`);
    rnn.click();
    svelte.flushSync();
    expect(localStorage.getItem(RX_NOISE_SUPPRESSION_STORAGE_KEY)).toBe('true');
    publish(null);
    expect(rnn.disabled).toBe(true);
    expect(rnn.title).toBe(`${about}\nVoice only: SSB, AM, FM`);
    expect(rnn.getAttribute('aria-pressed')).toBe('true');
    publish('USB', 1);
    expect(rnn.disabled).toBe(true);
    publish('USB');
    expect(rnn.disabled).toBe(false);

    setCapabilities({ ...caps, capabilities: [...caps.capabilities, 'rx_noise_suppression_settings'] });
    svelte.flushSync();
    settings()!.click();
    svelte.flushSync();
    const popup = () => document.getElementById(settings()!.getAttribute('aria-controls')!)!;
    const slider = (label: string) => popup().querySelector(`[aria-label="${label}"]`)!;
    expect(slider('Strength').getAttribute('aria-valuenow')).toBe('100');
    expect(slider('Pause suppression').getAttribute('aria-valuenow')).toBe('0');
    // The box holds the two sliders and no hint text.
    expect(popup().textContent).not.toContain('Turn on LIVE');
    expect(popup().textContent).not.toContain('Neural-network');
    publish('CW');
    expect(slider('Strength').getAttribute('aria-disabled')).toBe('true');

    // A stream that cannot be processed disables the key before it was ever
    // pressed: the title's second line says why. Binding last: it replaces the
    // audio manager's binding for the rest of this file.
    publish('USB');
    const { bindRxNoiseSuppression } = await import('$lib/audio/rx-noise-suppression');
    bindRxNoiseSuppression(() => {}, () => {})({
      requested: false, pending: false, active: true, storageFailed: false,
      supported: true, applied: false, error: 'codec_unsupported', sampleRate: null, channels: null,
      settings: { strength: 100, pauseSuppression: 0 },
    });
    svelte.flushSync();
    expect(rnn.disabled).toBe(true);
    expect(rnn.title).toBe(
      `${about}\nThis radio sends compressed (Opus) audio. Noise reduction cannot be applied.`,
    );
  });

  /* MOR-1822 — the first press of LIVE, through the real stack: the manager's
   * own fact (`rxAudioStreaming`) reaches the semantic link readout and the
   * RNN key's hint through `runtime`. Until the first frame of THIS request
   * arrives nothing was live, so both say the channel is connecting; after
   * the frame a dropped link is a loss. On the old code the first "connecting"
   * assertions fail: they read "live audio link lost" and "Turn on LIVE". */
  it('says connecting, not lost and not "Turn on LIVE", until the first frame of a LIVE request (MOR-1822)', async () => {
    const { setRadioState } = await import('$lib/stores/radio.svelte');
    vi.stubGlobal('AudioContext', undefined);
    cleanup = await runtime.bootstrap();
    setCapabilities({
      ...dualCaps, modes: ['USB', 'FM', 'CW'],
      modeFamilies: { voice: ['USB', 'FM'], cw: ['CW'] },
      capabilities: [...dualCaps.capabilities, 'rx_noise_suppression'],
    });
    const fixture = stateWireGoldens['IC-7610'].allObserved.data as unknown as ServerState;
    const revision = fixture.revision + 1;
    expect(setRadioState({
      ...fixture, providerGeneration: 1, revision, stateRevision: revision,
      observationSeq: revision, sub: { ...fixture.sub, mode: 'FM', dataMode: 0 },
    })).toBe(true);
    renderSemantic();

    const about = t('listening.noise.hint');
    const connecting = t('core.statusbar.audio.connecting');
    const rnn = () => target.querySelector<HTMLButtonElement>(
      '[data-testid="dsp-surface"] button[title^="Neural-network noise reduction"]',
    )!;
    const link = () => el('link');

    // LIVE off: the RNN key asks for LIVE; no link is requested or claimed.
    expect(rnn().title).toBe(`${about}\n${t('listening.noise.inactive')}`);
    expect(link()).toBeNull();
    expect(FakeWebSocket.instances).toHaveLength(0);

    // First press: the request is new and its socket is not open yet.
    audioManager.startRx();
    svelte.flushSync();
    const ws = FakeWebSocket.instances[0];
    expect(ws.readyState).toBe(FakeWebSocket.CONNECTING);
    expect(el('monitor-live').dataset.liveLink).toBe('false');
    expect(link().textContent?.trim()).toBe(connecting);
    expect(rnn().title).toBe(`${about}\n${connecting}`);

    // The socket opens; no frame yet — still nothing that was live.
    ws.open();
    svelte.flushSync();
    expect(el('monitor-live').dataset.liveLink).toBe('true');
    expect(link().textContent?.trim()).toBe(connecting);
    expect(rnn().title).toBe(`${about}\n${connecting}`);

    // The first frame: the stream is live, the readout has nothing to say.
    ws.onmessage?.({ data: rxFrame() });
    svelte.flushSync();
    expect(link()).toBeNull();
    expect(rnn().title).not.toContain(connecting);
    expect(rnn().title).not.toContain(t('listening.noise.inactive'));

    // The link drops AFTER the stream was live: that is a loss, and no
    // longer "connecting".
    ws.onclose?.();
    svelte.flushSync();
    expect(link().textContent?.trim()).toBe(LINK_LOST_TEXT);
    expect(rnn().title).not.toContain(connecting);
  });

  /* MOR-1822 — a binary packet the RX parser rejects is not a stream: the
   * LIVE request keeps waiting for its first frame. */
  it('an invalid packet leaves the LIVE request connecting until a valid frame arrives (MOR-1822)', async () => {
    const { setRadioState } = await import('$lib/stores/radio.svelte');
    vi.stubGlobal('AudioContext', undefined);
    cleanup = await runtime.bootstrap();
    setCapabilities({
      ...dualCaps, modes: ['USB', 'FM', 'CW'],
      modeFamilies: { voice: ['USB', 'FM'], cw: ['CW'] },
      capabilities: [...dualCaps.capabilities, 'rx_noise_suppression'],
    });
    const fixture = stateWireGoldens['IC-7610'].allObserved.data as unknown as ServerState;
    const revision = fixture.revision + 1;
    expect(setRadioState({
      ...fixture, providerGeneration: 1, revision, stateRevision: revision,
      observationSeq: revision, sub: { ...fixture.sub, mode: 'FM', dataMode: 0 },
    })).toBe(true);
    renderSemantic();

    const about = t('listening.noise.hint');
    const connecting = t('core.statusbar.audio.connecting');
    const rnn = () => target.querySelector<HTMLButtonElement>(
      '[data-testid="dsp-surface"] button[title^="Neural-network noise reduction"]',
    )!;
    const link = () => el('link');

    audioManager.startRx();
    svelte.flushSync();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    svelte.flushSync();
    expect(link().textContent?.trim()).toBe(connecting);

    // Zero bytes are not an RX frame: the parser rejects them, the wait stays.
    ws.onmessage?.({ data: new ArrayBuffer(8) });
    svelte.flushSync();
    expect(link().textContent?.trim()).toBe(connecting);
    expect(rnn().title).toBe(`${about}\n${connecting}`);

    // A valid frame ends the wait.
    ws.onmessage?.({ data: rxFrame() });
    svelte.flushSync();
    expect(link()).toBeNull();
    expect(rnn().title).not.toContain(connecting);
  });
});
