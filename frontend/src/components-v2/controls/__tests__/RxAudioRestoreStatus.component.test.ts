import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, tick, unmount } from 'svelte';
import type { WsIncoming } from '$lib/types/protocol';
import type { ControlSessionTransition } from '$lib/transport/ws-client';
import type { AudioReceiveFailurePublic } from '$lib/types/state';
import type { LocaleCode } from '$lib/i18n/types';

const transport = vi.hoisted(() => ({
  messages: new Set<(message: WsIncoming) => void>(),
  transitions: new Set<(transition: ControlSessionTransition) => void>(),
  sendCommand: vi.fn<(typeof import('$lib/transport/ws-client'))['sendCommand']>(() => true),
}));
vi.mock('$lib/transport/ws-client', () => ({
  sendCommand: transport.sendCommand,
  onMessage: (handler: (message: WsIncoming) => void) => {
    transport.messages.add(handler);
    return () => transport.messages.delete(handler);
  },
  onControlSessionTransition: (handler: (transition: ControlSessionTransition) => void) => {
    transport.transitions.add(handler);
    return () => transport.transitions.delete(handler);
  },
}));

import RxAudioRestoreStatus from '../RxAudioRestoreStatus.svelte';
import { setLocale } from '$lib/i18n';
import { retryAudio } from '$lib/runtime/commands/audio-retry';
import { setAudioSessionState } from '$lib/stores/rx-silence.svelte';

const failure: AudioReceiveFailurePublic = {
  stage: 'rx_recovery', code: 'core_rx_restore_failed', reason: 'retries_exhausted',
};
const locales: [LocaleCode, string, string, string, string, string][] = [
  ['en-US', 'Retry', 'Retry is not supported.', 'Retry is not available right now.',
    'Retry is not available while transmitting.', 'Retry did not work.'],
  ['ru-RU', 'Повторить', 'Повтор не поддерживается.', 'Повтор сейчас недоступен.',
    'Во время передачи повтор недоступен.', 'Повторить не удалось.'],
  ['ja-JP', '再試行', '音声の再試行はサポートされていません。', '現在の状態では音声を再試行できません。',
    '送信中は音声を再試行できません。', '音声の再試行が拒否されました。'],
];
let component: ReturnType<typeof mount> | null = null;

function render(currentFailure: AudioReceiveFailurePublic | null = failure): HTMLElement {
  const target = document.createElement('div');
  document.body.appendChild(target);
  component = mount(RxAudioRestoreStatus, { target, props: { failure: currentFailure } });
  flushSync();
  return target;
}
function retryButton(target: HTMLElement): HTMLButtonElement {
  const button = target.querySelector<HTMLButtonElement>('button');
  expect(button).not.toBeNull();
  return button!;
}
function reply(result: Record<string, unknown>, id = transport.sendCommand.mock.calls[0][2]!) {
  for (const handler of transport.messages) handler({ type: 'response', id, ok: true, result });
}

beforeEach(() => {
  transport.sendCommand.mockReset().mockReturnValue(true);
  setLocale('en-US');
  setAudioSessionState(null);
});
afterEach(async () => {
  if (component) await unmount(component);
  component = null;
  expect(transport.messages.size).toBe(0);
  expect(transport.transitions.size).toBe(0);
  vi.useRealTimers();
  document.body.innerHTML = '';
  setLocale('en-US');
  setAudioSessionState(null);
});

