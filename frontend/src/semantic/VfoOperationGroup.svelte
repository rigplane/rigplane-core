<script module lang="ts">
  import type { Snippet } from 'svelte';
  import type {
    BooleanFact,
    RadioViewModel,
  } from './radio-view-model';
  import type {
    VfoOperationIntent,
    VfoOperationProjection,
    VfoRadioFunctionOperation,
  } from './vfo-operation-projection';

  interface Props {
    appearance: 'semantic' | 'sdr' | 'standard';
    scheme: RadioViewModel['vfoScheme'];
    equalizeDirection?: string;
    projection: VfoOperationProjection;
    digest?: { rx: string; tx: string; splitState: 'true' | 'false' | 'mixed' };
    onIntent: (intent: VfoOperationIntent) => void;
    controls?: Snippet<[vfoMemory: Snippet | undefined]>;
  }

  let sequence = 0;
</script>

<script lang="ts">
  import { controlTooltip, vfoEqualizeTooltip } from '$lib/i18n/control-tooltip';
  import { CAPABILITY_ATTRIBUTE, CAPABILITY_DATA_KEY, TRANSMIT_CAPABILITIES } from '$lib/transmit-capabilities';
  import '../components-v2/controls/control-button.css';
  import { HardwareButton } from '$lib/Button';
  import { t } from '$lib/i18n';
  import ActiveReceiverToggle from '../components-v2/vfo/ActiveReceiverToggle.svelte';
  import { vfoEqualLabel, vfoSwapLabel } from '../components-v2/vfo/vfo-ops-utils';
  import { disabledReasonText } from './disabled-reason';

  let {
    appearance,
    scheme,
    equalizeDirection,
    projection,
    digest,
    onIntent,
    controls,
  }: Props = $props();

  const reasonIdPrefix = `vfo-operation-reason-${++sequence}`;
  let active = $derived(projection.activeReceiver.reading.status === 'known'
    ? projection.activeReceiver.reading.receiver : null);
  let hasReceiverSelector = $derived(projection.activeReceiver.availability.structural);
  let hasActions = $derived([
    projection.activeReceiver.availability,
    projection.equalize.availability,
    projection.swap.availability,
  ].some((operation) => operation.structural));
  let receiverAvailability = $derived({
    MAIN: projection.activeReceiver.options[0].availability,
    SUB: projection.activeReceiver.options[1].availability,
  });
  let hasLatching = $derived(
    projection.split.availability.structural || projection.dualWatch.availability.structural,
  );
  let functions = $derived(projection.radioFunctions);
  let hasFunctions = $derived([
    functions.tuner.availability,
    functions.vox.availability,
    functions.dialLock.availability,
  ].some((operation) => operation.structural));
  /** MOR-5872: the V/M key is a latching toggle with a lit state, so it
   *  stands in the row of SPLIT and DW, above the divider. */
  let hasVfoMemory = $derived(functions.vfoMemory.availability.structural);
  let hasStandardBridge = $derived(
    hasReceiverSelector
    || projection.equalize.availability.structural
    || projection.swap.availability.structural
    || hasLatching
    || hasVfoMemory
    || hasFunctions,
  );

  function triState(fact: BooleanFact): 'true' | 'false' | 'mixed' {
    return fact.status === 'known' ? String(fact.value) as 'true' | 'false' : 'mixed';
  }

  function stateWord(fact: { status: 'known'; value: boolean }): string {
    return t(fact.value ? 'core.vfo.state.on' : 'core.vfo.state.off');
  }

  /** A key over an unread fact carries no state claim: it renders as a
   *  plain button — `role="switch"` without `aria-checked` would read as an
   *  invented "off" (aria-checked is REQUIRED on switch, WAI-ARIA 1.2).
   *  "Tuning" is a KNOWN state: the key stays a checked switch and the
   *  name says it ("Tuner: tuning") — "mixed" is not valid on switch. */
  function switchRole(fact: BooleanFact): 'switch' | undefined {
    return fact.status === 'known' ? 'switch' : undefined;
  }

  function checkedState(fact: BooleanFact): 'true' | 'false' | undefined {
    return fact.status === 'known' ? String(fact.value) as 'true' | 'false' : undefined;
  }

  function switchLabel(label: string, fact: BooleanFact): string {
    return fact.status === 'known' ? `${label}: ${stateWord(fact)}` : label;
  }

  function boolFact(operation: VfoRadioFunctionOperation): BooleanFact {
    const reading = operation.reading;
    return reading.status === 'known' && typeof reading.value === 'boolean'
      ? { status: 'known', value: reading.value } : { status: 'unknown' };
  }

  function atuValue(operation: VfoRadioFunctionOperation): 'on' | 'off' | 'tuning' | null {
    const reading = operation.reading;
    return reading.status === 'known'
      && (reading.value === 'on' || reading.value === 'off' || reading.value === 'tuning')
      ? reading.value : null;
  }

  /** The ATU word 'tuning' is the enum value the panel badges already print
   *  (VfoSurface's TUNE badge); on/off reuse the catalog state words. */
  function tunerStateWord(operation: VfoRadioFunctionOperation): string {
    const value = atuValue(operation);
    return value === 'tuning' ? value : t(value === 'on' ? 'core.vfo.state.on' : 'core.vfo.state.off');
  }

  function tunerRole(operation: VfoRadioFunctionOperation): 'switch' | undefined {
    return atuValue(operation) === null ? undefined : 'switch';
  }

  /** Tuning is a lit state: checked, with the name carrying the word
   *  "tuning" (see `tunerStateWord`). */
  function tunerChecked(operation: VfoRadioFunctionOperation): 'true' | 'false' | undefined {
    const value = atuValue(operation);
    return value === null ? undefined : value === 'off' ? 'false' : 'true';
  }

  function functionReason(operation: VfoRadioFunctionOperation): string | undefined {
    if (operation.availability.operational || !operation.availability.structural) return undefined;
    return disabledReasonText(operation.availability);
  }

  function reasonId(name: string, reason: string | undefined): string | undefined {
    return reason ? `${reasonIdPrefix}-${name}` : undefined;
  }

  function emit(intent: VfoOperationIntent): void {
    onIntent(intent);
  }
