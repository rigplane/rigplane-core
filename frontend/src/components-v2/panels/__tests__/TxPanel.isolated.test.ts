import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { mount, unmount, flushSync } from 'svelte';
import { getLocale, setLocale } from '$lib/i18n';
import { txStatusColor } from '../tx-utils';
import type { ManagedAppTxController } from '$lib/runtime/tx-controller/managed-app-host';
import { ManagedAppTxHarness } from '$lib/runtime/tx-controller/__tests__/support/managed-app-tx-harness';

// ---------------------------------------------------------------------------
// txStatusColor
// ---------------------------------------------------------------------------

describe('txStatusColor', () => {

  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

it('returns danger red when tuning', () => {
    expect(txStatusColor(true, true)).toBe('var(--v2-tx-tuning)');
  });

  it('returns danger red when tuning even if active is false', () => {
    expect(txStatusColor(false, true)).toBe('var(--v2-tx-tuning)');
  });

  it('returns TX orange when active and not tuning', () => {
    expect(txStatusColor(true, false)).toBe('var(--v2-tx-active)');
  });

  it('returns muted color when inactive and not tuning', () => {
    expect(txStatusColor(false, false)).toBe('var(--v2-tx-idle)');
  });

  it('tuning takes priority over active', () => {
    // tuning=true always wins, regardless of active
    expect(txStatusColor(true, true)).toBe('var(--v2-tx-tuning)');
    expect(txStatusColor(false, true)).toBe('var(--v2-tx-tuning)');
  });
});

// ---------------------------------------------------------------------------
// TxPanel component
// ---------------------------------------------------------------------------

const mockProps = {
  txActive: false,
  txActiveAvailable: true,
  rfPower: 0.5,
  rfPowerScale: { max: 1, wattsAtFull: null as number | null },
  micGain: 128,
  atuActive: false,
  atuTuning: false,
  voxActive: false,
  compActive: false,
  compLevel: 64,
  monActive: false,
  monLevel: 64,
  driveGain: 128,
  hasTx: true,
  hasTuner: true,
  hasMonitor: true,
};

const mockHandlers = {
  onRfPowerChange: vi.fn(),
  onMicGainChange: vi.fn(),
  onAtuToggle: vi.fn(),
  onAtuTune: vi.fn(),
  onVoxToggle: vi.fn(),
  onCompToggle: vi.fn(),
  onCompLevelChange: vi.fn(),
  onMonToggle: vi.fn(),
  onMonLevelChange: vi.fn(),
  onDriveGainChange: vi.fn(),
};

const feedbackAccess = vi.hoisted(() => vi.fn());
const feedbackControls = {
  micGain: 'mic-gain',
  driveGain: 'drive-gain',
  compressorLevel: 'compressor-level',
  monitorGain: 'monitor-level',
} as const;

vi.mock('$lib/runtime/adapters/panel-adapters', () => ({
  deriveTxProps: () => mockProps,
  getTxHandlers: () => mockHandlers,
  getTxAuxControlFeedback: (field: keyof typeof feedbackControls) => {
    feedbackAccess(field);
    const confirmed = field === 'compressorLevel' || field === 'monitorGain' ? 64 : 128;
    return {
      confirmed, target: null, requestedTarget: null, phase: 'idle', busy: false,
      availability: 'available', outcome: null, lifecycleId: null, transitionId: null,
      sessionEpoch: 1, scope: { control: feedbackControls[field], receiver: 0 },
      repeatPolicy: 'latest-target-wins',
    };
  },
  // MOR-2910: RF power joined the bound lanes — its confirmed reading travels
  // the shared lane (driven by the same `rfPower` prop the display cases set).
  getRfPowerControlFeedback: () => ({
    confirmed: mockProps.rfPower, target: null, requestedTarget: null,
    phase: 'idle', busy: false, availability: 'available', outcome: null,
    lifecycleId: null, transitionId: null, sessionEpoch: 1,
    scope: { control: 'rf-power', receiver: 0 }, repeatPolicy: 'latest-target-wins',
  }),
}));

const txHost = vi.hoisted(() => ({ current: undefined as unknown as ManagedAppTxController }));

vi.mock('$lib/runtime/tx-controller/managed-app-host', () => ({
  getManagedAppTxController: () => txHost.current,
}));

