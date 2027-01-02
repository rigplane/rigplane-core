<script lang="ts">
  import { onDestroy } from 'svelte';
  import {
    normalizeKeyboardConfig,
    resolveAction,
    resolveSequenceContinuation,
    resolveSequenceStarts,
    shouldIgnoreEvent,
    focusedElementOwnsArrowKey,
    isDigitKey,
    isFrequencyDisplayFocused,
    formatShortcut,
    ALT_HINTS_DELAY_MS,
    FREQUENCY_DIGIT_EVENT,
    type FrequencyDigitEvent,
    type KeyboardActionConfig,
    type KeyboardBindingConfig,
    type KeyboardConfig,
  } from './keyboard-map';

  interface Props {
    config?: KeyboardConfig | null;
    onAction?: (action: KeyboardActionConfig) => void;
    enabled?: boolean;
  }

  let {
    config = null,
    onAction = () => {},
    enabled = true,
  }: Props = $props();

  let keyboardConfig = $derived(normalizeKeyboardConfig(config));
  let pendingSequences = $state<KeyboardBindingConfig[]>([]);
  let leaderLabel = $state<string | null>(null);
  let helpOpen = $state(false);
  let leaderTimer: ReturnType<typeof setTimeout> | null = null;
  let altHintTimer: ReturnType<typeof setTimeout> | null = null;
  let altHoldBlocked = false;

  function groupBindings(bindings: KeyboardBindingConfig[]): Array<[string, KeyboardBindingConfig[]]> {
    const groups = new Map<string, KeyboardBindingConfig[]>();
    for (const binding of bindings) {
      const section = binding.section || 'General';
      const bucket = groups.get(section) ?? [];
      bucket.push(binding);
      groups.set(section, bucket);
    }
    return [...groups.entries()];
  }

  let groupedBindings = $derived(groupBindings(keyboardConfig.bindings));

  function clearLeaderState(): void {
    pendingSequences = [];
    leaderLabel = null;
    if (leaderTimer) {
      clearTimeout(leaderTimer);
      leaderTimer = null;
    }
  }

  function altHoldActive(): boolean {
    return altHintTimer !== null || document.body.dataset.shortcutHints === 'true' || altHoldBlocked;
  }

  function clearAltHold(): void {
    if (altHintTimer !== null) {
      clearTimeout(altHintTimer);
      altHintTimer = null;
    }
    delete document.body.dataset.shortcutHints;
    altHoldBlocked = false;
  }

  function suppressAltHold(): void {
    clearAltHold();
    altHoldBlocked = true;
  }

  function dispatch(action: KeyboardActionConfig): void {
    if (frequencyActionBlocked(action)) return;
    if (action.action === 'toggle_help') {
      helpOpen = !helpOpen;
      return;
    }
    onAction(action);
  }

  function inertFrequencyReadout(): boolean {
    const focused = document.activeElement;
    const readout = focused?.closest('[data-vfo-freq]');
    return !!readout && (readout.getAttribute('data-freq-tunable') === 'false'
      || focused?.closest('[aria-disabled="true"]') !== null);
  }

  function frequencyActionBlocked(action: KeyboardActionConfig): boolean {
    return inertFrequencyReadout() && (action.action === 'tune' || action.action === 'band_select');
  }

  function handleKeydown(event: KeyboardEvent): void {
    if (!enabled) return;
    // Any keydown other than Alt — including a modifier-only keydown such
    // as the RF chord's Shift — means a chord, and keeps the hints hidden
    // for the rest of that Alt hold.
    if (event.key !== 'Alt' && altHoldActive()) suppressAltHold();
    if (shouldIgnoreEvent(document.activeElement)) return;

    // MOR-2507: a widget that declared data-owns-arrows owns exactly those
    // unmodified arrow keys — the global shortcut must not also fire. A
    // pending leader must be disarmed, like the Tab guard below.
    if (focusedElementOwnsArrowKey(document.activeElement, event)) {
      if (pendingSequences.length) clearLeaderState();
      return;
    }

    // MOR-1444 / MOR-1480 owner ruling A: every rig profile binds "1".."9" to
    // band_select, and a digit typed on ANY VFO frequency display, active
    // receiver or not, must never change the band. MOR-7237: it opens the
    // frequency dialog for that display's own VFO instead; the tile around the
    // readout answers the event. A Ctrl/Cmd/Alt digit is a browser or OS
    // shortcut and stays untouched.
    if (
      isDigitKey(event.key) && !event.ctrlKey && !event.metaKey && !event.altKey
      && isFrequencyDisplayFocused(document.activeElement)
    ) {
      // Text being composed belongs to the input method, not to the radio.
      if (event.isComposing) return;
      // An early return must still disarm a pending leader sequence.
      if (pendingSequences.length) clearLeaderState();
      event.preventDefault();
      if (event.repeat) return;
      const digit: FrequencyDigitEvent = new CustomEvent(FREQUENCY_DIGIT_EVENT, {
        bubbles: true, detail: { digit: event.key },
      });
      document.activeElement?.dispatchEvent(digit);
      return;
    }

    // MOR-1449: Tab is reserved for the browser's native focus traversal and
    // must never be assignable to a shortcut — a rig profile's keyboard
    // config is not trusted to keep it free (rigs/_keyboard-default.toml
    // used to bind it to "swap-vfo"; every rig profile inherits that shared
    // default via rig_loader.py's merge). Bail out before any sequence/
    // binding resolution can call preventDefault() on it. A pending leader
    // sequence must still be disarmed — Tab already didn't preventDefault
    // there pre-fix (resolveSequenceContinuation only matches the recorded
    // second key), but skipping clearLeaderState() would leave the leader
    // pill armed and swallow the NEXT keystroke for up to leaderTimeoutMs.
    if (event.key === 'Tab') {
      if (pendingSequences.length) clearLeaderState();
      return;
    }

    // Hints only for Alt/Option ALONE: a modifier already held when Alt goes
    // down (Shift-first then Option, Ctrl+Alt, Meta+Alt) is a chord, not a
    // hint hold. Auto-repeat of a suppressed hold is covered by
    // `altHoldBlocked` below.
    if (event.key === 'Alt' && keyboardConfig.altHints
      && !event.shiftKey && !event.ctrlKey && !event.metaKey) {
      if (!altHoldBlocked && altHintTimer === null && document.body.dataset.shortcutHints !== 'true') {
        altHintTimer = setTimeout(() => {
          altHintTimer = null;
          document.body.dataset.shortcutHints = 'true';
        }, ALT_HINTS_DELAY_MS);
      }
      return;
    }

    if (pendingSequences.length) {
      const continuation = resolveSequenceContinuation(pendingSequences, event);
      clearLeaderState();
      if (continuation && !(event.repeat && continuation.repeatable === false)) {
        event.preventDefault();
        dispatch(continuation);
      }
      return;
    }

    const sequenceStarts = resolveSequenceStarts(event, keyboardConfig).filter((action) => !frequencyActionBlocked(action));
    if (sequenceStarts.length) {
      event.preventDefault();
      pendingSequences = sequenceStarts;
      leaderLabel = formatShortcut(sequenceStarts[0]);
      leaderTimer = setTimeout(() => {
        clearLeaderState();
      }, keyboardConfig.leaderTimeoutMs);
      return;
    }

    const action = resolveAction(event, keyboardConfig);
    if (!action || (event.repeat && action.repeatable === false)) return;
    event.preventDefault();
    dispatch(action);
  }

  function handleKeyup(event: KeyboardEvent): void {
    if (event.key === 'Alt') {
      clearAltHold();
    }
  }

  function handleVisibilityChange(): void {
    if (document.visibilityState === 'hidden') clearAltHold();
  }

  // MOR-2793: disabling mid-hold must cancel the scheduled hint timer, not
  // leave it armed to paint hints over a disabled keyboard surface.
  $effect(() => {
    if (!enabled) clearAltHold();
  });

  onDestroy(() => {
    clearLeaderState();
    clearAltHold();
  });
