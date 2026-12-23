<script lang="ts">
  import { wheelControl } from './wheel-control';
  import { onDestroy, untrack } from 'svelte';
  import type {
    ContinuousScalarRendererSeat,
    ContinuousScalarRendererLease,
    ContinuousScalarView,
  } from '../../../primitives/scalar/continuous-scalar.svelte';
  import './value-control.css';
  import {
    getFillPercent,
    calculateClickValue,
    snapToStep,
    valueToPosition,
    enumerateDiscreteValues,
  } from '../../../primitives/scalar/value-control-core';
  import {
    projectScalarRenderPresentation,
    type LegacyReadingPresentation,
    type ScalarAccessibilityPresentation,
  } from './scalar-render-presentation';
  import { hasCommandModifier } from '../../layout/keyboard-map';

  interface Props {
    binding: ContinuousScalarRendererSeat;
    label: string;
    displayFn?: (v: number) => string;
    unknownDisplay?: string;
    fillColor?: string;
    fillGradient?: string[];
    trackColor?: string;
    accentColor?: string;
    showValue?: boolean;
    showLabel?: boolean;
    compact?: boolean;
    variant?: 'modern' | 'hardware' | 'hardware-illuminated';
    unit?: string;
    shortcutHint?: string | null;
    title?: string | null;
    tickLabels?: string[];
    /** When false, only render ticks for the first tickLabels.length steps from min. */
    showAllTicks?: boolean;
    /** Visual style for discrete step marks. */
    tickStyle?: 'ruler' | 'led' | 'notch';
    dimmed?: boolean;
    accessibility?: ScalarAccessibilityPresentation;
    legacy?: LegacyReadingPresentation;
  }

  let {
    binding,
    label,
    displayFn,
    unknownDisplay,
    fillColor,
    fillGradient,
    trackColor = 'var(--v2-bg-gradient-start)',
    accentColor = 'var(--v2-accent-cyan)',
    showValue = true,
    showLabel = true,
    compact = false,
    variant = 'modern',
    unit = '',
    shortcutHint = null,
    title = null,
    tickLabels = [],
    showAllTicks = true,
    tickStyle = 'notch',
    dimmed,
    accessibility,
    legacy,
  }: Props = $props();

  const feedbackId = $props.id();
  const feedbackDescriptionId = `${feedbackId}-description`;
  const feedbackCurrentStatusId = `${feedbackId}-current-status`;

  let containerEl: HTMLDivElement | null = $state(null);
  let activePointer: { id: number; token: number; target: HTMLElement } | null = null;
  const initialBinding = untrack(() => binding);
  let attachedBinding = initialBinding;
  let lease: ContinuousScalarRendererLease = $state.raw(initialBinding.attachRenderer());

  $effect(() => {
    if (binding === attachedBinding) return;
    if (activePointer?.target.hasPointerCapture?.(activePointer.id)) {
      activePointer.target.releasePointerCapture(activePointer.id);
    }
    activePointer = null;
    lease.dispose();
    attachedBinding = binding;
    lease = binding.attachRenderer();
  });
  onDestroy(() => {
    if (activePointer?.target.hasPointerCapture?.(activePointer.id)) {
      activePointer.target.releasePointerCapture(activePointer.id);
    }
    activePointer = null;
    lease.dispose();
  });

  let view = $state<ContinuousScalarView>(untrack(() => lease.view));
  let skipViewAssignment = true;
  $effect(() => {
    const next = lease.view;
    if (skipViewAssignment) {
      skipViewAssignment = false;
    } else {
      view = next;
    }
  });
  let renderedValue = $derived(view.displayed);
  let fillPercent = $derived(!view.domainValid || renderedValue === null
    ? 0
    : getFillPercent(renderedValue, view.domain.min, view.domain.max));
  let effectiveFill = $derived(
    fillGradient
      ? `linear-gradient(90deg, ${fillGradient.join(', ')})`
      : (fillColor ?? accentColor),
  );
  let displayValue = $derived(renderedValue === null
    ? unknownDisplay ?? (displayFn ? displayFn(Number.NaN) : '')
    : displayFn ? displayFn(renderedValue)
      : `${renderedValue}${unit ? '\u00a0' + unit : ''}`);
  let renderPresentation = $derived(projectScalarRenderPresentation(view, legacy, accessibility));
  let currentStatusDescription = $derived(
    renderPresentation.currentStatus === null
      ? renderPresentation.error
      : renderPresentation.error === null
        ? renderPresentation.currentStatus
        : `${renderPresentation.currentStatus}: ${renderPresentation.error}`,
  );
  let feedbackDescriptionIds = $derived([
    renderPresentation.description === null ? null : feedbackDescriptionId,
    currentStatusDescription === null ? null : feedbackCurrentStatusId,
  ].filter((id): id is string => id !== null).join(' ') || undefined);
  let effectiveDimmed = $derived(dimmed ?? !view.editable);

  let tickItems = $derived.by(() => {
    if (!view.domainValid) return [];
    const { min, max, step } = view.domain;
    const steps = enumerateDiscreteValues(min, max, step);
    if (showAllTicks) {
      return steps.map((v, i) => ({
        value: v,
        percent: valueToPosition(v, min, max) * 100,
        label: tickLabels[i] ?? '',
        rulerMajor: i % 5 === 0,
      }));
    }
    const labels = tickLabels;
    const out: Array<{ value: number; percent: number; label: string; rulerMajor: boolean }> = [];
    for (let i = 0; i < labels.length; i++) {
      const v = snapToStep(min + i * step, step, min);
      if (v > max + 1e-9) break;
      out.push({
        value: v,
        percent: valueToPosition(v, min, max) * 100,
        label: labels[i] ?? '',
        rulerMajor: i % 5 === 0,
      });
    }
    return out;
  });

  /** Midpoints between consecutive steps — vertical notches between segments. */
  let notchPercents = $derived.by(() => {
    const items = tickItems;
    if (items.length < 2) return [];
    const out: number[] = [];
    for (let i = 0; i < items.length - 1; i++) {
      out.push((items[i].percent + items[i + 1].percent) / 2);
    }
    return out;
  });

  let hasTickLabels = $derived(tickItems.some((t) => t.label.length > 0));

  function handlePointerDown(e: PointerEvent) {
    if (!containerEl) return;
    const token = lease.beginPointer();
    if (token === null) return;

    e.preventDefault();
    const target = e.currentTarget as HTMLElement;
    target.setPointerCapture(e.pointerId);
    activePointer = { id: e.pointerId, token, target };

    const rect = containerEl.getBoundingClientRect();
    const domain = view.domain;
    const newValue = calculateClickValue(
      e.clientX, rect.left, rect.width, domain.min, domain.max, domain.step,
    );
    lease.pointer(token, newValue);
  }

  function handlePointerMove(e: PointerEvent) {
    if (!activePointer || activePointer.id !== e.pointerId || !containerEl) return;

    const rect = containerEl.getBoundingClientRect();
    const domain = view.domain;
    const newValue = calculateClickValue(
      e.clientX, rect.left, rect.width, domain.min, domain.max, domain.step,
    );
    lease.pointer(activePointer.token, newValue);
  }

  function handlePointerUp(e: PointerEvent) {
    if (!activePointer || activePointer.id !== e.pointerId) return;
    if (activePointer.target.hasPointerCapture?.(e.pointerId)) {
      activePointer.target.releasePointerCapture(e.pointerId);
    }
    lease.endPointer(activePointer.token);
    activePointer = null;
  }

  function handlePointerCancel(e: PointerEvent) {
    if (!activePointer || activePointer.id !== e.pointerId) return;
    if (activePointer.target.hasPointerCapture?.(e.pointerId)) {
      activePointer.target.releasePointerCapture(e.pointerId);
    }
    lease.cancelPointer(activePointer.token);
    activePointer = null;
  }


  function handleKeyDown(e: KeyboardEvent) {
    if (hasCommandModifier(e)) return;
    if (lease.key({ key: e.key, fine: e.shiftKey })) e.preventDefault();
  }

  function handleDoubleClick() { lease.reset(); }
