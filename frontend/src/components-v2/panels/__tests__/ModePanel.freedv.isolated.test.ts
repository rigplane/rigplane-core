import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { mount, unmount, flushSync } from 'svelte';
import ModePanel from '../ModePanel.svelte';
import { t } from '$lib/i18n';
import { setCapabilities, clearCapabilities } from '$lib/stores/capabilities.svelte';
import { radio, resetRadioState } from '$lib/stores/radio.svelte';
import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';
import { FTX1_CAPABILITIES } from '$lib/runtime/adapters/__tests__/fixtures/ftx1-profile';

const mockProps = {
  currentMode: 'USB',
  modes: ['USB', 'LSB', 'CW', 'CW-R', 'AM', 'FM', 'RTTY', 'RTTY-R', 'PSK', 'PSK-R'],
  dataMode: 0,
  hasDataMode: true,
  dataModeCount: 3,
  dataModeLabels: { '0': 'OFF', '1': 'D1', '2': 'D2', '3': 'D3' } as Record<string, string>,
  modInputSource: null as number | null,
  modInputChoices: [] as { value: number; label: string }[],
  hasModInput: false,
};

const mockHandlers = {
  onModeChange: vi.fn(),
  onDataModeChange: vi.fn(),
  onModInputChange: vi.fn(),
};

const mockArmed: { armed: boolean; value: string | null } = { armed: false, value: null };
const mockDataModeArmed: { armed: boolean; value: number | null } = { armed: false, value: null };

vi.mock('$lib/runtime/adapters/panel-adapters', () => ({
  deriveModeProps: () => mockProps,
  getModeHandlers: () => mockHandlers,
  getModeArmed: () => mockArmed,
  getDataModeArmed: () => mockDataModeArmed,
}));

let components: ReturnType<typeof mount>[] = [];

function dvCaps(): Capabilities {
  return {
    ...FTX1_CAPABILITIES,
    capabilities: [...(FTX1_CAPABILITIES.capabilities ?? []), 'digital_voice'],
  };
}

function dvOnState(): ServerState {
  return {
    digitalVoice: {
      enabled: true, receiver: 0, sync: false, snr_db: null, tune_hint: 0, overloaded: false,
    },
  } as unknown as ServerState;
}

function mountPanel(overrides?: Partial<typeof mockProps>) {
  if (overrides) Object.assign(mockProps, overrides);
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = mount(ModePanel, { target });
  flushSync();
  components.push(component);
  return target;
}

function gridButtons(target: HTMLElement, selector: string): HTMLButtonElement[] {
  return Array.from(target.querySelectorAll<HTMLButtonElement>(`${selector} .v2-control-button`));
}

beforeEach(() => {
  components = [];
  mockProps.currentMode = 'USB';
  mockProps.modes = ['USB', 'LSB', 'CW', 'CW-R', 'AM', 'FM', 'RTTY', 'RTTY-R', 'PSK', 'PSK-R'];
  mockHandlers.onModeChange = vi.fn();
  mockHandlers.onDataModeChange = vi.fn();
  mockHandlers.onModInputChange = vi.fn();
  mockArmed.armed = false;
  mockArmed.value = null;
  mockDataModeArmed.armed = false;
  mockDataModeArmed.value = null;
  resetRadioState();
  clearCapabilities();
});

afterEach(() => {
  components.forEach((component) => unmount(component));
  document.body.innerHTML = '';
  resetRadioState();
  clearCapabilities();
});

describe('ModePanel FreeDV (MOR-3139)', () => {
  it('shows no FreeDV cell and an unchanged single grid without the capability', () => {
    setCapabilities({ ...FTX1_CAPABILITIES });
    const target = mountPanel();
    expect(target.querySelector('.mode-grid-top')).toBeNull();
    expect(target.querySelectorAll('.mode-grid')).toHaveLength(1);
    const buttons = gridButtons(target, '.mode-grid');
    expect(buttons.map((button) => button.textContent?.trim())).toEqual(
      ['USB', 'LSB', 'CW', 'CW-R', 'RTTY', 'RTTY-R', 'PSK', 'PSK-R', 'AM', 'FM']);
    expect(buttons.some((button) => button.textContent?.trim() === 'FreeDV')).toBe(false);
  });

  it('inserts FreeDV third in a three-cell top row with the capability', () => {
    setCapabilities(dvCaps());
    const target = mountPanel();
    const top = gridButtons(target, '.mode-grid-top').map((button) => button.textContent?.trim());
    expect(top).toEqual(['USB', 'LSB', 'FreeDV']);
    const rest = gridButtons(target, '.mode-grid:not(.mode-grid-top)').map((button) => button.textContent?.trim());
    expect(rest).toEqual(['CW', 'CW-R', 'RTTY', 'RTTY-R', 'PSK', 'PSK-R', 'AM', 'FM']);
  });

  it('lights FreeDV, not USB, while it is on', () => {
    setCapabilities(dvCaps());
    radio.current = dvOnState();
    const target = mountPanel();
    flushSync();
    const byLabel = (label: string) =>
      gridButtons(target, '.mode-grid').find((button) => button.textContent?.trim() === label);
    expect(byLabel('FreeDV')?.dataset.active).toBe('true');
    expect(byLabel('USB')?.dataset.active).toBe('false');
    expect(byLabel('LSB')?.dataset.active).toBe('false');
  });

  it('routes the FreeDV press through onModeChange', () => {
    setCapabilities(dvCaps());
    const target = mountPanel();
    gridButtons(target, '.mode-grid').find((button) => button.textContent?.trim() === 'FreeDV')?.click();
    flushSync();
    expect(mockHandlers.onModeChange).toHaveBeenCalledWith('FreeDV');
  });

  it('explains the FreeDV cell with the digital-voice tooltip', () => {
    setCapabilities(dvCaps());
    const target = mountPanel();
    const freedv = gridButtons(target, '.mode-grid')
      .find((button) => button.textContent?.trim() === 'FreeDV');
    expect(freedv?.getAttribute('title')).toBe(t('core.tooltips.desktop.freedvMode'));
    expect(freedv?.getAttribute('title')).toContain('RADE V2');
  });

  it('puts FreeDV third without moving other rows on a radio without USB/LSB on top', () => {
    setCapabilities(dvCaps());
    // Custom mode names miss the shared display order on purpose: the cell
    // is positional (third), never name-matched.
    const target = mountPanel({ modes: ['FA', 'FB', 'FC'] });
    const top = gridButtons(target, '.mode-grid-top').map((button) => button.textContent?.trim());
    expect(top).toEqual(['FA', 'FB', 'FreeDV']);
    expect(gridButtons(target, '.mode-grid:not(.mode-grid-top)')
      .map((button) => button.textContent?.trim())).toEqual(['FC']);
  });
});