// MOR-617: TxPanel mounts ModInputTxWarning, whose real adapter pulls in the
// real transport/stores. Mock it so this fast-pool test never pins those
// modules in the shared (isolate: false) cache — see vite.config.ts / #771.
// MOR-617: the guard mock stays mutable so the MOR-6283 tests can show the
// warning on demand; the handlers stay stable fakes.
const mockGuardProps = vi.hoisted(() => ({ visible: false, sourceLabel: null as string | null }));
const mockGuardHandlers = vi.hoisted(() => ({ onSetLan: vi.fn(), onDismiss: vi.fn() }));

vi.mock('$lib/runtime/adapters/mod-input-tx-guard.svelte', () => ({
  deriveModInputTxGuardProps: () => ({ ...mockGuardProps }),
  getModInputTxGuardHandlers: () => mockGuardHandlers,
}));

// MOR-618: same #771 rationale for the auto LAN MOD-input toggle adapter.
const mockAutoLanProps = vi.hoisted(() => ({ available: false, enabled: false }));
const mockSetAutoLan = vi.hoisted(() => vi.fn());

vi.mock('$lib/runtime/adapters/mod-input-auto.svelte', () => ({
  deriveAutoLanModInputProps: () => ({ ...mockAutoLanProps }),
  setAutoLanModInputEnabled: mockSetAutoLan,
}));

import { runtime } from '$lib/runtime';
import TxPanel from '../TxPanel.svelte';
import txPanelSource from '../TxPanel.svelte?raw';
import { toTxProps } from '$lib/runtime/props/panel-props';

let tx: ManagedAppTxHarness;
let components: ReturnType<typeof mount>[] = [];

function mountPanel(overrides?: Partial<typeof mockProps>, showManagedTotControl = false) {
  if (overrides) Object.assign(mockProps, overrides);
  const t = document.createElement('div');
  document.body.appendChild(t);
  const component = mount(TxPanel, { target: t, props: { showManagedTotControl } });
  flushSync();
  components.push(component);
  return t;
}

function openTxSettings(container: HTMLElement) {
  const btn = Array.from(container.querySelectorAll<HTMLButtonElement>('.v2-control-button'))
    .find((b) => b.textContent?.includes('LEVELS'));
  btn?.click();
  flushSync();
}

function rfPowerValue(container: HTMLElement): string {
  const header = Array.from(container.querySelectorAll('.vc-header')).find(
    (h) => h.querySelector('.vc-label')?.textContent === 'RF Power',
  );
  if (!header) throw new Error('ValueControl labeled "RF Power" not found');
  return header.querySelector('.vc-value')?.textContent ?? '';
}

beforeEach(() => {
  components = [];
  tx = new ManagedAppTxHarness();
  txHost.current = tx.controller;
  Object.assign(mockProps, {
    txActive: false, txActiveAvailable: true, rfPower: 0.5, rfPowerScale: { max: 1, wattsAtFull: null }, micGain: 128,
    atuActive: false,
    atuTuning: false, voxActive: false, compActive: false, compLevel: 64,
    monActive: false, monLevel: 64, driveGain: 128,
    hasTx: true, hasTuner: true, hasMonitor: true,
  });
  mockHandlers.onRfPowerChange = vi.fn();
  mockHandlers.onMicGainChange = vi.fn();
  mockHandlers.onAtuToggle = vi.fn();
  mockHandlers.onAtuTune = vi.fn();
  mockHandlers.onVoxToggle = vi.fn();
  mockHandlers.onCompToggle = vi.fn();
  mockHandlers.onCompLevelChange = vi.fn();
  mockHandlers.onMonToggle = vi.fn();
  mockHandlers.onMonLevelChange = vi.fn();
  mockHandlers.onDriveGainChange = vi.fn();
  mockAutoLanProps.available = false;
  mockAutoLanProps.enabled = false;
  mockSetAutoLan.mockReset();
  mockGuardProps.visible = false;
  mockGuardProps.sourceLabel = null;
  mockGuardHandlers.onSetLan.mockReset();
  mockGuardHandlers.onDismiss.mockReset();
  feedbackAccess.mockClear();
});

afterEach(() => {
  components.forEach((c) => unmount(c));
  expect(tx.listenerCount()).toBe(0);
  document.body.innerHTML = '';
});

