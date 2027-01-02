<script lang="ts">
  import { onMount } from 'svelte';
  import { fly } from 'svelte/transition';
  import { onMessage } from '../../lib/transport/ws-client';
  import { getRadioLinkState } from '$lib/stores/connection.svelte';
  import { makeCommandId } from '../../lib/types/protocol';
  import { t, messageFromReasonCode, type MessageParams } from '$lib/i18n';
  import { digitalVoiceSwitchedOffToast } from '$lib/radio/digital-voice';

  interface ToastItem {
    id: string;
    level: 'info' | 'warning' | 'error';
    /**
     * Stable English fallback. The server is expected to emit `code` for
     * every new toast (RP-ML-005); `message` is preserved as a legacy field
     * for backward compatibility and for entries the frontend creates
     * locally without a reason code.
     */
    message: string;
    /** Optional reason code used for localized resolution. */
    code?: string;
    /** Optional named-placeholder substitutions for the localized message. */
    params?: MessageParams;
  }

  let toasts = $state<ToastItem[]>([]);

  /**
   * Auto-dismiss delay for non-error toasts (info/warning), ms. One knob —
   * do not hardcode per-toast timeouts elsewhere.
   */
  const AUTO_DISMISS_MS = 5_000;

  /**
   * MOR-1489 review R2: sticky errors removed the old 5s TTL, which was
   * also the flood bound. A reconnect-triggered sendQueue flush, a run of
   * acknowledged-then-failed commands, or a control that errors on every
   * click (MOR-1487 class) can each emit many `error` toasts back to back
   * with no dedup. Uncapped, that stacks click-intercepting nodes over the
   * cockpit — on mobile a handful already covers the viewport. Cap how many
   * sticky errors can be visible at once, evicting the oldest first, same
   * spirit as `REFUSAL_NOTICE_DEBOUNCE_MS` guarding the warning path in
   * ws-client.ts.
   */
  const MAX_STICKY_ERRORS = 3;

  function dismiss(id: string) {
    toasts = toasts.filter((t) => t.id !== id);
  }

  /**
   * MOR-6352: params are a flat string/number record (`MessageParams`), so
   * a shallow key-by-key compare is the whole equality — no nesting, no
   * ordering subtlety (`undefined` vs `{}` is a different notice: one
   * carries params, the other does not).
   */
  function sameParams(a?: MessageParams, b?: MessageParams): boolean {
    if (a === b) return true;
    if (a === undefined || b === undefined) return false;
    const keysA = Object.keys(a);
    return keysA.length === Object.keys(b).length && keysA.every((key) => a[key] === b[key]);
  }

  /** MOR-6352: whether two shown notices are the same one (level, code, message and params). */
  function sameNotice(a: ToastItem, b: { level: ToastItem['level']; message: string; code?: string; params?: MessageParams }): boolean {
    return a.level === b.level && a.message === b.message && a.code === b.code && sameParams(a.params, b.params);
  }

  function addToast(
    level: 'info' | 'warning' | 'error',
    message: string,
    code?: string,
    params?: MessageParams,
  ) {
    const id = makeCommandId();
    // MOR-6352: an identical notice (same level, code, message and params)
    // that is still shown is replaced by the new one at the end of the
    // stack, not added a second time — notices never cover PTT or UNKEY, so
    // a repeat must not grow the stack. The new one gets its own id and its
    // own timer: a replaced warning lives its full time from the repeat, and
    // the first one's timer dismisses only the removed id (a no-op).
    const repeat = toasts.findIndex((toast) => sameNotice(toast, { level, message, code, params }));
    toasts = repeat < 0
      ? [...toasts, { id, level, message, code, params }]
      : [...toasts.filter((_, index) => index !== repeat), { id, level, message, code, params }];
    // MOR-1489: error toasts stay on screen until the operator dismisses
    // them (click anywhere on the toast — the existing close affordance).
    // WCAG 2.2.1 (Timing Adjustable) recommends that time-limited messages
    // conveying important information — errors in particular — either not
    // time out or let the user extend/disable the limit; operators on the
    // bench reported error toasts (e.g. a command-failure notification)
    // disappearing before they could read them. Info/warning toasts are
    // transient status updates and keep the timed auto-dismiss.
    if (level !== 'error') {
      setTimeout(() => dismiss(id), AUTO_DISMISS_MS);
      return;
    }
    const errorIds = toasts.filter((toast) => toast.level === 'error').map((toast) => toast.id);
    const overflow = errorIds.length - MAX_STICKY_ERRORS;
    if (overflow > 0) {
      const evictIds = new Set(errorIds.slice(0, overflow));
      toasts = toasts.filter((toast) => !evictIds.has(toast.id));
    }
  }

  /**
   * Display copy for a toast. When the server supplied a `code`, resolve
   * `core.toast.<code>` via the i18n runtime (RP-ML-005 wire schema). When
   * no `code` is present, keep the legacy English `message` verbatim so
   * out-of-tree producers continue to work. `$derived` re-resolves on
   * locale changes.
   *
   * MOR-4602: a non-empty `params.reason` is the English failure cause; the
   * localized catalog line never contains it, so append it after an em dash
   * unless the rendered text already includes it (some templates, e.g.
   * `commandExecutionFailed`, thread `{reason}` into the message itself).
   */
  function renderToast(toast: ToastItem): string {
    const reason = toast.params?.reason;
    const withCause = (text: string): string =>
      typeof reason === 'string' && reason !== '' && !text.includes(reason)
        ? `${text} — ${reason}`
        : text;
    // MOR-7151: `digitalVoiceSwitchedOff` carries a machine `reason` — the
    // surviving reasons (a failing decoder, a receiver not in the RX
    // stream) render as full translated toasts instead of interpolating
    // the raw code. The `reason` param is dropped so it is not appended
    // again below; anything unmapped keeps the generic template.
    if (toast.code === 'digitalVoiceSwitchedOff') {
      const mapped = digitalVoiceSwitchedOffToast(reason);
      if (mapped !== null) {
        const params = { ...(toast.params ?? {}) };
        delete params.reason;
        return messageFromReasonCode(mapped, params);
      }
    }
    if (toast.code) {
      return withCause(messageFromReasonCode(toast.code, toast.params));
    }
    return withCause(toast.message);
  }

  /**
   * MOR-2241: the server terminates every in-flight command when the radio
   * link drops (`server.py: _on_provider_generation`), each surfacing as a
   * per-command notification with `code: 'commandLinkLost'` (MOR-2847 —
   * classified by the server from the structured fencing outcome, never by
   * reason text). While the link is not connected those failures are CAUSED
   * BY the link loss, and the StatusBar link chip (`getRadioLinkState()`)
   * is the persistent disconnected indicator — a per-command toast for each
   * one is a flood, not information.
   */
  function isLinkLossTermination(code?: string): boolean {
    return code === 'commandLinkLost';
  }

  onMount(() => {
    return onMessage((msg) => {
      if (msg.type === 'notification') {
        const lvl = msg.level === 'warning' || msg.level === 'error' ? msg.level : 'info';
        const code = typeof msg.code === 'string' ? msg.code : undefined;
        const params =
          msg.params && typeof msg.params === 'object'
            ? (msg.params as MessageParams)
            : undefined;
        if (
          lvl === 'error'
          && isLinkLossTermination(code)
          && getRadioLinkState() !== 'connected'
        ) {
          return;
        }
        addToast(
          lvl as 'info' | 'warning' | 'error',
          (msg.message as string) ?? '',
          code,
          params,
        );
      }
    }, (codes) => {
      toasts = toasts.filter((toast) => toast.code === undefined || !codes.includes(toast.code));
    });
  });
