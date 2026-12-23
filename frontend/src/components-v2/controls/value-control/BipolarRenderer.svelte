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
    getCenterPercent,
    getBipolarFill,
    calculateClickValue,
    formatBipolarValue,
    valueToPosition,
  } from '../../../primitives/scalar/value-control-core';
  import {
    projectScalarRenderPresentation,
    type LegacyReadingPresentation,
    type ScalarAccessibilityPresentation,
  } from './scalar-render-presentation';
  import type { HBarIssuedStatusPresentation } from './skin';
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
    accessibility?: ScalarAccessibilityPresentation;
    legacy?: LegacyReadingPresentation;
    issuedStatusPresentation?: Readonly<HBarIssuedStatusPresentation>;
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
    accessibility,
    legacy,
    issuedStatusPresentation,
  }: Props = $props();

  const feedbackDescriptionId = $props.id();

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
  let centerPercent = $derived(view.domainValid
    ? getCenterPercent(view.domain.min, view.domain.max) : 0);
  let currentPercent = $derived(view.domainValid && renderedValue !== null
    ? valueToPosition(renderedValue, view.domain.min, view.domain.max) * 100 : 0);
  let bipolarFill = $derived(view.domainValid && renderedValue !== null
    ? getBipolarFill(renderedValue, view.domain.min, view.domain.max)
    : { fillStart: 0, fillEnd: 0 });
  let effectiveFill = $derived(fillGradient
    ? `linear-gradient(90deg, ${fillGradient.join(', ')})`
    : (fillColor ?? accentColor));
  let displayValue = $derived(renderedValue === null
    ? unknownDisplay ?? (displayFn ? displayFn(Number.NaN) : '')
    : displayFn ? displayFn(renderedValue)
      : `${formatBipolarValue(renderedValue)}${unit ? '\u00a0' + unit : ''}`);
  let absDeviationRatio = $derived.by(() => {
    if (!view.domainValid || renderedValue === null) return 0;
    const center = view.domain.defaultValue ?? 0;
    const extent = Math.max(
      Math.abs(view.domain.max - center), Math.abs(view.domain.min - center),
    );
    return extent > 0 ? Math.abs(renderedValue - center) / extent : 0;
  });
  let renderPresentation = $derived(projectScalarRenderPresentation(view, legacy, accessibility));
  // The same issued-status seam HBarRenderer carries: an optional
  // presentation object replaces the scalar's built-in English one-shot
  // status with caller-formatted text, keeping ONE polite region per row.
  $effect(() => {
    const snapshot = view;
    if (issuedStatusPresentation === undefined || snapshot.evidence !== 'command-feedback') return;
    const announcement = snapshot.presentation.politeAnnouncement;
    if (announcement !== null) {
      const formatted = untrack(() => issuedStatusPresentation.format({ view: snapshot, announcement }));
      untrack(() => issuedStatusPresentation.accept(formatted));
    } else if (snapshot.feedback.transitionId === null) {
      untrack(() => issuedStatusPresentation.accept(null));
    }
  });
  let statusText = $derived(issuedStatusPresentation === undefined
    ? renderPresentation.status === null ? null
      : `${renderPresentation.status}${renderPresentation.error === null ? '' : `: ${renderPresentation.error}`}`
    : issuedStatusPresentation.text);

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
  class="vc-bipolar"
  class:compact
  class:disabled={!view.editable}
  class:hardware={variant === 'hardware'}
  class:hw-illum={variant === 'hardware-illuminated'}
  bind:this={containerEl}
  data-shortcut-hint={shortcutHint ?? undefined}
  title={title ?? shortcutHint ?? undefined}
  style="--vc-accent: {accentColor}; --vc-fill-color: {effectiveFill}; --vc-track-color: {trackColor}; --vc-center: {centerPercent}%; --vc-fill-start: {bipolarFill.fillStart}%; --vc-fill-end: {bipolarFill.fillEnd}%; --vc-current: {currentPercent}%; --vc-abs-deviation: {absDeviationRatio};"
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
    aria-describedby={renderPresentation.description !== null ? feedbackDescriptionId : undefined}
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
      <!-- 5-layer illuminated bipolar slider -->
      <div class="hil-frame" aria-hidden="true">
        <div class="hil-channel">
          <div class="hil-slot"></div>
          <div class="hil-center-mark"></div>
        </div>
      </div>
      <div class="hil-thumb" aria-hidden="true">
        <div class="hil-slit"></div>
      </div>
    {:else if variant === 'hardware'}
      <!-- Hardware bipolar with illuminated-style positioning -->
      <div class="hw-channel" aria-hidden="true">
        <div class="hw-slot"></div>
        <div class="hw-center-mark"></div>
      </div>
      <div class="hw-thumb" aria-hidden="true"></div>
    {:else}
      <div class="vc-track" aria-hidden="true">
        <div class="vc-track-base">
          <div class="vc-track-fill"></div>
          <div class="vc-track-center"></div>
        </div>
      </div>
      <div class="vc-thumb" aria-hidden="true"></div>
    {/if}
  </div>

  {#if renderPresentation.description !== null}
    <span id={feedbackDescriptionId} class="sr-only">{renderPresentation.description}</span>
  {/if}
  {#if statusText !== null}
    <span
      class="sr-only"
      role="status"
      aria-live="polite"
      aria-atomic="true"
      data-control-feedback-status
    >{statusText}</span>
  {/if}

  <!-- MOR-2692: the negative marker is a real minus sign '−' (U+2212), not
       an ASCII '-' — the placeholder guard (MOR-2677) classifies a whole-
       string ASCII dash run as a placeholder token and fails on it. This
       axis is a constant scale annotation (not an unread/unsupported
       value, which would instead draw nothing). -->
  <div class="vc-axis" aria-hidden="true">
    <span class="axis-negative">−</span>
    <span class="axis-zero">0</span>
    <span class="axis-positive">+</span>
  </div>
</div>

<style>
  .vc-bipolar {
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

  /* MOR-6188: no `pointer-events: none` here — a disabled slider stays
   * under the pointer so its `title` shows. The "Disabled sliders" note in
   * value-control.css lists what keeps it looking and behaving as before. */
  .disabled {
    opacity: 0.4;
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
    overflow: hidden;
    /* MOR-2522: the focus/arming ring is a box-shadow, which follows this
     * radius — it lives on the unfocused rule so the control's shape never
     * changes between states. */
    border-radius: 2px;
  }

  /* MOR-6188: the pointer cursor, like the hover rules below, belongs to an
   * enabled slider only. */
  .vc-bipolar:not(.disabled) .vc-track-container {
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

  .vc-track-base {
    position: absolute;
    inset-inline: 0;
    height: var(--vc-bar-height, 4px);
    border-radius: 999px;
    background: var(--vc-track-color, var(--v2-bg-gradient-start));
    overflow: hidden;
  }

  .compact .vc-track-base {
    height: var(--vc-bar-height-compact, 3px);
  }

  .vc-track-base::before {
    content: '';
    position: absolute;
    inset: 0;
    background: linear-gradient(
      90deg,
      var(--v2-bipolar-gradient-edge) 0%,
      var(--v2-bipolar-gradient-center) 50%,
      var(--v2-bipolar-gradient-edge) 100%
    );
  }

  .vc-track-fill {
    position: absolute;
    left: var(--vc-fill-start);
    width: calc(var(--vc-fill-end) - var(--vc-fill-start));
    height: 100%;
    background: var(--vc-fill-color);
    box-shadow: 0 0 0 1px color-mix(in srgb, var(--vc-accent) 6%, transparent);
  }

  .vc-track-center {
    position: absolute;
    left: calc(var(--vc-center) - 1px);
    top: 50%;
    width: 2px;
    height: var(--vc-center-height, 12px);
    transform: translateY(-50%);
    border-radius: 999px;
    background: color-mix(in srgb, var(--v2-text-light) 35%, var(--v2-bg-gradient-start));
    box-shadow: 0 0 0 1px var(--v2-bipolar-border);
  }

  .compact .vc-track-center {
    height: var(--vc-center-height-compact, 10px);
  }

  .vc-thumb {
    position: absolute;
    left: var(--vc-current);
    transform: translateX(-50%);
    width: var(--vc-thumb-size, 10px);
    height: var(--vc-thumb-size, 10px);
    border-radius: 2px;
    background: var(--v2-text-white);
    border: 1px solid var(--vc-accent);
    pointer-events: none;
    box-shadow: 0 0 0 1px color-mix(in srgb, var(--vc-accent) 5%, transparent);
    transition: box-shadow var(--vc-transition-fast);
  }

  .compact .vc-thumb {
    width: var(--vc-thumb-size-compact, 7px);
    height: var(--vc-thumb-size-compact, 7px);
  }

  .vc-bipolar:not(.disabled) .vc-track-container:hover .vc-thumb {
    box-shadow: 0 0 0 2px color-mix(in srgb, var(--vc-accent) 10%, transparent);
  }

  /* ── Hardware variant (illuminated-style structure) ──────────────────── */

  .hardware .vc-track-container {
    min-height: var(--vc-control-height);
  }

  /* Recessed groove */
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

  /* Illuminated slot (fills from center) */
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
      var(--vc-hw-slot-dark) 0%,
      var(--vc-hw-slot-edge) calc(var(--vc-fill-start) - 1%),
      color-mix(in srgb, var(--vc-illum-glow-primary) calc(28% + 0.47 * var(--vc-abs-deviation, 0.5) * 100%), transparent) var(--vc-fill-start),
      color-mix(in srgb, var(--vc-illum-glow-secondary) calc(38% + 0.95 * var(--vc-abs-deviation, 0.5) * 100%), transparent) calc(var(--vc-center)),
      color-mix(in srgb, var(--vc-illum-glow-primary) calc(28% + 0.47 * var(--vc-abs-deviation, 0.5) * 100%), transparent) var(--vc-fill-end),
      var(--vc-hw-slot-edge) calc(var(--vc-fill-end) + 1%),
      var(--vc-hw-slot-dark) 100%
    );
    box-shadow:
      0 0 7px color-mix(in srgb, var(--vc-illum-glow-primary) calc(18% + 0.55 * var(--vc-abs-deviation, 0.5) * 100%), transparent),
      0 0 14px color-mix(in srgb, var(--vc-illum-glow-primary) calc(9% + 0.28 * var(--vc-abs-deviation, 0.5) * 100%), transparent);
  }

  /* Center mark */
  .hardware .hw-center-mark {
    position: absolute;
    left: var(--vc-center);
    top: 0;
    bottom: 0;
    width: 2px;
    transform: translateX(-50%);
    background: var(--vc-hw-center-mark-bg);
    border-radius: 1px;
  }

  /* Calibration scale marks — double frequency + incandescent glow */
  .hardware .vc-track-container::after {
    content: '';
    position: absolute;
    inset-inline: 0;
    bottom: 0px;
    height: var(--vc-tick-height);
    pointer-events: none;
    /* Fine tick every 6px (was 12px), major every 30px (was 60px) */
    background:
      repeating-linear-gradient(
        90deg,
        color-mix(in srgb, var(--vc-hw-tick-color) calc(var(--vc-hw-tick-major-opacity) * 100%), transparent) 0px,
        color-mix(in srgb, var(--vc-hw-tick-color) calc(var(--vc-hw-tick-major-opacity) * 100%), transparent) var(--vc-tick-major-width),
        transparent var(--vc-tick-major-width),
        transparent var(--vc-tick-major-spacing)
      ),
      repeating-linear-gradient(
        90deg,
        color-mix(in srgb, var(--vc-hw-tick-color) calc(var(--vc-hw-tick-minor-opacity) * 100%), transparent) 0px,
        color-mix(in srgb, var(--vc-hw-tick-color) calc(var(--vc-hw-tick-minor-opacity) * 100%), transparent) var(--vc-tick-minor-width),
        transparent var(--vc-tick-minor-width),
        transparent var(--vc-tick-minor-spacing)
      );
    filter: drop-shadow(0 0 2px color-mix(in srgb, var(--vc-hw-tick-color) calc(var(--vc-hw-tick-glow-opacity) * 100%), transparent));
  }

  /* Volumetric thumb */
  .hardware .hw-thumb {
    position: absolute;
    left: var(--vc-current);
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
  }

  .hardware:not(.disabled) .vc-track-container:hover .hw-thumb {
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

  /* Hardware axis labels */
  .hardware .vc-axis {
    color: var(--vc-hw-axis-color);
  }

  .hardware .axis-zero {
    color: var(--vc-hw-axis-zero-color);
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
  /* ── Hardware Illuminated variant (5-layer) ──────────────────────────── */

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

  /* Frame — color-mix с --vc-abs-deviation (как процент) */
  .hw-illum .hil-frame {
    position: absolute;
    inset: 2px 0;
    border-radius: 14px;
    border: 2px solid var(--vc-illum-frame-border);
    background: transparent;
    box-shadow:
      0 0 14px color-mix(in srgb, var(--vc-illum-glow-primary) calc(14% + 0.21 * var(--vc-abs-deviation, 0.5) * 100%), transparent),
      0 0 28px color-mix(in srgb, var(--vc-illum-glow-primary) calc(7% + 0.11 * var(--vc-abs-deviation, 0.5) * 100%), transparent),
      inset 0 0 10px color-mix(in srgb, var(--vc-illum-glow-primary) calc(6% + 0.09 * var(--vc-abs-deviation, 0.5) * 100%), transparent),
      inset 0 1px 0 var(--vc-illum-frame-inset-highlight),
      inset 0 -1px 0 var(--vc-illum-frame-inset-shadow);
    pointer-events: none;
  }

  /* Channel */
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

  /* Slot — fills from center, brightness scales with deviation */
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
      var(--vc-illum-slot-dark-sem) 0%,
      var(--vc-illum-slot-edge-sem) calc(var(--vc-fill-start) - 1%),
      color-mix(in srgb, var(--vc-illum-glow-primary) calc(28% + 0.47 * var(--vc-abs-deviation, 0.5) * 100%), transparent) var(--vc-fill-start),
      color-mix(in srgb, var(--vc-illum-glow-secondary) calc(38% + 0.95 * var(--vc-abs-deviation, 0.5) * 100%), transparent) calc(var(--vc-center)),
      color-mix(in srgb, var(--vc-illum-glow-primary) calc(28% + 0.47 * var(--vc-abs-deviation, 0.5) * 100%), transparent) var(--vc-fill-end),
      var(--vc-illum-slot-edge-sem) calc(var(--vc-fill-end) + 1%),
      var(--vc-illum-slot-dark-sem) 100%
    );
    box-shadow:
      0 0 7px color-mix(in srgb, var(--vc-illum-glow-primary) calc(18% + 0.55 * var(--vc-abs-deviation, 0.5) * 100%), transparent),
      0 0 14px color-mix(in srgb, var(--vc-illum-glow-primary) calc(9% + 0.28 * var(--vc-abs-deviation, 0.5) * 100%), transparent);
  }

  /* Center mark — always visible reference point */
  .hw-illum .hil-center-mark {
    position: absolute;
    left: calc(var(--vc-center) - 1px);
    top: 50%;
    width: 2px;
    height: 14px;
    transform: translateY(-50%);
    background: var(--vc-illum-center-mark-bg);
    box-shadow: 0 0 3px var(--vc-illum-center-mark-glow);
    border-radius: 1px;
  }

  /* Thumb — volumetric gradient + shadows */
  .hw-illum .hil-thumb {
    position: absolute;
    left: var(--vc-current);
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
  }

  /* Slit — brightness scales with deviation */
  .hw-illum .hil-slit {
    position: absolute;
    top: 3px;
    bottom: 3px;
    left: 50%;
    width: var(--vc-illum-slit-width);
    transform: translateX(-50%);
    border-radius: 1px;
    background: color-mix(in srgb, var(--vc-illum-glow-secondary) calc(55% + 0.95 * var(--vc-abs-deviation, 0.5) * 100%), transparent);
    box-shadow:
      0 0 7px color-mix(in srgb, var(--vc-illum-glow-primary) calc(35% + 0.75 * var(--vc-abs-deviation, 0.5) * 100%), transparent),
      0 0 14px color-mix(in srgb, var(--vc-illum-glow-primary) calc(18% + 0.38 * var(--vc-abs-deviation, 0.5) * 100%), transparent);
  }

  .hw-illum:not(.disabled) .vc-track-container:hover .hil-thumb {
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

  /* Hide standard axis for illuminated — use same hardware axis style */
  .hw-illum .vc-axis {
    color: var(--vc-illum-axis-color);
  }

  .hw-illum .axis-zero {
    color: var(--vc-illum-axis-zero-color);
  }

  .vc-axis {
    display: grid;
    grid-template-columns: 1fr 1fr 1fr;
    align-items: center;
    color: var(--v2-text-dimmer);
    font-size: 8px;
    letter-spacing: 0.06em;
    line-height: 1;
    user-select: none;
  }

  .compact .vc-axis {
    font-size: 7px;
  }

  .axis-negative {
    justify-self: start;
  }

  .axis-zero {
    justify-self: center;
    color: var(--v2-text-subtle);
  }

  .axis-positive {
    justify-self: end;
  }
</style>