describe('panel structure', () => {
  it('owns feedback bindings for the four raw TX controls plus RF power (MOR-2910)', () => {
    mountPanel({ compActive: true, monActive: true });
    expect(new Set(feedbackAccess.mock.calls.map(([field]) => field))).toEqual(new Set([
      'micGain', 'driveGain', 'compressorLevel', 'monitorGain',
    ]));
    expect(txPanelSource.match(/binding=\{(?:mic|drive|comp|mon|rfPower)\w*Binding\}/g)).toHaveLength(5);
    // MOR-2910 closes the deferred A12 rfPower fix: RF power is bound now.
    expect(txPanelSource).toContain('binding={rfPowerBinding}');
    expect(txPanelSource).not.toMatch(/stores\/(commands|radio)|sendCommand|dispatchRadioIntent/);
    for (const seam of ['ptt.down(at)', 'ptt.up(at)', 'onAtuTune', 'onCompToggle', 'onMonToggle']) {
      expect(txPanelSource).toContain(seam);
    }
  });

  it('mounts the managed TOT fallback only when explicitly requested', () => {
    let t = mountPanel();
    expect(t.querySelector('[data-testid="managed-tot-control"]')).toBeNull();
    unmount(components.pop()!);

    t = mountPanel(undefined, true);
    expect(t.querySelector('[data-testid="managed-tot-control"]')).not.toBeNull();
  });

  it('renders managed TX unknown instead of legacy RX', () => {
    tx.emitStale();
    const t = mountPanel();
    const strip = t.querySelector('.tx-strip');
    expect(strip?.getAttribute('data-rf')).toBe('unknown');
    expect(strip?.textContent?.trim()).toBe('');
  });

  it('does not source TX ACTIVE from legacy txActive', () => {
    tx.emitStale();
    const t = mountPanel({ txActive: true });
    const strip = t.querySelector('.tx-strip');
    expect(strip?.getAttribute('data-rf')).toBe('unknown');
    expect(strip?.textContent?.trim()).toBe('');
  });

  it('renders Mic Gain slider', () => {
    const t = mountPanel();
    openTxSettings(t);
    const labels = Array.from(t.querySelectorAll('.vc-label'));
    expect(labels.some((el) => el.textContent === 'Mic Gain')).toBe(true);
  });

  it('renders a known RF Power exactly as before', () => {
    const t = mountPanel({ rfPower: 0.5 });
    openTxSettings(t);
    expect(rfPowerValue(t)).toBe('50%');
  });

  it('scales the watts-native RF Power range to the band the projection gives (MOR-3634)', () => {
    const slider = (t: HTMLElement) => t.querySelector<HTMLElement>('[role="slider"][aria-label="RF Power"]');
    const full = mountPanel({ rfPower: 0.5 });
    openTxSettings(full);
    expect(slider(full)?.getAttribute('aria-valuemax')).toBe('1');
    const narrowed = mountPanel({ rfPower: 0.5, rfPowerScale: { max: 0.75, wattsAtFull: null } });
    openTxSettings(narrowed);
    expect(slider(narrowed)?.getAttribute('aria-valuemax')).toBe('0.75');
    expect(rfPowerValue(narrowed)).toBe('50%');
  });

  it('labels the raw-percent RF Power in watts of the band and keeps the full range (MOR-3634)', () => {
    const t = mountPanel({ rfPower: 0.5, rfPowerScale: { max: 1, wattsAtFull: 10 } });
    openTxSettings(t);
    expect(t.querySelector('[role="slider"][aria-label="RF Power"]')?.getAttribute('aria-valuemax')).toBe('1');
    expect(rfPowerValue(t)).toBe('5W');
  });

  it('renders a non-finite RF Power as an empty slot, never NaN', () => {
    const t = mountPanel({ rfPower: Number.NaN });
    openTxSettings(t);
    const value = rfPowerValue(t);
    expect(value).toBe('');
    expect(value).not.toContain('NaN');
    expect(value).not.toMatch(/-{2,}/);
  });

  it('renders no fabricated 50% for a rig that never reported powerLevel (MOR-2658)', () => {
    // End to end through the real projection: a connected rig with no
    // powerLevel field and no fieldStatus entry reads as available (the
    // legacy no-entry fallback in field-status.ts), so the old `?? 0.5`
    // arrived as a KNOWN 0.5 and printed "50%" with a half fill. The
    // source now reports NaN for exactly that rig.
    const props = toTxProps({ active: 'MAIN', main: {} } as any, { tx: true, capabilities: [] } as any);
    expect(props.rfPowerAvailable).toBe(true);
    const t = mountPanel({ rfPower: props.rfPower });
    openTxSettings(t);
    expect(rfPowerValue(t)).toBe('');
    const hbar = Array.from(t.querySelectorAll<HTMLElement>('.vc-hbar')).find(
      (h) => h.querySelector('.vc-label')?.textContent === 'RF Power',
    );
    expect(hbar?.getAttribute('style')).toContain('--vc-fill-percent: 0%');
    expect(hbar?.querySelector('[role="slider"]')?.hasAttribute('aria-valuenow')).toBe(false);
  });

  it('keeps the RF Power value in its reserved level slot', () => {
    const t = mountPanel({ rfPower: 0.5 });
    openTxSettings(t);
    const header = Array.from(t.querySelectorAll('.vc-header')).find(
      (h) => h.querySelector('.vc-label')?.textContent === 'RF Power',
    );
    expect(header?.closest('.tx-level-slot')).not.toBeNull();
    const rule = txPanelSource.match(/\.tx-level-slot :global\(\.vc-value\) \{([^}]*)\}/)?.[1] ?? '';
    expect(rule, 'the RF Power value keeps a reserved box').toContain('min-width:');
  });

  it('preserves the level order and illuminated orange presentation', () => {
    const t = mountPanel({ compActive: true, monActive: true });
    openTxSettings(t);
    expect([...t.querySelectorAll('.vc-label')].map((node) => node.textContent)).toEqual([
      'RF Power', 'Mic Gain', 'Comp Level', 'Mon Level', 'Drive Gain',
    ]);
    const txLevels = [...t.querySelectorAll<HTMLElement>('.vc-hbar')].slice(1);
    expect(txLevels).toHaveLength(4);
    for (const level of txLevels) {
      expect(level.classList.contains('hw-illum')).toBe(true);
      expect(level.getAttribute('style')).toContain('--vc-accent: var(--v2-accent-orange)');
    }
  });

  it('renders ATU toggle', () => {
    const t = mountPanel();
    const buttons = Array.from(t.querySelectorAll('.v2-control-button'));
    expect(buttons.some((el) => el.textContent?.trim().startsWith('TUNE'))).toBe(true);
  });

  it('renders TUNE button', () => {
    const t = mountPanel();
    const buttons = Array.from(t.querySelectorAll('.v2-control-button'));
    expect(buttons.some((el) => el.textContent?.trim().startsWith('TUNE'))).toBe(true);
  });

  it('renders VOX toggle', () => {
    const t = mountPanel();
    const buttons = Array.from(t.querySelectorAll('.v2-control-button'));
    expect(buttons.some((el) => el.textContent?.trim() === 'VOX')).toBe(true);
  });

  it('renders COMP toggle', () => {
    const t = mountPanel();
    const buttons = Array.from(t.querySelectorAll('.v2-control-button'));
    expect(buttons.some((el) => el.textContent?.trim().startsWith('COMP'))).toBe(true);
  });

  it('renders MON toggle', () => {
    const t = mountPanel();
    const buttons = Array.from(t.querySelectorAll('.v2-control-button'));
    expect(buttons.some((el) => el.textContent?.trim().startsWith('MON'))).toBe(true);
  });
});

