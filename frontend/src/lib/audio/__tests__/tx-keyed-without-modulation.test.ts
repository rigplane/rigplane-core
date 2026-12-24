/**
 * Probes: a capture that is open but delivers no modulation (MOR-5829).
 * They record what the page does TODAY; a probe that pins a silent case is a
 * map of the gap, not a wanted behaviour.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { TxMic } from '../tx-mic';
import { AUDIO_HEADER_SIZE, SAMPLE_RATE } from '../constants';

let context: any;
let processor: any;
let reader: any;

beforeEach(() => {
  vi.useFakeTimers();
  const track = Object.assign(new EventTarget(), { stop: vi.fn(), kind: 'audio', readyState: 'live' });
  const stream = { getTracks: () => [track], getAudioTracks: () => [track] };
  processor = { connect: vi.fn(), disconnect: vi.fn(), onaudioprocess: null };
  reader = { read: vi.fn(() => new Promise(() => {})), cancel: vi.fn().mockResolvedValue(undefined) };
  context = {
    sampleRate: SAMPLE_RATE,
    state: 'running',
    destination: {},
    resume: vi.fn(() => new Promise(() => {})),
    close: vi.fn().mockResolvedValue(undefined),
    createMediaStreamSource: vi.fn(() => ({ connect: vi.fn(), disconnect: vi.fn() })),
    createMediaStreamDestination: vi.fn(() => ({ stream })),
    createScriptProcessor: vi.fn(() => processor),
  };
  vi.stubGlobal('AudioContext', function () { return context; });
  vi.stubGlobal('navigator', { mediaDevices: { getUserMedia: vi.fn().mockResolvedValue(stream) } });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function withWebCodecs(): void {
  vi.stubGlobal('AudioEncoder', function () {
    return { configure: vi.fn(), encode: vi.fn(), close: vi.fn() };
  });
  vi.stubGlobal('MediaStreamTrackProcessor', function () {
    return { readable: { getReader: () => reader } };
  });
}

describe('capture open, no modulation (MOR-5829)', () => {
  it('control: the Opus leg ends a capture whose audio context never runs', async () => {
    withWebCodecs();
    context.state = 'suspended';
    const died = vi.fn();
    const mic = new TxMic(vi.fn(), died);
    expect(await mic.start()).toBeNull();
    await vi.advanceTimersByTimeAsync(10_000);
    expect(died).toHaveBeenCalledWith(expect.objectContaining({ category: 'context-not-running' }));
    expect(mic.active).toBe(false);
  });

  it('the PCM16 leg stays open without a frame or a word when its context never runs', async () => {
    context.state = 'suspended';
    const send = vi.fn();
    const died = vi.fn();
    const mic = new TxMic(send, died);
    expect(await mic.start()).toBeNull();
    await vi.advanceTimersByTimeAsync(10_000);
    expect(mic.codec).toBe('pcm16');
    expect(mic.active).toBe(true);
    expect(context.resume).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
    expect(died).not.toHaveBeenCalled();
    mic.stop();
  });

  it('a server switch to PCM16 onto a context that never runs reports success', async () => {
    withWebCodecs();
    const send = vi.fn();
    const died = vi.fn();
    const mic = new TxMic(send, died);
    await mic.start();
    context.state = 'suspended';
    expect(mic.applyServerCodec('pcm16', SAMPLE_RATE)).toEqual({ switched: true, error: null });
    await vi.advanceTimersByTimeAsync(10_000);
    expect(mic.active).toBe(true);
    expect(send).not.toHaveBeenCalled();
    expect(died).not.toHaveBeenCalled();
    mic.stop();
  });

  it('an Opus capture whose reader never delivers stays open without a word', async () => {
    withWebCodecs();
    const send = vi.fn();
    const died = vi.fn();
    const mic = new TxMic(send, died);
    expect(await mic.start()).toBeNull();
    await vi.advanceTimersByTimeAsync(10_000);
    expect(mic.active).toBe(true);
    expect(send).not.toHaveBeenCalled();
    expect(died).not.toHaveBeenCalled();
    mic.stop();
  });

  it('a silent input sends frames of zeros and says nothing', async () => {
    const send = vi.fn();
    const died = vi.fn();
    const mic = new TxMic(send, died);
    await mic.start();
    for (let i = 0; i < 100; i += 1) {
      processor.onaudioprocess({ inputBuffer: { getChannelData: () => new Float32Array(1024) } });
    }
    expect(send.mock.calls.length).toBeGreaterThan(100);
    for (const [frame] of send.mock.calls) {
      expect(new Uint8Array(frame as ArrayBuffer, AUDIO_HEADER_SIZE).every((byte) => byte === 0)).toBe(true);
    }
    expect(died).not.toHaveBeenCalled();
    mic.stop();
  });
});
