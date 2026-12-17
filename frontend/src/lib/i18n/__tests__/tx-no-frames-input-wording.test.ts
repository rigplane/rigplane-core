import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import { messageFromReasonCode, setLocale } from '../index';
import { _resetLocale } from '../store.svelte';
import enUS from '../locales/en-US.json';
import jaJP from '../locales/ja-JP.json';
import ruRU from '../locales/ru-RU.json';

// MOR-5829: the toast for a transmission that ended with no audio frame,
// when the browser reported the input it opened. Pinned as the literal
// shipped texts (no t(key) indirection) so a dropped locale key or a
// wording drift fails here, not in the field. `core.toast.txAudioNoFrames`
// stays the message for a browser that reported nothing.

const KEY = 'core.toast.txAudioNoFramesInput';
const PLAIN = 'core.toast.txAudioNoFrames';
const DEVICE = 'CABLE Output (VB-Audio Virtual Cable)';
const PARAMS = { label: DEVICE, rate: 48000, channels: 2 };

const catalogs: Record<string, Record<string, string>> = {
  'en-US': enUS as unknown as Record<string, string>,
  'ru-RU': ruRU as unknown as Record<string, string>,
  'ja-JP': jaJP as unknown as Record<string, string>,
};

beforeEach(() => {
  localStorage.clear();
  _resetLocale();
  setLocale('en-US');
});

afterEach(() => {
  localStorage.clear();
  _resetLocale();
});

describe('TX no-frames toast wording with the input named (MOR-5829)', () => {
  it('ships the literal en-US text', () => {
    expect(catalogs['en-US'][KEY]).toBe(
      'TX audio stopped — no audio frames were received from the browser. Input: {label} ({rate} Hz, {channels} ch). Choose the audio source JTDX/WSJT-X sends to as the default recording device in Windows, or close the other program using it.',
    );
  });

  it('ships the literal ru-RU text', () => {
    expect(catalogs['ru-RU'][KEY]).toBe(
      'TX-аудио прервано — от браузера не поступило ни одного кадра аудио. Вход: {label} ({rate} Гц, каналов: {channels}). Укажите в Windows устройством записи по умолчанию то устройство, куда выводит звук JTDX/WSJT-X, или закройте другую программу, которая его заняла.',
    );
  });

  it('ships the literal ja-JP text', () => {
    expect(catalogs['ja-JP'][KEY]).toBe(
      'TX オーディオが停止しました — ブラウザからオーディオフレームが 1 つも受信されませんでした。入力デバイス: {label}（{rate} Hz、{channels} ch）。Windows の既定の録音デバイスを、JTDX/WSJT-X が音声を出力しているデバイスに変更するか、そのデバイスを使用している他のプログラムを閉じてください。',
    );
  });

  it.each([
    ['en-US', `Input: ${DEVICE} (48000 Hz, 2 ch). Choose the audio source JTDX/WSJT-X`],
    ['ru-RU', `Вход: ${DEVICE} (48000 Гц, каналов: 2). Укажите в Windows`],
    ['ja-JP', `入力デバイス: ${DEVICE}（48000 Hz、2 ch）。Windows の既定の録音デバイス`],
  ] as const)('names the device with its rate and channels in %s', (locale, named) => {
    setLocale(locale);
    expect(messageFromReasonCode('txAudioNoFramesInput', PARAMS)).toContain(named);
  });

  it.each([
    [
      'en-US',
      'TX audio stopped — no audio frames were received from the browser',
    ],
    [
      'ru-RU',
      'TX-аудио прервано — от браузера не поступило ни одного кадра аудио',
    ],
    [
      'ja-JP',
      'TX オーディオが停止しました — ブラウザからオーディオフレームが 1 つも受信されませんでした',
    ],
  ] as const)('keeps the plain no-frames message in %s for a browser that reported nothing', (locale, plain) => {
    expect(catalogs[locale][PLAIN]).toBe(plain);
    setLocale(locale);
    expect(messageFromReasonCode('txAudioNoFrames')).toBe(plain);
  });
});
