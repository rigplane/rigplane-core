/**
 * MOR-6188 — disabled-slider witness entry: mounts
 * `DisabledSlidersWitness.svelte` (every value-control renderer, disabled
 * and enabled, plus the RF/SQL pair) over the same theme layer, app
 * stylesheet and font faces the harness pages use, so computed styles here
 * are the shipped ones. Driven by
 * `tests/e2e/visual/disabled-sliders.spec.ts`.
 *
 * The command log lives here, not in the component, so that the record the
 * spec reads is type-checked against the one written.
 */
import { flushSync, mount } from 'svelte';
import '../src/app.css';
import DisabledSlidersWitness from './DisabledSlidersWitness.svelte';

// The default `?theme=v2` of the sibling entries is not a query here: this
// page exists for one spec and always carries the token layer.
await import('../src/components-v2/theme/index');

// Same font settle as `main.ts` (MOR-2713): a face that is still loading
// changes the metrics the spec reads off the sliders.
await Promise.all(Array.from(document.fonts, (face) => face.load()));

export interface WitnessCommand {
  readonly id: string;
  readonly value: string;
}

declare global {
  interface Window {
    __disabledSliders: { commands: () => WitnessCommand[] };
  }
}

const commands: WitnessCommand[] = [];
window.__disabledSliders = { commands: () => commands.map((command) => ({ ...command })) };

mount(DisabledSlidersWitness, {
  target: document.getElementById('app')!,
  props: { record: (command: WitnessCommand) => { commands.push(command); } },
});
flushSync();
document.body.dataset.harnessReady = 'true';
