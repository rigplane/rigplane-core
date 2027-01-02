import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { createRawSnippet, mount, unmount, flushSync, type Snippet } from 'svelte';
import { flattenBands, findActiveBand } from '../band-utils';
import { BROADCAST_LW_MW_BANDS, BROADCAST_SW_BANDS } from '../broadcast-presets';
import { getLocale, setLocale } from '$lib/i18n';
import ruRU from '$lib/i18n/locales/ru-RU.json' with { type: 'json' };
import { validateCapabilities } from '$lib/types/capabilities';
import type { FreqRange } from '$lib/types/capabilities';
import goldenFile from '../../../lib/transport/__tests__/fixtures/state-wire-goldens.json';

// ── Fixtures (must be declared before vi.mock factories) ──────────────────

const HF_RANGES: FreqRange[] = [
  {
    start: 100_000,
    end: 30_000_000,
    label: 'HF',
    bands: [
      { name: '160m', start: 1_800_000,  end: 2_000_000,  default: 1_900_000 },
      { name: '80m',  start: 3_500_000,  end: 4_000_000,  default: 3_700_000 },
      { name: '40m',  start: 7_000_000,  end: 7_300_000,  default: 7_100_000 },
      { name: '20m',  start: 14_000_000, end: 14_350_000, default: 14_225_000, bsrCode: 5 },
      { name: '15m',  start: 21_000_000, end: 21_450_000, default: 21_200_000 },
      { name: '10m',  start: 28_000_000, end: 29_700_000, default: 28_500_000 },
    ],
  },
  {
    start: 50_000_000,
    end: 54_000_000,
    label: 'VHF',
    bands: [
      { name: '6m', start: 50_000_000, end: 54_000_000, default: 50_125_000 },
    ],
  },
];

const mockProps = {
  currentFreq: 14_074_000,
};

const mockBandHandlers = {
  onBandSelect: vi.fn(),
};

const mockPresetHandlers = {
  onPresetSelect: vi.fn(),
  onFreqPreset: vi.fn(),
};

/**
 * The document the mocked capabilities store serves. The 4 m region
 * block below swaps in the real-handler documents; every other test
 * keeps the hand-rolled HF fixture above.
 */
let capabilitiesDocument: { freqRanges: FreqRange[]; modes?: string[] } = { freqRanges: HF_RANGES };

vi.mock('$lib/stores/capabilities.svelte', () => ({
  getCapabilities: vi.fn(() => capabilitiesDocument),
  getKeyboardConfig: vi.fn(() => null),
}));

vi.mock('$lib/runtime/adapters/panel-adapters', () => ({
  deriveBandSelectorProps: () => mockProps,
  getBandHandlers: () => mockBandHandlers,
  getPresetHandlers: () => mockPresetHandlers,
}));

import BandSelector from '../BandSelector.svelte';

let components: ReturnType<typeof mount>[] = [];

function mountPanel(
  overrides?: Partial<typeof mockProps>,
  props?: { hamBands?: boolean; semanticHamBands?: Snippet<[compact?: boolean]> },
) {
  if (overrides) Object.assign(mockProps, overrides);
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = mount(BandSelector, { target, props: props ?? {} });
  flushSync();
  components.push(component);
  return target;
}

beforeEach(() => {
  components = [];
  capabilitiesDocument = { freqRanges: HF_RANGES };
  mockProps.currentFreq = 14_074_000;
  mockBandHandlers.onBandSelect = vi.fn();
  mockPresetHandlers.onPresetSelect = vi.fn();
  mockPresetHandlers.onFreqPreset = vi.fn();
});

afterEach(() => {
  components.forEach((component) => unmount(component));
  document.body.innerHTML = '';
});

const EMPTY_RANGES: FreqRange[] = [];

const VHF_RANGE: FreqRange = {
  start: 144_000_000, end: 148_000_000, label: '2m',
  bands: [{ name: '2m', start: 144_000_000, end: 148_000_000, default: 145_000_000 }],
};

