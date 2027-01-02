<script lang="ts">
  import type { Snippet } from 'svelte';

  interface Props {
    children: Snippet<[placementId: string]>;
  }

  let { children }: Props = $props();
  // One id per rendered placement: a layout may render the same handle
  // snippet more than once, and ids derived from the host's own
  // `$props.id()` would repeat. This wrapper adds no DOM element, so the
  // handle body keeps its exact layout and focus behavior.
  const placementId = $props.id();
</script>

{@render children(placementId)}
