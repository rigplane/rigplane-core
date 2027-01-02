<!--
  VfoSelectKeys — the A and B keys of one receiver (MOR-7263). The Standard
  bridge draws them and a layout can place them. The letter in use is lit only
  when the radio has named it.
-->
<script lang="ts">
  import { HardwareButton } from '$lib/Button';
  import { t } from '$lib/i18n';
  import { controlTooltip } from '$lib/i18n/control-tooltip';
  import { VFO_LETTERS, type VfoLetter } from './vfo-selection.svelte';

  interface Props {
    /** The VFO in use, or null while the radio has not named it. */
    selected: VfoLetter | null;
    /** Keeps the key of the VFO in use off, as the Standard bridge always has.
     *  Elsewhere it can be pressed: no published fact says that a letter comes
     *  from the radio itself, and an outdated one must stay correctable. */
    lockSelected?: boolean;
    disabled?: boolean;
    /** A selection was sent and the radio has not confirmed it yet. */
    waiting?: boolean;
    /** Why this link may show an outdated selection, if it can. */
    linkReason?: string;
    onSelect: (letter: VfoLetter) => void;
  }

  let {
    selected, lockSelected = false, disabled = false, waiting = false, linkReason, onSelect,
  }: Props = $props();

  const reasonId = $props.id();
  let reason = $derived(disabled ? t('core.vfo.select.receiverUnavailableReason')
    : waiting ? t('core.vfo.select.pendingReason') : undefined);
  let help = $derived(selected === null ? linkReason ?? t('core.vfo.ops.identityUnknownReason')
    : lockSelected ? controlTooltip('vfoSelect') : linkReason ?? controlTooltip('vfoSelect'));
</script>

<div class="standard-vfo-selectors" aria-label="Select VFO">
  {#each VFO_LETTERS as id (id)}
    <HardwareButton
      indicator="edge-left"
      color="cyan"
      active={selected === id}
      ariaLabel={`SELECT ${id}`}
      disabled={reason !== undefined || (lockSelected && selected === id)}
      title={reason ?? help}
      describedBy={reason === undefined ? undefined : reasonId}
      data={{ 'standard-select-vfo': id, ...(selected === null ? { 'vfo-select-absolute': id } : {}) }}
      onclick={() => onSelect(id)}
    >{id}</HardwareButton>
  {/each}
</div>
{#if reason !== undefined}<span id={reasonId} class="sr-only">{reason}</span>{/if}

<style>
  .standard-vfo-selectors {
    display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 4px;
    flex: 1 1 0; min-height: 28px; margin-block-end: 6px;
  }
  .standard-vfo-selectors > :global(button) { min-width: 0; width: 100%; height: 100%; }
  .sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }
</style>
