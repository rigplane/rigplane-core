<!--
  Semantic memory-channel surface (MOR-2425 phase A).

  Presentation only, same discipline as every other file in this directory:
  holds no radio state and consults no controller. Memory channels are not
  in the MOR-1262 RadioViewModel vocabulary: this surface's local catalogue
  (names, frequency, mode) lives in the browser (`MemoryPanel.svelte`'s own
  docstring), and the radio's own stored channels, when its profile can list
  them (MOR-3627), arrive separately through `radioMemories`. Facts arrive as `toMemoryPanelProps`'s own shape (`activeFreqHz`/
  `activeMode`/`vfoIdentityKnown`) via the `facts` prop, imported as a TYPE
  ONLY from `lib/runtime/props/panel-props.ts` — reusing the one shape
  rather than re-deriving it, with zero runtime dependency on the runtime
  layer (the import is erased at build).

  `onRecall`/`onStore`/`onClear` are the same three-callback shape
  `MemoryPanel.svelte` already wires to `makeMemoryHandlers()`
  (`panel-commands.ts`) — a caller does the same wiring for this surface.
  MOR-6150: `onRecall` refuses synchronously with `false` (nothing was
  sent) or returns the server-reported outcome as a promise; the row
  highlight moves only after that promise resolves accepted — unless a
  later recall was already accepted — and a refusal leaves the previous
  highlight untouched. `groupedMemory` says the radio's memory has more
  than one group, so a Store lands in the group selected on the radio and
  the store confirmation says so.
  `onRename` has no radio-side counterpart: nothing in `panel-commands.ts`
  owns a rename intent, because a channel name is local-only bookkeeping
  the radio never sees. It is an optional notification hook a caller may
  ignore; the rename itself always persists through the shared
  `memory-channels.ts` module below, whether or not a caller passes it.

  WRONG-VFO GUARD, same doctrine as `RitXitScanSurface.svelte`'s header:
  `activeFreqHz`/`activeMode` can be finite/real even while
  `vfoIdentityKnown` is false (a dual-receiver bootstrap epoch can report a
  real MAIN-receiver reading before the radio has confirmed MAIN is really
  the active one) — attributing that reading to "the VFO about to be
  stored" would be dishonest. The active-VFO readout below is gated on
  `facts.vfoIdentityKnown` FIRST, never on `Number.isFinite` alone, and the
  store affordance is refused (no callback fires) under the same gate.
-->
<script module lang="ts">
  import { MAX_MEMORY_CHANNELS, loadMemoryChannels, persistMemoryChannels } from './memory-channels';
  export { MAX_MEMORY_CHANNELS };
  /** MOR-2652: an unread active VFO prints nothing — an unlit slot, never a dash. */
  export const UNKNOWN_TEXT = '';
</script>

