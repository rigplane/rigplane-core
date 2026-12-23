<script lang="ts">
  import type { Snippet } from 'svelte';
  import { t } from '$lib/i18n';
  import UiButton from './UiButton.svelte';
  import {
    fieldClaimsEscape,
    isBackdropClick,
    pushModalDialog,
    queryFocusable,
    queryForceOffControl,
    snapshotOpener,
    topOverlayClaimsEscape,
    trapTab,
    type ModalSeat,
  } from './dialog-behaviour';
  import { modalDialogOpened } from './modal-count.svelte';

  interface Props {
    open: boolean;
    /** Window title; also the accessible name. */
    title: string;
    /** Optional content before the title in the heading. */
    mark?: Snippet;
    /** 606px transfer width instead of 556px. */
    wide?: boolean;
    /** 920px settings width instead of 556px (MOR-6325: menu + page). */
    xwide?: boolean;
    closeLabel?: string;
    returnFocus?: HTMLElement | null;
    onClose: () => void;
    children: Snippet;
    footer?: Snippet;
    /** Optional small meta text beside the title (e.g. "444.825 000 FM"). */
    meta?: Snippet;
  }

  let {
    open,
    title,
    mark,
    wide = false,
    xwide = false,
    closeLabel,
    returnFocus = null,
    onClose,
    children,
    footer,
    meta,
  }: Props = $props();

  const titleId = $props.id();
  const closeText = $derived(closeLabel ?? t('common.action.close'));
  let panel: HTMLElement | undefined = $state();

  // MOR-6204: the TOPMOST dialog owns Tab and Escape — this dialog can sit
  // on top of another one (the Memory window's name dialog over the
  // window's frame), and a covered dialog's handlers must stand down.
  let modalSeat: ModalSeat | null = null;
  $effect(() => {
    if (!open) return;
    modalSeat = pushModalDialog();
    return () => {
      modalSeat?.release();
      modalSeat = null;
    };
  });

  // MOR-6205: while open this dialog covers the layout — register it so the
  // App-global host knows its force-off UNKEY must show on transmit (the
  // desktop UNKEY sits under this backdrop). Same as ConfirmDialog and
  // FrequencyEntryDialog.
  $effect(() => {
    if (!open) return;
    return modalDialogOpened();
  });

  $effect(() => {
    if (!open) return;
    const opener = snapshotOpener(returnFocus);
    queueMicrotask(() => {
      // `a?.focus() ?? b` would still run b (focus() returns undefined), so
      // pick the target first: first body control, else the header Close.
      const target =
        panel?.querySelector<HTMLElement>(
          '.ui-body input:not([disabled]), .ui-body select:not([disabled]), ' +
            '.ui-body textarea:not([disabled]), .ui-body button:not([disabled])',
        ) ?? panel?.querySelector<HTMLElement>('button');
      target?.focus();
    });
    return () => {
      queueMicrotask(() => opener?.focus());
    };
  });

  function handleKeydown(event: KeyboardEvent): void {
    // A dialog stacked on top of this one owns the keyboard (MOR-6204).
    if (modalSeat !== null && !modalSeat.isTopmost()) return;
    if (event.key === 'Escape') {
      // A popup or menu on top owns this keypress — Escape closes only
      // the topmost thing (MOR-6205).
      if (topOverlayClaimsEscape(event.target)) return;
      // A non-empty marked field clears first; the next Esc closes.
      if (fieldClaimsEscape(event.target)) return;
      event.preventDefault();
      event.stopPropagation();
      onClose();
      return;
    }
    // MOR-6204 SAFETY: the Tab cycle includes the global force-off UNKEY
    // when it is shown — the one allowed step outside the panel.
    if (trapTab(panel!, event, undefined, queryForceOffControl())) {
      event.preventDefault();
      event.stopPropagation();
    }
  }

  // Focus can leave the dialog without the user moving it when a control
  // removes itself while pressed. Escape still closes and Tab comes back
  // inside (same contract as FrequencyEntryDialog).
  function handleWindowKeydown(event: KeyboardEvent): void {
    if (!open || !panel || panel.contains(event.target as Node)) return;
    // A dialog stacked on top of this one owns the keyboard (MOR-6204).
    if (modalSeat !== null && !modalSeat.isTopmost()) return;
    // MOR-6204 SAFETY: a key that started on the global force-off UNKEY is
    // never swallowed INTO the dialog — but it must not leak past it to the
    // layout shortcuts either. Only Enter/Space (the button's own
    // activation — never cancelled) and Tab (the step back into the cycle)
    // live; every other key is cancelled right here.
    if (event.target instanceof HTMLElement && event.target.closest('[data-tx-force-off]')) {
      if (event.key === 'Tab') {
        event.preventDefault();
        event.stopPropagation();
        const nodes = queryFocusable(panel);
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
      // A popup or menu on top owns this keypress — Escape closes only
      // the topmost thing (MOR-6205).
      if (topOverlayClaimsEscape(event.target)) return;
      if (fieldClaimsEscape(event.target)) return;
      event.preventDefault();
      event.stopPropagation();
      onClose();
    } else if (event.key === 'Tab') {
      event.preventDefault();
      event.stopPropagation();
      queryFocusable(panel)[0]?.focus();
    } else {
      // MOR-6204: the dialog is modal — any other key starting outside the
      // panel is swallowed before the window-level radio shortcuts see it.
      event.preventDefault();
      event.stopPropagation();
    }
  }

  // MOR-6204: a key that started anywhere inside the dialog and was not
  // claimed by a control inside it must not bubble on to the window-level
  // shortcut handler — the modal dialog owns the keyboard while it is open.
  function swallowBubbledKey(event: KeyboardEvent): void {
    event.stopPropagation();
  }

  function handleBackdrop(event: MouseEvent): void {
    if (isBackdropClick(event)) onClose();
  }
</script>

<svelte:window onkeydowncapture={handleWindowKeydown} />

{#if open}
  <!-- svelte-ignore a11y_click_events_have_key_events a11y_no_static_element_interactions -->
  <div
    class="ui-backdrop"
    data-testid="ui-dialog-backdrop"
    role="presentation"
    onclick={handleBackdrop}
    onkeydowncapture={handleKeydown}
    onkeydown={swallowBubbledKey}
  >
    <div
      class="ui-dialog"
      class:is-wide={wide}
      class:is-xwide={xwide}
      data-testid="ui-dialog-panel"
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      tabindex="-1"
      bind:this={panel}
    >
      <header class="ui-header">
        <h1 id={titleId}>{@render mark?.()}{title}</h1>
        {#if meta}<span class="ui-meta">{@render meta()}</span>{/if}
        <UiButton
          icon
          label={closeText}
          title={closeText}
          testid="ui-dialog-close"
          onclick={onClose}
        >
          {#snippet children()}<svg class="ui-cross" viewBox="0 0 14 14" aria-hidden="true"><path d="M2 2l10 10M12 2L2 12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" /></svg>{/snippet}
        </UiButton>
      </header>
      <div class="ui-body">{@render children()}</div>
      {#if footer}<footer class="ui-footer" data-testid="ui-dialog-footer">
        <div class="ui-actions">{@render footer()}</div>
      </footer>{/if}
    </div>
  </div>
{/if}

<style>
  .ui-backdrop {
    position: fixed;
    inset: 0;
    top: var(--rp-chrome-top, 0px);
    z-index: 1200;
    display: grid;
    place-items: center;
    padding: var(--ui-pad);
    background: var(--ui-backdrop);
  }

  .ui-dialog {
    width: min(556px, 100%);
    max-height: calc(100dvh - var(--rp-chrome-top, 0px) - 40px);
    overflow: auto;
    border: 1px solid var(--ui-line);
    border-radius: var(--ui-radius-window);
    background: var(--ui-surface);
    color: var(--ui-text);
    box-shadow: var(--ui-shadow);
    font-size: 14px;
    line-height: 1.4;
  }

  .ui-dialog.is-wide {
    width: min(606px, 100%);
  }

  .ui-dialog.is-xwide {
    width: min(920px, 100%);
  }

  .ui-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    padding: 12px var(--ui-pad);
    background: var(--ui-surface-soft);
    border-bottom: 1px solid var(--ui-line);
  }

  .ui-header h1 {
    margin: 0;
    font-size: 19px;
    font-weight: 650;
    overflow-wrap: anywhere;
  }

  .ui-meta {
    margin-right: auto;
    color: var(--ui-text-soft);
    font-size: 13px;
  }

  .ui-cross {
    width: 14px;
    height: 14px;
    flex: none;
  }

  .ui-body {
    display: grid;
    gap: var(--ui-gap-section);
    padding: var(--ui-pad);
    overflow-wrap: anywhere;
  }

  .ui-footer {
    display: flex;
    padding: 10px var(--ui-pad);
    background: var(--ui-surface-soft);
    border-top: 1px solid var(--ui-line);
  }

  .ui-actions {
    display: flex;
    gap: var(--ui-gap);
    margin-left: auto;
  }

  @media (hover: none), (pointer: coarse) {
    .ui-backdrop {
      padding: 0;
    }

    .ui-dialog {
      width: 100%;
      height: 100%;
      max-height: none;
      border: 0;
      border-radius: 0;
      display: flex;
      flex-direction: column;
    }

    .ui-header h1 {
      font-size: 17px;
    }

    .ui-body {
      flex: 1;
      align-content: start;
    }

    .ui-footer {
      margin-top: auto;
    }
  }
</style>
