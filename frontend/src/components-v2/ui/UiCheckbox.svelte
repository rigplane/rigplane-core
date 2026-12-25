<script lang="ts">
  interface Props {
    checked?: boolean;
    /** Visible label; also the accessible name. */
    label: string;
    /** Guarded (aria-disabled), never native disabled: stays under the pointer so its title shows. */
    disabled?: boolean;
    title?: string;
    id?: string;
    onchange?: (checked: boolean) => void;
  }

  const autoId = $props.id();
  let {
    checked = $bindable(false),
    label,
    disabled = false,
    title,
    id = autoId,
    onchange,
  }: Props = $props();

  function handleClick(event: MouseEvent): void {
    if (disabled) event.preventDefault();
  }

  function handleChange(event: Event): void {
    checked = (event.target as HTMLInputElement).checked;
    onchange?.(checked);
  }
</script>

<div class="ui-checkbox" class:is-disabled={disabled}>
  <label for={id} {title}>
    <input
      {id}
      type="checkbox"
      bind:checked
      onchange={handleChange}
      onclick={handleClick}
      onkeydown={(event) => {
        if (disabled && (event.key === ' ' || event.key === 'Enter')) event.preventDefault();
      }}
      aria-label={label}
      aria-disabled={disabled ? 'true' : undefined}
    />
    <span class="ui-box" aria-hidden="true">
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 13l5 5L20 7" /></svg>
    </span>
    <span class="ui-caption">{label}</span>
  </label>
</div>

<style>
  .ui-checkbox label {
    display: inline-flex;
    align-items: center;
    gap: var(--ui-gap);
    cursor: pointer;
    color: var(--ui-text);
    font-size: 14px;
    line-height: 1.4;
    overflow-wrap: anywhere;
  }

  .ui-checkbox.is-disabled label {
    opacity: 0.45;
    cursor: default;
  }

  /* The native box carries state and tab order; the drawn box mirrors it. */
  .ui-checkbox input {
    position: absolute;
    width: 1px;
    height: 1px;
    opacity: 0;
  }

  .ui-box {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 20px;
    height: 20px;
    flex: none;
    border: 1px solid var(--ui-edge);
    border-radius: var(--ui-radius);
    background: var(--ui-field);
    color: transparent;
  }

  .ui-box svg {
    width: 13px;
    height: 13px;
    fill: none;
    stroke: currentColor;
    stroke-width: 2.4;
    stroke-linecap: round;
    stroke-linejoin: round;
  }

  .ui-checkbox input:checked + .ui-box {
    background: var(--ui-solid);
    border-color: var(--ui-solid);
    color: var(--ui-on-solid);
  }

  .ui-checkbox input:focus-visible + .ui-box {
    outline: 2px solid var(--ui-accent);
    outline-offset: -2px;
  }

  .ui-caption {
    min-width: 0;
  }

  @media (hover: none), (pointer: coarse) {
    .ui-checkbox label {
      min-height: 44px;
    }
  }
</style>
