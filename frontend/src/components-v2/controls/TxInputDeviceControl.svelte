<script lang="ts">
  // MOR-5701: the TX input device picker — the browser audio input a TX
  // capture opens. Hosted beside the TX mic processing switch: TxPanel's
  // levels dialog, the desktop Settings "TX AUDIO" panel and the phone TX
  // settings sheet. The choice is a per-browser preference read at the next
  // capture start.
  import { onMount } from 'svelte';
  import { CAPABILITY_ATTRIBUTE, TRANSMIT_CAPABILITIES } from '$lib/transmit-capabilities';
  import { t } from '$lib/i18n';
  import {
    getTxInputDevice,
    getTxInputDeviceSaveFailed,
    setTxInputDevice,
  } from '$lib/stores/tx-input-device.svelte';

  /** One audio input as the picker lists it. */
  interface InputDevice {
    deviceId: string;
    /** Empty until the browser may use the microphone. */
    label: string;
  }

  /**
   * The browser's device list, or null where this page has none: a page
   * opened over plain HTTP (away from localhost) hides `mediaDevices`
   * entirely (MOR-2845), and there is nothing to pick there.
   */
  function mediaDevices(): MediaDevices | null {
    const media: MediaDevices | undefined = navigator.mediaDevices;
    return typeof media?.enumerateDevices === 'function' ? media : null;
  }

  const canList = mediaDevices() !== null;

  /**
   * MOR-6325 — the desktop Settings dialog shows this control inside its own
   * card: the card heading carries the label, so the fieldset legend would
   * repeat it. Bare keeps the select, its accessible name and every message,
   * and drops only the legend. The phone TX sheet keeps the default.
   */
  let { bare = false }: { bare?: boolean } = $props();
  const labelText = $derived(t('core.txMic.inputDevice.label'));

  let devices = $state<InputDevice[]>([]);
  /** True once the browser answered: a saved device is "not found" only then. */
  let listed = $state(false);
  /** The request behind "Show device names" was refused. */
  let namesRefused = $state(false);
  /** The browser did not give the device list: what is offered is the list it gave last. */
  let listFailed = $state(false);
  /** Identity of the newest enumeration in flight. */
  let refreshRequest = 0;
  const choice = $derived(getTxInputDevice());
  /** The browser's storage refused the choice: it applies to this page only. */
  const saveFailed = $derived(getTxInputDeviceSaveFailed());

  /** The browser hides device names until it may use the microphone. */
  const namesHidden = $derived(devices.some((device) => device.label === ''));
  /** The saved device is unplugged, or its id changed with the microphone permission. */
  const savedNotFound = $derived(
    listed && choice !== null && !devices.some((device) => device.deviceId === choice.deviceId),
  );
  /** The picker's entry for that device: the name it was saved under, else its id. */
  const savedNotFoundLabel = $derived(choice === null ? '' : t('core.txMic.inputDevice.notFound', {
    label: choice.label === '' ? choice.deviceId : choice.label,
  }));

  async function refresh(): Promise<void> {
    const media = mediaDevices();
    if (!media) return;
    // Requests can overlap (the mount and a devicechange): only the latest
    // answer may set the list, or a slow stale one lands on top of it.
    const request = ++refreshRequest;
    let inputs: InputDevice[];
    try {
      inputs = (await media.enumerateDevices())
        .filter((device) => device.kind === 'audioinput')
        .map((device) => ({ deviceId: device.deviceId, label: device.label }));
    } catch {
      // The browser would not say: the list it gave last time stays, and a
      // saved device is not declared missing on that account. The operator
      // is told: a picker that stays without devices, or without names after
      // the microphone was allowed, would read as a browser without any.
      if (request === refreshRequest) listFailed = true;
      return;
    }
    if (request !== refreshRequest) return;
    devices = inputs;
    listed = true;
    listFailed = false;
  }

  /** Ask for the microphone so the browser shows device names, then list again. */
  async function showNames(): Promise<void> {
    const media = mediaDevices();
    if (!media) return;
    try {
      const stream = await media.getUserMedia({ audio: true });
      stream.getTracks().forEach((track) => track.stop());
      namesRefused = false;
    } catch {
      namesRefused = true;
    }
    await refresh();
  }

  /** What the picker calls an input: its name, else the name it was saved under, else a number. */
  function nameOf(device: InputDevice, index: number): string {
    if (device.label !== '') return device.label;
    if (device.deviceId === choice?.deviceId && choice.label !== '') return choice.label;
    return t('core.txMic.inputDevice.unnamed', { index: index + 1 });
  }

  function choose(event: Event): void {
    const deviceId = (event.currentTarget as HTMLSelectElement).value;
    // "System default microphone" is the empty value: back to no choice.
    // That is answered before the device list is searched: until the browser
    // may use the microphone it lists inputs with an empty id as well, and
    // saved as a choice, that id would be asked for on every transmission.
    if (deviceId === '') {
      setTxInputDevice(null);
      return;
    }
    const device = devices.find((entry) => entry.deviceId === deviceId);
    setTxInputDevice(device === undefined ? null : { deviceId: device.deviceId, label: device.label });
  }

  onMount(() => {
    void refresh();
    const media = mediaDevices();
    if (!media) return;
    // A plugged or unplugged device changes the list; the permission behind
    // "Show device names" is followed by its own refresh.
    media.addEventListener('devicechange', refresh);
    return () => media.removeEventListener('devicechange', refresh);
  });
