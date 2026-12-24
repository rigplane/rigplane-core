/**
 * MOR-1265 — the semantic TX-auxiliary surface (vocabulary slice 1B).
 *
 * SAFETY-CRITICAL. This surface carries ATU **TUNE**, which emits a carrier:
 * it is a transmit-causing action, not a settings control. Every test below
 * names the mutation it kills, because the failure modes are operational:
 *   (a) TUNE reachable while the server TX projection reports a blocked key intent
 *       (MOR-1262 §2 slice 1 safety note i);
 *   (b) VOX armed on a field this radio never reported (safety note ii);
 *   (c) this surface growing a key/unkey control and becoming a SECOND TX
 *       authority (safety note iii) — exactly one `<RxTxSurface>` keys.
 *
 * The TUNE gate is the SHARED `keyBlockedReasons` predicate from
 * `rx-tx-surface.ts` — the same function, on the same authority snapshot, that
 * gates `RxTxSurface`'s key button. Not a copy: a copy could disagree.
 */
import { readFileSync } from 'node:fs';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
// @ts-expect-error -- Svelte does not publish types for its reactive test harness.
import { proxy } from 'svelte/internal/client';
import TxAuxSurface, {
  TX_AUX_LEVELS, TX_AUX_TOGGLES,
  type TxAuxLevelField, type TxAuxToggleField,
} from '../TxAuxSurface.svelte';
import TxAuxScalarHostFixture from './fixtures/TxAuxScalarHostFixture.svelte';
import { topologyFixtures, withTxAux } from '../fixtures/topologies';
import type { Availability, RadioViewModel, TxAuxViewModel } from '../radio-view-model';
import { blockedLabel, keyBlockedReasons, type TxAuthoritySnapshot } from '../rx-tx-surface';
import type { CommandScalarFeedback } from '../../primitives/scalar/continuous-scalar.svelte';

const IDLE_RX: TxAuthoritySnapshot = {
  phase: 'idle', intent: null, radioTx: 'off', txRisk: 'none', fault: null,
};
const snap = (over: Partial<TxAuthoritySnapshot> = {}): TxAuthoritySnapshot => ({ ...IDLE_RX, ...over });

/** `1/single` is the fixture whose permit is 'allowed' AND txTarget known. */
const base = (): RadioViewModel => withTxAux(topologyFixtures['1/single']);

type AnyField = keyof TxAuxViewModel;
const ALL_FIELDS: readonly AnyField[] = [
  ...TX_AUX_TOGGLES.map(([f]) => f), ...TX_AUX_LEVELS.map(([f]) => f),
] as readonly AnyField[];

/** Re-shape ONE txAux field of an otherwise fully-available fixture. */
function withField(
  view: RadioViewModel, field: AnyField,
  over: { availability?: Availability; unknown?: boolean },
): RadioViewModel {
  const txAux = view.txAux!;
  const current = txAux[field];
  return {
    ...view,
    txAux: {
      ...txAux,
      [field]: {
        reading: over.unknown ? { status: 'unknown' } : current.reading,
        availability: over.availability ?? current.availability,
      },
    } as TxAuxViewModel,
  };
}

let target: HTMLDivElement;
beforeEach(() => { target = document.createElement('div'); document.body.appendChild(target); });
afterEach(() => { target.remove(); });

type Handlers = {
  onToggle?: (field: TxAuxToggleField) => void;
  onLevelChange?: (field: TxAuxLevelField, value: number) => void;
  onAtuTune?: () => void;
  levelFeedback?: TxAuxFeedbackRecord;
};

const FEEDBACK_LEVELS = [
  ['micGain', 'mic-gain', 128, 'Mic gain'], ['driveGain', 'drive-gain', 128, 'Drive gain'],
  ['voxGain', 'vox-gain', 50, 'VOX gain'], ['antiVoxGain', 'anti-vox-gain', 30, 'Anti-VOX'],
  ['voxDelay', 'vox-delay', 20, 'VOX delay'], ['compressorLevel', 'compressor-level', 10, 'COMP level'],
  ['monitorLevel', 'monitor-level', 128, 'MON level'],
] as const;
type FeedbackLevelField = (typeof FEEDBACK_LEVELS)[number][0];
type TxAuxFeedbackRecord = Readonly<Record<FeedbackLevelField, Readonly<CommandScalarFeedback>>>;
const feedback = (
  control: string, confirmed: number, phase: CommandScalarFeedback['phase'] = 'idle',
  over: Partial<CommandScalarFeedback> = {},
): Readonly<CommandScalarFeedback> => Object.freeze({
  confirmed, target: null, requestedTarget: null, phase,
  busy: ['submitted', 'queued', 'dispatched', 'awaiting-confirmation'].includes(phase),
  availability: 'available', outcome: null, lifecycleId: null, transitionId: null,
  providerGeneration: 1, sessionEpoch: 1,
  scope: Object.freeze({ control, receiver: 0 as const }),
  repeatPolicy: 'latest-target-wins', ...over,
});
const feedbackRecord = (
  replace: Partial<Record<FeedbackLevelField, Readonly<CommandScalarFeedback>>> = {},
): TxAuxFeedbackRecord => Object.fromEntries(FEEDBACK_LEVELS.map(([field, control, value]) => [
  field, replace[field] ?? feedback(control, value),
])) as unknown as TxAuxFeedbackRecord;

function render(view: RadioViewModel, tx: TxAuthoritySnapshot, handlers: Handlers = {}) {
  const component = mount(TxAuxScalarHostFixture, {
    target, props: { view, tx, presentation: 'grouped', ...handlers },
  });
  flushSync();
  const q = <T extends HTMLElement>(sel: string) => target.querySelector(sel) as T | null;
  return {
    dispose: () => unmount(component),
    root: () => q('[data-testid="tx-aux-surface"]'),
    control: (field: string) => q<HTMLElement>(`[data-testid="tx-aux-${field}"]`),
    input: (field: string) => q<HTMLElement>(`[data-testid="tx-aux-${field}"] [role="slider"]`),
    tune: () => q<HTMLButtonElement>('[data-testid="tx-aux-atu-tune"]'),
    tuneReasons: () => [...target.querySelectorAll('[data-testid="tx-aux-tune-blocked"] [data-reason]')]
      .map((el) => el.getAttribute('data-reason')),
  };
}

