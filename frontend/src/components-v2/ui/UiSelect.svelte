<script lang="ts">
  export interface UiSelectOption {
    value: string;
    label: string;
    /** Tooltip of this one option. */
    title?: string;
  }

  interface Props {
    value?: string;
    label?: string;
    /** Accessible name when no visible `label` is shown. */
    ariaLabel?: string;
    options: UiSelectOption[];
    /** Guarded (aria-disabled), never native disabled: stays under the pointer so its title shows. */
    disabled?: boolean;
    /** Extra description (e.g. the id of a reason paragraph) for the native select. */
    describedby?: string;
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
    options,
    disabled = false,
    describedby,
    title,
    id = autoId,
    testid,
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

<div class="ui-select" class:is-disabled={disabled}>
  {#if label}<label for={id}>{label}</label>{/if}
  <div class="ui-control">
    <select
      {id}
      data-testid={testid}
      value={value}
      onchange={handleChange}
      onpointerdown={guard}
      onmousedown={guard}
      onkeydown={guard}
      aria-label={name}
      aria-disabled={disabled ? 'true' : undefined}
      aria-describedby={describedby}
      {title}
    >
      {#each options as option (option.value)}
        <option value={option.value} title={option.title}>{option.label}</option>
      {/each}
    </select>
    <svg
      class="ui-chevron"
      viewBox="0 0 12 7"
      aria-hidden="true"
      ><path
        d="M1 1l5 5 5-5"
        fill="none"
        stroke="currentColor"
        stroke-width="1.5"
        stroke-linecap="round"
        stroke-linejoin="round"
      /></svg
    >
  </div>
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

  .ui-control {
    position: relative;
    display: flex;
    align-items: center;
  }

  .ui-select select {
    width: 100%;
    min-width: 0;
    /* The token is the total height (spec: 36px desktop, 44px touch):
       say so explicitly instead of relying on the app-wide reset. The
       native control is styled as a field in every engine (the popup
       and keyboard stay native); the one chevron is the field's own
       inline SVG below, so the native arrow must stay hidden. */
    box-sizing: border-box;
    height: var(--ui-field-height);
    padding: 6px 28px 6px 10px;
    border: 1px solid var(--ui-edge);
    border-radius: var(--ui-radius);
    background-color: var(--ui-field);
    color: var(--ui-text);
    font: inherit;
    font-size: 14px;
    cursor: pointer;
    appearance: none;
    -webkit-appearance: none;
  }

  .ui-select select::-ms-expand {
    display: none;
  }

  /* The one arrow: the approved thin chevron (~10x5px), soft colour,
     ~14px from the right edge, vertically centred on the field. It is
     decorative (the accessible name lives on the select) and lets
     pointer gestures through to the native popup. */
  .ui-chevron {
    position: absolute;
    right: 14px;
    top: 50%;
    transform: translateY(-50%);
    width: 10px;
    height: auto;
    color: var(--ui-text-soft);
    pointer-events: none;
  }

  .ui-select select[aria-disabled='true'] {
    opacity: 0.45;
    cursor: default;
  }

  .ui-select.is-disabled .ui-chevron {
    opacity: 0.45;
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
