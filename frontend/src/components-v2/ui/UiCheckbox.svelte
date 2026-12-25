<script lang="ts">
  interface Props {
    checked?: boolean;
    /** Visible label; also the accessible name. */
    label: string;
    /**
     * MOR-6325 — the Settings dialog pictures on/off settings ("Step follows
     * mode", "3D view") as switches. `switch` keeps the same input, the same
     * label (accessible name and tooltip) and the same guarded behaviour; only
     * the drawn box becomes a track with a knob. The default stays the box, so
     * every other caller looks as before.
     */
    appearance?: 'box' | 'switch';
    /** Guarded (aria-disabled), never native disabled: stays under the pointer so its title shows. */
    disabled?: boolean;
    /** Extra description (e.g. the id of a reason paragraph) for the native input. */
    describedby?: string;
    title?: string;
    id?: string;
    /** Test hook (`data-testid`), the repo convention for component tests. */
    testid?: string;
    onchange?: (checked: boolean) => void;
  }

  const autoId = $props.id();
  let {
    checked = $bindable(false),
    label,
    appearance = 'box',
    disabled = false,
    describedby,
    title,
    id = autoId,
    testid,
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

<div class="ui-checkbox" class:is-disabled={disabled} class:is-switch={appearance === 'switch'}>
  <label for={id} {title}>
    <input
      {id}
      type="checkbox"
      {title}
      data-testid={testid}
      aria-describedby={describedby}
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

  /* MOR-6325 switch appearance: the same input, label and guarded behaviour,
     drawn as a track with a knob. The row copy shows the title; the caption
     stays in the tree (screen-reader text, label association) but takes no
     space. Only --ui-* tokens, as the window-tokens test requires. */
  .ui-checkbox.is-switch .ui-caption {
    position: absolute;
    width: 1px;
    height: 1px;
    margin: 0;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }

  .ui-checkbox.is-switch .ui-box {
    width: 44px;
    height: 24px;
    padding: 2px;
    border-color: transparent;
    border-radius: 999px;
    background: var(--ui-edge);
    justify-content: flex-start;
    transition: background-color 120ms ease-in-out;
  }

  .ui-checkbox.is-switch .ui-box svg {
    display: none;
  }

  .ui-checkbox.is-switch .ui-box::after {
    content: '';
    width: 18px;
    height: 18px;
    flex: none;
    border-radius: 50%;
    background: var(--ui-on-solid);
    transform: translateX(0);
    transition: transform 120ms ease-in-out;
  }

  .ui-checkbox.is-switch input:checked + .ui-box {
    background: var(--ui-solid);
    border-color: transparent;
    color: transparent;
  }

  .ui-checkbox.is-switch input:checked + .ui-box::after {
    transform: translateX(20px);
  }

  @media (hover: none), (pointer: coarse) {
    .ui-checkbox label {
      min-height: 44px;
    }
  }
</style>
