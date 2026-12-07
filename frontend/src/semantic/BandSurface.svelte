<!--
  Semantic band + frequency-entry surface (MOR-1307, vocabulary slice 7B).

  Presentation only. It renders the MOR-1294 `band` fact group — the current
  band, the capability-derived band choice set, the live TX permit and the
  tuning envelope — and emits intents as callbacks. The retained
  `BandInstrumentHost` owns the operator's unsubmitted entry draft; this
  surface consults no controller and owns no command path.

  INFORMATION, NOT A GATE (MOR-5396). This surface states where the active
  receiver's frequency sits against the transmit ranges listed for the radio
  model. The owner ruled on 2026-12-07 that the app does not limit transmit —
  only the radio does — so nothing here is a permission and no action reads
  this row: the band table is a static, hand-written guess per model and
  must read as information even where it guesses wrong. Six rules govern
  this file and nothing may relax them:

  (1) THE BAND-SCOPED TX ANSWER IS `band.currentBandTx`, AND NOTHING ELSE.
      That fact is the LIVE-frequency permit (MOR-1294 verify F1: the adapter
      evaluates `getFrequencyPermit(observedFreqHz, caps.txBands)`), already
      collapsed fail-closed as a READING. This file re-derives nothing: it
      holds no band plan, no `txBands`, no permit function.

  (2) `BandChoice.defaultHzTxPermit` IS A POINT SAMPLE, AND IS LABELLED AS
      ONE. It answers "where does THIS band's default frequency sit", never
      "may I key anywhere in this band" — `txBands` segments are routinely
      narrower than a band-plan band, so presenting it band-wide is the exact
      misread the MOR-1294 rename exists to prevent (7B carry-forward F3).
      Every rendering of it names the frequency it was sampled at, and it is
      never used for the band-scoped answer in rule (1).

  (3) THE VERDICT SIGNAL IS THE FIELD VALUE ITSELF. By design the `band` group
      contributes NO `disabledReasons` entry (MOR-1294 build report §4) — a
      parallel entry would be a second representation of the same fact. So the
      verdict is read off `currentBandTx` directly, and `disabledReasons` /
      top-level `txPermit` are consulted only for the richer EXPLANATION the
      binary collapse cannot carry (carry-forward 2). An empty
      `disabledReasons` never softens a verdict.

  (4) A RECEIVER-SCOPED WRITE NEEDS A KNOWN ACTIVE RECEIVER. Band select and
      frequency entry both land on `set_freq`/`set_band`, which write the
      ACTIVE receiver's VFO (the MOR-1322 B1 wrong-VFO dispatch class). While
      `activeReceiver` is unobserved there is no honest target, so both
      controls are inert — disabled in the markup AND refused in the handler,
      two mechanisms on the same condition so neither can be the only one.

  (5) UNKNOWN TUNING BOUNDS FAIL CLOSED. `tuneMinHz`/`tuneMaxHz` are the
      frequency-entry constraint (MOR-1294 §5 ruling). `null` means the radio
      declared no range — entry is then DISABLED with a stated reason, never
      accepted unvalidated against v2's fabricated `0 … 999 MHz` default.

  (6) NO TABLE, NO VERDICT (MOR-5396). When the radio model lists no transmit
      ranges (`txPermit` unknown for `ranges-unconfigured`) there is nothing
      to compare the frequency with: the readout states no verdict at all —
      an empty value slot (MOR-2684), no reason line, no caveat — instead of
      the `denied` an absent table produces in `currentBandTx`.

  Two-level availability (MOR-977/1256): `structural: false` renders NOTHING;
  `structural: true, operational: false` renders present-and-unobserved. An
  unread fact renders nothing — an empty slot (MOR-2684), never a fabricated
  14.074 MHz and never a dash.
