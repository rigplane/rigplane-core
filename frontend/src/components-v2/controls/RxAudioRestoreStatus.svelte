<script lang="ts">
  import { t } from '$lib/i18n';
  import { onDestroy } from 'svelte';
  import { getAudioRetryHandler } from '$lib/runtime/adapters/audio-retry-adapter';
  import { isRxRestoring } from '$lib/stores/rx-silence.svelte';
  import type { AudioReceiveFailurePublic } from '$lib/types/state';

  let { failure, block = false }: {
    failure?: AudioReceiveFailurePublic | null;
    block?: boolean;
  } = $props();

  // MOR-6056: Core reports `recovering` on the audio_session event while it
  // rebuilds silent receive audio (up to ~30 s). One plain line, no action —
  // the user has nothing to do. The failure below wins when both apply.
  let restoring = $derived(isRxRestoring());
  let pending = $state(false);
  const retryAudio = getAudioRetryHandler();
  type RetryRefusal = Extract<Awaited<ReturnType<typeof retryAudio>>, { accepted: false }> | 'failed' | null;
  let refusal = $state<RetryRefusal>(null);
  let request: AbortController | null = null;
  // MOR-6056 web part: a refusal goes away by itself — 5 s after it
  // appeared the original message with Retry comes back (phone and desktop
  // alike). A new press re-arms the clock, a new state (audio back,
  // restoring, link lost) wins at once via the reset effect below.
  let refusalTimer: ReturnType<typeof setTimeout> | null = null;

  function clearRefusalTimer(): void {
    if (refusalTimer !== null) {
      clearTimeout(refusalTimer);
      refusalTimer = null;
    }
  }

  function cancelRequest(): void {
    const previous = request;
    request = null;
    previous?.abort();
  }

  $effect(() => {
    if (failure?.code !== 'core_rx_restore_failed') {
      cancelRequest();
      clearRefusalTimer();
      pending = false;
      refusal = null;
    }
  });
  onDestroy(() => { cancelRequest(); clearRefusalTimer(); });

  function retry(): void {
    if (pending) return;
    const current = new AbortController();
    request = current;
    pending = true;
    refusal = null;
    clearRefusalTimer();

    function finish(result: RetryRefusal): void {
      if (request !== current) return;
      refusal = result;
      request = null;
      pending = false;
      if (result !== null) {
        clearRefusalTimer();
        refusalTimer = setTimeout(() => {
          refusalTimer = null;
          refusal = null;
        }, 5_000);
      }
    }

    try {
      void retryAudio(current.signal).then(
        (result) => finish(result.accepted ? null : result),
        () => finish('failed'),
      );
    } catch {
      finish('failed');
    }
  }
</script>

