import { describe, expect, it } from 'vitest';
import type { RxPlaybackDiagnostics, RxPlayer } from '../rx-player';
import { MAX_RECENT_STOPS, RxSessionDiagnostics } from '../rx-session-diagnostics';

const playback: RxPlaybackDiagnostics = {
  schemaVersion: 1, contextState: 'running', sampleRate: 48000,
  receivedFrames: 10, validFrames: 10, decodedFrames: 9, pcmPeak: 20,
  scheduledFrames: 9, suspendedDrops: 0, resumeOutcome: 'resolved', lastResumeError: null,
};

const stats = (): ReturnType<RxPlayer['stats']> => ({
  underruns: 1, bufferDepthMs: 60, droppedFrames: 2, playback,
});

describe('RxSessionDiagnostics (MOR-5732)', () => {
  it('records attach and stops as closed typed fields with monotone seq', () => {
    const rec = new RxSessionDiagnostics();
    expect(rec.uplink()).toEqual({
      schemaVersion: 1, attach: null, recentStops: [], stopCount: 0,
    });
    rec.recordAttach(playback, { selection: 'supported', sinkClass: 'non_default' });
    rec.recordStop('user_toggle', stats());
    rec.recordStop('route_change', stats());
    const uplink = rec.uplink();
    expect(uplink.attach).toEqual({
      contextState: 'running', sampleRate: 48000,
      sinkSelection: 'supported', sinkClass: 'non_default',
    });
    expect(uplink.recentStops.map((s) => [s.seq, s.originator])).toEqual([
      [1, 'user_toggle'],
      [2, 'route_change'],
    ]);
    expect(uplink.recentStops[0]).toMatchObject({
      contextState: 'running', sampleRate: 48000, resumeOutcome: 'resolved',
      lastResumeError: null, receivedFrames: 10, validFrames: 10, decodedFrames: 9,
      scheduledFrames: 9, droppedFrames: 2, suspendedDrops: 0, underruns: 1,
    });
    expect(uplink.stopCount).toBe(2);
  });

  it('keeps the stop ring bounded while stopCount keeps counting', () => {
    const rec = new RxSessionDiagnostics();
    for (let i = 0; i < MAX_RECENT_STOPS * 3; i++) rec.recordStop('user_toggle', stats());
    const uplink = rec.uplink();
    expect(uplink.recentStops).toHaveLength(MAX_RECENT_STOPS);
    expect(uplink.stopCount).toBe(MAX_RECENT_STOPS * 3);
    expect(uplink.recentStops[0].seq).toBe(MAX_RECENT_STOPS * 2 + 1);
  });

  it('hands out detached uplink copies — later records never mutate a sent one', () => {
    const rec = new RxSessionDiagnostics();
    rec.recordAttach(playback, { selection: 'unsupported', sinkClass: 'unknown' });
    rec.recordStop('user_toggle', stats());
    const sent = rec.uplink();
    rec.recordAttach({ ...playback, contextState: 'suspended' }, { selection: 'supported', sinkClass: 'default' });
    rec.recordStop('page_unload', stats());
    sent.attach!.contextState = 'closed';
    (sent.recentStops[0] as { originator: string }).originator = 'player_error';
    const next = rec.uplink();
    expect(sent.attach!.contextState).toBe('closed'); // the copy is the caller's
    expect(next.attach?.contextState).toBe('suspended');
    expect(next.recentStops[0].originator).toBe('user_toggle');
    expect(next.recentStops[1].originator).toBe('page_unload');
  });

  it('degrades to unavailable — never throws — when playback stats are absent', () => {
    const rec = new RxSessionDiagnostics();
    rec.recordAttach(undefined, { selection: 'unavailable', sinkClass: 'unknown' });
    rec.recordStop('server_refusal', {
      underruns: 0, bufferDepthMs: 0, droppedFrames: 0,
    } as ReturnType<RxPlayer['stats']>);
    const uplink = rec.uplink();
    expect(uplink.attach?.contextState).toBe('unavailable');
    expect(uplink.attach?.sampleRate).toBeNull();
    expect(uplink.recentStops[0]).toMatchObject({
      originator: 'server_refusal', contextState: 'unavailable', sampleRate: null,
      resumeOutcome: 'not_attempted', lastResumeError: null,
      receivedFrames: 0, scheduledFrames: 0,
    });
  });
});
