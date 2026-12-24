<script lang="ts">
  import type { Snippet } from 'svelte';
  import {
    handleForceOffKey,
    pushModalDialog,
    queryForceOffControl,
    snapshotOpener,
    trapTab,
    type ModalSeat,
  } from './dialog-behaviour';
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

  const ENABLED_ROW = '[role="menuitem"]:not([aria-disabled])';

  const rowList = (): HTMLButtonElement[] =>
    [...(menu?.querySelectorAll<HTMLButtonElement>(ENABLED_ROW) ?? [])];

  // MOR-6318: an open menu is the topmost modal layer. It takes a seat in
  // the dialog stack, so the dialog underneath leaves Tab and Escape to it.
  let seat: ModalSeat | null = null;
  $effect(() => {
    if (!open) return;
    seat = pushModalDialog();
    return () => {
      seat?.release();
      seat = null;
    };
  });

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

  // On the window, in the capture phase: a key pressed after focus was lost
  // (a click on dead space) must still reach the menu. The immediate stop
  // keeps a handled key from the dialog below once the menu has closed.
  function handleKeydown(event: KeyboardEvent): void {
    if (!open || !menu || seat === null || !seat.isTopmost()) return;
    if (handleForceOffKey(event, rowList())) return;
    const target = event.target as HTMLElement;
    const inside = menu.contains(target);
    if (event.key === 'Escape') {
      onClose();
    } else if (event.key === 'ArrowDown') {
      move(target, 1);
    } else if (event.key === 'ArrowUp') {
      move(target, -1);
    } else if (event.key === 'Tab') {
      if (!inside) rowList()[0]?.focus();
      else if (!trapTab(menu, event, ENABLED_ROW, queryForceOffControl())) return;
    } else if (inside) {
      return; // Enter and Space activate the focused row
    }
    event.preventDefault();
    event.stopImmediatePropagation();
  }

  function choose(item: UiMenuItem): void {
    if (item.disabled) return;
    onAction(item.id);
  }

  function handleLayerClick(event: MouseEvent): void {
    if (event.target === event.currentTarget) onClose();
  }
</script>

<svelte:window onkeydowncapture={handleKeydown} />

{#if open}
  <!-- svelte-ignore a11y_click_events_have_key_events a11y_no_static_element_interactions -->
  <div
    class="ui-menu-layer"
    data-testid="ui-menu-layer"
    role="presentation"
    onclick={handleLayerClick}
    onkeydown={(event) => event.stopPropagation()}
  >
    <div
      class="ui-menu"
      role="menu"
      aria-label={label}
      {style}
      bind:this={menu}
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
