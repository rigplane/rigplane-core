<script lang="ts">
  import { t } from '$lib/i18n';
  import './ui-text-field.css';

  interface Props {
    value?: string;
    label?: string;
    /** Accessible name when no visible `label` is shown. */
    ariaLabel?: string;
    placeholder?: string;
    /** Magnifier on the left. */
    search?: boolean;
    /** Cross on the right; space is always reserved so the width never changes. */
    clearable?: boolean;
    invalid?: boolean;
    error?: string;
    inputmode?: 'text' | 'none' | 'search' | 'email' | 'tel' | 'url' | 'decimal' | 'numeric';
    /** Read-only + aria-disabled: stays under the pointer so its title shows. */
    disabled?: boolean;
    title?: string;
    id?: string;
    /** Test hook (`data-testid`), the repo convention for component tests. */
    testid?: string;
    onchange?: (value: string) => void;
  }

  const autoId = $props.id();
  let {
    value = $bindable(''),
    label,
    ariaLabel,
    placeholder,
    search = false,
    clearable = false,
    invalid = false,
    error = '',
    inputmode,
    disabled = false,
    title,
    id = autoId,
    testid,
    onchange,
  }: Props = $props();

  const name = $derived(label ?? ariaLabel ?? '');
  const errorId = $derived(`${id}-error`);
  let field: HTMLInputElement | undefined = $state();

  function clear(): void {
    value = '';
    onchange?.(value);
    field?.focus();
  }

  function handleKeydown(event: KeyboardEvent): void {
    if (event.key === 'Escape') {
      if (value && !disabled) {
        // Esc clears first; the dialog sees only the next Esc.
        event.preventDefault();
        event.stopPropagation();
        clear();
      }
      return;
    }
  }

  function handleInput(event: Event): void {
    value = (event.target as HTMLInputElement).value;
    onchange?.(value);
  }
</script>

<div class="ui-text-field">
  {#if label}<label for={id}>{label}</label>{/if}
  <div
    class="ui-control"
    class:has-search={search}
    class:has-clear-space={clearable}
  >
    {#if search}<svg
      class="ui-leading"
      data-testid="ui-field-search"
      viewBox="0 0 24 24"
      aria-hidden="true"
      ><path d="M18 10a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0M15.5 15.5 21 21" /></svg
    >{/if}
    <input
      {id}
      type="text"
      data-testid={testid}
      data-ui-clear-first={clearable && !disabled ? true : undefined}
      bind:this={field}
      value={value}
      oninput={handleInput}
      onkeydown={handleKeydown}
      placeholder={placeholder}
      inputmode={inputmode}
      aria-label={name}
      aria-invalid={invalid ? 'true' : undefined}
      aria-describedby={invalid && error ? errorId : undefined}
      aria-disabled={disabled ? 'true' : undefined}
      readonly={disabled ? true : undefined}
      {title}
    />
    {#if clearable && value && !disabled}<button
      type="button"
      class="ui-clear"
      data-testid="ui-field-clear"
      aria-label={t('common.action.clear')}
      title={t('common.action.clear')}
      onclick={clear}
    >
      <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8.5" class="ui-clear-disc" /><path d="M9.3 9.3l5.4 5.4M9.3 14.7l5.4-5.4" class="ui-clear-cross" /></svg>
    </button>{/if}
  </div>
  {#if invalid && error}<p
    class="ui-error"
    id={errorId}
    data-testid="ui-field-error"
    role="alert"
  >
    {error}
  </p>{/if}
</div>

<style>
  .ui-text-field {
    display: flex;
    flex-direction: column;
    gap: 6px;
    min-width: 0;
    flex: 1;
  }

  .ui-text-field label {
    font-size: 13px;
    font-weight: 550;
    color: var(--ui-text);
  }

  .ui-control {
    position: relative;
    display: flex;
    align-items: center;
  }

  .ui-control input {
    width: 100%;
    min-width: 0;
    /* The token is the total height (spec: 36px desktop, 44px touch):
       say so explicitly instead of relying on the app-wide reset. */
    box-sizing: border-box;
    height: var(--ui-field-height);
    padding-block: 6px;
    padding-inline: 10px;
    border: 1px solid var(--ui-edge);
    border-radius: var(--ui-radius);
    background: var(--ui-field);
    color: var(--ui-text);
    font: inherit;
    font-size: 14px;
  }

  .ui-control input::placeholder {
    color: var(--ui-text-soft);
    opacity: 1;
  }

  .ui-control.has-search input {
    padding-inline-start: 34px;
  }

  /* Reserved whether or not the cross is shown: the width never changes. */
  .ui-control.has-clear-space input {
    padding-inline-end: 34px;
  }

  .ui-control input[aria-invalid='true'] {
    border-color: var(--ui-danger);
  }

  .ui-control input[aria-disabled='true'] {
    opacity: 0.45;
    cursor: default;
  }

  .ui-control input:focus-visible {
    outline: 2px solid var(--ui-accent);
    outline-offset: -2px;
  }

  .ui-control input::-webkit-search-cancel-button {
    display: none;
  }

  .ui-leading {
    position: absolute;
    left: 10px;
    color: var(--ui-text-soft);
    pointer-events: none;
  }

  .ui-clear {
    position: absolute;
    right: 2px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 0;
    color: var(--ui-text-soft);
    cursor: pointer;
  }

  .ui-clear:hover {
    color: var(--ui-text);
  }

  .ui-clear:focus-visible {
    outline: 2px solid var(--ui-accent);
    outline-offset: -2px;
  }

  .ui-leading {
    width: 17px;
    height: 17px;
    fill: none;
    stroke: currentColor;
    stroke-width: 1.7;
    stroke-linecap: round;
    stroke-linejoin: round;
  }

  .ui-error {
    margin: 0;
    color: var(--ui-danger);
    font-size: 13px;
    line-height: 1.4;
    overflow-wrap: anywhere;
  }

  @media (hover: none), (pointer: coarse) {
    .ui-control input {
      padding-inline: 7px;
      font-size: 16px;
    }
  }
</style>