-->
<script module lang="ts">
  import { t } from '$lib/i18n';
  import type { BandField, BandViewModel, DisabledReasonCode, RadioViewModel } from './radio-view-model';
  import type { BandControlLayout, BandInstrumentHandles } from './band-instruments';
  import { usable } from '../primitives/control-instruments/control-instrument-behavior';
  export {
    defaultPermitLabel, interpretFrequencyEntry, mhz,
  } from './band-instruments';

  /** The `disabledReasons` codes that can EXPLAIN a TX denial, in the order
   *  they are preferred. Rule (3): explanation only — the denial itself is
   *  `currentBandTx`, so an empty list changes the words, never the verdict. */
  export const TX_REASON_CODES: readonly DisabledReasonCode[] = [
    'out-of-band', 'tx-target-unknown', 'capability-unavailable',
  ];
  /** MOR-1448: catalog keys behind each denial-explaining code — the
   *  operator-legible sentence, not the internal code. Kept as a lookup
   *  table (not the rendered text itself) so `reasonLabel` resolves through
   *  `t()` fresh on every call, staying correct across a live locale
   *  switch instead of freezing the string at module-load time. */
  const REASON_KEY: Record<string, string> = {
    'out-of-band': 'core.band.tx.reason.outOfBand',
    'tx-target-unknown': 'core.band.tx.reason.targetUnknown',
    'capability-unavailable': 'core.band.tx.reason.rangesNotConfigured',
  };
  /** Resolves a `TX_REASON_CODES` entry to its operator-legible sentence in
   *  the active locale. MOR-1448 review F5: `Object.hasOwn`, not the `in`
   *  operator — `in` also matches inherited `Object.prototype` keys (e.g. a
   *  code of `'toString'` or `'constructor'`), which would then resolve
   *  `REASON_KEY[code]` to an inherited FUNCTION rather than undefined and
   *  hand `t()` a non-string key instead of failing closed. `hasOwn` makes
   *  "unrecognised code" mean exactly "no OWN entry", so it reliably falls
   *  through to no visible text (MOR-2684: empty, never a dash) rather than
   *  surfacing garbage. The reason ELEMENT carries `unnamedReason()` as its
   *  accessible name whenever the visible text is empty. */
  export const reasonLabel = (code: DisabledReasonCode | string): string =>
    Object.hasOwn(REASON_KEY, code) ? t(REASON_KEY[code]) : '';
  /** MOR-2684: the denial's accessible name when no reason can be named —
   *  an unrecognised code, or no code at all. The visible text stays empty;
   *  this plain catalog sentence is what a screen reader hears. */
  export const unnamedReason = (): string => t('core.band.tx.reason.unnamed');
  /** The denial's words when no code explains it: `txPermit` says the TX
   *  TARGET may key, so what is missing is the band-scoped resolution itself
   *  (unobserved live frequency, or a frequency in no band of the plan). */
  export const unresolvedReason = (): string => t('core.band.tx.reason.bandUnresolved');
  /** MOR-1389: the denial's words when `deriveBand`'s MOR-1356
   *  `activeConfirmed` gate is what forced 'denied', with the current band
   *  ITSELF resolved and rendered. `unresolvedReason` is false in that
   *  state — the band is not unresolved, the receiver serving it is
   *  unconfirmed — so it needs its own, equally honest, sentence. Named for
   *  exactly what `activeReceiver.status === 'unknown'` carries (rule (4)'s
   *  own gate): identity is unconfirmed, not "stale" or "never observed" —
   *  `seen()`'s three-part AND collapses those into one signal upstream, so
   *  claiming more than this would be a fact this file does not have. */
  export const activeReceiverUnconfirmedReason = (): string =>
    t('core.band.tx.reason.receiverUnconfirmed');

  /**
   * MOR-5396: the live readout's words for each `currentBandTx` value. The
   *  band table is information (see the file header), so the row states
   *  where the active receiver's frequency sits against the ranges listed
   *  for this radio model, never a permission. The adapter's own
   *  `allowed`/`denied` values stay the machine channel (`data-tx`); this is
   *  only their text. The band picker's caption keeps its own shorter pair
   *  (`core.band.tx.defaultPermit.status.*`) because its status slot is
   *  width-reserved under every band key (`band-instruments.ts`).
   */
  const TX_HERE_KEY: Record<BandViewModel['currentBandTx'], string> = {
    allowed: 'core.band.tx.here.status.allowed',
    denied: 'core.band.tx.here.status.denied',
  };
  export const txHereLabel = (tx: BandViewModel['currentBandTx']): string => t(TX_HERE_KEY[tx]);

  /**
   * MOR-5396 (rule 6): true when the radio model lists transmit ranges at
   *  all. `ranges-unconfigured` is how the model's own `txPermit` says "no
   *  table": `getFrequencyPermit` classifies the table before the frequency,
   *  so the reason holds whatever else is observed. READ here — this file
   *  still imports no table and derives no permit of its own.
   */
  export const txRangesListed = (view: RadioViewModel): boolean =>
    view.txPermit.status !== 'unknown' || view.txPermit.reason !== 'ranges-unconfigured';

  /** MOR-2652: an unread current band prints nothing — an unlit slot. The
    *  denial reasons below are sentences, never a value standing in for a
    *  reading (MOR-2684 removed the old `UNKNOWN_TEXT` dash). */
   export const textOf = (f: BandField<unknown>): string =>
     f.reading.status === 'known' ? String(f.reading.value) : '';
  export const isCurrent = (f: BandField<string>, name: string): boolean =>
    f.reading.status === 'known' && f.reading.value === name;

  /** Rule (3): consulted ONLY once `currentBandTx` already said `denied` (or,
   *  from the fix-round F1 caveat, once the authoritative `txPermit` itself is
   *  not `allowed`) — and only over TX-SCOPED entries. `capability-unavailable`
   *  is ALSO emitted for `scope.hardwareScope`, `scope.audioFftScope` and each
   *  non-operational `receiver.<id>` (radio-view-model-adapter.ts:1171-1187),
   *  none of which explain a TX denial. The adapter records a `field:
   *  'txPermit'` entry for EVERY non-allowed permit
   *  (radio-view-model-adapter.ts:1164-1170), so filtering on that field is
   *  the whole fix — a code match alone would misattribute an unrelated
   *  capability gap as a TX-configuration fault (fix-round F2). This
   *  `field === 'txPermit'` match is NEVER weakened or bypassed below.
   *
   *  MOR-1389: a `field: 'txPermit'` reason is not the only way `denied` can
   *  arise. `deriveBand`'s MOR-1356 `activeConfirmed` gate can force it with
   *  no such entry at all — the true reason is `field: 'activeReceiver'`,
   *  which the match above correctly ignores (it is not a TX-scoped fault;
   *  rule (3) reserves `TX_REASON_CODES` for those). Once the TX-scoped
   *  search comes up empty, `view.activeReceiver.status` — the SAME top-level
   *  fact rule (4)'s `receiverKnown` reads, not a re-derivation — decides
   *  between the two remaining, mutually exclusive explanations: the
   *  receiver is unconfirmed (band resolved, rendered above), or the band
   *  itself could not be resolved (the pre-existing fallback, still true in
   *  that state). */
  export function txDeniedReason(view: RadioViewModel): string {
    const hit = TX_REASON_CODES.find(
      (c) => view.disabledReasons.some((r) => r.code === c && r.field === 'txPermit'),
    );
    if (hit !== undefined) return reasonLabel(hit);
    if (view.txPermit.status !== 'allowed') return '';
    if (view.activeReceiver.status === 'unknown') return activeReceiverUnconfirmedReason();
    return unresolvedReason();
  }

  /**
   * MOR-1448: the fix-round F1 caveat as ONE operator-legible sentence,
   * replacing the old `TX target {status}: {reason}` contract-vocabulary
   * concatenation (raw field/code words leaking straight into the operator
   * UI). Review round F4: the tri-state `status` is no longer interpolated
   * as a raw English enum word into (in particular) the ru-RU sentence —
   * that produced "частота передачи — unknown: …", an English word stranded
   * mid-Russian-prose. Instead each non-`'allowed'` status picks its OWN
   * catalog key, so the verdict is still stated explicitly (rule 1 — never
   * softened or hidden) but as actual language in every locale: `denied`
   * reads as "your actual transmit frequency is outside the listed ranges",
   * `unknown` as "your actual transmit frequency is unconfirmed" (MOR-5396:
   * information about the band table, never a permission). The `reason`
   * half is still the SAME `txDeniedReason` explanation. Pure string
   * assembly — no gating, dispatch, or state-machine logic touched.
   */
  export function txCaveatMessage(view: RadioViewModel): string {
    const key = view.txPermit.status === 'denied'
      ? 'core.band.tx.caveat.denied'
      : 'core.band.tx.caveat.unknown';
    // MOR-2684: a caveat is a whole sentence, not a slot — an empty reason
    // would leave a dangling ': '. When no reason can be named, the caveat
    // says so with the same plain sentence the reason element's accessible
    // name carries.
    const reason = txDeniedReason(view);
    return t(key, { reason: reason === '' ? unnamedReason() : reason });
  }
