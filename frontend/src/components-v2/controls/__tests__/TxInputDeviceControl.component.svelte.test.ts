/**
 * MOR-5701, the complete settings-to-transmission path: the operator picks a
 * device in the real control, the real AudioManager starts TX through the
 * real TxMic, and the device that reaches getUserMedia is the one chosen. A
 * saved device the browser no longer has falls back to the default microphone
 * and the operator is told. Reload is a fresh module graph over the same
 * localStorage.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { mount as Mount, unmount as Unmount, flushSync as FlushSync } from 'svelte';

vi.mock('../../../lib/audio/rx-player', () => ({
  RxPlayer: class {
    start = vi.fn(); stop = vi.fn(); flush = vi.fn(); setJitterBounds = vi.fn();
    stats = vi.fn(() => ({ underruns: 0, bufferDepthMs: 0, droppedFrames: 0 }));
    feed = vi.fn(); setFocus = vi.fn(); setSplitStereo = vi.fn(); setChannelGainDb = vi.fn();
    get focus() { return 'main'; }
    get splitStereo() { return false; }
    get mainGainDb() { return 0; }
    get subGainDb() { return 0; }
    set volume(_value: number) {}
  },
}));
vi.mock('../../../lib/stores/connection.svelte', () => ({ setAudioConnected: vi.fn() }));
vi.mock('../../../lib/stores/audio.svelte', () => ({
  setRxEnabled: vi.fn(), setTxEnabled: vi.fn(), setTxCodecFallback: vi.fn(),
  setRxError: vi.fn(), setRxAttemptFailed: vi.fn(), setTxError: vi.fn(),
}));
vi.mock('$lib/stores/capabilities.svelte', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/stores/capabilities.svelte')>(),
  getCapabilities: vi.fn(() => null),
}));

const KEY = 'rigplane:tx-input-device';
const CABLE = { kind: 'audioinput', deviceId: 'cable-out', label: 'CABLE Output (VB-Audio Virtual Cable)' };
const LAPTOP = { kind: 'audioinput', deviceId: 'laptop-mic', label: 'Laptop Microphone' };
const SPEAKERS = { kind: 'audiooutput', deviceId: 'speakers', label: 'Speakers (Realtek Audio)' };
const SAVED_CABLE = { deviceId: CABLE.deviceId, label: CABLE.label };
const device = ({ kind, deviceId, label }: typeof CABLE): MediaDeviceInfo =>
  ({ kind, deviceId, label, groupId: 'g1', toJSON: () => ({}) }) as MediaDeviceInfo;
const unnamed = (entry: typeof CABLE): MediaDeviceInfo => device({ ...entry, label: '' });

let target: HTMLElement;
let svelte: { mount: typeof Mount; unmount: typeof Unmount; flushSync: typeof FlushSync };
let mounted: ReturnType<typeof Mount> | null = null;
let getUserMedia: ReturnType<typeof vi.fn>;
let enumerateDevices: ReturnType<typeof vi.fn>;
/** What the browser lists right now (plain entries; `device()` casts them for the browser API). */
let listed: typeof CABLE[];
const originalNavigator = globalThis.navigator;

class FakeWebSocket {
  static OPEN = 1;
  static CONNECTING = 0;
  readyState = 0; binaryType = '';
  onopen: (() => void) | null = null; onmessage: unknown = null;
  onerror: unknown = null; onclose: unknown = null;
  send() {}
  close() { this.readyState = 3; }
}

/** The stream the browser opens for a device: its track carries the device's label and id. */
function streamOf(entry: typeof CABLE): MediaStream {
  const track = Object.assign(new EventTarget(), {
    stop: vi.fn(), kind: 'audio', label: entry.label,
    getSettings: () => ({ deviceId: entry.deviceId, sampleRate: 48000, channelCount: 2 }),
  });
  return { getTracks: () => [track], getAudioTracks: () => [track] } as unknown as MediaStream;
}

/**
 * A browser that lists `listed` and can open `present`: the device an
 * `exact` id names, else the laptop microphone as the system default. An id
 * that names nothing is refused the way Chrome and Firefox refuse it.
 */