describe('hasTx gating', () => {
  it('renders panel content when hasTx prop is true', () => {
    const t = mountPanel({ hasTx: true });
    expect(t.querySelector('.tx-panel')).not.toBeNull();
  });

  it('hides panel content when hasTx prop is false', () => {
    const t = mountPanel({ hasTx: false });
    expect(t.querySelector('.tx-panel')).toBeNull();
  });
});

describe('COMP slider visibility', () => {
  it('does not render Comp Level slider when compActive is false', () => {
    const t = mountPanel();
    const labels = Array.from(t.querySelectorAll('.vc-label')).map((el) => el.textContent);
    expect(labels).not.toContain('Comp Level');
  });

  it('renders Comp Level slider when compActive is true', () => {
    const t = mountPanel({ compActive: true });
    openTxSettings(t);
    const labels = Array.from(t.querySelectorAll('.vc-label')).map((el) => el.textContent);
    expect(labels).toContain('Comp Level');
  });
});

describe('MON slider visibility', () => {
  it('does not render Mon Level slider when monActive is false', () => {
    const t = mountPanel();
    const labels = Array.from(t.querySelectorAll('.vc-label')).map((el) => el.textContent);
    expect(labels).not.toContain('Mon Level');
  });

  it('renders Mon Level slider when monActive is true', () => {
    const t = mountPanel({ monActive: true });
    openTxSettings(t);
    const labels = Array.from(t.querySelectorAll('.vc-label')).map((el) => el.textContent);
    expect(labels).toContain('Mon Level');
  });
});

