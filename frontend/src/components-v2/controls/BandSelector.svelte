<script lang="ts">
  import { controlTooltip } from '$lib/i18n/control-tooltip';
  import type { Snippet } from 'svelte';
  import { HardwareButton } from '$lib/Button';
  import { t } from '$lib/i18n';
  import { getCapabilities } from '$lib/stores/capabilities.svelte';
  import { flattenBands, findActiveBand } from './band-utils';
  import { getShortcutHint } from '../layout/shortcut-hints';
  import {
    BROADCAST_SW_BANDS, BROADCAST_LW_MW_BANDS, findActiveBroadcastBand, offeredPresets, offersBandTabs,
  } from './broadcast-presets';

  import { deriveBandSelectorProps, getBandHandlers, getPresetHandlers } from '$lib/runtime/adapters/panel-adapters';

  /**
   * The Broadcast tab groups curated presets into LW/MW and SW.
   * The optional HAM tab uses radio capability bands or the semantic HAM
   * controls supplied by the host.
   */
  let {
    hamBands = true, semanticHamBands, receiverKnown = true,
  }: {
    hamBands?: boolean;
    semanticHamBands?: Snippet<[compact?: boolean]>;
    /** False while the active receiver is unconfirmed: a preset then has no
     *  receiver to tune, so its key is off and says why. */
    receiverKnown?: boolean;
  } = $props();

  const bandH = getBandHandlers();
  const presetH = getPresetHandlers();
  let bp = $derived(deriveBandSelectorProps());

  let currentFreq = $derived(bp.currentFreq);
  const onBandSelect = bandH.onBandSelect;
  const onPresetSelect = presetH.onPresetSelect;

  let bandMode = $state<'ham' | 'broadcast'>('ham');
  let hasHamBands = $derived(hamBands || semanticHamBands !== undefined);

  let freqRanges = $derived(getCapabilities()?.freqRanges ?? []);
  let broadcastGroups = $derived([
    { heading: 'core.band.broadcast.lwmw' as const, presets: offeredPresets(BROADCAST_LW_MW_BANDS, getCapabilities()) },
    { heading: 'core.band.broadcast.sw' as const, presets: offeredPresets(BROADCAST_SW_BANDS, getCapabilities()) },
  ].filter(({ presets }) => presets.length > 0));
  let hasBroadcast = $derived(broadcastGroups.length > 0);
  let offersAny = $derived(offersBandTabs(getCapabilities(), hasHamBands));

  let shownMode = $derived(
    !hasHamBands || (hasBroadcast && bandMode === 'broadcast') ? 'broadcast' : 'ham',
  );

  let presetDisabledReason = $derived(receiverKnown ? null : t('core.band.entry.reason.receiverUnconfirmed'));

  let bands = $derived(flattenBands(freqRanges));
  let activeBand = $derived(findActiveBand(currentFreq, freqRanges));
  let activeBroadcast = $derived(findActiveBroadcastBand(currentFreq));

  function handleClick(name: string, defaultFreq: number, bsrCode?: number) {
    onBandSelect(name, defaultFreq, bsrCode);
  }

  function bandShortcut(bsrCode?: number): string | null {
    if (bsrCode === undefined) {
      return null;
    }
    return getShortcutHint('band_select', (binding) => Number(binding.params?.index) === bsrCode);
  }

</script>

{#if offersAny}
  <div class="band-tabs">
    {#if hasHamBands}
      <button
        class="band-tab"
        class:active={shownMode === 'ham'}
        title={controlTooltip('bandTabHam')}
        onclick={(e: MouseEvent) => { bandMode = 'ham'; (e.currentTarget as HTMLElement)?.blur(); }}
      >HAM</button>
    {/if}
    {#if hasBroadcast}
      <button
        class="band-tab"
        class:active={shownMode === 'broadcast'}
        title={controlTooltip('bandTabBroadcast')}
        onclick={(e: MouseEvent) => { bandMode = 'broadcast'; (e.currentTarget as HTMLElement)?.blur(); }}
      >{t('core.band.tab.broadcast')}</button>
    {/if}
  </div>
{/if}

{#if offersAny && shownMode === 'ham'}
  <div class="grid">
    {#if semanticHamBands}
      {@render semanticHamBands(true)}
    {:else}
      {#each bands as band (band.name)}
        {@const isActive = activeBand === band.name}
        <HardwareButton
          active={isActive}
          indicator="edge-left"
          color="cyan"
          title={controlTooltip('band', null, bandShortcut(band.bsrCode))}
          shortcutHint={bandShortcut(band.bsrCode)}
          onclick={() => handleClick(band.name, band.defaultFreq, band.bsrCode)}
        >
          {band.name}
        </HardwareButton>
      {/each}
    {/if}
  </div>
{:else}
  {#each broadcastGroups as { heading, presets } (heading)}
    <div class="broadcast-group">
      <h3>{t(heading)}</h3>
      <div class="grid">
        {#each presets as preset (preset.name)}
          <HardwareButton
            active={activeBroadcast === preset.name}
            indicator="edge-left"
            color="amber"
            disabled={!receiverKnown}
            title={presetDisabledReason}
            onclick={() => onPresetSelect?.(preset.freq, preset.mode)}
          >
            {preset.name}
          </HardwareButton>
        {/each}
      </div>
    </div>
  {/each}
{/if}

<style>
  .band-tabs {
    display: flex;
    gap: 2px;
    padding: 6px 7px 0;
  }

  .band-tab {
    flex: 1;
    height: 24px;
    border: 1px solid var(--v2-border-darker);
    border-radius: 3px;
    background: var(--v2-bg-card);
    color: var(--v2-text-muted);
    font-family: 'Roboto Mono', monospace;
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    cursor: pointer;
    transition: color 0.15s, border-color 0.15s;
    -webkit-tap-highlight-color: transparent;
  }


  .band-tab:hover {
    color: var(--v2-text-secondary);
  }

  .band-tab.active {
    color: var(--v2-accent-cyan);
    border-color: var(--v2-accent-cyan);
    background: var(--v2-bg-input);
  }

  .broadcast-group h3 {
    margin: 0;
    padding: 6px 7px 0;
    color: var(--v2-text-secondary);
    font-size: 10px;
    line-height: 1.2;
  }

  .grid {
    padding: 6px 7px 7px;
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 3px;
  }

  .grid > :global(button) {
    min-width: 0;
  }

  .grid > :global([data-testid='band-choices-compact']) {
    display: contents;
  }

  .grid > :global([data-testid='band-choices-compact']) > :global(button) {
    min-width: 0;
  }
</style>
