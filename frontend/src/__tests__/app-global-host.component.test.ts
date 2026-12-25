/**
 * MOR-1059 — the App-global feedback / power-health / authoritative-TX host.
 *
 * These tests pin the composition contract, not the styling:
 *   1. the host renders its surfaces with no layout mounted at all;
 *   2. it survives presentation replacement (one instance, one global
 *      feedback subscription, no lost fault/TX feedback);
 *   3. TX indication reads the App-owned TX controller and nothing else;
 *   4. layouts no longer own the moved surfaces;
 *   5. teardown unsubscribes exactly once and stays inert afterwards.
 */
import { readFileSync } from 'node:fs';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createRawSnippet, flushSync, mount, unmount } from 'svelte';
import { ManagedAppTxHarness, type ManagedAppTxServerSnapshot } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';
import { FakeDataChannel } from '../lib/transport/__tests__/support/fake-datachannel';
import FrequencyEntryDialog from '../semantic/FrequencyEntryDialog.svelte';

// A modal dialog that covers the layout (the Memory window's dialog shape):
// the App-global force-off UNKEY shows on transmit only while one is open.
const dialogContent = createRawSnippet(() => ({
  render: () => '<div><button type="button">Inside</button></div>',
}));
function mountModalDialog() {
  const target = document.createElement('div');
  document.body.appendChild(target);
  return mount(FrequencyEntryDialog, {
    target,
    props: { open: true, title: 'Memory', hideHeader: true, onclose: () => {}, children: dialogContent },
  });
}

let txHarness: ManagedAppTxHarness;

const h = vi.hoisted(() => ({
  onMessage: vi.fn(),
  offMessage: vi.fn(),
  powerOn: vi.fn(),
  radioPowerOn: null as boolean | null,
  radioHealth: null as { radioLink: string; likelyCause?: string; lastError?: string } | null,
  session: null as { busy: boolean; retryInSeconds: number | null; operatorStop?: string | null } | null,
  connectRadio: vi.fn(),
  disconnectRadio: vi.fn(),
  wsConnected: true,
  locale: 'en-US',
  powerOnCommand: true,
  ptt: false,
  notifyRuntime: () => {},
  runtime: undefined as unknown,
  provide: vi.fn(),
  registerBarrier: vi.fn(),
  bootstrap: vi.fn(),
  disconnect: vi.fn(),
  resolveSkin: vi.fn(),
  loadSkin: vi.fn(),
}));

vi.mock('$lib/runtime', async () => {
  const { createSubscriber } = await import('svelte/reactivity');
  let update = () => {};
  const subscribe = createSubscriber((notify) => { update = notify; return () => {}; });
  h.notifyRuntime = () => update();
  h.runtime = {
    // `ptt` is deliberately readable here: it is the non-authoritative echo
    // the TX indication must NOT be wired to.
    get state() { subscribe(); return { stateRevision: 1, freshnessRevision: 1, observationSeq: 1, ptt: h.ptt, connection: { session: h.session } }; },
    get connectionWs() { subscribe(); return h.wsConnected; },
    get caps() { subscribe(); return { tx: true, capabilities: ['tx'], powerOnCommand: h.powerOnCommand }; },
    get radioPowerOn() { subscribe(); return h.radioPowerOn; },
    get radioHealth() { subscribe(); return h.radioHealth; },
    get system() { return { powerOn: h.powerOn, connectRadio: h.connectRadio, disconnectRadio: h.disconnectRadio }; },
    // MOR-1312 slice 12B (rebase fix): `SemanticRadioSurfaces`'s scope-display
    // snapshot (the FIFTH adapter argument) reads these two directly; this
    // fixture declares no scope capability.
    get defaultScopeStatus() {
      return {
        source: null, available: false, resourceSelected: false, demand: 0,
        lifecycle: 'inactive', transport: 'disconnected', frameSeen: false,
      };
    },
    get scope() { return { hardwareScopeConnected: false }; },
    bootstrap: h.bootstrap,
    onTxAudioDied: () => () => {},
  };
  return { runtime: h.runtime };
});
vi.mock('../lib/runtime/frontend-runtime', async () => {
  const mod = await import('$lib/runtime');
  return {
    runtime: mod.runtime,
    // MOR-1060: App bridges presentation resource demand across a swap. The
    // demand model has its own suite; here it only has to exist and stay
    // inert (nothing is demanded, so nothing is bridged).
    presentationResources: {
      snapshot: () => ({ demand: 0 }),
      acquire: () => ({}),
      release: () => true,
    },
  };
});
vi.mock('../lib/transport/ws-client', () => ({
  onMessage: h.onMessage,
  onCommandDelivery: () => () => {},
  onControlSessionTransition: () => () => {},
}));
vi.mock('$lib/i18n', async () => {
  const catalogs = {
    'en-US': (await import('$lib/i18n/locales/en-US.json')).default,
    'ru-RU': (await import('$lib/i18n/locales/ru-RU.json')).default,
    'ja-JP': (await import('$lib/i18n/locales/ja-JP.json')).default,
  };
  return {
    // Resolve the hold notice from the real catalogs; existing unrelated
    // surfaces keep their key-based assertions.
    t: (key: string, params?: Record<string, string | number>) =>
      key.startsWith('core.app.radio')
        ? (catalogs[h.locale as keyof typeof catalogs] as unknown as Record<string, string>)[key]?.replace('{seconds}', String(params?.seconds))
        : params?.detail !== undefined
          ? `${key}: ${params.detail}`
          : key === 'core.rxTx.rf.unconfirmed'
            ? 'Transmit not confirmed'
            : key,
    messageFromReasonCode: (code: string) => code,
  };
});
vi.mock('$lib/runtime/tx-controller/managed-app-host', () => ({
  provideManagedAppTxHost: h.provide,
  getManagedAppTxController: () => txHarness.controller,
}));
vi.mock('$lib/runtime/system-controller', () => ({
  systemController: { registerPreDisconnectBarrier: h.registerBarrier, disconnect: h.disconnect },
}));
vi.mock('$lib/stores/capabilities.svelte', () => ({ hasAnyScope: () => false }));
vi.mock('$lib/stores/connection.svelte', async (importOriginal) => ({
  ...await importOriginal<typeof import('$lib/stores/connection.svelte')>(),
  getRadioPowerOn: () => h.radioPowerOn,
}));
vi.mock('$lib/stores/layout.svelte', () => ({ getLayoutMode: () => 'standard' }));
vi.mock('../skins/registry', () => ({
  resolveSkinId: h.resolveSkin,
  loadSkin: h.loadSkin,
  getPresentationRecord: (id: unknown) => ({ id, kind: 'built-in-self-contained', resources: [] }),
}));
vi.mock('../lib/media/media-session', () => ({ initMediaSession: vi.fn(), destroyMediaSession: vi.fn() }));
vi.mock('../components-v2/wiring/SemanticRadioSurfaces.svelte', async () => ({
  default: (await import('./LayoutStub.svelte')).default,
}));
vi.mock('../components-v2/layout/RadioLayout.svelte', async () => {
  const stub = await import('./LayoutStub.svelte');
  return { default: stub.default };
});
vi.mock('../lib/local-extensions/LocalExtensionsHost.svelte', async () => {
  const stub = await import('./LayoutStub.svelte');
  return { default: stub.default };
});

import App from '../App.svelte';
import AppGlobalHost from '../AppGlobalHost.svelte';
import LayoutStub from './LayoutStub.svelte';
import { bindHostUi, getHostSnapshot, publishHostSnapshot, subscribeHostSnapshot } from '$lib/local-extensions/host-ui';

const settle = async () => { await Promise.resolve(); await Promise.resolve(); };

/**
 * MOR-1060: the presentation reaches App through the lazy loader, so each
 * skin id gets its own component identity wrapping the shared stub — a swap
 * is still a genuine destroy/recreate of the presentation subtree.
 */
type ClientComponent = (anchor: unknown, props: Record<string, unknown>) => void;
const presentationStubs = new Map<string, ClientComponent>();
function presentationStub(skinId: string): ClientComponent {
  let stub = presentationStubs.get(skinId);
  if (!stub) {
    stub = (anchor, props) => (LayoutStub as unknown as ClientComponent)(anchor, { ...props, skinId });
    presentationStubs.set(skinId, stub);
  }
  return stub;
}

function emitTx(next: ManagedAppTxServerSnapshot): void {
  txHarness.emitServerSnapshot(next);
  flushSync();
}

function mountAt(component: typeof App | typeof AppGlobalHost, props: { isMobile?: boolean } = {}) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  // App carries an optional remote-teardown prop (MOR-4712 C1); both
  // components mount prop-less here, so the empty props object is explicit.
  const instance = mount(component as typeof AppGlobalHost, { target, props });
  flushSync();
  return instance;
}

const hostEl = () => document.querySelector('[data-testid="app-global-host"]');
const txEl = () => document.querySelector('[data-testid="global-tx-indication"]');
const faultEl = () => document.querySelector('[data-testid="global-tx-fault"]');
const powerEl = () => document.querySelector<HTMLElement>('[data-testid="global-power-off"]');

  beforeEach(() => {
  vi.clearAllMocks();
  txHarness = new ManagedAppTxHarness({ stale: true });
  h.radioPowerOn = null;
  h.radioHealth = null;
  h.session = null;
  h.wsConnected = true;
  h.locale = 'en-US';
  h.powerOnCommand = true;
  h.ptt = false;
  document.body.innerHTML = '';
  // MOR-1240: a failed earlier test may leave the edge property behind.
  document.documentElement.style.removeProperty('--rp-status-bar-bottom');
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: 1200 });
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: 800 });
  h.onMessage.mockReturnValue(h.offMessage);
  h.bootstrap.mockResolvedValue(vi.fn());
  h.disconnect.mockResolvedValue(undefined);
  h.resolveSkin.mockImplementation(({ isMobile }: { isMobile: boolean }) => (isMobile ? 'mobile' : 'desktop-v2'));
  h.loadSkin.mockImplementation(async (skinId: string) => presentationStub(skinId));
  h.provide.mockReturnValue({ refreshAuthority: vi.fn(), release: vi.fn(), dispose: vi.fn() });
});

