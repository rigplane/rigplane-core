/**
 * MOR-1064 — the semantic RX/TX status and action surface.
 *
 * SAFETY-CRITICAL. Every test below names the mutation it kills, because a
 * surface that merely "looks right" is worthless here: the failure modes are
 * (a) showing RX while key confirmation is uncertain, (b) offering a key action
 * the authority would refuse, and (c) gating the *unkey* path.
 *
 * TX authority lives on the server. This surface is NOT a second authority —
 * it renders the server projection and
 * emits intents. It never derives TX truth from the radio view model, and it
 * never keys anything itself. See `AppGlobalHost.svelte` (MOR-1059) for the
 * authoritative global lamp, which this surface must not duplicate.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import RxTxSurface from '../RxTxSurface.svelte';
import { ManagedTxController } from '$lib/runtime/tx-controller/managed-controller';
import { projectManagedTx } from '$lib/runtime/tx-controller/managed-state';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';
import rxTxSurfaceSource from '../RxTxSurface.svelte?raw';
import { topologyFixtures, withAudioOnlyScope, type TopologyFixtureId } from '../fixtures/topologies';
import type { DisabledReason, RadioViewModel } from '../radio-view-model';
import {
  COMPUTER_SOUND_NEEDS_DATA_ON_NOTICE, FAULT_REASON_CODES, UNKNOWN_TX_STATE_FAULT, blockedLabel, faultMessage, faultReasonLabel, keyBlockedReasons,
  targetUnknownMessage, txClaim, unconfirmedTxLabel, viewBlockedLabel,
  type KeyBlockedReason, type TxAuthoritySnapshot,
} from '../rx-tx-surface';
import { t, getLocale, setLocale } from '$lib/i18n';

const IDS: readonly TopologyFixtureId[] = ['1/single', '1/ab', '2/ab_shared', '2/main_sub'];
/** The only fixture whose permit is 'allowed' AND whose txTarget is known. */
const PERMITTED: TopologyFixtureId[] = ['1/single', '2/main_sub'];

const IDLE_RX: TxAuthoritySnapshot = {
  phase: 'idle', intent: null, radioTx: 'off', txRisk: 'none', fault: null,
};
const snap = (over: Partial<TxAuthoritySnapshot> = {}): TxAuthoritySnapshot => ({ ...IDLE_RX, ...over });

let target: HTMLDivElement;
beforeEach(() => { target = document.createElement('div'); document.body.appendChild(target); });
afterEach(() => { target.remove(); });

type Handlers = { onRequestKey: () => void; onRequestUnkey: () => void; momentary?: boolean };
const inertHandlers = (): Handlers => ({ onRequestKey: vi.fn(), onRequestUnkey: vi.fn() });
function render(
  view: RadioViewModel, tx: TxAuthoritySnapshot, handlers: Handlers = inertHandlers(),
  standard = false, hasTx: boolean | null = null,
) {
  const component = mount(RxTxSurface, { target, props: { view, tx, standard, hasTx, ...handlers } });
  flushSync();
  const q = (sel: string) => target.querySelector(sel);
  return {
    dispose: () => unmount(component),
    state: () => q('[data-testid="rx-tx-state"]') as HTMLElement,
    key: () => q('[data-testid="rx-tx-key"]') as HTMLButtonElement,
    unkey: () => q('[data-testid="rx-tx-unkey"]') as HTMLButtonElement,
    reasons: () => [...target.querySelectorAll('[data-testid="rx-tx-blocked"] [data-reason]')]
      .map((el) => el.getAttribute('data-reason')),
    root: () => q('[data-testid="rx-tx-surface"]') as HTMLElement,
  };
}
function withSurface(
  view: RadioViewModel, tx: TxAuthoritySnapshot,
  fn: (s: ReturnType<typeof render>) => void, handlers: Handlers = inertHandlers(),
  standard = false, hasTx: boolean | null = null,
): void {
  const s = render(view, tx, handlers, standard, hasTx);
  try { fn(s); } finally { s.dispose(); }
}

// ── 1. TX state display mirrors the AUTHORITY snapshot, and only it ─────────

describe('RX/TX status mirrors the server TX projection', () => {
  it('keeps the Standard TX status semantic-only and puts keyed state on PTT', () => {
    const keyed = snap({
      phase: 'active', intent: 'latched', radioTx: 'on', txRisk: 'confirmed-on',
    });
    const s = render(topologyFixtures['2/main_sub'], keyed, inertHandlers(), true);
    try {
      expect(s.state().classList).toContain('sr-only');
      expect(s.state().dataset).toMatchObject({
        rf: 'transmitting', session: 'keyed', intent: 'latched',
      });
      expect(s.key().getAttribute('data-active')).toBe('true');
      expect(s.key().getAttribute('aria-pressed')).toBe('true');
      expect(s.key().textContent?.trim()).toBe('PTT');
    } finally { s.dispose(); }
  });

  it.each(IDS)('%s: an observed OFF radio removes the idle READY row and its space', (id) => {
    withSurface(topologyFixtures[id], IDLE_RX, (s) => {
      expect(s.state().dataset.rf).toBe('receiving');
      expect(s.state().querySelector('[data-testid="rx-tx-rf-label"]')?.textContent).toBe('');
      expect(s.state().hidden).toBe(true);
      expect(getComputedStyle(s.state()).display).toBe('none');
    });
  });

  it.each(IDS)('%s: txRisk "uncertain" NEVER renders as RX-idle (fail closed)', (id) => {
    // Kill-mutation: `if (txRisk === 'uncertain') return 'uncertain'` -> deleted,
    // so an unconfirmed key-down falls through to 'receiving'. radioTx is still
    // 'off' here (no readback yet) — exactly the state that tempts a naive
    // implementation into showing RX while the key may be down.
    withSurface(topologyFixtures[id], snap({ txRisk: 'uncertain', phase: 'key-confirm-pending' }), (s) => {
      expect(s.state().dataset.rf).toBe('uncertain');
      expect(s.state().dataset.rf).not.toBe('receiving');
      expect(s.state().textContent).not.toContain('RX');
    });
  });

  it.each(IDS)('%s: confirmed-on and radioTx=on both read TX', (id) => {
    for (const over of [{ txRisk: 'confirmed-on' as const }, { radioTx: 'on' as const }]) {
      withSurface(topologyFixtures[id], snap(over), (s) => {
        expect(s.state().dataset.rf).toBe('transmitting');
        expect(s.state().textContent).toContain('TX');
      });
    }
  });

  it.each(IDS)('%s: an unknown radioTx (control loss / not yet observed) is never RX', (id) => {
    // Kill-mutation: `return 'receiving'` as the unconditional fallback.
    // Connection loss rebases the authority epoch and resets radioTx to
    // 'unknown'; claiming RX there is a lie about the RF state.
    withSurface(topologyFixtures[id], snap({ radioTx: 'unknown' }), (s) => {
      expect(s.state().dataset.rf).toBe('unknown');
      expect(s.state().textContent).not.toContain('RX');
      expect(s.state().hidden).toBe(true);
    });
  });

  it('is a pure function of the authority: same snapshot + different view models render the same RF state', () => {
    // Kill-mutation: rewire the display to `view.txTarget`/`view.txPermit`.
    // These four view models disagree on target/permit/topology; the RF state
    // must not move, because none of that is RF truth.
    const rendered = IDS.map((id) => {
      let rf = '';
      withSurface(topologyFixtures[id], snap({ radioTx: 'on' }), (s) => { rf = s.state().dataset.rf ?? ''; });
      return rf;
    });
    expect(new Set(rendered)).toEqual(new Set(['transmitting']));
  });

  it('is a pure function of the authority: same view model + different snapshots render different RF states', () => {
    // The non-vacuity half of the test above: proves the display is wired to
    // *something* that moves, not hard-coded.
    const view = topologyFixtures['1/single'];
    const seen = ([IDLE_RX, snap({ radioTx: 'on' }), snap({ txRisk: 'uncertain' }), snap({ radioTx: 'unknown' })]).map((tx) => {
      let rf = '';
      withSurface(view, tx, (s) => { rf = s.state().dataset.rf ?? ''; });
      return rf;
    });
    expect(seen).toEqual(['receiving', 'transmitting', 'uncertain', 'unknown']);
  });

  it.each([
    ['audio-start-pending', 'pending'], ['key-confirm-pending', 'pending'],
    ['active', 'keyed'], ['releasing', 'releasing'], ['failed', 'failed'], ['idle', 'idle'],
  ] as const)('session phase %s renders as %s', (phase, session) => {
    withSurface(topologyFixtures['1/single'], snap({ phase }), (s) => {
      expect(s.state().dataset.session).toBe(session);
    });
  });

  it('an unrecognised phase falls back to "pending", never to "idle"', () => {
    // Kill-mutation: `?? 'idle'` as the lookup fallback. A phase this surface
    // has not been taught about must read as "something is happening", not as
    // "nothing is happening".
    const bogus = { ...IDLE_RX, phase: 'brand-new-phase' as TxAuthoritySnapshot['phase'] };
    withSurface(topologyFixtures['1/single'], bogus, (s) => {
      expect(s.state().dataset.session).toBe('pending');
      expect(s.state().dataset.session).not.toBe('idle');
    });
  });

  it.each(['momentary', 'latched'] as const)('surfaces a %s (held/latched) intent', (intent) => {
    withSurface(topologyFixtures['1/single'], snap({ phase: 'active', intent, radioTx: 'on' }), (s) => {
      expect(s.state().dataset.intent).toBe(intent);
      expect(s.state().textContent?.toLowerCase()).toContain(intent);
    });
  });

});

// ── 4. No duplicate authority: this surface displays, it does not indicate ──

// ── MOR-5433 round 2: the chrome follows the radio's readback, not the command ─

