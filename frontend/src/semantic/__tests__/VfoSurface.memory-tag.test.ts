/**
 * MOR-5759 — the memory channel number and name in the main VFO block. The
 * one shared derivation (`memoryChannelTag`) feeds `RadioViewModel.memoryTag`;
 * only MAIN's selected slot draws it — in the Standard panel tray and on the
 * SDR / semantic VFO tiles. The sub receiver never shows it.
 */
import { afterEach, describe, expect, it } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import type { ComponentProps } from 'svelte';
import type { ServerState } from '$lib/types/state';
import VfoSurface from '../VfoSurface.svelte';
import { topologyFixtures } from '../fixtures/topologies';
import { validateRadioViewModel, type RadioViewModel } from '../radio-view-model';
import { toRadioViewModel } from '$lib/runtime/adapters/radio-view-model-adapter';
import { CAPE_CORAL, memoryTagFixture } from '$lib/runtime/props/__tests__/support/memory-tag-fixture';
import {
  FTX1_CAPABILITIES, FTX1_STATE,
} from '$lib/runtime/adapters/__tests__/fixtures/ftx1-profile';

// Owner-observed FTX-1 state (2026-12-17): memory mode, channel 25 "Cape Coral"
// (`CAPE_CORAL`); the tag always comes from the one derivation (MOR-5853:
// forms included).
const MEMORY = CAPE_CORAL;
const TAG = memoryTagFixture(MEMORY);

let components: ReturnType<typeof mount>[] = [];

function mountFace(
  viewModel: RadioViewModel,
  appearance: 'standard' | 'sdr' | 'semantic' = 'standard',
): HTMLElement {
  const target = document.createElement('div');
  document.body.appendChild(target);
  components.push(mount(VfoSurface, {
    target, props: { viewModel, appearance } as ComponentProps<typeof VfoSurface>,
  }));
  flushSync();
  return target;
}

// The label each face draws is the shared unit's own (`[data-memory-tag]`,
// MOR-5853) — present only where a tag is drawn.
const unit = (root: HTMLElement, scope: string) =>
  Array.from(root.querySelectorAll(`${scope} [data-memory-tag]`));
const tags = (root: HTMLElement) => unit(root, '[data-tray-tab="mem"]');
const tileTags = (root: HTMLElement) => unit(root, '[data-vfo-tile]');

/** What proves the label is the shared unit, not a face's own text: the unit
 *  names the form it chose, and carries the full text as its title. */
const drawnByTheUnit = (tag: Element, text: string) => {
  expect(tag.textContent?.trim()).toBe(text);
  expect(tag.getAttribute('data-memory-tag-form')).toBe('full');
  expect(tag.getAttribute('title')).toBe(text);
};

afterEach(() => {
  components.forEach((component) => unmount(component));
  components = [];
  document.body.innerHTML = '';
});

describe('the radio view model carries the memory tag (MOR-5759)', () => {
  it('emits it in memory mode', () => {
    expect(toRadioViewModel({ ...FTX1_STATE, ...MEMORY }, FTX1_CAPABILITIES)?.memoryTag).toEqual(TAG);
  });

  it.each([
    ['VFO mode', { tuningSource: 'vfo' }],
    ['a null channel', { memoryChannel: null }],
    ['an unknown source string', { tuningSource: 'satellite' }],
  ] satisfies [string, Pick<ServerState, 'tuningSource' | 'memoryChannel'>][])('omits the key with %s', (_label, override) => {
    const view = toRadioViewModel({ ...FTX1_STATE, ...MEMORY, ...override }, FTX1_CAPABILITIES);
    expect(view !== null && Object.hasOwn(view, 'memoryTag')).toBe(false);
  });

  it('round-trips through the view-model validator', () => {
    expect(validateRadioViewModel({ ...topologyFixtures['1/single'], memoryTag: TAG }).memoryTag)
      .toEqual(TAG);
  });
});