</script>

<script lang="ts">
  interface Props {
    view: RadioViewModel;
    handles: BandInstrumentHandles;
    controlLayout?: BandControlLayout;
  }
  let { view, handles, controlLayout }: Props = $props();

  /** Absent group ⇒ this surface renders nothing (S0 optional-group doctrine). */
  let band = $derived(view.band);
  /** Rule (6): with no listed ranges the TX row states no verdict. */
  let rangesListed = $derived(txRangesListed(view));
</script>

{#if band}
  <section
    class="band-surface" data-testid="band-surface" aria-label="Band and frequency entry"
    data-tx-permit-status={view.txPermit.status}
  >
    {#if band.currentBand.availability.structural}
      <p class="band-row" data-testid="band-current" data-observed={usable(band.currentBand)}>
        <span class="band-name">BAND</span>
        <output class="band-value" data-testid="band-current-value">{textOf(band.currentBand)}</output>
      </p>
    {/if}

    <!-- Rule (1). The live fact; `defaultHzTxPermit` is not in scope anywhere
         in this block. MOR-5396: the value is INFORMATION — where the active
         receiver's frequency sits against the ranges listed for this radio
         model — and rule (6) empties it when no ranges are listed. -->
    <p class="band-row" data-testid="band-tx" data-tx={band.currentBandTx}>
      <span class="band-name">TX HERE</span>
      <output data-testid="band-tx-value">{rangesListed ? txHereLabel(band.currentBandTx) : ''}</output>
      {#if rangesListed && band.currentBandTx === 'denied'}
        <!-- MOR-2684: a verdict whose reason cannot be named draws NO visible
             text — never a dash — and carries the plain `unnamedReason()`
             sentence as its accessible name, so a screen reader still
             hears an honest explanation. -->
        {@const txReason = txDeniedReason(view)}
        <span
          data-testid="band-tx-reason"
          {...(txReason === '' ? { 'aria-label': unnamedReason() } : {})}
        >{txReason}</span>
      {:else if rangesListed && view.txPermit.status !== 'allowed'}
        <!-- Fix-round F1: `band.currentBandTx` answers for the ACTIVE
             RECEIVER's frequency; `view.txPermit` answers for the TX TARGET
             and can disagree (e.g. under split). Before the fix this
             disagreement was visible only in `data-tx-permit-status` — an
             operator reading the text saw an unqualified "TX HERE: allowed". -->
        <span data-testid="band-tx-caveat">{txCaveatMessage(view)}</span>
      {/if}
    </p>

    {#if controlLayout}
      {@render controlLayout(handles)}
    {:else}
      {@render handles.bandChoice()}
      {@render handles.frequencyEntry()}
    {/if}
  </section>
{/if}

<style>
  /* Structure only — a design language owns colour and must never become the
     sole state channel (MOR-977, forced-colors). Nothing here animates. */
  .band-surface { display: flex; flex-direction: column; gap: 0.25rem; }
  .band-row { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0.5rem; margin: 0; }
  .band-name { min-width: 7ch; }
  .band-value { display: inline-block; min-width: 8ch; font-variant-numeric: tabular-nums; }
  /* MOR-5396: the fallback band-choice keys render through
   * `BandInstrumentHost`, whose status slot reserves the measured widest
   * catalog word in `--band-permit-status-width`. That measurement is one
   * sub-pixel-quantized `getBoundingClientRect` per page load, and the
   * reworded listed/not-listed pair sits near an integer boundary: the
   * Linux CI render measured 55 in one load and 56 in the next for the
   * same caption, and a bare `ceil` flips the box. Rounding the reservation
   * up to an even-pixel grid absorbs the jitter — every load in the same
   * font lands in the same bucket — while the slot still tracks the
   * catalog words. Older engines without `round()` drop this rule and keep
   * the host's own reservation. */
  .band-surface :global(.permit-status) {
    min-width: round(up, var(--band-permit-status-width), 2px);
  }
  /* Second channel beside `data-observed`/`data-tx`, never the only one: the
     rendered word itself is the primary one and survives forced-colors. */
  [data-observed='false'] { font-style: italic; }
</style>