</script>

{#snippet chevron()}
  <svg
    class="tx-input-device-chevron"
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
{/snippet}

{#if canList}
  {#if bare}
    <!-- MOR-6325 bare: the dialog card carries the heading, so the hint comes
         first and the select spans the full row width below it (build point 2).
         The select keeps its native popup and its keyed options, but looks
         like the other selects: the same UiSelect field values and chevron. -->
    <div class="tx-input-device is-bare" role="group" aria-label={labelText}
      data-testid="tx-input-device" {...{ [CAPABILITY_ATTRIBUTE]: TRANSMIT_CAPABILITIES.txMicPath.id }}>
      <p class="tx-input-device-lead">{t('core.txMic.inputDevice.help')}</p>
      <div class="tx-input-device-field">
        <div class="tx-input-device-control">
          <select
            class="ui-focus-ring"
            data-testid="tx-input-device-select"
            aria-label={labelText}
            value={choice?.deviceId ?? ''}
            onchange={choose}
          >
            <option value="">{t('core.txMic.inputDevice.default')}</option>
            <!-- A device the browser cannot yet name is not offered: the operator
                 could not tell it apart, and its id changes once the permission
                 is granted. Keyed by position: until then every input has the same
                 empty id, which is no key (two inputs would be one, and the list
                 would be lost). -->
            {#each devices as device, index (index)}
              <option value={device.deviceId} disabled={device.label === ''}>{nameOf(device, index)}</option>
            {/each}
            {#if choice !== null && savedNotFound}
              <option value={choice.deviceId} disabled>{savedNotFoundLabel}</option>
            {/if}
          </select>
          {@render chevron()}
        </div>
        {#if listFailed}
          <p class="tx-input-device-message" role="alert">{t('core.txMic.inputDevice.listFailed')}</p>
        {/if}
        {#if saveFailed}
          <p class="tx-input-device-message" role="alert">{t('core.txMic.inputDevice.saveFailed')}</p>
        {/if}
        {#if namesHidden}
          <p class="tx-input-device-message">{t('core.txMic.inputDevice.namesHidden')}</p>
          {#if namesRefused}
            <p class="tx-input-device-message" role="alert">{t('core.txMic.inputDevice.namesUnavailable')}</p>
          {/if}
          <button
            type="button"
            class="tx-input-device-names"
            data-testid="tx-input-device-show-names"
            onclick={showNames}
          >{t('core.txMic.inputDevice.showNames')}</button>
        {/if}
      </div>
    </div>
  {:else}
  <fieldset class="tx-input-device" data-testid="tx-input-device" {...{ [CAPABILITY_ATTRIBUTE]: TRANSMIT_CAPABILITIES.txMicPath.id }}>
    <legend>{labelText}</legend>
    <div class="tx-input-device-control">
      <select
        class="tx-input-device-select"
        data-testid="tx-input-device-select"
        aria-label={labelText}
        value={choice?.deviceId ?? ''}
        onchange={choose}
      >
        <option value="">{t('core.txMic.inputDevice.default')}</option>
        <!-- A device the browser cannot yet name is not offered: the operator
             could not tell it apart, and its id changes once the permission
             is granted. Keyed by position: until then every input has the same
             empty id, which is no key (two inputs would be one, and the list
             would be lost). -->
        {#each devices as device, index (index)}
          <option value={device.deviceId} disabled={device.label === ''}>{nameOf(device, index)}</option>
        {/each}
        {#if choice !== null && savedNotFound}
          <option value={choice.deviceId} disabled>{savedNotFoundLabel}</option>
        {/if}
      </select>
      {@render chevron()}
    </div>
    {#if listFailed}
      <p class="tx-input-device-help" role="alert">{t('core.txMic.inputDevice.listFailed')}</p>
    {/if}
    {#if saveFailed}
      <p class="tx-input-device-help" role="alert">{t('core.txMic.inputDevice.saveFailed')}</p>
    {/if}
    {#if namesHidden}
      <p class="tx-input-device-help">{t('core.txMic.inputDevice.namesHidden')}</p>
      {#if namesRefused}
        <p class="tx-input-device-help" role="alert">{t('core.txMic.inputDevice.namesUnavailable')}</p>
      {/if}
      <button
        type="button"
        class="tx-input-device-names"
        data-testid="tx-input-device-show-names"
        onclick={showNames}
      >{t('core.txMic.inputDevice.showNames')}</button>
    {/if}
    <p class="tx-input-device-help">{t('core.txMic.inputDevice.help')}</p>
  </fieldset>
  {/if}
{/if}

<style>
  .tx-input-device {
    /* A fieldset refuses to shrink below its widest option; the narrow TX
       levels dialog must win over a long device name. */
    min-width: 0;
    margin: 8px 0 0;
    padding: 8px 0 0;
    border: 0;
    border-top: 1px solid var(--v2-border);
    color: var(--v2-text-primary, #fff);
    font-size: 12px;
  }
  legend {
    padding: 0;
    margin-bottom: 4px;
    font-size: 11px;
    letter-spacing: 0.08em;
    color: var(--v2-text-dim);
  }
  /* MOR-6325 bare: rows of the dialog card. The hint comes first, the
     select spans the full row width below it (build point 2). The select
     looks like the other selects: the same UiSelect field values, chevron
     and shared .ui-focus-ring frame. The phone sheet keeps the default below. */
  .tx-input-device.is-bare {
    margin: 0;
    padding: 0;
    border: 0;
    color: var(--ui-text);
    font-size: 14px;
  }
  .tx-input-device.is-bare .tx-input-device-lead {
    margin: 0;
    padding: 13px 18px;
    border-top: 1px solid var(--ui-line);
    color: var(--ui-text-soft);
    font-size: 13px;
    line-height: 1.4;
  }
  .tx-input-device.is-bare .tx-input-device-field {
    display: flex;
    flex-direction: column;
    gap: 8px;
    min-width: 0;
    padding: 13px 18px;
    border-top: 1px solid var(--ui-line);
  }
  .tx-input-device .tx-input-device-control {
    position: relative;
    display: flex;
    align-items: center;
  }
  .tx-input-device.is-bare select {
    width: 100%;
    min-width: 0;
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
  .tx-input-device.is-bare select::-ms-expand {
    display: none;
  }
  .tx-input-device .tx-input-device-chevron {
    position: absolute;
    right: 14px;
    top: 50%;
    transform: translateY(-50%);
    width: 10px;
    height: auto;
    color: var(--v2-text-dim);
    pointer-events: none;
  }
  .tx-input-device.is-bare .tx-input-device-chevron {
    color: var(--ui-text-soft);
  }
  .tx-input-device.is-bare .tx-input-device-message {
    margin: 0;
    color: var(--ui-text-soft);
    font-size: 13px;
    line-height: 1.4;
  }
  .tx-input-device.is-bare .tx-input-device-names {
    align-self: flex-start;
    min-height: var(--ui-control-height);
    padding: 6px 13px;
    background: var(--ui-button);
    border: 1px solid var(--ui-edge);
    border-radius: var(--ui-radius);
    color: var(--ui-text);
    font: inherit;
    font-size: 13px;
    font-weight: 550;
    cursor: pointer;
  }
  .tx-input-device.is-bare .tx-input-device-names:hover {
    background: var(--ui-hover);
    border-color: var(--ui-text-soft);
  }
  /* The phone TX sheet keeps its own look. */
  .tx-input-device:not(.is-bare) .tx-input-device-select {
    display: block;
    box-sizing: border-box;
    width: 100%;
    min-width: 0;
    min-height: 32px;
    appearance: none;
    -webkit-appearance: none;
    padding: 4px 8px;
    padding-right: 28px;
    background: var(--v2-bg-input, #1a1a2e);
    border: 1px solid var(--v2-border);
    border-radius: 3px;
    color: var(--v2-text-primary, #fff);
    font: inherit;
    cursor: pointer;
  }
  .tx-input-device:not(.is-bare) .tx-input-device-select:hover {
    border-color: var(--v2-border-lighter, #555);
  }
  .tx-input-device:not(.is-bare) .tx-input-device-select option {
    background: var(--v2-bg-input, #1a1a2e);
    color: var(--v2-text-primary, #fff);
  }
  .tx-input-device-names {
    margin-top: 4px;
    min-height: 32px;
    padding: 4px 10px;
    background: transparent;
    border: 1px solid var(--v2-border);
    border-radius: 3px;
    color: var(--v2-text-primary, #fff);
    font: inherit;
    cursor: pointer;
  }
  .tx-input-device-names:hover {
    border-color: var(--v2-border-lighter, #555);
  }
  .tx-input-device-help {
    margin: 4px 0 0;
    color: var(--v2-text-dim);
    font-size: 11px;
  }
</style>
