<script lang="ts">
  import type { Snippet } from 'svelte';
  import {
    fieldClaimsEscape,
    isBackdropClick,
    pushModalDialog,
    queryFocusable,
    queryForceOffControl,
    trapTab,
    type ModalSeat,
  } from '../components-v2/ui/dialog-behaviour';
  import { modalDialogOpened } from '../components-v2/ui/modal-count.svelte';

  interface Props {
    open: boolean;
    targetLabel?: string;
    /** A wide body for the Memory window (MOR-6204): the window's container
     *  queries follow the dialog width, so 480px would pin the phone layout
     *  on every screen. Frequency entry keeps the narrow default. */
    wide?: boolean;
    /** MOR-6204: the Memory window brings its own header (title + close),
     *  so the frame drops its duplicate and is labelled by that title. */
    hideHeader?: boolean;
    /** The heading; defaults to the frequency-entry wording (MOR-4220: Memory reuses the dialog). */
    title?: string;
    closeLabel?: string;
    returnFocus?: HTMLElement | null;
    /** MOR-7237: text the first field starts with when the dialog was opened by
     *  typing; the caret goes after it, so the next key continues the value. */
    initialText?: string;
    status?: string;
    onclose?: () => void;
    children: Snippet;
  }

  let {
    open, targetLabel = '', wide = false, title, closeLabel = 'Close frequency entry', returnFocus = null, status,
    initialText = '', hideHeader = false, onclose, children,
  }: Props = $props();
  const titleId = $props.id();
  let panel: HTMLElement | undefined = $state();
  let wasOpen = false;
  let restoreTarget: HTMLElement | null = null;

  const initialFocus = () => panel?.querySelector<HTMLElement>(
    '.content input:not([disabled]), .content select:not([disabled]), .content textarea:not([disabled]), .content button:not([disabled])',
  ) ?? (panel ? queryFocusable(panel)[0] : undefined) ?? panel;

  // MOR-6382: the field keeps the previous draft, so opening selects
  // its text — the next keystroke replaces it instead of appending
  // (`7.1` after `14.305` gave `14.3057.1` with Set grey and no
  // reason). Focus pull-backs below stay focus-only: selecting there
  // would wipe in-progress typing after MOR-4220's focus loss.
  function selectEntryText(node: HTMLElement): void {
    if (node instanceof HTMLTextAreaElement) { node.select(); return; }
    if (!(node instanceof HTMLInputElement)) return;
    if (!['text', 'search', 'url', 'tel', 'password'].includes(node.type)) return;
    node.select();
  }

  function startWithText(node: HTMLElement, text: string): void {
    if (!(node instanceof HTMLInputElement)) return;
    node.value = text;
    node.dispatchEvent(new Event('input', { bubbles: true }));
    node.setSelectionRange(text.length, text.length);
  }

  $effect(() => {
    if (open && !wasOpen) {
      restoreTarget = returnFocus ?? (document.activeElement instanceof HTMLElement
        ? document.activeElement : null);
      const typed = initialText;
      queueMicrotask(() => {
        const first = initialFocus();
        first?.focus();
        if (first === undefined) return;
        if (typed === '') selectEntryText(first);
        else startWithText(first, typed);
      });
    } else if (!open && wasOpen) {
      const target = restoreTarget;
      queueMicrotask(() => target?.focus());
    }
    wasOpen = open;
  });

  // MOR-6204: while open this dialog covers the layout — register it so the
  // App-global host knows its force-off UNKEY must show on transmit (the
  // desktop UNKEY sits under this backdrop).
  $effect(() => {
    if (!open) return;
    return modalDialogOpened();
  });

  // MOR-6204: the TOPMOST dialog owns Tab and Escape. A second dialog can
  // open on top of this one (the Memory window's name dialog): while it is
  // open, every key handler below leaves the keyboard to it.
  let modalSeat: ModalSeat | null = null;
  $effect(() => {
    if (!open) return;
    modalSeat = pushModalDialog();
    return () => {
      modalSeat?.release();
      modalSeat = null;
    };
  });

  function requestClose(event?: Event): void {
    event?.preventDefault();
    event?.stopPropagation();
    onclose?.();
  }

  const forceOffControl = queryForceOffControl;

  function handleKeydown(event: KeyboardEvent): void {
    // A dialog stacked on top of this one owns the keyboard (MOR-6204).
    if (modalSeat !== null && !modalSeat.isTopmost()) return;
    if (event.key === 'Escape') {
      // A marked field with text claims this keypress and clears itself.
      if (!fieldClaimsEscape(event.target)) requestClose(event);
      return;
    }
    if (!panel || !trapTab(panel, event, undefined, forceOffControl())) return;
  }

  // Focus can leave the dialog without the user moving it: a control that
  // removes itself when pressed (the memory list's Store, MOR-4220) drops
  // focus to <body>. Escape still closes and Tab comes back inside. This
  // runs in the window's capture phase, ahead of the global shortcuts, so
  // the Escape that closes the dialog is not also a shortcut (Escape is
  // bound to "clear RIT/XIT" by default).
  //
  // MOR-6204: any OTHER key that starts outside the panel while the dialog
  // is open is swallowed the same way — the dialog is modal, so a main-screen
  // shortcut (VFO arrows, V, F1/F2…) must never reach the radio behind it.
  function handleWindowKeydown(event: KeyboardEvent): void {
    if (!open || panel?.contains(event.target as Node)) return;
    // A dialog stacked on top of this one owns the keyboard (MOR-6204).
    if (modalSeat !== null && !modalSeat.isTopmost()) return;
    // MOR-6204 SAFETY: a key that started on the global force-off UNKEY is
    // never swallowed INTO the dialog — but with the window open during a
    // latched transmit the UNKEY holds focus, and a key that leaks past it
    // reaches the layout shortcuts (`x` would send a RIT/XIT command). So
    // only Enter/Space (the button's own activation — never cancelled) and
    // Tab (the step back into the dialog's cycle) live; every other key is
    // cancelled right here, before any window-level shortcut listener.
    if (event.target instanceof HTMLElement && event.target.closest('[data-tx-force-off]')) {
      if (event.key === 'Tab') {
        event.preventDefault();
        event.stopPropagation();
        const nodes = panel ? queryFocusable(panel) : [];
        (event.shiftKey ? nodes[nodes.length - 1] : nodes[0])?.focus();
      } else if (event.key === 'Enter' || event.key === ' ') {
        // Stop the leak to the shortcuts only: the default button
        // activation (UNKEY fires) must survive.
        event.stopPropagation();
      } else {
        event.preventDefault();
        event.stopPropagation();
      }
      return;
    }
    if (event.key === 'Escape') {
      if (!fieldClaimsEscape(event.target)) requestClose(event);
    } else if (event.key === 'Tab') {
      event.preventDefault();
      event.stopPropagation();
      initialFocus()?.focus();
    } else {
      event.preventDefault();
      event.stopPropagation();
    }
  }

  // MOR-6204: a key that started anywhere inside the dialog and was not
  // claimed by a control inside it must not bubble on to the window-level
  // shortcut handler — the modal window owns the keyboard while it is open.
  function swallowBubbledKey(event: KeyboardEvent): void {
    event.stopPropagation();
  }

  function handleBackdrop(event: MouseEvent): void {
    if (isBackdropClick(event)) requestClose(event);
  }