function installMedia(present: typeof CABLE[]): void {
  getUserMedia = vi.fn(async (constraints: MediaStreamConstraints) => {
    const wanted = (constraints?.audio as MediaTrackConstraints | undefined)?.deviceId;
    const exact = typeof wanted === 'object' && 'exact' in wanted ? wanted.exact : undefined;
    const opened = exact === undefined ? LAPTOP : present.find((entry) => entry.deviceId === exact);
    if (!opened) {
      throw new DOMException('Could not start audio source',
        exact === undefined ? 'NotFoundError' : 'OverconstrainedError');
    }
    return streamOf(opened);
  });
  enumerateDevices = vi.fn(async () => listed.map(device));
  const reader = { read: vi.fn(() => new Promise(() => {})), cancel: vi.fn().mockResolvedValue(undefined) };
  const encoder = { configure: vi.fn(), encode: vi.fn(), close: vi.fn(), state: 'configured' };
  (globalThis as any).AudioEncoder = function () { return encoder; };
  (globalThis as any).MediaStreamTrackProcessor = function () {
    return { readable: { getReader: () => reader } };
  };
  Object.defineProperty(globalThis, 'navigator', {
    value: {
      mediaDevices: {
        getUserMedia, enumerateDevices,
        addEventListener: vi.fn(), removeEventListener: vi.fn(),
      },
    },
    writable: true, configurable: true,
  });
}

/** Let the pending enumeration (and whatever it re-renders) land. */
async function settle(): Promise<void> {
  for (let tick = 0; tick < 10; tick += 1) await Promise.resolve();
  svelte.flushSync();
}

/** A page load: fresh modules over whatever localStorage holds. */
async function loadPage() {
  vi.resetModules();
  // Svelte itself is re-imported with the page: a component compiled against
  // one runtime cannot be mounted by another.
  svelte = await import('svelte');
  const { default: Control } = await import('../TxInputDeviceControl.svelte');
  const { audioManager } = await import('../../../lib/audio/audio-manager');
  mounted = svelte.mount(Control, { target });
  await settle();
  return { audioManager, Control };
}

const select = () => target.querySelector<HTMLSelectElement>('[data-testid="tx-input-device-select"]')!;
/** [text, disabled] of every entry, as the operator sees them. */
const entries = (root: HTMLElement = target) =>
  Array.from(root.querySelectorAll<HTMLSelectElement>('[data-testid="tx-input-device-select"] option'))
    .map((option) => [option.textContent?.trim(), option.disabled]);

function pick(root: HTMLElement, deviceId: string): void {
  const element = root.querySelector<HTMLSelectElement>('[data-testid="tx-input-device-select"]')!;
  element.value = deviceId;
  element.dispatchEvent(new Event('change', { bubbles: true }));
  svelte.flushSync();
}

async function transmit(audioManager: { startTx(): Promise<string | null>; stopTx(): void }) {
  expect(await audioManager.startTx()).toBeNull();
  const audio = getUserMedia.mock.calls.at(-1)![0].audio;
  audioManager.stopTx();
  return audio;
}

beforeEach(() => {
  localStorage.removeItem(KEY);
  vi.unstubAllGlobals();
  vi.stubGlobal('WebSocket', FakeWebSocket);
  vi.stubGlobal('location', { protocol: 'http:', host: 'localhost:5173' });
  listed = [CABLE, LAPTOP, SPEAKERS];
  installMedia([CABLE, LAPTOP]);
  target = document.createElement('div');
  document.body.append(target);
});
afterEach(() => {
  if (mounted) svelte.unmount(mounted);
  mounted = null;
  target.remove();
  // A storage spy a failing test left behind would refuse the writes of the
  // next test file in this worker.
  vi.restoreAllMocks();
  delete (globalThis as any).AudioEncoder;
  delete (globalThis as any).MediaStreamTrackProcessor;
  Object.defineProperty(globalThis, 'navigator', {
    value: originalNavigator, writable: true, configurable: true,
  });
});