describe('auto LAN MOD-input toggle (MOR-618, hidden by MOR-6283)', () => {
  it('is hidden when the adapter reports unavailable', () => {
    const t = mountPanel();
    openTxSettings(t);
    expect(t.querySelector('[data-testid="auto-lan-toggle"]')).toBeNull();
  });

  it('stays hidden even when the adapter reports available', () => {
    mockAutoLanProps.available = true;
    mockAutoLanProps.enabled = true;
    const t = mountPanel();
    openTxSettings(t);
    expect(t.querySelector('[data-testid="auto-lan-toggle"]')).toBeNull();
    expect(mockSetAutoLan).not.toHaveBeenCalled();
  });

  it('keeps the MOD-input warning with its Set LAN button (MOR-617)', () => {
    mockAutoLanProps.available = true;
    mockGuardProps.visible = true;
    mockGuardProps.sourceLabel = 'USB';
    const t = mountPanel();
    openTxSettings(t);
    expect(t.querySelector('[data-testid="mod-input-tx-warning"]')).not.toBeNull();
    expect(t.querySelector('[data-testid="mod-input-set-lan"]')).not.toBeNull();
    expect(t.querySelector('[data-testid="auto-lan-toggle"]')).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// TX levels dialog geometry (MOR-4596 / MOR-3845)
// ---------------------------------------------------------------------------

describe('TX levels dialog geometry (MOR-4596)', () => {
  function styleOf(t: HTMLElement): Record<string, string> {
    const raw = t.querySelector<HTMLElement>('.tx-modal')?.getAttribute('style') ?? '';
    return Object.fromEntries(
      raw.split(';').map((part) => part.trim()).filter(Boolean).map((part) => {
        const at = part.indexOf(':');
        return [part.slice(0, at).trim(), part.slice(at + 1).trim()];
      }),
    );
  }

  function anchorPanelBottom(t: HTMLElement, bottom: number): void {
    const panel = t.querySelector<HTMLElement>('.tx-panel');
    if (!panel) throw new Error('TxPanel root not found');
    panel.getBoundingClientRect = () => ({
      x: 20, y: bottom - 40, top: bottom - 40, bottom, left: 20, right: 260,
      width: 240, height: 40, toJSON: () => ({}),
    });
  }

  afterEach(() => {
    document.documentElement.style.removeProperty('--rp-chrome-top');
  });

  it('caps the dialog to the viewport below the anchor and scrolls its rows', () => {
    document.documentElement.style.setProperty('--rp-chrome-top', '48px');
    const t = mountPanel();
    anchorPanelBottom(t, 300);
    openTxSettings(t);
    const style = styleOf(t);
    expect(style['overflow-y']).toBe('auto');
    const top = Number.parseFloat(style.top);
    expect(top).toBe(306); // anchor bottom + 6, below the 48px chrome
    // max-height keeps the bottom edge at viewport floor - 8px, whatever the content.
    const cap = Number.parseFloat(style['max-height'].match(/- ([\d.]+)px/)?.[1] ?? '');
    expect(Number.isFinite(cap)).toBe(true);
    expect(top + (window.innerHeight - cap)).toBeLessThanOrEqual(window.innerHeight - 8);
  });

  it('never opens above the shell chrome (MOR-3845)', () => {
    document.documentElement.style.setProperty('--rp-chrome-top', '48px');
    const t = mountPanel();
    anchorPanelBottom(t, 40); // anchor strip sits under the chrome
    openTxSettings(t);
    const top = Number.parseFloat(styleOf(t).top);
    expect(top).toBe(56); // chromeTop + 8
  });

  it('keeps the dialog usable when the anchor sits at the viewport floor (phone TX sheet)', () => {
    const t = mountPanel();
    anchorPanelBottom(t, window.innerHeight - 4);
    openTxSettings(t);
    const style = styleOf(t);
    const top = Number.parseFloat(style.top);
    const cap = Number.parseFloat(style['max-height'].match(/- ([\d.]+)px/)?.[1] ?? '');
    expect(top).toBeGreaterThanOrEqual(8);
    expect(top).toBeLessThanOrEqual(window.innerHeight - 8 - 160);
    // At least 160px of the dialog stay reachable above the viewport floor.
    expect(window.innerHeight - cap).toBeGreaterThanOrEqual(160);
    expect(top + (window.innerHeight - cap)).toBeLessThanOrEqual(window.innerHeight - 8);
  });
});

describe('tuning state', () => {
  it('adds tuning class to TUNE button when atuTuning is true', () => {
    const t = mountPanel({ atuTuning: true });
    const buttons = Array.from(t.querySelectorAll('.v2-control-button'));
    expect(buttons.some((el) => el.textContent?.trim().startsWith('TUNING'))).toBe(true);
  });

  it('does not add tuning class when atuTuning is false', () => {
    const t = mountPanel();
    const buttons = Array.from(t.querySelectorAll('.v2-control-button'));
    expect(buttons.some((el) => el.textContent?.trim() === 'TUNE')).toBe(true);
  });
});

describe('callbacks', () => {

  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('calls onAtuTune when TUNE button is clicked', () => {
    const t = mountPanel();
    const buttons = Array.from(t.querySelectorAll<HTMLElement>('.v2-control-button'));
    const tuneBtn = buttons.find((el) => el.textContent?.trim().startsWith('TUNE'));
    tuneBtn?.click();
    expect(mockHandlers.onAtuTune).toHaveBeenCalledOnce();
  });

  it('calls onMicGainChange when Mic Gain slider changes', () => {
    const t = mountPanel();
    // Open the settings modal to reveal sliders
    const levelsBtn = Array.from(t.querySelectorAll<HTMLElement>('.v2-control-button'))
      .find((b) => b.textContent?.includes('LEVELS'));
    levelsBtn?.click();
    flushSync();
    // Find the Mic Gain slider (second [role="slider"], after RF Power)
    const sliders = t.querySelectorAll<HTMLElement>('[role="slider"]');
    const micSlider = sliders[1]; // RF Power is [0], Mic Gain is [1]
    if (micSlider) {
      micSlider.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    }
    vi.advanceTimersByTime(60);

    expect(mockHandlers.onMicGainChange).toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// PTT — driven entirely by the App TX controller (MOR-1011)
// ---------------------------------------------------------------------------

describe('PTT via the App TX controller (MOR-1011)', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  const button = (t: HTMLElement) => t.querySelector<HTMLButtonElement>('.ptt-button')!;
  const label = (t: HTMLElement) => button(t).textContent?.trim();
  const down = (t: HTMLElement) => {
    button(t).dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
    flushSync();
  };
  const up = (t: HTMLElement) => {
    button(t).dispatchEvent(new PointerEvent('pointerup', { bubbles: true }));
    flushSync();
  };
  it('emits the exact WS pair for an ordinary press/release', () => {
    const t = mountPanel();
    down(t);
    expect(tx.trace()).toEqual([{ transport: 'ws', operation: 'ptt_on' }]);
    up(t);
    vi.advanceTimersByTime(299);
    expect(tx.trace()).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(tx.trace()).toEqual([
      { transport: 'ws', operation: 'ptt_on' },
      { transport: 'ws', operation: 'ptt_off' },
    ]);
  });

  it('routes keyboard hold/release through the same WS recognizer', () => {
    const t = mountPanel();
    button(t).dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true }));
    button(t).dispatchEvent(new KeyboardEvent('keyup', { key: ' ', bubbles: true }));
    vi.advanceTimersByTime(300);
    expect(tx.trace()).toEqual([
      { transport: 'ws', operation: 'ptt_on' },
      { transport: 'ws', operation: 'ptt_off' },
    ]);
  });

  it('double tap emits one HTTP transmit_on without a second WS lease', () => {
    const t = mountPanel();
    down(t); up(t); vi.advanceTimersByTime(100); down(t);
    expect(tx.trace()).toEqual([
      { transport: 'ws', operation: 'ptt_on' },
      { transport: 'http', operation: 'transmit_on' },
    ]);
    expect(label(t)).toBe('PTT');
  });

  it('canonical latched tap emits HTTP force_off', () => {
    tx.emitServerSnapshot({ intent: 'transmit', observedPtt: 'on', releaseRequired: true });
    const t = mountPanel();
    down(t);
    expect(tx.trace()).toEqual([{ transport: 'http', operation: 'force_off' }]);
  });

  // MOR-6159: the PTT key promises what the gesture really does — the
  // latch-capable style names the double-tap lock, the momentary style
  // keeps the hold text. Kill-mutation: always title the key `pttHold`.
  it.each([
    ['latch', 'Transmits while held; double-tap to stay on transmit.'],
    ['momentary', 'Transmits while held; release to receive.'],
  ] as const)('PTT tooltip promises a lock only in the %s style', (style, title) => {
    const pttStyle = vi.spyOn(runtime, 'pttStyle', 'get').mockReturnValue(style);
    try {
      const t = mountPanel();
      expect(button(t).title).toBe(title);
    } finally {
      pttStyle.mockRestore();
    }
  });

  it('keeps transmitting when the pointer leaves the PTT button, until the lift (MOR-3817)', () => {
    const t = mountPanel();
    down(t);
    tx.emitServerSnapshot({ intent: 'ptt', observedPtt: 'on', releaseRequired: true });
    flushSync();
    button(t).dispatchEvent(new PointerEvent('pointermove', { bubbles: true, clientX: 500, clientY: 500 }));
    button(t).dispatchEvent(new PointerEvent('pointerleave', { bubbles: true, clientX: 500, clientY: 500 }));
    vi.advanceTimersByTime(600);
    flushSync();
    expect(tx.trace()).toEqual([{ transport: 'ws', operation: 'ptt_on' }]);
    expect(t.querySelector('[data-testid="tx-strip"]')?.getAttribute('data-rf')).toBe('on');
    document.body.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, clientX: 500, clientY: 500 }));
    vi.advanceTimersByTime(300);
    expect(tx.trace()).toEqual([
      { transport: 'ws', operation: 'ptt_on' },
      { transport: 'ws', operation: 'ptt_off' },
    ]);
    tx.emitServerSnapshot({ intent: 'rx', observedPtt: 'off', releaseRequired: false });
    flushSync();
    expect(t.querySelector('[data-testid="tx-strip"]')?.getAttribute('data-rf')).toBe('off');
  });

  it('releases pending momentary exactly once when the panel unmounts', () => {
    const t = mountPanel();
    down(t); up(t);
    unmount(components.pop()!);
    vi.advanceTimersByTime(600);
    expect(tx.trace()).toEqual([
      { transport: 'ws', operation: 'ptt_on' },
      { transport: 'ws', operation: 'ptt_off' },
    ]);
  });

  it('renders server fault and clears it only after a fresh canonical snapshot', () => {
    tx.emitServerSnapshot({ lastError: 'not-eligible' });
    const t = mountPanel();
    const fault = t.querySelector('[data-testid="tx-fault"]');
    expect(fault).not.toBeNull();
    expect(fault!.getAttribute('data-fault')).toBe('not-eligible');
    down(t);
    expect(t.querySelector('[data-testid="tx-fault"]')).not.toBeNull();
    tx.emitServerSnapshot({ intent: 'rx', observedPtt: 'off', lastError: null });
    flushSync();
    expect(t.querySelector('[data-testid="tx-fault"]')).toBeNull();
  });

  // MOR-4978 round 4: the badge reads the operator sentence for a named
  // cut — never the bare wire code — in every locale. Kill-mutation:
  // render `TX FAULT: {fault}` instead of `faultMessage(txState)`.
  it.each([
    ['en-US', 'Transmit stopped: the time-out timer was reached.'],
    ['ru-RU', 'Передача остановлена: сработал таймер ограничения времени.'],
    ['ja-JP', '送信が停止しました: タイムアウトタイマーが作動しました。'],
  ] as const)('renders the TOT cut notice, never the raw code, in %s', (locale, message) => {
    const previous = getLocale();
    setLocale(locale);
    try {
      tx.emitServerSnapshot({ lastError: 'tot_expired' });
      const t = mountPanel();
      const fault = t.querySelector('[data-testid="tx-fault"]') as HTMLElement;
      expect(fault.textContent).toBe(message);
      expect(fault.textContent).not.toContain('tot_expired');
      expect(fault.getAttribute('data-fault')).toBe('tot_expired');
    } finally {
      setLocale(previous);
      tx.emitServerSnapshot({ intent: 'rx', observedPtt: 'off', lastError: null });
      flushSync();
    }
  });

  it('takes RF state only from fresh canonical authority', () => {
    tx.emitStale();
    let t = mountPanel({ txActive: false, txActiveAvailable: true });
    expect(t.querySelector('.tx-strip')!.getAttribute('data-rf')).toBe('unknown');
    unmount(components.pop()!);

    t = mountPanel({ txActive: true, txActiveAvailable: true });
    expect(t.querySelector('.tx-strip')!.getAttribute('data-rf')).toBe('unknown');
    unmount(components.pop()!);

    tx.emitServerSnapshot({ intent: 'rx', observedPtt: 'off' });
    t = mountPanel({ txActive: true, txActiveAvailable: true });
    let strip = t.querySelector('.tx-strip')!;
    expect(strip.getAttribute('data-rf')).toBe('off');
    expect(strip.textContent?.trim()).toBe('');
    tx.emitServerSnapshot({ intent: 'ptt', observedPtt: 'on', releaseRequired: true });
    flushSync();
    strip = t.querySelector('.tx-strip')!;
    expect(strip.getAttribute('data-rf')).toBe('on');
    expect(strip.textContent?.trim()).toBe('● TX');
  });

  // MOR-5433 round 2: the PTT button follows the radio's readback, not the
  // command. While the key is outstanding but the readback has not said on,
  // the button reads as keying — never a bare `TX`. A radio with no declared
  // TX readback renders the unconfirmed mark. Kill-mutation: label any
  // readback-less held key `TX`.
  it('reads keying until the readback says on, then TX', () => {
    const t = mountPanel();
    tx.emitServerSnapshot({ intent: 'ptt', observedPtt: 'off', releaseRequired: true });
    flushSync();
    expect(label(t)).toBe('MIC…');
    tx.emitServerSnapshot({ intent: 'ptt', observedPtt: 'on', releaseRequired: true });
    flushSync();
    expect(label(t)).toBe('TX');
    tx.emitServerSnapshot({ intent: 'rx', observedPtt: 'off', releaseRequired: false });
    flushSync();
    expect(label(t)).toBe('PTT');
  });

  it('reads the unconfirmed mark, never bare TX, where the radio declares no TX readback', () => {
    const t = mountPanel();
    tx.emitServerSnapshot({
      intent: 'transmit', observedPtt: 'unknown', txReadback: 'unsupported', releaseRequired: true,
    });
    flushSync();
    expect(label(t)).toBe('TX… 🔒');
    tx.emitServerSnapshot({
      intent: 'transmit', observedPtt: 'on', txReadback: 'unsupported', releaseRequired: true,
    });
    flushSync();
    expect(label(t)).toBe('TX 🔒');
  });

  it('reads keying for a latched key whose readback has not said on', () => {
    const t = mountPanel();
    tx.emitServerSnapshot({ intent: 'transmit', observedPtt: 'off', releaseRequired: true });
    flushSync();
    expect(label(t)).toBe('KEYING…');
  });

  describe('two mounted panels', () => {
    it('shares one App-root managed facade and keeps state server-owned', () => {
      const a = mountPanel();
      const b = mountPanel();
      down(a);
      expect(tx.trace()).toEqual([{ transport: 'ws', operation: 'ptt_on' }]);
      expect(label(a)).toBe('PTT');
      expect(label(b)).toBe('PTT');
      tx.emitServerSnapshot({ intent: 'ptt', observedPtt: 'on', releaseRequired: true });
      flushSync();
      expect(label(a)).toBe('TX');
      expect(label(b)).toBe('TX');
    });

    it('keeps one independent level binding and renderer lease per panel', () => {
      vi.useFakeTimers();
      const a = mountPanel();
      const b = mountPanel();
      openTxSettings(a);
      openTxSettings(b);
      for (const panel of [a, b]) {
        panel.querySelector<HTMLElement>('[aria-label="Mic Gain"]')?.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }),
        );
      }
      vi.advanceTimersByTime(50);
      expect(mockHandlers.onMicGainChange).toHaveBeenCalledTimes(2);
      expect(mockHandlers.onMicGainChange).toHaveBeenNthCalledWith(1, 129);
      expect(mockHandlers.onMicGainChange).toHaveBeenNthCalledWith(2, 129);
      vi.useRealTimers();
    });
  });

  it('no longer references the retired local PTT machinery', () => {
    expect(txPanelSource).not.toContain('tx-adapter');
    expect(txPanelSource).not.toContain('getTxAudioControl');
    expect(txPanelSource).not.toContain('onPtt');
    expect(txPanelSource).toContain('getManagedAppTxController');
  });
});
