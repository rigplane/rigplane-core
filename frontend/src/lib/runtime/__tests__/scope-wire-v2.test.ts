import { loadScopeControlGolden, loadScopeEnableGolden, loadScopeWireGolden, scopeWireGoldenNames as names } from './scope-wire-fixture';
import { describe, expect, it } from 'vitest';
import { ingressScopeFrame, parseCurrentScopeFrame, parseScopeGranted } from '../adapters/scope-adapter';
import { encodeScopeEnable, encodeScopeEnableResult, parseScopeEnable, parseScopeEnableResult } from '../scope-view';

describe('shared enable control documents (MOR-5640)', () => {
  const golden = loadScopeEnableGolden();
  it('pins the request serialization and ignores newer peer fields', () => {
    const request = parseScopeEnable({ ...golden.request, future: 1 });
    expect(request).toEqual(golden.request);
    expect(JSON.stringify(encodeScopeEnable(request!))).toBe(JSON.stringify(golden.request));
  });
  it.each(['result', 'scope_off', 'output_off', 'already_on'])('pins %s serialization and ignores newer peer fields', name => {
    const result = parseScopeEnableResult({ ...golden[name], future: 1 });
    expect(result).toEqual(golden[name]);
    expect(JSON.stringify(encodeScopeEnableResult(result!))).toBe(JSON.stringify(golden[name]));
  });
  it.each([null, [], 'enable', {}, { type: 'enable_result' }, { type: true }])('rejects malformed request %o', document => {
    expect(parseScopeEnable(document)).toBeNull();
  });
  it.each(['type', 'scopeOn', 'outputOn', 'enabled'])('rejects a result missing %s', field => {
    const document = { ...golden.result };
    delete document[field];
    expect(parseScopeEnableResult(document)).toBeNull();
  });
  it.each(['scopeOn', 'outputOn', 'enabled'])('rejects non-boolean %s', field => {
    for (const value of [null, 0, 1, 'false', [], {}]) {
      expect(parseScopeEnableResult({ ...golden.result, [field]: value })).toBeNull();
    }
  });
});

const load = (name: string) => loadScopeWireGolden(name).buffer;
const context = { source: 'radio' as const, sourceId: 'ignored-control-hint', epoch: 900, mode: 3 };
const legacyNames = names.filter(name => name !== 'iq_fft_levels.bin');

describe('shared Python v2 scope wire fixtures', () => {
  it('exposes the wire decoders from the pure frame contract', async () => {
    expect(await import('../scope-frame')).toMatchObject({ parseCurrentScopeFrame, parseScopeGranted });
  });
  it('discovers every binary fixture with its sidecar', () => {
    expect(names).toHaveLength(9);
    expect(names).toContain('iq_fft_levels.bin');
    expect(legacyNames).toHaveLength(8);
    for (const name of names) expect(() => loadScopeWireGolden(name)).not.toThrow();
  });
  it('rejects iq_fft_levels with an unknown flag until S1-front flips this to extension decoding', () => {
    const buffer = load('iq_fft_levels.bin');
    expect(new DataView(buffer).getUint8(2)).toBe(0x0a);
    expect(parseCurrentScopeFrame(buffer, context)).toEqual({ ok: false, reason: 'flags' });
    expect(ingressScopeFrame(buffer, context)).toEqual({ ok: false, reason: 'flags' });
  });
  it.each(legacyNames)('decodes %s with wire identity and zero pixel copies', name => {
    const expected = loadScopeWireGolden(name).expected;
    const buffer = load(name);
    const result = ingressScopeFrame(buffer, context);
    expect(result.ok).toBe(true);
    if (!result.ok) throw new Error(result.reason);
    const frame = result.frame;
    expect(frame).toEqual({
      source: expected.source, sourceId: expected.source_id, receiver: expected.receiver,
      viewStartHz: expected.view_start_hz, viewEndHz: expected.view_end_hz,
      coverageStartHz: expected.coverage_start_hz, coverageEndHz: expected.coverage_end_hz,
      width: expected.width, pixels: expected.pixels === null ? null : Uint8Array.from(expected.pixels),
      outOfRange: expected.out_of_range, epoch: expected.epoch, seq: expected.seq, sentAtMs: expected.sent_at_ms,
    });
    expect(Object.isFrozen(frame)).toBe(true);
    if (frame.pixels) {
      expect(frame.pixels.buffer).toBe(buffer);
      expect(frame.pixels.byteOffset).toBe(56 + new DataView(buffer).getUint8(3));
    }
    expect(result.geometry).toMatchObject({ mode: 3, width: expected.width,
      sourceId: expected.source_id, receiver: expected.receiver,
      view: { startHz: expected.view_start_hz, endHz: expected.view_end_hz },
      coverage: { startHz: expected.coverage_start_hz, endHz: expected.coverage_end_hz } });
  });
  it.each([
    ['source', (wire: DataView) => wire.setUint8(1, 3)],
    ['flags', (wire: DataView) => wire.setUint8(2, 4)],
    ['source id', (wire: DataView) => wire.setUint8(56, 32)],
    ['width', (wire: DataView) => wire.setUint16(6, 0, true)],
    ['sent time', (wire: DataView) => wire.setBigInt64(16, -2n, true)],
    ['view NaN', (wire: DataView) => wire.setFloat64(24, NaN, true)],
    ['coverage outside view', (wire: DataView) => wire.setFloat64(40, 0, true)],
  ] as const)('rejects malformed %s', (_name, mutate) => {
    const buffer = load('radio.bin'); mutate(new DataView(buffer));
    expect(parseCurrentScopeFrame(buffer, context).ok).toBe(false);
  });
  it('rejects v1 and truncated or trailing payloads', () => {
    const buffer = load('radio.bin');
    new DataView(buffer).setUint8(0, 1);
    expect(parseCurrentScopeFrame(buffer, context)).toEqual({ ok: false, reason: 'message type' });
    expect(parseCurrentScopeFrame(load('radio.bin').slice(0, -1), context).ok).toBe(false);
    expect(parseCurrentScopeFrame(new ArrayBuffer(55), context)).toEqual({ ok: false, reason: 'short header' });
  });
});

