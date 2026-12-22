import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import type { Capabilities } from '../../types/capabilities';

function makeCaps(overrides: Partial<Capabilities> = {}): Capabilities {
  return {
    model: 'IC-7610',
    scope: true,
    audio: true,
    tx: true,
    capabilities: ['scope', 'dual_rx', 'tx', 'tuner', 'cw'],
    receivers: 2,
    vfoScheme: 'main_sub',
    freqRanges: [{ start: 1800000, end: 30000000, label: 'HF' }],
    modes: ['USB', 'LSB', 'CW', 'AM', 'FM'],
    filters: ['FIL1', 'FIL2', 'FIL3'],
    audioConfig: { sampleRate: 48000, channels: 1, codecs: ['opus'] },
    webrtc: { available: true, enabled: false },
    txBands: null,
    stateContractVersion: 1,
    providerGeneration: 0,
    ...overrides,
  };
}

describe('capabilities store', () => {
  let store: typeof import('../capabilities.svelte');

  beforeEach(async () => {
    vi.resetModules();
    store = await import('../capabilities.svelte');
  });

  // MOR-1468: this file runs in the ``fast`` project (``isolate: false``),
  // so ``vi.resetModules()`` clears a module-graph cache shared with every
  // other test file in the worker. Without a matching post-test reset, the
  // LAST dynamically-imported instance here (and whatever state the final
  // test left it in — cleared, mid-epoch, mid-vfoScheme flip, etc.) stays
  // the active cache entry for the ``capabilities.svelte`` specifier, and
  // any sibling file that takes a plain static import — or whose own
  // ``vi.mock('$lib/stores/capabilities.svelte', ...)`` needs a clean graph
  // to bind against — inherits that leftover state instead of a fresh one.
  // Mirrors the i18n locale-singleton fix (#2397/#2398).
  afterEach(() => {
    vi.resetModules();
  });

  it.each([
    ['audio_fft', ['radio', 'iq_fft', 'audio_fft'], 'audio_fft'],
    ['iq_fft', ['radio', 'audio_fft'], 'hardware'],
  ] as const)('keeps configured %s selection in semantic consumers independently of availability', (scopeDefaultSourceId, scopeSources, expected) => {
    store.setCapabilities(makeCaps({ scopeSource: null, scopeDefaultSourceId, scopeSources }));
    expect(store.getScopeSource()).toBe(expected);
    expect(store.isAudioFftScope()).toBe(expected === 'audio_fft');
  });

  it('starts with null capabilities', () => {
    expect(store.getCapabilities()).toBeNull();
  });

  it('getters return false/[] before setCapabilities is called', () => {
    expect(store.hasSpectrum()).toBe(false);
    expect(store.hasAudio()).toBe(false);
    expect(store.hasDualReceiver()).toBe(false);
    expect(store.hasTx()).toBe(false);
    expect(store.getSupportedModes()).toEqual([]);
    expect(store.getSupportedFilters()).toEqual([]);
  });

  describe('setCapabilities + getCapabilities', () => {
    it('stores and returns capabilities', () => {
      const caps = makeCaps();
      store.setCapabilities(caps);
      expect(store.getCapabilities()).toStrictEqual(caps);
    });

    it('can be updated with new capabilities', () => {
      store.setCapabilities(makeCaps({ model: 'IC-7300' }));
      store.setCapabilities(makeCaps({ model: 'IC-9700' }));
      expect(store.getCapabilities()?.model).toBe('IC-9700');
    });
  });

  it('fails closed for missing or invalid contract epochs and clears on request', () => {
    expect(store.setCapabilities(makeCaps() as Capabilities)).toBe(true);
    expect(store.capabilitiesMatchGeneration(0)).toBe(true);
    expect(store.setCapabilities({ ...makeCaps(), stateContractVersion: 2 } as Capabilities)).toBe(false);
    expect(store.getCapabilities()).toBeNull();
    expect(store.setCapabilities({ ...makeCaps(), providerGeneration: -1 } as Capabilities)).toBe(false);
    expect(store.getCapabilities()).toBeNull();
    store.setCapabilities(makeCaps());
    store.clearCapabilities();
    expect(store.getCapabilities()).toBeNull();
  });

  it('notifies subscribers synchronously for accepted install and clear only while subscribed', () => {
    const seen: Array<Capabilities | null> = [];
    const unsubscribe = store.subscribeCapabilities((caps) => { seen.push(caps); });
    const generation0 = makeCaps({ providerGeneration: 0 });
    const generation1 = makeCaps({ providerGeneration: 1, model: 'IC-7300' });

    expect(seen).toEqual([null]);
    expect(store.setCapabilities(generation0)).toBe(true);
    store.clearCapabilities();
    expect(store.setCapabilities(generation1)).toBe(true);
    expect(seen).toEqual([null, generation0, null, generation1]);

    unsubscribe();
    unsubscribe();
    store.clearCapabilities();
    expect(seen).toEqual([null, generation0, null, generation1]);
  });

  describe('scope facts held across a socket drop (MOR-5983)', () => {
    let hold: typeof import('../scope-hold.svelte');
    beforeEach(async () => { hold = await import('../scope-hold.svelte'); });

    it('keeps the scope gates answering until released, while capabilities stay null', () => {
      store.setCapabilities(makeCaps({ scope: true, scopeSources: ['radio'], scopeDefaultSourceId: 'radio' }));
      hold.holdScope();
      store.clearCapabilities();

      expect(store.getCapabilities()).toBeNull();
      expect(store.hasCapability('scope')).toBe(false);
      expect(store.hasSpectrum()).toBe(true);
      expect(store.hasAnyScope()).toBe(true);
      expect(store.getScopeSource()).toBe('hardware');

      hold.releaseHeldScope();
      expect(store.hasSpectrum()).toBe(false);
      expect(store.hasAnyScope()).toBe(false);
      expect(store.getScopeSource()).toBeNull();
    });

    it('a plain clear does not start a hold and does not end one in place', () => {
      store.setCapabilities(makeCaps({ scope: true }));
      store.clearCapabilities();
      expect(store.hasSpectrum()).toBe(false);

      store.setCapabilities(makeCaps({ scope: true }));
      hold.holdScope();
      store.clearCapabilities();
      store.clearCapabilities();
      expect(store.hasSpectrum()).toBe(true);
    });

    it('the next accepted snapshot of the same session is read at once', () => {
      store.setCapabilities(makeCaps({ scope: true }));
      hold.holdScope();
      store.clearCapabilities();
      store.setCapabilities(makeCaps({ scope: false }));
      expect(store.hasSpectrum()).toBe(false);
    });

    it.each([
      ['another radio model', { model: 'IC-7300' }],
      ['another receiver count', { receivers: 1 }],
      ['another provider session', { providerGeneration: 5 }],
    ])('drops the held facts and rebuilds the scope surfaces for %s', (_label, change) => {
      store.setCapabilities(makeCaps({ scope: true, receivers: 2, providerGeneration: 4 }));
      hold.holdScope();
      store.clearCapabilities();
      hold.keepMoreOpenThroughHold();
      const epoch = hold.getScopeViewEpoch();

      store.setCapabilities(makeCaps({ scope: true, receivers: 2, providerGeneration: 4, ...change }));

      expect(hold.isScopeHeld()).toBe(false);
      expect(hold.getScopeViewEpoch()).toBe(epoch + 1);
      expect(hold.takeHeldMoreOpen()).toBe(false);
    });

    it('keeps the hold and the view for the same radio session coming back', () => {
      store.setCapabilities(makeCaps({ scope: true, providerGeneration: 4 }));
      hold.holdScope();
      store.clearCapabilities();
      const epoch = hold.getScopeViewEpoch();

      store.setCapabilities(makeCaps({ scope: true, providerGeneration: 4 }));

      expect(hold.getScopeViewEpoch()).toBe(epoch);
      expect(hold.isScopeHeld()).toBe(true);
    });

    it('carries the MORE-open flag to the first surface that mounts, once, and only during a hold', () => {
      hold.keepMoreOpenThroughHold();
      expect(hold.takeHeldMoreOpen()).toBe(false);

      store.setCapabilities(makeCaps({ scope: true }));
      hold.holdScope();
      store.clearCapabilities();
      hold.keepMoreOpenThroughHold();
      expect(hold.takeHeldMoreOpen()).toBe(true);
      expect(hold.takeHeldMoreOpen()).toBe(false);

      hold.keepMoreOpenThroughHold();
      hold.releaseHeldScope();
      expect(hold.takeHeldMoreOpen()).toBe(false);
    });
  });

  describe('hasSpectrum', () => {
    it('returns true when scope is true', () => {
      store.setCapabilities(makeCaps({ scope: true }));
      expect(store.hasSpectrum()).toBe(true);
    });

    it('returns false when scope is false', () => {
      store.setCapabilities(makeCaps({ scope: false }));
      expect(store.hasSpectrum()).toBe(false);
    });
  });

  describe('hasAudio', () => {
    it('returns true when audio is true', () => {
      store.setCapabilities(makeCaps({ audio: true }));
      expect(store.hasAudio()).toBe(true);
    });

    it('returns false when audio is false', () => {
      store.setCapabilities(makeCaps({ audio: false }));
      expect(store.hasAudio()).toBe(false);
    });
  });

  describe('hasDualReceiver', () => {
    it('returns true when capabilities includes dual_rx', () => {
      store.setCapabilities(makeCaps({ capabilities: ['dual_rx'] }));
      expect(store.hasDualReceiver()).toBe(true);
    });

    it('returns false when dual_rx is absent', () => {
      store.setCapabilities(makeCaps({ capabilities: ['scope', 'tx'] }));
      expect(store.hasDualReceiver()).toBe(false);
    });

    it('returns false for empty capabilities array', () => {
      store.setCapabilities(makeCaps({ capabilities: [] }));
      expect(store.hasDualReceiver()).toBe(false);
    });
  });

  describe('hasTx', () => {
    it('returns true when tx is true', () => {
      store.setCapabilities(makeCaps({ tx: true }));
      expect(store.hasTx()).toBe(true);
    });

    it('returns false when tx is false', () => {
      store.setCapabilities(makeCaps({ tx: false }));
      expect(store.hasTx()).toBe(false);
    });
  });

  describe('getSupportedModes', () => {
    it('returns modes array after setCapabilities', () => {
      store.setCapabilities(makeCaps({ modes: ['USB', 'LSB', 'CW'] }));
      expect(store.getSupportedModes()).toEqual(['USB', 'LSB', 'CW']);
    });

    it('returns empty array before setCapabilities', () => {
      expect(store.getSupportedModes()).toEqual([]);
    });
  });

  describe('getSupportedFilters', () => {
    it('returns filters array after setCapabilities', () => {
      store.setCapabilities(makeCaps({ filters: ['FIL1', 'FIL2'] }));
      expect(store.getSupportedFilters()).toEqual(['FIL1', 'FIL2']);
    });

    it('returns empty array before setCapabilities', () => {
      expect(store.getSupportedFilters()).toEqual([]);
    });
  });

  describe('getMeterCalibration / getMeterRedline', () => {
    it('returns null before setCapabilities', () => {
      expect(store.getMeterCalibration('s_meter')).toBeNull();
      expect(store.getMeterRedline('s_meter')).toBeNull();
    });

    it('returns calibration for any meter type', () => {
      const cal = [{ raw: 0, actual: 0, label: '0W' }, { raw: 255, actual: 100, label: '100W' }];
      store.setCapabilities(makeCaps({
        meterCalibrations: { power: cal, s_meter: [{ raw: 0, actual: 0, label: 'S0' }] },
      }));
      expect(store.getMeterCalibration('power')).toEqual(cal);
      expect(store.getMeterCalibration('s_meter')).toEqual([{ raw: 0, actual: 0, label: 'S0' }]);
      expect(store.getMeterCalibration('swr')).toBeNull();
    });

    it('returns redline for any meter type', () => {
      store.setCapabilities(makeCaps({
        meterRedlines: { s_meter: 120, power: 200, swr: 64 },
      }));
      expect(store.getMeterRedline('s_meter')).toBe(120);
      expect(store.getMeterRedline('power')).toBe(200);
      expect(store.getMeterRedline('swr')).toBe(64);
      expect(store.getMeterRedline('alc')).toBeNull();
    });

    it('getSmeterCalibration delegates to getMeterCalibration', () => {
      const cal = [{ raw: 0, actual: 0, label: 'S0' }];
      store.setCapabilities(makeCaps({ meterCalibrations: { s_meter: cal } }));
      expect(store.getSmeterCalibration()).toEqual(cal);
    });

    it('getSmeterRedline delegates to getMeterRedline', () => {
      store.setCapabilities(makeCaps({ meterRedlines: { s_meter: 120 } }));
      expect(store.getSmeterRedline()).toBe(120);
    });
  });

  describe('receiverLabel', () => {
    it('returns "MAIN" for MAIN receiver id', () => {
      expect(store.receiverLabel('MAIN')).toBe('MAIN');
    });

    it('returns "SUB" for SUB receiver id', () => {
      expect(store.receiverLabel('SUB')).toBe('SUB');
    });

    it('is independent of vfoScheme', () => {
      store.setCapabilities(makeCaps({ vfoScheme: 'ab' }));
      expect(store.receiverLabel('MAIN')).toBe('MAIN');
      expect(store.receiverLabel('SUB')).toBe('SUB');
    });
  });

  describe('vfoLabel (deprecated shim)', () => {
    it('preserves legacy main_sub behaviour', () => {
      store.setCapabilities(makeCaps({ vfoScheme: 'main_sub' }));
      expect(store.vfoLabel('A')).toBe('MAIN');
      expect(store.vfoLabel('B')).toBe('SUB');
    });

    it('preserves legacy ab-scheme behaviour', () => {
      store.setCapabilities(makeCaps({ vfoScheme: 'ab' }));
      expect(store.vfoLabel('A')).toBe('VFO A');
      expect(store.vfoLabel('B')).toBe('VFO B');
    });

    it('emits exactly one console.warn on first call', () => {
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
      try {
        store.vfoLabel('A');
        store.vfoLabel('B');
        store.vfoLabel('A');
        expect(warn).toHaveBeenCalledTimes(1);
        expect(warn).toHaveBeenCalledWith(
          '[deprecated] vfoLabel(...)',
        );
      } finally {
        warn.mockRestore();
      }
    });
  });
});
