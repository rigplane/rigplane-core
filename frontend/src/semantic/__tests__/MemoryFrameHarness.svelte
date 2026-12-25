<!-- Test-only harness: the Memory window inside its dialog frame, exactly
     the way `SemanticRadioSurfaces.svelte` mounts it (MOR-6204) — so a test
     sees the name dialog and the window's own dialog stacked, never the
     inner one alone. -->
<script lang="ts">
  import FrequencyEntryDialog from '../FrequencyEntryDialog.svelte';
  import MemoryWindow, { type MemoryWindowProps } from '../MemoryWindow.svelte';

  interface Props extends MemoryWindowProps {
    /** The frame's own close callback (Esc/backdrop on the window dialog). */
    onFrameClose: () => void;
  }

  let { onFrameClose, ...memoryProps }: Props = $props();
</script>

<FrequencyEntryDialog open title="Memory" hideHeader onclose={onFrameClose}>
  {#snippet children()}
    <MemoryWindow {...memoryProps} />
  {/snippet}
</FrequencyEntryDialog>