<script lang="ts">
  import { formatFrequencyString } from '../components-v2/display/frequency-format';
  import ConfirmDialog from '../components-v2/dialogs/ConfirmDialog.svelte';
  import { t } from '$lib/i18n';
  import type { MemoryPanelProps } from '../lib/runtime/props/panel-props';
  import RadioMemoryList, { type RadioMemoryListProps } from './RadioMemoryList.svelte';

  interface Props {
    facts: MemoryPanelProps;
    /** MOR-6150: `false` = refused to send; a promise = the server's answer. */
    onRecall?: (channel: number) => false | Promise<boolean>;
    onStore?: (channel: number, frequencyHz: number, mode: string) => boolean;
    onClear?: (channel: number) => boolean;
    onRename?: (channel: number, name: string) => void;
    /** The radio's own stored channels (MOR-3627); absent on radios that cannot list them. */
    radioMemories?: RadioMemoryListProps;
    /** MOR-6150: the radio's memory has more than one group (the profile's
     *  `[memory]` section), so a Store lands in the group selected on the
     *  radio — the confirmation then says so. */
    groupedMemory?: boolean;
  }
  let { facts, onRecall, onStore, onClear, onRename, radioMemories, groupedMemory = false }: Props = $props();

  let channels = $state(loadMemoryChannels());
  /** 0: nothing is highlighted until the radio accepts a recall (MOR-6150). */
  let selectedChannel = $state(0);
  let showEmpty = $state(false);
  let editingName = $state<number | null>(null);
  let editNameValue = $state('');
  let confirmClear = $state<number | null>(null);
  let storeTarget = $state<number | null>(null);
  /** MOR-6150: the channel the store confirmation dialog asks about. */
  let confirmStore = $state<number | null>(null);
  /** MOR-6150: every recall click takes the next number; a late outcome
   *  lands only while no later click was already accepted. */
  let recallToken = 0;
  let acceptedToken = 0;

  function findNextEmpty(): number {
    for (let i = 1; i <= MAX_MEMORY_CHANNELS; i++) {
      if (!channels.has(i)) return i;
    }
    return 1;
  }

  function recallChannel(ch: number): void {
    const outcome = onRecall?.(ch);
    // `false`/absent: nothing was sent — the highlight must not move.
    if (!outcome) return;
    // MOR-6150: the highlight follows the server's answer, not the click.
    // A refusal leaves the previous selection untouched; an acceptance moves
    // it unless a later recall was already accepted (the radio is on that
    // one now).
    const token = ++recallToken;
    void outcome.then((accepted) => {
      if (!accepted || token <= acceptedToken) return;
      acceptedToken = token;
      selectedChannel = ch;
    });
  }

  /**
   * MOR-6150: what RigPlane actually read from the radio about channel `ch`
   * — only the radio's own list (MOR-3627), and only when that list is one
   * numbered channel list (a grouped radio's channel number cannot be
   * mapped onto this flat catalogue without guessing a group). The app's
   * own record of what it wrote earlier is NEVER shown here: it is not the
   * radio's content. `null` means "not read" and the dialog says so.
   */
  function radioReadContent(ch: number): string | null {
    if (!radioMemories || radioMemories.status !== 'ready') return null;
    const groups = radioMemories.groups;
    if (!groups || groups.first !== groups.last) return null;
    const entry = radioMemories.entries.find((e) => e.channel === ch && !e.empty);
    if (!entry || typeof entry.frequencyHz !== 'number') return null;
    return [formatFrequencyString(entry.frequencyHz), entry.mode ?? '', entry.name ?? '']
      .filter((part) => part.length > 0)
      .join(' ');
  }

  let confirmStoreDetail = $derived(
    confirmStore === null
      ? null
      : radioReadContent(confirmStore) ?? t('core.memory.storeContentUnknown'),
  );

  /** MOR-6150: a grouped radio stores into the group selected on the radio,
   *  which the channel number alone does not name. */
  let confirmStoreNote = $derived(
    groupedMemory ? t('core.memory.storeInSelectedGroup') : null,
  );

  function openStoreConfirm(ch: number): void {
    // Refusal, not merely a disabled control: an unattributed VFO reading
    // must never reach a store, even if a caller bypasses the disabled
    // button (see the WRONG-VFO GUARD note above).
    if (!facts.vfoIdentityKnown) return;
    confirmStore = ch;
  }

  function confirmStoreDialog(): void {
    const ch = confirmStore;
    confirmStore = null;
    if (ch === null) return;
    storeVfoToChannel(ch);
  }

  function storeVfoToChannel(ch: number): void {
    // Refusal, not merely a disabled control: an unattributed VFO reading
    // must never reach `onStore`, even if a caller bypasses the disabled
    // button (see the WRONG-VFO GUARD note above).
    if (!facts.vfoIdentityKnown) return;
    if (!onStore?.(ch, facts.activeFreqHz, facts.activeMode)) return;
    const updated = new Map(channels);
    updated.set(ch, { freq: facts.activeFreqHz, mode: facts.activeMode, name: channels.get(ch)?.name ?? '' });
    channels = updated;
    persistMemoryChannels(channels);
    storeTarget = null;
  }

  function clearChannel(ch: number): void {
    if (!onClear?.(ch)) return;
    const updated = new Map(channels);
    updated.delete(ch);
    channels = updated;
    persistMemoryChannels(channels);
    confirmClear = null;
  }

  function startEditName(ch: number): void {
    editingName = ch;
    editNameValue = channels.get(ch)?.name ?? '';
  }

  function saveEditName(ch: number): void {
    const entry = channels.get(ch);
    const name = editNameValue.slice(0, 10);
    if (entry) {
      const updated = new Map(channels);
      updated.set(ch, { ...entry, name });
      channels = updated;
      persistMemoryChannels(channels);
      onRename?.(ch, name);
    }
    editingName = null;
  }

  let channelList = $derived(
    Array.from({ length: MAX_MEMORY_CHANNELS }, (_, i) => i + 1)
      .filter((ch) => showEmpty || channels.has(ch)),
  );
  let populatedCount = $derived(channels.size);
  /** WRONG-VFO GUARD (file header) — gated on `vfoIdentityKnown` first, not
   *  on whether the raw fields happen to be finite/non-sentinel. */
  let activeFreqText = $derived(facts.vfoIdentityKnown ? formatFrequencyString(facts.activeFreqHz) : UNKNOWN_TEXT);
  let activeModeText = $derived(facts.vfoIdentityKnown ? facts.activeMode : UNKNOWN_TEXT);
  /** Reserved width of the unread slot: formatted frequency, a space, and the
   *  mode. `MemoryPanelProps` carries neither a mode list nor a frequency
   *  range, so the bound is the widest reading a shipped rig profile can
   *  produce (`rigs/*.toml`, counted 2026-09-26): highest `end_hz` is
   *  IC-9700's 1_300_000_000 (`1300.000.000`, 12), longest `[modes].list`
   *  label is FTX-1's `DATA-FM-N` (9). 12 + 1 + 9 = 22. */
  const ACTIVE_VFO_RESERVE_CH = 22;