describe('AppGlobalHost — standalone, with no layout mounted', () => {
  it('renders global feedback, power/health and TX surfaces without any presentation', () => {
    txHarness.emitServerSnapshot({ observedPtt: 'on', lastError: 'backend-dekeyed' });
    h.radioPowerOn = false;
    const instance = mountAt(AppGlobalHost);

    // No layout is mounted at all in this test — nothing but the host.
    expect(document.querySelector('.layout-stub')).toBeNull();
    expect(document.querySelector('.toast-container')).not.toBeNull();
    expect(h.onMessage).toHaveBeenCalledTimes(1);
    expect(powerEl()).not.toBeNull();
    expect(txEl()?.getAttribute('data-tx')).toBe('on');
    expect(faultEl()?.getAttribute('data-fault')).toBe('backend-dekeyed');

    unmount(instance);
  });

  // MOR-4978 round 4: the top badge reads the operator sentence through
  // `faultMessage` — a named cut in its own catalog words, an unknown code
  // in the generic fault text — never the bare wire code. (`$lib/i18n` is
  // mocked here to return keys, so the catalog sentence IS its key.)
  // Kill-mutation: render `TX FAULT: {fault}` instead.
  it('badges a TOT cut in catalog words, never the raw code', () => {
    emitTx({ lastError: 'tot_expired' });
    const instance = mountAt(AppGlobalHost);
    try {
      expect(faultEl()?.getAttribute('data-fault')).toBe('tot_expired');
      expect(faultEl()?.textContent?.trim()).toBe('core.toast.txTotExpired');
      expect(faultEl()?.textContent).not.toContain('tot_expired');
    } finally {
      unmount(instance);
    }
  });

  it('badges an unknown code with the generic fault text, keeping the code for support', () => {
    emitTx({ lastError: 'future_refusal' });
    const instance = mountAt(AppGlobalHost);
    try {
      expect(faultEl()?.getAttribute('data-fault')).toBe('future_refusal');
      expect(faultEl()?.textContent?.trim()).toBe('core.rxTx.fault.code');
      expect(faultEl()?.textContent).not.toBe('TX FAULT: future_refusal');
    } finally {
      unmount(instance);
    }
  });

  it('requests the shared power-on confirmation from the host', async () => {
    h.radioPowerOn = false;
    h.powerOn.mockResolvedValue(undefined);
    const instance = mountAt(AppGlobalHost);
    const request = vi.fn(() => true);
    const release = bindHostUi({ connect: () => false, disconnect: () => false, disconnectRadio: () => false,
      setRadioPower: request, openRadioControls: () => false });

    powerEl()?.querySelector<HTMLButtonElement>('.power-on-btn')?.click();
    await settle();
    expect(request).toHaveBeenCalledWith(true, 'powered-off-overlay');
    expect(h.powerOn).not.toHaveBeenCalled();

    release();
    unmount(instance);
  });

  it('does not dispatch directly when the shared host rejects the request', async () => {
    h.radioPowerOn = false;
    h.powerOn.mockRejectedValueOnce(new Error('boom'));
    const alertSpy = vi.fn();
    vi.stubGlobal('alert', alertSpy);
    const instance = mountAt(AppGlobalHost);
    const request = vi.fn(() => false);
    const release = bindHostUi({ connect: () => false, disconnect: () => false, disconnectRadio: () => false,
      setRadioPower: request, openRadioControls: () => false });

    powerEl()?.querySelector<HTMLButtonElement>('.power-on-btn')?.click();
    await settle();
    expect(request).toHaveBeenCalledWith(true, 'powered-off-overlay');
    expect(h.powerOn).not.toHaveBeenCalled();
    expect(alertSpy).not.toHaveBeenCalled();

    expect(document.querySelector('[data-testid="confirm-dialog-error"]')).toBeNull();

    release();
    unmount(instance);
    vi.unstubAllGlobals();
  });

  it('hides the power overlay while power is on or unknown', () => {
    const instance = mountAt(AppGlobalHost);
    expect(powerEl()).toBeNull();          // unknown — fail-quiet, no false alarm
    h.radioPowerOn = true;
    h.notifyRuntime();
    flushSync();
    expect(powerEl()).toBeNull();
    h.radioPowerOn = false;
    h.notifyRuntime();
    flushSync();
    expect(powerEl()).not.toBeNull();
    unmount(instance);
  });

  // MOR-2841 (round 3): a radio that answers nothing at startup gets the
  // existing powered-off overlay — no second overlay, no fabricated
  // powerOn=false. The signal is the server's own verdict,
  // radioHealth.likelyCause 'radio_powered_off_likely' — held from the
  // gate's silent release until the radio's first observation, even while
  // the live link state says 'connected' (the watchdog reopens the silent
  // port within seconds, which the round-2 radioLink condition never saw).
  it('shows the power-off overlay with Power ON while the radio does not answer', () => {
    h.radioHealth = { radioLink: 'connected', likelyCause: 'radio_powered_off_likely' };
    const instance = mountAt(AppGlobalHost);

    const overlay = powerEl();
    expect(overlay).not.toBeNull();
    expect(overlay?.getAttribute('data-state')).toBe('not-answering');
    expect(overlay?.querySelector('.power-off-label')?.textContent)
      .toBe('core.overlay.poweredOff.notAnsweringLabel');
    expect(overlay?.querySelector('.power-on-btn')).not.toBeNull();

    unmount(instance);
  });

  // The overlay follows the state out: once the radio answers, the server
  // clears the cause and powerOn is observed — normal RX, no overlay.
  it('drops the not-answering overlay once the radio answers', () => {
    h.radioHealth = { radioLink: 'connected', likelyCause: 'radio_powered_off_likely' };
    const instance = mountAt(AppGlobalHost);
    expect(powerEl()).not.toBeNull();

    h.radioPowerOn = true;
    h.radioHealth = { radioLink: 'connected', likelyCause: 'unknown' };
    h.notifyRuntime();
    flushSync();
    expect(powerEl()).toBeNull();

    unmount(instance);
  });

  // A known-off radio without a CI-V power-on command (X6100/X6200 shape)
  // gets the plain "cannot power on from here" sentence, not a dead button.
  it('replaces the Power ON action with a plain sentence when the profile has no power_on', () => {
    h.powerOnCommand = false;
    h.radioHealth = { radioLink: 'connected', likelyCause: 'radio_powered_off_likely' };
    const instance = mountAt(AppGlobalHost);

    const overlay = powerEl();
    expect(overlay?.querySelector('.power-on-btn')).toBeNull();
    expect(overlay?.querySelector('.power-off-hint')?.textContent)
      .toBe('core.overlay.poweredOff.noRemotePowerOn');

    unmount(instance);
  });

  it('does not show the not-answering overlay when power was observed on and the link is reconnecting', () => {
    h.radioPowerOn = true;
    h.radioHealth = { radioLink: 'reconnecting', likelyCause: 'radio_powered_off_likely' };
    const instance = mountAt(AppGlobalHost);
    expect(powerEl()).toBeNull();
    unmount(instance);
  });

  // MOR-5777: a radio switched off by its own button never reports powerOn
  // false, so the server's cause wins over the powerOn read before that.
  it('covers the old values although power was last read as on', () => {
    h.radioPowerOn = true;
    h.radioHealth = { radioLink: 'connected', likelyCause: 'radio_powered_off_likely' };
    const instance = mountAt(AppGlobalHost);
    expect(powerEl()?.getAttribute('data-state')).toBe('not-answering');
    expect(powerEl()?.querySelector('.power-on-btn')).not.toBeNull();

    h.radioHealth = { radioLink: 'connected', likelyCause: 'radio_not_responding' };
    h.notifyRuntime();
    flushSync();
    expect(powerEl()).toBeNull();
    unmount(instance);
  });

  // MOR-5777: the overlay covers the phone's whole page and the phone has no
  // top bar, so every variant of it offers a way to stop the radio connection.
  const SWITCHED_OFF = [
    ['powered-off', false, null, true],
    ['not-answering', true, { radioLink: 'connected', likelyCause: 'radio_powered_off_likely' }, true],
    ['not-connected', null, { radioLink: 'reconnecting', likelyCause: 'radio_not_connected' }, false],
  ] as const;
  const disconnectEl = () => powerEl()?.querySelector<HTMLButtonElement>('.disconnect-btn') ?? null;

  it.each(SWITCHED_OFF)('the phone can disconnect from the %s screen', (state, power, health, powerOnShown) => {
    h.radioPowerOn = power;
    h.radioHealth = health;
    const instance = mountAt(AppGlobalHost, { isMobile: true });
    const disconnect = vi.fn(() => true);
    const disconnectRadio = vi.fn(() => true);
    const setRadioPower = vi.fn(() => true);
    const release = bindHostUi({ connect: () => false, disconnect, disconnectRadio, setRadioPower, openRadioControls: () => false });
    try {
      expect(powerEl()?.getAttribute('data-state')).toBe(state);
      expect(disconnectEl()?.textContent?.trim()).toBe('core.statusbar.connection.actionDisconnect');
      const powerOn = powerEl()?.querySelector('.power-on-btn') ?? null;
      expect(powerOn !== null).toBe(powerOnShown);
      if (powerOn) expect(powerOn.nextElementSibling).toBe(disconnectEl());

      disconnectEl()!.click();
      expect(disconnectRadio).toHaveBeenCalledTimes(1);
      // The page's own channels stay open: closing them would leave dead controls.
      expect(disconnect).not.toHaveBeenCalled();
      expect(setRadioPower).not.toHaveBeenCalled();
      expect(txHarness.trace()).toEqual([]);

      // What the server then serves: no health verdict about the radio, the stop.
      h.radioPowerOn = false;
      h.radioHealth = { radioLink: 'disconnected', likelyCause: 'operator_disconnected' };
      h.session = { busy: false, retryInSeconds: null, operatorStop: 'stopped' };
      h.notifyRuntime();
      flushSync();
      expect(powerEl()).toBeNull();
      h.radioPowerOn = null;
      h.notifyRuntime();
      flushSync();
      expect(powerEl()).toBeNull();
      expect(document.querySelector('[data-testid="session-hold-status"] button')?.textContent)
        .toBe('Try again');
    } finally {
      release();
      unmount(instance);
    }
  });

  it.each(SWITCHED_OFF)('the computer keeps Disconnect in its top bar only: %s', (state, power, health) => {
    h.radioPowerOn = power;
    h.radioHealth = health;
    const instance = mountAt(AppGlobalHost);
    expect(powerEl()?.getAttribute('data-state')).toBe(state);
    expect(disconnectEl()).toBeNull();
    unmount(instance);
  });

  it('a dropped link keeps the switched-off screen, without a Disconnect that could do nothing', () => {
    h.radioPowerOn = false;
    h.wsConnected = false;
    const instance = mountAt(AppGlobalHost, { isMobile: true });
    expect(powerEl()).not.toBeNull();
    expect(disconnectEl()).toBeNull();
    unmount(instance);
  });

  it('App gives the switched-off screen its phone/computer switch', async () => {
    h.radioPowerOn = false;
    const instance = mountAt(App);
    await settle();
    flushSync();
    expect(powerEl()).not.toBeNull();
    expect(disconnectEl()).toBeNull();
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 390 });
    window.dispatchEvent(new Event('resize'));
    flushSync();
    expect(disconnectEl()).not.toBeNull();
    unmount(instance);
  });

  // MOR-2876: the server started while the radio's serial port could not be
  // opened (radioHealth.likelyCause 'radio_not_connected'). The same overlay
  // says so and offers no Power ON, even where the profile declares one:
  // there is no port to send it through.
  it('shows the not-connected overlay without Power ON while the serial port cannot be opened', () => {
    h.radioHealth = { radioLink: 'reconnecting', likelyCause: 'radio_not_connected' };
    const instance = mountAt(AppGlobalHost);

    let overlay = powerEl();
    expect(overlay?.getAttribute('data-state')).toBe('not-connected');
    expect(overlay?.getAttribute('aria-label')).toBe('core.overlay.poweredOff.notConnectedLabel');
    expect(overlay?.querySelector('.power-off-label')?.textContent)
      .toBe('core.overlay.poweredOff.notConnectedLabel');
    expect(h.powerOnCommand).toBe(true);
    expect(overlay?.querySelector('.power-on-btn')).toBeNull();
    expect(overlay?.querySelector('.power-off-hint')).toBeNull();

    // The port opens but the radio stays silent: the server's verdict
    // becomes MOR-2841's, and so does the overlay, Power ON included.
    h.radioHealth = { radioLink: 'connected', likelyCause: 'radio_powered_off_likely' };
    h.notifyRuntime();
    flushSync();
    overlay = powerEl();
    expect(overlay?.getAttribute('data-state')).toBe('not-answering');
    expect(overlay?.querySelector('.power-on-btn')).not.toBeNull();

    unmount(instance);
  });

  it.each(['permission_denied', 'busy', 'not_found', 'timeout', 'unknown'])(
    'shows actionable serial %s diagnostics without exposing raw exception text', (code) => {
      h.radioHealth = {
        radioLink: 'reconnecting', likelyCause: 'radio_not_connected',
        lastError: `serial_${code}: EACCES`,
      };
      mountAt(AppGlobalHost);
      expect(powerEl()?.querySelector('[role="alert"]')?.textContent)
        .toContain(`core.overlay.serial.${code}`);
      expect(powerEl()?.querySelector('[role="alert"]')?.textContent).toContain('EACCES');
      expect(powerEl()?.querySelector('.power-on-btn')).toBeNull();
      h.radioPowerOn = true;
      h.notifyRuntime();
      flushSync();
      expect(powerEl()?.querySelector('[role="alert"]')?.textContent).toContain('EACCES');
      h.radioPowerOn = null;
      h.radioHealth.lastError = 'Permission denied token=secret';
      h.notifyRuntime();
      flushSync();
      expect(powerEl()?.textContent).not.toContain('token=secret');
      expect(powerEl()?.querySelector('[role="alert"]')).toBeNull();
    },
  );
});

