import { afterEach, describe, expect, it, beforeEach, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { installObservedAudioState, lcdStreamFixture } from './scope-stream-fixture';
import { projectPeerSplitDisplay } from '../../../semantic/radio-display-model';
import type { RadioViewModel } from '../../../semantic/radio-view-model';
import { topologyFixtures, withAudioOnlyScope } from '../../../semantic/fixtures/topologies';
import { CAPE_CORAL, memoryTagFixture } from '$lib/runtime/props/__tests__/support/memory-tag-fixture';
import PeerSplitDisplay from '../PeerSplitDisplay.svelte';
import DominantUnifiedDisplay from '../DominantUnifiedDisplay.svelte';
import CenterstageDisplay from '../CenterstageDisplay.svelte';
import PanadapterDisplay from '../PanadapterDisplay.svelte';

const variants = [PeerSplitDisplay, DominantUnifiedDisplay, CenterstageDisplay, PanadapterDisplay];
const names = ['Peer Split', 'Unified', 'Centerstage', 'Panadapter'];
let component: ReturnType<typeof mount> | undefined;
afterEach(() => {
  if (component) unmount(component);
  component = undefined;
  document.body.innerHTML = '';
});

function render(index: number, view: RadioViewModel) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const model = projectPeerSplitDisplay(view);
  const frame = {
    source: 'audio-fft', receiver: 'MAIN', freshness: 'fresh',
    startHz: 0, endHz: 4_000, pixels: Uint8Array.from([0, 0.5, 1], value => Math.round(value * 255)),
  };
  component = mount(variants[index], {
    target,
    props: {
      model, scopeStream: lcdStreamFixture(frame), audioScopeStream: lcdStreamFixture(frame),
    },
  });
  flushSync(); return target;
}

for (const [index, name] of names.entries()) {
  describe(`${name} topology display slots`, () => {
    it.each(['A', 'B'] as const)('keeps fixed A/B frequencies and one physical FFT with %s active', (active) => {
      const fixture = withAudioOnlyScope(topologyFixtures['1/ab']);
      const target = render(index, {
        ...fixture,
        vfos: fixture.vfos.map((vfo) => ({
          ...vfo,
          isActive: vfo.slot.kind === 'slotted' && vfo.slot.id === active,
          isActiveSlot: vfo.slot.kind === 'slotted' && vfo.slot.id === active,
        })),
      });
      const frequencies = [...target.querySelectorAll('[data-testid^="lcd-frequency-"]')];
      expect(frequencies.map((node) => node.getAttribute('data-testid'))).toEqual([
        'lcd-frequency-A', 'lcd-frequency-B',
      ]);
      expect(frequencies.map((node) => node.textContent?.replace(/\s/g, ''))).toEqual([
        '7.100.000', '7.150.000',
      ]);
      expect(target.querySelectorAll('[data-fft-mode="live"]')).toHaveLength(1);
      expect(target.querySelectorAll('[data-receiver="SUB"]')).toHaveLength(0);
    });

    it('renders an unknown B frequency without substituting A', () => {
      const fixture = topologyFixtures['1/ab'];
      const target = render(index, {
        ...fixture,
        vfos: fixture.vfos.map((vfo) => ({
          ...vfo, frequencyHz: vfo.slot.kind === 'slotted' && vfo.slot.id === 'B' ? null : vfo.frequencyHz,
        })),
      });
      expect(target.querySelector('[data-testid="lcd-frequency-B"]')?.getAttribute('data-state')).toBe('unknown');
      expect(target.querySelector('[data-testid="lcd-frequency-A"]')?.getAttribute('data-state')).toBe('known');
    });

    it('preserves dual receiver frequency identities', () => {
      const target = render(index, topologyFixtures['2/main_sub']);
      expect([...target.querySelectorAll('[data-testid^="lcd-frequency-"]')]
        .map((node) => node.getAttribute('data-testid'))).toEqual([
        'lcd-frequency-MAIN', 'lcd-frequency-SUB',
      ]);
    });
  });
}