describe('TX input device: control -> AudioManager -> getUserMedia (MOR-5701)', () => {
  it('lists the audio inputs (and only inputs); the capture opens the one picked', async () => {
    const { audioManager } = await loadPage();
    expect(entries()).toEqual([
      ['System default microphone', false],
      [CABLE.label, false],
      [LAPTOP.label, false],
    ]);
    expect(select().value).toBe('');
    expect(await transmit(audioManager)).not.toHaveProperty('deviceId');

    pick(target, CABLE.deviceId);
    expect(JSON.parse(localStorage.getItem(KEY)!)).toEqual(SAVED_CABLE);
    expect(await transmit(audioManager)).toMatchObject({ deviceId: { exact: CABLE.deviceId } });

    // Back to the system default: no choice stored, the call as it always was.
    pick(target, '');
    expect(localStorage.getItem(KEY)).toBeNull();
    expect(await transmit(audioManager)).not.toHaveProperty('deviceId');
  });

  it('a saved device the browser no longer has: the default microphone carries the transmission, the operator is told, the choice is kept', async () => {
    listed = [LAPTOP, SPEAKERS];
    installMedia([LAPTOP]);
    localStorage.setItem(KEY, JSON.stringify(SAVED_CABLE));
    const { audioManager } = await loadPage();
    const notify = vi.fn();
    audioManager.setOperatorNotifier(notify);

    // The picker says the saved device is not there; it does not show the default as chosen.
    expect(entries()).toEqual([
      ['System default microphone', false],
      [LAPTOP.label, false],
      [`${CABLE.label} — not found`, true],
    ]);
    expect(select().value).toBe(CABLE.deviceId);

    expect(await audioManager.startTx()).toBeNull();
    expect(getUserMedia).toHaveBeenCalledTimes(2);
    expect(getUserMedia.mock.calls[0]![0].audio.deviceId).toEqual({ exact: CABLE.deviceId });
    expect(getUserMedia.mock.calls[1]![0].audio).not.toHaveProperty('deviceId');
    expect(notify).toHaveBeenCalledTimes(1);
    expect(notify).toHaveBeenCalledWith(
      'warning', expect.stringContaining('default microphone'), 'txAudioInputDeviceMissing',
    );
    audioManager.stopTx();
    expect(JSON.parse(localStorage.getItem(KEY)!)).toEqual(SAVED_CABLE);

    // Choosing the default on purpose clears the choice.
    pick(target, '');
    expect(localStorage.getItem(KEY)).toBeNull();
  });

  it('choosing the system default stores no choice, even while the browser lists an input without an id', async () => {
    // Until the browser may use the microphone it lists the inputs without ids.
    listed = [{ ...CABLE, deviceId: '', label: '' }, SPEAKERS];
    installMedia([LAPTOP]);
    localStorage.setItem(KEY, JSON.stringify(SAVED_CABLE));
    const { audioManager } = await loadPage();
    expect(entries()).toEqual([
      ['System default microphone', false],
      ['Microphone 1 (name hidden)', true],
      [`${CABLE.label} — not found`, true],
    ]);

    pick(target, '');
    expect(localStorage.getItem(KEY)).toBeNull();
    expect(select().value).toBe('');
    // The transmission asks for the default microphone once, naming no device.
    expect(await transmit(audioManager)).not.toHaveProperty('deviceId');
    expect(getUserMedia).toHaveBeenCalledTimes(1);
  });

  it('lists every input while the browser gives them all the same empty id, and names them once the microphone is allowed', async () => {
    // Until the browser may use the microphone it lists its inputs with one
    // empty id for all of them. Two inputs are two entries: the list is not
    // keyed by that id, which would be the same for both and lose the list.
    listed = [{ ...CABLE, deviceId: '', label: '' }, { ...LAPTOP, deviceId: '', label: '' }, SPEAKERS];
    installMedia([CABLE, LAPTOP]);
    const { audioManager } = await loadPage();
    expect(entries()).toEqual([
      ['System default microphone', false],
      ['Microphone 1 (name hidden)', true],
      ['Microphone 2 (name hidden)', true],
    ]);
    // The way to the names is on the page.
    expect(target.textContent).toContain('Device names appear once the browser is allowed to use the microphone.');
    expect(target.querySelector('[data-testid="tx-input-device-show-names"]')).not.toBeNull();

    // The permission gives the inputs their ids and names: they are offered
    // under those, and the one picked carries the transmission.
    getUserMedia.mockResolvedValueOnce(streamOf(LAPTOP));
    listed = [CABLE, LAPTOP];
    target.querySelector<HTMLButtonElement>('[data-testid="tx-input-device-show-names"]')!.click();
    await settle();
    expect(entries()).toEqual([
      ['System default microphone', false],
      [CABLE.label, false],
      [LAPTOP.label, false],
    ]);

    pick(target, CABLE.deviceId);
    expect(JSON.parse(localStorage.getItem(KEY)!)).toEqual(SAVED_CABLE);
    expect(await transmit(audioManager)).toMatchObject({ deviceId: { exact: CABLE.deviceId } });
  });

  it('keeps unnamed devices unselectable, asks for the microphone, and names them once allowed', async () => {
    listed = [CABLE, LAPTOP].map(unnamed);
    await loadPage();
    expect(entries()).toEqual([
      ['System default microphone', false],
      ['Microphone 1 (name hidden)', true],
      ['Microphone 2 (name hidden)', true],
    ]);
    expect(target.textContent).toContain('Device names appear once the browser is allowed to use the microphone.');

    const probe = streamOf(LAPTOP);
    getUserMedia.mockResolvedValueOnce(probe);
    listed = [CABLE, LAPTOP];
    target.querySelector<HTMLButtonElement>('[data-testid="tx-input-device-show-names"]')!.click();
    await settle();

    expect(getUserMedia).toHaveBeenLastCalledWith({ audio: true });
    expect(probe.getTracks()[0]!.stop).toHaveBeenCalledOnce();
    expect(enumerateDevices).toHaveBeenCalledTimes(2);
    expect(entries()).toEqual([
      ['System default microphone', false],
      [CABLE.label, false],
      [LAPTOP.label, false],
    ]);
    expect(target.textContent).not.toContain('Device names appear');
    expect(target.querySelector('[data-testid="tx-input-device-show-names"]')).toBeNull();
  });

  it('says so when the browser refuses the microphone, and the names stay hidden', async () => {
    listed = [CABLE, LAPTOP].map(unnamed);
    await loadPage();
    getUserMedia.mockRejectedValueOnce(new DOMException('Permission denied', 'NotAllowedError'));

    target.querySelector<HTMLButtonElement>('[data-testid="tx-input-device-show-names"]')!.click();
    await settle();

    expect(target.querySelector('[role="alert"]')?.textContent)
      .toContain('The browser did not allow microphone access, so device names stay hidden.');
    expect(entries()[1]![1]).toBe(true);
    expect(target.querySelector('[data-testid="tx-input-device-show-names"]')).not.toBeNull();
  });

  it('says so when the browser allows the microphone but does not give the device list', async () => {
    listed = [CABLE, LAPTOP].map(unnamed);
    await loadPage();
    const probe = streamOf(LAPTOP);
    getUserMedia.mockResolvedValueOnce(probe);
    enumerateDevices.mockRejectedValueOnce(new DOMException('Permission denied', 'NotAllowedError'));

    target.querySelector<HTMLButtonElement>('[data-testid="tx-input-device-show-names"]')!.click();
    await settle();

    // The microphone was allowed: only the list did not come.
    expect(probe.getTracks()[0]!.stop).toHaveBeenCalledOnce();
    expect(target.querySelector('[role="alert"]')?.textContent)
      .toContain('The browser did not give the list of audio devices');
    expect(entries()[1]![1]).toBe(true);
    expect(target.querySelector('[data-testid="tx-input-device-show-names"]')).not.toBeNull();

    // The next list that comes clears it.
    getUserMedia.mockResolvedValueOnce(streamOf(LAPTOP));
    listed = [CABLE, LAPTOP];
    target.querySelector<HTMLButtonElement>('[data-testid="tx-input-device-show-names"]')!.click();
    await settle();
    expect(target.querySelector('[role="alert"]')).toBeNull();
    expect(entries()).toEqual([
      ['System default microphone', false],
      [CABLE.label, false],
      [LAPTOP.label, false],
    ]);
  });

  it('says so when the browser gives no device list at all', async () => {
    enumerateDevices.mockRejectedValue(new DOMException('Permission denied', 'NotAllowedError'));
    await loadPage();
    expect(entries()).toEqual([['System default microphone', false]]);
    expect(target.querySelector('[role="alert"]')?.textContent)
      .toContain('The browser did not give the list of audio devices');
  });

  it('says so when the choice could not be saved: it applies to this page only', async () => {
    const { Control, audioManager } = await loadPage();
    const second = document.createElement('div');
    document.body.append(second);
    const secondMount = svelte.mount(Control, { target: second });
    await settle();
    // The browser's storage refuses the write: it is full, or blocked for the site.
    const setItem = vi.spyOn(localStorage, 'setItem').mockImplementation(() => {
      throw new DOMException('Quota exceeded', 'QuotaExceededError');
    });

    pick(target, CABLE.deviceId);
    expect(localStorage.getItem(KEY)).toBeNull();
    expect(target.querySelector('[role="alert"]')?.textContent)
      .toContain('This choice could not be saved');
    // Every mounted copy says so, and this page transmits from the device just picked.
    expect(second.querySelector('[role="alert"]')?.textContent).toContain('This choice could not be saved');
    expect(await transmit(audioManager)).toMatchObject({ deviceId: { exact: CABLE.deviceId } });

    // A choice that is stored clears it.
    setItem.mockRestore();
    pick(target, LAPTOP.deviceId);
    expect(target.querySelector('[role="alert"]')).toBeNull();
    expect(second.querySelector('[role="alert"]')).toBeNull();

    svelte.unmount(secondMount);
    second.remove();
  });

  it('keeps the choice across a reload, in the picker and in the capture', async () => {
    const first = await loadPage();
    pick(target, CABLE.deviceId);
    first.audioManager.stopTx();
    svelte.unmount(mounted!);
    mounted = null;

    const { audioManager } = await loadPage();
    expect(select().value).toBe(CABLE.deviceId);
    expect(await transmit(audioManager)).toMatchObject({ deviceId: { exact: CABLE.deviceId } });
  });

  it('keeps two mounted copies (phone sheet + nested dialog) on one choice', async () => {
    const { Control } = await loadPage();
    const second = document.createElement('div');
    document.body.append(second);
    const secondMount = svelte.mount(Control, { target: second });
    await settle();

    pick(target, CABLE.deviceId);
    expect(second.querySelector<HTMLSelectElement>('[data-testid="tx-input-device-select"]')!.value)
      .toBe(CABLE.deviceId);
    pick(second, LAPTOP.deviceId);
    expect(select().value).toBe(LAPTOP.deviceId);

    svelte.unmount(secondMount);
    second.remove();
  });

  it('renders nothing where the browser offers no device list (a page over plain HTTP)', async () => {
    Object.defineProperty(globalThis, 'navigator', {
      value: { mediaDevices: { getUserMedia } }, writable: true, configurable: true,
    });
    await loadPage();
    expect(target.querySelector('[data-testid="tx-input-device"]')).toBeNull();
    expect(enumerateDevices).not.toHaveBeenCalled();
  });

  it('both looks (phone sheet and bare dialog) render exactly one chevron next to the select (MOR-6325)', async () => {
    const { Control } = await loadPage();
    const bareRoot = document.createElement('div');
    document.body.append(bareRoot);
    const bareMount = svelte.mount(Control, { target: bareRoot, props: { bare: true } });
    await settle();

    for (const root of [target, bareRoot]) {
      const chevrons = root.querySelectorAll('.tx-input-device-chevron');
      expect(chevrons).toHaveLength(1);
      const selectElement = root.querySelector<HTMLSelectElement>('[data-testid="tx-input-device-select"]')!;
      expect(selectElement.nextElementSibling).toBe(chevrons[0]);
    }

    svelte.unmount(bareMount);
    bareRoot.remove();
  });
});
