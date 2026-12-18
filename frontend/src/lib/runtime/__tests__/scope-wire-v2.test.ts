import {
  loadScopeControlGolden, loadScopeEnableGolden, loadScopeLevelsContract, loadScopeWireGolden,
  scopeWire, scopeWireGoldenFrame, scopeWireGoldenNames as names,
} from './scope-wire-fixture';
import { describe, expect, it } from 'vitest';
import { ingressScopeFrame, parseCurrentScopeFrame, parseScopeGranted } from '../adapters/scope-adapter';
import type { ScopeLevels } from '../scope-frame';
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
/** The audio-axis TLV value (MOR-5865): u8 lower, f64 LE carrier Hz. */
function axisBytes(lower: boolean, carrierHz: number): Uint8Array {
  const bytes = new Uint8Array(9);
  const view = new DataView(bytes.buffer);
  view.setUint8(0, lower ? 1 : 0); view.setFloat64(1, carrierHz, true);
  return bytes;
}

const malformedHeaderCases = [
  ['source', (wire: DataView) => wire.setUint8(1, 3)],
  ['flags', (wire: DataView) => wire.setUint8(2, 0x10)],
  ['source id', (wire: DataView) => wire.setUint8(56, 32)],
  ['width', (wire: DataView) => wire.setUint16(6, 0, true)],
  ['sent time', (wire: DataView) => wire.setBigInt64(16, -2n, true)],
  ['view NaN', (wire: DataView) => wire.setFloat64(24, NaN, true)],
  ['coverage outside view', (wire: DataView) => wire.setFloat64(40, 0, true)],
] as const;

/** Where the bins start (design 3.7): source id, device-id block (0x04), extension area (0x08). */
function pixelOffset(buffer: ArrayBuffer): number {
  const wire = new DataView(buffer);
  const flags = wire.getUint8(2);
  let offset = 56 + wire.getUint8(3);
  if (flags & 4) offset += 1 + wire.getUint8(offset);
  if (flags & 8) offset += 2 + wire.getUint16(offset, true);
  return offset;
}

describe('shared Python v2 scope wire fixtures', () => {
  it('exposes the wire decoders from the pure frame contract', async () => {
    expect(await import('../scope-frame')).toMatchObject({ parseCurrentScopeFrame, parseScopeGranted });
  });
  it('discovers the producer fixtures with their sidecars', () => {
    // MOR-5509 S1: `iq_fft_levels.bin` (lane S1-wire, the levels TLV) joins the
    // eight the list grew from; the Python suite pins the same nine.
    expect(names).toHaveLength(9);
    expect(names.filter(name => name !== 'iq_fft_levels.bin')).toHaveLength(8);
    expect(names).toEqual(expect.arrayContaining([
      'audio_fft.bin', 'desktop_2800.bin', 'iq_fft.bin', 'iq_fft_levels.bin', 'out_of_range.bin',
      'partial_coverage.bin', 'pixels_null.bin', 'radio.bin', 'rigdeck_1024.bin',
    ]));
    for (const name of names) expect(() => loadScopeWireGolden(name)).not.toThrow();
  });
  it.each(names)('decodes %s with wire identity and zero pixel copies', name => {
    const { buffer, expected } = loadScopeWireGolden(name);
    const result = ingressScopeFrame(buffer, context);
    expect(result.ok).toBe(true);
    if (!result.ok) throw new Error(result.reason);
    const frame = result.frame;
    // The whole producer document, `receiver` included; `deviceId` and `levels`
    // only where the sidecar states them (no fixture carries a device id).
    expect(frame).toEqual(scopeWireGoldenFrame(expected));
    expect(Object.isFrozen(frame)).toBe(true);
    if (frame.pixels) {
      expect(frame.pixels.buffer).toBe(buffer);
      expect(frame.pixels.byteOffset).toBe(pixelOffset(buffer));
    }
    expect(result.geometry).toMatchObject({ mode: 3, width: expected.width,
      sourceId: expected.source_id, receiver: expected.receiver,
      view: { startHz: expected.view_start_hz, endHz: expected.view_end_hz },
      coverage: { startHz: expected.coverage_start_hz, endHz: expected.coverage_end_hz } });
  });
  it.each(malformedHeaderCases)('rejects malformed %s', (_name, mutate) => {
    const buffer = load('radio.bin'); mutate(new DataView(buffer));
    expect(parseCurrentScopeFrame(buffer, context).ok).toBe(false);
  });
  it('names the unknown-flag rejection, which the stream drops without a reset', () => {
    for (const bit of [0x10, 0x20, 0x40, 0x80]) {
      const buffer = load('radio.bin'); new DataView(buffer).setUint8(2, 2 | bit);
      expect(parseCurrentScopeFrame(buffer, context)).toEqual({ ok: false, reason: 'flags' });
    }
  });
  it('rejects v1 and truncated or trailing payloads', () => {
    const buffer = load('radio.bin');
    new DataView(buffer).setUint8(0, 1);
    expect(parseCurrentScopeFrame(buffer, context)).toEqual({ ok: false, reason: 'message type' });
    expect(parseCurrentScopeFrame(load('radio.bin').slice(0, -1), context).ok).toBe(false);
    expect(parseCurrentScopeFrame(new ArrayBuffer(55), context)).toEqual({ ok: false, reason: 'short header' });
  });
});