describe('RX restoration retry', () => {
  it.each([null, { ...failure, code: 'another_failure' } as AudioReceiveFailurePublic])(
    'offers no retry outside the restoration failure state: %j', (currentFailure) => {
      expect(render(currentFailure).querySelector('button')).toBeNull();
      expect(transport.sendCommand).not.toHaveBeenCalled();
    },
  );

  it('sends once, disables while pending, ignores unrelated replies and retains the failure after acceptance', async () => {
    const target = render();
    const button = retryButton(target);
    button.click();
    button.click();
    flushSync();
    expect(transport.sendCommand).toHaveBeenCalledExactlyOnceWith('audio_retry', {}, expect.any(String));
    expect(button.disabled).toBe(true);
    reply({ accepted: false, reason: 'unsupported' }, 'unrelated');
    await tick();
    expect(button.disabled).toBe(true);
    reply({ accepted: true });
    await tick();
    expect(button.disabled).toBe(false);
    expect(target.textContent).toContain('RX audio could not be restored');
    expect(target.textContent).not.toContain('not supported');
  });

  // MOR-6056 web part: `disabled` threw a keyboard user off the key on
  // every press — a disabled button leaves the tab order and Chromium
  // blurs it. While the answer is out the key is aria-disabled instead:
  // it keeps its tab stop and the focus, looks disabled, and a second
  // press sends nothing (the `pending` guard in retry()).
  it('keeps the focus and sends nothing for a second press while the answer is out', async () => {
    const target = render();
    const button = retryButton(target);
    button.focus();
    expect(document.activeElement).toBe(button);
    button.click();
    flushSync();
    expect(transport.sendCommand).toHaveBeenCalledTimes(1);
    expect(button.getAttribute('aria-disabled')).toBe('true');
    expect(button.disabled).toBe(false);
    expect(document.activeElement).toBe(button);
    // A second press while pending sends nothing and changes nothing.
    button.click();
    flushSync();
    expect(transport.sendCommand).toHaveBeenCalledTimes(1);
    expect(button.getAttribute('aria-disabled')).toBe('true');
    expect(document.activeElement).toBe(button);
    reply({ accepted: true });
    await tick();
    expect(button.getAttribute('aria-disabled')).not.toBe('true');
    expect(button.disabled).toBe(false);
    expect(document.activeElement).toBe(button);
  });

  describe.each(locales)('%s', (locale, label, unsupported, notApplicable, transmitting, refused) => {
    it.each([
      ['unsupported', unsupported], ['not_applicable', notApplicable],
      ['transmitting', transmitting], ['future_reason', refused], [undefined, refused],
    ])('shows the %s refusal plainly and permits another attempt', async (reason, message) => {
      setLocale(locale);
      const target = render();
      const button = retryButton(target);
      expect(button.textContent?.trim()).toBe(label);
      button.click();
      reply({ accepted: false, reason });
      await tick();
      expect(target.textContent).toContain(message);
      expect(target.querySelector('[data-testid="rx-audio-restore-message"]')).not.toBeNull();
      expect(target.textContent).not.toContain('future_reason');
      expect(button.disabled).toBe(false);
      button.click();
      flushSync();
      expect(transport.sendCommand).toHaveBeenCalledTimes(2);
      expect(target.textContent).not.toContain(message);
      reply({ accepted: true }, transport.sendCommand.mock.calls[1][2]!);
      await tick();
    });
  });

  it('clears a refusal by itself 5 s after it appeared, bringing the message with Retry back', async () => {
    vi.useFakeTimers();
    const target = render();
    const button = retryButton(target);
    button.click();
    reply({ accepted: false, reason: 'not_applicable' });
    await tick();
    expect(target.textContent).toContain('Retry is not available right now.');
    await vi.advanceTimersByTimeAsync(4_999);
    expect(target.textContent).toContain('Retry is not available right now.');
    await vi.advanceTimersByTimeAsync(1);
    expect(target.textContent).not.toContain('Retry is not available right now.');
    expect(target.textContent).toContain('RX audio could not be restored');
    expect(button.disabled).toBe(false);
  });

  it('re-arms the 5 s clock on a new press and never fires the timer after unmount', async () => {
    vi.useFakeTimers();
    const target = render();
    const button = retryButton(target);
    button.click();
    reply({ accepted: false, reason: 'not_applicable' });
    await tick();
    await vi.advanceTimersByTimeAsync(4_000);
    // A new press starts the clock anew: the second refusal still stands
    // 4.999 s after IT appeared.
    button.click();
    reply({ accepted: false, reason: 'unsupported' }, transport.sendCommand.mock.calls[1][2]!);
    await tick();
    await vi.advanceTimersByTimeAsync(4_999);
    expect(target.textContent).toContain('Retry is not supported.');
    await vi.advanceTimersByTimeAsync(1);
    expect(target.textContent).not.toContain('Retry is not supported.');
    // A refusal whose timer is still pending must not fire after unmount.
    button.click();
    reply({ accepted: false, reason: 'not_applicable' }, transport.sendCommand.mock.calls[2][2]!);
    await tick();
    // The refusal's own 5 s clock is the only timer left (the command's
    // 10 s timeout went with its reply), so the clear below is proven on
    // a timer that really exists.
    expect(vi.getTimerCount()).toBe(1);
    await unmount(component!);
    component = null;
    // The timer is really cleared by the unmount, not merely silent.
    expect(vi.getTimerCount()).toBe(0);
    // No clock fire after unmount: running every timer to completion must
    // simply do nothing (a leaked timer would throw on the dead component).
    await vi.runAllTimersAsync();
    await tick();
    expect(vi.getTimerCount()).toBe(0);
  });

  it.each(['not-sent', 'error', 'invalid-result', 'disconnected', 'timeout'])('re-enables after %s and shows a failure', async (outcome) => {
    vi.useFakeTimers();
    if (outcome === 'not-sent') transport.sendCommand.mockReturnValue(false);
    const target = render();
    const button = retryButton(target);
    button.click();
    const id = transport.sendCommand.mock.calls[0][2]!;
    if (outcome === 'error') {
      for (const handler of transport.messages) handler({ type: 'response', id, ok: false, error: 'no_radio' });
    } else if (outcome === 'invalid-result') reply({});
    else if (outcome === 'disconnected') {
      for (const handler of transport.transitions) handler({ state: 'disconnected', epoch: 2 });
    // The command's own 10 s timeout (audio-retry.ts) — never
    // runAllTimersAsync, which would also fire the MOR-6056 5 s
    // refusal-dismiss clock and clear the refusal being asserted.
    } else if (outcome === 'timeout') await vi.advanceTimersByTimeAsync(10_000);
    await tick();
    expect(button.disabled).toBe(false);
    expect(target.textContent).toContain('Retry did not work. Please try again.');
  });

  it('removes pending listeners when unmounted', async () => {
    const target = render();
    retryButton(target).click();
    expect(transport.messages.size).toBe(1);
    await unmount(component!);
    component = null;
    await tick();
    expect(transport.messages.size).toBe(0);
  });

  it('renders the retry action in the generated pseudo-locale', () => {
    setLocale('qps-ploc');
    const button = retryButton(render());
    expect(button.textContent).not.toContain('[missing:');
    expect(button.textContent?.trim()).not.toBe('Retry');
  });
});

