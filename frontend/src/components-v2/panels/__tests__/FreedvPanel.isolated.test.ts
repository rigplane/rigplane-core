import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { mount, unmount, flushSync } from 'svelte';
import FreedvPanel from '../FreedvPanel.svelte';
import { t } from '$lib/i18n';
import { radio, resetRadioState } from '$lib/stores/radio.svelte';
import { beginCommand, resetCommandLifecycle } from '$lib/stores/commands.svelte';
import { audioManager } from '$lib/audio/audio-manager';
import type { ServerState } from '$lib/types/state';

const dispatchRadioIntent = vi.fn();

vi.mock('$lib/runtime/commands/radio-intents', () => ({
  dispatchRadioIntent: (...args: unknown[]) => dispatchRadioIntent(...args),
}));

let components: ReturnType<typeof mount>[] = [];

function dvState(over: Record<string, unknown> = {}): ServerState {
  return {
    active: 'MAIN',
    main: { freqHz: 14_074_000, mode: 'USB' },
    sub: { freqHz: 7_100_000, mode: 'USB' },
    digitalVoice: {
      enabled: true, receiver: 0, sync: false, snr_db: null, tune_hint: 0, overloaded: false,
      ...over,
    },
  } as unknown as ServerState;
}

function mountPanel() {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = mount(FreedvPanel, { target });
  flushSync();
  components.push(component);
  return target;
}

function badge(target: HTMLElement): HTMLElement | null {
  return target.querySelector<HTMLElement>('.v2-status-indicator');
}

beforeEach(() => {
  components = [];
  dispatchRadioIntent.mockClear();
  audioManager.setRxDigitalVoice(true);
  radio.current = dvState();
  flushSync();
});

afterEach(() => {
  components.forEach((component) => unmount(component));
  document.body.innerHTML = '';
  resetRadioState();
  resetCommandLifecycle();
  audioManager.setRxDigitalVoice(true);
});