describe('AppGlobalHost — authoritative TX source', () => {
  // MUTATION KILLED: rewiring `data-tx` to the command echo
  // (`runtime.state.ptt`) or to any layout-local derivation. The echo says
  // "not transmitting" here while the App-owned controller says the key is
  // down; the operator lamp must follow the controller.
  it('shows TX from the controller even when the state echo claims RX', () => {
    h.ptt = false;
    txHarness.emitServerSnapshot({ observedPtt: 'on' });
    const instance = mountAt(AppGlobalHost);
    expect(txEl()?.getAttribute('data-tx')).toBe('on');
    unmount(instance);
  });

  // MUTATION KILLED: the inverse rewire — an echo that claims TX while the
  // controller is idle must not light the authoritative lamp.
  it('stays dark when the state echo claims TX but the controller is idle', () => {
    h.ptt = true;
    txHarness.emitServerSnapshot({ observedPtt: 'off' });
    const instance = mountAt(AppGlobalHost);
    expect(txEl()).toBeNull();
    unmount(instance);
  });

  // MUTATION KILLED: collapsing the indication to `radioTx === 'on'` only.
  // `txRisk: 'uncertain'` means the browser may own the key without a
  // confirmed readback — the lamp must fail closed, not stay dark.
  // MOR-2671: it reads `TX` — never `TX?` — hollow-defined, with the
  // unconfirmed accessible sentence.
  it('fails closed while TX risk is uncertain', () => {
    txHarness.emitServerSnapshot({ observedPtt: 'unknown', releaseRequired: true });
    const instance = mountAt(AppGlobalHost);
    expect(txEl()?.getAttribute('data-tx')).toBe('uncertain');
    expect(txEl()?.textContent?.trim()).toBe('TX');
    expect(txEl()?.getAttribute('aria-label')).toBe('Transmit not confirmed');
    expect(txEl()?.getAttribute('aria-label')).not.toContain('?');
    expect(txEl()?.querySelector('.global-tx-lamp')?.classList.contains('hollow')).toBe(true);
    unmount(instance);
  });

  // MOR-5433 round 4: a FAILED release that still owes the release must
  // keep the possible-TX lamp lit (the pre-feature behaviour for uncertain
  // risk) until RX is verified — phase 'failed' with no intent must not
  // darken it. Kill-mutation: let 'failed' + null intent read as no claim.
  it('keeps the hollow lamp lit after a failed release that is still owed', () => {
    txHarness.emitServerSnapshot({ observedPtt: 'unknown', releaseRequired: true, lastError: 'release failed' });
    const instance = mountAt(AppGlobalHost);
    expect(txEl()?.getAttribute('data-tx')).toBe('uncertain');
    expect(txEl()?.querySelector('.global-tx-lamp')?.classList.contains('hollow')).toBe(true);
    unmount(instance);
  });

  // MOR-5433: a readback that said TX and then expires while the key is
  // still held keeps at least the hollow lamp — it must not fall back to
  // dark. The never-confirmed initial wait (last observation still
  // receive) stays dark as before, and verified RX turns the lamp off.
  // Kill-mutation: let held + unknown + uncertain risk read as `keying`.
  it('keeps at least the hollow lamp when a confirmed TX readback expires while held', () => {
    const instance = mountAt(AppGlobalHost);
    try {
      // Never confirmed yet: the initial confirmation wait stays dark.
      emitTx({ intent: 'ptt', observedPtt: 'off' });
      expect(txEl()).toBeNull();
      // Confirmed TX: the solid lamp.
      emitTx({ intent: 'ptt', observedPtt: 'on' });
      expect(txEl()?.getAttribute('data-tx')).toBe('on');
      expect(txEl()?.querySelector('.global-tx-lamp')?.classList.contains('hollow')).toBe(false);
      // Observation expires while the intent is still held: hollow, not dark.
      emitTx({ intent: 'ptt', observedPtt: 'unknown' });
      expect(txEl()?.getAttribute('data-tx')).toBe('uncertain');
      expect(txEl()?.querySelector('.global-tx-lamp')?.classList.contains('hollow')).toBe(true);
      // Verified RX: the lamp is off.
      emitTx({ intent: 'rx', observedPtt: 'off' });
      expect(txEl()).toBeNull();
    } finally {
      unmount(instance);
    }
  });

  // MOR-5457 producer-to-render: the server closes the control socket
  // while it reconnects the radio after an uncertain release. The last
  // claim must stay visible — at least hollow — through that gap, and
  // clear only once the new generation's state verifies RX.
  it('keeps at least the hollow lamp through a reconnect while a release is owed, clearing on verified RX', () => {
    txHarness.emitServerSnapshot({ intent: 'rx', observedPtt: 'on', releaseRequired: true, lastError: 'release failed' });
    const instance = mountAt(AppGlobalHost);
    try {
      expect(txEl()?.getAttribute('data-tx')).toBe('on');
      txHarness.emitStale();
      flushSync();
      expect(txEl()?.getAttribute('data-tx')).toBe('uncertain');
      expect(txEl()?.querySelector('.global-tx-lamp')?.classList.contains('hollow')).toBe(true);
      txHarness.emitServerSnapshot({ intent: 'rx', observedPtt: 'off', releaseRequired: false });
      flushSync();
      expect(txEl()).toBeNull();
    } finally {
      unmount(instance);
    }
  });

  // MOR-5457 (review): desktop-v2 suppresses this lamp in favour of its
  // own surface, and a real socket close removes that surface with the
  // capability view — the retained claim alone must bring back both the
  // warning and the release action here.
  it('shows the hollow lamp and UNKEY from the retained claim even when the layout owns TX indication', () => {
    txHarness.emitServerSnapshot({ intent: 'rx', observedPtt: 'on', releaseRequired: true, lastError: 'release failed' });
    const target = document.createElement('div');
    document.body.appendChild(target);
    const instance = mount(AppGlobalHost, { target, props: { showTxIndication: false } });
    try {
      expect(txEl()).toBeNull();
      txHarness.emitStale();
      flushSync();
      expect(txEl()?.getAttribute('data-tx')).toBe('uncertain');
      const unkey = document.querySelector<HTMLButtonElement>('[data-testid="global-tx-unkey"]')!;
      expect(unkey).not.toBeNull();
      expect(unkey.hasAttribute('data-rp-unkey')).toBe(true);
      unkey.click();
      expect(txHarness.trace()).toEqual([{ transport: 'http', operation: 'force_off' }]);
    } finally {
      unmount(instance);
    }
  });

  // MOR-6204 SAFETY: the force-off UNKEY must be reachable by pointer while
  // a modal window (the Memory window) covers the desktop UNKEY button and
  // the radio transmits. It reuses the existing force-off path and carries
  // the `data-tx-force-off` hook the dialog's key swallow honours. It is
  // never a way to KEY.
  it('shows the force-off UNKEY while a modal dialog covers the layout and the radio transmits', () => {
    txHarness.emitServerSnapshot({ intent: 'ptt', observedPtt: 'on' });
    const dialog = mountModalDialog();
    flushSync();
    const instance = mountAt(AppGlobalHost);
    try {
      expect(txEl()?.getAttribute('data-tx')).toBe('on');
      const unkey = document.querySelector<HTMLButtonElement>('[data-testid="global-tx-unkey"]');
      expect(unkey).not.toBeNull();
      expect(unkey?.hasAttribute('data-tx-force-off')).toBe(true);
      unkey!.click();
      expect(txHarness.trace()).toEqual([{ transport: 'http', operation: 'force_off' }]);
    } finally {
      unmount(instance);
      unmount(dialog);
      flushSync();
    }
  });

  // MOR-6204 SAFETY: a normal transmit with NO dialog open must look exactly
  // as before — the desktop UNKEY is uncovered, so no extra fixed button.
  it('adds no force-off UNKEY on transmit while no dialog is open', () => {
    txHarness.emitServerSnapshot({ intent: 'ptt', observedPtt: 'on' });
    const instance = mountAt(AppGlobalHost);
    try {
      expect(txEl()?.getAttribute('data-tx')).toBe('on');
      expect(document.querySelector('[data-testid="global-tx-unkey"]')).toBeNull();
    } finally {
      unmount(instance);
    }
  });

  // MOR-6204 SAFETY: closing the dialog under a held key removes the extra
  // button again — it belongs to the covered layout, not to the claim.
  it('drops the force-off UNKEY when the dialog closes under a held key', () => {
    txHarness.emitServerSnapshot({ intent: 'ptt', observedPtt: 'on' });
    const dialog = mountModalDialog();
    flushSync();
    const instance = mountAt(AppGlobalHost);
    try {
      expect(document.querySelector('[data-testid="global-tx-unkey"]')).not.toBeNull();
      unmount(dialog);
      flushSync();
      expect(document.querySelector('[data-testid="global-tx-unkey"]')).toBeNull();
    } finally {
      unmount(instance);
    }
  });

  // MOR-6204 SAFETY: a layout that owns its TX indication (desktop-v2)
  // still gets the global UNKEY while the radio transmits under a modal
  // dialog — its own UNKEY sits under the modal backdrop.
  it('shows the force-off UNKEY during transmit under a modal dialog even when the layout owns TX indication', () => {
    txHarness.emitServerSnapshot({ intent: 'ptt', observedPtt: 'on' });
    const dialog = mountModalDialog();
    flushSync();
    const target = document.createElement('div');
    document.body.appendChild(target);
    const instance = mount(AppGlobalHost, { target, props: { showTxIndication: false } });
    // `use:unkeyButton` attaches in an effect, not at template creation.
    flushSync();
    try {
      expect(txEl()).toBeNull();
      const unkey = document.querySelector<HTMLButtonElement>('[data-testid="global-tx-unkey"]');
      expect(unkey).not.toBeNull();
      unkey!.click();
      expect(txHarness.trace()).toEqual([{ transport: 'http', operation: 'force_off' }]);
    } finally {
      unmount(instance);
      unmount(dialog);
      flushSync();
    }
  });

  // MOR-6204 SAFETY: a latch PTT pressed just before the Memory window
  // opened is still "keying" — our key outstanding, the readback not on
  // yet, the last observation receive. That state lights no lamp and the
  // desktop UNKEY sits under the dialog's backdrop, so the global force-off
  // UNKEY shows for it too.
  it('shows the force-off UNKEY under a modal dialog while the key is still unconfirmed (keying)', () => {
    emitTx({ intent: 'ptt', observedPtt: 'off' }); // keying: no TX claim yet
    const dialog = mountModalDialog();
    flushSync();
    const instance = mountAt(AppGlobalHost);
    try {
      expect(txEl()).toBeNull(); // the keying state never lights the lamp
      const unkey = document.querySelector<HTMLButtonElement>('[data-testid="global-tx-unkey"]');
      expect(unkey).not.toBeNull();
      expect(unkey?.hasAttribute('data-tx-force-off')).toBe(true);
      unkey!.click();
      expect(txHarness.trace()).toEqual([{ transport: 'http', operation: 'force_off' }]);
    } finally {
      unmount(instance);
      unmount(dialog);
      flushSync();
    }
  });

  // MOR-6204 SAFETY: with no dialog open the unconfirmed key changes
  // nothing — the desktop UNKEY is uncovered, so no extra fixed button.
  it('adds no force-off UNKEY for an unconfirmed key while no dialog is open', () => {
    emitTx({ intent: 'ptt', observedPtt: 'off' });
    const instance = mountAt(AppGlobalHost);
    try {
      expect(txEl()).toBeNull();
      expect(document.querySelector('[data-testid="global-tx-unkey"]')).toBeNull();
    } finally {
      unmount(instance);
    }
  });

  // MOR-6204 SAFETY: plain receive has nothing to unkey — no force-off
  // control, and never a way to KEY.
  it('shows no force-off UNKEY while receiving', () => {
    txHarness.emitServerSnapshot({ intent: 'rx', observedPtt: 'off' });
    const instance = mountAt(AppGlobalHost);
    try {
      expect(document.querySelector('[data-testid="global-tx-unkey"]')).toBeNull();
    } finally {
      unmount(instance);
    }
  });

  it('shows no lamp through a reconnect while plain RX', () => {
    txHarness.emitServerSnapshot({ intent: 'rx', observedPtt: 'off', releaseRequired: false });
    const instance = mountAt(AppGlobalHost);
    try {
      expect(txEl()).toBeNull();
      txHarness.emitStale();
      flushSync();
      expect(txEl()).toBeNull();
    } finally {
      unmount(instance);
    }
  });

  it('keeps the solid lamp while a failed release is still owed and the readback says TX', () => {
    txHarness.emitServerSnapshot({ intent: 'rx', observedPtt: 'on', releaseRequired: true, lastError: 'release failed' });
    const instance = mountAt(AppGlobalHost);
    expect(txEl()?.getAttribute('data-tx')).toBe('on');
    expect(txEl()?.querySelector('.global-tx-lamp')?.classList.contains('hollow')).toBe(false);
    unmount(instance);
  });

  // MOR-2671: the confirmed lamp stays filled and named by its text alone.
  it('draws the confirmed TX lamp filled, with no unconfirmed accessible name', () => {
    txHarness.emitServerSnapshot({ observedPtt: 'on' });
    const instance = mountAt(AppGlobalHost);
    expect(txEl()?.getAttribute('data-tx')).toBe('on');
    expect(txEl()?.textContent?.trim()).toBe('TX');
    expect(txEl()?.hasAttribute('aria-label')).toBe(false);
    expect(txEl()?.querySelector('.global-tx-lamp')?.classList.contains('hollow')).toBe(false);
    unmount(instance);
  });

  // MUTATION KILLED: reading `snapshot()` once at init and never
  // subscribing — later authoritative transitions would never reach the lamp.
  it('tracks live controller transitions through the subscription', () => {
    const instance = mountAt(AppGlobalHost);
    expect(txEl()).toBeNull();
    emitTx({ observedPtt: 'unknown', releaseRequired: true });
    expect(txEl()?.getAttribute('data-tx')).toBe('uncertain');
    emitTx({ observedPtt: 'on' });
    expect(txEl()?.getAttribute('data-tx')).toBe('on');
    emitTx({ observedPtt: 'off', lastError: 'release-not-confirmed' });
    expect(txEl()).toBeNull();
    expect(faultEl()?.getAttribute('data-fault')).toBe('release-not-confirmed');
    unmount(instance);
  });
});