describe('v2 device-id block and extension area (MOR-5509 S1, design 3.7)', () => {
  const LEVELS: ScopeLevels = { levelMax: 160, dbFloor: -130, dbPerStep: 1.5 };
  /**
   * The design's layout byte for byte, independent of the fixture helper:
   * header, source id `iq_fft`, `u8 5` + `rspdx`, `u16 LE 11`, then
   * `01 09 | u8 160 | f32 -130 | f32 1.5`, then two bins.
   */
  function designFrame(): ArrayBuffer {
    const sourceId = 'iq_fft', deviceId = 'rspdx', pixels = [10, 200];
    const buffer = new ArrayBuffer(56 + 6 + 6 + 13 + pixels.length);
    const wire = new DataView(buffer); const bytes = new Uint8Array(buffer);
    wire.setUint8(0, 2); wire.setUint8(1, 2); wire.setUint8(2, 0x02 | 0x04 | 0x08); wire.setUint8(3, sourceId.length);
    wire.setUint16(4, 65535, true); wire.setUint16(6, pixels.length, true);
    wire.setUint32(8, 7, true); wire.setUint32(12, 3, true); wire.setBigInt64(16, -1n, true);
    wire.setFloat64(24, 14_000_000, true); wire.setFloat64(32, 14_100_000, true);
    wire.setFloat64(40, 14_000_000, true); wire.setFloat64(48, 14_100_000, true);
    let offset = 56;
    bytes.set(Array.from(sourceId, character => character.charCodeAt(0)), offset); offset += 6;
    bytes[offset] = 5; bytes.set(Array.from(deviceId, character => character.charCodeAt(0)), offset + 1); offset += 6;
    wire.setUint16(offset, 11, true); offset += 2;
    bytes[offset] = 0x01; bytes[offset + 1] = 9; offset += 2;
    bytes[offset] = 160; wire.setFloat32(offset + 1, -130, true); wire.setFloat32(offset + 5, 1.5, true); offset += 9;
    bytes.set(pixels, offset);
    return buffer;
  }
  /** A plain frame with one levels TLV; the mutation points are its area's offsets. */
  const levelsFrame = () => scopeWire({ source: 'iq_fft', receiver: null, extension: [{ type: 0x01, levels: LEVELS }] });
  const EXT_LENGTH = 56 + 'scope'.length, TLV_TYPE = EXT_LENGTH + 2, LEVEL_MAX = TLV_TYPE + 2;

  const malformedExtensionCases = [
    ['the area runs past the frame', (wire: DataView) => wire.setUint16(EXT_LENGTH, 20, true)],
    ['a TLV header is cut', (wire: DataView) => wire.setUint16(EXT_LENGTH, 1, true)],
    ['a TLV value overruns the area', (wire: DataView) => wire.setUint8(TLV_TYPE + 1, 10)],
    ['the levels TLV has another length', (wire: DataView) => { wire.setUint16(EXT_LENGTH, 10, true); wire.setUint8(TLV_TYPE + 1, 8); }],
    ['a dB value is not a number', (wire: DataView) => wire.setFloat32(LEVEL_MAX + 1, NaN, true)],
  ] as const;

  const malformedDeviceIdCases = [
    ['the length byte is missing', (bytes: Uint8Array) => bytes.slice(0, 61)],
    ['the id is empty', (bytes: Uint8Array) => { bytes[61] = 0; return bytes; }],
    ['the id is not printable ASCII', (bytes: Uint8Array) => { bytes[62] = 10; return bytes; }],
    ['the id runs past the frame', (bytes: Uint8Array) => bytes.slice(0, 62)],
  ] as const;

  it('keeps parseCurrentScopeFrame free of module scope because the journey witness injects its source text into the page', () => {
    const standalone = new Function(`return (${parseCurrentScopeFrame.toString()})`)() as typeof parseCurrentScopeFrame;
    const compare = (buffer: ArrayBuffer, ok: boolean) => {
      const expected = parseCurrentScopeFrame(buffer, context);
      const actual = standalone(buffer, context);
      expect(expected.ok).toBe(ok);
      // Includes every frame field on success and the exact reason on rejection.
      expect(actual).toEqual(expected);
      if (actual.ok) {
        expect(Object.isFrozen(actual.frame)).toBe(true);
        if (actual.frame.levels) expect(Object.isFrozen(actual.frame.levels)).toBe(true);
        if (actual.frame.audioAxis) expect(Object.isFrozen(actual.frame.audioAxis)).toBe(true);
        if (actual.frame.pixels) {
          expect(actual.frame.pixels.buffer).toBe(buffer);
          expect(actual.frame.pixels.byteOffset).toBe(pixelOffset(buffer));
        }
      }
      return actual;
    };
    for (const name of names) {
      const { buffer, expected } = loadScopeWireGolden(name);
      expect(compare(buffer, true)).toEqual({ ok: true, frame: scopeWireGoldenFrame(expected) });
    }
    for (const buffer of [designFrame(), scopeWire(), scopeWire({ extension: [] }),
      scopeWire({ extension: [{ type: 0x01, levels: { ...LEVELS, dbPerStep: 0.1 } }] }),
      scopeWire({ extension: [{ type: 0x7f, value: new Uint8Array([1, 2, 3]) },
        { type: 0x01, levels: LEVELS }, { type: 0x7e, value: new Uint8Array() }] }),
      // MOR-5865: the audio axis (u8 lower, f64 LE carrier Hz).
      scopeWire({ extension: [{ type: 0x02, value: axisBytes(false, 14_099_400) }] }),
    ]) compare(buffer, true);
    for (const boundary of loadScopeLevelsContract().cases) {
      if (boundary.wireRepresentable) {
        compare(scopeWire({ extension: [{ type: 0x01, levels: boundary.levels }] }), boundary.accepted);
      }
    }
    for (const [, mutate] of malformedHeaderCases) {
      const buffer = load('radio.bin'); mutate(new DataView(buffer));
      compare(buffer, false);
    }
    for (const bit of [0x10, 0x20, 0x40, 0x80]) {
      const buffer = load('radio.bin'); new DataView(buffer).setUint8(2, 2 | bit);
      compare(buffer, false);
    }
    const v1 = load('radio.bin'); new DataView(v1).setUint8(0, 1);
    const original = new Uint8Array(load('radio.bin'));
    const trailing = new Uint8Array(original.length + 1); trailing.set(original);
    for (const buffer of [v1, original.buffer.slice(0, -1), new ArrayBuffer(55), trailing.buffer]) {
      compare(buffer, false);
    }
    for (const [, mutate] of malformedExtensionCases) {
      const buffer = levelsFrame(); mutate(new DataView(buffer));
      compare(buffer, false);
    }
    compare(scopeWire({ extension: [{ type: 0x01, levels: LEVELS }, { type: 0x01, levels: LEVELS }] }), false);
    for (const [, mutate] of malformedDeviceIdCases) {
      compare(mutate(new Uint8Array(scopeWire({ deviceId: 'x' }))).buffer as ArrayBuffer, false);
    }
  });

  // Non-wire-representable cases are producer constructor checks covered by the Python tests.
  it.each(loadScopeLevelsContract().cases.filter(boundary => boundary.wireRepresentable))('matches the producer levels domain: $name', boundary => {
    const { levels } = boundary;
    const result = parseCurrentScopeFrame(scopeWire({ extension: [{ type: 0x01, levels }] }), context);
    if (boundary.accepted) {
      expect(result.ok).toBe(true);
      if (!result.ok) throw new Error(result.reason);
      expect(result.frame.levels).toEqual({ ...levels, dbFloor: Math.fround(levels.dbFloor), dbPerStep: Math.fround(levels.dbPerStep) });
    } else expect(result).toEqual({ ok: false, reason: 'extension' });
  });

  it('decodes the design layout: device id, levels, then the bins without copying', () => {
    const buffer = designFrame();
    const result = parseCurrentScopeFrame(buffer, context);
    expect(result.ok).toBe(true); if (!result.ok) throw new Error(result.reason);
    expect(result.frame).toEqual({ source: 'iq_fft', sourceId: 'iq_fft', deviceId: 'rspdx',
      levels: { levelMax: 160, dbFloor: -130, dbPerStep: 1.5 }, receiver: null, epoch: 7, seq: 3, sentAtMs: null,
      viewStartHz: 14_000_000, viewEndHz: 14_100_000, coverageStartHz: 14_000_000, coverageEndHz: 14_100_000,
      width: 2, pixels: new Uint8Array([10, 200]), outOfRange: false });
    expect(result.frame.pixels!.buffer).toBe(buffer);
    expect(result.frame.pixels!.byteOffset).toBe(56 + 6 + 6 + 13);
    expect(Object.isFrozen(result.frame.levels)).toBe(true);
    expect(pixelOffset(buffer)).toBe(56 + 6 + 6 + 13);
  });
  it('states no scale and no device on a frame that carries neither', () => {
    const frame = parseCurrentScopeFrame(scopeWire(), context);
    expect(frame.ok).toBe(true); if (!frame.ok) throw new Error(frame.reason);
    expect(frame.frame).not.toHaveProperty('levels');
    expect(frame.frame).not.toHaveProperty('deviceId');
    const empty = parseCurrentScopeFrame(scopeWire({ extension: [] }), context);
    expect(empty.ok).toBe(true); if (!empty.ok) throw new Error(empty.reason);
    expect(empty.frame).not.toHaveProperty('levels');
  });
  it('reads the dB pair as float32', () => {
    const frame = parseCurrentScopeFrame(scopeWire({ extension: [{ type: 0x01,
      levels: { levelMax: 160, dbFloor: -130, dbPerStep: 0.1 } }] }), context);
    expect(frame.ok).toBe(true); if (!frame.ok) throw new Error(frame.reason);
    expect(frame.frame.levels).toEqual({ levelMax: 160, dbFloor: -130, dbPerStep: Math.fround(0.1) });
  });
  it('reads the audio axis (TLV 0x02, MOR-5865) and refuses a wrong length', () => {
    const frame = parseCurrentScopeFrame(scopeWire({ extension: [{ type: 0x02, value: axisBytes(true, 14_099_400) }] }), context);
    expect(frame.ok).toBe(true); if (!frame.ok) throw new Error(frame.reason);
    expect(frame.frame.audioAxis).toEqual({ carrierHz: 14_099_400, lower: true });
    const short = parseCurrentScopeFrame(scopeWire({ extension: [{ type: 0x02, value: axisBytes(true, 14_099_400).slice(0, 8) }] }), context);
    expect(short).toEqual({ ok: false, reason: 'extension' });
  });
  it('skips unknown TLV types by their length, before and after the levels', () => {
    const buffer = scopeWire({ extension: [{ type: 0x7f, value: new Uint8Array([1, 2, 3]) },
      { type: 0x01, levels: LEVELS }, { type: 0x7e, value: new Uint8Array() }] });
    const frame = parseCurrentScopeFrame(buffer, context);
    expect(frame.ok).toBe(true); if (!frame.ok) throw new Error(frame.reason);
    expect(frame.frame.levels).toEqual(LEVELS);
    expect(frame.frame.pixels).toEqual(new Uint8Array([0, 64, 128, 255]));
    expect(frame.frame.pixels!.buffer).toBe(buffer);
    // 2 (length) + 5 (unknown) + 11 (levels) + 2 (empty unknown) bytes of area before the bins.
    expect(frame.frame.pixels!.byteOffset).toBe(56 + 'scope'.length + 20);
  });
  it.each(malformedExtensionCases)('rejects a frame whose extension area is malformed: %s', (_name, mutate) => {
    const buffer = levelsFrame(); mutate(new DataView(buffer));
    expect(parseCurrentScopeFrame(buffer, context)).toEqual({ ok: false, reason: 'extension' });
  });
  it('rejects two levels TLVs in one frame', () => {
    const buffer = scopeWire({ extension: [{ type: 0x01, levels: LEVELS }, { type: 0x01, levels: LEVELS }] });
    expect(parseCurrentScopeFrame(buffer, context)).toEqual({ ok: false, reason: 'extension' });
  });
  // `scopeWire({ deviceId: 'x' })`: header, `scope`, `01 78`, four bins — the length byte is at 61.
  it.each(malformedDeviceIdCases)('rejects a device-id block where %s', (_name, mutate) => {
    const buffer = mutate(new Uint8Array(scopeWire({ deviceId: 'x' }))).buffer as ArrayBuffer;
    expect(parseCurrentScopeFrame(buffer, context)).toEqual({ ok: false, reason: 'device id' });
  });
  it('decodes the producer levels fixture iq_fft_levels.bin', () => {
    const { buffer, expected } = loadScopeWireGolden('iq_fft_levels.bin');
    const result = ingressScopeFrame(buffer, context);
    expect(result.ok).toBe(true); if (!result.ok) throw new Error(result.reason);
    // Flag 0x08 with TLV 0x01 and no device-id block: the sidecar's `levels`,
    // then the bins after the header, the source id, the u16 length and the
    // 11 record bytes (2 header + 9 value), still a view of the same buffer.
    expect(new DataView(buffer).getUint8(2)).toBe(0x02 | 0x08);
    expect(result.frame.levels).toEqual(scopeWireGoldenFrame(expected).levels);
    expect(result.frame).not.toHaveProperty('deviceId');
    expect(result.frame.pixels!.buffer).toBe(buffer);
    expect(result.frame.pixels!.byteOffset).toBe(56 + new DataView(buffer).getUint8(3) + 2 + 11);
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