describe('FreedvPanel (MOR-3139)', () => {
  it('shows NO SIGNAL grey without sync', () => {
    const target = mountPanel();
    expect(badge(target)?.textContent).toBe(t('core.freedv.state.noSignal'));
    expect(badge(target)?.dataset.color).toBe('muted');
    expect(target.querySelectorAll('.freedv-bar-on')).toHaveLength(0);
    // No sync: the quality word is a dash and no SNR is shown.
    expect(target.querySelector('.freedv-quality')?.textContent?.trim()).toBe('—');
    expect(target.querySelector('.freedv-snr')).toBeNull();
  });

  it('shows RECEIVING green with bars, word and SNR while in sync', () => {
    radio.current = dvState({ sync: true, snr_db: 8 });
    const target = mountPanel();
    expect(badge(target)?.textContent).toBe(t('core.freedv.state.receiving'));
    expect(badge(target)?.dataset.color).toBe('green');
    expect(target.querySelectorAll('.freedv-bar-on')).toHaveLength(3);
    expect(target.querySelector('.freedv-quality')?.textContent?.trim())
      .toBe(t('core.freedv.quality.good'));
    expect(target.querySelector('.freedv-snr')?.textContent).toContain('8');
  });

  it('shows WEAK SIGNAL amber with the break-up hint below 2 dB', () => {
    radio.current = dvState({ sync: true, snr_db: 1 });
    const target = mountPanel();
    expect(badge(target)?.textContent).toBe(t('core.freedv.state.weakSignal'));
    expect(badge(target)?.dataset.color).toBe('amber');
    expect(target.querySelector('.freedv-sub')?.textContent).toBe(t('core.freedv.state.weakHint'));
    expect(target.querySelectorAll('.freedv-bar-on')).toHaveLength(1);
    expect(target.querySelector('.freedv-quality')?.textContent?.trim())
      .toBe(t('core.freedv.quality.weak'));
  });

  it('shows the too-slow warning while overloaded, even with sync', () => {
    radio.current = dvState({ sync: true, snr_db: 9, overloaded: true });
    const target = mountPanel();
    expect(badge(target)?.textContent).toBe(t('core.freedv.state.overloaded'));
    expect(badge(target)?.dataset.color).toBe('amber');
  });

  it('offers Tune up +30 Hz when the signal is higher and there is no sync', () => {
    radio.current = dvState({ tune_hint: 1 });
    const target = mountPanel();
    expect(target.querySelector('.freedv-tune-hint')?.textContent)
      .toBe(t('core.freedv.tune.higher'));
    const button = Array.from(target.querySelectorAll('button'))
      .find((button) => button.textContent === t('core.freedv.tune.up'));
    expect(button?.getAttribute('title')).toBe(t('core.freedv.tune.upTitle'));
    button?.click();
    flushSync();
    expect(dispatchRadioIntent).toHaveBeenCalledExactlyOnceWith({
      name: 'set_freq', params: { freq: 14_074_030, receiver: 0 },
    });
  });

  it('offers Tune down −30 Hz when the signal is lower and there is no sync', () => {
    radio.current = dvState({ sync: true, snr_db: 6, tune_hint: -1 });
    const target = mountPanel();
    // Sync wins over the hint: no tune row while decoding.
    expect(target.querySelector('.freedv-tune-row')).toBeNull();
    radio.current = dvState({ tune_hint: -1 });
    flushSync();
    expect(target.querySelector('.freedv-tune-hint')?.textContent)
      .toBe(t('core.freedv.tune.lower'));
    const button = Array.from(target.querySelectorAll('button'))
      .find((button) => button.textContent === t('core.freedv.tune.down'));
    button?.click();
    flushSync();
    expect(dispatchRadioIntent).toHaveBeenCalledExactlyOnceWith({
      name: 'set_freq', params: { freq: 14_073_970, receiver: 0 },
    });
  });

  it('warns in amber instead of signal details while the receiver is off USB', () => {
    // A tune hint is set on purpose: it would show a tune row, but the
    // off-USB line takes the place of both the signal details and the
    // tune hint.
    radio.current = {
      ...dvState({ tune_hint: 1 }),
      main: { freqHz: 14_074_000, mode: 'CW' },
    } as unknown as ServerState;
    const target = mountPanel();
    expect(target.querySelector('.freedv-notusb')?.textContent)
      .toBe(t('core.freedv.notUsb'));
    expect(target.querySelector('.freedv-signal-row')).toBeNull();
    expect(target.querySelector('.freedv-tune-row')).toBeNull();
  });

  it('hides the warning while a USB change is still pending', () => {
    radio.current = {
      ...dvState({ tune_hint: 1 }),
      main: { freqHz: 14_074_000, mode: 'CW' },
    } as unknown as ServerState;
    // The set_mode the page itself sent has not confirmed yet: the
    // receiver still reads CW, but the warning must not flash.
    beginCommand({
      id: 'usb-pending-1', name: 'set_mode',
      params: { mode: 'USB', receiver: 0 }, originalEpoch: 31,
    });
    const target = mountPanel();
    expect(target.querySelector('.freedv-notusb')).toBeNull();
    expect(target.querySelector('.freedv-signal-row')).not.toBeNull();
    expect(target.querySelector('.freedv-tune-row')).not.toBeNull();
  });

  it('"Hear radio" asks for the radio sound here without touching the station', () => {
    const target = mountPanel();
    const button = Array.from(target.querySelectorAll('button'))
      .find((button) => button.textContent === t('core.freedv.hearRadio'));
    expect(button?.getAttribute('title')).toBe(t('core.freedv.hearRadioTitle'));
    // Choosing FreeDV wanted speech: the toggle starts off.
    expect(audioManager.getRxDigitalVoice()).toBe(true);
    button?.click();
    flushSync();
    expect(audioManager.getRxDigitalVoice()).toBe(false);
    // Toggling back re-requests speech.
    button?.click();
    flushSync();
    expect(audioManager.getRxDigitalVoice()).toBe(true);
    // The station switch is never sent from here.
    expect(dispatchRadioIntent).not.toHaveBeenCalled();
  });
});
