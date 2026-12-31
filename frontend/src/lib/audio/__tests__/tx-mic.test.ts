import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { TxMic, TxPcmResampler } from '../tx-mic';
import type { TxCaptureFailureCode } from '../tx-mic';
import { setTxMicProcessing, reloadTxMicProcessingForTests, TX_MIC_PROCESSING_KEY } from '../../stores/tx-mic-processing.svelte';
import {
  getTxInputDevice, setTxInputDevice, reloadTxInputDeviceForTests, TX_INPUT_DEVICE_KEY,
} from '../../stores/tx-input-device.svelte';
import { SAMPLE_RATE, CHANNELS, TX_BITRATE, AUDIO_HEADER_SIZE, CODEC_PCM16 } from '../constants';

const failureWith = (code: TxCaptureFailureCode, category: string, reason: string) =>
  expect.objectContaining({ code, category, reason });

let mockTrack: any, mockEncoder: any, mockReader: any;
beforeEach(() => {
  localStorage.removeItem(TX_MIC_PROCESSING_KEY);
  reloadTxMicProcessingForTests();
  localStorage.removeItem(TX_INPUT_DEVICE_KEY);
  reloadTxInputDeviceForTests();
  delete (globalThis as any).AudioContext;
  delete (globalThis as any).webkitAudioContext;
  mockTrack = Object.assign(new EventTarget(), { stop: vi.fn(), kind: 'audio' });
  mockReader = { read: vi.fn(() => new Promise(() => {})), cancel: vi.fn().mockResolvedValue(undefined) };
  mockEncoder = { configure: vi.fn(), encode: vi.fn(), close: vi.fn(), state: 'configured' };
  (globalThis as any).AudioEncoder = function (this: any) { Object.assign(this, mockEncoder); return mockEncoder; };
  (globalThis as any).MediaStreamTrackProcessor = function () {
    return { readable: { getReader: () => mockReader } };
  };
  const stream = { getTracks: () => [mockTrack], getAudioTracks: () => [mockTrack] };
  Object.defineProperty(globalThis, 'navigator', {
    value: { mediaDevices: { getUserMedia: vi.fn().mockResolvedValue(stream) } },
    writable: true, configurable: true,
  });
});
const originalNavigator = globalThis.navigator;
afterEach(() => {
  vi.restoreAllMocks();
  delete (globalThis as any).AudioEncoder;
  delete (globalThis as any).MediaStreamTrackProcessor;
  delete (globalThis as any).AudioContext;
  delete (globalThis as any).webkitAudioContext;
  Object.defineProperty(globalThis, 'navigator', {
    value: originalNavigator,
    writable: true,
    configurable: true,
  });
});

