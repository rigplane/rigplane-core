<!--
  App-global status host (MOR-1059).

  Owns the operator's global surfaces — feedback (toasts), power/health, and
  the authoritative TX/fault indication — at the App composition root, above
  the presentation boundary. Layouts and skins must not host these: a
  presentation swap replaces the layout subtree, and a global surface mounted
  inside it would be recreated, drop its subscription, or duplicate itself.

  See docs/plans/2026-07-25-ui-composition-architecture-v3.md
  ("render safety/status overlays outside the selected layout").
-->
<script lang="ts">
  import { controlTooltip } from '$lib/i18n/control-tooltip';
  import { CAPABILITY_ATTRIBUTE, TRANSMIT_CAPABILITIES, UNKEY_ATTRIBUTE } from '$lib/transmit-capabilities';
  import { onDestroy } from 'svelte';
  import Toast from './components/shared/Toast.svelte';
  import {
    getHostUi, powerRequestAllowed, publishRadioLinkNotice, type RadioLinkNotice,
  } from '$lib/local-extensions/host-ui';
  import { runtime } from '$lib/runtime';
  import { getManagedAppTxController } from '$lib/runtime/tx-controller/managed-app-host';
  import { createUnkeyPress } from './components-v2/wiring/managed-tx-gesture';
  import { faultMessage, txClaim } from './semantic/rx-tx-surface';
  import { modalDialogOpen } from './components-v2/ui/modal-count.svelte';
  import { t } from '$lib/i18n';

  let {
    showTxIndication = true,
    isMobile = false,
  }: { showTxIndication?: boolean; isMobile?: boolean } = $props();

  // The App-owned TX controller (MOR-1008/MOR-982) is the ONLY legitimate
  // source for this lamp. Radio-state PTT is a command/readback echo that can
  // read RX while the key is still down, so it is never consulted here.
  const tx = getManagedAppTxController();
  let txState = $state.raw(tx.snapshot());
  const stopWatchingTx = tx.subscribe((next) => { txState = next; });
  onDestroy(() => stopWatchingTx());
  // MOR-5766: the stop leaves on the pointer's way down, not on
  // the click — the element may be gone by release. One shared
  // `createUnkeyPress` rule; the button keeps its label, title and focus.
  const unkeyPress = createUnkeyPress({ stop: () => { void tx.forceOff(); } });
  const unkeyButton = unkeyPress.attach;
  onDestroy(() => unkeyPress.destroy());

  // MOR-5433 round 2: the lamp follows the radio's readback, not our
  // command (`txClaim` in `semantic/rx-tx-surface.ts`, the one shared rule).
  // `on-air` alone lights it. `keying` — our key outstanding, readback not
  // on yet, last observation still receive — stays dark: no TX claim.
  // `unconfirmed` (no TX readback declared, or a held key whose readback
  // was lost/expired) keeps the MOR-2671 hollow lamp plus the unconfirmed sentence. `owed`
  // (a release still owed) keeps the legacy fail-closed hollow lamp:
  // unkeying and force-off behave exactly as before.
  let claim = $derived(txClaim(txState));
  let txIndication = $derived(
    claim === 'on-air' || claim === 'owed-on-air' ? 'on' : claim === 'unconfirmed' || claim === 'owed' ? 'uncertain' : null,
  );
  // MOR-1240: while powered off, the overlay's top edge follows the
  // layout's real status bar through CSS alone: StatusBar publishes its
  // bottom edge as a document-level custom property
  // (`--rp-status-bar-bottom`, see StatusBar.svelte) while mounted, and the
  // overlay consumes it with `top: var(--rp-status-bar-bottom, 0px)`. A
  // layout without a bar (phone, dual-receiver-cockpit, flagship-probe)
  // never sets the property, so the fallback keeps the overlay full-screen
  // with no per-layout list here. The host measures nothing: a host-side
  // lookup raced the lazily loaded presentation and missed bar moves that
  // resize nothing (the link-lost row above the bar).

  // MOR-2841 (owner decision 2026-09-28, option (a)): a radio that answers
  // nothing at startup is the powered-off rig, and the server now serves in
  // a radio-not-answering state instead of aborting. The server's own
  // verdict is radioHealth.likelyCause 'radio_powered_off_likely' — held
  // from the gate's silent release until the radio's first observation,
  // whatever the live link state does in between (the watchdog reopens the
  // silent port to 'connected' within seconds, which round 2's
  // radioLink 'reconnecting' condition never saw). The overlay follows
  // that cause, so Power ON stays reachable. On an open link the cause
  // also overrides the last power reading (MOR-5777).
  let radioNotAnswering = $derived(
    runtime.radioHealth?.likelyCause === 'radio_powered_off_likely'
      && (runtime.radioPowerOn !== true || runtime.radioHealth.radioLink === 'connected'),
  );
  // MOR-2876: the server started while the radio's serial port could not be
  // opened ('radio_not_connected'). The same overlay says so, without Power
  // ON: there is no port to send it through.
  let serialDiagnostic = $derived(
    runtime.radioHealth?.likelyCause === 'radio_not_connected'
      ? /^serial_(permission_denied|busy|not_found|timeout|unknown)(?:: (EACCES|EPERM|EBUSY|EAGAIN|ENOENT|ENODEV|ETIMEDOUT))?$/.exec(
          runtime.radioHealth?.lastError ?? '',
        )
      : null,
  );
  let radioNotConnected = $derived(
    runtime.radioHealth?.likelyCause === 'radio_not_connected'
      && (runtime.radioPowerOn !== true || serialDiagnostic !== null),
  );
  const OVERLAYS = {
    not_connected: { state: 'not-connected', label: 'core.overlay.poweredOff.notConnectedLabel' },
    switched_off: { state: 'not-answering', label: 'core.overlay.poweredOff.notAnsweringLabel' },
    powered_off: { state: 'powered-off', label: 'core.overlay.poweredOff.label' },
  } as const satisfies Partial<Record<RadioLinkNotice, { state: string; label: string }>>;
  let overlayNotice = $derived.by((): keyof typeof OVERLAYS | null => {
    if (runtime.radioHealth?.likelyCause === 'operator_disconnected') return null;
    if (radioNotConnected) return 'not_connected';
    if (radioNotAnswering) return 'switched_off';
    return runtime.radioPowerOn === false ? 'powered_off' : null;
  });
  let overlayVisible = $derived(overlayNotice !== null);
  // This App-owned host is the warning and release surface of last resort
  // while the layout's own one cannot serve:
  //  - MOR-5457: the claim is retained through a control-socket gap
  //    (`fresh: false`). It reads the shared claim alone, never the live
  //    capability view (a real socket close clears capabilities, the
  //    mobile UNKEY and the desktop RX/TX surface, and desktop-v2
  //    suppresses this lamp in favour of its own);
  //  - MOR-5777: the overlay below covers the whole layout, its PTT and
  //    UNKEY included, while the control socket is open;
  //  - MOR-6204: a modal dialog (the Memory window) covers the desktop
  //    UNKEY button.
  // Under the overlay even a held key with expired readback needs UNKEY.
  // Under a dialog the outstanding "keying" state counts too: a latch PTT
  // pressed just before the window opened, not yet confirmed by the radio,
  // must still leave an UNKEY above it. A normal transmit with neither
  // adds no button.
  let owedClaim = $derived(claim === 'owed' || claim === 'owed-on-air');
  let retainedClaim = $derived(!txState.fresh && (owedClaim || claim === 'unconfirmed'));
  let modalCoversLayout = $derived(modalDialogOpen());
  let hasUnkey = $derived(
    (retainedClaim && owedClaim)
      || (txIndication !== null && overlayVisible)
      || (modalCoversLayout && (txIndication !== null || claim === 'keying')),
  );
  let showLamp = $derived(txIndication !== null && (showTxIndication || retainedClaim || overlayVisible));

  // MOR-6352: on a narrow phone the centred top stack (lamp, UNKEY,
  // fault badge — all `position: fixed` at the top centre, z-index 10001)
  // covers the right-anchored toast stack (z-index 9999). The host publishes
  // the lower edge of whatever is shown as `--rp-global-tx-bottom` on this
  // wrapper; `display: contents` still passes custom properties to the
  // children, so `Toast.svelte` consumes it in `top` inside one narrow
  // `@media` rule. Pure CSS contract — the host measures nothing (no
  // observer, no readback): each edge is that element's own CSS `top` plus
  // its stacked height from the existing sizes (lamp ~24px: 6px padding +
  // 1px border + the 12px line box; UNKEY ~64px: 30px top + 12px padding +
  // 3px border + the 13px line box; fault ~50px: 28px top + 6px padding +
  // the 11px line box — all rounded up). When both show, the fault
  // badge sits below UNKEY (68px top, edge ~90px), so its words never cover
  // the button. Nothing shown publishes nothing, so the toast fallback keeps
  // today's position.
  let hasFault = $derived(!!(txState.fault || txState.notice));
  let txBottomEdge = $derived(
    hasUnkey
      ? `calc(var(--global-tx-top) + ${hasFault ? 90 : 64}px)`
      : hasFault
        ? 'calc(var(--global-tx-top) + 50px)'
        : showLamp
          ? 'calc(var(--global-tx-top) + 24px)'
          : undefined,
  );

  // The Power ON action exists only where the profile binds a CI-V
  // power-on command (`power_on` in rigs/*.toml, published as
  // capabilities.powerOnCommand). Elsewhere the operator gets the plain
  // "cannot power on from here" sentence instead of a dead button.
  let powerOnCommand = $derived(powerRequestAllowed(true, 'powered-off-overlay'));

  let heldSession = $derived(runtime.connectionWs ? runtime.state?.connection?.session : null);
  let sessionRetrySeconds = $state<number | null>(null);
  $effect(() => {
    const session = heldSession;
    const retry = session?.retryInSeconds;
    if (!session?.busy || typeof retry !== 'number' || !Number.isFinite(retry) || retry < 0) {
      sessionRetrySeconds = null;
      return;
    }
    const deadline = performance.now() + retry * 1000;
    const tick = () => {
      sessionRetrySeconds = Math.max(0, Math.ceil((deadline - performance.now()) / 1000));
    };
    tick();
    const timer = window.setInterval(tick, 250);
    return () => window.clearInterval(timer);
  });

  // MOR-6437: the stop is the server's fact; this page only shows it. A value
  // this page does not know shows nothing.
  let sessionNotice = $derived.by(() => {
    if (sessionRetrySeconds !== null) {
      return {
        notice: 'radio_busy' as const,
        text: t('core.app.radioBusyHold', { seconds: sessionRetrySeconds }),
        action: { label: t('core.app.radioStopTrying'), title: t('core.app.radioStopTryingTooltip'), run: () => runtime.system.disconnectRadio() },
      };
    }
    const tryAgain = () => ({ label: t('core.app.radioTryAgain'), title: t('core.app.radioTryAgainTooltip'), run: () => runtime.system.connectRadio() });
    const stopped = (text: string, action: ReturnType<typeof tryAgain> | null) =>
      ({ notice: 'operator_stop' as const, text, action });
    switch (heldSession?.operatorStop) {
      case 'stopped': return stopped(t('core.app.radioStopped'), tryAgain());
      case 'connecting': return stopped(t('core.app.radioConnecting'), null);
      case 'still_busy': return stopped(t('core.app.radioStillBusy'), tryAgain());
      default: return null;
    }
  });
  let sessionActionPending = $state(false);
  async function runSessionAction(run: () => Promise<void>): Promise<void> {
    if (sessionActionPending) return;
    sessionActionPending = true;
    try { await run(); } finally { sessionActionPending = false; }
  }

  // The extension host learns which of the messages below is on the page, from
  // the values that render them. The overlay covers the page, so it wins.
  $effect(() => publishRadioLinkNotice(overlayNotice ?? sessionNotice?.notice ?? null));
  onDestroy(() => publishRadioLinkNotice(null));

  function handlePowerOn(): void {
    getHostUi()?.setRadioPower(true, 'powered-off-overlay');
  }