const NO_BANDS_RANGE: FreqRange[] = [
  { start: 1_000_000, end: 30_000_000, label: 'HF' },
];

// ── flattenBands ───────────────────────────────────────────────────────────

describe('flattenBands', () => {
  it('returns flat array of all bands across all ranges', () => {
    const result = flattenBands(HF_RANGES);
    expect(result).toHaveLength(7);
  });

  it('preserves band names in order', () => {
    const names = flattenBands(HF_RANGES).map(b => b.name);
    expect(names).toEqual(['160m', '80m', '40m', '20m', '15m', '10m', '6m']);
  });

  it('maps defaultFreq from band.default', () => {
    const result = flattenBands(HF_RANGES);
    expect(result[0].defaultFreq).toBe(1_900_000);
    expect(result[3].defaultFreq).toBe(14_225_000);
  });

  it('maps start and end correctly', () => {
    const result = flattenBands(HF_RANGES);
    expect(result[2]).toMatchObject({ name: '40m', start: 7_000_000, end: 7_300_000 });
  });

  it('preserves optional bsrCode metadata', () => {
    const result = flattenBands(HF_RANGES);
    expect(result[3]).toMatchObject({ name: '20m', bsrCode: 5 });
  });

  it('returns empty array for empty freqRanges', () => {
    expect(flattenBands(EMPTY_RANGES)).toEqual([]);
  });

  it('returns empty array when ranges have no bands field', () => {
    expect(flattenBands(NO_BANDS_RANGE)).toEqual([]);
  });

  it('handles ranges with empty bands array', () => {
    const ranges: FreqRange[] = [{ start: 1_000_000, end: 2_000_000, label: 'X', bands: [] }];
    expect(flattenBands(ranges)).toEqual([]);
  });
});

// ── findActiveBand ─────────────────────────────────────────────────────────

describe('findActiveBand', () => {
  it('returns band name when freq is within band', () => {
    expect(findActiveBand(14_074_000, HF_RANGES)).toBe('20m');
  });

  it('matches freq at lower edge (inclusive)', () => {
    expect(findActiveBand(7_000_000, HF_RANGES)).toBe('40m');
  });

  it('matches freq at upper edge (inclusive)', () => {
    expect(findActiveBand(7_300_000, HF_RANGES)).toBe('40m');
  });

  it('returns null for freq between bands (inter-band gap)', () => {
    // gap between 80m (ends 4_000_000) and 40m (starts 7_000_000)
    expect(findActiveBand(5_000_000, HF_RANGES)).toBeNull();
  });

  it('returns null for freq below all bands', () => {
    expect(findActiveBand(100_000, HF_RANGES)).toBeNull();
  });

  it('returns null for freq above all bands', () => {
    expect(findActiveBand(200_000_000, HF_RANGES)).toBeNull();
  });

  it('returns null for empty freqRanges', () => {
    expect(findActiveBand(14_000_000, EMPTY_RANGES)).toBeNull();
  });

  it('returns null when ranges have no bands', () => {
    expect(findActiveBand(14_000_000, NO_BANDS_RANGE)).toBeNull();
  });

  it('matches 6m in second range', () => {
    expect(findActiveBand(50_125_000, HF_RANGES)).toBe('6m');
  });

  it('returns null for freq just below 20m start', () => {
    expect(findActiveBand(13_999_999, HF_RANGES)).toBeNull();
  });

  it('returns null for freq just above 20m end', () => {
    expect(findActiveBand(14_350_001, HF_RANGES)).toBeNull();
  });

  it('matches 160m at its default frequency', () => {
    expect(findActiveBand(1_900_000, HF_RANGES)).toBe('160m');
  });

  it('matches 10m at its default frequency', () => {
    expect(findActiveBand(28_500_000, HF_RANGES)).toBe('10m');
  });

  it('freq=0 returns null', () => {
    expect(findActiveBand(0, HF_RANGES)).toBeNull();
  });

  it('uses first matching band when ranges overlap (priority to earlier range)', () => {
    const overlapping: FreqRange[] = [
      {
        start: 1_000_000,
        end: 20_000_000,
        label: 'A',
        bands: [{ name: 'bandA', start: 7_000_000, end: 8_000_000, default: 7_500_000 }],
      },
      {
        start: 1_000_000,
        end: 20_000_000,
        label: 'B',
        bands: [{ name: 'bandB', start: 7_000_000, end: 8_000_000, default: 7_500_000 }],
      },
    ];
    expect(findActiveBand(7_500_000, overlapping)).toBe('bandA');
  });
});

