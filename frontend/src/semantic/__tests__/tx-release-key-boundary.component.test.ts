/**
 * MOR-6189 — a release that is only owed or unconfirmed never blocks the key.
 *
 * SAFETY-CRITICAL, in the fail-SAFE direction: the server admits the next key
 * in every one of these states, so a missing release confirmation must never
 * disable PTT, the latch key or TUNE (the product owner's rule). The four
 * documents below are the real wire shapes, run through the real parser
 * (`validateManagedTransmitDocument`) and the real projection
 * (`projectManagedTx`) — never hand-made snapshot objects:
 *
 *   (a) release owed, radio answering and reading receive;
 *   (b) release owed, silent radio (`observedPtt: 'unknown'`) — with and
 *       without a `lastError` from a failed attempt;
 *   (c) after the give-up (`notice: 'release_unconfirmed'`,
 *       `releaseRequired: false`);
 *   (d) the radio reports transmit with no key of ours — the ONLY state here
 *       where the key must stay unavailable (reason `radio-transmitting`).
 *
 * The antenna switch gate is a different, stricter gate: it still requires a
 * provably idle radio, so it must stay CLOSED in (a)-(c) even though the key
 * opens — pinned below against any loosening.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import RxTxSurface from '../RxTxSurface.svelte';
import TxAuxScalarHostFixture from './fixtures/TxAuxScalarHostFixture.svelte';
import { antennaSwitchBlocks } from '../AntennaInstrumentHost.svelte';
import { faultMessage, keyBlockedReasons } from '../rx-tx-surface';
import { validateManagedTransmitDocument, type ManagedTransmitDocument } from '$lib/types/managed-transmit';
import { projectManagedTx } from '$lib/runtime/tx-controller/managed-state';
import { topologyFixtures, withAntenna, withTxAux } from '../fixtures/topologies';
import { getLocale, setLocale, t } from '$lib/i18n';

const SAMPLED = '2026-12-22T00:00:00Z';

/** The managed-transmit document for each boundary state, as raw wire data. */
function documentFor(state: 'a' | 'b-silent' | 'b-fault' | 'c' | 'd'): ManagedTransmitDocument {
  const managed: Record<string, unknown> = {
    status: 'available',
    intent: { kind: 'rx' },
    releaseRequired: state === 'a' || state === 'b-silent' || state === 'b-fault',
    lastError: state === 'b-fault' ? 'not-eligible' : null,
    notice: state === 'c' ? 'release_unconfirmed' : null,
    txReadback: 'supported',
    lastActuation: null,
    abortErrors: [],
    tot: { configuredSeconds: null, active: false, remainingMs: null, expiresAt: null },
  };
  return validateManagedTransmitDocument({
    schemaVersion: 1,
    sampledAt: SAMPLED,
    managedTransmit: managed,
    txObservation: {
      observedPtt: state === 'a' ? 'off' : state === 'd' ? 'on' : 'unknown',
    },
  });
}

const view = topologyFixtures['1/single'];

let target: HTMLDivElement;
beforeEach(() => { target = document.createElement('div'); document.body.appendChild(target); });
afterEach(() => { target.remove(); });

function renderKey(tx: ReturnType<typeof projectManagedTx>, momentary: boolean) {
  const handlers = {
    onPttDown: vi.fn(), onPttUp: vi.fn(),
    onRequestKey: vi.fn(), onRequestUnkey: vi.fn(),
  };
  const component = mount(RxTxSurface, { target, props: { view, tx, momentary, ...handlers } });
  flushSync();
  return {
    dispose: () => unmount(component),
    handlers,
    key: () => target.querySelector('[data-testid="rx-tx-key"]') as HTMLButtonElement,
    unkey: () => target.querySelector('[data-testid="rx-tx-unkey"]') as HTMLButtonElement,
  };
}

