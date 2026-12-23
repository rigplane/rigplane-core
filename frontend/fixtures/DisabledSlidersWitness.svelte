<script lang="ts">
  /**
   * MOR-6188 — disabled-slider witness for
   * tests/e2e/visual/disabled-sliders.spec.ts.
   *
   * Every value-control renderer, and every variant that carries its own
   * hover rule, is mounted twice: DISABLED with a `title` (the slider under
   * test) and ENABLED (the twin that proves each gesture of the spec reaches a
   * slider on this page at all). The bindings are the real ones — `ValueControl`
   * raw props and `createContinuousPair` — so a command that gets past the
   * lease lands in the `commands()` handle the spec reads off `window`.
   *
   * The `title` sits where production puts it: on the renderer's wrapper
   * (the `title` prop of the control), never on the case container.
   */
  import { onDestroy } from 'svelte';
  import ValueControl from '../src/components-v2/controls/value-control/ValueControl.svelte';
  import DualParamRenderer from '../src/components-v2/controls/value-control/DualParamRenderer.svelte';
  import { professionalSkin } from '../src/components-v2/controls/value-control/skins';
  import {
    createContinuousPair,
    createLegacyContinuousPairPolicy,
    type ContinuousPairBinding,
  } from '../src/primitives/scalar/continuous-pair.svelte';

  type Variant = 'modern' | 'hardware' | 'hardware-illuminated';
  type ScalarRenderer = 'hbar' | 'bipolar' | 'discrete' | 'knob' | 'professional';

  interface ScalarCase {
    readonly id: string;
    readonly renderer: ScalarRenderer;
    readonly variant: Variant;
    readonly tickStyle?: 'ruler' | 'led' | 'notch';
    /** The row is drawn around a centre, the way the shipped IF-shift rows are. */
    readonly bipolar?: true;
  }

  const SCALARS: readonly ScalarCase[] = [
    { id: 'hbar-modern', renderer: 'hbar', variant: 'modern' },
    { id: 'hbar-hardware', renderer: 'hbar', variant: 'hardware' },
    { id: 'hbar-illuminated', renderer: 'hbar', variant: 'hardware-illuminated' },
    { id: 'bipolar-modern', renderer: 'bipolar', variant: 'modern', bipolar: true },
    { id: 'bipolar-hardware', renderer: 'bipolar', variant: 'hardware', bipolar: true },
    {
      id: 'bipolar-illuminated', renderer: 'bipolar', variant: 'hardware-illuminated',
      bipolar: true,
    },
    { id: 'discrete-modern-notch', renderer: 'discrete', variant: 'modern', tickStyle: 'notch' },
    { id: 'discrete-modern-ruler', renderer: 'discrete', variant: 'modern', tickStyle: 'ruler' },
    { id: 'discrete-modern-led', renderer: 'discrete', variant: 'modern', tickStyle: 'led' },
    { id: 'discrete-hardware', renderer: 'discrete', variant: 'hardware', tickStyle: 'ruler' },
    {
      id: 'discrete-illuminated', renderer: 'discrete', variant: 'hardware-illuminated',
      tickStyle: 'led',
    },
    { id: 'knob-modern', renderer: 'knob', variant: 'modern' },
    { id: 'knob-hardware', renderer: 'knob', variant: 'hardware' },
    { id: 'knob-professional', renderer: 'professional', variant: 'modern' },
  ];

  const PAIRS: ReadonlyArray<{ readonly id: string; readonly variant: Variant }> = [
    { id: 'dual-illuminated', variant: 'hardware-illuminated' },
    { id: 'dual-modern', variant: 'modern' },
  ];

  /** The tooltip a disabled slider must show: its wrapper's `title`. */
  const REASON = 'Not supported by this radio';

  /** `id` is the disabled twin, `id--enabled` the one the gestures must move. */
  const twinId = (id: string, off: boolean): string => (off ? id : `${id}--enabled`);
  const TWIN_STATES: readonly boolean[] = [true, false];

  let values = $state<Record<string, number>>(Object.fromEntries(
    SCALARS.flatMap((scalar) => TWIN_STATES.map((off) => [
      twinId(scalar.id, off), scalar.bipolar ? 0 : 40,
    ])),
  ));
  let pairValues = $state<Record<string, { rf: number; sql: number }>>(Object.fromEntries(
    PAIRS.flatMap((pair) => TWIN_STATES.map((off) => [twinId(pair.id, off), { rf: 100, sql: 0 }])),
  ));
  const commands: Array<{ id: string; value: string }> = [];

  function request(id: string): (value: number) => void {
    return (value) => {
      commands.push({ id, value: String(value) });
      values[id] = value;
    };
  }

  const PAIR_DOMAIN = { min: 0, max: 100, step: 2, defaultValue: null, fineStepDivisor: 10 };
  const pairBindings = new Map<string, ContinuousPairBinding>(
    PAIRS.flatMap((pair) => TWIN_STATES.map((off) => {
      const id = twinId(pair.id, off);
      return [id, createContinuousPair(
        () => ({
          evidence: 'reading' as const,
          ownerKey: id,
          enabled: !off,
          domain: PAIR_DOMAIN,
          rf: {
            reading: { status: 'known' as const, value: pairValues[id].rf },
            availability: 'available' as const,
          },
          sql: {
            reading: { status: 'known' as const, value: pairValues[id].sql },
            availability: 'available' as const,
          },
          requestRf: (value: number) => {
            commands.push({ id, value: `rf ${value}` });
            pairValues[id].rf = value;
          },
          requestSql: (value: number) => {
            commands.push({ id, value: `sql ${value}` });
            pairValues[id].sql = value;
          },
        }),
        createLegacyContinuousPairPolicy({ keyboardDebounceMs: 0 }),
      )];
    })),
  );
  onDestroy(() => {
    for (const binding of pairBindings.values()) binding.destroy();
  });

  (window as unknown as { __disabledSliders: unknown }).__disabledSliders = {
    commands: () => commands.map((command) => ({ ...command })),
  };
</script>

{#each SCALARS as scalar (scalar.id)}
  {#each TWIN_STATES as off (String(off))}
    {@const id = twinId(scalar.id, off)}
    {@const knob = scalar.renderer === 'knob' || scalar.renderer === 'professional'}
    <div class="case" data-case={id} data-disabled={off ? 'true' : 'false'}>
      <ValueControl
        renderer={knob ? 'knob' : scalar.renderer}
        skin={scalar.renderer === 'professional' ? professionalSkin : undefined}
        label={scalar.id}
        value={values[id]}
        min={scalar.bipolar ? -50 : 0}
        max={scalar.bipolar ? 50 : 100}
        step={5}
        keyboardStep={5}
        defaultValue={scalar.bipolar ? 0 : 40}
        disabled={off}
        title={off ? REASON : undefined}
        onChange={request(id)}
        variant={scalar.variant}
        tickStyle={scalar.tickStyle}
        tickLabels={scalar.tickStyle === 'ruler' ? ['0', '50', '100'] : undefined}
        arcAngle={270}
        tickCount={knob ? 11 : 0}
        debounceMs={0}
      />
    </div>
  {/each}
{/each}

{#each PAIRS as pair (pair.id)}
  {#each TWIN_STATES as off (String(off))}
    {@const id = twinId(pair.id, off)}
    <div class="case" data-case={id} data-disabled={off ? 'true' : 'false'}>
      <DualParamRenderer
        binding={pairBindings.get(id)!}
        variant={pair.variant}
        title={off ? REASON : undefined}
      />
    </div>
  {/each}
{/each}

<style>
  .case {
    min-width: 140px;
  }
</style>
