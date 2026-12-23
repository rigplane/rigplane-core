<script lang="ts">
  import type { Snippet } from 'svelte';
  import { snapshotOpener } from './dialog-behaviour';
  import './ui-menu.css';

  export interface UiMenuItem {
    id: string;
    label: string;
    icon?: Snippet;
    disabled?: boolean;
    danger?: boolean;
  }

  interface Props {
    open: boolean;
    /** Accessible name of the menu. */
    label: string;
    items: UiMenuItem[];
    /** Positioning passthrough (e.g. fixed anchoring near the opener). */
    style?: string;
    returnFocus?: HTMLElement | null;
    onAction: (id: string) => void;
    onClose: () => void;
  }

  let {
    open,
    label,
    items,
    style,
    returnFocus = null,
    onAction,
    onClose,
  }: Props = $props();

  let menu: HTMLElement | undefined = $state();

  const rowList = (): HTMLButtonElement[] =>
    [...(menu?.querySelectorAll<HTMLButtonElement>('[role="menuitem"]') ?? [])].filter(
      (row) => !row.hasAttribute('aria-disabled'),
    );

  $effect(() => {
    if (!open) return;
    const opener = snapshotOpener(returnFocus);
    queueMicrotask(() => rowList()[0]?.focus());
    return () => {
      queueMicrotask(() => opener?.focus());
    };
  });

  function move(current: HTMLElement, direction: 1 | -1): void {
    const order = rowList();
    if (order.length === 0) return;
    const at = order.indexOf(current as HTMLButtonElement);
    const next = order[(at + direction + order.length) % order.length] ?? order[0];
    next.focus();
  }

  function handleKeydown(event: KeyboardEvent): void {
    const target = event.target as HTMLElement;
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      onClose();
    } else if (event.key === 'ArrowDown') {
      event.preventDefault();
      event.stopPropagation();
      move(target, 1);
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      event.stopPropagation();
      move(target, -1);
    }
  }

  function choose(item: UiMenuItem): void {
    if (item.disabled) return;
    onAction(item.id);
  }

  function handleLayerClick(event: MouseEvent): void {
    if (event.target === event.currentTarget) onClose();
  }
</script>

{#if open}
  <!-- svelte-ignore a11y_click_events_have_key_events a11y_no_static_element_interactions -->
  <div
    class="ui-menu-layer"
    data-testid="ui-menu-layer"
    role="presentation"
    onclick={handleLayerClick}
  >
    <div
      class="ui-menu"
      role="menu"
      aria-label={label}
      {style}
      bind:this={menu}
      onkeydowncapture={handleKeydown}
    >
      {#each items as item (item.id)}
        <button
          type="button"
          role="menuitem"
          class="ui-row"
          class:is-danger={item.danger}
          aria-disabled={item.disabled ? 'true' : undefined}
          onclick={() => choose(item)}
        >
          {#if item.icon}<span class="ui-icon" aria-hidden="true">{@render item.icon()}</span
          >{/if}
          <span class="ui-caption">{item.label}</span>
        </button>
      {/each}
    </div>
  </div>
{/if}

<style>
  .ui-menu-layer {
    position: fixed;
    inset: 0;
    z-index: 1300;
    display: grid;
    place-items: center;
    padding: var(--ui-pad);
  }

  .ui-menu {
    width: min(310px, 100vw - 24px);
    padding: 8px;
    border: 1px solid var(--ui-line);
    border-radius: var(--ui-radius-window);
    background: var(--ui-surface);
    color: var(--ui-text);
    box-shadow: var(--ui-shadow);
  }

  .ui-row {
    display: flex;
    align-items: center;
    gap: var(--ui-gap);
    width: 100%;
    min-height: 40px;
    padding: 8px 10px;
    border: 0;
    border-radius: var(--ui-radius);
    background: transparent;
    color: var(--ui-text);
    font-size: 14px;
    font-weight: 500;
    line-height: 1.25;
    cursor: pointer;
  }

  .ui-row:hover {
    background: var(--ui-hover);
  }

  .ui-row:focus-visible {
    outline: 2px solid var(--ui-accent);
    outline-offset: -2px;
  }

  .ui-row[aria-disabled='true'] {
    opacity: 0.45;
    cursor: default;
  }

  .ui-row[aria-disabled='true']:hover {
    background: transparent;
  }

  .ui-row.is-danger {
    color: var(--ui-danger);
  }

  .ui-icon {
    display: inline-flex;
    flex: none;
  }

  .ui-icon :global(svg) {
    width: 17px;
    height: 17px;
  }

  .ui-caption {
    min-width: 0;
    overflow-wrap: anywhere;
  }

  @media (hover: none), (pointer: coarse) {
    .ui-row {
      min-height: 44px;
    }
  }
</style>
