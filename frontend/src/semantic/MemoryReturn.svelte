<!--
  MemoryReturn — the memory channel the radio is on and the way back to the
  VFO, for a window that covers the VFO display (MOR-5861). Draws nothing
  outside memory mode. The action is the memory tag's own
  (`memory-tag.ts: useMemoryTagLeave`), so there is one way back.
-->
<script lang="ts">
  import type { MemoryChannelTag } from '$lib/types/state';
  import UiButton from '../components-v2/ui/UiButton.svelte';
  import MemoryTag from '../primitives/memory-tag/MemoryTag.svelte';
  import { useMemoryTagLeave } from '../primitives/memory-tag/memory-tag';

  let { tag }: { tag: MemoryChannelTag | null | undefined } = $props();
  const leaveSource = useMemoryTagLeave();
  const leave = $derived(leaveSource());
</script>

{#if tag}
  <div class="memory-return" data-testid="memory-return">
    <span class="memory-return-tag"><MemoryTag {tag} plain /></span>
    {#if leave}
      <UiButton testid="memory-return-vfo" onclick={leave.run}>
        {#snippet children()}{leave.label}{/snippet}
      </UiButton>
    {/if}
  </div>
{/if}

<style>
  .memory-return {
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 10px;
    flex: 1 1 0;
    min-width: 0;
  }
  .memory-return-tag {
    display: flex;
    min-width: 0;
    color: var(--ui-text-soft);
  }
</style>