describe('MOR-5433 round 2 — the indicator follows the readback, not the command', () => {
  it.each([
    // A readback that says on is the ONLY state that may render a bare TX.
    ['on-air', snap({ phase: 'key-confirm-pending', intent: 'momentary', radioTx: 'on' })],
    ['on-air', snap({ phase: 'active', intent: 'latched', radioTx: 'on', txRisk: 'confirmed-on' })],
    ['on-air', snap({ phase: 'failed', intent: 'momentary', radioTx: 'on' })],
    // Our key is outstanding but the readback has not said on yet: keying, never TX.
    ['keying', snap({ phase: 'key-confirm-pending', intent: 'momentary', radioTx: 'off' })],
    ['keying', snap({ phase: 'active', intent: 'momentary', radioTx: 'off' })],
    ['keying', snap({ phase: 'failed', intent: 'momentary', radioTx: 'unknown' })],
    // Absent readback support (older server, hand-built fixture) reads as supported.
    ['keying', snap({ phase: 'key-confirm-pending', intent: 'momentary', radioTx: 'off', txReadback: undefined })],
    // The radio declares no TX readback at all: the key renders as unconfirmed, never bare TX.
    ['unconfirmed', snap({ phase: 'key-confirm-pending', intent: 'momentary', radioTx: 'off', txReadback: 'unsupported' })],
    ['unconfirmed', snap({ phase: 'active', intent: 'latched', radioTx: 'unknown', txReadback: 'unsupported' })],
    // A readback that said TX and then expired while the key is still
    // held: no current observation, uncertain risk. At least the hollow
    // unconfirmed lamp stays — never dark `keying`, never bare TX. The
    // initial wait above (`radioTx: 'off'`) stays `keying` unchanged.
    ['unconfirmed', snap({ phase: 'key-confirm-pending', intent: 'momentary', radioTx: 'unknown', txRisk: 'uncertain' })],
    ['unconfirmed', snap({ phase: 'active', intent: 'latched', radioTx: 'unknown', txRisk: 'uncertain' })],
    ['unconfirmed', snap({ phase: 'failed', intent: 'momentary', radioTx: 'unknown', txRisk: 'uncertain' })],
    // A release still owed keeps the legacy fail-closed hollow TX.
    ['owed', snap({ phase: 'releasing', intent: 'momentary', radioTx: 'off' })],
    ['owed', snap({ phase: 'releasing', intent: null, radioTx: 'unknown' })],
    // Round 4: a FAILED release projects as 'failed' with no intent — the
    // debt must still read 'owed', never 'none', in every spelling of it,
    // until RX is verified. Kill-mutation: drop the releaseRequired /
    // uncertain-risk terms and the lamp goes dark on a possibly-live radio.
    ['owed', snap({ phase: 'failed', intent: null, radioTx: 'unknown', txRisk: 'uncertain', releaseRequired: true, fault: 'release failed' })],
    ['owed', snap({ phase: 'failed', intent: null, radioTx: 'off', releaseRequired: true, fault: 'release failed' })],
    ['owed', snap({ phase: 'idle', intent: null, radioTx: 'unknown', txRisk: 'uncertain' })],
    // An owed release whose readback still says TX: UNKEY is still owed,
    // but the lamp keeps the solid confirmed-TX look (never hollow, never
    // an idle PTT claim). A held key (intent not RX) stays 'on-air' above.
    ['owed-on-air', snap({ phase: 'failed', intent: null, radioTx: 'on', txRisk: 'confirmed-on', releaseRequired: true, fault: 'release failed' })],
    ['owed-on-air', snap({ phase: 'releasing', intent: null, radioTx: 'on', txRisk: 'confirmed-on', releaseRequired: true })],
    // No intent outstanding: the chrome follows rfState() as before.
    ['none', snap({ phase: 'idle', intent: null, radioTx: 'off' })],
    ['none', snap({ phase: 'idle', intent: null, radioTx: 'unknown' })],
    ['none', snap({ phase: 'failed', intent: null, radioTx: 'off', fault: 'radio_refused' })],
  ] as const)('txClaim is %s', (claim, tx) => {
    expect(txClaim(tx)).toBe(claim);
  });

  it('a held key without a readback-on never renders bare TX: the label blanks, the session says keying', () => {
    // Kill-mutation: render `TX` for any held key (`keyed ? 'TX'`). The
    // readback has not confirmed anything — the badge must stay blank while
    // the session line beside it already says keying.
    withSurface(topologyFixtures['1/single'], snap({
      phase: 'key-confirm-pending', intent: 'momentary', radioTx: 'off', txRisk: 'none',
    }), (s) => {
      expect(s.state().querySelector('[data-testid="rx-tx-rf-label"]')?.textContent).toBe('');
      expect(s.state().textContent).toContain('keying');
      expect(s.state().textContent).not.toContain('TX');
    });
  });

  it.each([
    ['en-US', 'TX (not confirmed by the radio)'],
    ['ru-RU', 'TX (радио не подтвердило)'],
    ['ja-JP', 'TX（無線機で未確認）'],
  ] as const)('a held key with no TX readback renders the unconfirmed mark in %s', (locale, mark) => {
    // Kill-mutation: render bare `TX` (or nothing) where the radio declares
    // no TX readback. The mark is the ticket's own wording, with the hollow
    // treatment and the unconfirmed accessible sentence — never a bare TX.
    const previous = getLocale();
    setLocale(locale);
    try {
      expect(unconfirmedTxLabel()).toBe(mark);
      withSurface(topologyFixtures['1/single'], snap({
        phase: 'key-confirm-pending', intent: 'momentary',
        radioTx: 'off', txRisk: 'none', txReadback: 'unsupported',
      }), (s) => {
        const label = s.state().querySelector('[data-testid="rx-tx-rf-label"]') as HTMLElement;
        expect(label.textContent).toBe(mark);
        expect(label.getAttribute('aria-label')).toBe(t('core.rxTx.rf.unconfirmed'));
        expect(label.textContent).not.toBe('TX');
      });
    } finally { setLocale(previous); }
  });

  it.each([
    ['en-US', 'TX state unknown, radio not answering.'],
    ['ru-RU', 'Состояние TX неизвестно, радио не отвечает.'],
    ['ja-JP', 'TXの状態が不明です。無線機が応答しません。'],
  ] as const)('the unknown-TX-state notice reads as its sentence in %s — never as TX and never as a refusal', (locale, message) => {
    // Kill-mutation: drop the `tx_state_unknown` branch so the notice falls
    // through to the generic fault/refusal wording, or let it read as TX.
    // It is notice-only: the fault line carries it, nothing refuses, nothing
    // claims the air.
    const previous = getLocale();
    setLocale(locale);
    try {
      const tx = snap({ phase: 'failed', intent: null, radioTx: 'unknown', fault: UNKNOWN_TX_STATE_FAULT });
      expect(faultMessage(tx)).toBe(message);
      expect(faultMessage(tx)).not.toBe(t('core.toast.txRadioRefused'));
      expect(keyBlockedReasons(topologyFixtures['1/single'], tx)).not.toContain('tx-fault');
      withSurface(topologyFixtures['1/single'], tx, (s) => {
        const fault = target.querySelector('[data-testid="rx-tx-fault"]') as HTMLElement;
        expect(fault.textContent).toBe(message);
        expect(fault.dataset.fault).toBe('tx_state_unknown');
        // The notice never lights the badge: the RF mark stays blank, never TX.
        expect(s.state().querySelector('[data-testid="rx-tx-rf-label"]')?.textContent).toBe('');
        expect(s.state().textContent).not.toContain('TX');
      });
    } finally { setLocale(previous); }
  });

  it.each([
    ['en-US', 'DATA is off — your voice from the computer will not go out. Turn DATA on.'],
    ['ru-RU', 'DATA выключен — голос с компьютера не выйдет в эфир. Включите DATA.'],
    ['ja-JP', 'DATA がオフのためコンピューターからの音声は送信されません。DATA をオンにしてください。'],
  ] as const)('the computer-sound DATA notice reads as its sentence in %s — never as a transmit failure', (locale, message) => {
    // Kill-mutation: drop the `computer_sound_needs_data_on` branch so the
    // notice falls through to the generic fault/refusal wording. It is
    // notice-only: the fault line carries it, nothing refuses, nothing
    // disables, nothing claims the air.
    const previous = getLocale();
    setLocale(locale);
    try {
      const tx = snap({ phase: 'failed', intent: null, radioTx: 'unknown', notice: COMPUTER_SOUND_NEEDS_DATA_ON_NOTICE });
      expect(faultMessage(tx)).toBe(message);
      expect(faultMessage(tx)).not.toBe(t('core.toast.txRadioRefused'));
      expect(keyBlockedReasons(topologyFixtures['1/single'], tx)).not.toContain('tx-fault');
      withSurface(topologyFixtures['1/single'], tx, (s) => {
        const fault = target.querySelector('[data-testid="rx-tx-fault"]') as HTMLElement;
        expect(fault.textContent).toBe(message);
        expect(fault.dataset.fault).toBe('computer_sound_needs_data_on');
        // The notice never lights the badge and never disables the key.
        expect(s.state().querySelector('[data-testid="rx-tx-rf-label"]')?.textContent).toBe('');
        expect(s.key().disabled).toBe(false);
      });
    } finally { setLocale(previous); }
  });

  // MOR-5777. `rejected` reaches the line only from a refused release; the
  // sentence promises a repeat, so it needs the release to be still owed.
  const refusedStop = {
    phase: 'failed', intent: null, radioTx: 'unknown', txRisk: 'uncertain',
    fault: 'rejected', lastOperation: 'force_receive', releaseRequired: true,
  } as const;

  it.each([
    ['en-US', 'The radio did not accept the command to stop transmitting. RigPlane keeps sending it.'],
    ['ru-RU', 'Радио не приняло команду закончить передачу. RigPlane повторяет её.'],
    ['ja-JP', '無線機が送信終了のコマンドを受け付けませんでした。RigPlaneが送り直しています。'],
  ] as const)('a refused stop that is being repeated reads as its sentence in %s', (locale, message) => {
    const previous = getLocale();
    setLocale(locale);
    try {
      withSurface(topologyFixtures['1/single'], snap(refusedStop), () => {
        const fault = target.querySelector('[data-testid="rx-tx-fault"]') as HTMLElement;
        expect(fault.textContent).toBe(message);
        expect(fault.dataset.fault).toBe('rejected');
      });
    } finally { setLocale(previous); }
  });

  it.each([
    ['a refused PTT start', { lastOperation: 'ptt_on' }],
    ['a refused TX LOCK start', { lastOperation: 'transmit_on' }],
    ['a release that is no longer repeated', { releaseRequired: false }],
    ['a server that does not say what was sent', { lastOperation: null }],
  ] as const)('%s never gets the sentence of a repeated stop', (_name, change) => {
    expect(faultMessage(snap({ ...refusedStop, ...change })))
      .toBe(t('core.rxTx.fault.code', { code: 'rejected' }));
  });

  it.each([
    ['en-US', 'The radio has not confirmed that it stopped transmitting. RigPlane keeps sending the command.'],
    ['ru-RU', 'Радио не подтвердило, что передача закончилась. RigPlane повторяет команду.'],
    ['ja-JP', '無線機が送信の終了をまだ確認していません。RigPlaneがコマンドを送り直しています。'],
  ] as const)('an unconfirmed stop that is being repeated reads as its sentence in %s', (locale, message) => {
    const previous = getLocale();
    setLocale(locale);
    try {
      withSurface(topologyFixtures['1/single'], snap({ ...refusedStop, fault: 'uncertain' }), () => {
        const fault = target.querySelector('[data-testid="rx-tx-fault"]') as HTMLElement;
        expect(fault.textContent).toBe(message);
        expect(fault.dataset.fault).toBe('uncertain');
      });
    } finally { setLocale(previous); }
  });

  it.each([
    ['no release owed', { releaseRequired: false }],
    ['an unconfirmed start', { lastOperation: 'ptt_on' }],
  ] as const)('uncertain with %s stays the raw code', (_name, change) => {
    expect(faultMessage(snap({ ...refusedStop, fault: 'uncertain', ...change })))
      .toBe(t('core.rxTx.fault.code', { code: 'uncertain' }));
  });

  it('the server document of a refused stop carries what the sentence needs', () => {
    const tx = new ManagedAppTxHarness();
    tx.emitServerSnapshot({
      observedPtt: 'on', releaseRequired: true, lastError: 'rejected',
      lastActuation: { operation: 'force_receive', result: 'rejected', attemptId: 'a1' },
    });
    expect(faultMessage(tx.controller.snapshot())).toBe(t('core.rxTx.fault.releaseRefused'));
  });

  it('the accepted-but-silent notice is likewise never a refusal and never key-blocking', () => {
    const tx = snap({ phase: 'failed', intent: null, radioTx: 'off', fault: 'radio_not_transmitting' });
    expect(faultMessage(tx)).toBe(t('core.toast.txRadioNotTransmitting'));
    expect(keyBlockedReasons(topologyFixtures['1/single'], tx)).not.toContain('tx-fault');
  });
});

