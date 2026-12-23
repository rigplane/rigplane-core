<!-- Test-only harness: a real UiTextField inside a real UiDialog. -->
<script lang="ts">
  import UiDialog from '../UiDialog.svelte';
  import UiTextField from '../UiTextField.svelte';

  interface Props {
    onClose: () => void;
  }

  let { onClose }: Props = $props();
</script>

<UiDialog open title="Edit channel" {onClose}>
  {#snippet children()}
    <UiTextField clearable value="abc" ariaLabel="Name" />
  {/snippet}
  {#snippet footer()}
    <button type="button">OK</button>
  {/snippet}
</UiDialog>