function withSurface(
  view: RadioViewModel, tx: TxAuthoritySnapshot,
  fn: (s: ReturnType<typeof render>) => void, handlers: Handlers = {},
): void {
  const s = render(view, tx, handlers);
  try { fn(s); } finally { s.dispose(); }
}

function renderReactiveFeedback(initial: TxAuxFeedbackRecord = feedbackRecord()) {
  const onLevelChange = vi.fn();
  const props = proxy({
    view: base(), tx: snap(), presentation: 'grouped' as 'grouped' | 'independent',
    onLevelChange, levelFeedback: initial,
  });
  const component = mount(TxAuxScalarHostFixture, {
    target, props,
  });
  flushSync();
  const row = (field: FeedbackLevelField) => target.querySelector<HTMLElement>(
    `[data-testid="tx-aux-${field}"]`,
  )!;
  const input = (field: FeedbackLevelField) => row(field).querySelector<HTMLElement>('[role="slider"]')!;
  return { dispose: () => unmount(component), row, input, onLevelChange, props };
}

/** `disabled` for a button, or `aria-disabled` for a scalar renderer. */
function isDisabled(s: ReturnType<typeof render>, field: string): boolean {
  const el = s.control(field)!;
  if (el instanceof HTMLButtonElement) return el.disabled;
  return s.input(field)!.getAttribute('aria-disabled') === 'true';
}

// ── 1. Structural gating: absent, never a disabled promise ─────────────────

describe('structural availability decides whether a control EXISTS', () => {
  // MUTATION KILLED: rendering a structurally-absent control as merely
  // disabled. "This radio has no VOX" and "VOX is unreadable right now" are
  // different claims, and the MOR-977/1256 doctrine renders them differently.
  it.each(ALL_FIELDS)('renders no control at all for a structurally absent "%s"', (field) => {
    const view = withField(base(), field, {
      availability: { structural: false, operational: false },
    });
    withSurface(view, snap(), (s) => {
      expect(s.control(field)).toBeNull();
      expect(s.root()).not.toBeNull();
    });
  });

  it.each(ALL_FIELDS)('renders an enabled control for a fully available "%s"', (field) => {
    withSurface(base(), snap(), (s) => {
      expect(s.control(field)).not.toBeNull();
      expect(isDisabled(s, field)).toBe(false);
    });
  });

  // MUTATION KILLED: dropping the whole-group guard. The surface must refuse
  // to render for a view model with no txAux facts rather than invent twelve
  // all-unknown controls (the MOR-1244 N3 fail-closed polarity).
  it('renders nothing for a view model carrying no txAux group', () => {
    const view = { ...topologyFixtures['1/single'] };
    withSurface(view as RadioViewModel, snap(), (s) => {
      expect(s.root()).toBeNull();
      expect(target.querySelectorAll('button')).toHaveLength(0);
    });
  });
});

// ── 2. Operational gating: present, disabled, with a reason ────────────────

describe('operational availability decides whether a control is USABLE', () => {
  // MUTATION KILLED: collapsing the two levels into one, so an operationally
  // degraded control either vanishes (losing the structural claim) or stays
  // live (acting on a value the radio never confirmed).
  it.each(ALL_FIELDS)('keeps "%s" present but disabled when only operationally unavailable', (field) => {
    const view = withField(base(), field, {
      availability: { structural: true, operational: false },
    });
    withSurface(view, snap(), (s) => {
      expect(s.control(field)).not.toBeNull();
      expect(isDisabled(s, field)).toBe(true);
      expect(s.control(field)!.dataset.disabledReason).toBe('field-not-observed');
    });
  });

  // MUTATION KILLED: enabling a control whose reading is `unknown`. Every
  // toggle computes its next value from the CURRENT one, so acting on an
  // unobserved field flips it to a guess — fail closed instead.
  it.each(ALL_FIELDS)('never enables "%s" on an unobserved reading', (field) => {
    const view = withField(base(), field, { unknown: true });
    withSurface(view, snap(), (s) => {
      expect(s.control(field)).not.toBeNull();
      expect(isDisabled(s, field)).toBe(true);
      expect(s.control(field)!.dataset.disabledReason).toBe('field-not-observed');
    });
  });

  it('shows no disabled reason on a control that is actually usable', () => {
    withSurface(base(), snap(), (s) => {
      for (const field of ALL_FIELDS) {
        expect(s.control(field)!.dataset.disabledReason).toBeUndefined();
      }
    });
  });
});

// ── 2b. MOR-1422: the disabled reason is legible, not just a data hook ─────

