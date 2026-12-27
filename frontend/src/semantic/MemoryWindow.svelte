<!--
  The new Memory window (MOR-6203): browse, search, tune. Two places —
  "In radio · <model>" (the radio's own stored channels, read page by page
  through `MemoryBookController`) and "In RigPlane" (the browser catalogue,
  `memory-channels.ts`, same storage key). A click or Enter tunes through the
  callbacks the wiring connects to the existing `makeMemoryHandlers()` /
  `makeVfoHandlers()` intents; the speaker/RX mark follows only the radio's
  observed state, never the row merely clicked.

  Not wired into the app yet (MOR-6204 switches over); the old window stays
  untouched. Presentation and local UI state only — no radio state, no
  transport. Colour comes from the shared `--ui-*` window tokens.
-->
<script module lang="ts">
  import type { MemoryBookController } from '../lib/runtime/memory-list.svelte';
  import type {
    MemoryActionState,
    RadioClearRequest,
    RadioMemoryResult,
    RadioStoreRequest,
  } from '../lib/runtime/commands/panel-commands';
  import type { MemoryChangeDto, SendMemoryChange } from '../lib/types/memory-change';
  import type { MemoryEntryDto } from '../lib/types/memory-list';
  import type { MemoryChannelTag } from '$lib/types/state';

  export interface MemoryWindowRadio {
    /** Radio model for the place tab ("In radio · IC-705"). */
    name: string;
    /** `memory_read`: the radio's channels can be listed. */
    readable: boolean;
    /** Channel bounds when the radio selects by number; null when it cannot. */
    numberSelect: { first: number; last: number } | null;
    book: MemoryBookController;
    /**
     * MOR-6204: false while the connection the book was read on is lost —
     * the rows stay visible but are view-only: a recall could hit a station
     * of the radio now on the wire, which this list no longer describes. A
     * new authority (provider generation / control session) starts a fresh
     * read instead.
     */
    live: boolean;
    /** Recall a listed channel (the existing `onRecallListed`). */
    onTune: (group: number, channel: number) => boolean;
    /** Select a channel by number (the existing `onRecall`). */
    onTuneNumber: (channel: number) => boolean;
    /**
     * MOR-6205: the `memory_write` tag. Store into the radio — without it
     * (the FTX-1 has no channel write) no Store button is offered.
     */
    canStore?: boolean;
    /**
     * MOR-6205: the `memory_clear` tag. Clear a channel — without it (a
     * profile with the legacy clear form) the Clear buttons stay in place,
     * disabled with the Clear-unavailable reason.
     */
    canClear?: boolean;
    /**
     * MOR-6205: store the VFO snapshot into the chosen slot; resolves with
     * the read-back verdict for the window to report and apply to the row.
     */
    onStore?: (request: RadioStoreRequest) => Promise<RadioMemoryResult>;
    /**
     * MOR-6205: read the one chosen slot right before a Store whose state
     * the book does not know (a number-grid channel, or a group or page
     * not read yet). Resolves the entry, or null when the radio cannot
     * report it; rejects when the read itself fails.
     */
    onProbeSlot?: (group: number | null, channel: number) => Promise<MemoryEntryDto | null>;
    /** MOR-6205: clear the chosen slot; resolves like `onStore`. */
    onClear?: (request: RadioClearRequest) => Promise<RadioMemoryResult>;
  }

  export interface MemoryWindowLocal {
    /** Tune the VFO to a local channel (the existing frequency/mode intents). */
    onTune: (frequencyHz: number, mode: string) => boolean;
    /** The radio's modes, offered when a local channel is edited (MOR-6204). */
    modes?: readonly string[];
    /** MOR-6388: message key of why no channel can be tuned now; null = it can. */
    tuneBlockedReason?: string | null;
  }

  export interface MemoryWindowProps {
    /** Null when the connected radio has no memory features at all. */
    radio: MemoryWindowRadio | null;
    /** Shared dispatch authority for the radio place. */
    radioActions?: MemoryActionState;
    local: MemoryWindowLocal;
    /** The observed memory channel (radio place); group null = unreported. */
    rx?: { group: number | null; channel: number } | null;
    /** The observed VFO reading (local place mark), VFO mode only. */
    vfo?: { frequencyHz: number; mode: string } | null;
    /**
     * MOR-6205: the wiring's radio identity (the `memoryRadioKey` it resets
     * the book on). A change under the open window closes the pending Store
     * and Clear dialogs: they belong to the old radio and must never act on
     * the new one.
     */
    radioKey?: string | null;
    /**
     * MOR-6318: the tuning source Core itself commanded last
     * (`state.lastCommandedSource`). `vfo` means a refused Store is not
     * proven to come from memory mode, so the notice does not claim it.
     */
    lastCommandedSource?: string | null;
    /** MOR-5861: the memory channel the radio is on; the header shows it with the way back to the VFO. */
    memoryTag?: MemoryChannelTag | null;
    onClose: () => void;
  }
</script>