describe('granted control documents', () => {
  // MOR-4392 gate round 1: the follow grant's coverage is the truthful
  // native coverage and may exceed the cropped view — this is the exact
  // document tests/runtime/test_scope_session_review.py::
  // test_native_width_regrant_carries_native_coverage receives from
  // /api/v1/scope (a ±30k follow request driven at the ±50k preset).
  // The binary frame's in-view coverage requirement is unchanged (the
  // 'coverage outside view' rejection above).
  const document = {
    type: 'granted', sourceId: 'radio', receiver: 0,
    view: { startHz: 14_070_000, endHz: 14_130_000 },
    coverage: { startHz: 14_050_000, endHz: 14_150_000 },
    width: 689, fps: 20,
  };
  it('accepts native coverage outside the cropped follow view', () => {
    expect(parseScopeGranted(document)).toEqual({
      ...document,
      view: { startHz: 14_070_000, endHz: 14_130_000 },
      coverage: { startHz: 14_050_000, endHz: 14_150_000 },
    });
  });
  it('still rejects malformed coverage geometry', () => {
    expect(parseScopeGranted({ ...document, coverage: { startHz: 14_150_000, endHz: 14_050_000 } })).toBeNull();
    expect(parseScopeGranted({ ...document, coverage: { startHz: -1, endHz: 14_150_000 } })).toBeNull();
  });
});

describe('requestSeq granted documents (MOR-4532)', () => {
  // The same golden documents tests/scope/test_wire_v2.py decodes with the
  // producer's parser: requestSeq/requestState are optional and additive.
  const control = loadScopeControlGolden();
  it('parses a grant without requestSeq exactly as before', () => {
    expect(parseScopeGranted(control.granted)).toEqual(control.granted);
    expect(parseScopeGranted(control.granted)).not.toHaveProperty('requestSeq');
    expect(parseScopeGranted(control.granted)).not.toHaveProperty('requestState');
  });
  it.each(['granted_pending', 'granted_settled'])('parses %s with its request fields', name => {
    expect(parseScopeGranted(control[name])).toEqual(control[name]);
  });
  it.each([
    { requestState: 'pending' }, { requestSeq: 6 }, { requestSeq: 6, requestState: 'answered' },
    { requestSeq: -1, requestState: 'pending' }, { requestSeq: 1.5, requestState: 'settled' },
    { requestSeq: 6, requestState: null },
  ])('rejects half or malformed request fields %o', changes => {
    expect(parseScopeGranted({ ...control.granted, ...changes })).toBeNull();
  });
});