describe('the disabled reason is exposed on hover and to screen readers (MOR-1422)', () => {
  /** Resolves a control's `aria-describedby` target and returns ITS text —
   *  the id alone would only prove wiring, not that a screen reader has
   *  something to actually read. */
  function describedText(el: HTMLElement): string | null {
    const id = el.getAttribute('aria-describedby');
    if (!id) return null;
    return target.querySelector(`#${id}`)?.textContent ?? null;
  }

  it('puts "Not yet observed" on title and aria-describedby for an unobserved toggle', () => {
    const view = withField(base(), 'vox', { availability: { structural: true, operational: false } });
    withSurface(view, snap(), (s) => {
      const control = s.control('vox')!;
      expect(control.title.split('\n')[1]).toBe('Not yet observed');
      expect(describedText(control)).toBe('Not yet observed');
    });
  });

  it('puts "Not yet observed" on title and aria-describedby for an unobserved level input', () => {
    const view = withField(base(), 'rfPower', { availability: { structural: true, operational: false } });
    withSurface(view, snap(), (s) => {
      const input = s.input('rfPower')!;
      expect(s.control('rfPower')!.title.split('\n')[1]).toBe('Not yet observed');
      expect(describedText(input)).toBe('Not yet observed');
    });
  });

  it('carries no reason text on hover or for screen readers once a control is usable', () => {
    withSurface(base(), snap(), (s) => {
      const control = s.control('vox')!;
      expect(control.title).not.toContain('\n');
      expect(control.hasAttribute('aria-describedby')).toBe(false);
    });
  });

  // MOR-1481 rework (R2). The gap this witness closes: `reasonTextOf` used to
  // be a bare `disabledReasonText(f.availability)` call, which only reads
  // `availability` (structural/operational) and has no view of
  // `reading.status` — while `disabled` on every control gates on `usable(f)`,
  // which DOES include `reading.status`. A field with availability fully
  // declared but an unobserved reading was therefore rendered disabled with
  // NO title and NO aria-describedby, for EVERY ONE of the twelve fields on
  // this surface (TUNE was merely the first instance caught on the live
  // bench; the fix had to move into the shared `reasonTextOf`/`reasonIdOf`
  // helpers so all twelve stop sharing the defect, not just ATU).
  it.each(ALL_FIELDS)(
    'puts "Not yet observed" on title and aria-describedby for "%s" when only its READING is unobserved',
    (field) => {
      const view = withField(base(), field, { unknown: true });
      withSurface(view, snap(), (s) => {
        // Toggles carry title/aria-describedby on the <button> itself; level
        // fields carry it on the <input> inside the <label> (same split
        // `isDisabled` above already draws).
        const control = s.control(field)!;
        const el = control instanceof HTMLButtonElement ? control : s.input(field)!;
        expect((control.title || el.title).split('\n')[1], field).toBe('Not yet observed');
        expect(describedText(el), field).toBe('Not yet observed');
      });
    },
  );
});

// ── 3. VOX — safety note (ii), arming voice keying ─────────────────────────

describe('VOX arming obeys the two-level gate (safety note ii)', () => {
  it('is ABSENT on a radio without the VOX capability', () => {
    const view = withField(base(), 'vox', { availability: { structural: false, operational: false } });
    withSurface(view, snap(), (s) => expect(s.control('vox')).toBeNull());
  });

  it('is present-and-disabled while structurally present but unreadable', () => {
    const view = withField(base(), 'vox', { availability: { structural: true, operational: false } });
    withSurface(view, snap(), (s) => {
      expect(s.control('vox')!.dataset.disabledReason).toBe('field-not-observed');
      expect(isDisabled(s, 'vox')).toBe(true);
    });
  });

  // MUTATION KILLED: arming VOX from a click on an unobserved field. A VOX
  // toggle computes `!current`; with `current` unknown the "on" it sends is a
  // coin flip that arms voice keying.
  it('emits no intent when clicked on an unobserved reading', () => {
    const onToggle = vi.fn();
    const view = withField(base(), 'vox', { unknown: true });
    withSurface(view, snap(), (s) => {
      (s.control('vox') as HTMLButtonElement).click();
      flushSync();
      expect(onToggle).not.toHaveBeenCalled();
    }, { onToggle });
  });

  it('emits the toggle intent for its own field when usable', () => {
    const onToggle = vi.fn();
    withSurface(base(), snap(), (s) => {
      (s.control('vox') as HTMLButtonElement).click();
      flushSync();
      expect(onToggle).toHaveBeenCalledExactlyOnceWith('vox');
    }, { onToggle });
  });

  // MUTATION KILLED: sharing one disabled state across vox/voxGain/
  // antiVoxGain/voxDelay (the MOR-1244 handoff note: they share a structural
  // capability but each carries its OWN operational gate).
  it('does not collapse voxGain/antiVoxGain/voxDelay into the vox toggle state', () => {
    const view = withField(base(), 'voxGain', { availability: { structural: true, operational: false } });
    withSurface(view, snap(), (s) => {
      expect(isDisabled(s, 'voxGain')).toBe(true);
      expect(isDisabled(s, 'vox')).toBe(false);
      expect(isDisabled(s, 'antiVoxGain')).toBe(false);
      expect(isDisabled(s, 'voxDelay')).toBe(false);
    });
  });
});

// ── 4. ATU TUNE — safety note (i), a transmit-causing action ───────────────

/** MOR-6189: the ONE key rule — TUNE is a key-class control reading the same
 *  rule, so only these server projections still block it: a held
 *  transmission of ours, or a radio that reports transmit. (The band table
 *  is not one of them any more — MOR-5396.) */
const BLOCKING: readonly (readonly [string, Partial<TxAuthoritySnapshot>])[] = [
  ['a lease is in progress', { phase: 'key-confirm-pending' }],
  ['the radio is already transmitting', { radioTx: 'on' }],
  ['TX risk is confirmed-on', { txRisk: 'confirmed-on' }],
];
/** MOR-6189: an owed or unconfirmed release — and any latched fault or RF
 *  doubt without a held key — never blocks a key-class control: the server
 *  admits the next key in all of these states. */
const ADMITTED: readonly (readonly [string, Partial<TxAuthoritySnapshot>])[] = [
  ['a fault is latched', { fault: 'on-timeout' }],
  ['the RF state is unknown', { radioTx: 'unknown' }],
  ['TX risk is uncertain', { txRisk: 'uncertain' }],
];
const visibleTuneReasons = (view: RadioViewModel, tx: TxAuthoritySnapshot) =>
  keyBlockedReasons(view, tx).filter((code) => code !== 'rf-state-unknown');

