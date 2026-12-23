<script lang="ts">
  export interface UiSelectOption {
    value: string;
    label: string;
  }

  interface Props {
    value?: string;
    label?: string;
    /** Accessible name when no visible `label` is shown. */
    ariaLabel?: string;
    options: UiSelectOption[];
    /** Guarded (aria-disabled), never native disabled: stays under the pointer so its title shows. */
    disabled?: boolean;
    invalid?: boolean;
    error?: string;
    title?: string;
    id?: string;
    onchange?: (value: string) => void;
  }

  const autoId = $props.id();
  let {
    value = $bindable(''),
    label,
    ariaLabel,
    options,
    disabled = false,
    invalid = false,
    error = '',
    title,
    id = autoId,
    onchange,
  }: Props = $props();

  const name = $derived(label ?? ariaLabel ?? '');
  const errorId = $derived(`${id}-error`);

  function handleChange(event: Event): void {
    value = (event.target as HTMLSelectElement).value;
    onchange?.(value);
  }

  // A guarded select must not open and must not change: swallow the
  // gestures that would. Tab and Escape still work, so keyboard users are
  // never trapped; the control keeps focus and its tooltip.
  function guard(event: Event): void {
    if (!disabled) return;
    if (event instanceof KeyboardEvent && (event.key === 'Tab' || event.key === 'Escape')) return;
    event.preventDefault();
  }
</script>

<div class="ui-select">
  {#if label}<label for={id}>{label}</label>{/if}
  <select
    {id}
    value={value}
    onchange={handleChange}
    onpointerdown={guard}
    onmousedown={guard}
    onkeydown={guard}
    aria-label={name}
    aria-invalid={invalid ? 'true' : undefined}
    aria-describedby={invalid && error ? errorId : undefined}
    aria-disabled={disabled ? 'true' : undefined}
    {title}
  >
    {#each options as option (option.value)}
      <option value={option.value}>{option.label}</option>
    {/each}
  </select>
  {#if invalid && error}<p
    class="ui-error"
    id={errorId}
    data-testid="ui-select-error"
    role="alert"
  >
    {error}
  </p>{/if}
</div>

<style>
  .ui-select {
    display: flex;
    flex-direction: column;
    gap: 6px;
    min-width: 0;
    flex: 1;
  }

  .ui-select label {
    font-size: 13px;
    font-weight: 550;
    color: var(--ui-text);
  }

  .ui-select select {
    width: 100%;
    min-width: 0;
    height: var(--ui-field-height);
    padding: 6px 10px;
    border: 1px solid var(--ui-edge);
    border-radius: var(--ui-radius);
    background: var(--ui-field);
    color: var(--ui-text);
    font: inherit;
    font-size: 13px;
    cursor: pointer;
  }

  .ui-select select[aria-invalid='true'] {
    border-color: var(--ui-danger);
  }

  .ui-select select[aria-disabled='true'] {
    opacity: 0.45;
    cursor: default;
  }

  .ui-select select:focus-visible {
    outline: 2px solid var(--ui-accent);
    outline-offset: -2px;
  }

  .ui-error {
    margin: 0;
    color: var(--ui-danger);
    font-size: 13px;
    line-height: 1.4;
    overflow-wrap: anywhere;
  }

  @media (hover: none), (pointer: coarse) {
    .ui-select select {
      padding: 6px 7px;
      font-size: 16px;
    }
  }
</style>