describe('fault display without a second authority', () => {
  it.each([
    ['en-US', 'The radio refused to transmit.'],
    ['ru-RU', 'Радио отказалось перейти на передачу.'],
    ['ja-JP', '無線機が送信を拒否しました。'],
  ] as const)('renders a radio refusal in %s', (locale, message) => {
    const previous = getLocale();
    setLocale(locale);
    try {
      withSurface(topologyFixtures['1/single'], snap({
        phase: 'failed', fault: 'radio_refused',
      }), () => {
        const fault = target.querySelector('[data-testid="rx-tx-fault"]') as HTMLElement;
        expect(fault.textContent).toBe(message);
      });
    } finally { setLocale(previous); }
  });

  it.each([
    ['en-US', 'Transmit stopped: the time-out timer was reached.'],
    ['ru-RU', 'Передача остановлена: сработал таймер ограничения времени.'],
    ['ja-JP', '送信が停止しました: タイムアウトタイマーが作動しました。'],
  ] as const)('renders the TOT cut notice in %s, never the raw code', (locale, message) => {
    // MOR-4978 round 2: a TOT cut lands in `lastError` as `tot_expired`;
    // the notice path shows its own sentence, not the wire code.
    const previous = getLocale();
    setLocale(locale);
    try {
      withSurface(topologyFixtures['1/single'], snap({
        phase: 'failed', fault: 'tot_expired',
      }), () => {
        const fault = target.querySelector('[data-testid="rx-tx-fault"]') as HTMLElement;
        expect(fault.textContent).toBe(message);
        expect(fault.textContent).not.toContain('tot_expired');
      });
    } finally { setLocale(previous); }
  });

  it('renders an unknown diagnostic generically and retains the code for support', () => {
    withSurface(topologyFixtures['1/single'], snap({ phase: 'failed', fault: 'future_refusal' }), () => {
      const fault = target.querySelector('[data-testid="rx-tx-fault"]') as HTMLElement;
      expect(fault.textContent).toBe(t('core.rxTx.fault.code', { code: 'future_refusal' }));
      expect(fault.dataset.fault).toBe('future_refusal');
    });
  });

  it('displays the authority fault verbatim', () => {
    withSurface(topologyFixtures['1/single'], snap({ phase: 'failed', fault: 'release-not-confirmed' }), (s) => {
      const fault = target.querySelector('[data-testid="rx-tx-fault"]') as HTMLElement;
      expect(fault).not.toBeNull();
      expect(fault.dataset.fault).toBe('release-not-confirmed');
      expect(fault.textContent).toContain('release-not-confirmed');
    });
  });

  it('shows no fault region when the authority reports none', () => {
    withSurface(topologyFixtures['1/single'], IDLE_RX, () => {
      expect(target.querySelector('[data-testid="rx-tx-fault"]')).toBeNull();
    });
  });

  /**
   * MOR-1792 — a refusal the authority annotated with its failing eligibility
   * legs reads as the CAUSE, in the operator's language, per the MOR-1783 owner
   * decision. Kill-mutation: render `tx.faultDetail` (or `tx.fault`) raw. The
   * bench signature that cost eight minutes was `not-eligible` with nothing
   * else; the operator needed the words, not the enum.
   */
  it('renders the failing eligibility legs as operator language, not codes', () => {
    const tx = snap({ phase: 'failed', fault: 'not-eligible', faultDetail: ['ptt-not-authoritative'] });
    withSurface(topologyFixtures['1/single'], tx, () => {
      const fault = target.querySelector('[data-testid="rx-tx-fault"]') as HTMLElement;
      expect(fault.textContent).toBe(
        t('core.rxTx.fault.causes', { reasons: t('core.rxTx.fault.reason.pttNotAuthoritative') }),
      );
      expect(fault.textContent).not.toContain('not-eligible');
      expect(fault.textContent).not.toContain('ptt-not-authoritative');
      // The machine channels survive: the code, plus the legs for a bug report.
      expect(fault.dataset.fault).toBe('not-eligible');
      expect(fault.dataset.faultLegs).toBe('ptt-not-authoritative');
    });
  });

  it('joins several failing legs into one sentence, in authority order', () => {
    const tx = snap({
      phase: 'failed', fault: 'not-eligible',
      faultDetail: ['control-not-live', 'no-confirmed-ptt-off'],
    });
    withSurface(topologyFixtures['1/single'], tx, () => {
      const fault = target.querySelector('[data-testid="rx-tx-fault"]') as HTMLElement;
      expect(fault.textContent).toBe(t('core.rxTx.fault.causes', {
        reasons: `${t('core.rxTx.fault.reason.controlNotLive')}; ${t('core.rxTx.fault.reason.noConfirmedPttOff')}`,
      }));
      expect(fault.dataset.faultLegs).toBe('control-not-live no-confirmed-ptt-off');
    });
  });

  it('keeps showing an un-annotated or unrecognised code rather than swallowing it', () => {
    for (const faultDetail of [undefined, null, [], ['no-such-leg-4711']]) {
      withSurface(topologyFixtures['1/single'], snap({ phase: 'failed', fault: 'audio-timeout', faultDetail }), () => {
        const fault = target.querySelector('[data-testid="rx-tx-fault"]') as HTMLElement;
        expect(fault.textContent).toBe(t('core.rxTx.fault.code', { code: 'audio-timeout' }));
        expect(fault.textContent).toContain('audio-timeout');
      });
    }
  });

  /** Every leg the reducer can emit must have a sentence — see the parity test
   *  for the member list itself; this pins that none of them renders as a code. */
  it('has operator language for every leg the surface recognises', () => {
    for (const code of FAULT_REASON_CODES) {
      const label = faultReasonLabel(code);
      expect(label).not.toContain('missing:');
      expect(label).not.toBe(code);
      expect(label.length).toBeGreaterThan(0);
    }
  });

  it('does not claim the assertive/alert channel owned by the global TX lamp (MOR-1059)', () => {
    // Kill-mutation: copy AppGlobalHost's `aria-live="assertive"` / `role="alert"`
    // onto this surface. Two assertive announcers for one fact double-speak over
    // each other and make the authoritative lamp ambiguous. This surface is
    // polite status; the App-root lamp stays the alert.
    withSurface(topologyFixtures['1/single'], snap({ radioTx: 'on', phase: 'failed', fault: 'backend-dekeyed' }), (s) => {
      const root = s.root();
      expect(root.querySelector('[aria-live="assertive"]')).toBeNull();
      expect(root.querySelector('[role="alert"]')).toBeNull();
      expect(root.querySelector('[role="status"]')).not.toBeNull();
    });
  });
});

// ── 2. TX action intents ────────────────────────────────────────────────────