describe('ATU TUNE is gated by the server TX projection, exactly like the key intent', () => {
  it('offers TUNE when the authority is idle and the permit allows', () => {
    withSurface(base(), snap(), (s) => {
      expect(s.tune()).not.toBeNull();
      expect(s.tune()!.disabled).toBe(false);
      expect(s.tuneReasons()).toEqual([]);
    });
  });

  // The shared predicate still gates TUNE. Its passive list omits only RF
  // unknown so observation churn cannot move the surrounding layout.
  it.each(BLOCKING)('disables TUNE while %s', (_label, over) => {
    const view = base();
    const tx = snap(over);
    expect(keyBlockedReasons(view, tx).length).toBeGreaterThan(0);
    withSurface(view, tx, (s) => {
      expect(s.tune()!.disabled).toBe(true);
      expect(s.tuneReasons()).toEqual(visibleTuneReasons(view, tx));
    });
  });

  // MOR-6189: the counterpart — these projections admit the next key, so
  // TUNE stays live and fires. Kill-mutation: a fault/RF-doubt clause back
  // in `keyBlockedReasons` (the pre-MOR-6189 `tx-fault` /
  // `rf-state-unknown` rows).
  it.each(ADMITTED)('offers TUNE and emits its intent while %s (MOR-6189)', (_label, over) => {
    const onAtuTune = vi.fn();
    const view = base();
    const tx = snap(over);
    expect(keyBlockedReasons(view, tx)).toEqual([]);
    withSurface(view, tx, (s) => {
      expect(s.tune()!.disabled).toBe(false);
      expect(s.tune()!.title).not.toContain('\n');
      expect(s.tuneReasons()).toEqual([]);
      s.tune()!.click();
      flushSync();
      expect(onAtuTune).toHaveBeenCalledOnce();
    }, { onAtuTune });
  });

  // The view-model half of the same predicate: an unknown TX target with a
  // source still blocks TUNE (`1/ab`). MOR-5396: the band table does not.
  it('disables TUNE on 1/ab, whose TX target is unknown', () => {
    const view = withTxAux(topologyFixtures['1/ab']);
    withSurface(view, snap(), (s) => {
      expect(s.tune()!.disabled).toBe(true);
      expect(s.tuneReasons()).toEqual([...keyBlockedReasons(view, snap())]);
    });
  });

  // MOR-5396 (owner, 2026-12-07: the app does not limit transmit, only the
  // radio does): `2/ab_shared` denies the permit — its TX target sits outside
  // the listed ranges — and TUNE stays offered and live. MUTATION KILLED: a
  // permit clause back in `keyBlockedReasons`, or a local one in the host.
  it('offers TUNE and emits its intent on 2/ab_shared, whose permit is denied', () => {
    const onAtuTune = vi.fn();
    const view = withTxAux(topologyFixtures['2/ab_shared']);
    expect(view.txPermit.status).toBe('denied');
    withSurface(view, snap(), (s) => {
      expect(s.tune()!.disabled).toBe(false);
      expect(s.tuneReasons()).toEqual([]);
      s.tune()!.click();
      flushSync();
      expect(onAtuTune).toHaveBeenCalledOnce();
    }, { onAtuTune });
  });

  // MUTATION KILLED: relying on `disabled` alone. A programmatic click (or a
  // design language that restyles the control into a live element) must not
  // reach the radio either — widget-disabled AND handler-guarded.
  it.each(BLOCKING)('emits no TUNE intent from a forced click while %s', (_label, over) => {
    const onAtuTune = vi.fn();
    withSurface(base(), snap(over), (s) => {
      const tune = s.tune()!;
      tune.disabled = false; // simulate a restyled / programmatically enabled control
      tune.click();
      flushSync();
      expect(onAtuTune).not.toHaveBeenCalled();
    }, { onAtuTune });
  });

  it('emits the TUNE intent when the authority and the permit both allow', () => {
    const onAtuTune = vi.fn();
    withSurface(base(), snap(), (s) => {
      s.tune()!.click();
      flushSync();
      expect(onAtuTune).toHaveBeenCalledOnce();
    }, { onAtuTune });
  });

  // MUTATION KILLED: offering TUNE on a radio with no tuner, or on one whose
  // tuner status was never observed — a carrier fired from a guessed state.
  it('renders no TUNE control at all without a structurally present ATU', () => {
    const view = withField(base(), 'atu', { availability: { structural: false, operational: false } });
    withSurface(view, snap(), (s) => expect(s.tune()).toBeNull());
  });

  it('disables TUNE while the ATU status itself is unobserved', () => {
    const view = withField(base(), 'atu', { unknown: true });
    withSurface(view, snap(), (s) => expect(s.tune()!.disabled).toBe(true));
  });
});

// ── 4b. MOR-1481: TUNE's own disabled reason ────────────────────────────────