</script>

<svelte:window onkeydowncapture={handleWindowKeydown} />

{#if open}
  <!-- svelte-ignore a11y_click_events_have_key_events a11y_no_static_element_interactions -->
  <div class="frequency-entry-backdrop" data-testid="frequency-entry-dialog-backdrop" role="presentation"
    onclick={handleBackdrop} onkeydowncapture={handleKeydown} onkeydown={swallowBubbledKey}>
    <div class="frequency-entry-dialog" class:wide data-testid="frequency-entry-dialog-panel"
      role="dialog" aria-modal="true" aria-labelledby={hideHeader ? undefined : titleId}
      aria-label={hideHeader ? title : undefined} tabindex="-1" bind:this={panel}>
      {#if !hideHeader}
        <header>
          <h2 id={titleId}>{title ?? `Set frequency — ${targetLabel}`}</h2>
          <button type="button" class="close" aria-label={closeLabel}
            onclick={requestClose}>×</button>
        </header>
      {/if}
      <div class="content">{@render children()}</div>
      {#if status}<p class="status" role="status">{status}</p>{/if}
    </div>
  </div>
{/if}

<style>
  .frequency-entry-backdrop {
    position: fixed; inset: 0; z-index: 1200; display: grid; place-items: center;
    top: var(--rp-chrome-top, 0px); /* MOR-3845 */
    padding: 20px; background: rgba(0, 0, 0, 0.62); backdrop-filter: blur(3px);
  }
  .frequency-entry-dialog {
    width: min(480px, 100%); border: 1px solid var(--v2-border-cyan);
    border-radius: 12px; background: var(--v2-bg-card);
    color: var(--v2-text-primary, #f4f6fa); box-shadow: 0 20px 60px rgba(0, 0, 0, 0.5);
    /* A long body (the memory list, MOR-4220) scrolls inside the viewport. */
    max-height: calc(100dvh - var(--rp-chrome-top, 0px) - 40px); overflow: auto;
  }
  header { display: flex; align-items: center; justify-content: space-between; gap: 16px;
    padding: 14px 16px; border-bottom: 1px solid var(--v2-border-panel, #333); }
  h2 { margin: 0; font: 700 15px/1.3 'IBM Plex Sans', sans-serif; }
  .close { border: 0; background: transparent; color: inherit; padding: 4px 8px;
    font-size: 22px; cursor: pointer; }
  .content { padding: 16px; }
  /* MOR-6204: the Memory window body — wide enough for the desktop rail and
     table, tall enough for about 15 full rows at 1200x900 (the approved
     picture), with the channel rows scrolling inside it. */
  .frequency-entry-dialog.wide {
    width: min(1080px, 100%);
  }
  .frequency-entry-dialog.wide .content {
    display: flex;
    flex-direction: column;
    height: min(92dvh, 980px);
    padding: 0;
  }
  /* MOR-6204: on the phone the window fills the screen below the chrome. */
  @media (max-width: 710px) {
    .frequency-entry-backdrop:has(.frequency-entry-dialog.wide) {
      padding: 0;
    }
    .frequency-entry-dialog.wide {
      width: 100%;
      height: 100%;
      max-height: none;
      border: 0;
      border-radius: 0;
    }
    .frequency-entry-dialog.wide .content {
      height: 100%;
    }
  }
  .status { margin: 0; padding: 0 16px 16px; color: var(--v2-text-muted, #aeb5c2); }
</style>
