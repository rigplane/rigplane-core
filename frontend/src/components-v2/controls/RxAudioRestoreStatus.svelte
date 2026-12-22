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

  function cancelRequest(): void {
    const previous = request;
    request = null;
    previous?.abort();
  }

  $effect(() => {
    if (failure?.code !== 'core_rx_restore_failed') {
      cancelRequest();
      pending = false;
      refusal = null;
    }
  });
  onDestroy(cancelRequest);

  function retry(): void {
    if (pending) return;
    const current = new AbortController();
    request = current;
    pending = true;
    refusal = null;

    function finish(result: RetryRefusal): void {
      if (request !== current) return;
      refusal = result;
      request = null;
      pending = false;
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
    <span data-testid="rx-audio-restore-message">{t('core.statusbar.audio.restoreFailed')}</span>
    <button type="button" disabled={pending} onclick={retry}>{t('core.statusbar.audio.retry')}</button>
    {#if refusal === 'failed'}
      <span>{t('core.statusbar.audio.retryFailed')}</span>
    {:else if refusal?.reason === 'unsupported'}
      <span>{t('core.statusbar.audio.retryUnsupported')}</span>
    {:else if refusal?.reason === 'not_applicable'}
      <span>{t('core.statusbar.audio.retryNotApplicable')}</span>
    {:else if refusal?.reason === 'transmitting'}
      <span>{t('core.statusbar.audio.retryTransmitting')}</span>
    {:else if refusal}
      <span>{t('core.statusbar.audio.retryRefused')}</span>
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

  button:disabled {
    opacity: 0.6;
    cursor: wait;
  }

  .block {
    box-sizing: border-box;
    display: flex;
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