describe('TUNE carries its own disabled reason (MOR-1481)', () => {
  /** Resolves EVERY `aria-describedby` target (the attribute may hold more
   *  than one id — the ATU reason and the visible TX-authority list can
   *  both apply, though never in the same test here) and returns the
   *  concatenated text — the id alone would only prove wiring, not that a
   *  screen reader has something to actually read. */
  function describedText(el: HTMLElement): string | null {
    const ids = el.getAttribute('aria-describedby')?.split(' ').filter(Boolean) ?? [];
    if (ids.length === 0) return null;
    return ids.map((id) => target.querySelector(`#${id}`)?.textContent ?? '').join(' ');
  }

  it('carries no reason text on hover or for screen readers once TUNE is usable', () => {
    withSurface(base(), snap(), (s) => {
      const tune = s.tune()!;
      expect(tune.title).not.toContain('\n');
      expect(tune.hasAttribute('aria-describedby')).toBe(false);
    });
  });

  // The live-bench MOR-1481 report: ATU showed as observed ("ATU: on"), so
  // this is the TX-authority block, not the ATU-unusable one — and TUNE's
  // `title` was `null` regardless of which reason applied.
  it.each(BLOCKING)('puts the TX-authority block reason on TUNE\'s title and aria-describedby while %s', (_label, over) => {
    const view = base();
    const tx = snap(over);
    withSurface(view, tx, (s) => {
      const tune = s.tune()!;
      const expected = keyBlockedReasons(view, tx).map((code) => blockedLabel(code)).join('; ');
      expect(tune.title.split('\n')[1]).toBe(expected);
      expect(describedText(tune)).toBe(expected);
    });
  });

  // MUTATION KILL: joining only the FIRST reason (or dropping the join
  // entirely) instead of every code `keyBlockedReasons` returns.
  it('joins multiple simultaneous TX-authority reasons on TUNE\'s title', () => {
    const view = base();
    const tx = snap({ phase: 'key-confirm-pending', radioTx: 'on' });
    const reasons = keyBlockedReasons(view, tx);
    expect(reasons.length).toBeGreaterThan(1);
    withSurface(view, tx, (s) => {
      expect(s.tune()!.title.split('\n')[1]).toBe(reasons.map((code) => blockedLabel(code)).join('; '));
    });
  });

  // The gap this ticket exists to close: `disabledReasonText` (used
  // elsewhere in this file) only reads `availability`, so a fully-available
  // ATU whose READING just has not arrived yet would otherwise leave
  // `title` empty despite `disabled` being true.
  it('puts "Not yet observed" on TUNE\'s title and aria-describedby when the ATU reading itself is unobserved, even with availability fully declared', () => {
    const view = withField(base(), 'atu', { unknown: true });
    withSurface(view, snap(), (s) => {
      const tune = s.tune()!;
      expect(tune.title.split('\n')[1]).toBe('Not yet observed');
      expect(describedText(tune)).toBe('Not yet observed');
    });
  });

  // Never both: an unusable ATU reading makes the TX-authority question
  // moot, so its reason wins even while a TX-authority block also applies.
  it('prefers the ATU-unobserved reason over a TX-authority block when both apply', () => {
    const view = withField(base(), 'atu', { unknown: true });
    const tx = snap({ radioTx: 'on' });
    withSurface(view, tx, (s) => {
      expect(s.tune()!.title.split('\n')[1]).toBe('Not yet observed');
    });
  });

  // MOR-1481 rework (R2, finding 4): `aria-describedby` must agree with
  // `title` about how many reasons apply — a screen reader reading a second,
  // TX-authority-block reason the visible title never mentions would
  // contradict the "never both" doctrine above. Both `keyBlockedReasons`
  // (radio transmitting) AND the ATU-unobserved gate apply simultaneously
  // here, so this is the actual "both" case, not a vacuous one.
  it('points aria-describedby at exactly the ATU reason, never both, when a TX-authority block also applies', () => {
    const view = withField(base(), 'atu', { unknown: true });
    const tx = snap({ radioTx: 'on' });
    expect(keyBlockedReasons(view, tx).length).toBeGreaterThan(0);
    withSurface(view, tx, (s) => {
      const tune = s.tune()!;
      const ids = tune.getAttribute('aria-describedby')?.split(' ').filter(Boolean) ?? [];
      expect(ids).toHaveLength(1);
      expect(describedText(tune)).toBe('Not yet observed');
    });
  });
});

// ── 4b-bis. MOR-1350 — the surface itself describes the blocked reasons ─────

describe('the surface exposes TUNE\'s blocked reasons to assistive tech (MOR-1350)', () => {
  /** Resolves EVERY aria-describedby target of the section and returns the
   *  concatenated text — the id alone would only prove wiring, not that a
   *  screen reader has something to actually read. */
  function describedText(el: HTMLElement): string | null {
    const ids = el.getAttribute('aria-describedby')?.split(' ').filter(Boolean) ?? [];
    if (ids.length === 0) return null;
    return ids.map((id) => target.querySelector(`#${id}`)?.textContent ?? '').join(' ');
  }

  // The surface-level half of the DisabledReason doctrine: TUNE's own button
  // carries its reason (section 4b, MOR-1481); the surface section itself
  // must describe the same block to a screen reader landing on the group —
  // mirroring `RxTxSurface`'s aria-describedby pattern — instead of leaving
  // the reasons reachable only as visible `<li data-reason>` list items.
  it('describes the section with the joined blocked reasons while a TX-authority block applies', () => {
    const view = base();
    const tx = snap({ radioTx: 'on' });
    const expected = visibleTuneReasons(view, tx)
      .map((code) => blockedLabel(code)).join('; ');
    expect(expected.length).toBeGreaterThan(0);
    withSurface(view, tx, (s) => {
      expect(describedText(s.root()!)).toBe(expected);
    });
  });

  it('carries no aria-describedby on the section while TUNE is not blocked', () => {
    withSurface(base(), snap(), (s) => {
      expect(s.root()!.hasAttribute('aria-describedby')).toBe(false);
    });
  });

  // MUTATION KILLED: describing the surface from reasons whose visible list
  // never rendered — the description must follow the same structural gate
  // the blocked list follows, or it announces a TUNE the radio cannot have.
  it('carries no aria-describedby when the ATU is structurally absent, even while a block applies', () => {
    const view = withField(base(), 'atu', { availability: { structural: false, operational: false } });
    const tx = snap({ radioTx: 'on' });
    expect(keyBlockedReasons(view, tx).length).toBeGreaterThan(0);
    withSurface(view, tx, (s) => {
      expect(s.root()!.hasAttribute('aria-describedby')).toBe(false);
    });
  });
});

// ── 4b. MOR-2231 — the shared control-button vocabulary ────────────────────
//
// Pins on CLASSES and `data-*` attributes only. Every gate, handler and aria
// attribute the sections above cover is unchanged.