describe('key intent gating', () => {
  it.each([
    ['en-US', 'Hold to talk'],
    ['ru-RU', 'Удерживайте для передачи'],
    ['ja-JP', '押している間送信'],
  ] as const)('labels momentary PTT in %s and keeps the latch button unchanged', (locale, label) => {
    const previous = getLocale();
    setLocale(locale);
    try {
      const momentary = { ...inertHandlers(), momentary: true };
      withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
        expect(s.key().textContent?.trim()).toBe(label);
        expect(s.key().title).toBe(t('core.tooltips.desktop.pttHold'));
        expect(s.key().getAttribute('aria-label')).toBe(label);
      }, momentary);
      withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
        expect(s.key().textContent?.trim()).toBe('Key transmitter');
        expect(s.key().title).toBe(t('core.tooltips.desktop.ptt'));
        expect(s.key().getAttribute('aria-label')).toBe('Key transmitter');
      });
    } finally { setLocale(previous); }
  });

  it('keeps a remote momentary pointer hold through focus loss, pointer leave and lost capture (MOR-3817)', () => {
    const handlers = { ...inertHandlers(), momentary: true, onPttDown: vi.fn(), onPttUp: vi.fn() };
    const s = render(topologyFixtures['1/single'], snap({ fresh: true }), handlers);
    try {
      expect(s.key().style.touchAction).toBe('none');
      s.key().dispatchEvent(new PointerEvent('pointerdown', { button: 0, pointerId: 7, bubbles: true }));
      expect(handlers.onPttDown).toHaveBeenCalledOnce();
      s.key().dispatchEvent(new FocusEvent('blur'));
      for (const type of ['pointerleave', 'lostpointercapture']) {
        s.key().dispatchEvent(new PointerEvent(type, { pointerId: 7, bubbles: true }));
      }
      expect(handlers.onPttUp).not.toHaveBeenCalled();
      s.key().dispatchEvent(new PointerEvent('pointerup', { pointerId: 7, bubbles: true }));
      expect(handlers.onPttUp).toHaveBeenCalledOnce();
    } finally { s.dispose(); }
  });

  it.each([
    ['the page is hidden', () => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
      document.dispatchEvent(new Event('visibilitychange'));
    }],
    ['the window loses focus', () => window.dispatchEvent(new Event('blur'))],
  ] as const)('ends a remote momentary hold as automatic cleanup when %s (MOR-3753)', (_name, loseThePage) => {
    const handlers = { ...inertHandlers(), momentary: true, onPttDown: vi.fn(), onPttUp: vi.fn() };
    const s = render(topologyFixtures['1/single'], snap({ fresh: true }), handlers);
    try {
      s.key().dispatchEvent(new PointerEvent('pointerdown', { button: 0, pointerId: 7, bubbles: true }));
      loseThePage();
      expect(handlers.onPttUp.mock.calls).toEqual([[{ automatic: true }]]);
    } finally {
      Reflect.deleteProperty(document, 'visibilityState');
      s.dispose();
    }
  });

  it.each(['pointerup', 'pointercancel'])('releases remote momentary PTT on %s without a click latch', (release) => {
    const handlers = { ...inertHandlers(), momentary: true, onPttDown: vi.fn(), onPttUp: vi.fn() };
    const s = render(topologyFixtures['1/single'], snap({ fresh: true }), handlers);
    try {
      s.key().click();
      expect(handlers.onRequestKey).not.toHaveBeenCalled();
      s.key().dispatchEvent(new MouseEvent('pointerdown', { button: 0, bubbles: true }));
      expect(handlers.onPttDown).toHaveBeenCalledOnce();
      // Browser pointerup bubbles to Svelte's delegated handler.
      s.key().dispatchEvent(new Event(release, { bubbles: true }));
      expect(handlers.onPttUp).toHaveBeenCalledOnce();
      expect(handlers.onRequestKey).not.toHaveBeenCalled();
    } finally { s.dispose(); }
  });

  it('uses remote key hold/release and releases a remaining hold on unmount', async () => {
    const handlers = { ...inertHandlers(), momentary: true, onPttDown: vi.fn(), onPttUp: vi.fn() };
    const s = render(topologyFixtures['1/single'], snap({ fresh: true }), handlers);
    s.key().dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true }));
    s.key().dispatchEvent(new KeyboardEvent('keydown', { key: ' ', repeat: true, bubbles: true }));
    expect(handlers.onPttDown).toHaveBeenCalledOnce();
    s.key().dispatchEvent(new KeyboardEvent('keyup', { key: ' ', bubbles: true }));
    expect(handlers.onPttUp).toHaveBeenCalledOnce();
    s.key().dispatchEvent(new KeyboardEvent('keydown', { key: ' ', repeat: true, bubbles: true }));
    expect(handlers.onPttDown).toHaveBeenCalledOnce();
    s.key().dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    expect(handlers.onPttDown).toHaveBeenCalledTimes(2);
    const retired = s.key();
    await s.dispose();
    expect(handlers.onPttUp).toHaveBeenCalledTimes(2);
    retired.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    expect(handlers.onPttDown).toHaveBeenCalledTimes(2);
    expect(handlers.onPttUp).toHaveBeenCalledTimes(2);
    expect(handlers.onRequestKey).not.toHaveBeenCalled();
  });
  // The one shared UNKEY press rule on the desktop surface: the stop leaves
  // on the pointer's way down, so a tap never stops twice and a foreign
  // press never stops here. Only `onRequestUnkey` calls are counted below.
  it('pointer down on UNKEY stops once, at once', () => {
    const onRequestUnkey = vi.fn();
    withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
      s.unkey().dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, pointerId: 1 }));
      flushSync();
      expect(onRequestUnkey).toHaveBeenCalledTimes(1);
    }, { onRequestKey: vi.fn(), onRequestUnkey });
  });

  it('a full pointer sequence on UNKEY stops once', () => {
    const onRequestUnkey = vi.fn();
    withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
      const unkey = s.unkey();
      unkey.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, pointerId: 1 }));
      flushSync();
      expect(onRequestUnkey).toHaveBeenCalledTimes(1);
      unkey.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, button: 0, pointerId: 1 }));
      unkey.dispatchEvent(new MouseEvent('click', { bubbles: true, button: 0, detail: 1 }));
      flushSync();
      expect(onRequestUnkey).toHaveBeenCalledTimes(1);
    }, { onRequestKey: vi.fn(), onRequestUnkey });
  });

  it('a keyboard click on UNKEY stops once', () => {
    const onRequestUnkey = vi.fn();
    withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
      s.unkey().click();
      flushSync();
      expect(onRequestUnkey).toHaveBeenCalledTimes(1);
    }, { onRequestKey: vi.fn(), onRequestUnkey });
  });

  it.each(PERMITTED)('%s: emits exactly one key intent when permit is allowed and the authority is idle/RX', (id) => {
    const onRequestKey = vi.fn();
    withSurface(topologyFixtures[id], IDLE_RX, (s) => {
      expect(s.key().disabled).toBe(false);
      s.key().click();
      flushSync();
      expect(onRequestKey).toHaveBeenCalledTimes(1);
    }, { onRequestKey, onRequestUnkey: vi.fn() });
  });

  // MOR-5396 (owner, 2026-12-07: the app does not limit transmit, only the
  // radio does): the band table is information. The key never gated on the
  // permit; now the surface no longer NAMES it as a key-blocked reason either,
  // so nothing here reads as a refusal. (The fact itself is still stated by
  // the model's own `txPermit` entry as a sentence — pinned over real
  // profiles in `radio-view-model-adapter.test.ts`.)
  it.each([
    ['1/ab', 'tx-permit-unknown'],
    ['2/ab_shared', 'tx-permit-denied'],
  ] as const)('%s: a non-allowed permit blocks nothing and is no longer named as a block (%s)', (id, gone) => {
    const onRequestKey = vi.fn();
    withSurface(topologyFixtures[id], IDLE_RX, (s) => {
      expect(s.key().disabled).toBe(false);
      expect(s.reasons()).not.toContain(gone);
      s.key().click();
      flushSync();
      expect(onRequestKey).toHaveBeenCalledTimes(1);
    }, { onRequestKey, onRequestUnkey: vi.fn() });
  });

  // Kills: the shared predicate growing a permit clause back for one status
  // only. `keyBlockedReasons` is what ATU TUNE reads on both skins.
  it.each([
    ['denied', '2/ab_shared'], ['unknown', '1/ab'],
  ] as const)('keyBlockedReasons never returns a %s permit reason, on any TX snapshot', (status, id) => {
    for (const tx of [IDLE_RX, snap({ radioTx: 'unknown' }), snap({ fault: 'x' })]) {
      const reasons = keyBlockedReasons(topologyFixtures[id], tx);
      expect(topologyFixtures[id].txPermit.status).toBe(status);
      expect(reasons).not.toContain('tx-permit-denied');
      expect(reasons).not.toContain('tx-permit-unknown');
    }
  });

  it.each(IDS)('%s: audio-only scope does not change the key gate (scope is not a TX fact)', (id) => {
    const base = topologyFixtures[id];
    let plain = false;
    let audioOnly = false;
    withSurface(base, IDLE_RX, (s) => { plain = s.key().disabled; });
    withSurface(withAudioOnlyScope(base), IDLE_RX, (s) => { audioOnly = s.key().disabled; });
    expect(audioOnly).toBe(plain);
  });

  // MOR-6189: the two former rows here — 'a release in flight'
  // (`releasing`) and 'an unresolved fault' (`failed`) — are the owed /
  // unconfirmed release states in which the server admits the next key;
  // they now fail OPEN and are pinned, through the real wire documents, in
  // `tx-release-key-boundary.component.test.ts`.
  it.each([
    ['audio start pending', snap({ phase: 'audio-start-pending' }), 'tx-busy'],
    ['an active server session', snap({ phase: 'active', txRisk: 'confirmed-on', radioTx: 'on' }), 'tx-busy'],
  ] as const)('%s: the canonical server projection fail-closes Key and reports the reason', (_name, tx, reason) => {
    const onRequestKey = vi.fn();
    withSurface(topologyFixtures['1/single'], tx, (s) => {
      expect(s.key().disabled).toBe(true);
      expect(s.reasons()).toContain(reason);
      s.key().click();
      flushSync();
      expect(onRequestKey).not.toHaveBeenCalled();
    }, { onRequestKey, onRequestUnkey: vi.fn() });
  });

  // MOR-4978 round 4: a drained TOT cut is an informational completed-cut
  // notice, not a blocking fault — the bench keyed a new over at once
  // while `lastError` still named the cut, so the hint must not claim
  // that an unresolved fault is blocking the key. Kill-mutation: drop
  // the `isCompletedCutFault` guard in `keyBlockedReasons`.
  it('a settled TOT cut contributes no tx-fault to the key-blocked hint', () => {
    const settledCut = snap({ phase: 'failed', fault: 'tot_expired', radioTx: 'off', txRisk: 'none' });
    expect(keyBlockedReasons(topologyFixtures['1/single'], settledCut)).not.toContain('tx-fault');
    withSurface(topologyFixtures['1/single'], settledCut, (s) => {
      expect(s.reasons()).not.toContain('tx-fault');
      expect(s.root().textContent).not.toContain(t('core.rxTx.blocked.fault'));
    });
  });

  // MOR-5433: the accepted-but-silent notice is informational like a
  // completed cut — it never contributes tx-fault to the key-blocked hint —
  // but it reads as its own sentence, never the raw code, in every locale.
  // Kill-mutation: drop the `isNotTransmittingNotice` guard in
  // `keyBlockedReasons`, or the `NOT_TRANSMITTING_FAULT` branch in
  // `faultMessage`.
  it.each([
    ['en-US', 'The radio did not transmit on this frequency.'],
    ['ru-RU', 'Радио не перешло на передачу на этой частоте.'],
    ['ja-JP', 'この周波数では無線機が送信しませんでした。'],
  ] as const)('accepted-but-silent notice reads as its sentence in %s and never blocks the key', (locale, message) => {
    const previous = getLocale();
    try {
      setLocale(locale);
      const notice = snap({ phase: 'failed', fault: 'radio_not_transmitting', radioTx: 'off', txRisk: 'none' });
      expect(faultMessage(notice)).toBe(message);
      expect(faultMessage(notice)).not.toContain('radio_not_transmitting');
      expect(keyBlockedReasons(topologyFixtures['1/single'], notice)).not.toContain('tx-fault');
      withSurface(topologyFixtures['1/single'], notice, (s) => {
        expect(s.reasons()).not.toContain('tx-fault');
        expect(s.root().textContent).not.toContain(t('core.rxTx.blocked.fault'));
      });
    } finally {
      setLocale(previous);
    }
  });

  // MOR-5433 review: a notice is not a failed state. After each notice the
  // key control is enabled, a new key attempt is sent, and the notice
  // clears on that attempt.
  it.each(['radio_not_transmitting', 'tx_state_unknown'] as const)(
    'after %s notice the key is enabled, a new attempt is sent and the notice clears', (code) => {
      const projected = projectManagedTx({
        schemaVersion: 1, sampledAt: '2026-09-05T00:00:00Z',
        managedTransmit: {
          status: 'available', intent: { kind: 'rx' }, releaseRequired: false,
          lastError: null, notice: code, lastActuation: null, abortErrors: [],
          tot: { configuredSeconds: null, active: false, remainingMs: null, expiresAt: null },
        },
        txObservation: { observedPtt: 'off' },
      }, false);
      expect(projected.phase).toBe('idle');
      expect(projected.fault).toBeNull();
      expect(projected.notice).toBe(code);
      const handlers = inertHandlers();
      const noticeSnap = snap({ phase: projected.phase, fault: projected.fault, notice: projected.notice });
      withSurface(topologyFixtures['1/single'], noticeSnap, (s) => {
        expect(s.key().disabled).toBe(false);
        expect(target.querySelector('[data-testid="rx-tx-fault"]')).not.toBeNull();
        s.key().click();
        expect(handlers.onRequestKey).toHaveBeenCalledTimes(1);
      }, handlers);
      withSurface(topologyFixtures['1/single'], snap({}), (s) => {
        expect(target.querySelector('[data-testid="rx-tx-fault"]')).toBeNull();
        expect(s.key().disabled).toBe(false);
      });
    });

  // The classification above is per-code, but MOR-6189 removes the BLOCK,
  // not the report: a fault this surface has never heard of must still
  // reach the operator as its raw code — it just never blocks the key,
  // because the server admits the next key in every one of these states.
  it('an unknown fault still reads as its raw code and never blocks the key', () => {
    const unknown = snap({ phase: 'failed', fault: 'future_refusal' });
    expect(keyBlockedReasons(topologyFixtures['1/single'], unknown)).not.toContain('tx-fault');
    withSurface(topologyFixtures['1/single'], unknown, (s) => {
      expect(s.key().disabled).toBe(false);
      expect(s.reasons()).not.toContain('tx-fault');
      const fault = target.querySelector('[data-testid="rx-tx-fault"]') as HTMLElement;
      expect(fault.textContent).toContain('future_refusal');
    });
  });

  it.each([
    // MOR-6189: a radio that reports transmit with no key of ours is the
    // one idle-phase state in which the ONE key rule keeps the key
    // unavailable (reason `radio-transmitting`); an RF reading that is
    // merely unknown, with no debt and no key outstanding, admits the key.
    ['on', 'transmitting', 'TX', 'radio-transmitting', true, false],
    ['unknown', 'unknown', '', 'rf-state-unknown', false, true],
  ] as const)('idle managed RX with observed %s keeps its RF diagnostics and gates the key by the ONE rule', async (
    observedPtt, rf, label, reason, showsReason, keyEnabled,
  ) => {
    const tx = projectManagedTx({
      schemaVersion: 1, sampledAt: '2026-09-05T00:00:00Z',
      managedTransmit: {
        status: 'available', intent: { kind: 'rx' }, releaseRequired: false,
        lastError: null, lastActuation: null, abortErrors: [],
        tot: { configuredSeconds: null, active: false, remainingMs: null, expiresAt: null },
      },
      txObservation: { observedPtt },
    }, false);
    const submit = vi.fn().mockResolvedValue('accepted');
    const controller = new ManagedTxController({
      snapshot: () => tx, refresh: async () => {}, invalidate: vi.fn(),
      sendPtt: vi.fn(), submit, setTot: vi.fn(),
      startAudio: async () => null, stopLocalAudio: vi.fn(), onAudioDied: () => () => {},
    });
    const s = render(topologyFixtures['1/single'], tx, {
      onRequestKey: () => controller.transmitOn(),
      onRequestUnkey: () => { void controller.forceOff(); },
    });
    try {
      expect(tx).toMatchObject({ fresh: true, phase: 'idle', intent: null, releaseRequired: false });
      expect(s.state().dataset.rf).toBe(rf);
      expect(s.state().hidden).toBe(rf === 'unknown');
      expect(s.root().querySelector('[data-testid="rx-tx-rf-label"]')?.textContent).toBe(label);
      expect(s.state().textContent).not.toContain('READY');
      expect(s.reasons().includes(reason)).toBe(showsReason);
      expect(s.key().disabled).toBe(!keyEnabled);
      s.key().click();
      flushSync();
      if (keyEnabled) {
        await vi.waitFor(() => expect(submit).toHaveBeenCalledExactlyOnceWith('transmit_on'));
      } else {
        expect(submit).not.toHaveBeenCalled();
      }
      expect(s.unkey().disabled).toBe(false);
    } finally { s.dispose(); controller.dispose(); }
  });

  it('a stale canonical snapshot disables Key without disabling Unkey', () => {
    withSurface(topologyFixtures['1/single'], snap({ fresh: false }), (s) => {
      expect(s.key().disabled).toBe(true);
      expect(s.unkey().disabled).toBe(false);
    });
  });

  it('surfaces the view model disabled reasons that concern TX', () => {
    withSurface(topologyFixtures['1/ab'], IDLE_RX, (s) => {
      expect(s.reasons()).toContain('field-not-observed');
    });
    // ...and does not import unrelated scope reasons into the TX gate.
    withSurface(topologyFixtures['2/main_sub'], IDLE_RX, (s) => {
      expect(s.reasons()).not.toContain('capability-unavailable');
    });
  });
});