<script lang="ts">
  import { flushSync, onDestroy, untrack } from 'svelte';
  import { t } from '$lib/i18n';
  import UiButton from '../components-v2/ui/UiButton.svelte';
  import UiDialog from '../components-v2/ui/UiDialog.svelte';
  import UiSelect, { type UiSelectOption } from '../components-v2/ui/UiSelect.svelte';
  import UiTextField from '../components-v2/ui/UiTextField.svelte';
  import { claimCommandFailure } from '$lib/stores/command-failure-claim';
  import { fieldClaimsEscape } from '../components-v2/ui/dialog-behaviour';
  import {
    damagedMemoryChannels,
    loadMemoryChannels,
    MEMORY_STORAGE_KEY,
    persistMemoryChannels,
    type MemoryEntry,
  } from './memory-channels';
  import MemoryChannelTable from './MemoryChannelTable.svelte';
  import MemoryCsvButtons from './MemoryCsvButtons.svelte';
  import MemoryCsvDialogs from './MemoryCsvDialogs.svelte';
  import MemoryEditDialog from './MemoryEditDialog.svelte';
  import MemoryNumberGrid from './MemoryNumberGrid.svelte';
  import MemoryReturn from './MemoryReturn.svelte';
  import { changeMessage } from './memory-change-text';
  import { LOCAL_EDITABLE, localChangeSender, localEntryDto, localRevision } from './memory-local-change';
  import {
    columnsFor,
    formatFrequencyText,
    groupCounts,
    localRow,
    lowestFreeChannel,
    observedLocalKey,
    observedRadioKey,
    rowFromEntry,
    rowInScope,
    rowMatches,
    sortRows,
    type MemoryColumnId,
    type MemoryRow,
  } from './memory-window-model';
  import { slotStatus } from './memory-list-format';

  let { radio, radioActions, local, rx = null, vfo = null, radioKey = null, lastCommandedSource = null, memoryTag = null, onClose }: MemoryWindowProps = $props();

  type Place = 'radio' | 'local';
  let hasRadioPlace = $derived(radio !== null && (radio.readable || radio.numberSelect !== null));
  // The initial place is chosen at mount; a radio identity change under the
  // open window resets it (the identity effect below).
  let place = $state<Place>(untrack(() => hasRadioPlace) ? 'radio' : 'local');
  let groupFilter = $state<number | 'all'>('all');
  let sort = $state<MemoryColumnId>('number');
  let dir = $state<1 | -1>(1);
  let query = $state('');
  let rootEl: HTMLElement | undefined = $state();

  // MOR-6204: the radio identity can change UNDER the open window — a
  // reconnect to another radio of the same layout rebuilds the place. The
  // chosen place, group filter and search belong to the old identity, so
  // they reset here: a stale group filter would hide the new radio's rows.
  let radioIdentity = $derived(
    radio === null ? 'none'
      : [radio.name, radio.readable, radio.numberSelect?.first ?? '', radio.numberSelect?.last ?? ''].join('|'),
  );
  let lastRadioIdentity = untrack(() => radioIdentity);
  $effect(() => {
    const identity = radioIdentity;
    if (identity === lastRadioIdentity) return;
    lastRadioIdentity = identity;
    place = untrack(() => hasRadioPlace) ? 'radio' : 'local';
    groupFilter = 'all';
    query = '';
    // A pending write belongs to the old identity.
    pendingWrite = null;
    failedNotice = null;
    storeDialog = null;
    retrySlot = null;
    clearDialog = null;
    writeNotice = null;
    tuneNotice = null;
  });

  // MOR-6205: the wiring's identity is finer than the layout above (it
  // carries the provider generation and control-session epoch it resets the
  // book on). A change closes the pending Store and Clear dialogs: the book
  // they picked from is gone, and they must never act on the new radio. A
  // plain reconnect of the same radio changes the key too, so what became of
  // a write already sent stays on screen: the verdict of a failed one, or
  // that the result of one still in flight is not known.
  let lastRadioKey = untrack(() => radioKey);
  $effect(() => {
    const key = radioKey;
    if (key === lastRadioKey) return;
    lastRadioKey = key;
    storeDialog = null;
    clearDialog = null;
    tuneNotice = null;
    untrack(() => {
      const failureShown = failedNotice !== null && writeNotice === failedNotice;
      if (pendingWrite !== null && !failureShown) {
        const { action, slot, group, channel } = pendingWrite;
        showFailure(t(action === 'store'
          ? 'core.memory.window.storeTimedOut' : 'core.memory.window.clearTimedOut', { slot }));
        retrySlot = action === 'store' ? { group, channel } : null;
      } else if (!failureShown) {
        writeNotice = null;
        retrySlot = null;
      }
      pendingWrite = null;
    });
  });

  // The local catalogue lives in the browser under the shared storage key;
  // the window reads and writes it through the one owner module, no second
  // storage. Reactive state: save/edit/delete re-render the rows. NOTHING
  // here is ever sent to the radio — no command, no store, no clear.
  let localChannels = $state(loadMemoryChannels());
  // MOR-3647 / MOR-3649: CSV export of the shown rows, import into this list.
  let csvDialog = $state<'import' | 'export' | null>(null);

  // MOR-6204: the local place's actions. "Save frequency" stores the radio's
  // CURRENT frequency and mode (also while the radio is in memory mode — the
  // wiring's `vfo` prop follows the active receiver, not the tuning source).
  // The deleted channel waits in the footer for one click to take back.
  let nameDialogOpen = $state(false);
  /** Why the name dialog's Save did not go through; the dialog stays open. */
  let nameError = $state<string | null>(null);
  let nameDraft = $state('');
  let lastDeleted = $state<{ channel: number; entry: MemoryEntry } | null>(null);

  /** The current frequency/mode are known — never a fabricated 0 Hz / '',
   *  and never the backend's UNKNOWN stand-in for an unread mode (MOR-6204). */
  let saveFrequencyKnown = $derived(
    vfo !== null && Number.isFinite(vfo.frequencyHz) && vfo.mode !== '' && vfo.mode !== 'UNKNOWN',
  );
  let freeChannel = $derived(lowestFreeChannel(localChannels, damagedMemoryChannels()));
  let canSave = $derived(saveFrequencyKnown && freeChannel !== null);
  /** Why "Save frequency" is unavailable — a floating tooltip, never a block. */
  let saveDisabledReason = $derived(
    saveFrequencyKnown
      ? (freeChannel === null ? t('core.memory.window.saveDisabledFull') : undefined)
      : t('core.memory.window.saveDisabledUnknown'),
  );

  function openSaveDialog(): void {
    if (!canSave || vfo === null) return;
    nameDraft = '';
    nameError = null;
    nameDialogOpen = true;
  }

  // MOR-6204: Edit on a row changes its name, frequency and mode in the same
  // "Edit channel" dialog the radio's own channels use. The last change waits
  // in the footer for one click to take it back.
  const changeLocal = localChangeSender((channels) => {
    localChannels = channels;
    writeNotice = null;
  });
  const sendLocal: SendMemoryChange = async (request) => {
    const answer = await changeLocal(request);
    // The list moved on in another tab: show it as it is now.
    if (answer.outcome === 'changed') localChannels = loadMemoryChannels();
    return answer;
  };
  let localEdit = $state.raw<{ channel: number; entry: MemoryEntry } | null>(null);
  let localUndo = $state.raw<{ channel: number; answer: MemoryChangeDto } | null>(null);

  function openLocalEdit(row: MemoryRow): void {
    const entry = localChannels.get(row.channel);
    if (entry !== undefined) localEdit = { channel: row.channel, entry: { ...entry } };
  }

  function finishLocalEdit(channel: number, answer: MemoryChangeDto): void {
    localEdit = null;
    localUndo = { channel, answer };
    lastDeleted = null; // only the newest change is offered back
  }

  async function undoLocalEdit(): Promise<void> {
    const undo = localUndo;
    if (undo === null || undo.answer.revision === null || undo.answer.keptRevision === null) return;
    const answer = await sendLocal({
      group: 0, channel: undo.channel, expected: undo.answer.revision,
      action: 'restore', revision: undo.answer.keptRevision,
    });
    if (answer.outcome !== 'done') {
      // The offer stays: the notice says why, and another try or a fresh
      // edit can still take the channel back (like the delete undo below).
      writeNotice = changeMessage(answer);
      return;
    }
    localUndo = null;
    writeNotice = t('core.memory.edit.undone', { slot: localSlot(undo.channel) });
    // The Undo button unmounts with the offer — keep the keyboard with the window.
    rootEl?.focus();
  }

  function localSlot(channel: number): string {
    return String(channel).padStart(2, '0');
  }

  // MOR-6318: another tab changed the shared list — show it as it is now, so
  // the rows, the free number and the Save button never act on an old copy.
  function handleStorage(event: StorageEvent): void {
    if (event.key === MEMORY_STORAGE_KEY || event.key === null) localChannels = loadMemoryChannels();
  }

  /** Saves the list; false (and the shown list unchanged) when the browser refused. */
  function saveLocal(next: Map<number, MemoryEntry>): boolean {
    if (!persistMemoryChannels(next)) return false;
    localChannels = next;
    writeNotice = null;
    return true;
  }

  /** The freshly loaded channel is still the one the operator was shown. */
  function sameEntry(shown: MemoryEntry | undefined, fresh: MemoryEntry | undefined): boolean {
    return shown !== undefined && fresh !== undefined && shown.freq === fresh.freq
      && shown.mode === fresh.mode && shown.name === fresh.name;
  }

  function reportLocalChanged(fresh: Map<number, MemoryEntry>): void {
    localChannels = fresh;
    writeNotice = t('core.memory.window.localChanged');
  }

  function closeNameDialog(): void {
    nameDialogOpen = false;
  }

  function confirmNameDialog(): void {
    if (!nameDialogOpen) return;
    const name = nameDraft.trim();
    // MOR-6204: every write applies to the list as it is NOW, freshly
    // loaded through the owner module — a second browser tab may have
    // written the shared key since this window mounted, and writing the
    // mount-time list back whole would erase its entries.
    if (!saveFrequencyKnown || vfo === null) {
      // The radio dropped while the name was typed.
      nameError = t('core.memory.window.saveDisabledUnknown');
      return;
    }
    const next = loadMemoryChannels();
    const channel = lowestFreeChannel(next, damagedMemoryChannels());
    if (channel === null) {
      nameError = t('core.memory.window.saveDisabledFull');
      return;
    }
    // An unnamed channel is named by its frequency — never stored blank.
    next.set(channel, {
      freq: vfo.frequencyHz,
      mode: vfo.mode,
      name: name || formatFrequencyText(vfo.frequencyHz),
    });
    if (!saveLocal(next)) {
      nameError = t('core.memory.window.localSaveFailed');
      return;
    }
    nameDialogOpen = false;
  }

  function deleteLocal(row: MemoryRow): void {
    // Fresh load, same reason as confirmNameDialog (MOR-6204).
    const next = loadMemoryChannels();
    const entry = next.get(row.channel);
    if (entry === undefined || !sameEntry(localChannels.get(row.channel), entry)) {
      reportLocalChanged(next);
      return;
    }
    next.delete(row.channel);
    if (!saveLocal(next)) {
      writeNotice = t('core.memory.window.localSaveFailed');
      return;
    }
    // No confirmation window — one click in the footer takes it back. A new
    // delete replaces the previous undo (only the last one is offered).
    lastDeleted = { channel: row.channel, entry };
    localUndo = null;
  }

  function undoDelete(): void {
    const deleted = lastDeleted;
    if (deleted === null) return;
    // Fresh load, same reason as confirmNameDialog (MOR-6204).
    const next = loadMemoryChannels();
    // The old number wins; a channel saved since took it → the first gap.
    const damaged = damagedMemoryChannels();
    const channel = next.has(deleted.channel) || damaged.has(deleted.channel)
      ? lowestFreeChannel(next, damaged) : deleted.channel;
    if (channel === null) {
      writeNotice = t('core.memory.window.saveDisabledFull');
      return;
    }
    next.set(channel, deleted.entry);
    if (!saveLocal(next)) {
      writeNotice = t('core.memory.window.localSaveFailed');
      return;
    }
    lastDeleted = null;
    // The Undo button unmounts with the offer — keep the keyboard with the window.
    rootEl?.focus();
  }

  /** Enter in the name field confirms; an invalid confirm is simply refused. */
  function handleNameKeydown(event: KeyboardEvent): void {
    if (event.key !== 'Enter' || event.isComposing || event.repeat) return;
    event.preventDefault();
    confirmNameDialog();
  }

  // Start the radio read when the radio place shows a readable book. Closing
  // the window PAUSES the read (handleClose) — the rows stay; a radio or
  // connection change is what drops the book (the wiring resets it there).
  // A REOPENED window re-reads the book from the start, the shown group
  // first — pages read before the close are asked again, so channels stored
  // or cleared on the radio while the window was closed appear — while the
  // shown rows stay until each page replaces them (MOR-6204). Only this
  // mount's first run refreshes: a read finishing under an open window must
  // not loop.
  let mountRefreshPending = true;
  $effect(() => {
    if (place !== 'radio' || !radio?.readable) return;
    const status = radio.book.status;
    if (status === 'idle') radio.book.load();
    else if (mountRefreshPending && (status === 'ready' || status === 'paused')) {
      radio.book.refresh(groupFilter === 'all' ? undefined : groupFilter);
    }
    mountRefreshPending = false;
  });
  onDestroy(() => {
    radio?.book.pause();
    releaseFailureClaim?.();
  });

  let radioRows = $derived(
    radio?.readable
      // MOR-6204: a book whose connection is lost renders view-only rows.
      ? radio.book.entries.map((entry) => rowFromEntry(entry, radio.book.recall && radio.live))
        .filter((row): row is MemoryRow => row !== null)
      : [],
  );
  let localRows = $derived(
    [...localChannels.entries()].map(([channel, entry]) => localRow(channel, entry)),
  );
  let rows = $derived(place === 'radio' ? radioRows : localRows);
  let groups = $derived(place === 'radio' ? (radio?.book.groups ?? null) : null);
  // group_channel and band_channel (IC-9700 style) both carry groups; a
  // channel-addressed radio has none. The group column must show in the
  // "All channels" list — two groups can hold the same channel number.
  let hasGroups = $derived(
    place === 'radio' && radio !== null && radio.book.addressing !== 'channel'
      && groups !== null && groups.last > groups.first,
  );
  let columns = $derived<MemoryColumnId[]>(
    place === 'radio' && radio
      ? columnsFor(radio.book.fields, radio.book.entries, hasGroups)
      : ['number', 'name', 'frequency', 'mode'],
  );
  let counts = $derived(groupCounts(rows));
  /** The radio place as a plain number grid: selects by number, cannot be read. */
  let numberGrid = $derived(place === 'radio' && radio !== null && !radio.readable && radio.numberSelect !== null);
  let book = $derived(place === 'radio' ? radio?.book : undefined);
  let storedTotal = $derived(rows.filter((row) => row.status === 'stored').length);
  let visible = $derived(
    sortRows(
      rows.filter((row) => rowInScope(row, groupFilter, query) && rowMatches(row, query)),
      sort,
      dir,
    ),
  );
  // MOR-6204: after a failed page, an unread group or a search says it could
  // not be read — never "nothing found".
  let failedHere = $derived(
    book !== undefined && book.failedGroups.length > 0
      && ((groupFilter !== 'all' && book.failedGroups.includes(groupFilter)) || query !== ''),
  );
  let shownStored = $derived(visible.filter((row) => row.status === 'stored').length);
  // MOR-6204: ONE "Save frequency" button at a time — the centre one while
  // the local list is empty, the toolbar one otherwise (never two at once).
  let localEmpty = $derived(rows.length === 0 && query === '' && groupFilter === 'all');
  let rxKey = $derived(
    place === 'radio'
      // A group-addressed radio that does not report its group gets no
      // active mark at all (MOR-6204).
      ? observedRadioKey(rx, radioRows, radio !== null && radio.book.addressing !== 'channel')
      : observedLocalKey(vfo, localRows),
  );
  let groupList = $derived(
    hasGroups && groups
      ? Array.from({ length: groups.last - groups.first + 1 }, (_, i) => groups.first + i)
      : [],
  );

  // MOR-6204: nothing fails silently — while the connection the book was
  // read on is lost, the window says so in plain words (whatever the read
  // state is) and every tune control is visibly unavailable, not just inert.
  let lostConnection = $derived(place === 'radio' && radio !== null && !radio.live);
  let radioDisabledReason = $derived(
    lostConnection ? t('core.memory.window.connectionLost')
      : radioActions?.blockedReason ? t(radioActions.blockedReason) : undefined,
  );

  /** MOR-6388: why the shown place cannot tune; every tune path reads this. */
  let tuneBlockedReason = $derived(
    place === 'radio' ? radioDisabledReason
      : local.tuneBlockedReason ? t(local.tuneBlockedReason) : undefined,
  );

  // MOR-6204: a view-only list (a lost connection, or a profile that cannot
  // recall) never pairs "click to tune" with "read only" in the footer —
  // the tune hints only show when a click can actually tune.
  let readOnlyNote = $derived(
    place === 'radio' && radio !== null && book?.status === 'ready' && (!book.recall || !radio.live),
  );
  let tuneHints = $derived(
    tuneBlockedReason === undefined && (place !== 'radio'
      || radio !== null && (book === undefined || book.status !== 'ready' || book.recall)),
  );

  // MOR-6318: on a band-addressed radio (IC-9700) the groups ARE its bands.
  let groupsAreBands = $derived(place === 'radio' && radio?.book.addressing === 'band_channel');
  let groupHeading = $derived(
    groupsAreBands ? t('core.memory.window.column.band') : t('core.memory.window.column.group'),
  );
  let groupsHeading = $derived(groupsAreBands ? t('core.memory.window.bands') : t('core.memory.window.groups'));

  function groupLabel(group: number): string {
    return groupsAreBands
      ? t('core.memory.window.bandLabel', { number: group })
      : t('core.memory.window.groupLabel', { number: group });
  }

  function switchPlace(next: Place): void {
    if (place === next) return;
    place = next;
    groupFilter = 'all';
    query = '';
    storeDialog = null;
    clearDialog = null;
    writeNotice = null;
    tuneNotice = null;
  }

  function handleSort(column: MemoryColumnId): void {
    if (sort === column) {
      dir = dir === 1 ? -1 : 1;
    } else {
      sort = column;
      dir = 1;
    }
  }

  function handleGroupSelect(value: string): void {
    groupFilter = value === 'all' ? 'all' : Number(value);
    // The operator chose a group: read THAT group first (MOR-6204).
    if (groupFilter !== 'all') radio?.book.prioritize(groupFilter);
  }

  /** MOR-6388: why the last tune request sent nothing; null once one is sent. */
  let tuneNotice = $state<string | null>(null);
  $effect(() => {
    void tuneBlockedReason; // the reason came, went or changed: the old notice is out of date
    tuneNotice = null;
  });

  /** Every tune request of the window ends here: sent, or said why not. */
  function requestTune(slot: string, send: () => boolean): boolean {
    const sent = tuneBlockedReason === undefined && send();
    tuneNotice = sent ? null : tuneBlockedReason ?? t('core.memory.window.tuneNotSent', { slot });
    return sent;
  }

  function tune(row: MemoryRow): void {
    if (!row.tunable) return;
    if (place === 'radio') {
      requestTune(slotLabel(row.group, row.channel), () => radio?.onTune(row.group, row.channel) ?? false);
    } else {
      requestTune(slotLabel(null, row.channel),
        () => row.frequencyHz !== null && local.onTune(row.frequencyHz, row.mode));
    }
  }

  function tuneNumber(channel: number): boolean {
    return requestTune(slotLabel(null, channel), () => radio?.onTuneNumber(channel) ?? false);
  }

  // ── MOR-6205: Store into the radio / Clear a channel ──
  // The buttons appear exactly where the server publishes the
  // `memory_write` / `memory_clear` tags — the same set of radios the old
  // window writes. The select carries the group and channel the window
  // shows (never whatever group the radio happens to have selected); an
  // occupied channel asks once before anything is sent, Clear asks once,
  // and the read-back after the write lands reports plainly what happened
  // and updates the row. Where the radio cannot report back, the window
  // says only what was sent.

  let storeReading = $derived(
    radioActions === undefined ? (saveFrequencyKnown ? vfo : null) : radioActions.reading,
  );
  let storeAuthorityReason = $derived(
    radioDisabledReason ?? (storeReading === null ? t('core.memory.window.storeReadingUnknown') : undefined),
  );
  let showStore = $derived(
    place === 'radio' && radio !== null && radio.canStore === true && radio.onStore !== undefined,
  );
  // The Clear buttons keep their places when the radio can Store but not
  // Clear (a profile with the legacy clear form) — disabled with the
  // Clear-unavailable reason, never silently gone. Capabilities only, never
  // a model name. A radio with neither Store nor Clear shows none.
  let showClearPicker = $derived(
    place === 'radio' && radio !== null && numberGrid && radio.onClear !== undefined
      && (radio.canClear === true || radio.canStore === true),
  );
  let showClearRow = $derived(
    place === 'radio' && radio !== null && !numberGrid && radio.onClear !== undefined
      && (radio.canClear === true || radio.canStore === true),
  );
  let clearUnsupported = $derived(
    place === 'radio' && radio !== null && radio.canStore === true && radio.canClear !== true,
  );
  /** While the radio is unavailable, the unavailable reason keeps priority. */
  let clearDisabledReason = $derived(
    radioDisabledReason ?? (clearUnsupported ? t('core.memory.window.clearUnavailable') : undefined),
  );
  /** The channel range the Store picker lists: the book's span on a
   *  readable radio, the profile bounds on the number grid; null while the
   *  book is unread. */
  let storeSpan = $derived(
    place === 'radio' && radio !== null
      ? numberGrid && radio.numberSelect !== null
        ? { first: radio.numberSelect.first, last: radio.numberSelect.last }
        : radio.readable ? radio.book.channels : null
      : null,
  );
  /** The group Store writes to: the window's chosen group, else the first. */
  let storeDefaultGroup = $derived(
    place === 'radio' && radio !== null && !numberGrid && groups !== null
      ? groupFilter === 'all' ? groups.first : groupFilter
      : null,
  );
  let storeDisabledReason = $derived(
    storeAuthorityReason ?? (storeSpan === null || (!numberGrid && storeDefaultGroup === null)
      ? t('core.memory.window.reading') : undefined),
  );

  type StoreConfirm = {
    /** `unknown`: the probe read failed or the radio cannot report the
     *  slot — the question says so honestly (MOR-6205). */
    status: 'stored' | 'unreadable' | 'unknown';
    name: string;
    frequencyHz: number | null;
    mode: string;
  };
  type StoreDialogState = {
    group: number | null;
    channel: number;
    snapshot: { frequencyHz: number; mode: string };
    confirm: StoreConfirm | null;
    previousEntry?: MemoryEntryDto;
  };
  let storeDialog = $state<StoreDialogState | null>(null);

  type ClearDialogState = {
    group: number | null;
    channel: number;
    name: string | null;
    /** The row's record cannot be decoded — the question says so (MOR-6205). */
    unreadable: boolean;
    pick: boolean;
  };
  let clearDialog = $state<ClearDialogState | null>(null);

  /** The last write's plain-words outcome (working, then the verdict). */
  let writeNotice = $state<string | null>(null);
  let writeSequence = 0;
  /** The Store or Clear sent on this connection whose result is not in yet. */
  let pendingWrite: { action: 'store' | 'clear'; slot: string; group: number | null; channel: number } | null = null;
  /** The notice of a write that did not land; compared with the shown one. */
  let failedNotice: string | null = null;

  function showFailure(text: string): void {
    failedNotice = text;
    writeNotice = text;
  }
  /**
   * MOR-6205: the slot of a Store that did not land. The next Store dialog
   * opens on it, so the operator does not pick the group and channel again.
   */
  let retrySlot = $state<{ group: number | null; channel: number } | null>(null);

  /** `Group 0 · 05` on a grouped radio, `05` elsewhere. */
  function slotLabel(group: number | null, channel: number): string {
    const num = String(channel).padStart(2, '0');
    return group !== null && hasGroups ? `${groupLabel(group)} · ${num}` : num;
  }

  /** One picker row per channel: stored shows its name, empty says Empty,
   *  unreadable says Unreadable — and a slot the radio did not report is
   *  the bare number, never a guess about stored or free. */
  function channelOptions(group: number | null, span: { first: number; last: number }): UiSelectOption[] {
    const options: UiSelectOption[] = [];
    for (let channel = span.first; channel <= span.last; channel += 1) {
      const num = String(channel).padStart(2, '0');
      const entry = group === null
        ? undefined
        : radio?.book.entries.find((candidate) => candidate.group === group && candidate.channel === channel);
      if (entry === undefined) {
        options.push({ value: String(channel), label: num });
        continue;
      }
      switch (slotStatus(entry)) {
        case 'stored': {
          const name = entry.name?.trim() !== '' && entry.name !== undefined ? entry.name
            : entry.frequencyHz != null ? formatFrequencyText(entry.frequencyHz) : '';
          options.push({ value: String(channel), label: name !== '' ? `${num} · ${name}` : num });
          break;
        }
        case 'empty':
          options.push({ value: String(channel), label: `${num} · ${t('core.memory.window.channelEmpty')}` });
          break;
        default:
          options.push({ value: String(channel), label: `${num} · ${t('core.memory.window.unreadable')}` });
          break;
      }
    }
    return options;
  }

  /** The suggested channel is a genuinely empty one — a stored or
   *  unreadable slot is never offered as free, and with no empty slot the
   *  first channel (whose question the Store press then asks). */
  function suggestedChannel(group: number | null, span: { first: number; last: number }): number {
    if (group !== null && radio !== null) {
      for (let channel = span.first; channel <= span.last; channel += 1) {
        const entry = radio.book.entries.find(
          (candidate) => candidate.group === group && candidate.channel === channel,
        );
        if (entry !== undefined && slotStatus(entry) === 'empty') return channel;
      }
    }
    return span.first;
  }

  function openStoreDialog(): void {
    if (!showStore || storeDisabledReason || storeReading === null || storeSpan === null) return;
    // A group chosen in the rail since then wins over the kept slot.
    const kept = retrySlot !== null && (groupFilter === 'all' || retrySlot.group === null
      || retrySlot.group === groupFilter) ? retrySlot : null;
    const group = kept !== null ? kept.group : storeDefaultGroup;
    storeDialog = {
      group,
      channel: kept !== null ? kept.channel : suggestedChannel(group, storeSpan),
      snapshot: { ...storeReading },
      confirm: null,
    };
    writeNotice = null;
  }

  function closeStoreDialog(): void {
    storeDialog = null;
  }

  function handleStoreGroup(value: string): void {
    if (storeDialog === null || storeSpan === null) return;
    const group = Number(value);
    storeDialog = {
      ...storeDialog, group, channel: suggestedChannel(group, storeSpan),
      confirm: null, previousEntry: undefined,
    };
  }

  function handleStoreChannel(value: string): void {
    if (storeDialog === null) return;
    storeDialog = { ...storeDialog, channel: Number(value), previousEntry: undefined };
  }

  /** While the one-channel probe runs, the Store button must not send twice. */
  let storeProbing = $state(false);

  /** A question needs a fresh deliberate action: holding Enter on the Store
   *  button must not accept the overwrite — focus lands on Cancel instead.
   *  The Store question arrives while its dialog is already open (no
   *  competing focus), and the Clear question opens its dialog (whose own
   *  opener-focus microtask is already queued): flushing first and queuing
   *  after puts this focus last either way. */
  function focusDialogCancel(testid: 'mw-store-cancel' | 'mw-clear-cancel'): void {
    flushSync();
    queueMicrotask(() => {
      document.querySelector<HTMLElement>(`[data-testid="${testid}"]`)?.focus();
    });
  }

  /** The book's record for the dialog's slot, when it knows one. */
  function bookEntryFor(group: number | null, channel: number) {
    if (group === null || radio === null) return undefined;
    return radio.book.entries.find(
      (candidate) => candidate.group === group && candidate.channel === channel,
    );
  }

  /** Ask the overwrite question from a known record (probe or book): a
   *  stored slot names what it holds, an unreadable one says its content
   *  cannot be read. */
  function askOverwrite(
    dialog: StoreDialogState,
    record: { name?: string | null; frequencyHz?: number | null; mode?: string | null },
    status: 'stored' | 'unreadable',
  ): void {
    storeDialog = {
      ...dialog,
      confirm: {
        status,
        name: record.name?.trim() ? (record.name as string) : '',
        frequencyHz: record.frequencyHz ?? null,
        mode: record.mode ?? '',
      },
    };
    focusDialogCancel('mw-store-cancel');
  }

  /** The Store press: EVERY press reads the chosen channel first (the book
   *  may hold a stale "empty" from before a timed-out read-back) — an
   *  occupied slot asks once, an empty one writes with no question.
   *  When the read fails and the book knows the channel as stored or
   *  unreadable, the question asks with what it knows; otherwise the
   *  honest cannot-tell question. Nothing is written before the answer. */
  async function confirmStoreDialog(): Promise<void> {
    const dialog = storeDialog;
    if (dialog === null || radio === null || storeProbing || storeAuthorityReason) return;
    if (dialog.confirm !== null) {
      void sendStore(dialog);
      return;
    }
    const probe = radio.onProbeSlot;
    if (probe === undefined) {
      confirmFromBookOrSend(dialog);
      return;
    }
    storeProbing = true;
    let probed: MemoryEntryDto | null = null;
    let failed = false;
    try {
      probed = await probe(dialog.group, dialog.channel);
    } catch {
      failed = true;
    }
    storeProbing = false;
    if (storeDialog !== dialog) return; // closed or re-picked while the read ran
    if (storeAuthorityReason !== undefined) {
      // MOR-6318: the radio dropped while the read ran — say why nothing was
      // sent instead of asking a question the transport would refuse later.
      storeDialog = null;
      retrySlot = { group: dialog.group, channel: dialog.channel };
      writeNotice = storeAuthorityReason;
      return;
    }
    if (!failed && probed !== null) {
      const status = slotStatus(probed);
      const checked = { ...dialog, previousEntry: probed };
      if (status === 'empty') {
        void sendStore(checked);
        return;
      }
      askOverwrite(checked, probed, status === 'stored' ? 'stored' : 'unreadable');
      return;
    }
    const known = bookEntryFor(dialog.group, dialog.channel);
    if (known !== undefined) {
      const status = slotStatus(known);
      if (status === 'stored' || status === 'unreadable') {
        askOverwrite(dialog, known, status);
        return;
      }
    }
    storeDialog = { ...dialog, confirm: { status: 'unknown', name: '', frequencyHz: null, mode: '' } };
    focusDialogCancel('mw-store-cancel');
  }

  /** No probe wired (the wiring always wires one): the book is all there
   *  is — a known-occupied slot asks once, anything else writes. */
  function confirmFromBookOrSend(dialog: StoreDialogState): void {
    const entry = bookEntryFor(dialog.group, dialog.channel);
    if (entry !== undefined) {
      if (slotStatus(entry) === 'empty') {
        void sendStore(dialog);
        return;
      }
      askOverwrite(dialog, entry, slotStatus(entry) === 'stored' ? 'stored' : 'unreadable');
      return;
    }
    void sendStore(dialog);
  }

  async function sendStore(dialog: StoreDialogState): Promise<void> {
    const send = radio?.onStore;
    if (send === undefined) return;
    const slot = slotLabel(dialog.group, dialog.channel);
    storeDialog = null;
    writeNotice = t('core.memory.window.writeWorkingStore', { slot });
    await showWriteResult(send({
      group: dialog.group,
      channel: dialog.channel,
      frequencyHz: dialog.snapshot.frequencyHz,
      mode: dialog.snapshot.mode,
      ...(dialog.previousEntry && { previousEntry: dialog.previousEntry }),
    }), slot, 'store', dialog);
  }

  function openClearRow(row: MemoryRow): void {
    if (!showClearRow || radioDisabledReason || clearUnsupported) return;
    clearDialog = {
      group: row.group,
      channel: row.channel,
      name: row.name.trim() !== '' ? row.name : null,
      unreadable: row.status === 'unreadable',
      pick: false,
    };
    writeNotice = null;
    // The dialog itself is the question: it opens on Cancel, so holding
    // Enter never clears without a fresh deliberate action.
    focusDialogCancel('mw-clear-cancel');
  }

  function openClearPicker(): void {
    if (!showClearPicker || radioDisabledReason || clearUnsupported || storeSpan === null) return;
    clearDialog = {
      group: null,
      channel: suggestedChannel(null, storeSpan),
      name: null,
      unreadable: false,
      pick: true,
    };
    writeNotice = null;
    focusDialogCancel('mw-clear-cancel');
  }

  function closeClearDialog(): void {
    clearDialog = null;
  }

  function handleClearChannel(value: string): void {
    if (clearDialog === null) return;
    clearDialog = { ...clearDialog, channel: Number(value) };
  }

  /** Clear asks once: the dialog itself is the question. */
  async function confirmClearDialog(): Promise<void> {
    const dialog = clearDialog;
    const send = radio?.onClear;
    if (dialog === null || send === undefined || radioDisabledReason || clearUnsupported) return;
    const slot = slotLabel(dialog.group, dialog.channel);
    clearDialog = null;
    writeNotice = t('core.memory.window.writeWorkingClear', { slot });
    await showWriteResult(send({ group: dialog.group, channel: dialog.channel }), slot, 'clear', dialog);
  }

  /**
   * MOR-6318: while this window waits for its own write it shows the
   * failure itself, so the general error notice stays away. A closed window
   * (or a newer write) gives the claim back and the general notice appears.
   */
  let releaseFailureClaim: (() => void) | null = null;

  async function showWriteResult(
    pending: Promise<RadioMemoryResult>, slot: string, action: 'store' | 'clear',
    target: { group: number | null; channel: number },
  ): Promise<void> {
    const { group, channel } = target;
    const command = action === 'store' ? 'memory_write' : 'memory_clear';
    // Once this window has said "no answer in time", only the server's own
    // timeout says nothing new; a definite refusal must still be seen.
    let timedOut = false;
    releaseFailureClaim?.();
    const release = claimCommandFailure((failure) =>
      failure.name === command && failure.params.channel === channel
        && (failure.params.group ?? null) === group
        && (!timedOut || failure.code === 'command_timeout'));
    releaseFailureClaim = release;
    const sequence = ++writeSequence;
    pendingWrite = { action, slot, group, channel };
    const key = radioKey;
    const identity = radioIdentity;
    const current = () => sequence === writeSequence && key === radioKey && identity === radioIdentity;
    try {
      const result = await pending;
      timedOut = result.outcome === 'timed-out';
      if (!current()) return;
      applyWriteResult(result, slot, action);
      if (action === 'store') {
        retrySlot = result.outcome === 'stored' || result.outcome === 'sent' ? null : { group, channel };
      }
      if (result.confirmation) {
        const readback = await result.confirmation;
        if (readback && current()) {
          applyWriteResult(readback, slot, action);
          if (action === 'store' && readback.outcome === 'stored') retrySlot = null;
        }
      }
    } finally {
      if (sequence === writeSequence) pendingWrite = null;
      release();
    }
  }

  /** The refusals the command layer already words from the catalogue. */
  const LOCAL_REFUSALS = [
    'core.memory.window.connectionLost',
    'core.memory.window.receiverUnknown',
    'core.memory.window.storeReadingUnknown',
    'core.memory.window.writeStale',
  ] as const;

  /**
   * MOR-6318: a refusal in the user's language. The server's and the
   * transport's own text is English and technical: it goes to the log, the
   * window words the stable error code.
   */
  function refusalText(result: RadioMemoryResult, slot: string, action: 'store' | 'clear'): string {
    const { errorCode, message } = result;
    if (errorCode === undefined && LOCAL_REFUSALS.some((key) => t(key) === message)) return message!;
    console.warn(`[memory] ${action} ${slot} refused (${errorCode ?? 'no code'}): ${message ?? ''}`);
    switch (errorCode) {
      case 'memory_store_refused_restored':
      case 'memory_store_refused':
      case 'memory_store_refused_left_on_target': {
        // Memory mode is the measured cause, but not after Core itself
        // switched the radio to the VFO.
        const refused = lastCommandedSource === 'vfo'
          ? t('core.memory.window.storeRefused') : t('core.memory.window.storeRefusedMemoryMode');
        return errorCode === 'memory_store_refused_left_on_target'
          ? `${refused} ${t('core.memory.window.storeLeftOnTarget', { slot })}` : refused;
      }
      case 'radio_nak':
        return action === 'store'
          ? t('core.memory.window.storeRefused') : t('core.memory.window.clearRefused', { slot });
      case 'unsupported_command':
      case 'memory_write_unverified':
        return t('core.memory.window.writeUnsupported');
      case undefined:
        return t('core.memory.window.writeNotReady', { slot });
      default: {
        if (action === 'clear') return t('core.memory.window.clearFailed', { slot });
        const failed = t('core.memory.window.storeFailed', { slot });
        // A band-addressed radio stores only into the band it is on.
        return groupsAreBands ? `${failed} ${t('core.memory.window.storeOtherBand')}` : failed;
      }
    }
  }

  /** The read-back entry replaces its row (a cleared slot drops it); the
   *  notice says plainly what happened — never silence. On a radio without
   *  a list (the number grid) the entry stays out of the book: the grid is
   *  what it is, and the next Store reads the channel again (MOR-6205). */
  function applyWriteResult(result: RadioMemoryResult, slot: string, action: 'store' | 'clear'): void {
    const entry = result.entry;
    if (entry !== null && radio?.readable === true) {
      const book = radio?.book;
      if (book !== undefined) {
        const key = `${entry.group}/${entry.channel}`;
        const rest = book.entries.filter((candidate) => `${candidate.group}/${candidate.channel}` !== key);
        book.entries = rowFromEntry(entry, book.recall) === null ? rest : [...rest, entry];
      }
    }
    const landed = entry !== null ? slotLabel(entry.group, entry.channel) : slot;
    failedNotice = null;
    switch (result.outcome) {
      case 'stored': writeNotice = t('core.memory.window.storeOk', { slot: landed }); break;
      case 'not-stored': showFailure(t('core.memory.window.storeNotStored', { slot })); break;
      case 'mismatch':
        showFailure(t('core.memory.window.storeMismatch', {
          slot,
          frequency: entry?.frequencyHz != null ? formatFrequencyText(entry.frequencyHz) : '',
          mode: entry?.mode ?? '',
        }));
        break;
      case 'cleared': writeNotice = t('core.memory.window.clearOk', { slot: landed }); break;
      case 'still-stored': showFailure(t('core.memory.window.clearStillStored', { slot })); break;
      case 'unread': showFailure(t('core.memory.window.readBackFailed', { slot })); break;
      case 'sent': writeNotice = t('core.memory.window.writeSent', { slot }); break;
      case 'refused':
        // A reason that describes the radio right now (nothing was sent) is
        // no longer true after a reconnect; it goes with the connection.
        if (LOCAL_REFUSALS.some((key) => t(key) === result.message)) writeNotice = result.message;
        else showFailure(refusalText(result, slot, action));
        break;
      case 'timed-out':
        if (action === 'store' && entry?.frequencyHz != null && entry.mode) {
          showFailure(t('core.memory.window.storeReadBackUnconfirmed', {
            slot: landed, frequency: formatFrequencyText(entry.frequencyHz), mode: entry.mode,
          }));
        } else {
          showFailure(t(action === 'store' ? 'core.memory.window.storeTimedOut' : 'core.memory.window.clearTimedOut', { slot }));
        }
        break;
    }
  }

  let storeGroupOptions = $derived<UiSelectOption[]>(
    groups !== null
      ? Array.from({ length: groups.last - groups.first + 1 }, (_, i) => {
        const group = groups.first + i;
        return { value: String(group), label: groupLabel(group) };
      })
      : [],
  );

  let storeConfirmText = $derived.by(() => {
    const dialog = storeDialog;
    if (dialog?.confirm == null) return null;
    const slot = slotLabel(dialog.group, dialog.channel);
    if (dialog.confirm.status === 'unknown') {
      return t('core.memory.window.storeConfirmCannotTell', { slot });
    }
    if (dialog.confirm.status === 'unreadable') {
      return t('core.memory.window.storeConfirmUnknown', {
        slot,
        frequency: formatFrequencyText(dialog.snapshot.frequencyHz),
        mode: dialog.snapshot.mode,
      });
    }
    // An unnamed channel names its frequency and mode once — never the
    // frequency as the name and then again as the frequency (MOR-6205).
    if (dialog.confirm.name === '') {
      return t('core.memory.window.storeConfirmOverwriteUnnamed', {
        slot,
        frequency: dialog.confirm.frequencyHz != null ? formatFrequencyText(dialog.confirm.frequencyHz) : '',
        mode: dialog.confirm.mode,
      });
    }
    return t('core.memory.window.storeConfirmOverwrite', {
      slot,
      name: dialog.confirm.name,
      frequency: dialog.confirm.frequencyHz != null ? formatFrequencyText(dialog.confirm.frequencyHz) : '',
      mode: dialog.confirm.mode,
    });
  });

  let clearConfirmText = $derived.by(() => {
    const dialog = clearDialog;
    if (dialog === null) return '';
    const slot = slotLabel(dialog.group, dialog.channel);
    if (dialog.unreadable) return t('core.memory.window.clearConfirmUnreadable', { slot });
    return dialog.name !== null
      ? t('core.memory.window.clearConfirmNamed', { slot, name: dialog.name })
      : t('core.memory.window.clearConfirm', { slot });
  });

  function handleClose(): void {
    radio?.book.pause(); // closing the window stops the asking, keeps the rows
    onClose();
  }

  // MOR-6204: the keyboard belongs to this window while it is open. A click
  // on a dead spot (the title, the footer, an unreadable row) or on a button
  // that removes itself (Retry) must not drop focus onto <body> — typing and
  // the arrows keep working from the window root.
  function handleBackgroundClick(event: MouseEvent): void {
    const target = event.target as HTMLElement;
    if (target.closest('button, input, select, textarea, a[href]')) return;
    rootEl?.focus();
  }

  function handleRetry(): void {
    book?.retry();
    // The Retry button leaves the DOM with the error state it dismissed.
    rootEl?.focus();
  }

  function rowButtons(): HTMLElement[] {
    return [...(rootEl?.querySelectorAll<HTMLElement>('[data-mw-row]:not([disabled], [aria-disabled="true"])') ?? [])];
  }

  function handleKeydown(event: KeyboardEvent): void {
    if (event.isComposing || event.metaKey || event.altKey || event.ctrlKey) return;
    const target = event.target as HTMLElement;
    if (event.key === 'Escape') {
      // The search field claims Esc first while it has text (UiTextField).
      // With text but focus elsewhere the window clears the search itself —
      // either way the NEXT Esc is the one that closes (MOR-6204).
      if (query !== '') {
        if (!fieldClaimsEscape(event.target)) {
          event.preventDefault();
          event.stopPropagation();
          query = '';
        }
        return;
      }
      event.preventDefault();
      event.stopPropagation();
      handleClose();
      return;
    }
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      if (target.closest('select')) return;
      const buttons = rowButtons();
      if (buttons.length === 0) return;
      event.preventDefault();
      const index = buttons.indexOf(target);
      const step = event.key === 'ArrowDown' ? 1 : -1;
      const next = index < 0 ? 0 : Math.max(0, Math.min(buttons.length - 1, index + step));
      buttons[next].focus();
      buttons[next].scrollIntoView({ block: 'nearest' });
      return;
    }
    if (event.key === 'Enter' && target.tagName === 'INPUT' && !event.repeat) {
      const first = visible.find((row) => row.tunable);
      if (first) tune(first);
      return;
    }
    // Typing outside a field searches: focus the search field and take the key.
    if (!target.closest('input, select, textarea') && /^[\p{L}\d]$/u.test(event.key)) {
      const input = rootEl?.querySelector<HTMLInputElement>('.mw-find input');
      if (!input) return;
      event.preventDefault();
      query += event.key;
      input.focus();
    }
  }

  let groupOptions = $derived<UiSelectOption[]>([
    { value: 'all', label: t('core.memory.window.allChannels') },
    ...groupList.map((group) => ({
      value: String(group),
      label: `${groupLabel(group)} · ${counts.get(group) ?? 0}`,
    })),
  ]);

  const SORT_ARROWS: Record<string, string> = { up: '↑', down: '↓' };
  let sortOptions = $derived<UiSelectOption[]>(
    columns.flatMap((column) => {
      const label = column === 'group' ? groupHeading : t(`core.memory.window.column.${column}`);
      return [
        { value: `+${column}`, label: `${label} ${SORT_ARROWS.up}` },
        { value: `-${column}`, label: `${label} ${SORT_ARROWS.down}` },
      ];
    }),
  );
  let sortValue = $derived(`${dir === 1 ? '+' : '-'}${sort}`);

  function handleSortSelect(value: string): void {
    dir = value.startsWith('-') ? -1 : 1;
    sort = value.slice(1) as MemoryColumnId;
  }
