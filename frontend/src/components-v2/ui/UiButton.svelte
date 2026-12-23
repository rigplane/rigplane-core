<script lang="ts">
  import type { Snippet } from 'svelte';

  interface Props {
    /** default / primary / quiet / danger (spec §4). */
    variant?: 'default' | 'primary' | 'quiet' | 'danger';
    /** Square icon-only button; needs `label`. */
    icon?: boolean;
    /** Pressed/toggled look. */
    chosen?: boolean;
    /** Dialog opener (a11y): the button opens a dialog (`aria-haspopup`). */
    haspopupDialog?: boolean;
    /** Dialog opener (a11y): whether the dialog is open (`aria-expanded`). */
    expanded?: boolean;
    /** Working: keeps the label and the width, refuses a second press. The
     * common wait indicator (MOR-6140) is placed beside the button by the
     * caller, so the width never changes. */
    busy?: boolean;
    /** Dimmed; stays under the pointer (aria-disabled, never native disabled) so its title shows. */
    disabled?: boolean;
    /** Accessible name; required for icon buttons, doubled as their tooltip. */
    label?: string;
    /** Tooltip; icon buttons fall back to `label`. */
    title?: string;
    type?: 'button' | 'submit' | 'reset';
    /** Test hook (`data-testid`), the repo convention for component tests. */
    testid?: string;
    onclick?: (event: MouseEvent) => void;
    children?: Snippet;
  }

  let {
    variant = 'default',
    icon = false,
    chosen = false,
    haspopupDialog = false,
    expanded,
    busy = false,
    disabled = false,
    label,
    title,
    type = 'button',
    testid,
    onclick,
    children,
  }: Props = $props();

  const inert = $derived(disabled || busy);

  function handleClick(event: MouseEvent): void {
    if (inert) {
      event.preventDefault();
      event.stopPropagation();
      return;
    }
    onclick?.(event);
  }
</script>

<button
  {type}
  data-testid={testid}
  class="ui-button is-{variant}"
  class:is-icon={icon}
  class:is-chosen={chosen}
  class:is-busy={busy}
  class:is-disabled={disabled}
  aria-label={icon ? label : undefined}
  aria-pressed={chosen ? 'true' : undefined}
  aria-haspopup={haspopupDialog ? 'dialog' : undefined}
  aria-expanded={haspopupDialog ? expanded : undefined}
  aria-disabled={inert ? 'true' : undefined}
  aria-busy={busy ? 'true' : undefined}
  title={title ?? (icon ? label : undefined)}
  onclick={handleClick}
>{@render children?.()}</button>

<style>
  .ui-button {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 7px;
    min-width: 0;
    height: var(--ui-control-height);
    padding: 6px 13px;
    border: 1px solid var(--ui-edge);
    border-radius: var(--ui-radius);
    background: var(--ui-button);
    color: var(--ui-text);
    font-size: 13px;
    font-weight: 550;
    line-height: 1.25;
    white-space: nowrap;
    cursor: pointer;
    flex: none;
  }

  .ui-button:hover {
    background: var(--ui-hover);
    border-color: var(--ui-text-soft);
  }

  .ui-button.is-chosen {
    background: var(--ui-selected);
    color: var(--ui-accent);
    border-color: var(--ui-accent);
  }

  .ui-button.is-primary {
    background: var(--ui-solid);
    border-color: transparent;
    color: var(--ui-on-solid);
    font-weight: 650;
  }

  .ui-button.is-primary:hover {
    filter: brightness(1.06);
  }

  .ui-button.is-danger {
    color: var(--ui-danger);
    border-color: var(--ui-danger);
  }

  .ui-button.is-quiet {
    border-color: transparent;
    background: transparent;
    color: var(--ui-text-soft);
  }

  .ui-button.is-quiet:hover {
    color: var(--ui-text);
    background: var(--ui-hover);
    border-color: transparent;
  }

  /* A standalone icon button is framed, never bare (owner window style). */
  .ui-button.is-icon {
    width: var(--ui-icon-button);
    height: var(--ui-icon-button);
    padding: 0;
    font-size: 16px;
    line-height: 1;
    border: 1px solid var(--ui-edge);
    border-radius: var(--ui-radius);
    background: var(--ui-button);
    color: var(--ui-text);
  }

  .ui-button.is-icon:hover {
    background: var(--ui-hover);
    border-color: var(--ui-text-soft);
  }

  .ui-button[aria-disabled='true'] {
    cursor: default;
  }

  .ui-button.is-disabled {
    opacity: 0.45;
  }

  .ui-button[aria-disabled='true']:hover {
    background: var(--ui-button);
    border-color: var(--ui-edge);
    filter: none;
  }

  .ui-button.is-quiet[aria-disabled='true']:hover {
    background: transparent;
    border-color: transparent;
  }

  .ui-button.is-primary[aria-disabled='true']:hover {
    background: var(--ui-solid);
    border-color: transparent;
  }

  .ui-button:focus-visible {
    outline: 2px solid var(--ui-accent);
    outline-offset: -2px;
  }

  .ui-button.is-primary:focus-visible {
    outline: 2px solid var(--ui-accent);
    outline-offset: 2px;
  }

  @media (hover: none), (pointer: coarse) {
    .ui-button {
      padding: 6px 9px;
    }

    .ui-button.is-icon {
      width: 44px;
      height: 44px;
    }
  }
</style>