describe('App composition — one host above the presentation boundary', () => {
  it('hosts the global surfaces outside the layout subtree', async () => {
    const instance = mountAt(App);
    await settle();
    flushSync();

    const layout = document.querySelector('.layout-stub');
    expect(layout).not.toBeNull();
    expect(hostEl()).not.toBeNull();
    // MUTATION KILLED: mounting the host inside the layout again.
    expect(layout!.contains(hostEl())).toBe(false);
    expect(document.querySelectorAll('.toast-container')).toHaveLength(1);
    expect(h.onMessage).toHaveBeenCalledTimes(1);

    unmount(instance);
  });

  it('awaits delayed App bootstrap cleanup before completing remote teardown', async () => {
    let finishBootstrap!: (cleanup: () => Promise<void>) => void;
    let finishCleanup!: () => void;
    const cleanup = vi.fn(() => new Promise<void>((resolve) => { finishCleanup = resolve; }));
    h.bootstrap.mockReturnValueOnce(new Promise((resolve) => { finishBootstrap = resolve; }));
    const target = document.createElement('div');
    document.body.appendChild(target);
    let teardown: Promise<void> | undefined;
    const instance = mount(App, { target, props: { onRemoteTeardown: (finished: Promise<void>) => { teardown = finished; } } });
    flushSync();
    await unmount(instance);
    expect(teardown).toBeDefined();
    expect(h.disconnect).not.toHaveBeenCalled();
    finishBootstrap(cleanup);
    await vi.waitFor(() => expect(cleanup).toHaveBeenCalledOnce());
    expect(h.disconnect).not.toHaveBeenCalled();
    finishCleanup();
    await teardown;
    expect(h.disconnect).toHaveBeenCalledExactlyOnceWith({ automatic: true });
  });

  it('waits for actual App teardown before booting the replacement link', async () => {
    vi.doMock('../../component-kits.config', () => ({ default: {} }));
    vi.doMock('../component-kits/activation', () => ({ activateComponentKits: vi.fn() }));
    const { bootRemote } = await import('../boot');
    const { currentBundle } = await import('../lib/transport/transport-bundle');
    const { controllerClient } = await import('../lib/transport/controller-client');
    const loseController = vi.spyOn(controllerClient, 'lose');
    const link = () => {
      const api = new FakeDataChannel('api');
      const channels = new Map<string, FakeDataChannel>();
      return { api, channels, createChannel(label: string) {
        const channel = new FakeDataChannel(label);
        vi.spyOn(channel, 'close');
        channels.set(label, channel);
        return channel;
      } };
    };
    let releaseCleanup!: () => void;
    const cleanup = vi.fn(() => new Promise<void>((resolve) => { releaseCleanup = resolve; }));
    h.bootstrap.mockResolvedValueOnce(cleanup).mockResolvedValue(vi.fn());
    const target = document.createElement('div');
    target.id = 'app';
    document.body.appendChild(target);
    const first = link();
    const old = bootRemote(first, { onLinkLost: vi.fn() });
    await vi.waitFor(() => expect(h.bootstrap).toHaveBeenCalledTimes(1));
    await settle();
    const lateClose = first.api.onclose;
    const second = link();
    const next = bootRemote(second, { onLinkLost: vi.fn() });
    await vi.waitFor(() => expect(cleanup).toHaveBeenCalledOnce());
    expect(h.disconnect).not.toHaveBeenCalled();
    expect(h.bootstrap).toHaveBeenCalledTimes(1);
    releaseCleanup();
    await vi.waitFor(() => expect(h.bootstrap).toHaveBeenCalledTimes(2));
    expect(h.disconnect).toHaveBeenCalledExactlyOnceWith({ automatic: true });
    const audio = currentBundle().openChannel('audio');
    audio.open('', { protocols: ['rigplane-controller-v1.' + 'a'.repeat(64)], role: 'primary' });
    const losses = loseController.mock.calls.length;
    lateClose?.(new Event('close'));
    old.shutdown();
    expect(loseController).toHaveBeenCalledTimes(losses);
    expect(second.channels.get('audio')?.close).not.toHaveBeenCalled();
    expect(second.channels.get('audio-text')?.close).not.toHaveBeenCalled();
    next.shutdown();
    await vi.waitFor(() => expect(h.disconnect).toHaveBeenCalledTimes(2));
    loseController.mockRestore();
    vi.doUnmock('../../component-kits.config');
    vi.doUnmock('../component-kits/activation');
  });

  it('survives repeated presentation replacement without remount or resubscription', async () => {
    txHarness.emitServerSnapshot({ observedPtt: 'on', lastError: 'on-timeout' });
    const instance = mountAt(App);
    await settle();
    flushSync();

    const hostBefore = hostEl();
    const layoutBefore = document.querySelector('.layout-stub');
    expect(layoutBefore?.getAttribute('data-skin')).toBe('desktop-v2');
    expect(txEl()).toBeNull();

    // MOR-1060 made the swap asynchronous (the next presentation is loaded
    // lazily), so each hop settles the loader before asserting. The
    // assertions themselves are unchanged.
    const resize = async (width: number) => {
      Object.defineProperty(window, 'innerWidth', { configurable: true, value: width });
      window.dispatchEvent(new Event('resize'));
      flushSync();
      await settle();
      flushSync();
    };

    // A -> B -> A. Each hop genuinely destroys and recreates the layout.
    await resize(390);
    const layoutMobile = document.querySelector('.layout-stub');
    expect(layoutMobile?.getAttribute('data-skin')).toBe('mobile');
    expect(layoutMobile).not.toBe(layoutBefore);
    expect(txEl()?.getAttribute('data-tx')).toBe('on');
    await resize(1200);
    const layoutBack = document.querySelector('.layout-stub');
    expect(layoutBack?.getAttribute('data-skin')).toBe('desktop-v2');
    expect(layoutBack).not.toBe(layoutMobile);

    // The host is untouched by all of it: same node, same single
    // subscription, same pending authoritative TX/fault feedback.
    expect(hostEl()).toBe(hostBefore);
    expect(document.querySelectorAll('.toast-container')).toHaveLength(1);
    expect(h.onMessage).toHaveBeenCalledTimes(1);
    expect(h.offMessage).not.toHaveBeenCalled();
    expect(txEl()).toBeNull();
    expect(faultEl()?.getAttribute('data-fault')).toBe('on-timeout');

    unmount(instance);
  });

  it('releases the host exactly once on App teardown and stays inert afterwards', async () => {
    const instance = mountAt(App);
    await settle();
    flushSync();
    expect(txHarness.listenerCount()).toBe(1);

    unmount(instance);

    expect(txHarness.listenerCount()).toBe(0);
    expect(h.offMessage).toHaveBeenCalledTimes(1);
    expect(hostEl()).toBeNull();

    // A late controller emission after teardown must not resurrect any DOM.
    txHarness.emitServerSnapshot({ observedPtt: 'on', lastError: 'backend-dekeyed' });
    flushSync();
    expect(txEl()).toBeNull();
    expect(faultEl()).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// MOR-1240 — while the radio is powered off, the desktop status bar stays
// usable; a layout without a status bar keeps the full-screen overlay.
// The dependency is inverted (PR #3852 review): the host measures nothing —
// StatusBar publishes `--rp-status-bar-bottom` while mounted and the overlay
// only consumes it in CSS. The publish side is pinned in
// StatusBar.bottom-edge-publish.component.test.ts; jsdom does no layout, so
// what is assertable here is the CSS contract and the fallback.
// ---------------------------------------------------------------------------
describe('MOR-1240 — the powered-off overlay leaves the desktop status bar usable', () => {
  const read = (rel: string) => readFileSync(new URL(rel, import.meta.url), 'utf8');
  const BOTTOM_EDGE = '--rp-status-bar-bottom';
  const bottomEdge = () => document.documentElement.style.getPropertyValue(BOTTOM_EDGE);

  function mountHost() {
    const target = document.createElement('div');
    document.body.appendChild(target);
    const instance = mount(AppGlobalHost, { target });
    flushSync();
    return instance;
  }

  it('starts the overlay at the bar edge StatusBar publishes, through CSS alone', () => {
    h.radioPowerOn = false;
    // A mounted StatusBar (see the publish suite) is the only writer.
    document.documentElement.style.setProperty(BOTTOM_EDGE, '34px');
    const instance = mountHost();

    // MOR-3845: the top edge is the greater of the bar edge and the
    // reserved top chrome strip, so the bar never covers either.
    expect(powerEl()?.style.top)
      .toBe(`max(var(${BOTTOM_EDGE}, 0px), var(--rp-chrome-top, 0px))`);

    document.documentElement.style.removeProperty(BOTTOM_EDGE);
    unmount(instance);
  });

  it('keeps the full-screen overlay when no StatusBar is mounted', () => {
    h.radioPowerOn = false;
    const instance = mountHost();

    expect(powerEl()).not.toBeNull();
    // No bar publishes, so the variable is unset anywhere: the overlay's
    // top collapses to the 0px fallback — full-screen.
    expect(bottomEdge()).toBe('');
    expect(powerEl()?.style.top)
      .toBe(`max(var(${BOTTOM_EDGE}, 0px), var(--rp-chrome-top, 0px))`);

    unmount(instance);
  });

  it('keeps its Power ON confirmation request from the host', async () => {
    h.radioPowerOn = false;
    h.powerOn.mockResolvedValue(undefined);
    const instance = mountHost();
    const request = vi.fn(() => true);
    const release = bindHostUi({ connect: () => false, disconnect: () => false, disconnectRadio: () => false,
      setRadioPower: request, openRadioControls: () => false });

    powerEl()?.querySelector<HTMLButtonElement>('.power-on-btn')?.click();
    await settle();
    expect(request).toHaveBeenCalledWith(true, 'powered-off-overlay');
    expect(h.powerOn).not.toHaveBeenCalled();

    release();
    unmount(instance);
  });

  // The CSS contract the overlay relies on: StatusBar (and only StatusBar)
  // writes the document-level edge property, and the phone layout composes
  // no StatusBar at all — so it can never grow a top cut by accident.
  it('pins the edge contract: StatusBar publishes it; AppGlobalHost only consumes it in CSS; the phone layout mounts no bar', () => {
    const statusBar = read('../components-v2/layout/StatusBar.svelte');
    expect(statusBar).toMatch(/--rp-status-bar-bottom/);
    expect(statusBar).toMatch(/setProperty\(\s*BOTTOM_EDGE_PROPERTY/);
    expect(statusBar).not.toMatch(/data-status-bar/);

    const host = read('../AppGlobalHost.svelte');
    expect(host).toContain(`var(${BOTTOM_EDGE}, 0px)`);
    // The host must not measure: no DOM lookup for a bar, no observers.
    expect(host).not.toMatch(/querySelector[^)]*status-bar/);
    expect(host).not.toMatch(/ResizeObserver/);

    expect(read('../components-v2/layout/MobileRadioLayout.svelte'))
      .not.toMatch(/StatusBar\.svelte/);
  });

  it('App follows the bar: full-screen on the phone layout, which mounts no bar', async () => {
    h.radioPowerOn = false;
    const instance = mountAt(App);
    await settle();
    flushSync();

    const resize = async (width: number) => {
      Object.defineProperty(window, 'innerWidth', { configurable: true, value: width });
      window.dispatchEvent(new Event('resize'));
      flushSync();
      await settle();
      flushSync();
    };

    // The desktop stub in this harness mounts no bar: nothing ever
    // publishes the edge, so the overlay stays full-screen via the CSS
    // fallback across a layout swap.
    expect(bottomEdge()).toBe('');
    await resize(390);
    expect(document.querySelector('.layout-stub')?.getAttribute('data-skin')).toBe('mobile');
    expect(document.querySelector('.status-bar')).toBeNull();
    expect(bottomEdge()).toBe('');

    unmount(instance);
  });
});

describe('Layouts no longer own the App-global surfaces', () => {
  const read = (rel: string) => readFileSync(new URL(rel, import.meta.url), 'utf8');

  // MUTATION KILLED: re-introducing a layout-local Toast or power overlay,
  // which is how two disagreeing global surfaces get on screen at once.
  it.each([
    ['../components-v2/layout/RadioLayout.svelte'],
    ['../components-v2/layout/LcdLayout.svelte'],
    ['../components-v2/layout/MobileRadioLayout.svelte'],
  ])('%s hosts no Toast and no power-off overlay', (rel) => {
    const source = read(rel);
    expect(source).not.toMatch(/shared\/Toast\.svelte/);
    expect(source).not.toMatch(/<Toast\b/);
    expect(source).not.toMatch(/power-off-overlay/);
  });

  it('keeps the App composition root as the only mount point for the host', () => {
    // A mount is an import plus an element; a prose reference is neither.
    const mountsHost = (source: string) =>
      /import\s+AppGlobalHost\b/.test(source) && /<AppGlobalHost\b/.test(source);
    expect(mountsHost(read('../App.svelte'))).toBe(true);
    const hostMounts = [
      '../components-v2/layout/RadioLayout.svelte',
      '../components-v2/layout/LcdLayout.svelte',
      '../components-v2/layout/MobileRadioLayout.svelte',
    ].filter((rel) => mountsHost(read(rel)));
    expect(hostMounts).toEqual([]);
  });
});

// ---------------------------------------------------------------------------
// MOR-2997 — on the phone (360/390 px) the shared power overlay label wrapped
// onto two left-aligned lines starting at x = 0, while the icon stayed
// centred. jsdom does no layout, so what is assertable here is the CSS
// contract (the same source-read pin the MOR-1240 suite above uses): the
// label is centred, and the content keeps wrapped lines off the screen edges
// with the phone's usual overlay side inset, reused from MobileRadioLayout.
// A real-browser geometry pin was considered and rejected: focused CI runs
// only pytest/ruff/vitest, so a Playwright case would have no RED run.
// ---------------------------------------------------------------------------
describe('MOR-2997 — the phone power overlay label is centred with a side margin', () => {
  const read = (rel: string) => readFileSync(new URL(rel, import.meta.url), 'utf8');
  const host = () => read('../AppGlobalHost.svelte');

  // Every overlay variant shares this label element (powered-off,
  // not-answering, not-connected), so one centred rule covers all three.
  it('centres the shared overlay label under the icon', () => {
    expect(host()).toMatch(/\.power-off-label\s*\{[^}]*text-align:\s*center/);
  });

  it('keeps wrapped label lines off the screen edges with the phone side inset', () => {
    const source = host();
    expect(source).toMatch(
      /\.power-off-content\s*\{[^}]*padding-left:\s*max\(12px, env\(safe-area-inset-left, 0px\)\)/,
    );
    expect(source).toMatch(
      /\.power-off-content\s*\{[^}]*padding-right:\s*max\(12px, env\(safe-area-inset-right, 0px\)\)/,
    );
    expect(source).toMatch(/\.power-off-content\s*\{[^}]*max-width:\s*100%/);
  });

  // The inset is reused, not invented: MobileRadioLayout's floating phone
  // overlay (.m-mod-input-warning) carries the same left/right pair.
  it('reuses the inset from MobileRadioLayout instead of inventing a new value', () => {
    const phone = read('../components-v2/layout/MobileRadioLayout.svelte');
    expect(phone).toContain('max(12px, env(safe-area-inset-left, 0px))');
    expect(phone).toContain('max(12px, env(safe-area-inset-right, 0px))');
  });

  // The longest shipped overlay label across the three locales — the string
  // a 360 px check must size against.
  it('names the longest shipped overlay label across the three locales', () => {
    const keys = [
      'core.overlay.poweredOff.label',
      'core.overlay.poweredOff.notAnsweringLabel',
      'core.overlay.poweredOff.notConnectedLabel',
    ];
    let longest = { locale: '', key: '', length: -1 };
    for (const locale of ['en-US', 'ru-RU', 'ja-JP']) {
      const catalog = JSON.parse(read(`../lib/i18n/locales/${locale}.json`)) as Record<string, string>;
      for (const key of keys) {
        const text = catalog[key];
        if (text.length > longest.length) longest = { locale, key, length: text.length };
      }
    }
    expect(longest).toEqual({
      locale: 'ru-RU',
      key: 'core.overlay.poweredOff.notConnectedLabel',
      length: 55,
    });
  });
});

describe('the extension host learns which radio-link message is shown (MOR-5777)', () => {
  const notice = () => getHostSnapshot().radioLinkNotice;
  const change = (next: () => void) => { next(); h.notifyRuntime(); flushSync(); };

  it.each([
    ['powered_off', 'powered-off', () => { h.radioPowerOn = false; }],
    ['switched_off', 'not-answering', () => {
      h.radioPowerOn = true;
      h.radioHealth = { radioLink: 'connected', likelyCause: 'radio_powered_off_likely' };
    }],
    ['not_connected', 'not-connected', () => {
      h.radioPowerOn = null;
      h.radioHealth = { radioLink: 'reconnecting', likelyCause: 'radio_not_connected' };
    }],
  ] as const)('%s while its screen shows, null once the radio is back', (value, state, off) => {
    const instance = mountAt(AppGlobalHost);
    const seen: unknown[] = [];
    const stop = subscribeHostSnapshot((snapshot) => { seen.push(snapshot.radioLinkNotice); });
    const back = () => { h.radioPowerOn = true; h.radioHealth = null; };
    try {
      expect(notice()).toBeNull();
      change(off);
      expect(powerEl()?.getAttribute('data-state')).toBe(state);
      expect(notice()).toBe(value);

      change(back);
      expect(powerEl()).toBeNull();
      expect(notice()).toBeNull();

      expect(seen).toEqual([null, value, null]);
    } finally {
      stop();
      unmount(instance);
    }
  });

  it.each([
    ['stopped', 'operator_stop'],
    ['connecting', 'operator_stop'],
    ['still_busy', 'operator_stop'],
    ['later-core-state', null],
  ] as const)('a served stop of %s publishes %s; a screen over the page wins', (operatorStop, value) => {
    h.session = { busy: false, retryInSeconds: null, operatorStop };
    const instance = mountAt(AppGlobalHost);
    try {
      expect(document.querySelector('[data-testid="session-hold-status"]') !== null).toBe(value !== null);
      expect(notice()).toBe(value);
      change(() => { h.radioPowerOn = false; });
      expect(notice()).toBe('powered_off');
      change(() => { h.radioPowerOn = null; });
      expect(notice()).toBe(value);
      change(() => { h.session = { busy: false, retryInSeconds: null, operatorStop: null }; });
      expect(notice()).toBeNull();
    } finally {
      unmount(instance);
    }
  });

  it('radio_busy while the line counts down; a screen over the page wins; unmounted says nothing', () => {
    h.session = { busy: true, retryInSeconds: 30 };
    const instance = mountAt(AppGlobalHost);
    expect(document.querySelector('[data-testid="session-hold-status"]')).not.toBeNull();
    expect(notice()).toBe('radio_busy');

    change(() => { h.radioPowerOn = false; });
    expect(notice()).toBe('powered_off');
    change(() => { h.radioPowerOn = null; });
    expect(notice()).toBe('radio_busy');

    // The other publisher of the same snapshot leaves the message alone.
    publishHostSnapshot({ connected: true, power: null, powerSupported: false, layout: 'auto', theme: 'nord' });
    expect(getHostSnapshot()).toMatchObject({ theme: 'nord', radioLinkNotice: 'radio_busy' });

    change(() => { h.session = { busy: false, retryInSeconds: null }; });
    expect(document.querySelector('[data-testid="session-hold-status"]')).toBeNull();
    expect(notice()).toBeNull();

    change(() => { h.radioPowerOn = false; });
    expect(notice()).toBe('powered_off');
    unmount(instance);
    expect(notice()).toBeNull();
  });
});

describe('radio busy hold message (MOR-4884)', () => {
  it.each([
    ['en-US', 'The radio reports that it is in use. This can be another program or an earlier connection that has not ended yet. Trying again in 13 s.'],
    ['ru-RU', 'Радио отвечает, что занято. Возможно, с ним работает другая программа или ещё не закрылось прежнее соединение. Повторю через 13 с.'],
    ['ja-JP', '無線機は使用中と応答しています。別のプログラムが使用中か、以前の接続がまだ終了していない可能性があります。13 秒後に再試行します。'],
  ])('renders the live hold countdown in %s without a layout', (locale, expected) => {
    h.locale = locale;
    h.session = { busy: true, retryInSeconds: 12.5 };
    const instance = mountAt(AppGlobalHost);
    const notice = () => document.querySelector('[data-testid="session-hold-status"]');
    expect(notice()?.querySelector('span')?.textContent).toBe(expected);
    expect(notice()?.getAttribute('role')).toBe('status');
    h.session = { busy: true, retryInSeconds: 4.2 };
    h.notifyRuntime();
    flushSync();
    expect(notice()?.textContent).toContain('5');
    expect(notice()?.textContent).not.toContain('13');
    h.session = { busy: false, retryInSeconds: null };
    h.notifyRuntime();
    flushSync();
    expect(notice()).toBeNull();
    unmount(instance);
  });

  it.each([null, NaN, Infinity, -1])('does not invent a countdown from %s', (retryInSeconds) => {
    h.session = { busy: true, retryInSeconds };
    const instance = mountAt(AppGlobalHost);
    expect(document.querySelector('[data-testid="session-hold-status"]')).toBeNull();
    unmount(instance);
  });

  it('counts down between server updates and cleans up its timer', () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'performance'] });
    h.session = { busy: true, retryInSeconds: 30 };
    const instance = mountAt(AppGlobalHost);
    const notice = () => document.querySelector('[data-testid="session-hold-status"]');
    try {
      expect(notice()?.textContent).toContain('30 s.');
      vi.advanceTimersByTime(12_000);
      flushSync();
      expect(notice()?.textContent).toContain('18 s.');
      h.session = { busy: true, retryInSeconds: 4.2 };
      h.notifyRuntime();
      flushSync();
      expect(notice()?.textContent).toContain('5 s.');
      vi.advanceTimersByTime(5_000);
      flushSync();
      expect(notice()?.textContent).toContain('0 s.');
      h.session = { busy: false, retryInSeconds: null };
      h.notifyRuntime();
      flushSync();
      expect(notice()).toBeNull();
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      unmount(instance);
      flushSync();
      expect(vi.getTimerCount()).toBe(0);
      vi.useRealTimers();
    }
  });

  it('drops the old hold when the server connection is lost', () => {
    h.session = { busy: true, retryInSeconds: 30 };
    const instance = mountAt(AppGlobalHost);
    expect(document.querySelector('[data-testid="session-hold-status"]')).not.toBeNull();
    h.wsConnected = false;
    h.notifyRuntime();
    flushSync();
    expect(document.querySelector('[data-testid="session-hold-status"]')).toBeNull();
    unmount(instance);
  });
});