</script>

{#snippet vfoMemoryKey()}
  {@const id = reasonId('vfo-memory', functionReason(functions.vfoMemory))}
  {@const memory = boolFact(functions.vfoMemory)}
  <HardwareButton
    indicator="edge-left"
    color="cyan"
    role={switchRole(memory)}
    ariaChecked={checkedState(memory)}
    active={memory.status === 'known' && memory.value}
    ariaLabel={switchLabel(t('core.vfo.toggleVfoMemory'), memory)}
    describedBy={id}
    title={[t('core.vfo.toggleVfoMemory'), functionReason(functions.vfoMemory)].filter(Boolean).join('\n')}
    disabled={!functions.vfoMemory.availability.operational}
    data={{ 'vfo-memory': true }}
    onclick={() => emit({ kind: 'toggle-vfo-memory' })}
  >V/M</HardwareButton>
  {#if id}<span {id} class="sr-only">{functionReason(functions.vfoMemory)}</span>{/if}
{/snippet}

  {#if controls}
    {@render controls(appearance === 'standard' && hasVfoMemory ? vfoMemoryKey : undefined)}
  {:else if appearance === 'standard'}
    {#if hasStandardBridge}
      <div
        class="vfo-ops"
        data-vfo-operation-appearance={appearance}
        data-testid="vfo-ops"
        data-dual-action-block
        data-disabled-reason={projection.groupReason ? 'vfo-identity-unknown' : undefined}
        title={projection.groupReason}
      >
        {#if hasReceiverSelector}
          <ActiveReceiverToggle
            {active}
            availability={receiverAvailability}
            segmentLabels={{ MAIN: 'MAIN', SUB: 'SUB' }}
            allowReselect
            embedded
            hardware
            onChange={(receiver) => emit({ kind: 'select-receiver', receiver })}
          />
        {/if}

        {#if projection.swap.availability.structural || projection.equalize.availability.structural}
          <div class="ops-row">
            {#if projection.swap.availability.structural}
              {@const id = reasonId('swap', projection.swap.availability.reason)}
              <HardwareButton
                indicator="edge-left"
                color="cyan"
                ariaLabel={vfoSwapLabel(scheme)}
                describedBy={id}
                title={controlTooltip('vfoSwap', projection.swap.availability.reason)}
                disabled={!projection.swap.availability.operational}
                data={{ 'vfo-swap': true, 'dual-action': 'swap', op: 'swap', color: 'muted', [CAPABILITY_DATA_KEY]: TRANSMIT_CAPABILITIES.vfoTransfer.id }}
                onclick={() => emit({ kind: 'swap' })}
              >{vfoSwapLabel(scheme)}</HardwareButton>
              {#if id}<span {id} class="sr-only">{projection.swap.availability.reason}</span>{/if}
            {/if}

            {#if projection.equalize.availability.structural}
              {@const id = reasonId('equalize', projection.equalize.availability.reason)}
              <HardwareButton
                indicator="edge-left"
                color="cyan"
                ariaLabel={vfoEqualLabel(scheme)}
                describedBy={id}
                title={vfoEqualizeTooltip(equalizeDirection, projection.equalize.availability.reason)}
                disabled={!projection.equalize.availability.operational}
                data={{ 'vfo-equalize': true, 'dual-action': 'equalize', op: 'copy', color: 'muted', [CAPABILITY_DATA_KEY]: TRANSMIT_CAPABILITIES.vfoTransfer.id }}
                onclick={() => emit({ kind: 'equalize' })}
              >{vfoEqualLabel(scheme)}</HardwareButton>
              {#if id}<span {id} class="sr-only">{projection.equalize.availability.reason}</span>{/if}
            {/if}

          </div>
        {/if}

        {#if hasLatching || hasVfoMemory}
          <!-- MOR-5872: with SPLIT, DW and V/M all present the latching row
               holds three keys and takes the block's three-key rule
               (`functions-row`: two of six columns each, the size of
               TUNER/VOX/LOCK); with two keys each keeps its half. -->
          {@const latchingIsThreeWide = projection.split.availability.structural
            && projection.dualWatch.availability.structural && hasVfoMemory}
          <div class="ops-row" class:functions-row={latchingIsThreeWide}>
            {#if projection.split.availability.structural}
              {@const splitReasonId = reasonId('split', projection.split.availability.reason)}
              <HardwareButton
                indicator="edge-left"
                color="cyan"
                role={switchRole(projection.split.reading)}
                ariaChecked={checkedState(projection.split.reading)}
                active={projection.split.reading.status === 'known' && projection.split.reading.value}
                ariaLabel={switchLabel(t('core.vfo.split.label'), projection.split.reading)}
                describedBy={splitReasonId}
                title={controlTooltip('split', projection.split.availability.reason)}
                disabled={!projection.split.availability.operational}
                data={{ 'vfo-split': true, op: 'split', color: 'cyan', [CAPABILITY_DATA_KEY]: TRANSMIT_CAPABILITIES.split.id }}
                onclick={() => emit({ kind: 'toggle-split' })}
              >SPLIT</HardwareButton>
              {#if splitReasonId}<span id={splitReasonId} class="sr-only">{projection.split.availability.reason}</span>{/if}
            {/if}

            {#if projection.dualWatch.availability.structural}
              {@const dualWatchReasonId = reasonId('dual-watch', projection.dualWatch.availability.reason)}
              <HardwareButton
                indicator="edge-left"
                color="cyan"
                role={switchRole(projection.dualWatch.reading)}
                ariaChecked={checkedState(projection.dualWatch.reading)}
                active={projection.dualWatch.reading.status === 'known' && projection.dualWatch.reading.value}
                ariaLabel={switchLabel(t('core.vfo.dualWatch.label'), projection.dualWatch.reading)}
                describedBy={dualWatchReasonId}
                title={controlTooltip('dualWatch', projection.dualWatch.availability.reason)}
                disabled={!projection.dualWatch.availability.operational}
                data={{ 'vfo-dual-watch': true, op: 'dw', color: 'green' }}
                onclick={() => emit({ kind: 'toggle-dual-watch' })}
              >DW</HardwareButton>
              {#if dualWatchReasonId}<span id={dualWatchReasonId} class="sr-only">{projection.dualWatch.availability.reason}</span>{/if}
            {/if}

            {#if hasVfoMemory}
              {@render vfoMemoryKey()}
            {/if}
          </div>
        {/if}

        {#if hasFunctions}
          <div class="bridge-divider" aria-hidden="true"></div>
          <div class="ops-row functions-row">
            {#if functions.tuner.availability.structural}
              {@const id = reasonId('tuner', functionReason(functions.tuner))}
              <HardwareButton
                indicator="edge-left"
                color={atuValue(functions.tuner) === 'tuning' ? 'amber' : 'red'}
                role={tunerRole(functions.tuner)}
                ariaChecked={tunerChecked(functions.tuner)}
                active={atuValue(functions.tuner) === 'on' || atuValue(functions.tuner) === 'tuning'}
                ariaLabel={atuValue(functions.tuner) === null
                  ? 'Tuner'
                  : `Tuner: ${tunerStateWord(functions.tuner)}`}
                describedBy={id}
                title={controlTooltip('tuner', functionReason(functions.tuner))}
                disabled={!functions.tuner.availability.operational}
                data={{ 'vfo-tuner': true, [CAPABILITY_DATA_KEY]: TRANSMIT_CAPABILITIES.atu.id }}
                onclick={() => emit({ kind: 'toggle-tuner' })}
              >TUNER</HardwareButton>
              {#if id}<span {id} class="sr-only">{functionReason(functions.tuner)}</span>{/if}
            {/if}

            {#if functions.vox.availability.structural}
              {@const id = reasonId('vox', functionReason(functions.vox))}
              {@const vox = boolFact(functions.vox)}
              <HardwareButton
                indicator="edge-left"
                color="violet"
                role={switchRole(vox)}
                ariaChecked={checkedState(vox)}
                active={vox.status === 'known' && vox.value}
                ariaLabel={switchLabel('VOX', vox)}
                describedBy={id}
                title={controlTooltip('vox', functionReason(functions.vox))}
                disabled={!functions.vox.availability.operational}
                data={{ 'vfo-vox': true, [CAPABILITY_DATA_KEY]: TRANSMIT_CAPABILITIES.vox.id }}
                onclick={() => emit({ kind: 'toggle-vox' })}
              >VOX</HardwareButton>
              {#if id}<span {id} class="sr-only">{functionReason(functions.vox)}</span>{/if}
            {/if}

            {#if functions.dialLock.availability.structural}
              {@const id = reasonId('dial-lock', functionReason(functions.dialLock))}
              {@const lock = boolFact(functions.dialLock)}
              <HardwareButton
                indicator="edge-left"
                color="cyan"
                role={switchRole(lock)}
                ariaChecked={checkedState(lock)}
                active={lock.status === 'known' && lock.value}
                ariaLabel={switchLabel('Lock', lock)}
                describedBy={id}
                title={controlTooltip('dialLock', functionReason(functions.dialLock))}
                disabled={!functions.dialLock.availability.operational}
                data={{ 'vfo-lock': true }}
                onclick={() => emit({ kind: 'toggle-dial-lock' })}
              >LOCK</HardwareButton>
              {#if id}<span {id} class="sr-only">{functionReason(functions.dialLock)}</span>{/if}
            {/if}
          </div>
        {/if}
      </div>
    {/if}
  {:else}
  {#if hasLatching}
  <div class="fact-toggles" data-vfo-operation-appearance={appearance}>
    {#if projection.split.availability.structural}
      {@const splitReasonId = reasonId('split', projection.split.availability.reason)}
      <button
        type="button"
        class="fact-toggle"
        class:v2-control-button={appearance !== 'semantic'}
        data-vfo-split
        {...{ [CAPABILITY_ATTRIBUTE]: TRANSMIT_CAPABILITIES.split.id }}
        data-op="split"
        data-active={triState(projection.split.reading)}
        data-color="cyan"
        role={switchRole(projection.split.reading)}
        aria-checked={checkedState(projection.split.reading)}
        aria-label={switchLabel(t('core.vfo.split.label'), projection.split.reading)}
        aria-describedby={splitReasonId}
        title={controlTooltip('split', projection.split.availability.reason)}
        disabled={!projection.split.availability.operational}
        onclick={() => emit({ kind: 'toggle-split' })}
      >SPLIT</button>
      {#if splitReasonId}<span id={splitReasonId} class="sr-only">{projection.split.availability.reason}</span>{/if}
    {/if}

    {#if projection.dualWatch.availability.structural}
      {@const dualWatchReasonId = reasonId('dual-watch', projection.dualWatch.availability.reason)}
      <button
        type="button"
        class="fact-toggle"
        class:v2-control-button={appearance !== 'semantic'}
        data-vfo-dual-watch
        data-op="dw"
        data-active={triState(projection.dualWatch.reading)}
        data-color="green"
        role={switchRole(projection.dualWatch.reading)}
        aria-checked={checkedState(projection.dualWatch.reading)}
        aria-label={switchLabel(t('core.vfo.dualWatch.label'), projection.dualWatch.reading)}
        aria-describedby={dualWatchReasonId}
        title={controlTooltip('dualWatch', projection.dualWatch.availability.reason)}
        disabled={!projection.dualWatch.availability.operational}
        onclick={() => emit({ kind: 'toggle-dual-watch' })}
      >DW</button>
      {#if dualWatchReasonId}<span id={dualWatchReasonId} class="sr-only">{projection.dualWatch.availability.reason}</span>{/if}
    {/if}
  </div>
  {/if}

  {#if hasActions}
    <div
      class="vfo-ops"
      class:dual={hasReceiverSelector}
      data-vfo-operation-appearance={appearance}
      data-testid="vfo-ops"
      data-dual-action-block
      data-disabled-reason={projection.groupReason ? 'vfo-identity-unknown' : undefined}
      title={projection.groupReason}
    >
      {#if hasReceiverSelector}
        <ActiveReceiverToggle
          {active}
          availability={receiverAvailability}
          segmentLabels={{ MAIN: 'MAIN', SUB: 'SUB' }}
          allowReselect
          embedded
          onChange={(receiver) => emit({ kind: 'select-receiver', receiver })}
        />
      {/if}

      {#if projection.equalize.availability.structural}
        {@const id = reasonId('equalize', projection.equalize.availability.reason)}
        <button type="button" class="vfo-op" class:v2-control-button={appearance !== 'semantic'}
          data-op="copy" data-color="muted" data-active="false"
          data-vfo-equalize data-dual-action="equalize" aria-label={vfoEqualLabel(scheme)}
          {...{ [CAPABILITY_ATTRIBUTE]: TRANSMIT_CAPABILITIES.vfoTransfer.id }}
          aria-describedby={id} title={vfoEqualizeTooltip(equalizeDirection, projection.equalize.availability.reason)} disabled={!projection.equalize.availability.operational}
          onclick={() => emit({ kind: 'equalize' })}>{vfoEqualLabel(scheme)}</button>
        {#if id}<span {id} class="sr-only">{projection.equalize.availability.reason}</span>{/if}
      {/if}

      {#if projection.swap.availability.structural}
        {@const id = reasonId('swap', projection.swap.availability.reason)}
        <button type="button" class="vfo-op" class:v2-control-button={appearance !== 'semantic'}
          data-op="swap" data-color="muted" data-active="false"
          data-vfo-swap data-dual-action="swap" aria-label={vfoSwapLabel(scheme)}
          {...{ [CAPABILITY_ATTRIBUTE]: TRANSMIT_CAPABILITIES.vfoTransfer.id }}
          aria-describedby={id} title={controlTooltip('vfoSwap', projection.swap.availability.reason)} disabled={!projection.swap.availability.operational}
          onclick={() => emit({ kind: 'swap' })}>{vfoSwapLabel(scheme)}</button>
        {#if id}<span {id} class="sr-only">{projection.swap.availability.reason}</span>{/if}
      {/if}

    </div>
  {/if}
  {/if}

  {#if digest}
    <p
      class="split-digest"
      data-vfo-operation-appearance={appearance}
      data-testid="vfo-split-digest"
      data-split-active={digest.splitState}
    >
      <span data-split-rx>{t('core.vfo.splitDigest.rx', { frequency: digest.rx })}</span>
      <span data-split-tx>{t('core.vfo.splitDigest.tx', { frequency: digest.tx })}</span>
    </p>
  {/if}

<style>
  .fact-toggles, .vfo-ops { display: flex; gap: 6px; flex-wrap: wrap; }
  .fact-toggle, .vfo-op {
    border: 1px solid var(--v2-border-panel, rgba(255, 255, 255, 0.12));
    border-radius: 4px; background: transparent; color: inherit; cursor: pointer; padding: 3px 6px;
  }
  .fact-toggle:disabled, .vfo-op:disabled {
    color: var(--v2-text-disabled, rgba(255, 255, 255, 0.3)); cursor: not-allowed;
  }
  .split-digest {
    display: flex; gap: 8px; margin: 0; font-size: 11px;
    color: var(--v2-text-subdued, rgba(255, 255, 255, 0.55));
  }
  .split-digest[data-split-active='false'] { opacity: 0.64; }
  .sr-only {
    position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
    overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0;
  }
  .fact-toggles[data-vfo-operation-appearance='sdr'],
  .vfo-ops[data-vfo-operation-appearance='sdr'] {
    display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--vfo-ops-gap, 4px);
  }
  .fact-toggles[data-vfo-operation-appearance='sdr'] .fact-toggle,
  .vfo-ops[data-vfo-operation-appearance='sdr'] .vfo-op {
    width: 100%; min-width: 0; min-height: max(24px, var(--vfo-ops-badge-height, 18px));
    padding: 4px var(--vfo-ops-badge-padding-x, 6px);
    border-radius: var(--vfo-ops-badge-radius, 4px);
    font-size: var(--vfo-ops-badge-font-size, 10px); box-sizing: border-box;
  }
  .split-digest[data-vfo-operation-appearance='sdr'] {
    flex-wrap: wrap; justify-content: center; font-size: 9px;
  }
  /* MOR-2509 bridge: one fixed column of mock-up v8 group rows. */
  .vfo-ops[data-vfo-operation-appearance='standard'] {
    display: flex; flex-direction: column; flex-wrap: nowrap;
    flex: 1 1 auto; min-height: 0; gap: 0;
  }
  .ops-row {
    display: grid; grid-template-columns: repeat(6, minmax(0, 1fr));
    flex: 1 1 0; min-height: 28px; gap: 6px;
  }
  :global(.active-receiver-toggle + .ops-row),
  .ops-row + .ops-row {
    margin-block-start: 6px;
  }
  .ops-row > :global(.v2-control-button) {
    grid-column: span 3; min-width: 0; width: 100%;
  }
  .vfo-ops[data-vfo-operation-appearance='standard'] .ops-row > :global(.v2-control-button) {
    height: 100%;
  }
  .vfo-ops[data-vfo-operation-appearance='standard'] > :global(.active-receiver-toggle) {
    flex: 1 1 0; min-height: 28px;
  }
  .functions-row > :global(.v2-control-button) { grid-column: span 2; }
  .bridge-divider {
    height: 1px; margin: 8px 0;
    background: var(--dl-vfo-key-separator, #242d38);
  }
</style>
