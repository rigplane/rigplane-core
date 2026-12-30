import { readFileSync, readdirSync } from 'node:fs';
import { resolve } from 'node:path';
import { parseCurrentScopeFrame } from '../scope-frame';
import type { ScopeFrame, ScopeLevels } from '../scope-frame';
import type { ScopeGranted, ScopeSubscribeMessage } from '../scope-view';
import type { WsIncoming } from '../../types/protocol';

/**
 * MOR-5509 S1: one record of the v2 extension area (design 3.7) — the levels
 * TLV (type 0x01), or any other type with its raw value bytes.
 */
export type ScopeWireTlv = { readonly type: 0x01; readonly levels: ScopeLevels }
  | { readonly type: number; readonly value: Uint8Array };

/** `u8 type, u8 len, value[len]`; levels = u8 level_max, f32 LE db_floor, f32 LE db_per_step. */
function scopeWireTlvBytes(tlv: ScopeWireTlv): number[] {
  if (!('levels' in tlv)) return [tlv.type, tlv.value.length, ...tlv.value];
  const value = new Uint8Array(9);
  const view = new DataView(value.buffer);
  view.setUint8(0, tlv.levels.levelMax);
  view.setFloat32(1, tlv.levels.dbFloor, true);
  view.setFloat32(5, tlv.levels.dbPerStep, true);
  return [0x01, 9, ...value];
}

/**
 * Test mutations start from the repository's real producer v2 fixture header.
 * The body follows design 3.7: source id, device-id block (flag 0x04),
 * extension area (flag 0x08), then the bins.
 */
export function scopeWire(overrides: Partial<Omit<ScopeFrame, 'pixels' | 'deviceId' | 'levels'>> & {
  pixels?: Uint8Array | null;
  /** The device-id block: `u8 len` + ASCII id. */
  deviceId?: string;
  /** The extension area: `u16 LE` total length + the records in wire order. */
  extension?: readonly ScopeWireTlv[];
} = {}): ArrayBuffer {
  const path = resolve(process.cwd(), '../tests/fixtures/scope-wire/radio.bin');
  const original = readFileSync(path);
  const wire = new DataView(original.buffer, original.byteOffset, original.byteLength);
  const identity = overrides.sourceId ?? 'scope';
  const pixels = overrides.pixels === undefined ? new Uint8Array([0, 64, 128, 255]) : overrides.pixels;
  const width = overrides.width ?? (pixels?.length || 4);
  const deviceId = overrides.deviceId;
  const extension = overrides.extension === undefined ? null
    : overrides.extension.flatMap(scopeWireTlvBytes);
  const buffer = new ArrayBuffer(56 + identity.length + (deviceId === undefined ? 0 : 1 + deviceId.length)
    + (extension === null ? 0 : 2 + extension.length) + (pixels?.length ?? 0));
  const bytes = new Uint8Array(buffer);
  bytes.set(original.subarray(0, 56));
  const header = new DataView(buffer);
  header.setUint8(1, ['radio', 'audio_fft', 'iq_fft'].indexOf(overrides.source ?? 'radio'));
  header.setUint8(2, (overrides.outOfRange ? 1 : 0) | (pixels ? 2 : 0)
    | (deviceId === undefined ? 0 : 4) | (extension === null ? 0 : 8));
  header.setUint8(3, identity.length);
  const receiver = overrides.receiver === undefined ? 0 : overrides.receiver;
  header.setUint16(4, receiver === null ? 65535 : receiver, true);
  header.setUint16(6, width, true);
  header.setUint32(8, overrides.epoch ?? 1, true);
  header.setUint32(12, overrides.seq ?? 0, true);
  header.setBigInt64(16, overrides.sentAtMs == null ? -1n : BigInt(overrides.sentAtMs), true);
  const start = overrides.viewStartHz ?? wire.getFloat64(24, true);
  const end = overrides.viewEndHz ?? wire.getFloat64(32, true);
  header.setFloat64(24, start, true); header.setFloat64(32, end, true);
  header.setFloat64(40, overrides.coverageStartHz ?? start, true);
  header.setFloat64(48, overrides.coverageEndHz ?? end, true);
  bytes.set(Array.from(identity, character => character.charCodeAt(0)), 56);
  let offset = 56 + identity.length;
  if (deviceId !== undefined) {
    bytes[offset] = deviceId.length;
    bytes.set(Array.from(deviceId, character => character.charCodeAt(0)), offset + 1);
    offset += 1 + deviceId.length;
  }
  if (extension !== null) {
    header.setUint16(offset, extension.length, true);
    bytes.set(extension, offset + 2);
    offset += 2 + extension.length;
  }
  if (pixels) bytes.set(pixels, offset);
  return buffer;
}
export const scopeFixtures = {
  radio: Array.from(new Uint8Array(scopeWire({ sourceId: 'scope-1', epoch: 7, seq: 65535 }))),
  audio: Array.from(new Uint8Array(scopeWire({ source: 'audio_fft', sourceId: 'scope-1', epoch: 7,
    receiver: 1, seq: 17, viewStartHz: 7_100_000, viewEndHz: 7_103_000, pixels: new Uint8Array([1, 127, 254]) }))),
  outOfRange: Array.from(new Uint8Array(scopeWire({ sourceId: 'scope-1', epoch: 7, receiver: 1,
    viewStartHz: 144_000_000, viewEndHz: 148_000_000, outOfRange: true, pixels: null }))),
};


