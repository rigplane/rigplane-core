<script lang="ts">
  import type { DxSpot } from '../../lib/types/protocol';

  interface Props {
    spots: DxSpot[];
    startFreq: number; // Hz
    endFreq: number;   // Hz
    /** Omitted on a receive-only radio: a spot is then a label, not a button. */
    onTune?: (hz: number) => void;
  }

  let { spots, startFreq, endFreq, onTune }: Props = $props();

  interface PositionedSpot {
    spot: DxSpot;
    pct: number;
  }

  let positioned = $derived(
    endFreq > startFreq && spots.length > 0
      ? spots
          .filter((s) => s.freq >= startFreq && s.freq <= endFreq)
          .map((s) => ({
            spot: s,
            // Clamp to 2–98% to prevent badge overflow at spectrum edges
            pct: Math.max(2, Math.min(98, ((s.freq - startFreq) / (endFreq - startFreq)) * 100)),
          }))
      : ([] as PositionedSpot[]),
  );

  function handleClick(spot: DxSpot, e: MouseEvent): void {
    e.stopPropagation();
    onTune?.(spot.freq);
  }
</script>

<div class="dx-overlay" aria-hidden="true">
  {#each positioned as { spot, pct } (`${spot.call}@${spot.freq}@${spot.spotter}`)}
    {#if onTune}
      <button
        class="dx-badge"
        style="left: {pct}%"
        onclick={(e) => handleClick(spot, e)}
        title="{spot.call} — {spot.spotter}: {spot.comment}"
      >
        {spot.call}
      </button>
    {:else}
      <span
        class="dx-badge dx-badge-label"
        style="left: {pct}%"
        title="{spot.call} — {spot.spotter}: {spot.comment}"
      >
        {spot.call}
      </span>
    {/if}
  {/each}
</div>

<style>
  .dx-overlay {
    position: absolute;
    inset: 0;
    pointer-events: none;
    overflow: hidden;
  }

  .dx-badge {
    position: absolute;
    top: 4px;
    transform: translateX(-50%);
    pointer-events: all;
    background: rgba(0, 0, 0, 0.75);
    border: 1px solid var(--accent);
    border-radius: 3px;
    color: var(--accent);
    font-size: 9px;
    font-family: var(--font-mono);
    padding: 1px 4px;
    cursor: pointer;
    white-space: nowrap;
    line-height: 1.4;
  }

  .dx-badge-label {
    cursor: default;
  }

  button.dx-badge:hover {
    background: var(--accent);
    color: var(--bg);
  }
</style>