describe('MOR-7061 — no key button for a radio without transmit', () => {
  // `hasTx: false` is the loaded capabilities carrying no `tx` (the
  // SemanticRadioSurfaces seam passes `runtime.caps?.tx ?? null`). The
  // click key and the hold-to-talk key both go; UNKEY stays unconditional.
  it('draws no click key without tx, but keeps UNKEY', () => {
    withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
      expect(s.key()).toBeNull();
      expect(target.querySelector('[data-testid="rx-tx-key"]')).toBeNull();
      expect(s.unkey()).not.toBeNull();
      expect(s.unkey().disabled).toBe(false);
    }, inertHandlers(), false, false);
  });

  it('draws no hold-to-talk key without tx, but keeps UNKEY', () => {
    withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
      expect(s.key()).toBeNull();
      expect(target.querySelector('[data-testid="rx-tx-key"]')).toBeNull();
      expect(s.unkey()).not.toBeNull();
      expect(s.unkey().disabled).toBe(false);
    }, { ...inertHandlers(), momentary: true }, false, false);
  });

  it('draws no PTT key without tx in the standard layout, but keeps UNKEY', () => {
    const s = render(topologyFixtures['2/main_sub'], IDLE_RX, inertHandlers(), true, false);
    try {
      expect(s.key()).toBeNull();
      expect(s.unkey()).not.toBeNull();
      expect(s.unkey().textContent?.trim()).toBe('UNKEY');
    } finally { s.dispose(); }
  });

  // Pressing UNKEY puts the authority into `releasing`; that is not a press
  // of ours on the key, so it must not bring the button back.
  it.each(['active', 'releasing'] as const)('phase %s does not bring the key back', (phase) => {
    const busy = snap({ phase, intent: 'latched', radioTx: 'on', txRisk: 'confirmed-on' });
    withSurface(topologyFixtures['1/single'], busy, (s) => {
      expect(s.key()).toBeNull();
      expect(s.unkey()).not.toBeNull();
    }, inertHandlers(), false, false);
  });

  // `null` is the capabilities still loading, `true` every radio with
  // `tx`: both render exactly as today.
  it.each([null, true] as const)('hasTx %s renders exactly as today: key and UNKEY', (hasTx) => {
    withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
      expect(s.key()).not.toBeNull();
      expect(s.unkey()).not.toBeNull();
    }, inertHandlers(), false, hasTx);
  });
});

