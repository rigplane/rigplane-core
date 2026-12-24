<!--
  The radio place of a radio whose channels cannot be read (no `memory_read`)
  but which selects by number (MOR-6203, flow 1): a plain number grid. The
  one-sentence explanation lives in a floating tooltip behind "?", never on
  the grid itself. A click requests the tune by number; the radio's observed
  state alone decides what the tuning strip reports afterwards.
-->
<script module lang="ts">
  export interface MemoryNumberGridProps {
    /** Inclusive channel bounds from the profile's memory capability. */
    first: number;
    last: number;
    /** MOR-6204: true while the connection is lost — slots are visibly off. */
    disabled?: boolean;
    disabledReason?: string;
    onTune: (channel: number) => boolean;
  }
</script>

<script lang="ts">
  import { t } from '$lib/i18n';
  import UiButton from '../components-v2/ui/UiButton.svelte';

  let { first, last, disabled = false, disabledReason, onTune }: MemoryNumberGridProps = $props();

  let whyOpen = $state(false);

  let channels = $derived(
    Array.from({ length: Math.max(0, last - first + 1) }, (_, i) => first + i),
  );

  function handleKeydown(event: KeyboardEvent): void {
    if (event.key === 'Escape' && whyOpen) {
      whyOpen = false;
      event.stopPropagation();
    }
  }
</script>

<svelte:window onkeydown={handleKeydown} />

<section class="mw-numbers" aria-label={t('core.memory.window.tuneByNumber')}>
  <div class="mw-inline">
    <h3>{t('core.memory.window.tuneByNumber')}</h3>
    <UiButton
      icon
      label={t('core.memory.window.numberGridWhy')}
      testid="mw-why"
      onclick={() => (whyOpen = !whyOpen)}
    >
      {#snippet children()}<span aria-hidden="true">?</span>{/snippet}
    </UiButton>
    <span
      role="tooltip"
      class="mw-why"
      class:is-open={whyOpen}
      data-testid="mw-why-tooltip"
    >{t('core.memory.window.numberGridWhy')}</span>
  </div>
  <div class="mw-grid">
    {#each channels as channel (channel)}
      {@const label = `${t('core.memory.window.tune')} · ${String(channel).padStart(2, '0')}`}
      <button
        type="button"
        class="mw-slot ui-focus-ring"
        aria-label={label}
        title={disabledReason ?? label}
        data-testid="mw-slot-{channel}"
        {disabled}
        aria-disabled={disabledReason !== undefined ? 'true' : undefined}
        onclick={() => { if (!disabled && disabledReason === undefined) onTune(channel); }}
      >{String(channel).padStart(2, '0')}</button>
    {/each}
  </div>
</section>

<style>
  .mw-numbers {
    /* Fills the window, so the footer stays at the bottom (MOR-6204). */
    flex: 1;
    overflow: auto;
    min-height: 0;
    padding: 14px var(--ui-pad) 24px;
  }

  .mw-inline {
    position: relative;
    display: flex;
    align-items: center;
    gap: var(--ui-gap);
    max-width: 720px;
    margin: auto;
  }

  .mw-inline h3 {
    margin: 0;
    font-size: 16px;
  }

  .mw-why {
    position: absolute;
    top: 100%;
    left: 0;
    z-index: 2;
    width: min(300px, 100%);
    padding: 10px;
    border: 1px solid var(--ui-edge);
    border-radius: 8px;
    background: var(--ui-surface);
    box-shadow: var(--ui-shadow);
    font-size: 13px;
    visibility: hidden;
  }

  .mw-why.is-open,
  .mw-why:hover,
  .mw-inline:focus-within .mw-why {
    visibility: visible;
  }

  .mw-grid {
    display: grid;
    grid-template-columns: repeat(11, minmax(0, 1fr));
    gap: 8px;
    max-width: 720px;
    margin: 14px auto;
  }

  .mw-slot {
    height: 42px;
    padding: 6px 10px;
    border: 1px solid var(--ui-edge);
    border-radius: var(--ui-radius);
    background: var(--ui-button);
    color: var(--ui-text);
    font: inherit;
    font-size: 13px;
    font-weight: 550;
    font-variant-numeric: tabular-nums;
    cursor: pointer;
  }

  .mw-slot:hover {
    background: var(--ui-hover);
    border-color: var(--ui-text-soft);
  }

  /* MOR-6204: a lost connection leaves the slots visibly off, not dead. */
  .mw-slot:is(:disabled, [aria-disabled='true']) {
    opacity: 0.45;
    cursor: not-allowed;
  }

  .mw-slot:is(:disabled, [aria-disabled='true']):hover {
    background: var(--ui-button);
    border-color: var(--ui-edge);
  }

  @container (max-width: 710px) {
    .mw-grid {
      grid-template-columns: repeat(7, minmax(0, 1fr));
      gap: 6px;
    }

    .mw-slot {
      padding-inline: 0;
    }
  }
</style>