</script>

<svelte:window onstorage={handleStorage} />

<!-- svelte-ignore a11y_no_static_element_interactions, a11y_no_noninteractive_element_interactions, a11y_no_noninteractive_tabindex -->
<section
  class="memory-window"
  data-testid="memory-window"
  aria-label={t('core.memory.open')}
  tabindex="-1"
  bind:this={rootEl}
  onclick={handleBackgroundClick}
  onkeydown={handleKeydown}
>
  <header class="mw-header">
    <h1>{t('core.memory.open')}</h1>
    <MemoryReturn tag={memoryTag} />
    <UiButton icon label={t('common.action.close')} testid="mw-close" onclick={handleClose}>
      {#snippet children()}<span aria-hidden="true" class="mw-cross">×</span>{/snippet}
    </UiButton>
  </header>

  <div class="mw-toolbar">
    {#if hasRadioPlace && radio}
      <div class="mw-tabs">
        <UiButton
          chosen={place === 'radio'}
          testid="mw-place-radio"
          onclick={() => switchPlace('radio')}
        >{#snippet children()}{t('core.memory.window.inRadio', { model: radio.name })}{/snippet}</UiButton>
        <UiButton
          chosen={place === 'local'}
          testid="mw-place-local"
          onclick={() => switchPlace('local')}
        >{#snippet children()}{t('core.memory.window.inRigPlane')}{/snippet}</UiButton>
      </div>
    {:else}
      <strong class="mw-place-label">{t('core.memory.window.inRigPlane')}</strong>
    {/if}
    {#if place === 'local' && !localEmpty}
      <!-- MOR-6204: "Save frequency" belongs to the local place; unavailable
           it says WHY in a floating tooltip (unknown reading / full list).
           While the list is empty the ONE save button is the centre one. -->
      <div class="mw-save">
        <UiButton
          testid="mw-save"
          disabled={!canSave}
          title={saveDisabledReason}
          haspopupDialog
          expanded={nameDialogOpen}
          onclick={openSaveDialog}
        >{#snippet children()}{t('core.memory.window.saveFrequency')}{/snippet}</UiButton>
      </div>
    {/if}
    {#if !numberGrid}
      <div class="mw-find">
        <UiTextField
          bind:value={query}
          search
          clearable
          ariaLabel={t('core.memory.window.search')}
          placeholder={t('core.memory.window.searchPlaceholder')}
        />
      </div>
    {/if}
    {#if !numberGrid}
      <MemoryCsvButtons canImport={place === 'local'} canExport={shownStored > 0} bind:open={csvDialog} />
    {/if}
    {#if place === 'radio' && showStore}
      <!-- MOR-6205: the current frequency and mode into the radio's chosen
           channel. Unavailable it says WHY in a floating tooltip (unknown
           reading, unread book, lost connection), never a text block. -->
      <div class="mw-write">
        <UiButton
          testid="mw-store"
          disabled={storeDisabledReason !== undefined}
          title={storeDisabledReason}
          haspopupDialog
          expanded={storeDialog !== null}
          onclick={openStoreDialog}
        >{#snippet children()}{t('core.memory.window.storeButton')}{/snippet}</UiButton>
      </div>
    {/if}
    {#if place === 'radio' && showClearPicker}
      <!-- MOR-6205: the number grid names no slot, so both the target and
           the question live in one dialog; the read-back after it lands in
           the notice, never in the book. -->
      <div class="mw-write">
        <UiButton
          testid="mw-clear-open"
          disabled={clearDisabledReason !== undefined}
          title={clearDisabledReason}
          haspopupDialog
          expanded={clearDialog !== null}
          onclick={openClearPicker}
        >{#snippet children()}{t('core.memory.window.clearButton')}{/snippet}</UiButton>
      </div>
    {/if}
  </div>

  {#if !numberGrid && hasGroups}
    <div class="mw-filters">
      <UiSelect
        ariaLabel={groupHeading}
        options={groupOptions}
        value={groupFilter === 'all' ? 'all' : String(groupFilter)}
        onchange={handleGroupSelect}
      />
      <UiSelect
        ariaLabel={t('core.memory.window.sort')}
        options={sortOptions}
        value={sortValue}
        onchange={handleSortSelect}
      />
    </div>
  {/if}

  {#if lostConnection}
    <p class="mw-notice" role="status" data-testid="mw-lost">{t('core.memory.window.connectionLost')}</p>
  {/if}

  {#if writeNotice !== null}
    <!-- MOR-6205: the last Store/Clear's plain-words outcome — working,
         then the read-back verdict. Never silence, success or failure. The
         local list's failed changes are said here too (MOR-6318). -->
    <p class="mw-write-notice" role="status" data-testid="mw-write-notice">{writeNotice}</p>
  {/if}

  {#if tuneNotice !== null}
    <p class="mw-write-notice" role="status" data-testid="mw-tune-notice">{tuneNotice}</p>
  {/if}

  {#if numberGrid && radio?.numberSelect}
    <MemoryNumberGrid
      first={radio.numberSelect.first}
      last={radio.numberSelect.last}
      disabled={lostConnection}
      disabledReason={radioDisabledReason}
      onTune={tuneNumber}
    />
  {:else}
    <div class="mw-layout">
      {#if hasGroups || place === 'radio'}
        <nav class="mw-rail" aria-label={groupsHeading}>
          <button
            type="button"
            class="ui-focus-ring"
            class:is-chosen={groupFilter === 'all'}
            data-testid="mw-group-all"
            title={groupsAreBands ? t('core.memory.window.showAllBandsTooltip') : t('core.memory.window.showAllTooltip')}
            onclick={() => handleGroupSelect('all')}
          >
            {t('core.memory.window.allChannels')}
            <small>{storedTotal}</small>
          </button>
          {#if groupList.length > 0}
            <h2>{groupsHeading}</h2>
            {#each groupList as group (group)}
              <button
                type="button"
                class="ui-focus-ring"
                class:is-chosen={groupFilter === group}
                data-testid="mw-group-{group}"
                title={groupsAreBands ? t('core.memory.window.showBandTooltip', { number: group }) : t('core.memory.window.showGroupTooltip', { number: group })}
                onclick={() => handleGroupSelect(String(group))}
              >
                {groupLabel(group)}
                <small>{counts.get(group) ?? 0}</small>
              </button>
            {/each}
          {/if}
        </nav>
      {/if}
      <div class="mw-content">
        {#if book?.status === 'error' && visible.length === 0}
          <div class="mw-error" role="alert" data-testid="mw-error">
            <!-- Plain translated words, never the transport's raw message
                 ("fetchMemoryPage: 504", "Failed to fetch") — MOR-6204. An
                 unread group or a search after a failed page lands here too:
                 it says the channels could not be read, never "nothing
                 found". -->
            <span>{t('core.memory.window.loadError')}</span>
            <div class="mw-error-actions">
              <UiButton testid="mw-retry" onclick={handleRetry}>
                {#snippet children()}{t('common.action.retry')}{/snippet}
              </UiButton>
              <UiButton testid="mw-error-close" onclick={handleClose}>
                {#snippet children()}{t('common.action.close')}{/snippet}
              </UiButton>
            </div>
          </div>
        {:else}
          {#if visible.length === 0}
            {#if failedHere}
              <!-- A failed group — or a search a failed page cannot answer —
                   says so while the rest of the book still reads (MOR-6204). -->
              <p class="mw-empty" data-testid="mw-failed">{t('core.memory.window.loadError')}</p>
            {:else if book?.status === 'loading' || book?.status === 'paused' || book?.status === 'idle'}
              <!-- An unread group or a search over a book still being read says
                   so — with progress — never "nothing found" (MOR-6204). The
                   same holds while the read is paused or not started yet:
                   unread slots are never "no matches". -->
              <p class="mw-empty" data-testid="mw-reading">
                {t('core.memory.window.reading')} {book?.readSlots ?? 0} / {book?.totalSlots ?? 0}
              </p>
            {:else if rows.length === 0 && query === '' && groupFilter === 'all'}
              <!-- A fully read book (or an empty catalogue) with no channels
                   at all says "No channels" — "No matches" is the answer of a
                   search or a filter (MOR-6204). The empty LOCAL place adds
                   the save button to the one short line — nothing else. -->
              <div class="mw-empty" data-testid="mw-no-channels">
                <p>{t('core.memory.window.noChannels')}</p>
                {#if place === 'local'}
                  <UiButton
                    testid="mw-empty-save"
                    disabled={!canSave}
                    title={saveDisabledReason}
                    haspopupDialog
                    expanded={nameDialogOpen}
                    onclick={openSaveDialog}
                  >{#snippet children()}{t('core.memory.window.saveFrequency')}{/snippet}</UiButton>
                {/if}
              </div>
            {:else}
              <p class="mw-empty" data-testid="mw-empty">{t('core.memory.window.noMatches')}</p>
            {/if}
          {:else}
            <MemoryChannelTable
              rows={visible}
              {columns}
              {sort}
              {dir}
              {rxKey}
              {groupLabel}
              {groupHeading}
              onSort={handleSort}
              onTune={tune}
              tuneDisabledReason={tuneBlockedReason}
              onEdit={place === 'local' ? openLocalEdit : undefined}
              onDelete={place === 'local' ? deleteLocal : undefined}
              onClear={showClearRow ? openClearRow : undefined}
              clearDisabledReason={showClearRow ? clearDisabledReason : undefined}
            />
          {/if}
          {#if book?.status === 'error'}
            <!-- A failed page keeps the rows already read, marked as partial. -->
            <div class="mw-error" role="alert" data-testid="mw-error">
              <span>{t('core.memory.window.loadError')}</span>
              <div class="mw-error-actions">
                <UiButton testid="mw-retry" onclick={handleRetry}>
                  {#snippet children()}{t('common.action.retry')}{/snippet}
                </UiButton>
                <UiButton testid="mw-error-close" onclick={handleClose}>
                  {#snippet children()}{t('common.action.close')}{/snippet}
                </UiButton>
              </div>
            </div>
          {/if}
        {/if}
      </div>
    </div>
  {/if}

  <footer class="mw-footer">
    {#if place === 'local' && lastDeleted}
      <!-- MOR-6204: delete has no confirmation window — one click here takes
           it back. A newer delete replaces the offered undo. -->
      <span class="mw-undo" role="status" data-testid="mw-undo">
        {t('core.memory.window.deleted', { name: lastDeleted.entry.name })}
        <UiButton testid="mw-undo-delete" onclick={undoDelete}>
          {#snippet children()}{t('core.memory.window.undo')}{/snippet}
        </UiButton>
      </span>
    {/if}
    {#if place === 'local' && localUndo}
      <span class="mw-undo" role="status" data-testid="mw-edited">
        {t('core.memory.edit.done', { slot: localSlot(localUndo.channel) })}
        <UiButton testid="mw-undo-edit" onclick={() => void undoLocalEdit()}>
          {#snippet children()}{t('core.memory.window.undo')}{/snippet}
        </UiButton>
      </span>
    {/if}
    {#if tuneHints}
      <span class="mw-hint mw-hint-click">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4v16l13-8z" /></svg>
        {t('core.memory.window.hintClick')}
      </span>
      <span class="mw-hint mw-hint-tap">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4v16l13-8z" /></svg>
        {t('core.memory.window.hintTap')}
      </span>
    {/if}
    {#if book?.status === 'loading'}
      <span class="mw-progress" data-testid="mw-progress">
        {t('core.memory.window.reading')} {book?.readSlots ?? 0} / {book?.totalSlots ?? 0}
      </span>
    {/if}
    {#if readOnlyNote}
      <!-- The profile cannot recall — or the book's connection is lost, so
           the rows are view-only: the list is a reference either way. The
           tune hints are gone then; the footer never says both. -->
      <span class="mw-soft" data-testid="mw-readonly">{t('core.memory.window.readOnly')}</span>
    {/if}
    {#if !numberGrid}
      <span class="mw-count" data-testid="mw-count">
        {#if book?.partial}{t('core.memory.window.partial')} · {/if}{shownStored} / {storedTotal}
      </span>
    {/if}
  </footer>
</section>

<!-- MOR-6204: the name dialog of the local place — "Save frequency"
     (name field, Cancel, Save; Esc and the cross close). It lives OUTSIDE the window section: the window's own keyboard map (Enter
     tunes, typing searches) must never see the field's keys, and the global
     radio shortcuts already ignore a focused input. The frequency/mode it
     stores sits beside the title — the entry itself carries no number or
     group controls: the list is local, the number is the lowest free one.
     The host div carries the window's UI font to the dialog (it inherits
     from wherever the window is mounted otherwise). -->
<div class="mw-dialog-host">
<UiDialog
  open={nameDialogOpen}
  title={t('core.memory.window.saveFrequency')}
  onClose={closeNameDialog}
>
  {#snippet meta()}
    {#if vfo !== null && Number.isFinite(vfo.frequencyHz)}
      {formatFrequencyText(vfo.frequencyHz)} {vfo.mode}
    {/if}
  {/snippet}
  {#snippet children()}
    <!-- svelte-ignore a11y_no_static_element_interactions -->
    <div class="mw-name-dialog" onkeydown={handleNameKeydown}>
      <UiTextField
        bind:value={nameDraft}
        clearable
        label={t('core.memory.window.column.name')}
      />
      {#if nameError !== null}
        <p class="mw-ask" role="alert" data-testid="mw-name-error">{nameError}</p>
      {/if}
    </div>
  {/snippet}
  {#snippet footer()}
    <UiButton testid="mw-name-cancel" onclick={closeNameDialog}>
      {#snippet children()}{t('common.action.cancel')}{/snippet}
    </UiButton>
    <UiButton
      variant="primary"
      testid="mw-name-save"
      onclick={confirmNameDialog}
    >{#snippet children()}{t('common.action.save')}{/snippet}</UiButton>
  {/snippet}
</UiDialog>
</div>

{#if localEdit !== null}
  {@const edit = localEdit}
  <MemoryEditDialog
    entry={localEntryDto(edit.channel, edit.entry)}
    revision={localRevision(edit.entry)}
    editable={LOCAL_EDITABLE}
    modes={local.modes ?? []}
    slotText={localSlot(edit.channel)}
    saveLabel={t('common.action.save')}
    send={sendLocal}
    onDone={(answer) => finishLocalEdit(edit.channel, answer)}
    onClose={() => { localEdit = null; }}
  />
{/if}

<div class="mw-dialog-host">
  <MemoryCsvDialogs
    bind:open={csvDialog}
    shown={visible}
    entries={place === 'radio' ? (radio?.book.entries ?? []) : null}
    radioName={place === 'radio' ? (radio?.name ?? null) : null}
    partial={place === 'radio' && (book?.status !== 'ready' || book.partial)}
    modes={local.modes}
    onImported={(channels) => { localChannels = channels; }}
  />
</div>

<!-- MOR-6205: Store into the radio — the group and channel the write goes
     to. Every Store press reads the chosen channel first (the book may be
     stale): an occupied slot swaps the pickers for one question (the
     unreadable question says its content cannot be read), and a failed
     read asks what the book knows or the honest cannot-tell question.
     Only an empty slot is stored on the Store press, no second question. -->
<div class="mw-dialog-host">
<UiDialog
  open={storeDialog !== null}
  title={t('core.memory.window.storeTitle')}
  onClose={closeStoreDialog}
>
  {#snippet meta()}
    {#if storeDialog !== null}
      {formatFrequencyText(storeDialog.snapshot.frequencyHz)} {storeDialog.snapshot.mode}
    {/if}
  {/snippet}
  {#snippet children()}
    {#if storeDialog !== null}
      {#if storeDialog.confirm !== null}
        <p class="mw-ask" data-testid="mw-store-ask">{storeConfirmText}</p>
      {:else if storeSpan !== null}
        <div class="mw-pick">
          {#if storeDialog.group !== null && storeGroupOptions.length > 1}
            <UiSelect
              label={groupHeading}
              options={storeGroupOptions}
              value={String(storeDialog.group)}
              testid="mw-store-group"
              onchange={handleStoreGroup}
            />
          {/if}
          <UiSelect
            label={t('core.memory.window.column.number')}
            options={channelOptions(storeDialog.group, storeSpan)}
            value={String(storeDialog.channel)}
            testid="mw-store-channel"
            onchange={handleStoreChannel}
          />
        </div>
      {/if}
    {/if}
  {/snippet}
  {#snippet footer()}
    <UiButton testid="mw-store-cancel" onclick={closeStoreDialog}>
      {#snippet children()}{t('common.action.cancel')}{/snippet}
    </UiButton>
    <UiButton
      variant="primary"
      testid="mw-store-go"
      disabled={storeProbing || storeAuthorityReason !== undefined}
      title={storeAuthorityReason}
      onclick={confirmStoreDialog}
    >{#snippet children()}{t('core.memory.window.store')}{/snippet}</UiButton>
  {/snippet}
</UiDialog>
</div>

<!-- MOR-6205: Clear a channel — the dialog itself is the one question. On
     the number grid it also carries the channel picker (the bare number:
     what the radio holds there cannot be read, so nothing is claimed). -->
<div class="mw-dialog-host">
<UiDialog
  open={clearDialog !== null}
  title={t('core.memory.window.clearTitle')}
  onClose={closeClearDialog}
>
  {#snippet children()}
    {#if clearDialog !== null}
      {#if clearDialog.pick && storeSpan !== null}
        <div class="mw-pick">
          <UiSelect
            label={t('core.memory.window.column.number')}
            options={channelOptions(null, storeSpan)}
            value={String(clearDialog.channel)}
            testid="mw-clear-channel"
            onchange={handleClearChannel}
          />
        </div>
      {/if}
      <p class="mw-ask" data-testid="mw-clear-ask">{clearConfirmText}</p>
    {/if}
  {/snippet}
  {#snippet footer()}
    <UiButton testid="mw-clear-cancel" onclick={closeClearDialog}>
      {#snippet children()}{t('common.action.cancel')}{/snippet}
    </UiButton>
    <UiButton
      variant="danger"
      testid="mw-clear-go"
      disabled={radioDisabledReason !== undefined}
      title={radioDisabledReason}
      onclick={() => void confirmClearDialog()}
    >{#snippet children()}{t('core.memory.window.clear')}{/snippet}</UiButton>
  {/snippet}
</UiDialog>
</div>

<style>
  .memory-window {
    container-type: inline-size;
    display: flex;
    flex-direction: column;
    min-height: 0;
    height: 100%;
    border: 1px solid var(--ui-line);
    border-radius: var(--ui-radius-window);
    background: var(--ui-surface);
    color: var(--ui-text);
    box-shadow: var(--ui-shadow);
    overflow: hidden;
    /* The approved look: the whole window — tabs included — is the UI font;
       monospace stays only on the desktop frequency column (MOR-6204). */
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, sans-serif;
    font-size: 14px;
    line-height: 1.4;
  }

  /* The root takes focus only as a keyboard anchor after a dead-spot click
     (MOR-6204) — the window border is the frame, no focus ring of its own. */
  .memory-window:focus {
    outline: none;
  }

  .mw-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    padding: 12px var(--ui-pad);
    background: var(--ui-surface-soft);
    border-bottom: 1px solid var(--ui-line);
    flex: none;
  }

  .mw-header h1 {
    margin: 0;
    font-size: 19px;
    font-weight: 650;
    overflow-wrap: anywhere;
  }

  .mw-cross {
    font-size: 22px;
    line-height: 1;
  }

  .mw-toolbar {
    display: flex;
    align-items: center;
    gap: var(--ui-gap);
    padding: 12px var(--ui-pad);
    border-bottom: 1px solid var(--ui-line);
    flex: none;
  }

  .mw-tabs {
    display: flex;
    gap: var(--ui-gap);
    margin-right: auto;
  }

  .mw-place-label {
    margin-right: auto;
    font-size: 13px;
  }

  .mw-find {
    flex: 1;
    max-width: 390px;
  }

  .mw-filters {
    display: none;
  }

  .mw-layout {
    display: flex;
    min-height: 0;
    flex: 1;
  }

  .mw-rail {
    display: flex;
    flex-direction: column;
    width: 188px;
    flex: none;
    padding: 12px 10px;
    border-right: 1px solid var(--ui-line);
    background: var(--ui-surface-soft);
    overflow: auto;
  }

  .mw-rail h2 {
    margin: 22px 12px 8px;
    font-size: 16px;
    font-weight: 700;
    color: var(--ui-text-soft);
  }

  .mw-rail button {
    display: flex;
    align-items: center;
    gap: 10px;
    width: 100%;
    height: 37px;
    flex: none; /* the approved row height — never squashed by the list */
    padding: 0 10px;
    border: 0;
    border-radius: var(--ui-radius);
    background: transparent;
    color: var(--ui-text);
    font: inherit;
    font-weight: 500;
    text-align: left;
    cursor: pointer;
  }

  .mw-rail button:hover {
    background: var(--ui-hover);
  }

  .mw-rail button.is-chosen {
    background: var(--ui-selected);
    color: var(--ui-accent);
    font-weight: 650;
  }

  .mw-rail small {
    margin-left: auto;
    font-size: 12px;
    color: var(--ui-text-soft);
  }

  .mw-rail button.is-chosen small {
    color: inherit;
  }

  .mw-content {
    display: flex;
    flex-direction: column;
    min-width: 0;
    min-height: 0;
    flex: 1;
  }

  .mw-empty {
    margin: 0;
    padding: 40px var(--ui-pad);
    text-align: center;
    color: var(--ui-text-soft);
  }

  .mw-empty p {
    margin: 0 0 14px;
  }

  .mw-undo {
    display: flex;
    align-items: center;
    gap: var(--ui-gap);
    min-width: 0;
    flex-wrap: wrap;
  }

  .mw-name-dialog {
    display: grid;
  }

  /* MOR-6204: the dialog lives outside .memory-window, so the window's own
     font never reaches it — give it the same UI font explicitly, on every
     width (never the mount point's monospaced font). */
  .mw-dialog-host {
    display: contents;
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, sans-serif;
  }

  /* The toolbar save button's wrapper: transparent on the desktop. */
  .mw-save {
    display: contents;
  }

  /* MOR-6205: the Store/Clear toolbar wrappers — transparent on the
     desktop, their own full-width row on the phone, like .mw-save. */
  .mw-write {
    display: contents;
  }

  /* MOR-6205: the last Store/Clear's plain-words outcome — working, then
     the read-back verdict. The full-width strip above the kept list, the
     lost-connection sentence's seat without its danger colour (a success
     is not an error). */
  .mw-write-notice {
    margin: 0;
    padding: 8px var(--ui-pad);
    border-bottom: 1px solid var(--ui-line);
    font-size: 13px;
    flex: none;
  }

  /* MOR-6205: the Store/Clear question in the dialog — plain 14px body
     text, never an explanation block. */
  .mw-ask {
    margin: 0;
    font-size: 14px;
  }

  /* MOR-6205: the Store/Clear pickers stack with the dialog's own gap. */
  .mw-pick {
    display: grid;
    gap: var(--ui-gap);
  }

  /* MOR-6204: the lost-connection sentence — plain words, full width, above
     the kept rows so nothing reads as silently dead. */
  .mw-notice {
    margin: 0;
    padding: 8px var(--ui-pad);
    border-bottom: 1px solid var(--ui-line);
    background: var(--ui-surface-soft);
    color: var(--ui-danger);
    font-size: 13px;
    flex: none;
  }

  .mw-error {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 6px var(--ui-gap);
    padding: 10px var(--ui-pad);
    color: var(--ui-danger);
    font-size: 13px;
  }

  .mw-error span {
    min-width: 0;
    overflow-wrap: anywhere;
  }

  .mw-error-actions {
    display: flex;
    gap: var(--ui-gap);
    margin-left: auto;
  }

  .mw-footer {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 6px var(--ui-gap);
    min-height: 46px;
    padding: 10px var(--ui-pad);
    border-top: 1px solid var(--ui-line);
    background: var(--ui-surface-soft);
    font-size: 13px;
    color: var(--ui-text-soft);
    flex: none;
  }

  .mw-hint {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .mw-hint svg {
    width: 13px;
    height: 13px;
    fill: currentColor;
    stroke: none;
  }

  .mw-hint-tap {
    display: none;
  }

  .mw-progress {
    font-variant-numeric: tabular-nums;
  }

  .mw-soft {
    color: var(--ui-text-soft);
  }

  .mw-count {
    margin-left: auto;
    white-space: nowrap;
    font-variant-numeric: tabular-nums;
  }

  @container (max-width: 950px) {
    .mw-layout {
      flex-direction: column;
    }

    .mw-rail {
      display: none;
    }

    .mw-filters {
      display: flex;
      gap: var(--ui-gap);
      padding: 8px var(--ui-pad);
      border-bottom: 1px solid var(--ui-line);
      flex: none;
    }
  }

  @container (max-width: 710px) {
    .memory-window {
      border-radius: var(--ui-radius-window) var(--ui-radius-window) 0 0;
      border-bottom: 0;
      box-shadow: none;
    }

    .mw-header {
      padding-block: 8px;
    }

    .mw-header h1 {
      font-size: 17px;
    }

    .mw-toolbar {
      flex-wrap: wrap;
      padding: 8px 12px;
    }

    .mw-tabs {
      width: 100%;
    }

    .mw-tabs > :global(*) {
      flex: 1;
    }

    /* MOR-6204: the save button and the search each get their OWN row —
       neither is squeezed or has its placeholder cut, in any language. */
    .mw-save {
      display: block;
      width: 100%;
    }

    .mw-save :global(.ui-button) {
      width: 100%;
    }

    /* MOR-6205: Store/Clear join them — one button per row on the phone. */
    .mw-write {
      display: block;
      width: 100%;
    }

    .mw-write :global(.ui-button) {
      width: 100%;
    }

    .mw-find {
      max-width: none;
      width: 100%;
    }

    .mw-hint-click {
      display: none;
    }

    .mw-hint-tap {
      display: flex;
      align-items: center;
      gap: 6px;
    }

    .mw-hint-tap svg {
      width: 12px;
      height: 12px;
    }

    .mw-footer {
      min-height: 38px;
      padding-block: 6px;
      font-size: 12px;
    }
  }
</style>