</script>

<svelte:window onkeydown={handleKeydown} onkeyup={handleKeyup} onblur={clearAltHold} />
<svelte:document onvisibilitychange={handleVisibilityChange} />

{#if leaderLabel}
  <div class="keyboard-leader-pill" aria-live="polite">
    {leaderLabel}
  </div>
{/if}

{#if helpOpen}
  <div class="keyboard-help-overlay" role="dialog" aria-modal="true" aria-label={keyboardConfig.helpTitle}>
    <button class="keyboard-help-backdrop" type="button" aria-label="Close keyboard help" onclick={() => (helpOpen = false)}></button>
    <div class="keyboard-help-card">
      <div class="keyboard-help-header">
        <div>
          <div class="keyboard-help-title">{keyboardConfig.helpTitle}</div>
          <div class="keyboard-help-subtitle">Hold Alt to reveal inline shortcut hints on controls.</div>
        </div>
        <button class="keyboard-help-close" type="button" onclick={() => (helpOpen = false)}>Close</button>
      </div>
      <div class="keyboard-help-grid">
        {#each groupedBindings as [section, bindings]}
          <section class="keyboard-help-section">
            <h3>{section}</h3>
            <div class="keyboard-help-list">
              {#each bindings as binding}
                <div class="keyboard-help-row">
                  <div class="keyboard-help-action">
                    <span class="keyboard-help-label">{binding.label ?? binding.id}</span>
                    {#if binding.description}
                      <span class="keyboard-help-description">{binding.description}</span>
                    {/if}
                  </div>
                  <kbd>{formatShortcut(binding)}</kbd>
                </div>
              {/each}
            </div>
          </section>
        {/each}
      </div>
    </div>
  </div>
{/if}

<style>
  .keyboard-leader-pill {
    position: fixed;
    top: calc(var(--rp-chrome-top, 0px) + 14px); /* MOR-3845 */
    right: 14px;
    z-index: 1100;
    padding: 8px 12px;
    border-radius: 999px;
    border: 1px solid var(--v2-border-cyan);
    background: var(--v2-overlay-dark);
    color: var(--v2-text-primary);
    font: 600 12px/1.2 'Roboto Mono', monospace;
    box-shadow: var(--v2-shadow-md);
    backdrop-filter: blur(8px);
  }

  .keyboard-help-overlay {
    position: fixed;
    inset: 0;
    top: var(--rp-chrome-top, 0px); /* MOR-3845 */
    z-index: 1200;
    display: grid;
    place-items: center;
  }

  .keyboard-help-backdrop {
    position: absolute;
    inset: 0;
    border: 0;
    background: var(--v2-modal-backdrop);
    backdrop-filter: blur(10px);
  }

  .keyboard-help-card {
    position: relative;
    width: min(1100px, calc(100vw - 32px));
    max-height: calc(100vh - var(--rp-chrome-top, 0px) - 40px);
    overflow: auto;
    border: 1px solid var(--v2-border-soft);
    border-radius: 18px;
    background:
      radial-gradient(circle at top left, var(--v2-modal-glow), transparent 32%),
      linear-gradient(180deg, var(--v2-modal-bg-top), var(--v2-modal-bg-bottom));
    color: var(--v2-text-primary);
    box-shadow: var(--v2-shadow-lg);
  }

  .keyboard-help-header {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 16px;
    padding: 24px 24px 18px;
    border-bottom: 1px solid var(--v2-border-softer);
  }

  .keyboard-help-title {
    font: 700 24px/1.1 'IBM Plex Sans', sans-serif;
    letter-spacing: 0.01em;
  }

  .keyboard-help-subtitle {
    margin-top: 8px;
    color: var(--v2-text-secondary);
    font: 500 13px/1.5 'Roboto Mono', monospace;
  }

  .keyboard-help-close {
    border: 1px solid var(--v2-border-soft);
    border-radius: 999px;
    background: var(--v2-overlay-medium);
    color: var(--v2-text-primary);
    padding: 8px 14px;
    font: 600 12px/1 'Roboto Mono', monospace;
    cursor: pointer;
  }

  .keyboard-help-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
    gap: 16px;
    padding: 20px 24px 24px;
  }

  .keyboard-help-section {
    border: 1px solid var(--v2-border-softer);
    border-radius: 14px;
    background: var(--v2-overlay-light);
    overflow: hidden;
  }

  .keyboard-help-section h3 {
    margin: 0;
    padding: 12px 14px;
    border-bottom: 1px solid var(--v2-border-subtle-soft);
    color: var(--v2-accent-cyan-bright);
    font: 700 12px/1 'Roboto Mono', monospace;
    letter-spacing: 0.08em;
    text-transform: uppercase;
  }

  .keyboard-help-list {
    display: flex;
    flex-direction: column;
  }

  .keyboard-help-row {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 14px;
    padding: 12px 14px;
    border-top: 1px solid var(--v2-modal-section-border);
  }

  .keyboard-help-row:first-child {
    border-top: 0;
  }

  .keyboard-help-action {
    display: flex;
    flex-direction: column;
    gap: 4px;
    min-width: 0;
  }

  .keyboard-help-label {
    font: 600 13px/1.35 'IBM Plex Sans', sans-serif;
    color: var(--v2-text-bright);
  }

  .keyboard-help-description {
    color: var(--v2-text-secondary);
    font: 500 11px/1.45 'Roboto Mono', monospace;
  }

  kbd {
    white-space: nowrap;
    border: 1px solid var(--v2-border-cyan);
    border-bottom-color: var(--v2-modal-key-active-border);
    border-radius: 8px;
    background: var(--v2-overlay-dark);
    color: var(--v2-text-light);
    padding: 6px 9px;
    font: 600 11px/1 'Roboto Mono', monospace;
    box-shadow: inset 0 -1px 0 var(--v2-modal-key-active-glow);
  }

  @media (max-width: 640px) {
    .keyboard-help-header {
      flex-direction: column;
    }

    .keyboard-help-grid {
      grid-template-columns: 1fr;
    }
  }

  :global(body[data-shortcut-hints='true'] [data-shortcut-hint]) {
    position: relative;
  }

  :global(body[data-shortcut-hints='true'] [data-shortcut-hint]::after) {
    content: attr(data-shortcut-hint);
    position: absolute;
    left: 50%;
    bottom: calc(100% + 6px);
    transform: translateX(-50%);
    z-index: 1300;
    padding: 4px 7px;
    border: 1px solid var(--v2-modal-code-border);
    border-radius: 7px;
    background: var(--v2-modal-code-bg);
    color: var(--v2-text-light);
    font: 600 10px/1 'Roboto Mono', monospace;
    white-space: nowrap;
    pointer-events: none;
    box-shadow: 0 8px 20px var(--v2-modal-shadow);
  }
</style>
