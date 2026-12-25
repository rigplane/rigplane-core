<script lang="ts">
  import { t } from '$lib/i18n';
  import { controlTooltip } from '$lib/i18n/control-tooltip';
  import {
    isMemoryWindowOpen, openMemoryWindow,
  } from '$lib/runtime/memory-window-state.svelte';
  import UiButton from '../ui/UiButton.svelte';
</script>

<!-- MOR-6204: the ONE Memory-window opener. Both sidebars and the semantic
     memory instrument mount this same control — the shared UiButton look
     (never a bare grey button) inside the inner spacing the MODE and
     RX AUDIO panels give their controls (their `.panel-body`: 7px vertical,
     8px horizontal), so the button is never glued to the panel heading or
     the panel edge. -->
<div class="memory-open-panel">
  <UiButton
    testid="memory-open"
    haspopupDialog
    expanded={isMemoryWindowOpen()}
    title={controlTooltip('memoryOpen')}
    onclick={() => openMemoryWindow()}
  >{#snippet children()}{t('core.memory.open')}{/snippet}</UiButton>
</div>

<style>
  /* The same inner spacing `.panel-body` gives the MODE and RX AUDIO
     controls (7px 8px). */
  .memory-open-panel {
    padding: 7px 8px;
  }
</style>