describe('MOR-2231 — the TX-aux buttons carry the shared control-button vocabulary', () => {
  it.each(TX_AUX_TOGGLES.map(([f]) => f))('the "%s" toggle is a compact hardware button with a cyan dot', (field) => {
    // Kill-mutation: drop any one of the class/attribute applications on
    // `.tx-aux-toggle`. Without `v2-control-button` the element inherits no
    // button face; without `data-surface`/`data-indicator-*` the hardware
    // gradient and the on-state dot never paint.
    withSurface(base(), snap(), (s) => {
      const el = s.control(field)!;
      expect(el.classList.contains('tx-aux-toggle')).toBe(true);
      expect(el.classList.contains('v2-control-button')).toBe(true);
      expect(el.classList.contains('v2-control-button--compact')).toBe(true);
      expect(el.dataset.surface).toBe('hardware');
      expect(el.dataset.indicatorStyle).toBe('dot');
      expect(el.dataset.indicatorColor).toBe('cyan');
    });
  });

  it.each(TX_AUX_TOGGLES.map(([f]) => f))('the "%s" toggle\'s data-active restates aria-pressed exactly', (field) => {
    // Kill-mutation: `data-active={usable(...)}`, or a plain boolean cast of
    // the reading. The dot lighting up IS the on-state signal, so it must
    // carry `pressedOf`'s answer — including its ABSENCE on an unobserved
    // reading, where claiming "off" would be a fabricated fact (the same
    // doctrine `pressed-of.ts` exists for).
    withSurface(base(), snap(), (s) => {
      const el = s.control(field)!;
      expect(el.dataset.active).toBe(el.getAttribute('aria-pressed'));
      expect(el.dataset.active).toBeDefined();
    });
    withSurface(withField(base(), field, { unknown: true }), snap(), (s) => {
      const el = s.control(field)!;
      expect(el.hasAttribute('aria-pressed')).toBe(false);
      expect(el.hasAttribute('data-active')).toBe(false);
    });
  });

  it('TUNE is a compact hardware button and stays double-gated', () => {
    // Kill-mutation: drop the classes from `.tx-aux-tune`, leaving the
    // transmit-causing control unstyled beside the styled toggles.
    withSurface(base(), snap(), (s) => {
      const tune = s.tune()!;
      expect(tune.classList.contains('tx-aux-tune')).toBe(true);
      expect(tune.classList.contains('v2-control-button')).toBe(true);
      expect(tune.classList.contains('v2-control-button--compact')).toBe(true);
      expect(tune.dataset.surface).toBe('hardware');
      expect(tune.disabled).toBe(false);
    });
    // The styling must not have loosened the gate (section 3's own doctrine).
    withSurface(base(), snap({ radioTx: 'on' }), (s) => {
      expect(s.tune()!.disabled).toBe(true);
    });
  });
});

// ── 5. Exactly one key path — safety note (iii) ────────────────────────────

describe('this surface is never a second key path (safety note iii)', () => {
  /** Same stripper the presentation-zone source pins use — the assertions
   *  below are about CODE, and the file's own header comment necessarily
   *  names `RxTxSurface` while explaining why it must not appear in it. */
  const withoutComments = (source: string): string => source
    .replace(/<!--[\s\S]*?-->/g, '')
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/^\s*\/\/.*$/gm, '');
  const source = withoutComments([
    readFileSync('src/semantic/TxAuxSurface.svelte', 'utf8'),
    readFileSync('src/semantic/TxAuxFiniteHost.svelte', 'utf8'),
  ].join('\n'));

  // MUTATION KILLED: a TxAuxSurface variant that renders a key/unkey control.
  // This is the named test the 1B brief requires such a variant to fail.
  it('renders no key or unkey control', () => {
    withSurface(base(), snap(), () => {
      expect(target.querySelector('[data-testid="rx-tx-key"]')).toBeNull();
      expect(target.querySelector('[data-testid="rx-tx-unkey"]')).toBeNull();
      for (const el of target.querySelectorAll<HTMLElement>('[data-testid]')) {
        expect(el.dataset.testid?.startsWith('rx-tx')).toBe(false);
      }
      for (const el of target.querySelectorAll<HTMLElement>('button')) {
        expect(el.textContent?.toLowerCase()).not.toMatch(/\bun?key\b/);
      }
    });
  });

  // MUTATION KILLED: importing the TX controller, mounting RxTxSurface, or
  // accepting a key intent here — any of which would make this a second
  // authority that could disagree with the one in `RxTxSurface`.
  it('holds no key intent, no controller import and no RxTxSurface mount', () => {
    expect(source).not.toMatch(/RxTxSurface/);
    expect(source).not.toMatch(/tx-controller/);
    expect(source).not.toMatch(/onRequestKey|onRequestUnkey|requestKey|requestUnkey/);
    expect(source).not.toMatch(/\btx\.(start|release|setIntent|resetFault)\b/);
  });

  // MUTATION KILLED: re-deriving the block predicate in the finite owner. A
  // second copy could disagree with the key button's; the shared import cannot.
  it('imports the block predicate from the shared rx-tx vocabulary', () => {
    expect(source).toMatch(/import\s*\{[^}]*keyBlockedReasons[^}]*\}\s*from\s*'\.\/rx-tx-surface'/);
  });
});

// ── 6. Level intents carry the field and the raw value ─────────────────────

describe('level intents reach the caller with the field and the raw value', () => {
  it.each(TX_AUX_LEVELS)('emits (%s, value) on input', (field, _label, min, max, step, _format) => {
    const onLevelChange = vi.fn();
    withSurface(base(), snap(), (s) => {
      const input = s.input(field)!;
      expect(input.getAttribute('aria-valuemin')).toBe(String(min));
      expect(input.getAttribute('aria-valuemax')).toBe(String(max));
      expect(s.control(field)!.dataset.step).toBe(String(step));
      input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Home', bubbles: true }));
      flushSync();
      expect(onLevelChange).toHaveBeenCalledExactlyOnceWith(field, min);
    }, { onLevelChange });
  });

  // MUTATION KILLED: normalising or rescaling a level on the way out. The
  // MOR-1244 contract carries RAW wire values (v2 units); rescaling here
  // would silently halve someone's RF power.
  it('passes the raw reading straight into the control value', () => {
    withSurface(base(), snap(), (s) => {
      expect(s.input('rfPower')!.getAttribute('aria-valuenow')).toBe('0.8');
      expect(s.input('micGain')!.getAttribute('aria-valuenow')).toBe('128');
      expect(s.input('voxDelay')!.getAttribute('aria-valuenow')).toBe('20');
    });
  });
});

