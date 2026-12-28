<!-- Test-only stand-in for HardwareButton: carries the key's title,
     pressed and disabled state onto a real button so hint-precedence tests
     can read what the operator would hear. -->
<script lang="ts">
  import type { Snippet } from 'svelte';
  let { title, pressed, disabled, children }: {
    title?: string | null;
    pressed?: boolean | string;
    disabled?: boolean;
    active?: boolean;
    compact?: boolean;
    indicator?: string;
    color?: string;
    ariaLabel?: string;
    ariaExpanded?: boolean | string;
    ariaControls?: string;
    onclick?: (event: MouseEvent) => void;
    children?: Snippet;
  } = $props();
</script>

<button type="button" {title} aria-pressed={String(pressed)} {disabled}>{@render children?.()}</button>