describe('stop trying and try again (MOR-6437)', () => {
  const COPY = {
    'en-US': {
      stop: 'Stop trying', again: 'Try again', connecting: 'Connecting to the radio…',
      stopTip: 'Stop the attempts to connect to the radio.', againTip: 'Try to connect to the radio again now.',
      stopped: 'RigPlane is not connected to the radio and is no longer trying to connect.',
      stillBusy: 'The radio is still in use. Another program may be using it, or an earlier connection has not ended yet. RigPlane is no longer trying to connect.',
    },
    'ru-RU': {
      stop: 'Прекратить попытки', again: 'Повторить', connecting: 'Подключаемся к радио…',
      stopTip: 'Прекратить попытки подключиться к радио.', againTip: 'Снова попробовать подключиться к радио сейчас.',
      stopped: 'RigPlane не подключён к радио и больше не пытается подключиться.',
      stillBusy: 'Радио всё ещё занято. Возможно, с ним работает другая программа или ещё не закрылось прежнее соединение. RigPlane больше не пытается подключиться.',
    },
    'ja-JP': {
      stop: '接続の試行をやめる', again: '再試行', connecting: '無線機に接続しています…',
      stopTip: '無線機への接続の試行を停止します。', againTip: '無線機への接続を今すぐもう一度試します。',
      stopped: 'RigPlaneは無線機に接続していません。接続の試行も停止しています。',
      stillBusy: '無線機はまだ使用中です。別のプログラムが使用しているか、以前の接続がまだ終了していない可能性があります。RigPlaneは接続の試行を停止しています。',
    },
  } as const;
  const text = () => document.querySelector('[data-testid="session-hold-status"] span')?.textContent;
  const button = () => document.querySelector<HTMLButtonElement>('[data-testid="session-hold-status"] button');
  const serve = (operatorStop: string | null, busy = false) => {
    h.session = { busy, retryInSeconds: busy ? 20 : null, operatorStop };
    h.notifyRuntime();
    flushSync();
  };

  it.each(Object.entries(COPY))('follows the served state in %s', (locale, copy) => {
    h.locale = locale;
    h.session = { busy: true, retryInSeconds: 20, operatorStop: null };
    const instance = mountAt(AppGlobalHost);
    expect(button()?.textContent).toBe(copy.stop);
    expect(button()?.title).toBe(copy.stopTip);
    serve('stopped');
    expect([text(), button()?.textContent]).toEqual([copy.stopped, copy.again]);
    expect(button()?.title).toBe(copy.againTip);
    serve('connecting');
    expect([text(), button()]).toEqual([copy.connecting, null]);
    serve('still_busy');
    expect([text(), button()?.textContent]).toEqual([copy.stillBusy, copy.again]);
    expect(button()?.title).toBe(copy.againTip);
    serve(null);
    expect(text()).toBeUndefined();
    unmount(instance);
  });

  it('sends one stop per press and one connect per press', async () => {
    let finish!: () => void;
    h.disconnectRadio.mockReset().mockReturnValue(new Promise<void>((resolve) => { finish = resolve; }));
    h.connectRadio.mockReset().mockResolvedValue(undefined);
    h.session = { busy: true, retryInSeconds: 20, operatorStop: null };
    const instance = mountAt(AppGlobalHost);
    button()!.click();
    button()!.click();
    expect(h.disconnectRadio).toHaveBeenCalledTimes(1);
    expect(h.connectRadio).not.toHaveBeenCalled();
    finish();
    await settle();
    serve('stopped');
    button()!.click();
    expect(h.connectRadio).toHaveBeenCalledTimes(1);
    expect(h.disconnectRadio).toHaveBeenCalledTimes(1);
    unmount(instance);
  });

  it('shows nothing from the loss of the server until the next one is up', () => {
    h.session = { busy: false, retryInSeconds: null, operatorStop: 'stopped' };
    const instance = mountAt(AppGlobalHost);
    expect(text()).toBe(COPY['en-US'].stopped);
    h.wsConnected = false;
    h.notifyRuntime();
    flushSync();
    expect(text()).toBeUndefined();
    h.wsConnected = true;
    serve(null);
    expect(text()).toBeUndefined();
    unmount(instance);
  });

  it('shows nothing for a state this page does not know', () => {
    h.session = { busy: false, retryInSeconds: null, operatorStop: 'later-core-state' };
    const instance = mountAt(AppGlobalHost);
    expect(text()).toBeUndefined();
    unmount(instance);
  });
});