describe('seven TX/VOX levels consume command feedback', () => {
  const describedText = (el: HTMLElement): string | null => {
    const id = el.getAttribute('aria-describedby');
    return id ? target.querySelector(`#${id}`)?.textContent ?? null : null;
  };

  it('declares the adopted ValueControl source feedback-integrated without changing debt inventory', () => {
    const source = readFileSync('src/semantic/TxAuxScalarHost.svelte', 'utf8');
    expect(source.match(/'feedback-policy': 'feedback-integrated'/g)).toHaveLength(1);
    expect(source).toContain('{...feedbackIntegratedControl}');
  });

  it.each(FEEDBACK_LEVELS)('uses canonical %s feedback and preserves its raw renderer value', (
    field, _control, canonical,
  ) => {
    const r = renderReactiveFeedback();
    const input = r.input(field);
    expect(input.getAttribute('aria-valuenow')).toBe(String(canonical));
    expect(input.dataset.commandPhase).toBe('idle');
    expect(input.getAttribute('aria-busy')).toBe('false');
    expect(input.getAttribute('aria-valuetext')).toContain(
      field === 'voxDelay' ? `${(canonical * 0.1).toFixed(1)}s` : `${Math.round(canonical / 255 * 100)}%`,
    );
    const key = field === 'voxDelay' ? 'ArrowLeft' : 'ArrowRight';
    input.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true }));
    flushSync();
    expect(r.onLevelChange).toHaveBeenCalledExactlyOnceWith(
      field, field === 'voxDelay' ? canonical - 1 : canonical + 1,
    );
    r.dispose();
  });

  it.each(FEEDBACK_LEVELS)(
    'keeps supplied unavailable %s evidence unavailable instead of borrowing the view reading', (
      field, control, canonical, label,
    ) => {
    const unavailable = feedback(control, canonical, 'unavailable', {
      confirmed: null, availability: 'unavailable', providerGeneration: 2, sessionEpoch: 2,
    });
    const r = renderReactiveFeedback(feedbackRecord({ [field]: unavailable }));
    expect(r.input(field).getAttribute('aria-disabled')).toBe('true');
    expect(r.input(field).dataset.commandPhase).toBe('unavailable');
    expect(r.row(field).querySelector('[data-canonical-value]')?.textContent).toBe('');
    const status = r.row(field).querySelector<HTMLElement>('[data-command-status]')!;
    expect(status.textContent).toContain('unavailable');
    expect(status.classList).toContain('sr-only');
    expect(r.row(field).title.split('\n')[1]).toBe('Not yet observed');
    expect(describedText(r.input(field))).toBe('Not yet observed');
    expect(r.input(field).getAttribute('aria-valuetext')).toBe(
      `${label}; ${label}: unavailable`,
    );
    expect(r.input(field).getAttribute('aria-valuetext')).not.toContain('?');
    expect(r.input(field).getAttribute('aria-valuenow')).toBeNull();
    const visible = r.row(field).cloneNode(true) as HTMLElement;
    visible.querySelectorAll('.sr-only').forEach((node) => node.remove());
    expect(visible.textContent).not.toContain('unavailable');
    r.input(field).dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    expect(r.onLevelChange).not.toHaveBeenCalled();
    r.dispose();
    },
  );

  it.each(['submitted', 'queued', 'dispatched', 'awaiting-confirmation'] as const)(
    'reports a pending target while %s without replacing canonical truth', (phase) => {
      const pending = feedback('mic-gain', 128, phase, {
        target: 200, requestedTarget: 200, lifecycleId: 'mic-command',
        transitionId: `mic-${phase}`,
      });
      const r = renderReactiveFeedback(feedbackRecord({ micGain: pending }));
      expect(r.input('micGain').getAttribute('aria-valuenow')).toBe('128');
      expect(r.input('micGain').dataset.commandPhase).toBe(phase);
      expect(r.input('micGain').getAttribute('aria-busy')).toBe('true');
      expect(r.input('micGain').getAttribute('aria-valuetext')).toContain('requested 78%');
      expect(r.row('micGain').querySelector('[data-canonical-value]')?.textContent).toContain('50%');
      expect(r.row('micGain').querySelector('[data-command-status]')?.textContent).toContain('78%');
      expect(r.row('micGain').querySelector('[data-command-status]')?.classList).not.toContain('sr-only');
      r.dispose();
    },
  );

  it.each([
    ['confirmed', 200, null], ['failed', 128, 'radio refused'],
    ['timed-out', 128, null], ['cancelled', 128, null], ['superseded', 128, null],
  ] as const)('settles %s visibly on canonical truth', (phase, canonical, error) => {
    const terminal = feedback('mic-gain', canonical, phase, {
      requestedTarget: 200, lifecycleId: 'mic-command', transitionId: `mic-${phase}`,
      outcome: { phase, ...(error === null ? {} : { error }) },
    });
    const r = renderReactiveFeedback(feedbackRecord({ micGain: terminal }));
    expect(r.input('micGain').getAttribute('aria-valuenow')).toBe(String(canonical));
    expect(r.input('micGain').getAttribute('aria-busy')).toBe('false');
    expect(r.row('micGain').querySelector('[data-command-status]')?.textContent).toContain(
      phase.replaceAll('-', ' '),
    );
    expect(r.row('micGain').querySelector('[data-command-status]')?.classList).not.toContain('sr-only');
    if (error !== null) expect(r.row('micGain').textContent).toContain(error);
    if (error !== null) {
      const status = r.row('micGain').querySelector<HTMLElement>('[data-command-status]')!;
      expect(status.textContent).toContain('requested 78%');
      expect(status.textContent).toContain('confirmed 50%');
      expect(status.textContent).toContain(error);
      expect(getComputedStyle(status).overflow).not.toBe('hidden');
    }
    expect(target.querySelectorAll('[data-feedback-lane="micGain"]')).toHaveLength(1);
    r.dispose();
  });

  it.each(FEEDBACK_LEVELS)(
    'announces one %s transition once and resets retained speech on authority replacement', (
      field, control, canonical,
    ) => {
    const requested = field === 'voxDelay' ? 7 : 200;
    const failed = (generation: number, session: number) => feedback(control, canonical, 'failed', {
      requestedTarget: requested, lifecycleId: `${field}-command`, transitionId: `${field}-failed`,
      providerGeneration: generation, sessionEpoch: session,
      outcome: { phase: 'failed', error: 'radio refused' },
    });
    const r = renderReactiveFeedback(feedbackRecord({ [field]: failed(1, 1) }));
    const status = () => target.querySelector<HTMLElement>(`[data-feedback-lane="${field}"]`);
    const first = status()!;
    r.props.presentation = 'independent';
    flushSync();
    expect(status()).toBe(first);
    r.props.levelFeedback = feedbackRecord({ [field]: failed(1, 1) });
    flushSync();
    expect(status()).toBe(first);
    expect(target.querySelectorAll(`[data-feedback-lane="${field}"]`)).toHaveLength(1);
    r.props.levelFeedback = feedbackRecord({ [field]: failed(2, 2) });
    flushSync();
    expect(status()).not.toBe(first);
    expect(status()?.getAttribute('aria-live')).toBe('polite');
    expect(target.querySelectorAll(`[data-feedback-lane="${field}"]`)).toHaveLength(1);
    r.dispose();
    },
  );

  it('retains the named reading compatibility path when feedback is omitted', () => {
    const onLevelChange = vi.fn();
    withSurface(base(), snap(), (s) => {
      expect(s.input('micGain')?.dataset.commandPhase).toBeUndefined();
      expect(s.input('micGain')?.getAttribute('aria-valuenow')).toBe('128');
      s.input('micGain')!.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
      expect(onLevelChange).toHaveBeenCalledExactlyOnceWith('micGain', 129);
    }, { onLevelChange });
  });
});

