import { readFileSync, readdirSync } from 'node:fs';
import { resolve } from 'node:path';
import type { ScopeFrame } from '../scope-frame';

/** Test mutations start from the repository's real producer v2 fixture header. */
export function scopeWire(overrides: Partial<Omit<ScopeFrame, 'pixels'>> & { pixels?: Uint8Array | null } = {}): ArrayBuffer {
  const path = resolve(process.cwd(), '../tests/fixtures/scope-wire/radio.bin');
  const original = readFileSync(path);
  const wire = new DataView(original.buffer, original.byteOffset, original.byteLength);
  const identity = overrides.sourceId ?? 'scope';
  const pixels = overrides.pixels === undefined ? new Uint8Array([0, 64, 128, 255]) : overrides.pixels;
  const width = overrides.width ?? (pixels?.length || 4);
  const buffer = new ArrayBuffer(56 + identity.length + (pixels?.length ?? 0));
  const bytes = new Uint8Array(buffer);
  bytes.set(original.subarray(0, 56));
  const header = new DataView(buffer);
  header.setUint8(1, ['radio', 'audio_fft', 'iq_fft'].indexOf(overrides.source ?? 'radio'));
  header.setUint8(2, (overrides.outOfRange ? 1 : 0) | (pixels ? 2 : 0));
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
  if (pixels) bytes.set(pixels, 56 + identity.length);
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
export function loadScopeEnableGolden(): Record<string, Record<string, unknown>> {
  return JSON.parse(readFileSync(resolve(goldenRoot, 'enable-control.json'), 'utf8'));
}

export function loadScopeHiddenCauseGolden(cause: 'scope_off' | 'output_off'): Record<'hidden' | 'recovered', Record<string, unknown>> {
  return JSON.parse(readFileSync(resolve(goldenRoot, `${cause.replace('_', '-')}-state.json`), 'utf8'));
}

export const scopeWireGoldenNames = readdirSync(goldenRoot).filter(name => name.endsWith('.bin')).sort();
type ScopeWireGolden = {
  source: ScopeFrame['source']; source_id: string; receiver: number | null;
  view_start_hz: number; view_end_hz: number; coverage_start_hz: number; coverage_end_hz: number;
  width: number; pixels: number[] | null; out_of_range: boolean; epoch: number; seq: number; sent_at_ms: number | null;
};
export function loadScopeWireGolden(name: string): { buffer: ArrayBuffer; expected: ScopeWireGolden } {
  const bytes = readFileSync(resolve(goldenRoot, name));
  return { buffer: bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer,
    expected: JSON.parse(readFileSync(resolve(goldenRoot, name.replace('.bin', '.json')), 'utf8')) };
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

export type AudioScopeGolden = {
  frame: ScopeWireGolden;
  audioPassband: { tunedHz: number; carrierOffsetHz: number; sideband: 'upper' | 'lower' | 'both'; lowOffsetHz: number; highOffsetHz: number };
  input: { mode: string; cwPitchHz: number | null; sampleRateHz: number; fftSize: number; toneHz: number };
};
export const audioScopeGoldenNames = ['audio-usb-tone', 'audio-lsb-tone', 'audio-cwu-tone', 'audio-cwl-tone'] as const;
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
    tunedHz: number; mode: string; filterWidthHz: number; toneHz: number; sampleRateHz: number;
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