describe('the Standard VFO block draws the memory tag (MOR-5759)', () => {
  it('single receiver: the tag sits in the main block tray, drawn by the shared unit', () => {
    const root = mountFace(validateRadioViewModel({ ...topologyFixtures['1/single'], memoryTag: TAG }));
    expect(tags(root)).toHaveLength(1);
    drawnByTheUnit(tags(root)[0], 'MEM 25 · Cape Coral');
  });

  it('shows only the number when the radio sent no name', () => {
    const root = mountFace(validateRadioViewModel({
      ...topologyFixtures['1/single'], memoryTag: memoryTagFixture({ ...MEMORY, memoryChannelName: null }),
    }));
    expect(tags(root)[0].textContent?.trim()).toBe('MEM 25');
  });

  it('draws no tag and adds no tray tab in VFO mode', () => {
    const root = mountFace(topologyFixtures['1/single']);
    expect(tags(root)).toHaveLength(0);
    root.querySelectorAll('[data-tray-tab]').forEach((tab) => {
      expect(['band', 'ant', 'bw']).toContain(tab.getAttribute('data-tray-tab'));
    });
  });

  it('dual receiver: MAIN shows the tag, the sub receiver never does', () => {
    const root = mountFace(validateRadioViewModel({ ...topologyFixtures['2/main_sub'], memoryTag: TAG }));
    expect(tags(root)).toHaveLength(1);
    expect(root.querySelector('[data-receiver-instrument="MAIN"] [data-tray-tab="mem"]')).not.toBeNull();
    expect(root.querySelector('[data-receiver-instrument="SUB"] [data-tray-tab="mem"]')).toBeNull();
  });

  it.each(['A', 'B'] as const)('A/B pair: the tag follows MAIN on VFO %s', (active) => {
    const base = topologyFixtures['1/ab'];
    const onActive = (vfo: RadioViewModel['vfos'][number]) =>
      vfo.slot.kind === 'slotted' && vfo.slot.id === active;
    const root = mountFace(validateRadioViewModel({
      ...base,
      memoryTag: TAG,
      vfos: base.vfos.map((vfo) => ({ ...vfo, isActive: onActive(vfo), isActiveSlot: onActive(vfo) })),
    }));
    const other = active === 'A' ? 'B' : 'A';
    expect(tags(root)).toHaveLength(1);
    expect(root.querySelector(`[data-standard-vfo-slot="${active}"] [data-tray-tab="mem"]`)).not.toBeNull();
    expect(root.querySelector(`[data-standard-vfo-slot="${other}"] [data-tray-tab="mem"]`)).toBeNull();
  });
});

describe('the SDR and semantic VFO tiles draw the memory tag (MOR-5759)', () => {
  // The FTX-1 topology: two unslotted receivers, each one selected slot.
  const inMemory = () => validateRadioViewModel({ ...topologyFixtures['2/ab_shared'], memoryTag: TAG });

  it.each(['sdr', 'semantic'] as const)('%s: MAIN\'s tile carries the tag, SUB\'s tile never does', (appearance) => {
    const root = mountFace(inMemory(), appearance);
    expect(root.querySelector(`[data-vfo-appearance="${appearance}"]`)).not.toBeNull();
    expect(root.querySelectorAll('[data-vfo-tile][data-vfo-receiver="SUB"]')).toHaveLength(1);
    expect(tileTags(root)).toHaveLength(1);
    drawnByTheUnit(tileTags(root)[0], 'MEM 25 · Cape Coral');
    expect(tileTags(root)[0].closest('[data-vfo-tile][data-vfo-receiver="MAIN"]')).not.toBeNull();
    expect(root.querySelector('[data-vfo-tile][data-vfo-receiver="SUB"] [data-memory-tag]')).toBeNull();
  });

  it.each(['sdr', 'semantic'] as const)('%s: draws no tag in VFO mode', (appearance) => {
    const root = mountFace(topologyFixtures['2/ab_shared'], appearance);
    expect(root.querySelector('[data-vfo-tile][data-vfo-receiver="MAIN"]')).not.toBeNull();
    expect(tileTags(root)).toHaveLength(0);
  });
});
