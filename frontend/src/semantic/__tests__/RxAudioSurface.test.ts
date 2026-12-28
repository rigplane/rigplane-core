/**
 * MOR-1279 — the semantic RX-audio surface (vocabulary slice 3B).
 *
 * SAFETY-CRITICAL. Every test below names the mutation it kills, because the
 * failure modes are operational:
 *   (a) the surface touching the audio path — "a view opened the transport on
 *       mount" is the MOR-972 P0 shape, and audio lifetime is App-owned
 *       (MOR-1058);
 *   (b) an unread fact rendered as a fabricated default — slice 3A degraded
 *       AF/focus/split to `unknown` precisely because the shipped v2 path
 *       substitutes 0.5 / 'both' / false; re-substituting HERE erases the
 *       whole honesty gain one layer up;
 *   (c) `live` offered from a capability re-derivation instead of the
 *       `liveAudio` fact;
 *   (d) the AF unit divided twice (0..100 → 0..1 happens exactly once, in the
 *       adapter) — a second divide moves the operator's AF by 100×;
 *   (e) a MOD-input `mismatch` left without a one-click remedy — that is the
 *       recorded "web voice TX = noise/squeal" configuration.
 *
 * Fast-pool-safe by construction (MOR-1272): no `vi.mock`, no `vi.stubGlobal`,
 * no global spy. The load-time/behavioural audio-seam pins live in the
 * isolated-pool wiring file `semantic-rx-audio-wiring.component.test.ts`.
 */
import { readFileSync } from 'node:fs';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { SvelteMap } from 'svelte/reactivity';
import { MOD_INPUT_SOURCES } from '$lib/radio/mod-input';
import { t } from '$lib/i18n';
import {
  FOCUS_CHOICES, LINK_LOST_TEXT, MONITOR_MODES, READINESS_LABEL, SPLIT_CHOICES,
} from '../RxAudioSurface.svelte';
import Fixture from './fixtures/RxAudioInstrumentHostFixture.svelte';
import StatusSeat from './fixtures/RxAudioStatusSeatFixture.svelte';
import { topologyFixtures, withRxAudio } from '../fixtures/topologies';
import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import type {
  AudioFocus, Availability, LiveAudioAvailability, MonitorMode, RadioViewModel, RxAudioField, RxAudioViewModel,
} from '../radio-view-model';
import type { RxAudioAuthorityPublication } from '../rx-audio-instruments';

const SOURCE = readFileSync('src/semantic/RxAudioSurface.svelte', 'utf8');
const FORMAT_LEVEL_SOURCE = readFileSync('src/semantic/format-level.ts', 'utf8');
/** Comments stripped, so the file's own doctrine prose can never be what a
 *  source-scanning test matches. */
