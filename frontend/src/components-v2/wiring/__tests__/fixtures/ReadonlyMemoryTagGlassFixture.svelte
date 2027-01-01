<!--
  MOR-6666 P1-3 — a read-only glass that draws the memory tag, for the
  memory-names session-binding suite. The real Peer Split / Panadapter glass
  reaches the tag through its display projection; this fixture reaches it
  directly so the test names exactly what it pins: a name published after
  the glass opened must update the already mounted display, with no remount
  and no new radio snapshot.
-->
<script lang="ts">
  import SemanticRadioSurfaces from '../../SemanticRadioSurfaces.svelte';
  import MemoryTag from '../../../../primitives/memory-tag/MemoryTag.svelte';
  import type { RadioViewModel } from '../../../../semantic/radio-view-model';

</script>

{#snippet readonlyDisplay(view: RadioViewModel)}
  {#if view.memoryTag}
    <span data-testid="readonly-memory-tag"><MemoryTag tag={view.memoryTag} /></span>
  {/if}
{/snippet}

<SemanticRadioSurfaces {readonlyDisplay} />