</script>

<section class="memory-surface" data-testid="memory-surface" aria-label={t('core.memory.memoryChannelsLabel')}>
  {#if radioMemories}
    <RadioMemoryList {...radioMemories} />
  {/if}
  <div class="memory-toolbar">
    <label class="show-empty">
      <input type="checkbox" bind:checked={showEmpty} />
      <span>{t('core.memory.showAll')}</span>
    </label>
    <span class="channel-count" data-testid="memory-count">{populatedCount}/{MAX_MEMORY_CHANNELS}</span>
    <span
      class="active-vfo" data-testid="memory-active-vfo" data-observed={facts.vfoIdentityKnown}
      style:--memory-active-vfo-width="{ACTIVE_VFO_RESERVE_CH}ch"
    >
      {activeFreqText} {activeModeText}
    </span>
    <button
      type="button"
      class="store-btn"
      data-testid="memory-store-toggle"
      disabled={!facts.vfoIdentityKnown}
      data-disabled-reason={!facts.vfoIdentityKnown ? 'vfo-identity-unknown' : undefined}
      onclick={() => { storeTarget = storeTarget === null ? findNextEmpty() : null; }}
    >
      {t('core.memory.store')}
    </button>
  </div>

  {#if storeTarget !== null}
    <div class="store-bar">
      <label class="store-label">
        {t('core.memory.storeToChannel')}
        <input type="number" class="store-input" min="1" max={MAX_MEMORY_CHANNELS} bind:value={storeTarget} />
      </label>
      <button
        type="button" class="action-btn store-confirm" data-testid="memory-store-confirm"
        disabled={!facts.vfoIdentityKnown}
        data-disabled-reason={!facts.vfoIdentityKnown ? 'vfo-identity-unknown' : undefined}
        onclick={() => openStoreConfirm(storeTarget!)}
      >
        {t('core.memory.store')}
      </button>
      <button type="button" class="action-btn cancel-btn" onclick={() => (storeTarget = null)}>{t('common.action.cancel')}</button>
    </div>
  {/if}

  <!-- MOR-6150: every store confirms first — Cancel sends nothing; on a
       radio with memory groups it also says which group the store lands in. -->
  <ConfirmDialog
    open={confirmStore !== null}
    message={t('core.memory.replaceChannel', { channel: String(confirmStore ?? 0).padStart(2, '0') })}
    detail={confirmStoreDetail}
    note={confirmStoreNote}
    confirmLabel={t('core.memory.store')}
    cancelLabel={t('common.action.cancel')}
    onConfirm={confirmStoreDialog}
    onCancel={() => { confirmStore = null; }}
  />

  <div class="channel-list" role="list">
    {#each channelList as ch (ch)}
      {@const entry = channels.get(ch)}
      <div
        class="channel-row" class:selected={ch === selectedChannel}
        role="listitem" data-channel={ch} data-testid={`memory-channel-${ch}`}
      >
        <span class="ch-number">{String(ch).padStart(2, '0')}</span>

        {#if entry}
          <span class="ch-freq" data-testid={`memory-channel-${ch}-freq`}>{formatFrequencyString(entry.freq)}</span>
          <span class="ch-mode">{entry.mode}</span>

          {#if editingName === ch}
            <input
              type="text" class="ch-name-input" maxlength="10" bind:value={editNameValue}
              data-testid={`memory-channel-${ch}-name-input`}
              onkeydown={(e) => { if (e.key === 'Enter') saveEditName(ch); if (e.key === 'Escape') editingName = null; }}
              onblur={() => saveEditName(ch)}
            />
          {:else}
            <button
              type="button" class="ch-name" title={t('core.memory.clickToEditName')}
              data-testid={`memory-channel-${ch}-name`}
              onclick={() => startEditName(ch)}
            >
              {entry.name}
            </button>
          {/if}

          <div class="ch-actions">
            <button
              type="button" class="action-btn recall-btn" title={t('core.memory.recallToVfo')}
              data-testid={`memory-channel-${ch}-recall`}
              disabled={!facts.vfoIdentityKnown}
              data-disabled-reason={!facts.vfoIdentityKnown ? 'vfo-identity-unknown' : undefined}
              onclick={() => recallChannel(ch)}
            >
              {t('core.memory.recall')}
            </button>

            {#if confirmClear === ch}
              <button type="button" class="action-btn clear-confirm" onclick={() => clearChannel(ch)}>{t('common.action.yes')}</button>
              <button type="button" class="action-btn cancel-btn" onclick={() => (confirmClear = null)}>{t('common.action.no')}</button>
            {:else}
              <button
                type="button" class="action-btn clear-btn" title={t('core.memory.clearChannel')}
                data-testid={`memory-channel-${ch}-clear`}
                onclick={() => (confirmClear = ch)}
              >
                {t('core.memory.clear')}
              </button>
            {/if}
          </div>
        {:else}
          <!-- MOR-6150: a channel the app has no record of is UNKNOWN, not
               empty — the radio may hold something there (some radios cannot
               be read at all). It never takes the empty-row treatment: no
               dimming, no "empty" wording, one explicit unknown marker. -->
          <span class="ch-unknown" data-observed="false">{t('core.memory.channelContentUnknown')}</span>
          <div class="ch-actions">
            <button
              type="button" class="action-btn store-btn-inline" title={t('core.memory.storeToChannelTitle')}
              data-testid={`memory-channel-${ch}-store`}
              disabled={!facts.vfoIdentityKnown}
              data-disabled-reason={!facts.vfoIdentityKnown ? 'vfo-identity-unknown' : undefined}
              onclick={() => openStoreConfirm(ch)}
            >
              {t('core.memory.store')}
            </button>
          </div>
        {/if}
      </div>
    {/each}
  </div>
</section>

<style>
  /* Structure only — a design language owns colour (MOR-977, forced-colors).
     The one painted state is the recalled row's selected look (below), the
     other memory list's own. */
  .memory-surface { display: flex; flex-direction: column; gap: 0.25rem; }
  .memory-toolbar { display: flex; align-items: center; gap: 0.5rem; }
  .active-vfo {
    display: inline-block;
    min-width: var(--memory-active-vfo-width, 22ch);
    font-variant-numeric: tabular-nums;
  }
  .channel-count { margin-left: auto; }
  .channel-list { display: flex; flex-direction: column; }
  /* MOR-6150: every row keeps 4px of left room, so the selected bar replaces
     part of it without moving the row's content. */
  .channel-row { display: flex; align-items: center; gap: 0.375rem; padding-left: 4px; }
  /* MOR-6150: the recalled row takes the selected look of the other memory
     list (`MemoryPanel.svelte`) — its own declarations, no new colour. */
  .channel-row.selected { background: rgba(0, 212, 255, 0.08); border-left: 2px solid var(--v2-accent-cyan, #00d4ff); padding-left: 2px; }
  .ch-actions { display: flex; gap: 0.1875rem; margin-left: auto; }
  /* MOR-6150: the unknown marker takes the value cells' shared flex slot,
     so an unknown row keeps the populated row's geometry. */
  .ch-unknown { flex: 1 1 auto; min-width: 0; }
  [data-observed='false'] { font-style: italic; }
  button:disabled, input:disabled { cursor: not-allowed; }
</style>