describe('RX restore in progress (MOR-6056)', () => {
  const restoringTexts: [LocaleCode, string][] = [
    ['en-US', 'Restoring RX audio…'],
    ['ru-RU', 'Восстанавливаю звук приёма (RX)…'],
    ['ja-JP', 'RX 音声を復旧しています…'],
  ];

  it.each(restoringTexts)('shows the line in %s with no button and no failure styling', (locale, text) => {
    setLocale(locale);
    setAudioSessionState('recovering');
    const target = render(null);
    expect(target.querySelector('[data-testid="rx-audio-restoring-message"]')?.textContent).toBe(text);
    expect(target.querySelector('button')).toBeNull();
    expect(target.querySelector('[data-testid="rx-audio-restore-failed"]')).toBeNull();
  });

  it('disappears once the session reports a live state', () => {
    setAudioSessionState('recovering');
    const target = render(null);
    expect(target.querySelector('[data-testid="rx-audio-restoring"]')).not.toBeNull();
    setAudioSessionState('rx_only');
    flushSync();
    expect(target.querySelector('[data-testid="rx-audio-restoring"]')).toBeNull();
    expect(target.textContent).toBe('');
  });

  it('lets the failure text and Retry win over the restoring line', () => {
    setAudioSessionState('recovering');
    const target = render();
    expect(target.querySelector('[data-testid="rx-audio-restore-failed"]')).not.toBeNull();
    expect(target.querySelector('[data-testid="rx-audio-restoring"]')).toBeNull();
    expect(retryButton(target).textContent?.trim()).toBe('Retry');
  });

  it.each(['bogus', null] as (string | null)[])('shows nothing for the state %j', (state) => {
    setAudioSessionState(state);
    const target = render(null);
    expect(target.querySelector('[data-testid="rx-audio-restoring"]')).toBeNull();
    expect(target.textContent).toBe('');
  });
});

describe('audio retry command refusals', () => {
  it.each(['unsupported', 'not_applicable', 'transmitting', 'future_reason', undefined])(
    'preserves a structured refusal with reason %s', async (reason) => {
      const result = retryAudio(new AbortController().signal);
      reply({ accepted: false, ...(reason === undefined ? {} : { reason }) });
      await expect(result).resolves.toEqual({ accepted: false, ...(reason === undefined ? {} : { reason }) });
      expect(transport.messages.size).toBe(0);
      expect(transport.transitions.size).toBe(0);
    },
  );

  it.each([null, 1, {}, true])('rejects a malformed reason %j', async (reason) => {
    const result = retryAudio(new AbortController().signal);
    reply({ accepted: false, reason });
    await expect(result).rejects.toThrow('Audio retry failed');
  });
});