const goldenRoot = resolve(process.cwd(), '../tests/fixtures/scope-wire');
export function loadScopeLevelsContract(): {
  cases: { name: string; levels: ScopeLevels;
    accepted: boolean; wireRepresentable: boolean }[];
} {
  const document = JSON.parse(readFileSync(resolve(goldenRoot, 'levels-contract.json'), 'utf8')) as {
    cases: { name: string; levels: { level_max: number | string; db_floor: number | string; db_per_step: number | string };
      accepted: boolean; wireRepresentable: boolean }[];
  };
  const number = (value: number | string) => typeof value === 'number' ? value
    : value === 'nan' ? NaN : value === 'inf' ? Infinity : -Infinity;
  return { cases: document.cases.map(boundary => ({ ...boundary, levels: {
    levelMax: number(boundary.levels.level_max),
    dbFloor: number(boundary.levels.db_floor),
    dbPerStep: number(boundary.levels.db_per_step),
  } })) };
}

export function loadScopeEnableGolden(): Record<string, Record<string, unknown>> {
  return JSON.parse(readFileSync(resolve(goldenRoot, 'enable-control.json'), 'utf8'));
}

export function loadScopeHiddenCauseGolden(cause: 'scope_off' | 'output_off'): Record<'hidden' | 'recovered', Record<string, unknown>> {
  return JSON.parse(readFileSync(resolve(goldenRoot, `${cause.replace('_', '-')}-state.json`), 'utf8'));
}

export const scopeWireGoldenNames = readdirSync(goldenRoot).filter(name => name.endsWith('.bin')).sort();
/**
 * One producer sidecar as `rigplane_testkit/scope_golden.py` writes it
 * (`scope_golden_document`), field names included. The two optional wire facts
 * are keys only where the frame carries them: `device_id` (the device-id
 * block, flag 0x04) and `levels` (TLV 0x01 in the extension area, flag 0x08).
 * No shared fixture carries a device id today: the hub keeps it off the wire.
 */
type ScopeWireGolden = {
  source: ScopeFrame['source']; source_id: string; receiver: number | null;
  view_start_hz: number; view_end_hz: number; coverage_start_hz: number; coverage_end_hz: number;
  width: number; pixels: number[] | null; out_of_range: boolean; epoch: number; seq: number; sent_at_ms: number | null;
  device_id?: string;
  levels?: { level_max: number; db_floor: number; db_per_step: number };
};
export function loadScopeWireGolden(name: string): { buffer: ArrayBuffer; expected: ScopeWireGolden } {
  const bytes = readFileSync(resolve(goldenRoot, name));
  return { buffer: bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer,
    expected: JSON.parse(readFileSync(resolve(goldenRoot, name.replace('.bin', '.json')), 'utf8')) };
}