</script>

<div
  class="vc-hbar vc-discrete"
  class:compact
  class:interaction-disabled={!view.editable}
  class:dimmed={effectiveDimmed}
  class:hardware={variant === 'hardware'}
  class:hw-illum={variant === 'hardware-illuminated'}
  bind:this={containerEl}
  data-shortcut-hint={shortcutHint ?? undefined}
  title={title ?? shortcutHint ?? undefined}
  style="--vc-accent: {accentColor}; --vc-fill-color: {effectiveFill}; --vc-track-color: {trackColor}; --vc-fill-percent: {fillPercent}%; --vc-fill-ratio: {fillPercent / 100}; --vc-led-count: {tickItems.length};"
  class:tick-ruler={tickStyle === 'ruler'}
  class:tick-led={tickStyle === 'led'}
  class:tick-notch={tickStyle === 'notch'}
>
  {#if showLabel || showValue}
    <div class="vc-header">
      {#if showLabel}
        <span class="vc-label">{label}</span>
      {/if}
      {#if showValue}
        <span class="vc-value">{displayValue}</span>
      {/if}
    </div>
  {/if}

  <div
    class="vc-track-container"
    role="slider"
    tabindex={view.editable ? 0 : -1}
    aria-label={label}
    aria-valuemin={view.domainValid ? view.domain.min : undefined}
    aria-valuemax={view.domainValid ? view.domain.max : undefined}
    aria-valuenow={view.domainValid ? view.canonical ?? undefined : undefined}
    aria-valuetext={accessibility?.valueText?.trim() ? accessibility.valueText : undefined}
    aria-disabled={!view.editable}
    aria-busy={renderPresentation.attributes['aria-busy']}
    aria-describedby={feedbackDescriptionIds}
    data-command-phase={renderPresentation.attributes['data-command-phase'] ?? undefined}
    onpointerdown={handlePointerDown}
    onpointermove={handlePointerMove}
    onpointerup={handlePointerUp}
    onpointercancel={handlePointerCancel}
    use:wheelControl={{ view, lease }}
    onkeydown={handleKeyDown}
    ondblclick={handleDoubleClick}
  >
    {#if variant === 'hardware-illuminated'}
      <div class="hil-frame" aria-hidden="true">
        <div class="hil-channel">
          {#if tickStyle === 'led'}
            <div class="vc-discrete-led-strip vc-discrete-led-strip--hw" aria-hidden="true">
              {#each tickItems as t (t.value)}
                <div
                  class="vc-discrete-led-segment"
                  class:active={renderedValue !== null && t.value <= renderedValue + 1e-9}
                ></div>
              {/each}
            </div>
          {:else}
            <div class="hil-slot"></div>
            {#if tickStyle === 'notch'}
              <div class="vc-discrete-notch-layer vc-discrete-notch-layer--slot" aria-hidden="true">
                {#each notchPercents as p, i (i)}
                  <div class="vc-discrete-notch" style:left="{p}%"></div>
                {/each}
              </div>
            {/if}
          {/if}
        </div>
      </div>
      {#if tickStyle !== 'led'}
        <div class="hil-thumb" aria-hidden="true">
          <div class="hil-slit"></div>
        </div>
      {/if}
      {#if tickStyle === 'ruler'}
        <div class="vc-discrete-ruler vc-discrete-ruler--below" aria-hidden="true">
          {#each tickItems as t (t.value)}
            <div
              class="vc-discrete-ruler-tick"
              class:active={renderedValue !== null && t.value <= renderedValue + 1e-9}
              class:major={t.rulerMajor}
              style:left="{t.percent}%"
            ></div>
          {/each}
        </div>
      {/if}
    {:else if variant === 'hardware'}
      <div class="hw-channel" aria-hidden="true">
        {#if tickStyle === 'led'}
          <div class="vc-discrete-led-strip vc-discrete-led-strip--hw" aria-hidden="true">
            {#each tickItems as t (t.value)}
              <div
                class="vc-discrete-led-segment"
                class:active={renderedValue !== null && t.value <= renderedValue + 1e-9}
              ></div>
            {/each}
          </div>
        {:else}
          <div class="hw-slot"></div>
          {#if tickStyle === 'notch'}
            <div class="vc-discrete-notch-layer vc-discrete-notch-layer--slot" aria-hidden="true">
              {#each notchPercents as p, i (i)}
                <div class="vc-discrete-notch" style:left="{p}%"></div>
              {/each}
            </div>
          {/if}
        {/if}
      </div>
      {#if tickStyle !== 'led'}
        <div class="hw-thumb" aria-hidden="true"></div>
      {/if}
      {#if tickStyle === 'ruler'}
        <div class="vc-discrete-ruler vc-discrete-ruler--below" aria-hidden="true">
          {#each tickItems as t (t.value)}
            <div
              class="vc-discrete-ruler-tick"
              class:active={renderedValue !== null && t.value <= renderedValue + 1e-9}
              class:major={t.rulerMajor}
              style:left="{t.percent}%"
            ></div>
          {/each}
        </div>
      {/if}
    {:else}
      <div class="vc-track" class:vc-track--led={tickStyle === 'led'} aria-hidden="true">
        <div class="vc-track-base"></div>
        {#if tickStyle === 'led'}
          <div class="vc-discrete-led-strip vc-discrete-led-strip--modern" aria-hidden="true">
            {#each tickItems as t (t.value)}
              <div
                class="vc-discrete-led-segment"
                class:active={renderedValue !== null && t.value <= renderedValue + 1e-9}
              ></div>
            {/each}
          </div>
        {:else if tickStyle === 'notch'}
          <div class="vc-track-fill-layer">
            <div class="vc-track-fill"></div>
            <div class="vc-discrete-notch-layer vc-discrete-notch-layer--modern" aria-hidden="true">
              {#each notchPercents as p, i (i)}
                <div class="vc-discrete-notch" style:left="{p}%"></div>
              {/each}
            </div>
          </div>
        {:else}
          <div class="vc-track-fill"></div>
        {/if}
      </div>
      {#if tickStyle === 'ruler'}
        <div class="vc-discrete-ruler vc-discrete-ruler--below vc-discrete-ruler--modern-bar" aria-hidden="true">
          {#each tickItems as t (t.value)}
            <div
              class="vc-discrete-ruler-tick"
              class:active={renderedValue !== null && t.value <= renderedValue + 1e-9}
              class:major={t.rulerMajor}
              style:left="{t.percent}%"
            ></div>
          {/each}
        </div>
      {/if}
      {#if tickStyle !== 'led'}
        <div class="vc-thumb" aria-hidden="true"></div>
      {/if}
    {/if}
  </div>

  {#if renderPresentation.description !== null}
    <span id={feedbackDescriptionId} class="sr-only">{renderPresentation.description}</span>
  {/if}
  {#if currentStatusDescription !== null}
    <span
      id={feedbackCurrentStatusId}
      class="sr-only"
      data-control-feedback-current-status
    >{currentStatusDescription}</span>
  {/if}
  {#if renderPresentation.status !== null}
    <span
      class="sr-only"
      role="status"
      aria-live="polite"
      aria-atomic="true"
      data-control-feedback-status
    >{renderPresentation.status}{renderPresentation.error === null ? '' : `: ${renderPresentation.error}`}</span>
  {/if}

  {#if hasTickLabels}
    <div class="vc-discrete-label-row" aria-hidden="true">
      {#each tickItems as t (t.value)}
        {#if t.label}
          <span class="vc-discrete-tick-label" style:left="{t.percent}%">{t.label}</span>
        {/if}
      {/each}
    </div>
  {/if}
</div>

<style>
  .vc-hbar {
    display: flex;
    flex-direction: column;
    gap: var(--vc-gap, 3px);
    width: 100%;
    font-family: 'Roboto Mono', monospace;
  }

  .vc-header {
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    font-size: 10px;
    line-height: 1.4;
  }

  .compact .vc-header {
    font-size: var(--vc-label-size);
  }

  .vc-label {
    color: var(--vc-text-label, var(--v2-text-dim));
    text-align: left;
  }

  /* MOR-2657: unread renders '' in a box reserved for the widest
   * default-formatted readout ('+1200 Hz' of the IF-shift rows), so the
   * first reading cannot resize the box or move its neighbours. */
  .vc-value {
    color: var(--vc-text-value, var(--v2-text-bright));
    font-family: 'Roboto Mono', monospace;
    min-width: 8ch;
    font-variant-numeric: tabular-nums;
    text-align: right;
  }

  /* An unread value is empty ink, but the box keeps the exact line-box
   * metrics of a known value (`align-items: baseline` in the header would
   * otherwise re-seat the label when the box collapses), so the first
   * reading cannot shift anything. */
  .vc-value:empty::before { content: '\200b'; }

  .sr-only {
    position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
    overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0;
  }

  .dimmed {
    opacity: 0.4;
  }

  /* MOR-6188: no `pointer-events: none` here — a disabled slider stays
   * under the pointer so its `title` shows. The "Disabled sliders" note in
   * value-control.css lists what keeps it looking and behaving as before. */
  .interaction-disabled {
    user-select: none;
  }

  .vc-track-container {
    position: relative;
    display: flex;
    align-items: center;
    min-height: 16px;
    outline: none;
    touch-action: none;
    isolation: isolate;
    overflow: visible;
    /* MOR-2522: the focus/arming ring is a box-shadow, which follows this
     * radius — it lives on the unfocused rule so the control's shape never
     * changes between states. */
    border-radius: 2px;
  }

  /* MOR-6188: the pointer cursor, like the hover rules below, belongs to an
   * enabled slider only. */
  .vc-discrete:not(.interaction-disabled) .vc-track-container {
    cursor: pointer;
  }

  .compact .vc-track-container {
    min-height: 14px;
  }

  .vc-track-container.vc-track-container:focus-visible {
    /* MOR-2522: keyboard focus lights the control (owner ruling: no frame).
     * This block declares no geometry — the size/position pin in
     * focus-ring-token-wiring.test.ts fails any property beyond the ring. */
    outline: none;
    box-shadow: var(--vc-focus-ring-shadow);
  }

  .vc-track {
    position: absolute;
    inset: 0;
    display: flex;
    align-items: center;
    pointer-events: none;
  }

  .vc-track-base,
  .vc-track-fill {
    position: absolute;
    border-radius: 999px;
  }

  .vc-track-base {
    inset-inline: 0;
    height: var(--vc-bar-height, 4px);
    background: var(--vc-track-color, var(--v2-bg-gradient-start));
  }

  .compact .vc-track-base {
    height: var(--vc-bar-height-compact, 3px);
  }

  .vc-track-fill {
    left: 0;
    width: var(--vc-fill-percent);
    height: var(--vc-bar-height, 4px);
    background: var(--vc-fill-color);
    box-shadow: 0 0 0 1px color-mix(in srgb, var(--vc-accent) 6%, transparent);
  }

  .compact .vc-track-fill {
    height: var(--vc-bar-height-compact, 3px);
  }

  .vc-thumb {
    position: absolute;
    left: var(--vc-fill-percent);
    transform: translateX(-50%);
    width: var(--vc-thumb-size, 10px);
    height: var(--vc-thumb-size, 10px);
    border-radius: 2px;
    background: var(--v2-text-white);
    border: 1px solid var(--vc-accent);
    pointer-events: none;
    box-shadow: 0 0 0 1px color-mix(in srgb, var(--vc-accent) 5%, transparent);
    transition: box-shadow var(--vc-transition-fast);
    z-index: 2;
  }

  .compact .vc-thumb {
    width: var(--vc-thumb-size-compact, 7px);
    height: var(--vc-thumb-size-compact, 7px);
  }

  .vc-discrete:not(.interaction-disabled) .vc-track-container:hover .vc-thumb {
    box-shadow: 0 0 0 2px color-mix(in srgb, var(--vc-accent) 10%, transparent);
  }

  /* Ruler: reserve space below the slot / bar for scale ticks */
  .tick-ruler .vc-track-container {
    padding-bottom: 10px;
  }

  /* Ruler ticks — below track, not inside the glow */
  .vc-discrete-ruler--below {
    position: absolute;
    left: var(--vc-slot-inset-x);
    right: var(--vc-slot-inset-x);
    top: calc(50% + var(--vc-illum-slot-height) / 2 + 2px);
    height: 8px;
    pointer-events: none;
    z-index: 1;
  }

  .vc-discrete-ruler--modern-bar {
    left: 0;
    right: 0;
    top: calc(50% + var(--vc-bar-height, 4px) / 2 + 2px);
  }

  .compact .vc-discrete-ruler--modern-bar {
    top: calc(50% + var(--vc-bar-height-compact, 3px) / 2 + 2px);
  }

  .vc-discrete-ruler-tick {
    position: absolute;
    bottom: 0;
    width: 1px;
    height: 6px;
    transform: translateX(-50%);
    border-radius: 1px;
    background: color-mix(in srgb, var(--v2-text-disabled) 30%, transparent);
    transition: background 0.12s ease;
  }

  .vc-discrete-ruler-tick.major {
    height: 8px;
  }

  .vc-discrete-ruler-tick.active {
    background: color-mix(in srgb, var(--vc-accent) 60%, transparent);
  }

  /* LED segments — discrete lit/unlit bars */
  .vc-discrete-led-strip--hw {
    position: absolute;
    top: 50%;
    left: var(--vc-slot-inset-x);
    right: var(--vc-slot-inset-x);
    transform: translateY(-50%);
    display: grid;
    grid-template-columns: repeat(var(--vc-led-count, 16), 1fr);
    gap: 2px;
    height: max(4px, var(--vc-illum-slot-height));
    z-index: 1;
  }

  .vc-discrete-led-strip--modern {
    position: absolute;
    left: 0;
    right: 0;
    top: 50%;
    transform: translateY(-50%);
    display: grid;
    grid-template-columns: repeat(var(--vc-led-count, 16), 1fr);
    gap: 2px;
    height: var(--vc-bar-height, 4px);
    z-index: 1;
  }

  .compact .vc-discrete-led-strip--modern {
    height: var(--vc-bar-height-compact, 3px);
  }

  .vc-discrete-led-segment {
    border-radius: 1px;
    background: color-mix(in srgb, var(--v2-bg-gradient-start) 40%, var(--v2-bg-darkest));
    opacity: 0.35;
    box-sizing: border-box;
    transition:
      background 0.12s ease,
      opacity 0.12s ease,
      box-shadow 0.12s ease;
  }

  .vc-discrete-led-segment.active {
    opacity: 1;
    background: color-mix(in srgb, var(--vc-accent) 88%, var(--v2-bg-darkest));
    box-shadow:
      inset 0 0 5px color-mix(in srgb, var(--vc-accent) 50%, transparent),
      0 0 5px color-mix(in srgb, var(--vc-accent) 28%, transparent),
      0 0 10px color-mix(in srgb, var(--vc-accent) 12%, transparent);
  }

  /* Notch — dark cuts between step midpoints */
  .vc-discrete-notch-layer--slot {
    position: absolute;
    top: 50%;
    left: var(--vc-slot-inset-x);
    right: var(--vc-slot-inset-x);
    height: var(--vc-illum-slot-height);
    transform: translateY(-50%);
    pointer-events: none;
    z-index: 1;
  }

  .vc-discrete-notch-layer--modern {
    position: absolute;
    inset-inline: 0;
    top: 50%;
    height: var(--vc-bar-height, 4px);
    transform: translateY(-50%);
    pointer-events: none;
    z-index: 2;
  }

  .compact .vc-discrete-notch-layer--modern {
    height: var(--vc-bar-height-compact, 3px);
  }

  .vc-discrete-notch {
    position: absolute;
    top: 0;
    bottom: 0;
    width: 2px;
    transform: translateX(-50%);
    background: var(--v2-bg-darkest);
    box-shadow: inset 0 0 2px rgba(0, 0, 0, 0.75);
    border-radius: 0.5px;
    pointer-events: none;
  }

  .vc-track-fill-layer {
    position: absolute;
    inset-inline: 0;
    top: 50%;
    transform: translateY(-50%);
    height: var(--vc-bar-height, 4px);
    pointer-events: none;
  }

  .compact .vc-track-fill-layer {
    height: var(--vc-bar-height-compact, 3px);
  }

  .vc-track-fill-layer .vc-track-fill {
    top: 0;
    height: 100%;
  }

  .vc-discrete-label-row {
    position: relative;
    min-height: 11px;
    margin-top: 1px;
    pointer-events: none;
  }

  .vc-discrete-tick-label {
    position: absolute;
    transform: translateX(-50%);
    font-size: 8px;
    line-height: 1.1;
    letter-spacing: 0.02em;
    color: var(--vc-text-secondary, var(--v2-text-subdued));
    white-space: nowrap;
  }

  .hardware .vc-label {
    color: var(--vc-hw-label-color, var(--vc-text-label));
    letter-spacing: var(--vc-label-tracking);
    text-transform: uppercase;
    font-size: var(--vc-label-size);
  }

  .hardware .vc-value {
    color: var(--vc-hw-value-color, var(--vc-text-value));
  }

  .hardware .vc-track-container {
    min-height: var(--vc-control-height);
  }

  .hardware .hw-channel {
    position: absolute;
    inset: var(--vc-channel-inset);
    border-radius: var(--vc-channel-radius);
    background: var(--vc-hw-channel-bg);
    box-shadow:
      inset 0 2px 4px var(--vc-hw-channel-shadow-1),
      inset 0 -1px 2px var(--vc-hw-channel-shadow-2),
      inset 0 0 0 1px var(--vc-hw-channel-border);
  }

  .hardware .hw-slot {
    position: absolute;
    top: 50%;
    left: var(--vc-slot-inset-x);
    right: var(--vc-slot-inset-x);
    height: var(--vc-illum-slot-height);
    transform: translateY(-50%);
    border-radius: var(--vc-slot-radius);
    background: linear-gradient(
      90deg,
      color-mix(in srgb, var(--vc-illum-glow-primary) calc(28% + 0.47 * var(--vc-fill-ratio, 0.5) * 100%), transparent) 0%,
      color-mix(in srgb, var(--vc-illum-glow-secondary) calc(38% + 0.95 * var(--vc-fill-ratio, 0.5) * 100%), transparent) var(--vc-fill-percent),
      var(--vc-hw-slot-edge) calc(var(--vc-fill-percent) + 2%),
      var(--vc-hw-slot-dark) 100%
    );
    box-shadow:
      0 0 7px color-mix(in srgb, var(--vc-illum-glow-primary) calc(18% + 0.55 * var(--vc-fill-ratio, 0.5) * 100%), transparent),
      0 0 14px color-mix(in srgb, var(--vc-illum-glow-primary) calc(9% + 0.28 * var(--vc-fill-ratio, 0.5) * 100%), transparent);
  }

  .hardware .hw-thumb {
    position: absolute;
    left: var(--vc-fill-percent);
    top: 50%;
    transform: translate(-50%, -50%);
    width: var(--vc-illum-thumb-width);
    height: var(--vc-illum-thumb-height);
    border-radius: 3px;
    background: linear-gradient(
      to right,
      var(--vc-illum-thumb-grad-dark) 0%,
      var(--vc-illum-thumb-grad-mid-1) 8%,
      var(--vc-illum-thumb-grad-mid-2) 20%,
      var(--vc-illum-thumb-grad-bright-1) 35%,
      var(--vc-illum-thumb-grad-bright-2) 45%,
      var(--vc-illum-thumb-grad-center) 50%,
      var(--vc-illum-thumb-grad-bright-2) 55%,
      var(--vc-illum-thumb-grad-bright-1) 65%,
      var(--vc-illum-thumb-grad-mid-2) 80%,
      var(--vc-illum-thumb-grad-mid-1) 92%,
      var(--vc-illum-thumb-grad-dark) 100%
    );
    border: 1px solid var(--vc-illum-thumb-border);
    box-shadow:
      var(--vc-illum-thumb-shadow-deep),
      var(--vc-illum-thumb-shadow-mid),
      var(--vc-illum-thumb-shadow-close),
      var(--vc-illum-thumb-highlight-top),
      var(--vc-illum-thumb-shadow-bottom),
      var(--vc-illum-thumb-highlight-sides),
      calc(var(--vc-illum-thumb-highlight-sides) * -1),
      var(--vc-illum-thumb-outline);
    z-index: 2;
  }

  .hardware:not(.interaction-disabled) .vc-track-container:hover .hw-thumb {
    box-shadow:
      var(--vc-illum-thumb-shadow-deep),
      var(--vc-illum-thumb-shadow-mid),
      var(--vc-illum-thumb-shadow-close),
      var(--vc-illum-thumb-hover-highlight-top),
      var(--vc-illum-thumb-shadow-bottom),
      var(--vc-illum-thumb-hover-highlight-sides),
      calc(var(--vc-illum-thumb-hover-highlight-sides) * -1),
      var(--vc-illum-thumb-outline),
      var(--vc-illum-thumb-hover-ring);
  }

  .hw-illum .vc-label {
    color: var(--vc-illum-label-color, var(--vc-theme-label-color));
    letter-spacing: var(--vc-label-tracking);
    text-transform: uppercase;
    font-size: var(--vc-label-size);
  }

  .hw-illum .vc-value {
    color: var(--vc-illum-value-color, var(--vc-theme-value-color));
  }

  .hw-illum .vc-track-container {
    min-height: var(--vc-control-height);
  }

  .hw-illum .hil-frame {
    position: absolute;
    inset: 2px 0;
    border-radius: 14px;
    border: 2px solid var(--vc-illum-frame-border);
    background: transparent;
    box-shadow:
      0 0 14px color-mix(in srgb, var(--vc-illum-glow-primary) calc(14% + 0.21 * var(--vc-fill-ratio, 0.5) * 100%), transparent),
      0 0 28px color-mix(in srgb, var(--vc-illum-glow-primary) calc(7% + 0.11 * var(--vc-fill-ratio, 0.5) * 100%), transparent),
      inset 0 0 10px color-mix(in srgb, var(--vc-illum-glow-primary) calc(6% + 0.09 * var(--vc-fill-ratio, 0.5) * 100%), transparent),
      inset 0 1px 0 var(--vc-illum-frame-inset-highlight),
      inset 0 -1px 0 var(--vc-illum-frame-inset-shadow);
    pointer-events: none;
  }

  .hw-illum .hil-channel {
    position: absolute;
    inset: var(--vc-channel-inset);
    border-radius: var(--vc-channel-radius);
    background: var(--vc-illum-channel-bg-sem);
    box-shadow:
      inset 0 2px 4px var(--vc-illum-channel-shadow-1-sem),
      inset 0 -1px 2px var(--vc-illum-channel-shadow-2-sem),
      inset 0 0 0 1px var(--vc-illum-channel-border-sem);
  }

  .hw-illum .hil-slot {
    position: absolute;
    top: 50%;
    left: var(--vc-slot-inset-x);
    right: var(--vc-slot-inset-x);
    height: var(--vc-illum-slot-height);
    transform: translateY(-50%);
    border-radius: var(--vc-slot-radius);
    background: linear-gradient(
      90deg,
      color-mix(in srgb, var(--vc-illum-glow-primary) calc(28% + 0.47 * var(--vc-fill-ratio, 0.5) * 100%), transparent) 0%,
      color-mix(in srgb, var(--vc-illum-glow-secondary) calc(38% + 0.95 * var(--vc-fill-ratio, 0.5) * 100%), transparent) var(--vc-fill-percent),
      var(--vc-illum-slot-edge-sem) calc(var(--vc-fill-percent) + 2%),
      var(--vc-illum-slot-dark-sem) 100%
    );
    box-shadow:
      0 0 7px color-mix(in srgb, var(--vc-illum-glow-primary) calc(18% + 0.55 * var(--vc-fill-ratio, 0.5) * 100%), transparent),
      0 0 14px color-mix(in srgb, var(--vc-illum-glow-primary) calc(9% + 0.28 * var(--vc-fill-ratio, 0.5) * 100%), transparent);
  }

  .hw-illum .hil-thumb {
    position: absolute;
    left: var(--vc-fill-percent);
    top: 50%;
    transform: translate(-50%, -50%);
    width: var(--vc-illum-thumb-width);
    height: var(--vc-illum-thumb-height);
    border-radius: 3px;
    pointer-events: none;
    background: linear-gradient(
      to right,
      var(--vc-illum-thumb-grad-dark) 0%,
      var(--vc-illum-thumb-grad-mid-1) 8%,
      var(--vc-illum-thumb-grad-mid-2) 20%,
      var(--vc-illum-thumb-grad-bright-1) 35%,
      var(--vc-illum-thumb-grad-bright-2) 45%,
      var(--vc-illum-thumb-grad-center) 50%,
      var(--vc-illum-thumb-grad-bright-2) 55%,
      var(--vc-illum-thumb-grad-bright-1) 65%,
      var(--vc-illum-thumb-grad-mid-2) 80%,
      var(--vc-illum-thumb-grad-mid-1) 92%,
      var(--vc-illum-thumb-grad-dark) 100%
    );
    border: 1px solid var(--vc-illum-thumb-border);
    box-shadow:
      var(--vc-illum-thumb-shadow-deep),
      var(--vc-illum-thumb-shadow-mid),
      var(--vc-illum-thumb-shadow-close),
      var(--vc-illum-thumb-highlight-top),
      var(--vc-illum-thumb-shadow-bottom),
      var(--vc-illum-thumb-highlight-sides),
      calc(var(--vc-illum-thumb-highlight-sides) * -1),
      var(--vc-illum-thumb-outline);
    z-index: 2;
  }

  .hw-illum .hil-slit {
    position: absolute;
    top: 3px;
    bottom: 3px;
    left: 50%;
    width: var(--vc-illum-slit-width);
    transform: translateX(-50%);
    border-radius: 1px;
    background: color-mix(in srgb, var(--vc-illum-glow-secondary) calc(55% + 0.95 * var(--vc-fill-ratio, 0.5) * 100%), transparent);
    box-shadow:
      0 0 7px color-mix(in srgb, var(--vc-illum-glow-primary) calc(35% + 0.75 * var(--vc-fill-ratio, 0.5) * 100%), transparent),
      0 0 14px color-mix(in srgb, var(--vc-illum-glow-primary) calc(18% + 0.38 * var(--vc-fill-ratio, 0.5) * 100%), transparent);
  }

  .hw-illum:not(.interaction-disabled) .vc-track-container:hover .hil-thumb {
    box-shadow:
      var(--vc-illum-thumb-shadow-deep),
      var(--vc-illum-thumb-shadow-mid),
      var(--vc-illum-thumb-shadow-close),
      var(--vc-illum-thumb-hover-highlight-top),
      var(--vc-illum-thumb-shadow-bottom),
      var(--vc-illum-thumb-hover-highlight-sides),
      calc(var(--vc-illum-thumb-hover-highlight-sides) * -1),
      var(--vc-illum-thumb-outline),
      var(--vc-illum-thumb-hover-ring);
  }
</style>