// ---------------------------------------------------------------------------
// MOR-6352 — on a phone (430x932) the centred lamp/UNKEY/badge covers
// the toast stack. The host publishes the lower edge of what is shown as
// `--rp-global-tx-bottom`; Toast consumes it in `top` inside one narrow
// `@media` rule. jsdom does no layout, so these rows assert the published
// value per surface combination.
// ---------------------------------------------------------------------------
describe('MOR-6352 — the host publishes the top-centre stack lower edge for narrow toasts', () => {
  const PROP = '--rp-global-tx-bottom';
  const LAMP_EDGE = 'calc(var(--global-tx-top) + 24px)';
  const UNKEY_EDGE = 'calc(var(--global-tx-top) + 64px)';
  const FAULT_EDGE = 'calc(var(--global-tx-top) + 50px)';
  const UNKEY_AND_FAULT_EDGE = 'calc(var(--global-tx-top) + 90px)';
  const edge = () => (hostEl() as HTMLElement | null)?.style.getPropertyValue(PROP) ?? '';

  it('publishes the lamp edge for lamp only', () => {
    txHarness.emitServerSnapshot({ observedPtt: 'on' });
    const instance = mountAt(AppGlobalHost);
    try {
      expect(txEl()).not.toBeNull();
      expect(document.querySelector('[data-testid="global-tx-unkey"]')).toBeNull();
      expect(faultEl()).toBeNull();
      expect(edge()).toBe(LAMP_EDGE);
    } finally {
      unmount(instance);
    }
  });

  // MOR-5777: the fault badge used to lie on the UNKEY label (28px against
  // 30px top); it now sits below the button and the edge follows it.
  it.each([
    ['no fault', null, UNKEY_EDGE],
    ['a fault below it', 'release failed', UNKEY_AND_FAULT_EDGE],
  ])('publishes the UNKEY edge for lamp plus UNKEY with %s', (_name, lastError, expected) => {
    txHarness.emitServerSnapshot({ intent: 'rx', observedPtt: 'on', releaseRequired: true, lastError });
    const instance = mountAt(AppGlobalHost);
    try {
      txHarness.emitStale();
      flushSync();
      expect(txEl()).not.toBeNull();
      expect(document.querySelector('[data-testid="global-tx-unkey"]')).not.toBeNull();
      expect(faultEl()?.classList.contains('below-unkey') ?? false).toBe(lastError !== null);
      expect(edge()).toBe(expected);
    } finally {
      unmount(instance);
    }
  });

  // MOR-6204 + MOR-6352: the modal-dialog force-off UNKEY (no retained
  // claim) also pushes toasts below it — `hasUnkey` follows `showForceOff`,
  // not the retained claim alone.
  it('publishes the UNKEY edge for the modal-dialog UNKEY with no retained claim', () => {
    txHarness.emitServerSnapshot({ intent: 'ptt', observedPtt: 'on' });
    const dialog = mountModalDialog();
    flushSync();
    const instance = mountAt(AppGlobalHost);
    try {
      const unkey = document.querySelector<HTMLButtonElement>('[data-testid="global-tx-unkey"]');
      expect(unkey).not.toBeNull();
      expect(unkey?.hasAttribute('data-tx-force-off')).toBe(true);
      expect(unkey?.hasAttribute('data-rp-unkey')).toBe(true);
      expect(edge()).toBe(UNKEY_EDGE);
    } finally {
      unmount(instance);
      unmount(dialog);
      flushSync();
    }
  });

  it('publishes the fault edge for the fault badge with no lamp', () => {
    const instance = mountAt(AppGlobalHost);
    try {
      emitTx({ observedPtt: 'off', lastError: 'release-not-confirmed' });
      expect(txEl()).toBeNull();
      expect(faultEl()?.getAttribute('data-fault')).toBe('release-not-confirmed');
      expect(edge()).toBe(FAULT_EDGE);
    } finally {
      unmount(instance);
    }
  });

  it('publishes nothing with nothing shown', () => {
    const instance = mountAt(AppGlobalHost);
    try {
      expect(txEl()).toBeNull();
      expect(faultEl()).toBeNull();
      expect(['', '0px']).toContain(edge());
    } finally {
      unmount(instance);
    }
  });
});