describe('unkey intent is never gated (fail-safe direction)', () => {
  const UNKEY_STATES: readonly (readonly [string, TxAuthoritySnapshot])[] = [
    ['RX', IDLE_RX],
    ['momentary PTT', snap({ phase: 'active', intent: 'momentary', radioTx: 'on', txRisk: 'confirmed-on' })],
    ['latched TRANSMIT', snap({ phase: 'active', intent: 'latched', radioTx: 'on', txRisk: 'confirmed-on' })],
    ['error', snap({ phase: 'failed', fault: 'on-command-failed', radioTx: 'unknown', txRisk: 'uncertain' })],
    ['stale/unknown', snap({ fresh: false, radioTx: 'unknown', txRisk: 'uncertain' })],
    // MOR-5433 round 2: the key is held but the readback disagrees or is
    // silent — the unkey path must not wait for the radio to agree.
    ['key held, readback off', snap({ phase: 'key-confirm-pending', intent: 'momentary', radioTx: 'off', txRisk: 'none' })],
    ['key held, readback unknown', snap({ phase: 'active', intent: 'momentary', radioTx: 'unknown', txRisk: 'none' })],
    ['unknown-TX-state notice', snap({ phase: 'failed', intent: null, radioTx: 'unknown', fault: UNKNOWN_TX_STATE_FAULT })],
  ];

  it.each(UNKEY_STATES)('%s: stays visible, focusable, enabled, and calls forceOff', (_name, tx) => {
    // Kill-mutation: add ANY condition to the unkey path — `disabled={...}`,
    // `{#if}` around the button, or an early return in the handler. Stopping
    // transmission must never require the surface to agree that TX is happening;
    // the whole point of the uncertain/unknown states is that it may not know.
    for (const id of IDS) {
      const forceOff = vi.fn();
      withSurface(topologyFixtures[id], tx, (s) => {
        const unkey = s.unkey();
        expect(unkey).not.toBeNull();
        expect(unkey.textContent?.trim()).toBe('Unkey transmitter');
        expect(unkey.disabled).toBe(false);
        expect(unkey.hasAttribute('aria-disabled')).toBe(false);
        unkey.focus();
        expect(document.activeElement).toBe(unkey);
        unkey.click();
        flushSync();
        expect(forceOff).toHaveBeenCalledTimes(1);
      }, { onRequestKey: vi.fn(), onRequestUnkey: forceOff });
    }
  });

  it('emits unkey even while canonical TX state blocks a new Key', () => {
    const onRequestKey = vi.fn();
    const onRequestUnkey = vi.fn();
    withSurface(topologyFixtures['2/ab_shared'], snap({ phase: 'active', radioTx: 'on' }), (s) => {
      expect(s.key().disabled).toBe(true);
      s.unkey().click();
      flushSync();
      expect(onRequestUnkey).toHaveBeenCalledTimes(1);
      expect(onRequestKey).not.toHaveBeenCalled();
    }, { onRequestKey, onRequestUnkey });
  });
});

// ── 3. txTarget unknown ⇒ target-unknown state, never a guess ───────────────

describe('unknown TX target', () => {
  it('renders an explicit target-unknown state while leaving admission server-owned', () => {
    // Kill-mutation: fall back to the active VFO / vfos[0] as the target.
    // MOR-988 §3.2: missing observation never synthesizes a target.
    withSurface(topologyFixtures['1/ab'], IDLE_RX, (s) => {
      const t = target.querySelector('[data-testid="rx-tx-target"]') as HTMLElement;
      expect(t.dataset.target).toBe('unknown');
      expect(t.dataset.reason).toBe('not-observed');
      expect(s.key().disabled).toBe(false);
      expect(s.reasons()).toContain('tx-target-unknown');
    });
  });

  it.each(PERMITTED)('%s: a known radio-reported target clears tx-target-unknown from the blocked-reason list', (id) => {
    // MOR-2540: the IC-7610 (the 2/main_sub topology) now reports its own
    // transmit frequency (CI-V 1C 03), so txTarget reaches 'known' and
    // keyBlockedReasons — the list the TUNE gate (`TxAuxFiniteHost
    // .tuneInput().blocked` plus `requestAtuTune`) and this surface's key
    // blocked-list consume — stops carrying tx-target-unknown.
    const view = topologyFixtures[id];
    if (view.txTarget.status !== 'known') throw new Error('fixture precondition');
    expect(keyBlockedReasons(view, IDLE_RX)).toEqual([]);
    withSurface(view, IDLE_RX, (s) => {
      expect(s.reasons()).not.toContain('tx-target-unknown');
      expect(s.key().disabled).toBe(false);
    });
  });

  it('does not name any receiver, slot or frequency when the target is unknown', () => {
    const view = topologyFixtures['1/ab'];
    withSurface(view, IDLE_RX, () => {
      const t = target.querySelector('[data-testid="rx-tx-target"]') as HTMLElement;
      const text = t.textContent ?? '';
      for (const vfo of view.vfos) {
        expect(text).not.toContain(String(vfo.frequencyHz));
        expect(text).not.toContain(vfo.label);
      }
      expect(t.dataset.receiver).toBeUndefined();
    });
  });

  it.each(PERMITTED)('%s: names the known target exactly as the view model reports it', (id) => {
    const view = topologyFixtures[id];
    const known = view.txTarget;
    if (known.status !== 'known') throw new Error('fixture precondition');
    withSurface(view, IDLE_RX, () => {
      const t = target.querySelector('[data-testid="rx-tx-target"]') as HTMLElement;
      expect(t.dataset.target).toBe('known');
      expect(t.dataset.receiver).toBe(known.receiver);
      // MOR-2705: the slot machine attribute carries a word only for a
      // slotted target; `unslotted`/`relative` go absent.
      expect(t.dataset.slot).toBe(known.slot.kind === 'slotted' ? known.slot.id : undefined);
    });
  });

  it('MOR-2711: keeps the space between the known frequency and its unit in one text node', () => {
    // Kill-mutation: put the unit's leading space back at the edge of an
    // `{#if}` block (Svelte's compiler strips a block fragment's leading
    // whitespace, `clean_nodes`), which glued the unit onto the number.
    // Pinned as a literal string, spaces included, against the jsdom DOM.
    // MOR-2705: `unslotted` (and any other slot KIND word) is never the
    // operator's word — only a slotted id (`A`/`B`) names the slot.
    withSurface(topologyFixtures['2/main_sub'], IDLE_RX, () => {
      const t = target.querySelector('[data-testid="rx-tx-target"]') as HTMLElement;
      expect(t.textContent?.trim()).toBe('TX target: MAIN · 14250000\u00A0Hz');
      expect(t.textContent).not.toContain('14250000Hz');
      expect(t.textContent).not.toContain('unslotted');
    });
  });

  it('MOR-2905: the TX-target unit follows the locale — the Russian line reads Гц', () => {
    const previous = getLocale();
    setLocale('ru-RU');
    try {
      withSurface(topologyFixtures['2/main_sub'], IDLE_RX, () => {
        const t = target.querySelector('[data-testid="rx-tx-target"]') as HTMLElement;
        expect(t.textContent?.trim()).toBe('TX target: MAIN · 14250000\u00A0Гц');
      });
    } finally { setLocale(previous); }
  });

  it('MOR-2705: a slotted target names only its slot id, still separated', () => {
    // The slot is exercised through the 1/single fixture with its unslotted
    // record replaced by a slotted one — the readout must read `MAIN A ·`
    // with exactly one space on each side of the dot (the leading space
    // lives in the evaluated expression, not at an {#if} edge).
    const view = topologyFixtures['1/single'];
    if (view.txTarget.status !== 'known') throw new Error('fixture precondition');
    const slottedView: RadioViewModel = {
      ...view,
      txTarget: { ...view.txTarget, slot: { kind: 'slotted', id: 'A' } },
    };
    withSurface(slottedView, IDLE_RX, () => {
      const t = target.querySelector('[data-testid="rx-tx-target"]') as HTMLElement;
      expect(t.textContent?.trim()).toBe('TX target: MAIN A · 14195000\u00A0Hz');
      expect(t.dataset.slot).toBe('A');
    });
    // `relative` is an internal slot kind too and receives the same empty
    // treatment as `unslotted`.
    const relativeView: RadioViewModel = {
      ...view,
      txTarget: {
        ...view.txTarget,
        slot: { kind: 'relative', role: 'selected' },
      },
    };
    withSurface(relativeView, IDLE_RX, () => {
      const t = target.querySelector('[data-testid="rx-tx-target"]') as HTMLElement;
      expect(t.textContent?.trim()).toBe('TX target: MAIN · 14195000\u00A0Hz');
      expect(t.textContent).not.toContain('relative');
    });
  });

  it('prints no dash and no bare unit when the known target has no frequency', () => {
    const view = topologyFixtures['1/single'];
    if (view.txTarget.status !== 'known') throw new Error('fixture precondition');
    const unread = { ...view, txTarget: { ...view.txTarget, frequencyHz: null } };
    withSurface(unread, IDLE_RX, () => {
      const t = target.querySelector('[data-testid="rx-tx-target"]') as HTMLElement;
      expect(t.textContent).not.toContain('—');
      expect(t.textContent).not.toMatch(/Hz/);
      // No extra element: a nested span grew the default-path sequence, and a
      // min-width on this paragraph shifted the phone-portrait column. The
      // sentence itself ("TX target: … · ") is wider than the frequency it
      // stands in for, so the slot does not shrink when the reading arrives.
      expect(t.querySelector('[data-testid="rx-tx-target-frequency"]')).toBeNull();
      expect(rxTxSurfaceSource).not.toMatch(/rx-tx-target-frequency/);
    });
  });
});

// ── 5. Accessibility ───────────────────────────────────────────────────────