</script>

<div class="toast-container" aria-live="polite" aria-label={t('core.toast.notificationsLabel')}>
  {#each toasts as toast (toast.id)}
    <button
      class="toast"
      class:info={toast.level === 'info'}
      class:warning={toast.level === 'warning'}
      class:error={toast.level === 'error'}
      aria-label={t('core.toast.dismiss')}
      title={t('core.toast.dismiss')}
      onclick={() => dismiss(toast.id)}
      in:fly={{ x: 80, duration: 200, opacity: 0 }}
      out:fly={{ x: 80, duration: 150, opacity: 0 }}
    >
      <span class="toast-icon" aria-hidden="true">
        {#if toast.level === 'error'}✕{:else if toast.level === 'warning'}⚠{:else}ℹ{/if}
      </span>
      <span class="toast-msg">{renderToast(toast)}</span>
      <span class="toast-close" aria-hidden="true">×</span>
    </button>
  {/each}
</div>

<style>
  .toast-container {
    position: fixed;
    /* MOR-3845, MOR-6352: the base floor is today's chrome offset, but
       never above the phone header (`--m-header-bottom` exists only while
       a phone header is mounted — the landscape bar or the portrait header
       block — so no media query is needed). */
    top: max(
      calc(var(--rp-chrome-top, 0px) + var(--space-4)),
      calc(var(--m-header-bottom, 0px) + 8px)
    );
    right: var(--space-4);
    z-index: 9999;
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    max-width: 360px;
    pointer-events: none;
  }

  /* MOR-6352: only where the right-anchored stack can reach the
     centred lamp/UNKEY/badge does it start below the lower edge the host
     publishes as `--rp-global-tx-bottom` (absent when nothing is shown, so
     the fallback keeps today's position). 800px is where a 360px toast at
     right 16px starts overlapping the ~52px centred badge. The header
     floor from the base rule still applies here (this rule overrides
     `top`), so it takes the larger of all three. Wide screens,
     the lamp, UNKEY and the badge are untouched; UNKEY keeps its z-index lead. */
  @media (max-width: 800px) {
    .toast-container {
      top: max(
        calc(var(--rp-chrome-top, 0px) + var(--space-4)),
        calc(var(--rp-global-tx-bottom, 0px) + 8px),
        calc(var(--m-header-bottom, 0px) + 8px)
      );
    }
  }

  .toast {
    /* button reset */
    appearance: none;
    -webkit-appearance: none;
    border: none;
    font-family: inherit;
    font-size: inherit;
    text-align: left;
    width: 100%;

    display: flex;
    align-items: flex-start;
    gap: var(--space-2);
    padding: var(--space-3);
    border-radius: var(--radius);
    border-left: 3px solid;
    background: var(--panel-gradient);
    box-shadow: 0 4px 16px rgba(0, 0, 0, 0.4);
    font-size: 0.8125rem;
    font-family: var(--font-sans);
    cursor: pointer;
    pointer-events: all;
    transition: opacity var(--transition-fast);
  }

  .toast:hover {
    opacity: 0.85;
  }

  .toast.info {
    border-color: var(--accent);
  }

  .toast.warning {
    border-color: var(--warning);
  }

  .toast.error {
    border-color: var(--danger);
  }

  .toast-icon {
    flex-shrink: 0;
    font-size: 0.75rem;
    margin-top: 1px;
  }

  .toast.info .toast-icon { color: var(--accent); }
  .toast.warning .toast-icon { color: var(--warning); }
  .toast.error .toast-icon { color: var(--danger); }

  .toast-msg {
    flex: 1;
    line-height: 1.4;
    word-break: break-word;
    color: var(--text);
  }

  .toast-close {
    flex-shrink: 0;
    color: var(--text-muted);
    font-size: 1rem;
    line-height: 1;
    cursor: pointer;
    padding: 0 2px;
    margin-left: var(--space-1);
  }

  .toast-close:hover {
    color: var(--text);
  }

</style>
