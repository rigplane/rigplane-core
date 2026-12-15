import { expect, it } from 'vitest';
import { validateCapabilities, type ScopeSourceCap } from '../capabilities';
import scopeCaps from '../../../../../tests/fixtures/scope-span-capabilities.json';
import fixture from '$lib/runtime/adapters/__tests__/fixtures/ic7300-capabilities.json';

it('parses producer span choices and rejects invalid widths/order', () => {
  const caps = validateCapabilities({ ...structuredClone(fixture), ...scopeCaps });
  expect(caps.span_choices_hz).toEqual([5000, 10000, 20000, 50000, 100000, 200000, 500000, 1000000]);
  for (const invalid of [[0], [NaN], ['10000'], [5000, 2500], [2500, 2500], null]) {
    expect(() => validateCapabilities({ ...fixture, span_choices_hz: invalid })).toThrow(/span_choices_hz/);
  }
});

/** MOR-5509 S1 (design 3.7): the per-source facts a server publishes next to the radio's global list. */
const sourceCaps: Record<string, ScopeSourceCap> = {
  radio: { resolution: 'fixed', spanChoicesHz: [5000, 10000, 100000], minSpanHz: null, maxSpanHz: null, maxFps: 30 },
  iq_fft: { resolution: 'fixed', spanChoicesHz: [], minSpanHz: 1000, maxSpanHz: 2000000, maxFps: 20 },
  // `resolution` is optional: a server may predate it.
  audio_fft: { spanChoicesHz: [], minSpanHz: null, maxSpanHz: null, maxFps: 20 },
};

it('parses scope features and per-source scope caps (MOR-5509 S1)', () => {
  const caps = validateCapabilities({ ...structuredClone(fixture), ...scopeCaps,
    scopeFeatures: ['device-id', 'ext', 'pace'], scopeSourceCaps: sourceCaps });
  expect(caps.scopeFeatures).toEqual(['device-id', 'ext', 'pace']);
  expect(caps.scopeSourceCaps).toEqual(sourceCaps);
  // The radio's own entry states the same presets as the legacy global list.
  expect(caps.scopeSourceCaps?.radio?.spanChoicesHz.slice(0, 2)).toEqual(caps.span_choices_hz?.slice(0, 2));
});

it('keeps what it does not know: feature strings, resolution values and keys inside an entry (MOR-5509 S1)', () => {
  const extended: Record<string, unknown> = { ...sourceCaps.radio!, resolution: 'hybrid', futureFact: true };
  const caps = validateCapabilities({ ...structuredClone(fixture),
    scopeFeatures: ['ext', 'a-future-feature'], scopeSourceCaps: { radio: extended } });
  expect(caps.scopeFeatures).toEqual(['ext', 'a-future-feature']);
  expect(caps.scopeSourceCaps?.radio).toMatchObject({ resolution: 'hybrid', futureFact: true });
});

it('rejects malformed scope features and per-source scope caps (MOR-5509 S1)', () => {
  for (const invalid of [null, 'ext', [7], {}]) {
    expect(() => validateCapabilities({ ...structuredClone(fixture), scopeFeatures: invalid })).toThrow(/\$\.scopeFeatures/);
  }
  const radio = sourceCaps.radio!;
  const invalid: unknown[] = [
    null, [], 'radio', { radio: null }, { radio: [] }, { radio: {} },
    { radio: { ...radio, resolution: 2 } },
    { radio: { ...radio, spanChoicesHz: null } }, { radio: { ...radio, spanChoicesHz: [10000, 5000] } },
    { radio: { ...radio, spanChoicesHz: [0] } }, { radio: { ...radio, spanChoicesHz: ['5000'] } },
    { radio: { ...radio, minSpanHz: -1 } }, { radio: { ...radio, minSpanHz: '1000' } },
    { radio: { ...radio, maxSpanHz: 0 } }, { radio: { ...radio, maxSpanHz: Number.NaN } },
    { radio: { ...radio, maxFps: 0 } }, { radio: { ...radio, maxFps: null } }, { radio: { ...radio, maxFps: '30' } },
  ];
  for (const scopeSourceCaps of invalid) {
    expect(() => validateCapabilities({ ...structuredClone(fixture), scopeSourceCaps })).toThrow(/\$\.scopeSourceCaps/);
  }
  expect(() => validateCapabilities({ ...structuredClone(fixture), scopeSourceCaps: { radio: { ...radio, maxFps: undefined } } }))
    .toThrow(/scopeSourceCaps\.radio\.maxFps/);
});