// ── 7. Readout formatting (MOR-1452) ────────────────────────────────────────

describe('every TX-aux level slider reads back as a percent of its own domain', () => {
  /** Same source-stripper the section-5 safety pins use, redefined locally
   *  since it is a plain module-scope const there, not exported. */
  const source = readFileSync('src/semantic/TxAuxScalarHost.svelte', 'utf8')
    .replace(/<!--[\s\S]*?-->/g, '')
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/^\s*\/\/.*$/gm, '');

  // The mobile/narrow composition regression this pins: RF power read back
  // as the literal `0.5529411764705883` instead of a formatted percent.
  it('formats RF power as a rounded percent (fixture value 0.8 -> "80%")', () => {
    withSurface(base(), snap(), (s) => {
      const output = s.control('rfPower')!.querySelector('output')!;
      expect(output.textContent).toBe('80%');
    });
  });

  // MOR-1452: before this ticket, a raw 0..255 level (mic gain) rendered as
  // the plain wire integer ("128") while RF power (0..1) already read as a
  // percent — two conventions on the same panel. Both now read as a percent
  // of their OWN declared domain: 128 of 0..255 is "50%", not "128".
  it('formats a raw 0..255 level (mic gain) as a percent of its own domain, not the raw wire int', () => {
    withSurface(base(), snap(), (s) => {
      const output = s.control('micGain')!.querySelector('output')!;
      expect(output.textContent).toBe('50%');
    });
  });

  // Every other level field on the surface follows the same one convention —
  // percent of its own declared [min, max], never a bare number regardless
  // of whether the field's native range happens to be 0..255 or 0..1.
  // `voxDelay` is deliberately excluded — see the seconds-unit test below.
  it.each([
    ['driveGain', '50%'],
    ['voxGain', '20%'],
    ['antiVoxGain', '12%'],
    ['compressorLevel', '4%'],
    ['monitorLevel', '50%'],
  ])('formats %s as %s', (field, expected) => {
    withSurface(base(), snap(), (s) => {
      const output = s.control(field)!.querySelector('output')!;
      expect(output.textContent).toBe(expected);
    });
  });

  // MOR-1452 review fix: VOX delay is a DURATION (0.1s raw steps), not a
  // level fraction — a percent-of-domain reading ("100%" for the fixture's
  // 20) hid the actual truth (2.0s) behind a number with no operator
  // meaning. Mirrors `VoxPanel.svelte`'s own `delayDisplay` precedent for
  // this exact field: `${(raw * 0.1).toFixed(1)}s`.
  it('formats VOX delay as seconds, not a percent (fixture value 20 -> "2.0s")', () => {
    withSurface(base(), snap(), (s) => {
      const output = s.control('voxDelay')!.querySelector('output')!;
      expect(output.textContent).toBe('2.0s');
    });
  });

  // MUTATION KILLED: a bare `rawToPercentDisplay` reference (no wrapping) as
  // a TX_AUX_LEVELS format silently reads ITS OWN default args (0, 255)
  // instead of the row's declared [min, max] — invisible for every field
  // that happens to declare exactly 0..255 (every plain level here), wrong
  // the instant a domain doesn't match those defaults. The default format
  // must be built from THIS row's own bound `min`/`max` at the call site
  // (`levelTextOf`), not stored as a per-row literal or a bare reference, so
  // a future domain change flows into the readout automatically instead of
  // silently going stale.
  // MOR-2647: an unread level is an empty slot, never `?`. The box stays,
  // so the first reading cannot shift the row.
  it.each(TX_AUX_LEVELS)('renders an unread %s value as an empty reserved slot', (field, label) => {
    const view = withField(base(), field, { unknown: true });
    withSurface(view, snap(), (s) => {
      const output = s.control(field)!.querySelector('output')!;
      expect(output.textContent).toBe('');
      expect(output.textContent).not.toMatch(/[?—–]|UNKNOWN|unknown|N\/A/);
      expect(s.input(field)!.getAttribute('aria-valuetext')).toBe(label);
    });
  });

  it('reserves the canonical value slot at the widest rendered text', () => {
    const rule = /\.tx-aux-level > output\s*\{([^}]*)\}/.exec(source)?.[1] ?? '';
    expect(rule).toMatch(/display:\s*inline-block/);
    expect(rule).toMatch(/min-width:\s*4ch/);
    expect(rule).toMatch(/font-variant-numeric:\s*tabular-nums/);
  });

  it('builds the default percent format from the row\'s own bound min/max, not a bare rawToPercentDisplay reference', () => {
    expect(source).not.toMatch(/,\s*rawToPercentDisplay\s*[,\]]/);
    expect(source).toMatch(/rawToPercentDisplay\(raw,\s*min,\s*max\)/);
  });
});
