import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { RxPlayer } from '../rx-player';
import { AUDIO_HEADER_SIZE, CODEC_OPUS, CODEC_PCM16, MSG_TYPE_RX, MSG_TYPE_RX_TIMED,
  RX_TIMED_HEADER_SIZE, SAMPLE_RATE } from '../constants';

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
afterEach(() => {
  vi.unstubAllGlobals();
  // Own properties shadowing the document prototype (setHiddenTimed below).
  delete (document as unknown as Record<string, unknown>).hidden;
  delete (document as unknown as Record<string, unknown>).hasFocus;
});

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

// ── Timed frames (MOR-6858): the receive player plays frames that carry a
// position at that position. Same fake context as the 0x10 baseline above;
// the 0x10 tests are untouched.

const TIMED_INCARNATION = 0x11111111;

type TimedFrameOpts = {
  generation?: number; incarnation?: number;
  rate?: number; samples?: number; start?: number; sample?: number;
};

type TimedArrival = TimedFrameOpts & { at: number; index: number };

function timedFrame(index: number, opts: TimedFrameOpts = {}): ArrayBuffer {
  const rate = opts.rate ?? SAMPLE_RATE;
  const samples = opts.samples ?? Math.round((rate * FRAME_S));
  const start = opts.start ?? index * samples;
  const buf = new ArrayBuffer(RX_TIMED_HEADER_SIZE + samples * 2);
  const v = new DataView(buf);
  v.setUint8(0, MSG_TYPE_RX_TIMED); v.setUint8(1, CODEC_PCM16);
  v.setUint16(2, index & 0xffff, true);
  v.setUint16(4, rate / 100, true); v.setUint8(6, 1); v.setUint8(7, 20);
  v.setUint32(8, opts.incarnation ?? TIMED_INCARNATION, true);
  v.setUint16(12, opts.generation ?? 0, true);
  v.setUint16(14, 0, true);
  v.setBigUint64(16, BigInt(start), true);
  v.setInt16(RX_TIMED_HEADER_SIZE, opts.sample ?? index, true);
  return buf;
}

function timedOpusFrame(index: number, opts: TimedFrameOpts = {}): ArrayBuffer {
  const rate = opts.rate ?? SAMPLE_RATE;
  const samples = opts.samples ?? Math.round((rate * FRAME_S));
  const start = opts.start ?? index * samples;
  const buf = new ArrayBuffer(RX_TIMED_HEADER_SIZE + 40);
  const v = new DataView(buf);
  v.setUint8(0, MSG_TYPE_RX_TIMED); v.setUint8(1, CODEC_OPUS);
  v.setUint16(2, index & 0xffff, true);
  v.setUint16(4, rate / 100, true); v.setUint8(6, 1); v.setUint8(7, 20);
  v.setUint32(8, opts.incarnation ?? TIMED_INCARNATION, true);
  v.setUint16(12, opts.generation ?? 0, true);
  v.setUint16(14, 0, true);
  v.setBigUint64(16, BigInt(start), true);
  v.setUint8(RX_TIMED_HEADER_SIZE, index);  // for the fake decoder
  return buf;
}

const steadyTimed = (
  count: number,
  opts: { keep?: (index: number) => boolean; rate?: number; samples?: number } = {},
): TimedArrival[] =>
  Array.from({ length: count }, (_, index) => ({
    at: (index + 1) * FRAME_S + NET_DELAY_S, index,
    rate: opts.rate, samples: opts.samples,
  })).filter(({ index }) => (opts.keep ?? (() => true))(index));

function mediaIndex(media: number): number {
  return Math.round(media / FRAME_S);
}