describe('accessibility', () => {
  it('gives both actions unambiguous accessible names', () => {
    withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
      expect((s.key().getAttribute('aria-label') ?? s.key().textContent ?? '').toLowerCase()).toContain('key');
      const unkeyName = (s.unkey().getAttribute('aria-label') ?? s.unkey().textContent ?? '').toLowerCase();
      expect(unkeyName).toContain('unkey');
      // The two names must not be confusable by prefix alone.
      expect(unkeyName).not.toBe((s.key().getAttribute('aria-label') ?? s.key().textContent ?? '').toLowerCase());
    });
  });

  it('reports the key action pressed state from the authority', () => {
    withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
      expect(s.key().getAttribute('aria-pressed')).toBe('false');
    });
    for (const tx of [
      snap({ phase: 'key-confirm-pending', txRisk: 'uncertain' }),
      snap({ phase: 'active', txRisk: 'confirmed-on', radioTx: 'on' }),
      snap({ phase: 'releasing', txRisk: 'confirmed-on' }),
    ]) {
      withSurface(topologyFixtures['1/single'], tx, (s) => {
        expect(s.key().getAttribute('aria-pressed')).toBe('true');
      });
    }
  });

  it('keeps the unkey action focusable in every state (it must never be reached only by mouse)', () => {
    withSurface(topologyFixtures['1/single'], snap({ phase: 'active', radioTx: 'on' }), (s) => {
      s.unkey().focus();
      expect(document.activeElement).toBe(s.unkey());
    });
  });

  it('keeps receiving and unknown quiet while confirmed or uncertain TX remains explicit', () => {
    const texts = new Map<string, string>();
    const marks = new Map<string, string>();
    const rows = new Map<string, string>();
    for (const tx of [IDLE_RX, snap({ radioTx: 'on' }), snap({ txRisk: 'uncertain' }), snap({ radioTx: 'unknown' })]) {
      withSurface(topologyFixtures['1/single'], tx, (s) => {
        const rf = s.state().dataset.rf ?? '';
        texts.set(rf, (s.state().querySelector('[data-testid="rx-tx-rf-label"]')?.textContent ?? '').trim());
        marks.set(rf, (s.state().querySelector('[data-testid="rx-tx-rf-mark"]')?.textContent ?? '').trim());
        rows.set(rf, (s.state().textContent ?? '').replace(/\s+/g, ' ').trim());
      });
    }
    expect(texts.size).toBe(4);
    expect(texts.get('receiving')).toBe('');
    expect(texts.get('unknown')).toBe('');
    expect(marks.get('receiving')).toBe('');
    expect(marks.get('unknown')).toBe('');
    expect(rows.get('unknown')).toBe(rows.get('receiving'));
    expect(texts.get('transmitting')).toBe('TX');
    // MOR-2671: the unconfirmed state reads `TX` — never `TX?`. The
    // hollow mark and the accessible sentence carry the distinction.
    expect(texts.get('uncertain')).toBe('TX');
    expect(marks.get('transmitting')).toBe('▲');
    expect(marks.get('uncertain')).toBe('△');
  });

  // MOR-2671: bare `TX` alone would read as CONFIRMED for the unconfirmed
  // state, so the accessible name says it is unconfirmed in words — through
  // the one catalog sentence, with no `?` and no `unknown`.
  it('names the uncertain RF state unconfirmed in its accessible label', () => {
    withSurface(topologyFixtures['1/single'], snap({ txRisk: 'uncertain' }), (s) => {
      const label = s.state().querySelector('[data-testid="rx-tx-rf-label"]');
      expect(label?.getAttribute('aria-label')).toBe(t('core.rxTx.rf.unconfirmed'));
      expect(label?.getAttribute('aria-label')).not.toContain('?');
    });
  });

  it('keeps the confirmed RF state named by its own text alone', () => {
    withSurface(topologyFixtures['1/single'], snap({ radioTx: 'on' }), (s) => {
      const label = s.state().querySelector('[data-testid="rx-tx-rf-label"]');
      expect(label?.hasAttribute('aria-label')).toBe(false);
    });
  });

  it('associates the blocked reasons with the key action for screen readers', () => {
    withSurface(topologyFixtures['1/ab'], IDLE_RX, (s) => {
      const describedBy = s.key().getAttribute('aria-describedby');
      expect(describedBy).toBeTruthy();
      expect(target.querySelector(`#${describedBy}`)).not.toBeNull();
    });
  });

  it('keeps an unknown RF refusal accessible without showing a passive reason row', () => {
    withSurface(topologyFixtures['1/single'], snap({ fresh: false, radioTx: 'unknown' }), (s) => {
      const describedBy = s.key().getAttribute('aria-describedby');
      const description = target.querySelector<HTMLElement>(`#${describedBy}`);
      expect(s.key().disabled).toBe(true);
      expect(s.reasons()).not.toContain('rf-state-unknown');
      expect(description?.classList.contains('sr-only')).toBe(true);
      expect(description?.textContent?.trim()).toContain(blockedLabel('rf-state-unknown'));
    });
  });
});

/* ── MOR-1474: operator-legible wording for the unknown-target line and the
   blocked-reason list — pinned against the contract-speak regression the
   MOR-1448 wording fix already removed one surface over. Every reason code
   is pinned to its catalog key (not just today's rendered text), so a
   future edit that silently reintroduces a raw enum word or an interpolated
   status fails a test by name. ────────────────────────────────────────── */

describe('MOR-1474 — unknown TX target names the reason through the catalog', () => {
  it.each([
    ['not-observed', 'core.rxTx.target.reason.notObserved'],
    ['stale', 'core.rxTx.target.reason.stale'],
    ['unsupported', 'core.rxTx.target.reason.unsupported'],
    ['contradiction', 'core.rxTx.target.reason.contradiction'],
  ] as const)('reason %s maps to catalog key %s', (reason, key) => {
    expect(targetUnknownMessage(reason)).toBe(
      t('core.rxTx.target.unknown', { reason: t(key) }),
    );
  });

  it('renders the composed catalog message for the fixture\'s own not-observed reason', () => {
    withSurface(topologyFixtures['1/ab'], IDLE_RX, () => {
      const t2 = target.querySelector('[data-testid="rx-tx-target"]') as HTMLElement;
      expect(t2.dataset.reason).toBe('not-observed');
      expect(t2.textContent?.trim()).toBe(targetUnknownMessage('not-observed'));
    });
  });

  it('never leaks the raw reason enum word as a bare, untranslated fragment', () => {
    // Kill-mutation: interpolating `reason` (the enum value itself) straight
    // into `core.rxTx.target.unknown` instead of resolving it through
    // `TARGET_REASON_KEY` first — the exact MOR-1448 F4 class of defect.
    for (const reason of ['not-observed', 'stale', 'unsupported', 'contradiction'] as const) {
      expect(targetUnknownMessage(reason)).not.toContain(reason);
    }
  });

  // R1 (verifier round 1): 'TX target unknown' is the exact phrase
  // BandSurface.test.ts's own CONTRACT_SPEAK list (lines 301-304) already
  // bans as contract-speak — 'target' is not a faceplate/glossary term, so
  // it must localize, and the bare compound read as jargon on this surface
  // for the same reason it would on BandSurface. Mirrors that guard here.
  it('never renders the contract-speak "TX target unknown" / bare "TX target" phrasing', () => {
    for (const reason of ['not-observed', 'stale', 'unsupported', 'contradiction'] as const) {
      const text = targetUnknownMessage(reason);
      expect(text).not.toContain('TX target unknown');
      expect(text).not.toContain('TX target');
    }
  });
});

/* ── MOR-2231 — the TX controls wear the shared `control-button.css`
   hardware-button vocabulary. These are pins on the CLASSES and `data-*`
   attributes only: every gate, handler and aria attribute above is unchanged
   and still covered by its own test. ─────────────────────────────────────── */

describe('MOR-2231 — TX controls carry the shared control-button vocabulary', () => {
  it('presents Standard RX status and large PTT without gating the separate unkey action', () => {
    const handlers = inertHandlers();
    const s = render(topologyFixtures['1/single'], IDLE_RX, handlers, true);
    try {
      expect(s.root().classList.contains('standard')).toBe(true);
      expect(s.state().hidden).toBe(false);
      expect(s.state().textContent).toContain('RX');
      expect(s.key().textContent?.trim()).toBe('PTT');
      expect(s.key().getAttribute('aria-label')).toBe('Key transmitter');
      expect(s.unkey().textContent?.trim()).toBe('UNKEY');
      expect(s.unkey().disabled).toBe(false);
      s.unkey().click();
      expect(handlers.onRequestUnkey).toHaveBeenCalledTimes(1);
      expect(handlers.onRequestKey).not.toHaveBeenCalled();
    } finally { s.dispose(); }
  });

  it('the key action is a hardware-surface pill with a red dot indicator', () => {
    // Kill-mutation: drop any one of the class/attribute applications on
    // `.rx-tx-key`. Without `v2-control-button` the element inherits no
    // button face at all; without `data-surface`/`data-indicator-*` the
    // hardware gradient and the keyed dot never paint.
    withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
      const key = s.key();
      expect(key.classList.contains('rx-tx-key')).toBe(true);
      expect(key.classList.contains('v2-control-button')).toBe(true);
      expect(key.classList.contains('v2-control-button--pill')).toBe(true);
      expect(key.dataset.surface).toBe('hardware');
      expect(key.dataset.indicatorStyle).toBe('dot');
      expect(key.dataset.indicatorColor).toBe('red');
    });
  });

  it('the key action\'s data-active tracks the authority, exactly as aria-pressed does', () => {
    // Kill-mutation: hard-code `data-active="false"` (or drop it). The dot
    // lighting up IS the keyed signal on a hardware surface, so a static
    // value would show an idle button while the transmitter is keyed.
    for (const [tx, expected] of [
      [IDLE_RX, 'false'],
      [snap({ phase: 'key-confirm-pending', txRisk: 'uncertain' }), 'true'],
      [snap({ phase: 'active', txRisk: 'confirmed-on', radioTx: 'on' }), 'true'],
    ] as const) {
      withSurface(topologyFixtures['1/single'], tx, (s) => {
        expect(s.key().dataset.active).toBe(expected);
        expect(s.key().getAttribute('aria-pressed')).toBe(expected);
      });
    }
  });

  it('the unkey action is a hardware-surface pill too, and stays ungated', () => {
    // Kill-mutation: drop the classes from `.rx-tx-unkey`, leaving one styled
    // and one unstyled button side by side in the same actions row.
    withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
      const unkey = s.unkey();
      expect(unkey.classList.contains('v2-control-button')).toBe(true);
      expect(unkey.classList.contains('v2-control-button--pill')).toBe(true);
      expect(unkey.dataset.surface).toBe('hardware');
      // The styling must not have introduced a gate (section 2's own doctrine).
      expect(unkey.disabled).toBe(false);
      expect(unkey.hasAttribute('aria-disabled')).toBe(false);
    });
  });

  it.each([
    [IDLE_RX, 'receiving', 'muted', 'false', ''],
    [snap({ radioTx: 'on' }), 'transmitting', 'red', 'true', 'TX'],
    [snap({ txRisk: 'uncertain' }), 'uncertain', 'amber', 'true', 'TX'],
    [snap({ radioTx: 'unknown' }), 'unknown', 'muted', 'false', ''],
  ] as const)('the RF badge paints %#: %s as a %s indicator', (tx, rf, color, active, text) => {
    withSurface(topologyFixtures['1/single'], tx, (s) => {
      expect(s.state().dataset.rf).toBe(rf);
      const label = s.state().querySelector('[data-testid="rx-tx-rf-label"]') as HTMLElement;
      expect(label.classList.contains('v2-status-indicator')).toBe(true);
      expect(label.dataset.color).toBe(color);
      expect(label.dataset.active).toBe(active);
      expect(label.textContent?.trim()).toBe(text);
    });
  });
});