// ── MOR-5777: the overlay covers the layout's PTT and UNKEY ─────────────────
//
// The control socket is open and the data are fresh, so only the overlay
// itself makes this host the last resort. What lies under the pointer is
// measured in the browser row (radio-switched-off.spec.ts): jsdom has no
// layout.
describe('TX lamp and UNKEY while the power overlay covers the layout (MOR-5777)', () => {
  const unkeyEl = () => document.querySelector<HTMLButtonElement>('[data-testid="global-tx-unkey"]');
  const OVERLAYS = {
    'switched off by its button': () => {
      h.radioPowerOn = true;
      h.radioHealth = { radioLink: 'connected', likelyCause: 'radio_powered_off_likely' };
    },
    'reported off': () => { h.radioPowerOn = false; },
  };
  const CLAIMS: ReadonlyArray<[string, ManagedAppTxServerSnapshot, string]> = [
    ['on-air', { intent: 'transmit', observedPtt: 'on' }, 'on'],
    ['owed', { intent: 'rx', observedPtt: 'unknown', releaseRequired: true }, 'uncertain'],
    ['owed-on-air', { intent: 'rx', observedPtt: 'on', releaseRequired: true }, 'on'],
    // The held key whose readback the refusing radio no longer gives.
    ['unconfirmed', { intent: 'transmit', observedPtt: 'unknown' }, 'uncertain'],
  ];
  const mountHost = (showTxIndication: boolean) => {
    const target = document.createElement('div');
    document.body.appendChild(target);
    const instance = mount(AppGlobalHost, { target, props: { showTxIndication } });
    flushSync();
    return instance;
  };

  for (const [cause, cover] of Object.entries(OVERLAYS)) {
    for (const showTxIndication of [false, true]) {
      it.each(CLAIMS)(
        `${cause}, layout lamp ${showTxIndication ? 'here' : 'its own'}: %s shows the lamp and one press on UNKEY releases`,
        (_claim, snapshot, look) => {
          emitTx(snapshot);
          const instance = mountHost(showTxIndication);
          try {
            // Before the overlay the layout's own UNKEY serves.
            expect(powerEl()).toBeNull();
            expect(unkeyEl()).toBeNull();

            cover();
            h.notifyRuntime();
            flushSync();
            expect(powerEl()).not.toBeNull();
            expect(txEl()?.getAttribute('data-tx')).toBe(look);
            const unkey = unkeyEl()!;
            expect(unkey).not.toBeNull();
            // Outside the dialog, so the dialog must not claim to be modal.
            expect(powerEl()!.contains(unkey)).toBe(false);
            expect(powerEl()!.hasAttribute('aria-modal')).toBe(false);
            unkey.focus();
            expect(document.activeElement).toBe(unkey);
            unkey.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, pointerId: 1 }));
            expect(txHarness.trace()).toEqual([{ transport: 'http', operation: 'force_off' }]);
          } finally {
            unmount(instance);
          }
        },
      );

      it(`${cause}, layout lamp ${showTxIndication ? 'here' : 'its own'}: plain receive shows no lamp and no UNKEY`, () => {
        emitTx({ observedPtt: 'off' });
        cover();
        const instance = mountHost(showTxIndication);
        try {
          expect(powerEl()?.getAttribute('aria-modal')).toBe('true');
          expect(txEl()).toBeNull();
          expect(unkeyEl()).toBeNull();
        } finally {
          unmount(instance);
        }
      });
    }
  }
});

