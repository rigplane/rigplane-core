<!-- The station supplies one preferred path per discovered IQ device. -->
<script lang="ts">
  import { untrack } from 'svelte';
  import { fetchIqDevices, selectIqDevice, type IqDeviceChoice } from '$lib/transport/http-client';
  import { scopeSourceLabel, type ScopeSourceId } from './ScopeSourceBadge.svelte';

  interface Props {
    sources: readonly ScopeSourceId[];
    active: ScopeSourceId | null;
    deviceSelection?: boolean;
    deviceId?: string | null;
    activeSampleRateHz?: number;
  }
  let { sources, active, deviceSelection = false, deviceId = null, activeSampleRateHz }: Props = $props();
  let devices = $state<IqDeviceChoice[] | null>(null);
  let pending = $state(false);
  let error = $state('');
  let discoveryMessage = $state('');
  let refreshedFor = $state<string | null>(null);
  let choice = $derived(devices?.find(device => device.id === deviceId));
  let selected = $derived(choice?.id ?? '');

  $effect(() => {
    if (!deviceSelection || pending || !deviceId || devices === null
      || choice !== undefined || refreshedFor === deviceId) return;
    refreshedFor = deviceId;
    void untrack(discover);
  });

  async function discover() {
    pending = true;
    error = '';
    discoveryMessage = '';
    try {
      const inventory = await fetchIqDevices();
      devices = inventory.devices;
      discoveryMessage = inventory.message ?? '';
    } catch (cause) {
      devices = null;
      error = cause instanceof Error ? cause.message : 'Could not discover IQ devices.';
    } finally {
      pending = false;
    }
  }

  async function select(id: string) {
    pending = true;
    error = '';
    try {
      await selectIqDevice(id);
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Could not select the IQ device.';
    } finally {
      pending = false;
    }
  }

  let shown = $derived(sources.length > 1 ? sources : []);
</script>

{#if shown.length > 0}
  <span
    class="scope-source-selector"
    data-testid="scope-source-selector"
    role="status"
    aria-label="Scope sources: {shown.map((source) =>
      `${scopeSourceLabel(source)}${source === active ? ' (active)' : ''}`).join(', ')}"
    title="Scope sources ({shown.map((source) =>
      `${scopeSourceLabel(source)}${source === active ? ' (active)' : ''}`).join(', ')})"
  >
    {#each shown as source (source)}
      <span
        class="scope-source-key"
        data-source={source}
        data-active={source === active}
        aria-current={source === active ? 'true' : undefined}
      >{scopeSourceLabel(source)}</span>
    {/each}
  </span>
{/if}{#if deviceSelection}
  <button type="button" onclick={discover} disabled={pending}>IQ devices</button>
  {#if devices?.length}
    <select aria-label="IQ device" value={selected} disabled={pending}
      onchange={event => {
        const id = event.currentTarget.value;
        event.currentTarget.value = selected;
        if (id !== selected) void select(id);
      }}>
      <option value="" disabled>Choose an IQ device</option>
      {#each devices as device (device.id)}
        {@const rate = device.id === deviceId ? activeSampleRateHz ?? device.sampleRateHz : device.sampleRateHz}
        <option value={device.id} disabled={device.busy}>
          {device.label}{rate ? ` · ${rate.toLocaleString()} Hz` : ''}{device.busy ? ' · Busy' : ''}
        </option>
      {/each}
    </select>
    {#if choice}<span role="status">{choice.reason}</span>{/if}
  {:else if devices && !discoveryMessage}
    <span role="status">No IQ devices found</span>
  {/if}
  {#if discoveryMessage}<span role="status">{discoveryMessage}</span>{/if}
  {#if error}<span role="status">{error}</span>{/if}
{/if}

<style>
  .scope-source-selector {
    display: inline-flex;
    align-items: center;
    gap: 2px;
    white-space: nowrap;
  }

  .scope-source-key {
    display: inline-flex;
    padding: 1px 5px;
    border: 1px solid transparent;
    border-radius: 3px;
    font-size: 10px;
    font-weight: 600;
    letter-spacing: 0.05em;
    color: var(--v2-text-dim, var(--text-muted, #888));
  }

  .scope-source-key[data-active='true'] {
    color: var(--text);
    border-color: var(--panel-border);
    background: rgba(255, 255, 255, 0.06);
  }
</style>