/**
 * The sidecar as the client's frame contract states it — the fields
 * `tests/scope/test_wire_v2.py: parse_fixture_json` reads for the Python
 * decoder: all of them and nothing else. `deviceId` and `levels` are keys only
 * where the sidecar has them, and the dB pair is float32 as the wire carries
 * it. The return type makes a dropped field a compile error, not a red test.
 */
export function scopeWireGoldenFrame(sidecar: ScopeWireGolden): ScopeFrame {
  const { levels } = sidecar;
  return {
    source: sidecar.source, sourceId: sidecar.source_id, receiver: sidecar.receiver,
    ...(sidecar.device_id === undefined ? {} : { deviceId: sidecar.device_id }),
    ...(levels === undefined ? {} : { levels: {
      levelMax: levels.level_max, dbFloor: Math.fround(levels.db_floor), dbPerStep: Math.fround(levels.db_per_step) } }),
    viewStartHz: sidecar.view_start_hz, viewEndHz: sidecar.view_end_hz,
    coverageStartHz: sidecar.coverage_start_hz, coverageEndHz: sidecar.coverage_end_hz,
    width: sidecar.width, pixels: sidecar.pixels === null ? null : Uint8Array.from(sidecar.pixels),
    outOfRange: sidecar.out_of_range, epoch: sidecar.epoch, seq: sidecar.seq, sentAtMs: sidecar.sent_at_ms,
  };
}

/** MOR-4532: the shared control documents tests/scope/test_wire_v2.py also decodes. */
export function loadScopeControlGolden(): Record<string, Record<string, unknown>> {
  return JSON.parse(readFileSync(resolve(process.cwd(), '../tests/fixtures/scope-control/control.json'), 'utf8'));
}

/**
 * MOR-4534: grant replies the real Python handler produced for named source
 * states (tests/web/test_scope_reply_fixture.py replays every case and
 * asserts these exact documents). Component tests feed only these.
 */
export function loadScopeReply(name: string): Record<string, unknown> {
  const replies = JSON.parse(readFileSync(resolve(process.cwd(), '../tests/fixtures/scope-control/replies.json'), 'utf8')) as
    Record<string, { granted: Record<string, unknown> }>;
  const reply = replies[name];
  if (reply === undefined) throw new Error(`no scope reply named ${name}`);
  return reply.granted;
}

export type IqScopeReplay = {
  tunedHz: number;
  capabilities: Record<string, unknown>;
  initialSubscribe: ScopeSubscribeMessage;
  initialGrant: ScopeGranted;
  subscribe: ScopeSubscribeMessage;
  messages: ScopeGranted[];
  frame: ScopeWireGolden;
};

/** Paired with tests/web/test_iq_scope_replay_fixture.py over the real HTTP/WS server. */
export function loadIqScopeReplay(): { replay: IqScopeReplay; buffer: ArrayBuffer } {
  const root = resolve(process.cwd(), '../tests/fixtures/scope-iq-replay');
  const bytes = readFileSync(resolve(root, 'zoom-levels.bin'));
  return { replay: JSON.parse(readFileSync(resolve(root, 'zoom-levels.json'), 'utf8')) as IqScopeReplay,
    buffer: bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer };
}

type StateUpdate = Extract<WsIncoming, { type: 'state_update' }>;
type IqPassbandReplay = {
  capabilities: Record<string, unknown>;
  connected: StateUpdate;
  confirmation: StateUpdate;
  messages: ScopeGranted[];
  wireHex: string;
};

export function loadIqPassbandReplay(): { replay: IqPassbandReplay; buffer: ArrayBuffer } {
  const path = resolve(process.cwd(), '../tests/fixtures/scope-iq-replay/g7250-passband.json');
  const replay = JSON.parse(readFileSync(path, 'utf8')) as IqPassbandReplay;
  const buffer = Uint8Array.from(Buffer.from(replay.wireHex, 'hex')).buffer;
  return { replay, buffer };
}