</script>

<div class="app-global-host" data-testid="app-global-host" style:--rp-global-tx-bottom={txBottomEdge}>
  <Toast />

  {#if sessionNotice && !overlayVisible}
    {@const action = sessionNotice.action}
    <div class="session-hold-status" data-testid="session-hold-status" role="status">
      <span>{sessionNotice.text}</span>{#if action}<button type="button" title={action.title} onclick={() => runSessionAction(action.run)}>{action.label}</button>{/if}
    </div>
  {/if}

  {#if showLamp}
    <div
      class="global-tx" data-testid="global-tx-indication" data-tx={txIndication} aria-live="assertive"
      aria-label={txIndication === 'uncertain' ? t('core.rxTx.rf.unconfirmed') : undefined}
    >
      <span class="global-tx-lamp" class:hollow={txIndication === 'uncertain'} aria-hidden="true"></span>
      <span>TX</span>
    </div>
  {/if}

  {#if hasUnkey}
    <!-- Unkey is never gated: the release action of last resort.
         MOR-6204 SAFETY: while a modal window (the Memory window's dialog)
         covers the desktop UNKEY button and traps the keyboard, the operator
         must still be able to UNKEY at once. This fixed control sits above
         every dialog backdrop (z-index), is pressed through `use:unkeyButton`
         (the stop leaves on pointerdown, and on keyboard click too), and
         carries `data-tx-force-off` so a modal dialog's key swallow leaves its
         keys — and the Tab cycle into it — alone. It is never a way to KEY. -->
    <button
      {...{ [UNKEY_ATTRIBUTE]: '' }}
      type="button" class="global-tx-unkey" data-testid="global-tx-unkey"
      data-tx-force-off
      aria-label="Unkey transmitter" title={controlTooltip('unkey')}
      use:unkeyButton
    >UNKEY</button>
  {/if}

  {#if txState.fault || txState.notice}
    <!-- MOR-4978 round 4: the badge reads the same operator sentence as the
         TX panel (`faultMessage`) — a named cut in its own words, an unknown
         code in the generic fault text — never the bare wire code. `data-fault`
         stays the machine channel for support. -->
    <div class="global-tx-fault" class:below-unkey={hasUnkey} role="alert" data-testid="global-tx-fault" data-fault={txState.fault ?? txState.notice}>
      {faultMessage(txState)}
    </div>
  {/if}

  {#if overlayNotice}
    {@const overlay = OVERLAYS[overlayNotice]}
    <!-- Not modal while UNKEY shows: a modal dialog hides everything outside
         it from assistive technology, and UNKEY is outside. -->
    <div
      class="power-off-overlay"
      style:top="max(var(--rp-status-bar-bottom, 0px), var(--rp-chrome-top, 0px))"
      role="dialog"
      aria-modal={hasUnkey ? undefined : 'true'}
      data-testid="global-power-off"
      data-state={overlay.state}
      aria-label={t(overlay.label)}
    >
      <div class="power-off-content">
        <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M18.36 6.64a9 9 0 1 1-12.73 0" />
          <line x1="12" y1="2" x2="12" y2="12" />
        </svg>
        <span class="power-off-label">{t(overlay.label)}</span>
        {#if serialDiagnostic}
          <span class="power-off-hint" role="alert">
            {t(`core.overlay.serial.${serialDiagnostic[1]}`)}
            {#if serialDiagnostic[2]} ({serialDiagnostic[2]}){/if}
          </span>
        {/if}
        {#if powerOnCommand && !radioNotConnected}
          <button class="power-on-btn" {...{ [CAPABILITY_ATTRIBUTE]: TRANSMIT_CAPABILITIES.powerOn.id }} title={controlTooltip('powerOn')} onclick={handlePowerOn}>
            {t('core.overlay.poweredOff.powerOnButton')}
          </button>
        {:else if !radioNotConnected}
          <span class="power-off-hint">{t('core.overlay.poweredOff.noRemotePowerOn')}</span>
        {/if}
        {#if isMobile && runtime.connectionWs}
          <!-- The phone has no top bar, so its way out is here: it stops the
               server's radio connection, and this page stays to try again. -->
          <button
            type="button" class="disconnect-btn" title={t('core.statusbar.connection.toggleActive')}
            onclick={() => getHostUi()?.disconnectRadio()}
          >
            {t('core.statusbar.connection.actionDisconnect')}
          </button>
        {/if}
      </div>
    </div>
  {/if}

</div>

<style>
  /* The wrapper is a grouping node only — it must not participate in any
     layout's box model, and must not create a containing block that would
     break `position: fixed` on its children. */
  .app-global-host {
    display: contents;
    /* Where the TX stack (lamp, UNKEY, fault badge) starts. */
    --global-tx-top: var(--rp-chrome-top, 0px); /* MOR-3845 */
  }

  /* MOR-6431: on a phone held sideways the top centre belongs to the bar's
     keys, and the scope's "transmitting" sentence is centred right below
     it. The stack goes under the bar — and under a status line, which the
     bar's published edge includes — at the left, below the frequency. */
  :global(:root:has(.m-landscape)) .app-global-host {
    --global-tx-top: max(var(--rp-chrome-top, 0px), var(--m-header-bottom, 0px));
  }

  :global(:root:has(.m-landscape)) .global-tx,
  :global(:root:has(.m-landscape)) .global-tx-unkey,
  :global(:root:has(.m-landscape)) .global-tx-fault {
    left: calc(env(safe-area-inset-left, 0px) + 8px);
    transform: none;
  }

  .session-hold-status {
    position: fixed;
    top: max(var(--rp-status-bar-bottom, 0px), var(--rp-chrome-top, 0px));
    left: 50%;
    transform: translateX(-50%);
    z-index: 9001;
    box-sizing: border-box;
    max-width: calc(100% - 24px);
    padding: 8px 12px;
    border-radius: 0 0 6px 6px;
    background: #171717;
    color: var(--warning, #f59e0b);
    font-size: 14px;
    text-align: center;
    pointer-events: none;
  }

  .session-hold-status button {
    margin-left: 10px;
    padding: 2px 8px;
    border: 1px solid currentColor;
    border-radius: 3px;
    background: transparent;
    color: inherit;
    font: inherit;
    white-space: nowrap;
    cursor: pointer;
    pointer-events: auto;
  }

  :global(:root:has(.m-landscape)) .session-hold-status {
    top: var(--rp-global-tx-bottom, var(--global-tx-top));
  }

  .global-tx,
  .global-tx-fault {
    position: fixed;
    left: 50%;
    transform: translateX(-50%);
    z-index: 10001;
    pointer-events: none;
    font-family: var(--font-mono, 'Roboto Mono', monospace);
    font-weight: 700;
    letter-spacing: 0.12em;
  }

  .global-tx {
    top: var(--global-tx-top);
    display: flex;
    align-items: center;
    gap: 6px;
    padding: 3px 12px;
    border: 1px solid var(--v2-accent-red, #ef4444);
    border-top: none;
    border-radius: 0 0 6px 6px;
    font-size: 12px;
    color: var(--v2-accent-red, #ef4444);
    background: rgba(0, 0, 0, 0.72);
  }

  .global-tx[data-tx='uncertain'] {
    border-color: var(--warning, #f59e0b);
    color: var(--warning, #f59e0b);
  }

  .global-tx-lamp {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    box-sizing: border-box;
    background: currentColor;
    box-shadow: 0 0 6px currentColor;
  }

  /* MOR-2671: the unconfirmed lamp keeps the warning but is HOLLOW — a border
     ring where confirmed TX is a filled dot. The geometry distinction survives
     forced-colors: a border stays drawn even when backgrounds are suppressed. */
  .global-tx-lamp.hollow {
    background: transparent;
    border: 2px solid currentColor;
    box-shadow: none;
  }

  /* The slot is reserved at the widest text this lamp row can show (`TX`),
     so a transition between the two states never moves the centred badge. */
  .global-tx > span:last-child { min-inline-size: 2ch; }

  .global-tx-unkey {
    position: fixed;
    top: calc(var(--global-tx-top) + 30px);
    left: 50%;
    transform: translateX(-50%);
    z-index: 10001;
    padding: 6px 18px;
    border: 1.5px solid var(--v2-accent-red, #ef4444);
    border-radius: 6px;
    font-family: var(--font-mono, 'Roboto Mono', monospace);
    font-size: 13px;
    font-weight: 700;
    letter-spacing: 0.1em;
    color: #fff;
    background: rgba(185, 28, 28, 0.9);
    cursor: pointer;
  }

  .global-tx-fault {
    top: calc(var(--global-tx-top) + 28px);
    padding: 3px 12px;
    border-radius: 4px;
    font-size: 11px;
    color: #fff;
    background: var(--danger, #b91c1c);
  }

  .global-tx-fault.below-unkey { top: calc(var(--global-tx-top) + 68px); }

  /* `inset: 0` keeps the overlay full-screen; the inline `top` (the only
     MOR-1240 edge) starts it below a mounted status bar via the
     document-level `--rp-status-bar-bottom` StatusBar publishes, and never
     above the reserved top chrome strip (MOR-3845 `--rp-chrome-top`). */
  .power-off-overlay {
    position: fixed;
    inset: 0;
    z-index: 9000;
    display: flex;
    align-items: center;
    justify-content: center;
    background: rgba(0, 0, 0, 0.85);
    backdrop-filter: blur(6px);
  }

  .power-off-content {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 12px;
    box-sizing: border-box;
    max-width: 100%;
    /* MOR-2997: the phone's usual overlay side inset, reused from
       MobileRadioLayout's .m-mod-input-warning — a wrapped label line never
       touches the screen edge. The desktop single line is unaffected. */
    padding-left: max(12px, env(safe-area-inset-left, 0px));
    padding-right: max(12px, env(safe-area-inset-right, 0px));
    /* MOR-6393: the backdrop below is always dark, so words and the icon
       stay light in every theme (unchanged in dark themes). */
    color: light-dark(#fff, var(--v2-text-dim, #888));
  }

  .power-off-label {
    font-family: var(--font-mono, 'Roboto Mono', monospace);
    font-size: 16px;
    font-weight: 700;
    letter-spacing: 0.1em;
    text-align: center;
    /* MOR-6393: the backdrop below is always dark (unchanged in dark themes). */
    color: light-dark(#fff, var(--v2-text-primary, #fff));
  }

  .power-on-btn,
  .disconnect-btn {
    margin-top: 8px;
    padding: 10px 24px;
    font-family: var(--font-mono, 'Roboto Mono', monospace);
    font-size: 14px;
    font-weight: 700;
    letter-spacing: 0.08em;
    color: #fff;
    background: rgba(40, 160, 40, 0.25);
    border: 1.5px solid rgba(40, 160, 40, 0.6);
    border-radius: 6px;
    cursor: pointer;
    transition: background 0.15s, border-color 0.15s;
  }

  .power-on-btn:hover {
    background: rgba(40, 160, 40, 0.4);
    border-color: rgba(40, 160, 40, 0.8);
  }

  .disconnect-btn {
    color: var(--v2-text-primary, #fff);
    background: var(--v2-bg-input, #1a1a2e);
    border-color: var(--v2-border, #2a2a3e);
  }

  .power-off-hint {
    max-width: 32ch;
    font-size: 13px;
    text-align: center;
    /* MOR-6393: the backdrop is always dark (unchanged in dark themes). */
    color: light-dark(#ccc, var(--v2-text-dim, #888));
  }
</style>