function replayTimed(arrivals: TimedArrival[]): {
  latencyMs: number[]; backward: number; gapAfterMs: number[]; dropped: number; underruns: number;
} {
  const player = new RxPlayer();
  player.start();
  for (const a of [...arrivals].sort((x, y) => x.at - y.at)) {
    ctx.currentTime = a.at;
    player.feed(timedFrame(a.index, a));
  }
  const { droppedFrames, underruns } = player.stats();
  player.stop();
  let backward = 0;
  const gapAfterMs: number[] = [];
  scheduled.forEach((s, i) => {
    if (i === 0) return;
    if (s.media <= scheduled[i - 1].media) backward++;
    gapAfterMs.push(Math.round((s.at - (scheduled[i - 1].at + FRAME_S)) * 1000));
  });
  return {
    latencyMs: scheduled.map((s) => Math.round((s.at - s.media) * 1000)),
    backward, gapAfterMs, dropped: droppedFrames, underruns,
  };
}

/** Shadow the document visibility/focus for one timed test. */
function setHiddenTimed(hidden: boolean, focused = !hidden): void {
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden });
  Object.defineProperty(document, 'hasFocus', { configurable: true, value: () => focused });
}

describe('RxPlayer timed frames (MOR-6858)', () => {
  beforeEach(() => setHiddenTimed(false));  // jsdom's page has no focus

  it('plays timed frames at one latency', () => {
    const { latencyMs, backward, gapAfterMs, dropped } = replayTimed(steadyTimed(500));
    expect(spread(latencyMs)).toBe(0);
    expect(latencyMs[0]).toBe(100);
    expect(backward).toBe(0);
    expect(Math.max(...gapAfterMs)).toBe(0);
    expect(dropped).toBe(0);
  });

  it('leaves exactly one frame of silence for every 50th lost frame', () => {
    // Every 50th packet is lost: 2 %, 10 s. No re-anchor, no added latency.
    const { latencyMs, backward, gapAfterMs, dropped } = replayTimed(
      steadyTimed(500, { keep: (index) => index % 50 !== 25 }));
    expect(spread(latencyMs)).toBe(0);
    expect(latencyMs[0]).toBe(100);
    expect(backward).toBe(0);
    expect(gapAfterMs.filter((gap) => gap > 0)).toHaveLength(10);
    expect(Math.max(...gapAfterMs)).toBe(20);
    expect(dropped).toBe(0);
  });

  it('drops a duplicate and a reordered frame instead of playing them', () => {
    const arrivals = steadyTimed(500);
    arrivals.push({ at: (100 + 1) * FRAME_S + NET_DELAY_S + 0.001, index: 100 });
    arrivals[200].at += 0.025;
    const { latencyMs, backward, dropped } = replayTimed(arrivals);
    expect(backward).toBe(0);
    expect(dropped).toBe(2);
    expect(scheduled).toHaveLength(499);  // the reordered one is a hole
    expect(spread(latencyMs)).toBe(0);
  });

  it('drops a stale backlog and resumes live audio at the floor', () => {
    // 5 s cut; the station's queue drains 1 s later, 4 ms per frame. Every
    // queued frame is older than 1 s, so none of it is played.
    const arrivals = steadyTimed(1000);
    for (let index = 250; index < 500; index++) arrivals[index].at = 11 + (index - 250) * 0.004;
    const { latencyMs, dropped } = replayTimed(arrivals);
    expect(scheduled).toHaveLength(750);
    expect(dropped).toBe(250);
    expect(Math.max(...latencyMs)).toBeLessThan(1000);
    // 5 s after the return the latency is back at the 50 ms floor.
    const tail = latencyMs.filter((_, i) => scheduled[i].at >= 16);
    expect(tail.length).toBeGreaterThan(0);
    expect(Math.max(...tail)).toBeLessThanOrEqual(150);
  });

  it('plays a 0.6 s stall in full, then skips once', () => {
    // Frames 250..279 (0.6 s of sound) arrive in one burst 0.6 s late.
    const arrivals = steadyTimed(600);
    for (let index = 250; index < 280; index++) arrivals[index].at = 5.03 + 0.6;
    const { dropped, underruns } = replayTimed(arrivals);
    // All of the stall's sound is played: every burst index scheduled once.
    const played = new Set(scheduled.map((s) => mediaIndex(s.media)));
    for (let index = 250; index < 280; index++) expect(played.has(index)).toBe(true);
    expect(underruns).toBe(1);
    // Then one skip of about 0.6 s: the dropped frames are the skipped ones.
    expect(dropped).toBeGreaterThanOrEqual(25);
    expect(dropped).toBeLessThanOrEqual(32);
    const tail = scheduled.filter((s) => s.at >= 10.5).map((s) => Math.round((s.at - s.media) * 1000));
    expect(tail.length).toBeGreaterThan(0);
    expect(Math.max(...tail)).toBeLessThanOrEqual(200);
  });

  it('keeps the delay of a stall for a while when the page has no focus', () => {
    setHiddenTimed(false, false);
    const arrivals = steadyTimed(2500);
    for (let index = 250; index < 325; index++) arrivals[index].at = 5.03 + 1.5;
    const { latencyMs, dropped } = replayTimed(arrivals);
    const latencyAt = (time: number) => latencyMs[scheduled.findIndex((s) => s.at >= time)];
    // All of the 1.5 s is played, and the next stall of that size would be covered.
    for (let k = 1; k < 325; k++) expect(mediaIndex(scheduled[k].media)).toBe(k);
    expect(latencyAt(30)).toBeGreaterThan(1400);
    // Without another stall the delay goes back.
    expect(latencyAt(48)).toBeLessThanOrEqual(200);
    expect(dropped).toBeGreaterThan(60);
  });

  it('is back within 3 s when the path becomes 1.5 s slower for good', () => {
    const arrivals = steadyTimed(800);
    for (let index = 250; index < arrivals.length; index++) arrivals[index].at += 1.5;
    const player = new RxPlayer();
    player.start();
    for (const a of [...arrivals].sort((x, y) => x.at - y.at)) {
      ctx.currentTime = a.at;
      player.feed(timedFrame(a.index, a));
    }
    const { droppedFrames } = player.stats();
    player.stop();
    expect(droppedFrames).toBeGreaterThan(50);
    // Sound is back: frames schedule again no later than 3 s after the drop run.
    const resumed = scheduled.filter((s) => s.at > 8.4 && s.at <= 9.6);
    expect(resumed.length).toBeGreaterThan(0);
    // And it stays: the tail runs to the end of the arrivals.
    expect(scheduled[scheduled.length - 1].at).toBeGreaterThan(16);
    expect(spread(scheduled.slice(-100).map((s) => Math.round((s.at - s.media) * 1000)))).toBe(0);
  });

  it('anchors a new generation without dropping', () => {
    const first = steadyTimed(300);
    const second = steadyTimed(300).map((a, k) => ({
      ...a, at: a.at + 6, index: 300 + k, generation: 1, start: k * 960,
    }));
    const { backward, dropped } = replayTimed([...first, ...second]);
    expect(scheduled).toHaveLength(600);
    expect(backward).toBe(0);
    expect(dropped).toBe(0);
  });

  it('loses nothing of 3 s bursts while hidden', () => {
    setHiddenTimed(true);
    try {
      const arrivals: TimedArrival[] = [];
      for (let group = 0; group < 3; group++) {
        for (let k = 0; k < 150; k++) {
          arrivals.push({ at: 1 + group * 3, index: group * 150 + k });
        }
      }
      const { dropped } = replayTimed(arrivals);
      expect(scheduled).toHaveLength(450);
      expect(dropped).toBe(0);
    } finally {
      delete (document as unknown as Record<string, unknown>).hidden;
      delete (document as unknown as Record<string, unknown>).hasFocus;
    }
  });

  it('lets the next frame join after returning to the foreground', () => {
    setHiddenTimed(true);
    const player = new RxPlayer();
    player.start();
    for (let k = 0; k < 150; k++) {
      ctx.currentTime = 1;
      player.feed(timedFrame(k));
    }
    expect(scheduled).toHaveLength(150);
    // Back in the foreground the background-built backlog is trimmed; the
    // timed offset moves back by the same amount.
    setHiddenTimed(false);
    document.dispatchEvent(new Event('visibilitychange'));
    const trimmed = player.stats().droppedFrames;
    expect(trimmed).toBeGreaterThan(0);
    ctx.currentTime = 1.02;
    player.feed(timedFrame(150));
    expect(player.stats().droppedFrames).toBe(trimmed);
    expect(scheduled).toHaveLength(151);
    expect(scheduled[150].at).toBeCloseTo(1.05, 5);
    player.stop();
  });

  it('anchors again after the context stood still for 60 s', () => {
    const arrivals = steadyTimed(3000);
    for (const a of arrivals) a.at = 1;
    for (let k = 0; k < 60; k++) {
      arrivals.push({ at: 61 + k * FRAME_S, index: 3000 + k });
    }
    const { dropped } = replayTimed(arrivals);
    // Frames past the 1.5 s ceiling are dropped while the clock is frozen.
    expect(dropped).toBe(2927);
    expect(scheduled).toHaveLength(73 + 60);
    // Playback resumes with the floor lead.
    const resumedAt = scheduled.slice(-60).map((s, k) => s.at - (61 + k * FRAME_S));
    expect(spread(resumedAt.map((lead) => Math.round(lead * 1000)))).toBe(0);
    expect(resumedAt[0]).toBeCloseTo(0.05, 5);
  });

  it('starts anew after a short suspension of the context', () => {
    const player = new RxPlayer();
    player.start();
    let index = 0;
    const play = (count: number) => {
      for (let k = 0; k < count; k++, index++) {
        ctx.currentTime += FRAME_S;
        player.feed(timedFrame(index));
      }
    };
    play(100);
    // 0.8 s of audio passes while the clock stands still.
    ctx.state = 'suspended';
    for (let k = 0; k < 40; k++, index++) player.feed(timedFrame(index));
    ctx.state = 'running';
    const before = scheduled.length;
    play(50);
    expect(scheduled).toHaveLength(before + 50);
    for (const s of scheduled.slice(before, before + 1)) expect(s.at - ctx.currentTime).toBeLessThan(0.1);
    expect(player.stats().bufferDepthMs).toBeLessThanOrEqual(100);
    player.stop();
  });

  it('joins the next frame when the queue is trimmed during a skip', () => {
    const player = new RxPlayer();
    player.start();
    const arrivals = steadyTimed(700);
    for (let index = 250; index < 280; index++) arrivals[index].at = 5.03 + 0.6;
    let trimmedAt = 0;
    for (const a of [...arrivals].sort((x, y) => x.at - y.at)) {
      ctx.currentTime = a.at;
      const dropped = player.stats().droppedFrames;
      player.feed(timedFrame(a.index, a));
      if (trimmedAt === 0 && player.stats().droppedFrames > dropped + 0) {
        // The first skipped frame: what is queued is cut down now.
        (player as unknown as { _trimToBounds(limit: number): void })._trimToBounds(0.05);
        trimmedAt = a.at;
      }
    }
    expect(trimmedAt).toBeGreaterThan(0);
    const after = scheduled.filter((s) => s.at > trimmedAt && s.media > trimmedAt - 0.05);
    // The very next frame is played, at once.
    expect(after[0].at - trimmedAt).toBeLessThan(0.1);
    expect(spread(after.slice(1).map((s) => Math.round((s.at - s.media) * 1000)))).toBe(0);
    player.stop();
  });

  it('does not take a pause between two late frames for a slower path', () => {
    const arrivals = steadyTimed(250);
    // The first frame after the pause is a repeated one.
    arrivals.push({ at: 8, index: 300 }, { at: 11, index: 200 }, { at: 11.02, index: 301 });
    replayTimed(arrivals);
    expect(scheduled).toHaveLength(250);
  });

  it('forgets the timed path on 0x10 and anchors again after', () => {
    const player = new RxPlayer();
    player.start();
    for (let index = 0; index < 100; index++) {
      ctx.currentTime = (index + 1) * FRAME_S + NET_DELAY_S;
      player.feed(timedFrame(index));
    }
    for (let k = 0; k < 50; k++) {
      ctx.currentTime = (100 + k + 1) * FRAME_S + NET_DELAY_S;
      player.feed(frame(1000 + k));
    }
    for (let k = 0; k < 100; k++) {
      ctx.currentTime = (150 + k + 1) * FRAME_S + NET_DELAY_S;
      player.feed(timedFrame(100 + k));
    }
    expect(scheduled).toHaveLength(250);
    expect(player.stats().droppedFrames).toBe(0);
    player.stop();
  });

  it('plays 24 kHz PCM16 at its own rate', () => {
    const { latencyMs, backward, dropped } = replayTimed(steadyTimed(200, { rate: 24000, samples: 480 }));
    expect(spread(latencyMs)).toBe(0);
    expect(latencyMs[0]).toBe(100);
    expect(backward).toBe(0);
    expect(dropped).toBe(0);
  });
});