function renderTune(tx: ReturnType<typeof projectManagedTx>) {
  const onAtuTune = vi.fn();
  const component = mount(TxAuxScalarHostFixture, {
    target,
    props: { view: withTxAux(view), tx, presentation: 'grouped', onAtuTune },
  });
  flushSync();
  return {
    dispose: () => unmount(component),
    onAtuTune,
    tune: () => target.querySelector('[data-testid="tx-aux-atu-tune"]') as HTMLButtonElement,
  };
}

describe('MOR-6189 — an owed or unconfirmed release never disables the key', () => {
  it.each(['a', 'b-silent', 'b-fault', 'c'] as const)(
    '%s: momentary and latched PTT stay usable and emit the key intent', (state) => {
      const tx = projectManagedTx(documentFor(state), false);
      expect(tx.fresh).toBe(true);
      for (const momentary of [true, false]) {
        const s = renderKey(tx, momentary);
        try {
          expect(s.key().disabled).toBe(false);
          if (momentary) {
            s.key().dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, button: 0, pointerId: 1 }));
            flushSync();
            expect(s.handlers.onPttDown).toHaveBeenCalled();
            s.key().dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, button: 0, pointerId: 1 }));
            flushSync();
          } else {
            s.key().click();
            flushSync();
            expect(s.handlers.onRequestKey).toHaveBeenCalledTimes(1);
          }
          // The unkey path stays ungated, exactly as today.
          expect(s.unkey().disabled).toBe(false);
        } finally { s.dispose(); }
      }
    },
  );

  it.each(['a', 'b-silent', 'b-fault', 'c'] as const)(
    '%s: TUNE (ATU tune) stays usable', (state) => {
      const tx = projectManagedTx(documentFor(state), false);
      const r = renderTune(tx);
      try {
        expect(r.tune().disabled).toBe(false);
        r.tune().click();
        flushSync();
        expect(r.onAtuTune).toHaveBeenCalledTimes(1);
      } finally { r.dispose(); }
    },
  );

  it.each(['a', 'b-silent', 'b-fault', 'c'] as const)(
    '%s: the antenna switch gate stays CLOSED — it still requires a provably idle radio', (state) => {
      const tx = projectManagedTx(documentFor(state), false);
      expect(antennaSwitchBlocks(withAntenna(view), tx).length).toBeGreaterThan(0);
    },
  );

  it('d: a radio that reports transmit with no key of ours keeps the key unavailable', () => {
    const tx = projectManagedTx(documentFor('d'), false);
    expect(tx).toMatchObject({ phase: 'idle', intent: null, radioTx: 'on' });
    expect(keyBlockedReasons(view, tx)).toContain('radio-transmitting');
    for (const momentary of [true, false]) {
      const s = renderKey(tx, momentary);
      try {
        expect(s.key().disabled).toBe(true);
        if (momentary) {
          s.key().dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, button: 0, pointerId: 1 }));
        } else {
          s.key().click();
        }
        flushSync();
        expect(s.handlers.onPttDown).not.toHaveBeenCalled();
        expect(s.handlers.onRequestKey).not.toHaveBeenCalled();
        expect(s.unkey().disabled).toBe(false);
      } finally { s.dispose(); }
    }
    const r = renderTune(tx);
    try {
      expect(r.tune().disabled).toBe(true);
      r.tune().click();
      flushSync();
      expect(r.onAtuTune).not.toHaveBeenCalled();
    } finally { r.dispose(); }
  });

  it.each([
    ['en-US', 'The radio did not confirm the end of the transmission.'],
    ['ru-RU', 'Радио не подтвердило конец передачи.'],
  ] as const)('the give-up notice reads as its own sentence in %s, never the raw code', (locale, sentence) => {
    const previous = getLocale();
    try {
      setLocale(locale);
      const tx = projectManagedTx(documentFor('c'), false);
      expect(tx.notice).toBe('release_unconfirmed');
      expect(tx.fault).toBeNull();
      expect(faultMessage(tx)).toBe(sentence);
      expect(faultMessage(tx)).not.toContain('release_unconfirmed');
      expect(faultMessage(tx)).toBe(t('core.toast.txReleaseUnconfirmed'));
    } finally {
      setLocale(previous);
    }
  });
});