{#if failure?.code === 'core_rx_restore_failed'}
  <span class="restore-status" class:block role="status" data-testid="rx-audio-restore-failed">
    <!-- MOR-6056: on the phone (block) the refusal text REPLACES the
         message while it is shown — with the button beside them the two
         texts in one column still grew past the room above the panorama's
         resize handle (ru-RU portrait needed 122-141 px of ~108). The
         desktop status bar keeps message and refusal side by side. -->
    {#if !block || refusal === null}
      <span class="message" data-testid="rx-audio-restore-message">{t('core.statusbar.audio.restoreFailed')}</span>
    {/if}
    <!-- MOR-6056 web part: while the answer is out the key is aria-disabled,
         not `disabled` — a disabled button is thrown out of the tab order
         and Chromium blurs it, so a keyboard user lost the focus on every
         press. The `pending` guard in retry() still sends nothing for a
         second press; the look of the disabled state stays. -->
    <button type="button" aria-disabled={pending} onclick={retry}>{t('core.statusbar.audio.retry')}</button>
    {#if refusal === 'failed'}
      <span class="refusal" data-testid="rx-audio-restore-refusal">{t('core.statusbar.audio.retryFailed')}</span>
    {:else if refusal?.reason === 'unsupported'}
      <span class="refusal" data-testid="rx-audio-restore-refusal">{t('core.statusbar.audio.retryUnsupported')}</span>
    {:else if refusal?.reason === 'not_applicable'}
      <span class="refusal" data-testid="rx-audio-restore-refusal">{t('core.statusbar.audio.retryNotApplicable')}</span>
    {:else if refusal?.reason === 'transmitting'}
      <span class="refusal" data-testid="rx-audio-restore-refusal">{t('core.statusbar.audio.retryTransmitting')}</span>
    {:else if refusal}
      <span class="refusal" data-testid="rx-audio-restore-refusal">{t('core.statusbar.audio.retryRefused')}</span>
    {/if}
  </span>
{:else if restoring}
  <span class="restore-status restoring" class:block role="status" data-testid="rx-audio-restoring">
    <span data-testid="rx-audio-restoring-message">{t('core.statusbar.audio.restoring')}</span>
  </span>
{/if}

<style>
  .restore-status {
    display: inline-flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 4px 8px;
  }

  button {
    padding: 2px 8px;
    border: 1px solid currentColor;
    border-radius: 3px;
    background: transparent;
    color: inherit;
    font: inherit;
    cursor: pointer;
  }

  button:disabled,
  button[aria-disabled="true"] {
    opacity: 0.6;
    cursor: wait;
  }

  .block {
    box-sizing: border-box;
    /* MOR-6056: on the phone one text (the message, or the refusal that
       replaces it) stands beside Retry in ONE row that never wraps the
       button under the text: a wrapping text grows the row's height only
       while the button stays put, so the portrait line stays clear of the
       panorama's resize handle. The desktop status bar (no .block) keeps
       its wrapping inline-flex untouched.
       MOR-6056 web part: centred like the link-loss line — in LANDSCAPE
       text and Retry stand together in the middle (text left of Retry),
       and the restoring line is centred in both orientations. Only the
       PORTRAIT failure/refusal line splits (the rule below): text on the
       left, Retry at the right edge. */
    display: flex;
    flex-wrap: nowrap;
    justify-content: center;
    flex-shrink: 0;
    padding: 6px 10px;
    background: #7f1d1d;
    color: #fff;
    font-size: 16px;
    line-height: 1.3;
    text-align: center;
    overflow-wrap: anywhere;
  }

  /* Let the text take the width the button leaves and wrap inside itself;
     the button keeps its size (its touch size is not the lever here). Both
     texts order before the button, so Retry comes AFTER the text in every
     state — before, a refusal (which follows the button in the DOM) drew
     right of the button and dragged Retry to the left edge. The fix is
     `order`, not a DOM move: the button element is never re-created, so a
     held focus survives the message↔refusal swap. */
  .block .message,
  .block .refusal {
    order: 1;
    min-width: 0;
  }

  .block button {
    order: 2;
    flex-shrink: 0;
  }

  /* Portrait only (the .m-layout mount), failure and refusal: the text on
     the left, Retry pinned to the right edge — the text grows to fill the
     middle, so the button's right edge never moves between the message,
     the pending wait, the refusal and the return to the message. The
     restoring line and the landscape mount keep the centred look. */
  :global(.m-layout) .block:not(.restoring) {
    justify-content: flex-start;
    text-align: left;
  }

  :global(.m-layout) .block:not(.restoring) .message,
  :global(.m-layout) .block:not(.restoring) .refusal {
    flex: 1 1 auto;
  }

  /* MOR-6056: restoring is a working state, not a fault — on the phone it
     borrows the neutral input-surface token instead of the failure red. */
  .restoring.block {
    background: var(--v2-bg-input, #1a1a2e);
    color: var(--v2-text-primary, #fff);
  }

  /* MOR-6056: a delayed appearance, not a transition — the restoring line
     becomes visible only after it has been wanted for 1 s, so a sub-second
     recovery never flashes it. animation-delay is not a duration, so the
     global reduced-motion reset (styles/animations.css, which shortens
     durations only) leaves the delay in force there too. `visibility`
     keeps the line's layout space while it is hidden, so the desktop
     status bar does not jiggle when the line appears. */
  .restoring {
    animation: restoring-appear 0s linear 1s both;
  }

  @keyframes restoring-appear {
    from { visibility: hidden; }
    to { visibility: visible; }
  }
</style>