// The fake decoder answers later, in order, and its timestamps run on over a
// lost frame, like Chromium's: they say nothing about the position.

class FakeTimedDecoder {
  static instances: FakeTimedDecoder[] = [];
  chunks: Array<{ timestamp: number; data: Uint8Array }> = [];
  state = 'configured';
  constructor(readonly init: { output: (data: unknown) => void; error: (err: unknown) => void }) {
    FakeTimedDecoder.instances.push(this);
  }
  configure(): void {}
  decode(chunk: { timestamp: number; data: Uint8Array }): void {
    this.chunks.push(chunk);
  }
  close(): void {
    this.state = 'closed';
  }
}

function answerTimedDecodes(): void {
  for (const dec of FakeTimedDecoder.instances) {
    for (const chunk of dec.chunks.splice(0)) {
      const index = chunk.data[0];
      dec.init.output({
        timestamp: chunk.timestamp,
        numberOfFrames: 960,
        numberOfChannels: 1,
        sampleRate: 48000,
        copyTo(dest: Float32Array) {
          dest.fill(index / 32768);  // read back like the PCM frames
        },
        close() {},
      });
    }
  }
}

describe('RxPlayer timed Opus (MOR-6858)', () => {
  beforeEach(() => {
    FakeTimedDecoder.instances = [];
    vi.stubGlobal('AudioDecoder', FakeTimedDecoder);
    vi.stubGlobal('EncodedAudioChunk', class {
      timestamp: number;
      data: Uint8Array;
      constructor(init: { timestamp: number; data: Uint8Array }) {
        this.timestamp = init.timestamp;
        this.data = init.data;
      }
    });
  });

  it('keeps the positions over a lost frame when the decoder answers later', () => {
    const player = new RxPlayer();
    player.start();
    // 24 kHz in the header; the decoder answers at 48 kHz, after all were fed.
    for (const a of steadyTimed(10, { rate: 24000, samples: 480, keep: (index) => index !== 6 })) {
      ctx.currentTime = a.at;
      player.feed(timedOpusFrame(a.index, a));
    }
    // A repeated and a reordered frame never reach the decoder.
    player.feed(timedOpusFrame(9, { rate: 24000, samples: 480 }));
    player.feed(timedOpusFrame(6, { rate: 24000, samples: 480 }));
    expect(FakeTimedDecoder.instances).toHaveLength(1);
    expect(FakeTimedDecoder.instances[0].chunks).toHaveLength(9);
    expect(player.stats().droppedFrames).toBe(2);
    answerTimedDecodes();
    expect(scheduled.map((s) => mediaIndex(s.media))).toEqual([0, 1, 2, 3, 4, 5, 7, 8, 9]);
    expect(spread(scheduled.map((s) => Math.round((s.at - s.media) * 1000)))).toBe(0);
    player.stop();
  });

  it('plays a burst of a new generation in full', () => {
    const player = new RxPlayer();
    player.start();
    player.feed(timedOpusFrame(0));
    answerTimedDecodes();
    // The last frame of the old one and three of the new one, before the decoder answers.
    player.feed(timedOpusFrame(1));
    for (let k = 0; k < 3; k++) player.feed(timedOpusFrame(2 + k, { generation: 1, start: k * FRAME }));
    answerTimedDecodes();
    expect(scheduled.map((s) => mediaIndex(s.media))).toEqual([0, 1, 2, 3, 4]);
    expect(player.stats().droppedFrames).toBe(0);
    player.stop();
  });
});