// ── MOR-5766: the stop leaves on the pointer's way down ─────────────────────
//
// The same one shared press rule (`createUnkeyPress`) as the layout and the
// semantic surface, pinned against the real global button with real pointer
// events. Only `force_off` operations are counted below.
describe('global UNKEY press rule (MOR-5766)', () => {
  const OWED_ON_AIR = {
    intent: 'rx', observedPtt: 'on', releaseRequired: true, lastError: 'release failed',
  } as const;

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
  /** The detail-0 activation click the browser fires for Enter, Space, or `click()`. */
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
  const forceOffs = () => txHarness.trace().filter((t) => t.operation === 'force_off').length;

  /** Mounts the host with the retained owed claim, so the global UNKEY shows. */
  function mountOwed() {
    emitTx({ ...OWED_ON_AIR });
    const instance = mountAt(AppGlobalHost);
    txHarness.emitStale();
    flushSync();
    const unkey = document.querySelector<HTMLButtonElement>('[data-testid="global-tx-unkey"]')!;
    expect(unkey).not.toBeNull();
    return { instance, unkey };
  }

  it('press and release: one stop', () => {
    const { instance, unkey } = mountOwed();
    try {
      down(unkey);
      expect(forceOffs()).toBe(1);
      upOn(unkey);
      pointerClick(unkey);
      expect(forceOffs()).toBe(1);
    } finally {
      unmount(instance);
    }
  });

  it('press, element removed, release elsewhere: one stop', () => {
    const { instance, unkey } = mountOwed();
    down(unkey);
    expect(forceOffs()).toBe(1);
    unmount(instance);
    upOn(document);
    expect(forceOffs()).toBe(1);
  });

  it.each(['Enter', ' '] as const)('%s: one stop', (key) => {
    const { instance, unkey } = mountOwed();
    try {
      keyPress(unkey, key);
      expect(forceOffs()).toBe(1);
    } finally {
      unmount(instance);
    }
  });

  it('click(): one stop', () => {
    const { instance, unkey } = mountOwed();
    try {
      activate(unkey);
      expect(forceOffs()).toBe(1);
    } finally {
      unmount(instance);
    }
  });

  it('pointer down on another key, up and click on UNKEY: no stop', () => {
    const { instance, unkey } = mountOwed();
    const other = document.createElement('button');
    other.textContent = 'other';
    document.body.appendChild(other);
    try {
      // A real pointer click lands on the element under the lifted finger.
      down(other);
      upOn(unkey);
      pointerClick(unkey);
      expect(forceOffs()).toBe(0);
    } finally {
      unmount(instance);
    }
  });

  it('press, drag off, then Enter: two stops in all', () => {
    const { instance, unkey } = mountOwed();
    try {
      down(unkey);
      expect(forceOffs()).toBe(1);
      upOn(document.body);
      keyPress(unkey, 'Enter');
      expect(forceOffs()).toBe(2);
    } finally {
      unmount(instance);
    }
  });

  it('secondary mouse button: no stop', () => {
    const { instance, unkey } = mountOwed();
    try {
      down(unkey, { button: 2, pointerId: 2 });
      upOn(unkey, { button: 2, pointerId: 2 });
      unkey.dispatchEvent(new MouseEvent('click', { bubbles: true, button: 2 }));
      flushSync();
      expect(forceOffs()).toBe(0);
    } finally {
      unmount(instance);
    }
  });
});