export type AudioScopeGolden = {
  frame: ScopeWireGolden;
  audioPassband: { tunedHz: number; carrierOffsetHz: number; sideband: 'upper' | 'lower' | 'both'; lowOffsetHz: number; highOffsetHz: number };
  input: { mode: string; cwPitchHz: number | null; sampleRateHz: number; fftSize: number; toneHz: number; filterWidthHz: number };
};
export const audioScopeGoldenNames = ['audio-usb-tone', 'audio-lsb-tone', 'audio-cwu-tone', 'audio-cwl-tone', 'audio-cw-tone'] as const;
export function loadAudioScopeGolden(name: string): { buffer: ArrayBuffer; expected: AudioScopeGolden } {
  const root = resolve(process.cwd(), '../tests/fixtures/audio-scope-render');
  const bytes = readFileSync(resolve(root, `${name}.bin`));
  return { buffer: bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer,
    expected: JSON.parse(readFileSync(resolve(root, `${name}.json`), 'utf8')) };
}

/**
 * MOR-4604: the socket messages the real server path sends for the audio
 * passband subscription (tests/test_audio_scope_passband_replay.py asserts
 * these exact documents and frame bytes).
 */
export type AudioPassbandReplay = {
  case: {
    tunedHz: number; mode: string; filterWidthHz: number; toneHz: number; sampleRateHz?: number;
    /** `rtty-pair` (MOR-5865 R7): the two tones of the frame, instead of `toneHz`. */
    tonesHz?: readonly number[];
    subscribe: Record<string, unknown>;
  };
  messages: Record<string, unknown>[];
};
export function loadAudioPassbandReplay(name: string): { replay: AudioPassbandReplay; frame: ArrayBuffer } {
  const root = resolve(process.cwd(), '../tests/fixtures/audio-scope-passband');
  const bytes = readFileSync(resolve(root, `${name}.bin`));
  return { replay: JSON.parse(readFileSync(resolve(root, `${name}.json`), 'utf8')) as AudioPassbandReplay,
    frame: bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer };
}

/**
 * MOR-4452: the exact /api/v1/scope wire documents the real journey produced
 * from a trimmed SCROLL-C hardware wave (the radio's ±49.25 kHz sweep extent
 * at the ±50 kHz preset expanded to the preset's 100 kHz window), one per
 * Icom profile — tests/test_scroll_c_span_preset_wire_mor4452.py::
 * test_trimmed_scroll_c_wave_streams_the_span_preset_window asserts the
 * server sends exactly these documents.
 */
export function loadScrollCScopeGolden(name: 'ic705' | 'ic7300'): { buffer: ArrayBuffer; expected: ScopeWireGolden } {
  const root = resolve(process.cwd(), '../tests/fixtures/scope-scroll-c');
  const bytes = readFileSync(resolve(root, `${name}.bin`));
  return { buffer: bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer,
    expected: JSON.parse(readFileSync(resolve(root, `${name}.json`), 'utf8')) };
}

/**
 * MOR-6492: recorded panorama lines (`*.frames` — u32-LE-length-prefixed wire
 * frames, paths relative to the frontend root) decoded through the product
 * frame decoder. A recording that stops decoding fails loudly, like a corrupt
 * fixture should.
 */
export function loadRecordedScopeLines(path: string): ScopeFrame[] {
  const bytes = readFileSync(resolve(process.cwd(), path));
  const frames: ScopeFrame[] = [];
  for (let offset = 0; offset < bytes.length;) {
    const length = bytes.readUInt32LE(offset);
    offset += 4;
    const wire = Uint8Array.from(bytes.subarray(offset, offset + length)).buffer;
    offset += length;
    const parsed = parseCurrentScopeFrame(wire, { source: 'radio', sourceId: 'recording', epoch: 1 });
    if (!parsed.ok) throw new Error(parsed.reason);
    frames.push(parsed.frame);
  }
  return frames;
}