describe('BandSelector component', () => {
  function findButtonByText(container: HTMLElement, text: string): HTMLButtonElement | null {
    const buttons = container.querySelectorAll<HTMLButtonElement>('button');
    for (const btn of buttons) {
      if (btn.textContent?.trim() === text) return btn;
    }
    return null;
  }

  it('forwards bsrCode when a band is selected', () => {
    const target = mountPanel();

    const button = findButtonByText(target, '20m');
    button?.click();
    flushSync();

    expect(mockBandHandlers.onBandSelect).toHaveBeenCalledWith('20m', 14_225_000, 5);
  });
});

describe('BandSelector HAM and Broadcast tabs', () => {
  const tabs = (t: HTMLElement) =>
    [...t.querySelectorAll('.band-tab')].map((el) => el.textContent?.trim());
  const grid = (t: Element) =>
    [...t.querySelectorAll<HTMLButtonElement>('.grid button')].map((el) => el.textContent?.trim());

  it('shows HAM and Broadcast and opens on HAM by default', () => {
    const t = mountPanel();
    expect(tabs(t)).toEqual(['HAM', 'Broadcast']);
    expect(grid(t)).toEqual(['160m', '80m', '40m', '20m', '15m', '10m', '6m']);
  });

  it('opens on Broadcast when hamBands is false and there is no semantic HAM snippet', () => {
    const t = mountPanel(undefined, { hamBands: false });
    expect(tabs(t)).toEqual(['Broadcast']);
    expect(t.querySelector('.band-tab.active')?.textContent?.trim()).toBe('Broadcast');
    expect(grid(t)).toEqual([...BROADCAST_LW_MW_BANDS, ...BROADCAST_SW_BANDS].map(({ name }) => name));
  });

  it('hosts semantic HAM controls in the compact grid without reviving the legacy path', () => {
    let compact: boolean | undefined;
    const semanticHamBands = createRawSnippet<[compact?: boolean]>((requestedCompact) => {
      compact = requestedCompact?.();
      return { render: () => '<button data-testid="semantic-ham">20m</button>' };
    });
    const t = mountPanel(undefined, { hamBands: false, semanticHamBands });
    expect(tabs(t)).toEqual(['HAM', 'Broadcast']);
    expect(grid(t)).toEqual(['20m']);
    expect(compact).toBe(true);
    (t.querySelector('[data-testid="semantic-ham"]') as HTMLElement).click();
    expect(mockBandHandlers.onBandSelect).not.toHaveBeenCalled();
  });

  it('shows all 16 presets in order, highlights the current band, and forwards a preset click', () => {
    const activePreset = BROADCAST_LW_MW_BANDS[1]!;
    const selectedPreset = BROADCAST_SW_BANDS[0]!;
    const t = mountPanel({ currentFreq: activePreset.freq });
    t.querySelectorAll<HTMLButtonElement>('.band-tab')[1]!.click();
    flushSync();
    const groups = [...t.querySelectorAll('.broadcast-group')];
    expect(groups.map((group) => group.querySelector('h3')?.textContent?.trim())).toEqual(['LW / MW', 'SW']);
    expect(groups.map(grid)).toEqual([
      BROADCAST_LW_MW_BANDS.map(({ name }) => name),
      BROADCAST_SW_BANDS.map(({ name }) => name),
    ]);
    expect(grid(t)).toHaveLength(16);

    expect([...t.querySelectorAll('.grid button[data-active="true"]')]
      .map((button) => button.textContent?.trim())).toEqual([activePreset.name]);
    const button = [...t.querySelectorAll<HTMLButtonElement>('.grid button')]
      .find((el) => el.textContent?.trim() === selectedPreset.name);
    button!.click();
    expect(mockPresetHandlers.onPresetSelect).toHaveBeenCalledExactlyOnceWith(selectedPreset.freq, selectedPreset.mode);
  });

  it('keeps every preset when the radio declares no ranges and no modes (external rigctld)', () => {
    capabilitiesDocument = { freqRanges: [], modes: [] };
    const t = mountPanel(undefined, { hamBands: false });
    expect(grid(t)).toHaveLength(16);
  });

  it.each([
    ['a radio that tunes none of them', { freqRanges: [VHF_RANGE], modes: ['AM'] }],
    ['a radio without AM', { freqRanges: HF_RANGES, modes: ['USB', 'CW'] }],
  ])('offers no broadcast presets to %s', (_radio, document) => {
    capabilitiesDocument = document;
    expect(tabs(mountPanel())).toEqual(['HAM']);
  });

  it.each([
    ['its ham bands are shown elsewhere', VHF_RANGE, { hamBands: false }],
    ['it declares no ham band', { ...VHF_RANGE, bands: [] }, {}],
  ])('draws nothing for a radio without a preset when %s', (_why, range, props) => {
    capabilitiesDocument = { freqRanges: [range], modes: ['AM'] };
    expect(mountPanel(undefined, props).children).toHaveLength(0);
  });

  it('updates the tab and group labels when the locale switches to Russian', () => {
    const previousLocale = getLocale();
    const t = mountPanel(undefined, { hamBands: false });
    try {
      setLocale('ru-RU');
      flushSync();
      expect(tabs(t)).toEqual([ruRU['core.band.tab.broadcast']]);
      expect([...t.querySelectorAll('.broadcast-group h3')].map((el) => el.textContent?.trim()))
        .toEqual([ruRU['core.band.broadcast.lwmw'], ruRU['core.band.broadcast.sw']]);
    } finally {
      setLocale(previousLocale);
    }
  });
});

