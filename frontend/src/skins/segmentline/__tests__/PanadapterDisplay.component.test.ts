import { readFileSync } from 'node:fs';
import type { ScopePassbandDisplay } from '$lib/runtime/adapters/scope-passband-display';
import { afterEach, describe, expect, it, beforeEach, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { installObservedAudioState, lcdStreamFixture } from './scope-stream-fixture';
import type { PeerSplitDisplayModel } from '../../../semantic/radio-display-model';
import type { LcdSpectrumFrame } from './scope-stream-fixture';
import PanadapterDisplay from '../PanadapterDisplay.svelte';

const known = <T>(value: T) => ({ state: 'known' as const, value });
const indicator = (state: 'active' | 'inactive' = 'inactive') => ({ state });

const receivers: PeerSplitDisplayModel['receivers'] = [
  {
    receiver: 'MAIN', label: 'VFO A', activity: 'active', operational: true,
    frequency: known(14_250_000), mode: known('USB'), filter: known('FIL1'), band: known('20m'),
    sMeter: known(-18), bandwidthHz: known(2400), ifShiftHz: known(0),
    pbtInnerHz: known(400), pbtOuterHz: known(-400), spectrum: 'waiting',
    dsp: { agc: known('MID'), nb: indicator(), nr: indicator('active'), notch: known('off') },
    front: {
      preamp: known(1), attenuator: known(0), rfGain: known(0.7),
      digiSel: { state: 'unsupported' }, ipPlus: indicator(),
    },
  },
  {
    receiver: 'SUB', label: 'VFO B', activity: 'inactive', operational: false,
    frequency: known(14_195_500), mode: known('CW'), filter: known('FIL2'),
    band: { state: 'unsupported' }, sMeter: { state: 'unknown' },
    bandwidthHz: known(500), ifShiftHz: { state: 'unsupported' },
    pbtInnerHz: { state: 'unsupported' }, pbtOuterHz: { state: 'unsupported' },
    spectrum: 'inactive',
    dsp: { agc: known('MID'), nb: indicator(), nr: indicator(), notch: known('off') },
    front: {
      preamp: known(0), attenuator: known(0), rfGain: known(0.7),
      digiSel: { state: 'unsupported' }, ipPlus: indicator(),
    },
  },
];

const model: PeerSplitDisplayModel = {
  kind: 'peer-split',
  rfState: 'receiving',
  receivers,
  activeReceiver: receivers[0],
  top: {
    vox: indicator(), compressor: indicator(), split: indicator(), rit: indicator(),
    tx: indicator(), tune: indicator(), atu: indicator(),
  },
  offsets: {
    rit: { state: 'inactive', offsetHz: 0 },
    xit: { state: 'inactive', offsetHz: 0 },
    split: { state: 'inactive' },
  },
  telemetry: {
    drainVoltage: { ...known(13.8), relevant: true },
    drainCurrent: { ...known(0.7), relevant: true },
    power: { state: 'unknown', relevant: false },
    swr: { state: 'unsupported', relevant: false },
    alc: { state: 'unknown', relevant: false },
    compression: { state: 'unknown', relevant: false },
  },
};

function hardwareFrame(overrides: Partial<LcdSpectrumFrame> = {}): LcdSpectrumFrame {
  return {
    source: 'hardware',
    receiver: 'MAIN',
    freshness: 'fresh',
    startHz: 14_200_000,
    endHz: 14_300_000,
    pixels: Uint8Array.from([0.1, 0.6, 0.25, 0.8], value => Math.round(value * 255)),
    ...overrides,
  };
}

function audioFrame(overrides: Partial<LcdSpectrumFrame> = {}): LcdSpectrumFrame {
  return {
    source: 'audio-fft', receiver: 'MAIN', freshness: 'fresh',
    startHz: 0, endHz: 24_000, pixels: new Uint8Array([0, 128, 255]),
    ...overrides,
  };
}

let component: ReturnType<typeof mount> | null = null;

afterEach(() => {
  if (component) unmount(component);
  component = null;
  document.body.innerHTML = '';
});

function render(
  displayModel: PeerSplitDisplayModel = model,
  afFrame?: LcdSpectrumFrame,
  rfFrame?: unknown,
  rfPassband?: ScopePassbandDisplay,
): HTMLElement {
  const target = document.createElement('div');
  document.body.appendChild(target);
  component = mount(PanadapterDisplay, {
    target, props: { model: { ...displayModel, rfPassband }, scopeStream: lcdStreamFixture(rfFrame),
      audioScopeStream: lcdStreamFixture(afFrame) },
  });
  flushSync();
  return target;
}

describe('PanadapterDisplay', () => {
  it('declares Direction D native instrument geometry', () => {
    expect(render().querySelector('[data-testid="panadapter-display"]')
      ?.getAttribute('data-native-stage')).toBe('1280x594');
  });

  it('keeps two equal frequency columns truthful', () => {
    const target = render();
    const columns = target.querySelectorAll('[data-testid="panadapter-frequency-column"]');

    expect(columns).toHaveLength(2);
    expect(columns[0].getAttribute('data-receiver')).toBe('MAIN');
    expect(columns[1].getAttribute('data-receiver')).toBe('SUB');
    expect(target.querySelector('[data-testid="lcd-frequency-MAIN"]')?.textContent)
      .toContain('14.250.000');
    expect(target.querySelector('[data-testid="lcd-frequency-SUB"]')?.textContent)
      .toContain('14.195.500');
  });

  it('ghosts unknown frequency/facts and hides unsupported facts', () => {
    const guardedReceivers: PeerSplitDisplayModel['receivers'] = [
      {
        ...model.receivers[0],
        frequency: { state: 'unknown' },
        mode: { state: 'unknown' },
        filter: { state: 'unsupported' },
        band: { state: 'unsupported' },
      },
      model.receivers[1],
    ];
    const target = render({
      ...model,
      receivers: guardedReceivers,
      activeReceiver: guardedReceivers[0],
    });
    const main = target.querySelector('[data-receiver="MAIN"]')!;

    expect(main.querySelector('[data-testid="lcd-frequency-MAIN"]')
      ?.getAttribute('data-state')).toBe('unknown');
    expect([...main.querySelectorAll('.receiver-facts [data-state]')]
      .map((node) => node.getAttribute('data-state')))
      .toEqual(['unknown', 'unsupported', 'unsupported']);

    const frequencySource = readFileSync('src/skins/segmentline/LcdFrequencyReadout.svelte', 'utf8');
    expect(frequencySource).toContain(".frequency[data-state='unknown'] { opacity: 0.34; }");
    expect(frequencySource).toContain(".frequency[data-state='unsupported'] { visibility: hidden; }");
    const source = readFileSync('src/skins/segmentline/PanadapterDisplay.svelte', 'utf8');
    expect(source).toContain(".receiver-facts [data-state='unknown'] { opacity: 0.34; }");
    expect(source).toContain(".receiver-facts [data-state='unsupported'] { visibility: hidden; }");
  });

  it('keeps absent RF data ghosted without fabricating bins or peak annotations', () => {
    const target = render();

    expect(target.querySelector('[data-testid="lcd-rf-panadapter"]')
      ?.getAttribute('data-rf-mode')).toBe('ghost');
    expect(target.querySelectorAll('[data-rf-bin]')).toHaveLength(0);
    expect(target.querySelectorAll('.rf-axis,.rf-carrier,.rf-passband')).toHaveLength(0);
    expect(target.querySelectorAll('[data-rf-peak],.rf-history,.band-edge')).toHaveLength(0);
  });

  it('passes a source-qualified matching hardware frame through without adding samples', () => {
    const frame = hardwareFrame();
    const pixels = frame.pixels;
    expect(pixels).not.toBeNull();
    if (pixels === null) throw new Error('live hardware fixture requires pixels');
    const target = render(model, undefined, frame);

    expect(target.querySelectorAll('[data-rf-bin]')).toHaveLength(pixels.length);
    expect([...target.querySelectorAll('[data-rf-bin]')]
      .map((node) => Number(node.getAttribute('data-rf-sample'))))
      .toEqual([...pixels]);
    expect(target.querySelector('.rf-carrier')?.getAttribute('data-carrier-hz'))
      .toBe('14250000');
    expect(target.querySelector('.rf-passband')).toBeNull();
  });

  it('uses the projected tuple for RF instead of the display model’s scalar shift', () => {
    const frame = hardwareFrame();
    const target = render(model, undefined, frame, {
      state: 'current', tuple: {
        frequencyHz: 14_240_000, mode: 'LSB', widthHz: 2_400, shiftHz: 200,
        shift: { kind: 'twin-pbt', innerHz: -200, outerHz: 600 },
        frameMode: 1, startHz: frame.startHz, endHz: frame.endHz,
      },
    });

    const passband = target.querySelector('.rf-passband');
    expect(passband?.getAttribute('data-passband-mode')).toBe('LSB');
    expect(Number(passband?.getAttribute('x'))).toBeCloseTo(225, 6);
    expect(Number(passband?.getAttribute('width'))).toBeCloseTo(9.6, 6);
  });

  it('keeps the carrier and omits the passband when its projection is unknown', () => {
    const target = render(model, undefined, hardwareFrame(), { state: 'unknown', reason: 'not-observed' });

    expect(target.querySelector('.rf-carrier')).not.toBeNull();
    expect(target.querySelector('.rf-passband')).toBeNull();
  });

  it('fails RF receiver mismatch closed at the active-receiver boundary', () => {
    const target = render(model, undefined, hardwareFrame({ receiver: 'SUB' }));

    expect(target.querySelector('[data-testid="lcd-rf-panadapter"]')
      ?.getAttribute('data-frame-reason')).toBe('receiver-mismatch');
    expect(target.querySelectorAll('[data-rf-bin]')).toHaveLength(0);
    expect(target.querySelectorAll('.rf-axis,.rf-carrier,.rf-passband')).toHaveLength(0);
  });

  it('fails a non-hardware frame closed instead of borrowing AF samples', () => {
    const target = render(model, undefined, hardwareFrame({ source: 'audio-fft' }));

    expect(target.querySelector('[data-testid="lcd-rf-panadapter"]')
      ?.getAttribute('data-frame-reason')).toBe('source-mismatch');
    expect(target.querySelectorAll('[data-rf-bin],.rf-axis,.rf-carrier,.rf-passband'))
      .toHaveLength(0);
  });

  it('requires known frequency, mode, width, and shift before showing overlays', () => {
    const guardedReceivers: PeerSplitDisplayModel['receivers'] = [
      {
        ...model.receivers[0],
        frequency: { state: 'unknown' },
        mode: { state: 'unknown' },
        bandwidthHz: { state: 'unknown' },
        ifShiftHz: { state: 'unsupported' },
      },
      model.receivers[1],
    ];
    const target = render({
      ...model,
      receivers: guardedReceivers,
      activeReceiver: guardedReceivers[0],
    }, undefined, hardwareFrame());

    expect(target.querySelectorAll('[data-rf-bin]')).toHaveLength(4);
    expect(target.querySelectorAll('.rf-axis')).toHaveLength(5);
    expect(target.querySelector('.rf-carrier')).toBeNull();
    expect(target.querySelector('.rf-passband')).toBeNull();
  });

  it.each(['MAIN', 'SUB'] as const)('renders one receiver-qualified AF inset with %s active', (receiver) => {
    const activeModelReceivers: PeerSplitDisplayModel['receivers'] = [
      { ...receivers[0], activity: receiver === 'MAIN' ? 'active' : 'inactive' },
      { ...receivers[1], activity: receiver === 'SUB' ? 'active' : 'inactive',
        operational: receiver === 'SUB', spectrum: receiver === 'SUB' ? 'waiting' : 'inactive' },
    ];
    const activeReceiver = activeModelReceivers[receiver === 'MAIN' ? 0 : 1];
    const target = render({ ...model, receivers: activeModelReceivers, activeReceiver },
      audioFrame({ receiver }), hardwareFrame({ receiver }));

    expect(target.querySelector(`[data-receiver="${receiver}"]`)?.getAttribute('data-column-activity')).toBe('active');
    expect(target.querySelectorAll('[data-testid="lcd-filter-envelope"]')).toHaveLength(1);
    expect(target.querySelector('[data-testid="lcd-filter-envelope"]')?.getAttribute('aria-label'))
      .toBe(`${receiver} passive filter envelope`);
    expect(target.querySelectorAll('[data-testid="lcd-af-fft"]')).toHaveLength(1);
    expect(target.querySelector('[data-testid="lcd-af-fft"]')
      ?.getAttribute('data-fft-mode')).toBe('live');
    expect(target.querySelector('.fft-trace')?.getAttribute('d')).toBe('M0.00,92.00 L250.00,50.84 L500.00,10.00');
    expect(target.querySelectorAll('[data-rf-bin]')).toHaveLength(4);
  });

  it.each([
    ['missing', undefined],
    ['stale', audioFrame({ freshness: 'stale' })],
    ['source mismatch', audioFrame({ source: 'hardware' })],
    ['receiver mismatch', audioFrame({ receiver: 'SUB' })],
    ['malformed', audioFrame({ endHz: 0, pixels: new Uint8Array([0]) })],
  ] as const)('keeps the AF inset safe-empty for %s input', (_label, frame) => {
    const target = render(model, frame);

    expect(target.querySelector('[data-testid="lcd-af-fft"]')
      ?.getAttribute('data-fft-mode')).toBe('safe-empty');
  });

  it('keeps AF geometry safe-empty when active receiver identity is unknown', () => {
    const target = render({ ...model, activeReceiver: null }, audioFrame());

    expect(target.querySelector('[data-testid="lcd-filter-envelope"]')).toBeNull();
    expect(target.querySelector('[data-testid="lcd-af-fft"]')
      ?.getAttribute('data-fft-mode')).toBe('safe-empty');
    expect(target.querySelector('[data-testid="lcd-rf-panadapter"]')
      ?.getAttribute('data-frame-reason')).toBe('receiver-unknown');
  });

  it('omits demo-only clock, memory, panadapter scales, and band-edge facts', () => {
    const target = render();

    expect(target.textContent).not.toMatch(/\b(?:MEM|SPAN|REF|dBm|dB\/div|band edge)\b/i);
    expect(target.textContent).not.toMatch(/\b\d{1,2}:\d{2}\b/);
    expect(target.textContent).not.toMatch(/\b20\d{2}[-/]\d{1,2}[-/]\d{1,2}\b/);
  });

  it('is passive and does not cross into resource or command ownership', () => {
    const target = render();
    const source = readFileSync('src/skins/segmentline/PanadapterDisplay.svelte', 'utf8');

    expect(target.querySelectorAll(
      'button,input,select,a[href],[tabindex],[role="button"],[role="switch"]',
    )).toHaveLength(0);
    expect(target.innerHTML).not.toMatch(/onclick|onpointer|onwheel/i);
    expect(source.replace(/^\s*import type .*;$/gm, '')).not.toMatch(/(?:lib\/runtime|stores?\/|controller|transport|socket|demand)/i);
  });
});


let restoreAudioState: () => void;
beforeEach(() => { restoreAudioState = installObservedAudioState(); vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} }); });
afterEach(() => { restoreAudioState(); vi.unstubAllGlobals(); });
