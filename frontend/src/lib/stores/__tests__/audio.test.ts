import { describe, it, expect, beforeEach, vi } from 'vitest';

describe('audio store', () => {
  let store: typeof import('../audio.svelte');

  beforeEach(async () => {
    vi.resetModules();
    store = await import('../audio.svelte');
  });

  it('starts with default state', () => {
    const s = store.getAudioState();
    expect(s.rxEnabled).toBe(false);
    expect(s.txEnabled).toBe(false);
    // MOR-4210: 100 is unity gain, the level RxPlayer starts at — the
    // slider must not show one level while the player plays another.
    expect(s.volume).toBe(100);
    expect(s.muted).toBe(false);
    expect(s.micEnabled).toBe(false);
    expect(s.bridgeRunning).toBe(false);
  });

  describe('setVolume', () => {
    it('sets volume to a valid value', () => {
      store.setVolume(75);
      expect(store.getAudioState().volume).toBe(75);
    });

    it('clamps to 0 at lower boundary', () => {
      store.setVolume(0);
      expect(store.getAudioState().volume).toBe(0);
    });

    it('clamps negative values to 0', () => {
      store.setVolume(-10);
      expect(store.getAudioState().volume).toBe(0);
    });

    it('keeps the makeup-gain range above 100 (MOR-4210)', () => {
      store.setVolume(150);
      expect(store.getAudioState().volume).toBe(150);
      store.setVolume(200);
      expect(store.getAudioState().volume).toBe(200);
    });

    it('clamps values above 200 to 200 (MOR-4210)', () => {
      store.setVolume(250);
      expect(store.getAudioState().volume).toBe(200);
    });

    it('rounds fractional values', () => {
      store.setVolume(42.7);
      expect(store.getAudioState().volume).toBe(43);
    });
  });

  describe('toggleMute', () => {
    it('toggles muted from false to true', () => {
      expect(store.getAudioState().muted).toBe(false);
      store.toggleMute();
      expect(store.getAudioState().muted).toBe(true);
    });

    it('toggles muted back to false', () => {
      store.toggleMute();
      store.toggleMute();
      expect(store.getAudioState().muted).toBe(false);
    });

    it('setMuted forces muted state without toggling', () => {
      store.setMuted(true);
      expect(store.getAudioState().muted).toBe(true);
      store.setMuted(false);
      expect(store.getAudioState().muted).toBe(false);
    });
  });

  describe('setRxEnabled / setTxEnabled', () => {
    it('setRxEnabled updates rxEnabled', () => {
      store.setRxEnabled(true);
      expect(store.getAudioState().rxEnabled).toBe(true);
      store.setRxEnabled(false);
      expect(store.getAudioState().rxEnabled).toBe(false);
    });

    it('setTxEnabled updates txEnabled', () => {
      store.setTxEnabled(true);
      expect(store.getAudioState().txEnabled).toBe(true);
      store.setTxEnabled(false);
      expect(store.getAudioState().txEnabled).toBe(false);
    });
  });

  describe('setBridgeRunning', () => {
    it('setBridgeRunning updates bridgeRunning', () => {
      store.setBridgeRunning(true);
      expect(store.getAudioState().bridgeRunning).toBe(true);
      store.setBridgeRunning(false);
      expect(store.getAudioState().bridgeRunning).toBe(false);
    });
  });

  it('publishes frozen RX target changes synchronously and excludes no-ops and audio noise', () => {
    const seen: Array<{ muted: boolean; rxEnabled: boolean }> = [];
    const unsubscribe = store.subscribeRxAudioTarget((snapshot) => {
      expect(Object.isFrozen(snapshot)).toBe(true);
      seen.push(snapshot);
    });

    expect(seen).toEqual([{ muted: false, rxEnabled: false }]);
    store.setMuted(true);
    expect(seen.at(-1)).toEqual({ muted: true, rxEnabled: false });
    store.setMuted(false);
    expect(seen.at(-1)).toEqual({ muted: false, rxEnabled: false });
    store.setRxEnabled(true);
    expect(seen.at(-1)).toEqual({ muted: false, rxEnabled: true });
    store.setRxEnabled(false);
    expect(seen.at(-1)).toEqual({ muted: false, rxEnabled: false });
    store.toggleMute();
    expect(seen.at(-1)).toEqual({ muted: true, rxEnabled: false });

    const publications = seen.length;
    store.setMuted(true);
    store.setRxEnabled(false);
    store.setVolume(23);
    store.setTxEnabled(true);
    store.setMicEnabled(true);
    store.setBridgeRunning(true);
    store.setTxCodecFallback(true);
    expect(seen).toHaveLength(publications);

    unsubscribe();
    unsubscribe();
    store.setMuted(false);
    expect(seen).toHaveLength(publications);
  });

  it('removes a subscriber whose synchronous initial delivery fails', () => {
    const failure = new Error('initial delivery failed');
    const subscriber = vi.fn(() => { throw failure; });

    expect(() => store.subscribeRxAudioTarget(subscriber)).toThrow(failure);
    store.toggleMute();
    expect(subscriber).toHaveBeenCalledTimes(1);
  });

  describe('[new contract] rxError / txError API', () => {
    it('starts clear', () => {
      const s = store.getAudioState();
      expect(s.rxError).toBe(false);
      expect(s.rxAttemptFailed).toBe(false);
      expect(s.txError).toBe(false);
    });

    // MOR-1822: the ended-attempt flag latches and clears independently of
    // the socket-death latch beside it.
    it('latches and clears the ended-attempt flag independently', () => {
      store.setRxAttemptFailed(true);
      expect(store.getAudioState().rxAttemptFailed).toBe(true);
      expect(store.getAudioState().rxError).toBe(false);
      store.setRxAttemptFailed(false);
      expect(store.getAudioState().rxAttemptFailed).toBe(false);
    });

    it('latches and clears independently', () => {
      store.setRxError(true);
      expect(store.getAudioState().rxError).toBe(true);
      expect(store.getAudioState().txError).toBe(false);
      store.setTxError(true);
      expect(store.getAudioState().txError).toBe(true);
      store.setRxError(false);
      expect(store.getAudioState().rxError).toBe(false);
      expect(store.getAudioState().txError).toBe(true);
      store.setTxError(false);
      expect(store.getAudioState().txError).toBe(false);
    });

    it('does not publish RX-target changes', () => {
      const seen: Array<{ muted: boolean; rxEnabled: boolean }> = [];
      const unsubscribe = store.subscribeRxAudioTarget((snapshot) => {
        seen.push(snapshot);
      });
      const publications = seen.length;
      store.setRxError(true);
      store.setTxError(true);
      store.setRxError(false);
      store.setTxError(false);
      expect(seen).toHaveLength(publications);
      unsubscribe();
    });
  });
});