// ── 4 m button from the golden capabilities document (MOR-4300) ────────────
//
// The document is what the production IC-7300 server serves over
// `GET /api/v1/capabilities`. It is produced and pinned by the Python
// test tests/web/test_state_wire_goldens.py (regenerate with
// scripts/gen_state_wire_goldens.py) and passes through the real
// validateCapabilities before the store mock serves it, so the button
// renders from a contract-valid payload, not a hand-rolled one. The
// 4 m row is plain profile data: the button is shown in every
// band-plan region, and the radio itself decides whether it transmits
// on 70 MHz (MOR-4303).
describe('BandSelector 4 m button (MOR-4300)', () => {
  function findButtonByText(container: HTMLElement, text: string): HTMLButtonElement | null {
    const buttons = container.querySelectorAll<HTMLButtonElement>('button');
    for (const btn of buttons) {
      if (btn.textContent?.trim() === text) return btn;
    }
    return null;
  }

  afterEach(() => {
    capabilitiesDocument = { freqRanges: HF_RANGES };
  });

  it('renders the 4 m button and tunes its published default', () => {
    const { capabilities } = (goldenFile as unknown as Record<string, {
      capabilities: unknown;
    }>)['IC-7300'];
    capabilitiesDocument = validateCapabilities(structuredClone(capabilities));
    const target = mountPanel();

    const fourMetre = findButtonByText(target, '4m');
    expect(fourMetre).not.toBeNull();
    fourMetre?.click();
    flushSync();

    // The IC-7300 4 m row has no bsrCode: the selection is the band
    // name, the published default (70.200 MHz) and no code.
    expect(mockBandHandlers.onBandSelect).toHaveBeenCalledWith('4m', 70_200_000, undefined);
  });
});
