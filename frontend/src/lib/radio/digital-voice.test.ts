import { describe, expect, it } from 'vitest';
import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import {
  DIGITAL_VOICE_CAPABILITY,
  FREEDV_MODE_LABEL,
  digitalVoiceReceiver,
  digitalVoiceSwitchedOffToast,
  effectiveMode,
  hasDigitalVoice,
  isDigitalVoiceOn,
  withFreeDvMode,
} from './digital-voice';

const capsWith = (capabilities: string[]): Capabilities =>
  ({ capabilities }) as unknown as Capabilities;
const stateWith = (digitalVoice: unknown): ServerState =>
  ({ digitalVoice }) as unknown as ServerState;
const dvOn = { enabled: true, receiver: 0, sync: false, snr_db: null, tune_hint: 0, overloaded: false };

describe('digital-voice shared helper (MOR-3139)', () => {
  it('names the capability the server projects', () => {
    expect(DIGITAL_VOICE_CAPABILITY).toBe('digital_voice');
    expect(FREEDV_MODE_LABEL).toBe('FreeDV');
  });

  it('detects the capability', () => {
    expect(hasDigitalVoice(capsWith(['audio', 'digital_voice']))).toBe(true);
    expect(hasDigitalVoice(capsWith(['audio']))).toBe(false);
    expect(hasDigitalVoice(null)).toBe(false);
    expect(hasDigitalVoice(undefined)).toBe(false);
  });

  it('reads the on/off flag', () => {
    expect(isDigitalVoiceOn(stateWith(dvOn))).toBe(true);
    expect(isDigitalVoiceOn(stateWith({ ...dvOn, enabled: false }))).toBe(false);
    expect(isDigitalVoiceOn(stateWith(null))).toBe(false);
    expect(isDigitalVoiceOn(stateWith(undefined))).toBe(false);
    expect(isDigitalVoiceOn(null)).toBe(false);
  });

  it('maps the surviving switch-off reasons to their toasts', () => {
    expect(digitalVoiceSwitchedOffToast('provider_error')).toBe('digitalVoiceDecoderFailed');
    expect(digitalVoiceSwitchedOffToast('receiver_not_in_stream')).toBe('digitalVoiceReceiverNotInStream');
  });

  it('keeps the generic template for dead or unknown switch-off reasons', () => {
    expect(digitalVoiceSwitchedOffToast('timeout')).toBeNull();
    expect(digitalVoiceSwitchedOffToast('superseded')).toBeNull();
    expect(digitalVoiceSwitchedOffToast(undefined)).toBeNull();
    expect(digitalVoiceSwitchedOffToast('')).toBeNull();
  });

  it('reads the decoder receiver, defaulting to 0', () => {
    expect(digitalVoiceReceiver(stateWith(dvOn))).toBe(0);
    expect(digitalVoiceReceiver(stateWith({ ...dvOn, receiver: 1 }))).toBe(1);
    expect(digitalVoiceReceiver(stateWith(null))).toBe(0);
    expect(digitalVoiceReceiver(null)).toBe(0);
  });

  it('inserts FreeDV third with the capability, leaving other rows alone', () => {
    expect(withFreeDvMode(['USB', 'LSB', 'CW', 'AM', 'FM'], true)).toEqual(
      ['USB', 'LSB', 'FreeDV', 'CW', 'AM', 'FM']);
  });

  it('returns the list unchanged without the capability', () => {
    const modes = ['USB', 'LSB', 'CW'];
    expect(withFreeDvMode(modes, false)).toEqual(modes);
    expect(withFreeDvMode(modes, false)).not.toBe(modes);
  });

  it('never duplicates an existing FreeDV cell', () => {
    expect(withFreeDvMode(['USB', 'LSB', 'FreeDV'], true)).toEqual(['USB', 'LSB', 'FreeDV']);
  });

  it('keeps third position on short lists and on radios without USB/LSB on top', () => {
    expect(withFreeDvMode(['AM', 'FM'], true)).toEqual(['AM', 'FM', 'FreeDV']);
    expect(withFreeDvMode([], true)).toEqual(['FreeDV']);
  });

  it('shows FreeDV while on, otherwise the observed mode untouched', () => {
    expect(effectiveMode('USB', stateWith(dvOn))).toBe('FreeDV');
    expect(effectiveMode('USB', stateWith({ ...dvOn, enabled: false }))).toBe('USB');
    expect(effectiveMode('USB', null)).toBe('USB');
    // The unread sentinel passes through — never a fabricated selection.
    expect(effectiveMode('', stateWith(dvOn))).toBe('FreeDV');
    expect(effectiveMode('', null)).toBe('');
  });
});