let restoreAudioState: () => void;
beforeEach(() => { restoreAudioState = installObservedAudioState(); vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} }); });
afterEach(() => { restoreAudioState(); vi.unstubAllGlobals(); });

// MOR-5759: the memory channel of the MAIN readout, carried by the receiver
// display projection into every face this layout can select. The same memory
// snapshot everywhere: one tag, on MAIN, whatever receiver is active.
describe('memory tag in every segmentline face (MOR-5759)', () => {
  // The tag comes from the one derivation (MOR-5853: short forms included).
  const TAG = memoryTagFixture(CAPE_CORAL);
  const MAIN_BOX = [
    '[data-testid="lcd-peer-column"][data-receiver="MAIN"]',
    '[data-testid="lcd-dominant-main"]',
    '[data-testid="centerstage-hero"]',
    '[data-testid="panadapter-frequency-column"][data-receiver="MAIN"]',
  ];
  const inMemory = (active: 'MAIN' | 'SUB'): RadioViewModel => {
    const base = topologyFixtures['2/ab_shared'];
    return {
      ...base,
      activeReceiver: { status: 'known', receiver: active },
      vfos: base.vfos.map((vfo) => ({ ...vfo, isActive: vfo.receiver === active })),
      memoryTag: TAG,
    };
  };
  const tagIn = (root: HTMLElement) => [...root.querySelectorAll('[data-memory-tag]')];

  // Centerstage's hero is the ACTIVE receiver, so MAIN's tag shows there only
  // while MAIN is active; the three production faces label MAIN's own column.
  const cases = names.flatMap((name, index) => (index === 2 ? ['MAIN'] : ['MAIN', 'SUB'])
    .map((active) => [name, index, active] as [string, number, 'MAIN' | 'SUB']));

  it.each(cases)('%s: exactly one MAIN tag while %s is active, drawn by the shared unit', (_name, index, active) => {
    const root = render(index, inMemory(active));
    const tags = tagIn(root);
    expect(tags).toHaveLength(1);
    expect(tags[0].textContent?.trim()).toBe('MEM 25 · Cape Coral');
    // What proves it is the shared `MemoryTag`, not a face's own text
    // (MOR-5853): the unit names the form it chose and carries the full
    // text as its title.
    expect(tags[0].getAttribute('data-memory-tag-form')).toBe('full');
    expect(tags[0].getAttribute('title')).toBe('MEM 25 · Cape Coral');
    expect(tags[0].closest(MAIN_BOX[index])).not.toBeNull();
    expect(tags[0].closest('[data-testid="lcd-dominant-sub"], [data-testid="centerstage-secondary"]')).toBeNull();
  });

  it.each(names.map((name, index) => [name, index] as [string, number]))('%s: no tag in VFO mode', (_name, index) => {
    const root = render(index, topologyFixtures['2/ab_shared']);
    expect(root.querySelector('[data-testid^="lcd-frequency-"]')).not.toBeNull();
    expect(tagIn(root)).toHaveLength(0);
  });

  it.each(names.map((name, index) => [name, index] as [string, number]))('%s: the sub receiver never carries a tag', (_name, index) => {
    // Two receivers, the radio tuned to a memory: MAIN's readout alone.
    const root = render(index, { ...topologyFixtures['2/main_sub'], memoryTag: TAG });
    expect(tagIn(root)).toHaveLength(1);
    expect(root.querySelector('[data-receiver="SUB"] [data-memory-tag]')).toBeNull();
  });

  it.each(names.map((name, index) => [name, index] as [string, number]))('%s: MAIN\'s unselected slot draws nothing', (_name, index) => {
    // The one show rule: without MAIN's selected slot on screen there is no
    // tag anywhere, however the faces would place it.
    const base = topologyFixtures['2/ab_shared'];
    const root = render(index, {
      ...base,
      vfos: base.vfos.map((vfo) => ({ ...vfo, isActiveSlot: vfo.receiver !== 'MAIN' })),
      memoryTag: TAG,
    });
    expect(tagIn(root)).toHaveLength(0);
  });
});
