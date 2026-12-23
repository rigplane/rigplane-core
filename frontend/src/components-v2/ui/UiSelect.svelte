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
    title,
    id = autoId,
    onchange,
  }: Props = $props();

  const name = $derived(label ?? ariaLabel ?? '');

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
    aria-disabled={disabled ? 'true' : undefined}
    {title}
  >
    {#each options as option (option.value)}
      <option value={option.value}>{option.label}</option>
    {/each}
  </select>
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
    /* The token is the total height (spec: 36px desktop, 44px touch):
       say so explicitly instead of relying on the app-wide reset. The
       native control is styled as a field in every engine (the popup
       and keyboard stay native); the chevron is drawn by the field. */
    box-sizing: border-box;
    height: var(--ui-field-height);
    padding: 6px 28px 6px 10px;
    border: 1px solid var(--ui-edge);
    border-radius: var(--ui-radius);
    background-color: var(--ui-field);
    background-image:
      linear-gradient(45deg, transparent 50%, currentColor 50%),
      linear-gradient(135deg, currentColor 50%, transparent 50%);
    background-position: calc(100% - 17px) 50%, calc(100% - 12px) 50%;
    background-size: 5px 5px;
    background-repeat: no-repeat;
    color: var(--ui-text);
    font: inherit;
    font-size: 14px;
    cursor: pointer;
    appearance: none;
    -webkit-appearance: none;
  }

  .ui-select select[aria-disabled='true'] {
    opacity: 0.45;
    cursor: default;
  }

  .ui-select select:focus-visible {
    outline: 2px solid var(--ui-accent);
    outline-offset: -2px;
  }

  @media (hover: none), (pointer: coarse) {
    .ui-select select {
      padding: 6px 28px 6px 7px;
      font-size: 16px;
    }
  }
</style>
