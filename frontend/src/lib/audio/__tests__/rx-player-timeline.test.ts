import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { RxPlayer } from '../rx-player';
import { AUDIO_HEADER_SIZE, CODEC_PCM16, MSG_TYPE_RX, SAMPLE_RATE } from '../constants';

// MOR-6858 baseline: where RxPlayer schedules each 20 ms of received media on
// the AudioContext clock. Measured at AudioBufferSourceNode.start() of a fake
// context, not at a sound card.

const FRAME = 960;
const FRAME_S = FRAME / SAMPLE_RATE;
const NET_DELAY_S = 0.03;

type Scheduled = { media: number; at: number };
type Arrival = { at: number; index: number };

let ctx: { currentTime: number } & Record<string, unknown>;
let scheduled: Scheduled[];

beforeEach(() => {
  scheduled = [];
  const node = () => ({ connect: vi.fn(), gain: { value: 1 }, pan: { value: 0 }, curve: null, oversample: 'none' });
  ctx = {
    state: 'running', sampleRate: SAMPLE_RATE, currentTime: 0, destination: {},
    resume: async () => undefined, close: async () => undefined,
    createGain: node, createStereoPanner: node, createChannelSplitter: node, createWaveShaper: node,
    createBuffer: (channels: number, length: number, rate: number) => {
      const planes = Array.from({ length: channels }, () => new Float32Array(length));
      return { duration: length / rate, length, numberOfChannels: channels, getChannelData: (c: number) => planes[c] };
    },
    createBufferSource: () => {
      const src = {
        buffer: null as null | { getChannelData: (c: number) => Float32Array },
        connect: vi.fn(), stop: vi.fn(), addEventListener: vi.fn(),
        start: (at: number) => {
          // The first sample carries the frame index.
          scheduled.push({ media: Math.round(src.buffer!.getChannelData(0)[0] * 32768) * FRAME_S, at });
        },
      };
      return src;
    },
  };
  vi.stubGlobal('AudioContext', function () { return ctx; });
});
afterEach(() => vi.unstubAllGlobals());

function frame(index: number): ArrayBuffer {
  const buf = new ArrayBuffer(AUDIO_HEADER_SIZE + FRAME * 2);
  const v = new DataView(buf);
  v.setUint8(0, MSG_TYPE_RX); v.setUint8(1, CODEC_PCM16);
  v.setUint16(2, index & 0xffff, true);
  v.setUint16(4, SAMPLE_RATE / 100, true); v.setUint8(6, 1); v.setUint8(7, 20);
  v.setInt16(AUDIO_HEADER_SIZE, index, true);
  return buf;
}

/** Latency (ms) of every scheduled frame against its own media time. */
function replay(arrivals: Arrival[]): { latencyMs: number[]; backward: number; overlapMs: number } {
  const player = new RxPlayer();
  player.start();
  for (const { at, index } of [...arrivals].sort((a, b) => a.at - b.at)) {
    ctx.currentTime = at;
    player.feed(frame(index));
  }
  player.stop();
  let backward = 0;
  let overlapMs = 0;
  scheduled.forEach((s, i) => {
    if (i === 0) return;
    if (s.media <= scheduled[i - 1].media) backward++;
    overlapMs += Math.max(0, scheduled[i - 1].at + FRAME_S - s.at) * 1000;
  });
  return { latencyMs: scheduled.map((s) => Math.round((s.at - s.media) * 1000)), backward, overlapMs };
}

const steady = (count: number, keep: (index: number) => boolean = () => true): Arrival[] =>
  Array.from({ length: count }, (_, index) => ({ at: (index + 1) * FRAME_S + NET_DELAY_S, index }))
    .filter(({ index }) => keep(index));

const spread = (values: number[]) => Math.max(...values) - Math.min(...values);

describe('RxPlayer media timeline today (MOR-6858 baseline)', () => {
  it('keeps one latency when nothing is lost', () => {
    const { latencyMs } = replay(steady(500));
    expect(spread(latencyMs)).toBe(0);
    expect(latencyMs[0]).toBe(100);
  });

  it('plays audio after a lost packet early, then re-primes with a longer pause', () => {
    // Every 50th packet is lost: 2 %, 10 s.
    const { latencyMs } = replay(steady(500, (index) => index % 50 !== 25));
    // The 50 ms floor is used up by the third loss, so latency saws.
    expect(Math.min(...latencyMs)).toBe(60);
    expect(Math.max(...latencyMs)).toBe(100);
  });

  it('plays a duplicate twice and moves everything after it later', () => {
    const arrivals = steady(500);
    arrivals.push(...[100, 200, 300].map((index) => ({ at: (index + 1) * FRAME_S + NET_DELAY_S + 0.001, index })));
    const { latencyMs, backward } = replay(arrivals);
    expect(backward).toBe(3);
    expect(latencyMs[latencyMs.length - 1]).toBe(160);
  });

  it('plays a reordered packet in arrival order', () => {
    const arrivals = steady(500);
    arrivals[100].at += 0.025;
    expect(replay(arrivals).backward).toBe(1);
  });

  it('plays the stale backlog of an outage and keeps the added latency', () => {
    // 5 s cut; the station's queue drains 1 s later, 4 ms per packet.
    const arrivals = steady(1000);
    for (let index = 250; index < 500; index++) arrivals[index].at = 11 + (index - 250) * 0.004;
    const { latencyMs } = replay(arrivals);
    const tail = latencyMs.slice(-100);
    console.info(`MOR-6858 live backlog: max=${Math.max(...latencyMs)} tail=${tail[0]}..${tail[99]}`);
    expect(Math.max(...latencyMs)).toBeGreaterThan(5000);
  });
});