describe('TxMic', () => {
  it('detects support based on WebCodecs', () => {
    expect(TxMic.supported()).toBe(true);
    delete (globalThis as any).AudioEncoder;
    expect(TxMic.supported()).toBe(false);
  });
  it('does not report support without a microphone capture API', () => {
    Object.defineProperty(globalThis, 'navigator', {
      value: {},
      writable: true,
      configurable: true,
    });

    expect(TxMic.supported()).toBe(false);
  });
  it('errors when WebCodecs missing', async () => {
    delete (globalThis as any).AudioEncoder;
    const m = new TxMic(vi.fn());
    await expect(m.start()).resolves.toMatchObject({
      code: 'unsupported', category: 'capture-unsupported',
    });
  });
  it('requests raw mic capture: no browser voice processing (MOR-4312)', async () => {
    const m = new TxMic(vi.fn()); await m.start();
    expect(navigator.mediaDevices.getUserMedia).toHaveBeenCalledWith({
      audio: {
        channelCount: CHANNELS, sampleRate: SAMPLE_RATE,
        echoCancellation: false, noiseSuppression: false, autoGainControl: false,
      },
    });
    expect(m.active).toBe(true); m.stop();
  });
  it('requests all browser voice processing when the mode is browser (MOR-4596)', async () => {
    setTxMicProcessing('browser');
    const m = new TxMic(vi.fn()); await m.start();
    expect(navigator.mediaDevices.getUserMedia).toHaveBeenCalledWith({
      audio: {
        channelCount: CHANNELS, sampleRate: SAMPLE_RATE,
        echoCancellation: true, noiseSuppression: true, autoGainControl: true,
      },
    });
    m.stop();
  });
  it('applies a mode change from the next start and keeps raw as the default (MOR-4596)', async () => {
    const m = new TxMic(vi.fn());
    await m.start(); m.stop();
    setTxMicProcessing('browser');
    await m.start(); m.stop();
    setTxMicProcessing('raw');
    await m.start(); m.stop();
    const flags = vi.mocked(navigator.mediaDevices.getUserMedia).mock.calls
      .map(([c]) => (c?.audio as MediaTrackConstraints).echoCancellation);
    expect(flags).toEqual([false, true, false]);
  });
  it('keeps the chosen mode across a reload (MOR-4596)', async () => {
    setTxMicProcessing('browser');
    expect(localStorage.getItem(TX_MIC_PROCESSING_KEY)).toBe('browser');
    reloadTxMicProcessingForTests();
    const m = new TxMic(vi.fn()); await m.start();
    expect((vi.mocked(navigator.mediaDevices.getUserMedia).mock.calls[0]?.[0]?.audio as MediaTrackConstraints)
      .noiseSuppression).toBe(true);
    m.stop();
    localStorage.setItem(TX_MIC_PROCESSING_KEY, 'garbage');
    reloadTxMicProcessingForTests();
    await m.start();
    expect((vi.mocked(navigator.mediaDevices.getUserMedia).mock.calls[1]?.[0]?.audio as MediaTrackConstraints)
      .noiseSuppression).toBe(false);
    m.stop();
  });

  describe('TX input device (MOR-5701)', () => {
    const chosen = { deviceId: 'cable-out', label: 'CABLE Output (VB-Audio Virtual Cable)' };
    const streamOf = (track: any): MediaStream =>
      ({ getTracks: () => [track], getAudioTracks: () => [track] } as unknown as MediaStream);
    const audioOf = (call: number) =>
      (vi.mocked(navigator.mediaDevices.getUserMedia).mock.calls[call]?.[0]?.audio as MediaTrackConstraints);
    const requestedIds = () => vi.mocked(navigator.mediaDevices.getUserMedia).mock.calls
      .map(([constraints]) => (constraints?.audio as MediaTrackConstraints).deviceId);

    /** The stream the browser would open for the chosen device. */
    function chosenStream(): MediaStream {
      const track = Object.assign(new EventTarget(), {
        stop: vi.fn(), kind: 'audio', label: chosen.label,
        getSettings: vi.fn(() => ({ deviceId: chosen.deviceId, sampleRate: 48000, channelCount: 2 })),
      });
      return streamOf(track);
    }

    it('opens the chosen device by its exact id and reports it as the input', async () => {
      setTxInputDevice(chosen);
      vi.mocked(navigator.mediaDevices.getUserMedia).mockResolvedValueOnce(chosenStream());
      const mic = new TxMic(vi.fn());

      expect(await mic.start()).toBeNull();

      expect(navigator.mediaDevices.getUserMedia).toHaveBeenCalledTimes(1);
      // `ideal` would let the browser hand over another microphone without a word.
      expect(audioOf(0)).toEqual({
        channelCount: CHANNELS, sampleRate: SAMPLE_RATE,
        echoCancellation: false, noiseSuppression: false, autoGainControl: false,
        deviceId: { exact: 'cable-out' },
      });
      // The MOR-5829 facts name the device as it really opened.
      expect(mic.inputFacts).toMatchObject({ label: chosen.label, device_id: 'cable-out' });
      mic.stop();
    });

    it('with no choice asks for the default microphone exactly as before the picker', async () => {
      const mic = new TxMic(vi.fn());
      expect(await mic.start()).toBeNull();
      const audio = audioOf(0);
      expect(audio).toEqual({
        channelCount: CHANNELS, sampleRate: SAMPLE_RATE,
        echoCancellation: false, noiseSuppression: false, autoGainControl: false,
      });
      expect(audio).not.toHaveProperty('deviceId');
      mic.stop();

      // A stored value that is not a choice is no choice.
      localStorage.setItem(TX_INPUT_DEVICE_KEY, 'garbage');
      reloadTxInputDeviceForTests();
      await mic.start(); mic.stop();
      expect(audioOf(1)).not.toHaveProperty('deviceId');
    });

    it.each(['OverconstrainedError', 'NotFoundError'])(
      'a saved device the browser no longer has (%s): the default device carries the transmission and it is said',
      async (name) => {
        const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
        setTxInputDevice(chosen);
        mockTrack.label = 'Laptop Microphone';
        mockTrack.getSettings = vi.fn(() => ({ deviceId: 'laptop-mic', sampleRate: 48000, channelCount: 1 }));
        const capture = vi.mocked(navigator.mediaDevices.getUserMedia);
        capture.mockRejectedValueOnce(new DOMException('requested device not found', name));
        const fellBack = vi.fn();
        const mic = new TxMic(vi.fn(), undefined, fellBack);

        expect(await mic.start()).toBeNull();

        expect(capture).toHaveBeenCalledTimes(2);
        expect(audioOf(0).deviceId).toEqual({ exact: 'cable-out' });
        expect(audioOf(1)).not.toHaveProperty('deviceId');
        expect(mic.active).toBe(true);
        expect(fellBack).toHaveBeenCalledOnce();
        // The facts name the device that is really open: the default one.
        expect(mic.inputFacts).toMatchObject({ label: 'Laptop Microphone', device_id: 'laptop-mic' });
        // The saved choice outlives the fallback.
        expect(getTxInputDevice()).toEqual(chosen);
        expect(JSON.parse(localStorage.getItem(TX_INPUT_DEVICE_KEY)!)).toEqual(chosen);
        expect(warn).toHaveBeenCalledExactlyOnceWith(
          `[TxMic] saved TX input device not found (${name}); opening the default device`,
        );
        mic.stop();
      },
    );

    it('a stream from another microphone than the chosen device is closed and refused: nothing is adopted, the default device is not asked for, and it is said', async () => {
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
      setTxInputDevice(chosen);
      // Safari 26.3 with a USB interface: asked for the interface by its exact
      // id, answered with the built-in microphone — and the call succeeds.
      const other = Object.assign(new EventTarget(), {
        stop: vi.fn(), kind: 'audio', label: 'MacBook Pro Microphone',
        getSettings: vi.fn(() => ({ deviceId: 'laptop-mic', sampleRate: 48000, channelCount: 1 })),
      });
      const capture = vi.mocked(navigator.mediaDevices.getUserMedia);
      capture.mockResolvedValueOnce(streamOf(other));
      const died = vi.fn();
      const fellBack = vi.fn();
      const send = vi.fn();
      const mic = new TxMic(send, died, fellBack);

      await expect(mic.start()).resolves.toMatchObject({
        code: 'device-substituted', category: 'OverconstrainedError',
        reason: 'the browser opened another microphone than the TX input device chosen',
      });

      expect(other.stop).toHaveBeenCalledOnce();
      expect(capture).toHaveBeenCalledTimes(1);
      expect(mic.active).toBe(false);
      expect(mic.inputFacts).toBeNull();
      expect(mockEncoder.configure).not.toHaveBeenCalled();
      expect(send).not.toHaveBeenCalled();
      expect(died).not.toHaveBeenCalled();
      expect(fellBack).not.toHaveBeenCalled();
      // The support uplink keeps the category, and the console says what happened.
      expect(mic.lastCaptureFailureCategory).toBe('OverconstrainedError');
      expect(warn).toHaveBeenCalledExactlyOnceWith(
        '[TxMic] the browser opened another microphone than the TX input device chosen; capture not started',
      );
      // The saved choice outlives the refusal.
      expect(getTxInputDevice()).toEqual(chosen);
    });

    it.each([
      ['no getSettings', undefined],
      ['no device id in the settings', vi.fn(() => ({ sampleRate: 48000 }))],
      ['an empty device id', vi.fn(() => ({ deviceId: '' }))],
      ['a throwing getSettings', vi.fn(() => { throw new DOMException('not allowed', 'InvalidStateError'); })],
    ])('a track with %s cannot be checked and opens as before', async (_case, getSettings) => {
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
      setTxInputDevice(chosen);
      const track = Object.assign(new EventTarget(), {
        stop: vi.fn(), kind: 'audio',
        ...(getSettings === undefined ? {} : { getSettings }),
      });
      vi.mocked(navigator.mediaDevices.getUserMedia).mockResolvedValueOnce(streamOf(track));
      const mic = new TxMic(vi.fn());

      expect(await mic.start()).toBeNull();

      expect(mic.active).toBe(true);
      expect(track.stop).not.toHaveBeenCalled();
      expect(warn).not.toHaveBeenCalled();
      expect(mic.lastCaptureFailure).toBeNull();
      mic.stop();
    });

    it('a saved device missing and no default microphone either is the usual no-microphone failure', async () => {
      vi.spyOn(console, 'warn').mockImplementation(() => {});
      setTxInputDevice(chosen);
      const capture = vi.mocked(navigator.mediaDevices.getUserMedia);
      capture.mockRejectedValueOnce(new DOMException('', 'OverconstrainedError'));
      capture.mockRejectedValueOnce(new DOMException('', 'NotFoundError'));
      const fellBack = vi.fn();

      await expect(new TxMic(vi.fn(), undefined, fellBack).start()).resolves.toMatchObject({
        code: 'device-missing', category: 'NotFoundError',
      });
      expect(fellBack).not.toHaveBeenCalled();
      expect(getTxInputDevice()).toEqual(chosen);
    });

    it.each([
      ['NotAllowedError', 'permission'],
      ['NotReadableError', 'capture'],
      ['AbortError', 'capture'],
    ])('%s on the chosen device is reported, not retried on another device', async (name, code) => {
      vi.spyOn(console, 'warn').mockImplementation(() => {});
      setTxInputDevice(chosen);
      const capture = vi.mocked(navigator.mediaDevices.getUserMedia);
      capture.mockRejectedValueOnce(new DOMException('', name));
      const fellBack = vi.fn();

      await expect(new TxMic(vi.fn(), undefined, fellBack).start()).resolves.toMatchObject({ code, category: name });

      expect(capture).toHaveBeenCalledTimes(1);
      expect(fellBack).not.toHaveBeenCalled();
    });

    it('stop() while the default device is being opened cancels: the stream is closed, nothing is adopted or said', async () => {
      vi.spyOn(console, 'warn').mockImplementation(() => {});
      setTxInputDevice(chosen);
      const capture = vi.mocked(navigator.mediaDevices.getUserMedia);
      capture.mockRejectedValueOnce(new DOMException('', 'OverconstrainedError'));
      const lateTrack = Object.assign(new EventTarget(), { stop: vi.fn(), kind: 'audio' });
      let openDefault!: (stream: MediaStream) => void;
      capture.mockImplementationOnce(() => new Promise<MediaStream>((resolve) => { openDefault = resolve; }));
      const fellBack = vi.fn();
      const mic = new TxMic(vi.fn(), undefined, fellBack);

      const starting = mic.start();
      // Bounded: code that never asks for the default device fails here
      // instead of spinning for ever (a micro-task loop starves the test timeout).
      for (let turn = 0; capture.mock.calls.length < 2 && turn < 1000; turn += 1) await Promise.resolve();
      expect(capture).toHaveBeenCalledTimes(2);
      mic.stop();
      openDefault(streamOf(lateTrack));

      await expect(starting).resolves.toMatchObject({ code: 'cancelled' });
      expect(lateTrack.stop).toHaveBeenCalledOnce();
      expect(mic.active).toBe(false);
      expect(fellBack).not.toHaveBeenCalled();
    });

    it('keeps the choice across a reload, and applies a change from the next start only', async () => {
      setTxInputDevice(chosen);
      reloadTxInputDeviceForTests();
      const mic = new TxMic(vi.fn());
      await mic.start();
      expect(mic.active).toBe(true);

      // Choosing another device leaves the capture that runs alone.
      setTxInputDevice({ deviceId: 'headset', label: 'Headset Microphone' });
      expect(navigator.mediaDevices.getUserMedia).toHaveBeenCalledTimes(1);
      expect(mic.active).toBe(true);
      mic.stop();

      await mic.start(); mic.stop();
      setTxInputDevice(null);
      await mic.start(); mic.stop();
      // Three starts: the reloaded choice, the device picked while the first
      // capture ran, then the default after the choice was cleared.
      expect(requestedIds()).toEqual([{ exact: 'cable-out' }, { exact: 'headset' }, undefined]);
    });
  });
  it('handles permission denied', async () => {
    vi.mocked(navigator.mediaDevices.getUserMedia).mockRejectedValueOnce(
      new DOMException('denied', 'NotAllowedError'),
    );
    await expect(new TxMic(vi.fn()).start()).resolves.toMatchObject({
      code: 'permission', category: 'NotAllowedError', reason: 'permission denied',
    });
  });

  it('a rejection settling after stop() is the cancellation, not a refusal (MOR-3753)', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    let rejectCapture!: (reason?: unknown) => void;
    vi.mocked(navigator.mediaDevices.getUserMedia).mockImplementationOnce(
      () => new Promise<MediaStream>((_resolve, reject) => { rejectCapture = reject; }),
    );
    const mic = new TxMic(vi.fn());
    const starting = mic.start();
    mic.stop();
    rejectCapture(new DOMException('denied late', 'NotAllowedError'));

    await expect(starting).resolves.toMatchObject({
      code: 'cancelled', category: 'cancelled', reason: 'capture start cancelled',
    });
    expect(mic.lastCaptureFailureCategory).toBeNull();
    expect(warn).not.toHaveBeenCalled();
    expect(mic.active).toBe(false);
    expect(mockTrack.stop).not.toHaveBeenCalled();
  });

  it('a stream resolved after stop() is stopped and never keys or encodes (MOR-3753)', async () => {
    let resolveCapture!: (stream: MediaStream) => void;
    vi.mocked(navigator.mediaDevices.getUserMedia).mockImplementationOnce(
      () => new Promise<MediaStream>((resolve) => { resolveCapture = resolve; }),
    );
    const send = vi.fn();
    const mic = new TxMic(send);
    const starting = mic.start();
    mic.stop();
    resolveCapture({
      getTracks: () => [mockTrack], getAudioTracks: () => [mockTrack],
    } as unknown as MediaStream);

    await expect(starting).resolves.toMatchObject({
      code: 'cancelled', category: 'cancelled', reason: 'capture start cancelled',
    });
    expect(mockTrack.stop).toHaveBeenCalledOnce();
    expect(mockEncoder.configure).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
    expect(mic.active).toBe(false);
  });
  it.each([
    ['NotAllowedError', 'permission'],
    ['NotFoundError', 'device-missing'],
    ['NotReadableError', 'capture'],
    ['OverconstrainedError', 'capture'],
    ['AbortError', 'capture'],
    ['SecurityError', 'capture'],
    ['InvalidStateError', 'capture'],
    ['TypeError', 'capture'],
  ])('preserves %s without opening capture or leaking the message', async (name, code) => {
    const log = vi.spyOn(console, 'warn').mockImplementation(() => {});
    vi.mocked(navigator.mediaDevices.getUserMedia).mockRejectedValueOnce(
      new DOMException('private device label and driver details', name),
    );
    const send = vi.fn();
    const mic = new TxMic(send);

    await expect(mic.start()).resolves.toMatchObject({ code, category: name });

    expect(log).toHaveBeenCalledExactlyOnceWith(`[TxMic] getUserMedia rejected: ${name}`);
    expect(mic.lastCaptureFailureCategory).toBe(name);
    expect(mic.active).toBe(false);
    expect(mockEncoder.configure).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
    mic.stop();
    expect(mockTrack.stop).not.toHaveBeenCalled();
  });
  it.each([
    new Error('private device label'),
    { name: 'private device label', message: 'private driver details' },
    'private error text',
    null,
    undefined,
  ])('keeps unknown rejected values generic and capture closed', async (error) => {
    const log = vi.spyOn(console, 'warn').mockImplementation(() => {});
    vi.mocked(navigator.mediaDevices.getUserMedia).mockRejectedValueOnce(error);
    const send = vi.fn();
    const mic = new TxMic(send);

    await expect(mic.start()).resolves.toMatchObject({ code: 'capture', category: 'unknown' });

    expect(log).toHaveBeenCalledExactlyOnceWith('[TxMic] getUserMedia rejected: unknown');
    expect(mic.lastCaptureFailureCategory).toBe('unknown');
    expect(mic.active).toBe(false);
    expect(mockEncoder.configure).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
  });
  it('does not auto-retry failures and can start and clean up on a later user attempt', async () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    const capture = vi.mocked(navigator.mediaDevices.getUserMedia);
    capture.mockRejectedValueOnce(new DOMException('', 'NotFoundError'));
    capture.mockRejectedValueOnce(new DOMException('', 'NotReadableError'));
    const mic = new TxMic(vi.fn());

    await expect(mic.start()).resolves.toMatchObject({ code: 'device-missing', category: 'NotFoundError' });
    mic.stop();
    await expect(mic.start()).resolves.toMatchObject({ code: 'capture', category: 'NotReadableError' });
    mic.stop();
    expect(capture).toHaveBeenCalledTimes(2);
    expect(mockEncoder.configure).not.toHaveBeenCalled();
    expect(mockTrack.stop).not.toHaveBeenCalled();

    await expect(mic.start()).resolves.toBeNull();
    expect(capture).toHaveBeenCalledTimes(3);
    expect(mic.active).toBe(true);
    expect(mockEncoder.configure).toHaveBeenCalledOnce();
    mic.stop();
    expect(mic.active).toBe(false);
    expect(mockTrack.stop).toHaveBeenCalledOnce();
    expect(mockReader.cancel).toHaveBeenCalledOnce();
    expect(mockEncoder.close).toHaveBeenCalledOnce();
  });
  it('configures encoder correctly', async () => {
    const m = new TxMic(vi.fn()); await m.start();
    expect(mockEncoder.configure).toHaveBeenCalledWith({
      codec: 'opus', sampleRate: SAMPLE_RATE, numberOfChannels: CHANNELS, bitrate: TX_BITRATE,
    });
    m.stop();
  });

  describe('typed capture failures (MOR-4602)', () => {
    it('resolves an encoder-init failure and tears the capture down when the encoder constructor throws', async () => {
      (globalThis as any).AudioEncoder = function () { throw new Error('boom'); };
      const send = vi.fn();
      const mic = new TxMic(send);

      const failure = await mic.start();

      expect(failure).toMatchObject({ code: 'encoder', category: 'encoder-init' });
      expect(failure?.reason).toBe('encoder init failed: boom');
      expect(mic.active).toBe(false);
      expect(mockTrack.stop).toHaveBeenCalled();
      expect(mockReader.cancel).toHaveBeenCalled();
      expect(send).not.toHaveBeenCalled();
      // lastCaptureFailure carries the category and the failure timestamp.
      expect(mic.lastCaptureFailure?.category).toBe('encoder-init');
      expect(mic.lastCaptureFailure?.at).toEqual(expect.any(Number));
    });

    it('resolves a pcm-context-init failure when the PCM AudioContext constructor throws', async () => {
      delete (globalThis as any).AudioEncoder;
      delete (globalThis as any).MediaStreamTrackProcessor;
      (globalThis as any).AudioContext = function () { throw new Error('no audio device'); };
      const send = vi.fn();
      const mic = new TxMic(send);

      await expect(mic.start()).resolves.toMatchObject({
        code: 'capture', category: 'pcm-context-init',
        reason: 'audio context init failed: no audio device',
      });

      expect(mic.active).toBe(false);
      expect(mockTrack.stop).toHaveBeenCalled();
      expect(send).not.toHaveBeenCalled();
    });

    it('resolves a sample-rate failure when the device rate is not SAMPLE_RATE', async () => {
      delete (globalThis as any).AudioEncoder;
      delete (globalThis as any).MediaStreamTrackProcessor;
      const context = {
        sampleRate: 44100,
        destination: {},
        close: vi.fn().mockResolvedValue(undefined),
        createMediaStreamSource: vi.fn(),
        createScriptProcessor: vi.fn(),
      };
      (globalThis as any).AudioContext = vi.fn(function () { return context; });
      const mic = new TxMic(vi.fn());

      await expect(mic.start()).resolves.toMatchObject({
        code: 'sample-rate', category: 'sample-rate',
        reason: 'unsupported mic sample rate 44100 Hz',
      });

      expect(mic.active).toBe(false);
      expect(context.close).toHaveBeenCalled();
      expect(context.createMediaStreamSource).not.toHaveBeenCalled();
    });

    it('reports a device-lost failure through onCaptureDied when the track ends mid-capture', async () => {
      const died = vi.fn();
      const mic = new TxMic(vi.fn(), died);
      expect(await mic.start()).toBeNull();

      mockTrack.dispatchEvent(new Event('ended'));

      expect(died).toHaveBeenCalledWith(failureWith('device-lost', 'track-ended', 'microphone track ended'));
      expect(mic.active).toBe(false);
      expect(mic.lastCaptureFailure?.code).toBe('device-lost');
    });

    it.each([
      ['NotAllowedError', 'permission'],
      ['NotFoundError', 'device-missing'],
    ])('classifies getUserMedia %s as code %s', async (name, code) => {
      vi.spyOn(console, 'warn').mockImplementation(() => {});
      vi.mocked(navigator.mediaDevices.getUserMedia).mockRejectedValueOnce(
        new DOMException('', name),
      );
      await expect(new TxMic(vi.fn()).start()).resolves.toMatchObject({ code, category: name });
    });
  });
  describe('device-independent Opus capture (MOR-4594)', () => {
    // getUserMedia constraints are hints: a 44.1 kHz stereo device must still
    // reach the 48 kHz mono encoder through a context created at SAMPLE_RATE.
    function installContext(rate = SAMPLE_RATE) {
      const convertedTrack = Object.assign(new EventTarget(), { stop: vi.fn(), kind: 'audio' });
      const source = { connect: vi.fn(), disconnect: vi.fn() };
      const destination: any = {
        channelCount: 2, channelCountMode: 'max',
        stream: { getAudioTracks: () => [convertedTrack], getTracks: () => [convertedTrack] },
      };
      const context = {
        sampleRate: rate,
        state: 'running' as AudioContextState,
        createMediaStreamSource: vi.fn(() => source),
        createMediaStreamDestination: vi.fn(() => destination),
        resume: vi.fn().mockResolvedValue(undefined),
        close: vi.fn().mockResolvedValue(undefined),
      };
      const ctor = vi.fn(function () { return context; });
      (globalThis as any).AudioContext = ctor;
      return { context, ctor, source, destination, convertedTrack };
    }
    function spyProcessor() {
      const created = vi.fn();
      (globalThis as any).MediaStreamTrackProcessor = function (init: unknown) {
        created(init);
        return { readable: { getReader: () => mockReader } };
      };
      return created;
    }

    it('feeds the encoder a 48 kHz mono track made by a SAMPLE_RATE context', async () => {
      const { context, ctor, source, destination, convertedTrack } = installContext();
      const created = spyProcessor();
      const m = new TxMic(vi.fn());

      expect(await m.start()).toBeNull();
      expect(ctor).toHaveBeenCalledWith({ sampleRate: SAMPLE_RATE });
      expect(source.connect).toHaveBeenCalledWith(destination);
      expect(destination.channelCount).toBe(CHANNELS);
      expect(destination.channelCountMode).toBe('explicit');
      expect(created).toHaveBeenCalledWith({ track: convertedTrack });
      expect(mockEncoder.configure).toHaveBeenCalledWith(
        expect.objectContaining({ sampleRate: SAMPLE_RATE, numberOfChannels: CHANNELS }),
      );
      m.stop();
      expect(context.close).toHaveBeenCalled();
      expect(mockTrack.stop).toHaveBeenCalled();
    });

    it('falls back to the raw track when the context cannot run at the encoder rate', async () => {
      const { context } = installContext(44100);
      const created = spyProcessor();
      const m = new TxMic(vi.fn());

      expect(await m.start()).toBeNull();
      expect(created).toHaveBeenCalledWith({ track: mockTrack });
      expect(context.close).toHaveBeenCalled();
      m.stop();
    });

    it('uses the raw track when the context constructor refuses, and a retry still encodes', async () => {
      const { ctor } = installContext();
      ctor.mockImplementationOnce(function () { throw new DOMException('rate', 'NotSupportedError'); });
      const created = spyProcessor();
      vi.spyOn(console, 'warn').mockImplementation(() => {});
      const m = new TxMic(vi.fn());

      expect(await m.start()).toBeNull();
      expect(created).toHaveBeenCalledWith({ track: mockTrack });
      m.stop();
      expect(await m.start()).toBeNull();
      expect(mockEncoder.configure).toHaveBeenCalledTimes(2);
      m.stop();
    });

    it('closes a half-built graph and uses the raw track when node setup throws', async () => {
      const { context } = installContext();
      context.createMediaStreamDestination.mockImplementation(() => { throw new Error('graph'); });
      const created = spyProcessor();
      vi.spyOn(console, 'warn').mockImplementation(() => {});
      const m = new TxMic(vi.fn());

      expect(await m.start()).toBeNull();
      expect(created).toHaveBeenCalledWith({ track: mockTrack });
      expect(context.close).toHaveBeenCalled();
      m.stop();
    });

    it('ends the capture when the context cannot resume', async () => {
      const { context } = installContext();
      context.resume.mockRejectedValue(new Error('blocked'));
      const died = vi.fn();
      const m = new TxMic(vi.fn(), died);

      expect(await m.start()).toBeNull();
      await vi.waitFor(() => expect(died).toHaveBeenCalledWith(failureWith(
        'capture', 'context-resume', 'audio context resume failed: Error: blocked',
      )));
      expect(m.active).toBe(false);
      expect(mockTrack.stop).toHaveBeenCalled();
      expect(context.close).toHaveBeenCalled();
    });

    describe('context that never starts (no user gesture behind PTT)', () => {
      beforeEach(() => { vi.useFakeTimers(); });
      afterEach(() => { vi.useRealTimers(); });

      it('keeps the capture when the context is running by the deadline', async () => {
        installContext();
        const died = vi.fn();
        const m = new TxMic(vi.fn(), died);
        expect(await m.start()).toBeNull();

        await vi.advanceTimersByTimeAsync(1000);

        expect(died).not.toHaveBeenCalled();
        expect(m.active).toBe(true);
        m.stop();
      });

      it('ends the capture when resume never settles and the context stays suspended', async () => {
        const { context } = installContext();
        context.state = 'suspended';
        context.resume.mockReturnValue(new Promise(() => {}));
        const died = vi.fn();
        const m = new TxMic(vi.fn(), died);
        expect(await m.start()).toBeNull();

        await vi.advanceTimersByTimeAsync(499);
        expect(died).not.toHaveBeenCalled();
        await vi.advanceTimersByTimeAsync(1);

        expect(died).toHaveBeenCalledExactlyOnceWith(failureWith(
          'capture', 'context-not-running', 'audio context not running (suspended)',
        ));
        expect(m.active).toBe(false);
        expect(mockTrack.stop).toHaveBeenCalled();
        expect(context.close).toHaveBeenCalled();
      });

      it('keeps the capture when the context starts running at 400 ms', async () => {
        const { context } = installContext();
        context.state = 'suspended';
        context.resume.mockReturnValue(new Promise(() => {}));
        const died = vi.fn();
        const m = new TxMic(vi.fn(), died);
        expect(await m.start()).toBeNull();

        await vi.advanceTimersByTimeAsync(400);
        context.state = 'running';
        await vi.advanceTimersByTimeAsync(600);

        expect(died).not.toHaveBeenCalled();
        expect(m.active).toBe(true);
        m.stop();
      });

      it('a stop before the deadline leaves no late failure', async () => {
        const { context } = installContext();
        context.state = 'suspended';
        context.resume.mockReturnValue(new Promise(() => {}));
        const died = vi.fn();
        const m = new TxMic(vi.fn(), died);
        expect(await m.start()).toBeNull();
        m.stop();
        installContext();
        expect(await m.start()).toBeNull();

        await vi.advanceTimersByTimeAsync(1000);

        expect(died).not.toHaveBeenCalled();
        expect(m.active).toBe(true);
        m.stop();
      });

      it('a codec switch before the deadline leaves no late failure', async () => {
        const { context } = installContext();
        context.state = 'suspended';
        context.resume.mockReturnValue(new Promise(() => {}));
        (context as any).createScriptProcessor = vi.fn(() => ({
          connect: vi.fn(), disconnect: vi.fn(), onaudioprocess: null,
        }));
        (context as any).destination = {};
        const died = vi.fn();
        const m = new TxMic(vi.fn(), died);
        expect(await m.start()).toBeNull();
        expect(m.applyServerCodec('pcm16')).toEqual({ switched: true, error: null });

        await vi.advanceTimersByTimeAsync(1000);

        expect(died).not.toHaveBeenCalled();
        expect(m.active).toBe(true);
        expect(m.codec).toBe('pcm16');
        m.stop();
      });
    });

    it('ignores a resume failure from an Opus context a newer start retired', async () => {
      const first = installContext();
      let rejectOld!: (e: Error) => void;
      first.context.resume.mockReturnValue(new Promise((_, reject) => { rejectOld = reject; }));
      const died = vi.fn();
      const m = new TxMic(vi.fn(), died);
      expect(await m.start()).toBeNull();
      m.stop();
      installContext();
      expect(await m.start()).toBeNull();

      rejectOld(new Error('late'));
      await Promise.resolve(); await Promise.resolve();

      expect(died).not.toHaveBeenCalled();
      expect(m.active).toBe(true);
      m.stop();
    });

    it('ignores a resume failure from the Opus context a codec switch retired', async () => {
      const { context } = installContext();
      let rejectOld!: (e: Error) => void;
      context.resume.mockReturnValue(new Promise((_, reject) => { rejectOld = reject; }));
      (context as any).createScriptProcessor = vi.fn(() => ({
        connect: vi.fn(), disconnect: vi.fn(), onaudioprocess: null,
      }));
      (context as any).destination = {};
      const died = vi.fn();
      const m = new TxMic(vi.fn(), died);
      expect(await m.start()).toBeNull();
      expect(m.applyServerCodec('pcm16')).toEqual({ switched: true, error: null });

      rejectOld(new Error('late'));
      await Promise.resolve(); await Promise.resolve();

      expect(died).not.toHaveBeenCalled();
      expect(m.active).toBe(true);
      expect(m.codec).toBe('pcm16');
      m.stop();
    });

    it('does not stay half-started when the encoder refuses its configuration', async () => {
      installContext();
      mockEncoder.configure.mockImplementation(() => { throw new Error('unsupported config'); });
      const m = new TxMic(vi.fn());

      await expect(m.start()).resolves.toMatchObject({
        code: 'encoder', category: 'encoder-configure',
        reason: 'encoder configure failed: unsupported config',
      });
      expect(m.active).toBe(false);
      expect(mockTrack.stop).toHaveBeenCalled();
    });

    it('keeps the PCM16 path at the encoder rate and mono', async () => {
      delete (globalThis as any).AudioEncoder;
      delete (globalThis as any).MediaStreamTrackProcessor;
      const { context, ctor } = installContext();
      const processor = { connect: vi.fn(), disconnect: vi.fn(), onaudioprocess: null };
      (context as any).createScriptProcessor = vi.fn(() => processor);
      (context as any).destination = {};
      const m = new TxMic(vi.fn());

      expect(await m.start()).toBeNull();
      expect(ctor).toHaveBeenCalledWith({ sampleRate: SAMPLE_RATE });
      expect((context as any).createScriptProcessor).toHaveBeenCalledWith(1024, CHANNELS, CHANNELS);
      m.stop();
    });
  });

  // MOR-5829: a transmission that ends with no frame has to name the input
  // that was opened. The facts are read from the device track (never the
  // converted track the encoder consumes) as the device really runs.
  describe('TX input facts (MOR-5829)', () => {
    beforeEach(() => { vi.useFakeTimers(); });
    afterEach(() => { vi.useRealTimers(); });

    function installContext(state: AudioContextState, rate = SAMPLE_RATE) {
      const convertedTrack = Object.assign(new EventTarget(), { stop: vi.fn(), kind: 'audio' });
      const context = {
        sampleRate: rate,
        state,
        destination: {},
        createMediaStreamSource: vi.fn(() => ({ connect: vi.fn(), disconnect: vi.fn() })),
        createMediaStreamDestination: vi.fn(() => ({
          channelCount: 2, channelCountMode: 'max',
          stream: { getAudioTracks: () => [convertedTrack], getTracks: () => [convertedTrack] },
        })),
        createScriptProcessor: vi.fn(() => ({ connect: vi.fn(), disconnect: vi.fn(), onaudioprocess: null })),
        resume: vi.fn().mockResolvedValue(undefined),
        close: vi.fn().mockResolvedValue(undefined),
      };
      (globalThis as any).AudioContext = function () { return context; };
      return context;
    }

    it('reports the opened device as it really runs, not as it was requested', async () => {
      installContext('suspended');
      mockTrack.label = 'CABLE Output (VB-Audio Virtual Cable)';
      mockTrack.getSettings = vi.fn(() => ({ deviceId: 'a1b2c3', sampleRate: 44100, channelCount: 2 }));
      const m = new TxMic(vi.fn());

      expect(await m.start()).toBeNull();
      expect(m.inputFacts).toEqual({
        label: 'CABLE Output (VB-Audio Virtual Cable)',
        device_id: 'a1b2c3',
        sample_rate: 44100,
        channels: 2,
        context_state: 'suspended',
      });
      m.stop();
      expect(m.inputFacts).toBeNull();
    });

    it('names the PCM16 capture context and falls back to its rate', async () => {
      delete (globalThis as any).AudioEncoder;
      delete (globalThis as any).MediaStreamTrackProcessor;
      installContext('running');
      mockTrack.label = 'Microphone Array (Realtek)';
      const m = new TxMic(vi.fn());

      expect(await m.start()).toBeNull();
      expect(m.codec).toBe('pcm16');
      expect(m.inputFacts).toEqual({
        label: 'Microphone Array (Realtek)', device_id: null,
        sample_rate: SAMPLE_RATE, channels: null, context_state: 'running',
      });
      m.stop();
    });

    it('says none when the raw track feeds the encoder and the engine reports no device facts', async () => {
      const m = new TxMic(vi.fn());

      expect(await m.start()).toBeNull();
      expect(m.inputFacts).toEqual({
        label: '', device_id: null, sample_rate: null, channels: null, context_state: 'none',
      });
      m.stop();
    });

    it('reports no device facts when getSettings throws, and the capture stays up', async () => {
      mockTrack.getSettings = vi.fn(() => { throw new DOMException('not allowed', 'InvalidStateError'); });
      const m = new TxMic(vi.fn());

      expect(await m.start()).toBeNull();
      expect(m.inputFacts).toEqual({
        label: '', device_id: null, sample_rate: null, channels: null, context_state: 'none',
      });
      expect(m.active).toBe(true);
      m.stop();
    });

    it('is null before a capture opened', () => {
      expect(new TxMic(vi.fn()).inputFacts).toBeNull();
    });
  });

  it('cleans up all resources on stop', async () => {
    const m = new TxMic(vi.fn()); await m.start(); m.stop();
    expect(mockTrack.stop).toHaveBeenCalled();
    expect(mockReader.cancel).toHaveBeenCalled();
    expect(mockEncoder.close).toHaveBeenCalled();
    expect(m.active).toBe(false);
  });
  it('is idempotent on double start', async () => {
    const m = new TxMic(vi.fn()); await m.start();
    expect(await m.start()).toBeNull();
    expect(navigator.mediaDevices.getUserMedia).toHaveBeenCalledTimes(1); m.stop();
  });

  it('falls back to PCM16 capture when WebCodecs are unavailable', async () => {
    delete (globalThis as any).AudioEncoder;
    delete (globalThis as any).MediaStreamTrackProcessor;
    let processor: any;
    const source = { connect: vi.fn(), disconnect: vi.fn() };
    const context = {
      sampleRate: SAMPLE_RATE,
      destination: {},
      createMediaStreamSource: vi.fn(() => source),
      createScriptProcessor: vi.fn(() => {
        processor = { connect: vi.fn(), disconnect: vi.fn(), onaudioprocess: null };
        return processor;
      }),
      close: vi.fn().mockResolvedValue(undefined),
    };
    (globalThis as any).AudioContext = vi.fn(function () { return context; });
    const sent = vi.fn();
    const m = new TxMic(sent);

    expect(await m.start()).toBeNull();
    processor.onaudioprocess({
      inputBuffer: { getChannelData: () => new Float32Array(960).fill(0.25) },
    });

    expect(sent).toHaveBeenCalledOnce();
    const packet = sent.mock.calls[0][0] as ArrayBuffer;
    const header = new DataView(packet);
    expect(header.getUint8(1)).toBe(CODEC_PCM16);
    expect(packet.byteLength).toBe(AUDIO_HEADER_SIZE + 960 * 2);
    // MOR-4312: the raw capture request and the captured samples reaching the
    // frame sink (the WebSocket send) in one pass.
    expect(navigator.mediaDevices.getUserMedia).toHaveBeenCalledWith({
      audio: expect.objectContaining({
        echoCancellation: false, noiseSuppression: false, autoGainControl: false,
      }),
    });
    expect(header.getInt16(AUDIO_HEADER_SIZE, true)).toBe(Math.round(0.25 * 0x7fff));
    m.stop();
    expect(context.close).toHaveBeenCalled();
  });

  describe('secure context (MOR-2845)', () => {
    afterEach(() => {
      // jsdom on localhost reports a secure context; pin that back so the
      // fast-pool neighbours are unaffected by the insecure-context case.
      Object.defineProperty(window, 'isSecureContext', { value: true, configurable: true });
    });

    it('blames the connection, not the browser, on a plain-HTTP page', async () => {
      Object.defineProperty(window, 'isSecureContext', { value: false, configurable: true });
      await expect(new TxMic(vi.fn()).start()).resolves.toMatchObject({
        code: 'insecure-context', category: 'insecure-context', reason: 'insecure context',
      });
    });

    it('still blames the browser when a secure context lacks getUserMedia', async () => {
      Object.defineProperty(window, 'isSecureContext', { value: true, configurable: true });
      Object.defineProperty(globalThis, 'navigator', {
        value: {},
        writable: true, configurable: true,
      });
      await expect(new TxMic(vi.fn()).start()).resolves.toMatchObject({
        code: 'unsupported', category: 'capture-unsupported',
      });
    });
  });

  describe('streaming PCM resampler (MOR-5849)', () => {
    it('chunked 44.1 kHz input matches a whole-signal resample with no boundary steps', () => {
      const inRate = 44100, outRate = 48000, freq = 1000, seconds = 1;
      const input: number[] = [];
      for (let n = 0; n < inRate * seconds; n += 1) {
        input.push(0.5 * Math.sin((2 * Math.PI * freq * n) / inRate));
      }
      const step = inRate / outRate;
      const frameSamples = 960;
      const wholeLen = Math.floor((input.length - 2) / step) + 1;
      const wholeOut = new TxPcmResampler().push(input, wholeLen, step);
      expect(wholeOut).toHaveLength(1);
      const whole = wholeOut[0] as Float32Array;

      const chunked = new TxPcmResampler();
      const frames: number[] = [];
      for (let at = 0; at < input.length; at += 1024) {
        for (const frame of chunked.push(input.slice(at, at + 1024), frameSamples, step)) {
          frames.push(...frame);
        }
      }
      const common = Math.min(whole.length, frames.length);
      let diff = 0;
      for (let i = 0; i < common; i += 1) {
        diff = Math.max(diff, Math.abs((whole[i] ?? 0) - (frames[i] ?? 0)));
      }
      expect(diff).toBeLessThan(1e-6);
      let stepMax = 0;
      for (let i = 1; i < frames.length; i += 1) {
        stepMax = Math.max(stepMax, Math.abs((frames[i] ?? 0) - (frames[i - 1] ?? 0)));
      }
      // A 0.5-amplitude 1 kHz tone at 48 kHz steps ~0.065 per sample.
      expect(stepMax).toBeLessThan(0.1);
    });

    it('emits identical output for different chunkings of the same 44.1 kHz signal', () => {
      const inRate = 44100, outRate = 48000, freq = 1000, seconds = 1;
      const input: number[] = [];
      for (let n = 0; n < inRate * seconds; n += 1) {
        input.push(0.5 * Math.sin((2 * Math.PI * freq * n) / inRate));
      }
      const step = inRate / outRate;
      const frameSamples = 960;
      const resample = (chunkSize: number): number[] => {
        const resampler = new TxPcmResampler();
        const out: number[] = [];
        for (let at = 0; at < input.length; at += chunkSize) {
          for (const frame of resampler.push(input.slice(at, at + chunkSize), frameSamples, step)) {
            out.push(...frame);
          }
        }
        return out;
      };
      // 882 is the chunk end that clamped the last sample to its left
      // neighbour before the right one had arrived.
      const first = resample(882);
      expect(first.length).toBeGreaterThan(0);
      for (const chunkSize of [100, 1024, 4410, input.length]) {
        expect(resample(chunkSize)).toEqual(first);
      }
    });

    it('a 48 kHz tone in 20 ms chunks has no step at chunk boundaries', () => {
      const inRate = 48000, outRate = 16000, freq = 440, seconds = 1;
      const input: number[] = [];
      for (let n = 0; n < inRate * seconds; n += 1) {
        input.push(0.5 * Math.sin((2 * Math.PI * freq * n) / inRate));
      }
      const step = inRate / outRate;
      const frameSamples = Math.floor(outRate * 0.02);
      const chunkSamples = Math.floor(inRate * 0.02);
      const resampler = new TxPcmResampler();
      const out: number[] = [];
      for (let at = 0; at < input.length; at += chunkSamples) {
        for (const frame of resampler.push(input.slice(at, at + chunkSamples), frameSamples, step)) {
          out.push(...frame);
        }
      }
      expect(out.length).toBe((input.length * outRate) / inRate);
      let boundaryMax = 0, interiorMax = 0;
      for (let i = 1; i < out.length; i += 1) {
        const diff = Math.abs((out[i] ?? 0) - (out[i - 1] ?? 0));
        if (i % frameSamples === 0) boundaryMax = Math.max(boundaryMax, diff);
        else interiorMax = Math.max(interiorMax, diff);
      }
      expect(boundaryMax).toBeGreaterThan(0);
      expect(boundaryMax).toBeLessThanOrEqual(interiorMax);
    });
  });

  describe('PCM16 leg follows the server-named rate on an opus answer (MOR-1794)', () => {
    // A browser without main-thread MediaStreamTrackProcessor (Firefox,
    // Safari) captures through the PCM16 leg even when the ack says `opus`.
    // The ack's rate is the rate the radio plays PCM16 at, so the emitted
    // frames must be at that rate — not the 48 kHz they were captured at.
    function installPcmContext() {
      let processor: any = null;
      const source = { connect: vi.fn(), disconnect: vi.fn() };
      const context = {
        sampleRate: SAMPLE_RATE,
        destination: {},
        createMediaStreamSource: vi.fn(() => source),
        createScriptProcessor: vi.fn(() => {
          processor = { connect: vi.fn(), disconnect: vi.fn(), onaudioprocess: null };
          return processor;
        }),
        close: vi.fn().mockResolvedValue(undefined),
      };
      (globalThis as any).AudioContext = vi.fn(function () { return context; });
      return { getProcessor: () => processor };
    }

    function withoutWebCodecs() {
      delete (globalThis as any).AudioEncoder;
      delete (globalThis as any).MediaStreamTrackProcessor;
    }

    /** A continuous sine at `freq` Hz, as the 48 kHz capture would deliver it. */
    function toneChunk(freq: number, sampleCount: number, fromSample: number): Float32Array {
      const chunk = new Float32Array(sampleCount);
      for (let i = 0; i < sampleCount; i += 1) {
        chunk[i] = 0.5 * Math.sin((2 * Math.PI * freq * (fromSample + i)) / SAMPLE_RATE);
      }
      return chunk;
    }

    function drive(processor: any, freq: number, chunks: number, cursor: { n: number }): void {
      for (let c = 0; c < chunks; c += 1) {
        processor.onaudioprocess({
          inputBuffer: { getChannelData: () => toneChunk(freq, 1024, cursor.n) },
        });
        cursor.n += 1024;
      }
    }

    function payloadSamples(packet: ArrayBuffer): Float32Array {
      const view = new DataView(packet);
      const count = (packet.byteLength - AUDIO_HEADER_SIZE) / 2;
      const out = new Float32Array(count);
      for (let i = 0; i < count; i += 1) {
        out[i] = view.getInt16(AUDIO_HEADER_SIZE + i * 2, true) / 0x8000;
      }
      return out;
    }

    /** Rising zero crossings per second: the tone frequency at `sampleRate`. */
    function toneHz(samples: ArrayLike<number>, sampleRate: number): number {
      let rising = 0;
      for (let i = 1; i < samples.length; i += 1) {
        if ((samples[i - 1] ?? 0) < 0 && (samples[i] ?? 0) >= 0) rising += 1;
      }
      return (rising * sampleRate) / samples.length;
    }

    function checkFramesAt(sent: ReturnType<typeof vi.fn>, rate: number, freq: number): void {
      expect(sent).toHaveBeenCalled();
      const expected = Math.floor(rate * 0.02);
      const out: number[] = [];
      for (const [packet] of sent.mock.calls as [ArrayBuffer][]) {
        const header = new DataView(packet);
        expect(header.getUint8(1)).toBe(CODEC_PCM16);
        expect(header.getUint16(4, true)).toBe(rate / 100);
        expect(packet.byteLength).toBe(AUDIO_HEADER_SIZE + expected * 2);
        out.push(...payloadSamples(packet));
      }
      // Over a second of tone, so the frequency read below means something.
      expect(out.length).toBeGreaterThan(rate);
      // Heard at the header rate the pitch must still be the input pitch: a
      // 1000 Hz tone the radio plays slow would come out at 333 Hz (MOR-1794).
      expect(Math.abs(toneHz(out, rate) - freq)).toBeLessThan(30);
    }

    it.each([8000, 16000, 24000])(
      'an opus answer naming %i Hz puts the PCM16 frames at that rate from the first frame',
      async (rate) => {
        withoutWebCodecs();
        const { getProcessor } = installPcmContext();
        const sent = vi.fn();
        const mic = new TxMic(sent);

        expect(mic.applyServerCodec('opus', rate)).toEqual({ switched: false, error: null });
        expect(await mic.start()).toBeNull();

        drive(getProcessor(), 1000, 60, { n: 0 });
        checkFramesAt(sent, rate, 1000);
        mic.stop();
      },
    );

    it.each([8000, 16000, 24000])(
      'an opus answer naming %i Hz arriving after capture started moves the running PCM16 leg to it',
      async (rate) => {
        withoutWebCodecs();
        const { getProcessor } = installPcmContext();
        const sent = vi.fn();
        const mic = new TxMic(sent);
        expect(await mic.start()).toBeNull();
        const processor = getProcessor();

        // Before the ack the leg emits at the capture rate, as before.
        const cursor = { n: 0 };
        drive(processor, 1000, 5, cursor);
        expect(sent).toHaveBeenCalled();
        for (const [packet] of sent.mock.calls as [ArrayBuffer][]) {
          expect(new DataView(packet).getUint16(4, true)).toBe(SAMPLE_RATE / 100);
          expect(packet.byteLength).toBe(AUDIO_HEADER_SIZE + 960 * 2);
        }

        expect(mic.applyServerCodec('opus', rate)).toEqual({ switched: false, error: null });
        sent.mockClear();
        drive(processor, 1000, 60, cursor);
        checkFramesAt(sent, rate, 1000);
        mic.stop();
      },
    );

    it('an opus answer naming 48000 leaves the frames unchanged (passes before and after this fix)', async () => {
      withoutWebCodecs();
      const { getProcessor } = installPcmContext();
      const sent = vi.fn();
      const mic = new TxMic(sent);

      expect(mic.applyServerCodec('opus', SAMPLE_RATE)).toEqual({ switched: false, error: null });
      expect(await mic.start()).toBeNull();

      drive(getProcessor(), 1000, 60, { n: 0 });
      checkFramesAt(sent, SAMPLE_RATE, 1000);
      mic.stop();
    });
  });

  it('uses legacy WebKit getUserMedia for PCM16 fallback', async () => {
    delete (globalThis as any).AudioEncoder;
    delete (globalThis as any).MediaStreamTrackProcessor;
    const stream = { getTracks: () => [mockTrack], getAudioTracks: () => [mockTrack] };
    const legacyGetUserMedia = vi.fn((_constraints, success) => success(stream));
    Object.defineProperty(globalThis, 'navigator', {
      value: { webkitGetUserMedia: legacyGetUserMedia },
      writable: true,
      configurable: true,
    });
    const context = {
      sampleRate: SAMPLE_RATE,
      destination: {},
      createMediaStreamSource: vi.fn(() => ({ connect: vi.fn(), disconnect: vi.fn() })),
      createScriptProcessor: vi.fn(() => ({ connect: vi.fn(), disconnect: vi.fn(), onaudioprocess: null })),
      close: vi.fn().mockResolvedValue(undefined),
    };
    (globalThis as any).webkitAudioContext = vi.fn(function () { return context; });

    const m = new TxMic(vi.fn());

    expect(TxMic.supported()).toBe(true);
    expect(await m.start()).toBeNull();
    expect(legacyGetUserMedia).toHaveBeenCalledWith(
      {
        audio: {
        channelCount: CHANNELS, sampleRate: SAMPLE_RATE,
        echoCancellation: false, noiseSuppression: false, autoGainControl: false,
      },
      },
      expect.any(Function),
      expect.any(Function),
    );
    m.stop();
  });
});