const CODE = SOURCE
  .replace(/<!--[\s\S]*?-->/g, '')
  .replace(/\/\*[\s\S]*?\*\//g, '')
  .replace(/^\s*\/\/.*$/gm, '');

const ON: Availability = { structural: true, operational: true };
const OFF: Availability = { structural: false, operational: false };
const DEGRADED: Availability = { structural: true, operational: false };

const base = (): RadioViewModel => withRxAudio(topologyFixtures['1/single']);
/** Re-shape the rxAudio group of an otherwise fully-observed fixture. */
const withRx = (over: Partial<RxAudioViewModel>): RadioViewModel => {
  const view = base();
  return { ...view, rxAudio: { ...view.rxAudio!, ...over } };
};
const unread = <T>(availability: Availability = ON): RxAudioField<T> =>
  ({ reading: { status: 'unknown' }, availability });
const known = <T>(value: T, availability: Availability = ON): RxAudioField<T> =>
  ({ reading: { status: 'known', value }, availability });

let target: HTMLDivElement;
beforeEach(() => { target = document.createElement('div'); document.body.appendChild(target); });
afterEach(() => { target.remove(); });

type Handlers = {
  onMonitorMode?: (mode: MonitorMode) => void;
  onAfLevel?: (level: number) => void;
  onRoutingFocus?: (focus: AudioFocus) => void;
  onRoutingSplit?: (split: boolean) => void;
  onSetModInputLan?: () => void;
  onModInputChange?: (source: number) => void;
};

const AUTHORITY_STATE = { providerGeneration: 1 } as ServerState;
const AUTHORITY_CAPS = {
  model: 'TEST', receivers: 1, vfoScheme: 'single', providerGeneration: 1,
  capabilities: ['audio', 'af_level'], scope: false, audio: true, tx: false,
  freqRanges: [], modes: [], filters: [],
  audioConfig: { sampleRate: 48_000, channels: 1, codecs: [] },
  webrtc: { available: false, enabled: false }, txBands: null, stateContractVersion: 1,
} as Capabilities;

function render(view: RadioViewModel, handlers: Handlers = {}) {
  const mode = view.rxAudio?.monitorMode;
  const publication: RxAudioAuthorityPublication = {
    state: AUTHORITY_STATE, caps: AUTHORITY_CAPS,
    session: { state: 'connected', epoch: 1 },
    rxAudioTarget: { muted: mode === 'mute', rxEnabled: mode === 'live' },
  };
  const component = mount(Fixture, { target, props: {
    view, publication, ...handlers,
    onAfLevelChange: handlers.onAfLevel,
    subscribeControlAuthority: (handler) => { handler(publication); return () => undefined; },
  } });
  flushSync();
  const q = <T extends HTMLElement>(sel: string) => target.querySelector(sel) as T | null;
  return {
    dispose: () => unmount(component),
    root: () => q('[data-testid="rx-audio-surface"]'),
    el: (id: string) => q<HTMLElement>(`[data-testid="rx-audio-${id}"]`),
    slider: () => q<HTMLElement>('[data-testid="rx-audio-af"] [role="slider"]'),
    text: (id: string) => q<HTMLElement>(`[data-testid="rx-audio-${id}"]`)?.textContent?.trim(),
  };
}

/* ── (a) the surface never touches the audio path ─────────────── */

describe('the RX-audio surface owns no audio lifetime (MOR-972 P0 / MOR-1058)', () => {
  /** The whole static import closure of the file, allow-listed. Kills: adding
   *  ANY import that could reach transport or the audio manager — including
   *  through a relative specifier, which a `$lib/...` regex would miss. */
  it('imports only facts, the field gate, the level formatter, the unread-display rule and the RxAudioInstrumentHost handle contract', () => {
    const specifiers = [...CODE.matchAll(/from\s+'([^']+)'/g)].map((m) => m[1]);
    expect(specifiers.length).toBeGreaterThan(0);
    // MOR-2688 S3: `../primitives/reading-text` joined the closure — it carries
    // the ONE unread-display rule and has NO runtime import (type-only), so it
    // cannot reach transport or the audio manager any more than the fact
    // contract can. `reading-text.test.ts`'s `has no runtime import` case pins
    // that premise one level down, like `pressed-of`'s own purity pin.
    // MOR-2704 G3: `../primitives/control-instruments/control-instrument-behavior`
    // joined the closure — the field gate `usable` (MOR-2704), in place of
    // this file's former local copy. It has NO runtime import of its own,
    // so it cannot reach the audio manager or the
    // transport any more than the fact contract can.
    expect([...new Set(specifiers)].sort()).toEqual([
      '$lib/i18n',
      '../primitives/control-instruments/control-instrument-behavior',
      '../primitives/reading-text', './format-level', './radio-view-model',
      './rx-audio-instruments',
    ]);
    expect(FORMAT_LEVEL_SOURCE).not.toMatch(/\b(?:import|require)\b/);
  });

  // Kills: `onMount(() => audioManager.startRx())` and every relative of it.
  it('declares no lifecycle hook and no effect that could start a stream', () => {
    for (const forbidden of ['onMount', 'onDestroy', '$effect', 'import(']) {
      expect(CODE).not.toContain(forbidden);
    }
  });

  // Kills: reaching for the raw capability store or the runtime barrel.
  it('never mentions capabilities, stores, transport or the audio manager', () => {
    for (const forbidden of [
      'capabilities', 'hasCap', '$lib/stores', '$lib/transport', 'audio-manager',
      'audioManager', 'AudioContext', 'WebSocket',
    ]) {
      expect(CODE).not.toContain(forbidden);
    }
  });

  // Kills: the surface reading live state, restoring a private AF owner, or
  // regrowing a second owner of a finite control `RxAudioInstrumentHost`
  // already owns.
  it('takes one state prop, the required instrument handles and an optional finiteLayout', () => {
    const props = CODE.slice(CODE.indexOf('interface Props'), CODE.indexOf('}: Props'));
    expect([...props.matchAll(/^\s{4}(\w+)[?]?:/gm)].map((m) => m[1]))
      .toEqual(['view', 'handles', 'finiteLayout']);
  });

  // Kills: rendering an empty audio panel for a radio that has no audio chain.
  it('renders NOTHING at all when the view model carries no rxAudio group', () => {
    const view = { ...base() };
    delete (view as { rxAudio?: unknown }).rxAudio;
    const r = render(view);
    expect(r.root()).toBeNull();
    expect(target.textContent).toBe('');
    r.dispose();
  });
});

/**
 * MOR-2425 RX-B/RX-C. The default grouped order — pinned so the
 * `finiteLayout` branch (which replaces the finite five with one call) can
 * never silently reorder the DEFAULT rendering, which stays what
 * `RxAudioInstrumentHost`'s phase A hand-off documented: monitor mode BEFORE
 * the AF scalar, the remaining four AFTER it.
 */
describe('the default (no finiteLayout) order is fixed by testid sequence', () => {
  it('renders monitor, AF, focus, split, MOD input, then Set LAN — in that order', () => {
    const r = render(withRx({ modInputReadiness: { status: 'mismatch', source: 0 } }));
    const testids = [...target.querySelectorAll('[data-testid^="rx-audio-"]')]
      .map((node) => node.getAttribute('data-testid'));
    const order = [
      'rx-audio-monitor', 'rx-audio-af', 'rx-audio-focus', 'rx-audio-split',
      'rx-audio-mod-input', 'rx-audio-mod-set-lan',
    ];
    const indices = order.map((id) => testids.indexOf(id));
    expect(indices.every((index) => index >= 0)).toBe(true);
    expect(indices).toEqual([...indices].sort((a, b) => a - b));
    r.dispose();
  });
});

/* ── (c) `live` is offered by the fact, never re-derived ───────── */

describe('the liveAudio FACT decides whether `live` is offerable', () => {
  it.each(MONITOR_MODES)('renders the %s choice on a fully live-capable radio', (mode) => {
    const r = render(base());
    expect(r.el(`monitor-${mode}`)).not.toBeNull();
    r.dispose();
  });

  // Kills: offering `live` on a radio that streams no audio. The rest of the
  // group is fully observed here, so nothing else can explain the absence.
  it('omits the live choice when the liveAudio fact is structurally absent', () => {
    const r = render(withRx({ liveAudio: OFF }));
    expect(r.el('monitor-live')).toBeNull();
    expect(r.el('monitor-local')).not.toBeNull();
    expect(r.el('monitor-mute')).not.toBeNull();
    r.dispose();
  });

  // Kills: gating `live` on the audio-WS link. The WS opens BECAUSE the
  // operator picks live — disabling it there makes live permanently
  // unreachable, which is worse than a mis-styled button.
  it('keeps live reachable while the audio link is down, and says the link is down', () => {
    const emitted: MonitorMode[] = [];
    const r = render(
      withRx({ liveAudio: DEGRADED, monitorMode: 'local' }),
      { onMonitorMode: (m) => emitted.push(m) },
    );
    const live = r.el('monitor-live')!;
    expect(live.hasAttribute('disabled')).toBe(false);
    expect(live.dataset.liveLink).toBe('false');
    live.click();
    flushSync();
    expect(emitted).toEqual(['live']);
    r.dispose();
  });

  it.each(MONITOR_MODES)('marks %s as the checked choice when it is the mode', (mode) => {
    const r = render(withRx({ monitorMode: mode }));
    for (const other of MONITOR_MODES) {
      expect(r.el(`monitor-${other}`)!.getAttribute('aria-checked')).toBe(String(other === mode));
    }
    r.dispose();
  });

  it.each(MONITOR_MODES)('emits the %s intent when the choice is clicked', (mode) => {
    const onMonitorMode = vi.fn();
    const r = render(withRx({ monitorMode: 'local' }), { onMonitorMode });
    r.el(`monitor-${mode}`)!.click();
    flushSync();
    expect(onMonitorMode).toHaveBeenCalledExactlyOnceWith(mode);
    r.dispose();
  });
});

/* ── (f) the audio link-lost indication (MOR-1384) ─────────────── */

describe('an ENGAGED live link that is down is stated in words', () => {
  const focusable = () =>
    target.querySelectorAll('button, input, select, textarea, a[href], [tabindex]').length;

  // Kills: dropping the readout entirely — the S12 parity loss itself. The v2
  // `RxAudioPanel` said this and its sole consumer was retired with the panel,
  // so without this element the operator reads a dead audio path as a dead
  // radio.
  it('renders the link-lost readout while live is selected and the link is down', () => {
    const r = render(withRx({ liveAudio: DEGRADED, monitorMode: 'live' }));
    expect(r.el('link')).not.toBeNull();
    expect(r.text('link')).toBe(LINK_LOST_TEXT);
    r.dispose();
  });

  // Kills: an indication whose only channel is a colour or a data attribute —
  // the same forced-colors rule the unknown renderings follow (MOR-977).
  it('states the loss as TEXT inside the surface, not only as an attribute', () => {
    const r = render(withRx({ liveAudio: DEGRADED, monitorMode: 'live' }));
    expect(r.root()!.textContent).toContain(LINK_LOST_TEXT);
    r.dispose();
  });

  // Kills: claiming a loss on a healthy link. `operational: true` IS the
  // observation that the audio WS is up.
  it('renders nothing at all while the engaged link is up', () => {
    const r = render(withRx({ liveAudio: ON, monitorMode: 'live' }));
    expect(r.el('link')).toBeNull();
    expect(r.root()!.textContent).not.toContain(LINK_LOST_TEXT);
    r.dispose();
  });

  // THE EPISTEMIC PIN. Kills: dropping the `monitorMode === 'live'` leg. With
  // `local`/`mute` selected the audio WS is legitimately closed and was never
  // opened — "down" there is not a loss, it is the absence of a request, and
  // rendering it as a loss is a lie the operator would act on.
  it.each(['local', 'mute'] as const)(
    'makes no loss claim while %s is selected, even with the link down', (mode) => {
      const r = render(withRx({ liveAudio: DEGRADED, monitorMode: mode }));
      expect(r.el('link')).toBeNull();
      expect(r.root()!.textContent).not.toContain(LINK_LOST_TEXT);
      r.dispose();
    },
  );

  // Kills: dropping the structural leg. A radio that streams no audio at all
  // has no link to lose — the `live` choice is not even offered — so a model
  // that nonetheless names `live` must not be narrated as a dropped link.
  it('makes no loss claim on a radio whose live audio is structurally absent', () => {
    const r = render(withRx({ liveAudio: OFF, monitorMode: 'live' }));
    expect(r.el('monitor-live')).toBeNull();
    expect(r.el('link')).toBeNull();
    r.dispose();
  });

  // Kills: restoring the indication as a control. The rx-audio zone canon lets
  // a pure readout ride along; a focusable element here would change the zone's
  // tab order (MOR-1069/MOR-1304).
  it('adds no focusable element to the surface', () => {
    const up = render(withRx({ liveAudio: ON, monitorMode: 'live' }));
    const before = focusable();
    up.dispose();
    const down = render(withRx({ liveAudio: DEGRADED, monitorMode: 'live' }));
    expect(focusable()).toBe(before);
    expect(down.el('link')!.querySelectorAll('*').length).toBe(0);
    down.dispose();
  });
});

/* ── (f′) the first press of LIVE is connecting, never lost (MOR-1822) ──── */

describe('a LIVE request waiting for its first frame is connecting, never lost', () => {
  const focusable = () =>
    target.querySelectorAll('button, input, select, textarea, a[href], [tabindex]').length;
  const connectingText = () => t('core.statusbar.audio.connecting');
  /** The App states the request has delivered no frame: socket not open. */
  const WAITING: LiveAudioAvailability = { structural: true, operational: false, connecting: true };
  /** The same request once the socket opened — still no audio was live. */
  const OPEN_NO_FRAME: LiveAudioAvailability = { structural: true, operational: true, connecting: true };

  // THE MOR-1822 PIN. Kills: `linkLost` reading `operational === false`
  // alone — the recorded symptom ("live audio link lost" on the very first
  // press of LIVE, before anything was ever live).
  it('renders the connecting text beside the monitor row while the socket is not even open', () => {
    const r = render(withRx({ liveAudio: WAITING, monitorMode: 'live' }));
    expect(r.text('link')).toBe(connectingText());
    expect(r.root()!.textContent).not.toContain(LINK_LOST_TEXT);
    r.dispose();
  });

  // Kills: treating an open socket as "live". The frame is what makes a
  // stream live; the link alone is still a connection in progress.
  it('keeps saying connecting while the link is up but no frame arrived yet', () => {
    const r = render(withRx({ liveAudio: OPEN_NO_FRAME, monitorMode: 'live' }));
    expect(r.el('monitor-live')!.dataset.liveLink).toBe('true');
    expect(r.text('link')).toBe(connectingText());
    expect(r.root()!.textContent).not.toContain(LINK_LOST_TEXT);
    r.dispose();
  });

  // The other half of the rule: only a stream that WAS live reads as lost.
  it('says lost, not connecting, once the stream was live and its link dropped', () => {
    const r = render(withRx({ liveAudio: DEGRADED, monitorMode: 'live' }));
    expect(r.text('link')).toBe(LINK_LOST_TEXT);
    expect(r.root()!.textContent).not.toContain(connectingText());
    r.dispose();
  });

  // The epistemic pin again: no LIVE request, nothing connecting — even when
  // a stale `connecting` claim is carried along.
  it.each(['local', 'mute'] as const)(
    'makes no link claim while %s is selected, even with a connecting claim',
    (mode) => {
      const r = render(withRx({ liveAudio: WAITING, monitorMode: mode }));
      expect(r.el('link')).toBeNull();
      r.dispose();
    },
  );

  it('adds no focusable element while connecting', () => {
    const up = render(withRx({ liveAudio: ON, monitorMode: 'live' }));
    const before = focusable();
    up.dispose();
    const waiting = render(withRx({ liveAudio: WAITING, monitorMode: 'live' }));
    expect(focusable()).toBe(before);
    expect(waiting.el('link')!.querySelectorAll('*').length).toBe(0);
    waiting.dispose();
  });

  // The screen-reader status line is placed by RadioLayout, but the host
  // feeds it the SAME link text the surface shows — so a host that dropped
  // the link leg would read the bare mode line here while the surface still
  // says connecting (or lost). Pinned through the status seat, the way the
  // layout mounts it, never through the host's source.
  it('feeds the same link text to the screen-reader status line', () => {
    const renderStatus = (over: Partial<RxAudioViewModel>) => {
      const view = withRx(over);
      const publication: RxAudioAuthorityPublication = {
        state: AUTHORITY_STATE, caps: AUTHORITY_CAPS,
        session: { state: 'connected', epoch: 1 },
        rxAudioTarget: { muted: view.rxAudio?.monitorMode === 'mute', rxEnabled: view.rxAudio?.monitorMode === 'live' },
      };
      const component = mount(StatusSeat, { target, props: {
        view, publication,
        subscribeControlAuthority: (handler) => { handler(publication); return () => undefined; },
      } });
      flushSync();
      return {
        dispose: () => unmount(component),
        status: () => target.querySelector('[data-testid="rx-audio-monitor-status"]')?.textContent?.trim(),
      };
    };
    const waiting = renderStatus({ liveAudio: WAITING, monitorMode: 'live' });
    expect(waiting.status()).toBe(connectingText());
    waiting.dispose();
    const lost = renderStatus({ liveAudio: DEGRADED, monitorMode: 'live' });
    expect(lost.status()).toBe(LINK_LOST_TEXT);
    lost.dispose();
  });
});

/* ── (b) unknown is rendered as unknown, per field ─────────────── */

describe('every unread fact renders honestly, never as the v2 default', () => {
  // Kills: `?? 0.5` — the shipped `toRxAudioProps` fabrication. MOR-2527: the
  // unread level is UNLIT — no value text at all, never a `—` placeholder.
  it('renders an unread AF level unlit — no value text, never a level', () => {
    const r = render(withRx({ afLevel: unread<number>() }));
    expect(r.text('af-value')).toBe('');
    expect(r.text('af-value')).not.toMatch(/[—–?]|UNKNOWN|N\/A|\d/);
    expect(r.el('af')!.dataset.observed).toBe('false');
    r.dispose();
  });

  // MOR-2704 G3: the imported gate keeps the read-but-NOT-operational
  // refusal — the case the local copy handled, now pinned against the
  // shared `usable` (a mutation that drops its `operational` check dies
  // here). `readingText` follows the reading status alone, so the known
  // level keeps rendering.
  it('marks a KNOWN-but-not-operational AF level unobserved while its value keeps rendering', () => {
    const r = render(withRx({ afLevel: known<number>(0.42, DEGRADED) }));
    expect(r.el('af')!.dataset.observed).toBe('false');
    expect(r.text('af-value')).toBe('42%');
    r.dispose();
  });

  // Kills: acting on a guessed slider position.
  it('makes the AF slider inert while the level is unread, and emits nothing', () => {
    const onAfLevel = vi.fn();
    const r = render(withRx({ afLevel: unread<number>() }), { onAfLevel });
    const slider = r.slider()!;
    expect(slider.getAttribute('aria-disabled')).toBe('true');
    expect(slider.hasAttribute('aria-valuenow')).toBe(false);
    slider.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    flushSync();
    expect(onAfLevel).not.toHaveBeenCalled();
    r.dispose();
  });

  // Kills: `?? 'both'` — the AudioRoutingControl fabrication — AND the `—`
  // placeholder (MOR-2527 owner rule): an unrestored focus renders with its
  // label and NO value text (unlit), the slot reserved so nothing shifts.
  it('renders an unrestored routing focus unlit — no value text, nothing checked', () => {
    const r = render(withRx({ routingFocus: unread<AudioFocus>(DEGRADED) }));
    expect(r.text('focus-value')).toBe('');
    expect(r.el('focus')!.textContent).not.toMatch(/[?—–]|UNKNOWN|N\/A/);
    expect(r.el('focus')!.dataset.observed).toBe('false');
    for (const focus of FOCUS_CHOICES) {
      expect(r.el(`focus-${focus}`)!.getAttribute('aria-checked')).toBe('false');
    }
    r.dispose();
  });

  // Kills: `?? false` — the third v2 fabrication. MOR-2527: the split value
  // is UNLIT (no text) while unread — never `—` — matching the focus slot.
  it('renders an unrestored stereo split unlit — no value text, nothing checked', () => {
    const r = render(withRx({ routingSplit: unread<boolean>(DEGRADED) }));
    expect(r.text('split-value')).toBe('');
    expect(r.el('split')!.textContent).not.toMatch(/[?—–]|UNKNOWN|N\/A/);
    expect(r.el('split')!.dataset.observed).toBe('false');
    for (const [, label] of SPLIT_CHOICES) {
      expect(r.el(`split-${label}`)!.getAttribute('aria-checked')).toBe('false');
    }
    r.dispose();
  });

  // Kills: presenting an unread MOD source as any concrete source. MOR-2527:
  // the label span stays the constant `MOD` and the value span renders NO
  // text while unread, and an unknown readiness renders no text — never
  // `MOD: —`, never a bare `—`.
  it('renders an unread MOD-input source as the label only, never as a source name', () => {
    const r = render(withRx({
      modInputSource: unread<number>(DEGRADED), modInputReadiness: { status: 'unknown' },
    }));
    expect(r.text('mod-source')).toBe('MOD');
    expect(r.text('mod-source-value')).toBe('');
    expect(r.text('mod-readiness')).toBe('');
    expect(r.el('mod-input')!.dataset.observed).toBe('false');
    r.dispose();
  });

  // Kills: collapsing "this radio has no such control" into "unreadable now".
  it.each([
    ['afLevel', 'af'], ['routingFocus', 'focus'],
    ['routingSplit', 'split'], ['modInputSource', 'mod-input'],
  ] as const)('renders no %s block at all when it is structurally absent', (field, id) => {
    const r = render(withRx({ [field]: unread(OFF) } as Partial<RxAudioViewModel>));
    expect(r.el(id)).toBeNull();
    r.dispose();
  });

  // MOR-977 (forced-colors), restated under the MOR-2527 owner rule: an
  // unobserved slot carries NO value text at all — the mark is the reserved
  // empty slot plus `data-observed="false"` (and italics), and NO
  // placeholder text is invented anywhere in the surface.
  it('renders no placeholder text anywhere while every reading is unread', () => {
    const r = render(withRx({
      afLevel: unread<number>(), routingFocus: unread<AudioFocus>(),
      routingSplit: unread<boolean>(),
    }));
    expect(r.root()!.textContent).not.toMatch(/[—–?]|UNKNOWN|N\/A|:\s*(true|false)/i);
    for (const id of ['af', 'focus', 'split']) {
      expect(r.el(id)!.dataset.observed).toBe('false');
    }
    r.dispose();
  });
});

/* ── (d) the AF unit is converted exactly once ─────────────────── */

describe('AF level is 0..1 end to end — converted exactly once, in the adapter', () => {
  // Kills: `value / 100` or `value * 100` on the way IN. 0.42 is the fixture's
  // level, i.e. an RxAudioSnapshot volume of 42 already divided by the adapter.
  it.each([
    [0, '0%'],
    [0.42, '42%'],
    [1, '100%'],
    [0.24705882352941178, '25%'],
  ] as const)('renders the level %s as %s while preserving its control value', (value, text) => {
    const r = render(withRx({ afLevel: known(value) }));
    expect(Number(r.slider()!.getAttribute('aria-valuenow'))).toBe(value);
    expect(r.text('af-value')).toBe(text);
    expect(r.text('af-value')).not.toBe(String(value));
    r.dispose();
  });

  // Kills: `level / 100` or `level * 100` on the way OUT. The command handler
  // (`makeRxAudioHandlers().onAfLevelChange`) takes 0..1, so the round trip
  // must be the identity.
  it('emits one 0.01 AF step with no rescaling', () => {
    const onAfLevel = vi.fn();
    const r = render(base(), { onAfLevel });
    r.slider()!.dispatchEvent(new KeyboardEvent(
      'keydown', { key: 'ArrowRight', bubbles: true, cancelable: true },
    ));
    flushSync();
    expect(onAfLevel).toHaveBeenCalledExactlyOnceWith(0.43);
    r.dispose();
  });

  // Kills: a range whose bounds silently rescale the fact. The radio AF
  // stays 0..1; the LIVE browser volume runs to 2 (MOR-4210 makeup gain).
  it.each([
    ['local', '1'],
    ['live', '2'],
  ] as const)('declares the %s slider on the contract`s own 0..%s scale', (monitorMode, max) => {
    const r = render(withRx({ monitorMode }));
    expect([
      r.slider()!.getAttribute('aria-valuemin'), r.slider()!.getAttribute('aria-valuemax'),
    ]).toEqual(['0', max]);
    r.dispose();
  });
});

/* ── routing: absolute intents, observed state read back ───────── */

describe('routing focus and split are rendered from the facts and emitted absolutely', () => {
  it.each(FOCUS_CHOICES)('checks exactly the observed focus %s', (focus) => {
    const r = render(withRx({ routingFocus: known(focus) }));
    for (const other of FOCUS_CHOICES) {
      expect(r.el(`focus-${other}`)!.getAttribute('aria-checked')).toBe(String(other === focus));
    }
    expect(r.text('focus-value')).toBe(focus);
    r.dispose();
  });

  it.each(FOCUS_CHOICES)('emits the absolute focus intent %s', (focus) => {
    const onRoutingFocus = vi.fn();
    const r = render(withRx({ routingFocus: known<AudioFocus>('both') }), { onRoutingFocus });
    r.el(`focus-${focus}`)!.click();
    flushSync();
    expect(onRoutingFocus).toHaveBeenCalledExactlyOnceWith(focus);
    r.dispose();
  });

  it('allows an absolute focus choice while the saved preference is unread', () => {
    const onRoutingFocus = vi.fn();
    const r = render(
      withRx({ routingFocus: unread<AudioFocus>(DEGRADED) }), { onRoutingFocus },
    );
    r.el('focus-main')!.click();
    flushSync();
    expect(onRoutingFocus).toHaveBeenCalledExactlyOnceWith('main');
    for (const focus of FOCUS_CHOICES) {
      expect(r.el(`focus-${focus}`)!.getAttribute('aria-checked')).toBe('false');
    }
    r.dispose();
  });

  // Round-2 coordinator ruling: a KNOWN split renders NO value text either —
  // the lit key already states on/off; echoing the boolean would read
  // `true`/`false` next to the SPLIT keys.
  it.each(SPLIT_CHOICES)('checks exactly the observed split %s', (value, label) => {
    const r = render(withRx({ routingSplit: known(value) }));
    expect(r.el(`split-${label}`)!.getAttribute('aria-checked')).toBe('true');
    expect(r.text('split-value')).toBe('');
    expect(r.el('split')!.textContent).not.toMatch(/[—–?]|UNKNOWN|\b(true|false)\b/i);
    r.dispose();
  });

  // Kills: a RELATIVE split toggle. `!unknown` is a guess, and gating the
  // toggle on `known` would leave the control permanently dead while the
  // prefs are unrestored — two absolute choices avoid both.
  it.each(SPLIT_CHOICES)('emits the absolute split intent %s even while unread', (value, label) => {
    const onRoutingSplit = vi.fn();
    const r = render(withRx({ routingSplit: unread<boolean>(DEGRADED) }), { onRoutingSplit });
    r.el(`split-${label}`)!.click();
    flushSync();
    expect(onRoutingSplit).toHaveBeenCalledExactlyOnceWith(value);
    r.dispose();
  });
});

/* ── (e) MOD-input readiness keeps a one-click remedy ──────────── */

describe('MOD-input selection uses observed facts and absolute intents (MOR-2366)', () => {
  it.each(MOD_INPUT_SOURCES)('offers the full vocabulary and emits $label once', ({ value }) => {
    const onModInputChange = vi.fn();
    const r = render(base(), { onModInputChange });
    const select = r.el('mod-select') as HTMLSelectElement;
    expect(select).not.toBeNull();
    expect([...select.options].map((option) => [Number(option.value), option.text]))
      .toEqual(MOD_INPUT_SOURCES.map((option) => [option.value, option.label]));
    expect(select.disabled).toBe(false);
    expect(select.getAttribute('aria-label')).toBe(t('core.modePanel.modInputAria'));
    expect(select.closest('label')?.textContent).toContain(t('core.modePanel.modInputLabel'));
    select.value = String(value);
    select.dispatchEvent(new Event('change', { bubbles: true }));
    flushSync();
    expect(onModInputChange).toHaveBeenCalledExactlyOnceWith(value);
    expect(select.value).toBe('5');
    expect(r.text('mod-source')).toBe('MOD');
    expect(r.text('mod-source-value')).toBe('LAN');
    r.dispose();
  });

  it.each([
    ['unread', unread<number>()],
    ['unavailable', known(3, DEGRADED)],
    ['unrecognized', known(99)],
  ] as const)('keeps %s selection inert even for a synthetic change', (_name, field) => {
    const onModInputChange = vi.fn();
    const r = render(withRx({ modInputSource: field }), { onModInputChange });
    const select = r.el('mod-select') as HTMLSelectElement;
    expect(select).not.toBeNull();
    expect(select.disabled).toBe(true);
    expect(select.value).toBe(field.reading.status === 'known' && field.reading.value === 3 ? '3' : '');
    // MOR-2527: an unread/unrecognized selection renders NO placeholder
    // option — the select shows no option at all, never a `—` entry.
    if (select.value === '') {
      expect(select.selectedOptions).toHaveLength(0);
      expect([...select.options].map((option) => option.text).join('\n')).not.toMatch(/[—–?]/);
    }
    select.value = '0';
    select.dispatchEvent(new Event('change', { bubbles: true }));
    expect(onModInputChange).not.toHaveBeenCalled();
    r.dispose();
  });

  it('rejects a source outside the shared vocabulary', () => {
    const onModInputChange = vi.fn();
    const r = render(base(), { onModInputChange });
    const select = r.el('mod-select') as HTMLSelectElement;
    expect(select).not.toBeNull();
    select.add(new Option('invalid', '99'));
    select.value = '99';
    select.dispatchEvent(new Event('change', { bubbles: true }));
    expect(onModInputChange).not.toHaveBeenCalled();
    expect(select.value).toBe('5');
    r.dispose();
  });

  it('follows unknown, readback and unavailable transitions without emitting', () => {
    const facts = new SvelteMap([['view', withRx({ modInputSource: unread<number>() })]]);
    const onModInputChange = vi.fn();
    const publication: RxAudioAuthorityPublication = {
      state: AUTHORITY_STATE, caps: AUTHORITY_CAPS,
      session: { state: 'connected', epoch: 1 },
      rxAudioTarget: { muted: false, rxEnabled: false },
    };
    const component = mount(Fixture, { target, props: {
      get view() { return facts.get('view')!; },
      publication, onModInputChange,
      subscribeControlAuthority: (handler) => { handler(publication); return () => undefined; },
    } });
    flushSync();
    const select = target.querySelector<HTMLSelectElement>('[data-testid="rx-audio-mod-select"]');
    expect(select).not.toBeNull();
    for (const [field, value, disabled] of [
      [known(4), '4', false], [known(1), '1', false],
      [known(1, DEGRADED), '1', true], [unread<number>(), '', true],
    ] as const) {
      facts.set('view', withRx({ modInputSource: field }));
      flushSync();
      expect(select!.value).toBe(value);
      expect(select!.disabled).toBe(disabled);
    }
    expect(onModInputChange).not.toHaveBeenCalled();
    unmount(component);
  });

  it('refuses a stale DOM selection and restores the latest observed source', () => {
    const facts = new SvelteMap([['view', base()]]);
    const onModInputChange = vi.fn();
    const publication: RxAudioAuthorityPublication = {
      state: AUTHORITY_STATE, caps: AUTHORITY_CAPS,
      session: { state: 'connected', epoch: 1 },
      rxAudioTarget: { muted: false, rxEnabled: false },
    };
    const component = mount(Fixture, { target, props: {
      get view() { return facts.get('view')!; },
      publication, onModInputChange,
      subscribeControlAuthority: (handler) => { handler(publication); return () => undefined; },
    } });
    flushSync();
    const select = target.querySelector<HTMLSelectElement>('[data-testid="rx-audio-mod-select"]')!;
    facts.set('view', withRx({ modInputSource: known(1, DEGRADED) }));
    flushSync();
    select.value = '4';
    select.dispatchEvent(new Event('change', { bubbles: true }));
    flushSync();
    expect(onModInputChange).not.toHaveBeenCalled();
    expect(select.value).toBe('1');
    unmount(component);
  });

  // MOR-2527 round 4: the label span is the CONSTANT `MOD` and the source
  // value lives in its own width-reserved span, so the row (and the readiness
  // span after the value) cannot shift when the reading arrives. jsdom cannot
  // lay out, so the reservation is pinned on the rendered structure AND on
  // the CSS itself — the VfoIndicatorRow.test.ts precedent (readFileSync of
  // the component plus a regex scoped to the rule block).
  it('keeps the MOD label constant with the source value in its own reserved span', () => {
    const widest = Math.max(...MOD_INPUT_SOURCES.map((option) => option.label.length));
    const structure = (row: HTMLElement) => [...row.querySelectorAll('[data-testid]')]
      .map((node) => node.getAttribute('data-testid'));
    // Svelte normalizes the style attribute with a trailing `;` — strip it
    // so the pin states the reservation exactly as the template computes it.
    const reserved = (el: HTMLElement | null) =>
      (el?.getAttribute('style') ?? '').replace(/;\s*$/, '');

    const unlitRow = render(withRx({
      modInputSource: unread<number>(DEGRADED), modInputReadiness: { status: 'unknown' },
    }));
    const unlit = unlitRow.el('mod-input')!;
    expect(structure(unlit)).toEqual([
      'rx-audio-mod-select', 'rx-audio-mod-source',
      'rx-audio-mod-source-value', 'rx-audio-mod-readiness',
    ]);
    expect(unlitRow.text('mod-source')).toBe('MOD');
    expect(unlitRow.text('mod-source-value')).toBe('');
    expect(reserved(unlitRow.el('mod-source-value'))).toBe(`--rx-audio-mod-source-width: ${widest}ch`);
    unlitRow.dispose();

    const litRow = render(withRx({ modInputSource: known(3) }));
    expect(structure(litRow.el('mod-input')!)).toEqual(structure(unlit));
    expect(litRow.text('mod-source')).toBe('MOD');
    expect(litRow.text('mod-source-value')).toBe('USB');
    expect(reserved(litRow.el('mod-source-value'))).toBe(`--rx-audio-mod-source-width: ${widest}ch`);
    litRow.dispose();

    const host = readFileSync('src/semantic/RxAudioInstrumentHost.svelte', 'utf8');
    const rule = /\.rx-audio-mod-source-value\s*\{([^}]*)\}/.exec(host)?.[1] ?? '';
    expect(rule, 'the rule block exists').not.toBe('');
    expect(rule).toMatch(/min-width:\s*var\(--rx-audio-mod-source-width/);
    // The reserved width is COMPUTED from the offered labels, never a
    // hardcoded model-specific value.
    expect(host).toMatch(/--rx-audio-mod-source-width: \$\{modSourceWidthCh\}ch/);
  });
});

describe('MOD-input readiness is stated, and a mismatch is never a dead end', () => {
  it('names the observed source and reports LAN readiness', () => {
    const r = render(base());
    expect(r.text('mod-source')).toBe('MOD');
    expect(r.text('mod-source-value')).toBe('LAN');
    expect(r.text('mod-readiness')).toBe('LAN');
    expect(r.el('mod-input')!.dataset.readiness).toBe('ready');
    r.dispose();
  });

  // The recorded failure: DATA OFF MOD = MIC while the browser streams over
  // LAN. Kills: a mismatch rendered as a bare status with no way out.
  it('offers a one-click LAN remedy for the recorded mismatch', () => {
    const onSetModInputLan = vi.fn();
    const r = render(
      withRx({ modInputSource: known(0), modInputReadiness: { status: 'mismatch', source: 0 } }),
      { onSetModInputLan },
    );
    expect(r.text('mod-source')).toBe('MOD');
    expect(r.text('mod-source-value')).toBe('MIC');
    expect(r.el('mod-input')!.dataset.readiness).toBe('mismatch');
    const fix = r.el('mod-set-lan');
    expect(fix).not.toBeNull();
    fix!.click();
    flushSync();
    expect(onSetModInputLan).toHaveBeenCalledTimes(1);
    r.dispose();
  });

  // Kills: a mismatch whose only signal is a colour or an attribute.
  it('says what a mismatch COSTS, in text', () => {
    const r = render(withRx({ modInputReadiness: { status: 'mismatch', source: 3 } }));
    expect(r.text('mod-readiness')).toContain('not LAN');
    r.dispose();
  });

  // Kills: a stray remedy button on a correctly-routed radio.
  it.each(['ready', 'unknown', 'not-applicable'] as const)(
    'offers no remedy button while readiness is %s', (status) => {
      const r = render(withRx({
        modInputReadiness: status === 'ready' ? { status, source: 5 } : { status },
      }));
      expect(r.el('mod-set-lan')).toBeNull();
      r.dispose();
    },
  );

  // Kills (MOR-2705 part 2): the readiness badge printing 'n/a' for a state
  // that means "this check does not apply here". The badge span renders in
  // every state (LAN / the mismatch sentence), so it is a RESERVED empty
  // slot, not a removed slot — same shape as `unknown`.
  it('renders a not-applicable readiness as an empty reserved slot, never "n/a"', () => {
    const r = render(withRx({ modInputReadiness: { status: 'not-applicable' } }));
    expect(r.text('mod-readiness')).toBe('');
    expect(r.el('mod-input')!.textContent).not.toMatch(/n\/a/i);
    expect(r.el('mod-input')!.dataset.readiness).toBe('not-applicable');
    r.dispose();
  });

  // Kills: a label map that drifts from the contract union.
  it('has a label for every readiness the contract can state', () => {
    expect(Object.keys(READINESS_LABEL).sort())
      .toEqual(['mismatch', 'not-applicable', 'ready', 'unknown']);
  });
});