describe('MOR-1474 — every key-blocked reason resolves to operator-legible copy', () => {
  // MOR-5396: the two `tx-permit-*` codes stay in the VOCABULARY (the
  // mapping below) but the shared predicate can no longer return them, so
  // they are not in the "can return" set.
  const ALL_CODES: readonly KeyBlockedReason[] = [
    'tx-target-unknown', 'tx-fault', 'tx-busy', 'radio-transmitting', 'rf-state-unknown',
  ];

  it.each([
    ['tx-target-unknown', 'core.band.tx.reason.targetUnknown'],
    ['tx-permit-denied', 'core.band.tx.reason.outOfBand'],
    ['tx-permit-unknown', 'core.rxTx.blocked.permitUnknown'],
    ['tx-fault', 'core.rxTx.blocked.fault'],
    ['tx-busy', 'core.rxTx.blocked.busy'],
    ['radio-transmitting', 'core.rxTx.blocked.radioTransmitting'],
    ['rf-state-unknown', 'core.rxTx.blocked.rfStateUnknown'],
  ] as const)('code %s maps to catalog key %s', (code, key) => {
    expect(blockedLabel(code)).toBe(t(key));
  });

  it('has a mapping for every KeyBlockedReason the shared predicate can return', () => {
    for (const code of ALL_CODES) expect(blockedLabel(code)).not.toBe('');
  });

  it('renders the catalog-resolved text on the real blocked-reasons list', () => {
    withSurface(topologyFixtures['1/single'], snap({ radioTx: 'on' }), (s) => {
      const li = target.querySelector('[data-testid="rx-tx-blocked"] [data-reason="radio-transmitting"]');
      expect(li?.textContent?.trim()).toBe(blockedLabel('radio-transmitting'));
      expect(s.reasons()).toContain('radio-transmitting');
    });
  });
});

/* ── MOR-2705 — the view-model `disabledReasons` list (the `viewBlocked`
   items) renders plain catalog sentences, never the raw `field: code` pair.
   The `data-reason`/`data-field` machine attributes stay. ─────────────── */

describe('MOR-2705 — a view-model disabled reason reads as a sentence, not a field: code pair', () => {
  const VIEW_BLOCKED_CASES: readonly (readonly [DisabledReason['code'], string])[] = [
    ['out-of-band', 'core.band.tx.reason.outOfBand'],
    ['tx-target-unknown', 'core.band.tx.reason.targetUnknown'],
    ['capability-unavailable', 'core.band.tx.reason.rangesNotConfigured'],
    ['field-not-observed', 'core.disabledReason.unobserved'],
    ['mutually-exclusive-control', 'core.disabledReason.mutuallyExclusiveControl'],
    ['receiver-lacks-control', 'core.disabledReason.receiverLacksControl'],
  ];
  it.each(VIEW_BLOCKED_CASES)('view-model code %s maps to catalog key %s', (code, key) => {
    for (const field of ['txTarget', 'txPermit']) {
      expect(viewBlockedLabel({ field, code })).toBe(t(key));
    }
  });

  it('renders the sentence on the real blocked-reasons list item', () => {
    // The 1/ab fixture carries { field: 'txTarget', code: 'field-not-observed' }.
    withSurface(topologyFixtures['1/ab'], IDLE_RX, (s) => {
      const li = target.querySelector('[data-testid="rx-tx-blocked"] [data-field="txTarget"]');
      expect(li?.textContent?.trim()).toBe(viewBlockedLabel({ field: 'txTarget', code: 'field-not-observed' }));
      expect(li?.textContent).not.toContain('txTarget: field-not-observed');
      expect(s.reasons()).toContain('field-not-observed');
    });
  });

  it('describes the key action with the same sentences, never a raw pair', () => {
    withSurface(topologyFixtures['1/ab'], IDLE_RX, (s) => {
      const describedBy = s.key().getAttribute('aria-describedby');
      const description = target.querySelector<HTMLElement>(`#${describedBy}`);
      expect(description?.textContent).not.toContain('txTarget: field-not-observed');
      expect(description?.textContent).toContain(viewBlockedLabel({ field: 'txTarget', code: 'field-not-observed' }));
    });
  });
});

// ── MOR-5766: the stop leaves on the pointer's way down ─────────────────────
//
// The UNKEY press rule, pinned against the real button with real pointer
// events: one stop per press whatever happens to the element afterwards, one
// stop per keyboard/click() press, none for a foreign press or a secondary
// button. The stop count below IS the `onRequestUnkey` call count.
describe('unkey press rule (MOR-5766)', () => {
  const down = (el: Element, init: PointerEventInit = {}) => {
    el.dispatchEvent(new PointerEvent('pointerdown', {
      bubbles: true, button: 0, pointerId: 1, ...init,
    }));
    flushSync();
  };
  const upOn = (el: Element | Document, init: PointerEventInit = {}) => {
    el.dispatchEvent(new PointerEvent('pointerup', {
      bubbles: true, button: 0, pointerId: 1, ...init,
    }));
    flushSync();
  };
  /** The activation click the browser fires for a tap, Enter, or Space. */
  const activate = (el: HTMLElement) => { el.click(); flushSync(); };
  /** A real pointer-caused click: taps and mouse clicks carry detail > 0. */
  const pointerClick = (el: HTMLElement) => {
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, button: 0, detail: 1 }));
    flushSync();
  };
  const keyPress = (el: HTMLElement, key: string) => {
    // jsdom fires no activation click for keys; the click below is the one
    // the browser produces (on key down for Enter, on key up for Space).
    el.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true }));
    el.dispatchEvent(new KeyboardEvent('keyup', { key, bubbles: true }));
    activate(el);
  };
  const freshHandlers = () => ({ onRequestKey: vi.fn(), onRequestUnkey: vi.fn() });

  it('press and release: one stop', () => {
    const handlers = freshHandlers();
    withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
      down(s.unkey());
      expect(handlers.onRequestUnkey).toHaveBeenCalledTimes(1);
      upOn(s.unkey());
      // The release is a real pointer click (detail > 0), not a keyboard
      // activation: the stop already left on the way down, so it adds none.
      pointerClick(s.unkey());
      expect(handlers.onRequestUnkey).toHaveBeenCalledTimes(1);
    }, handlers);
  });

  it('press, element removed, release elsewhere: one stop', () => {
    const handlers = freshHandlers();
    const s = render(topologyFixtures['1/single'], IDLE_RX, handlers);
    try {
      down(s.unkey());
      expect(handlers.onRequestUnkey).toHaveBeenCalledTimes(1);
    } finally {
      s.dispose();
    }
    upOn(document);
    expect(handlers.onRequestUnkey).toHaveBeenCalledTimes(1);
  });

  it.each(['Enter', ' '] as const)('%s: one stop', (key) => {
    const handlers = freshHandlers();
    withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
      keyPress(s.unkey(), key);
      expect(handlers.onRequestUnkey).toHaveBeenCalledTimes(1);
    }, handlers);
  });

  it('click(): one stop', () => {
    const handlers = freshHandlers();
    withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
      activate(s.unkey());
      expect(handlers.onRequestUnkey).toHaveBeenCalledTimes(1);
    }, handlers);
  });

  it('pointer down on the key, up and click on UNKEY: no stop', () => {
    const handlers = freshHandlers();
    withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
      down(s.key());
      upOn(s.unkey());
      // The browser delivers a real pointer click (detail > 0) to the
      // element under the lifted finger.
      pointerClick(s.unkey());
      expect(handlers.onRequestUnkey).not.toHaveBeenCalled();
    }, handlers);
  });

  it('press, drag off, then Enter: two stops in all', () => {
    const handlers = freshHandlers();
    withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
      down(s.unkey());
      expect(handlers.onRequestUnkey).toHaveBeenCalledTimes(1);
      upOn(document.body);
      keyPress(s.unkey(), 'Enter');
      expect(handlers.onRequestUnkey).toHaveBeenCalledTimes(2);
    }, handlers);
  });

  it('secondary mouse button: no stop', () => {
    const handlers = freshHandlers();
    withSurface(topologyFixtures['1/single'], IDLE_RX, (s) => {
      down(s.unkey(), { button: 2, pointerId: 2 });
      upOn(s.unkey(), { button: 2, pointerId: 2 });
      s.unkey().dispatchEvent(new MouseEvent('click', { bubbles: true, button: 2 }));
      flushSync();
      expect(handlers.onRequestUnkey).not.toHaveBeenCalled();
    }, handlers);
  });
});
