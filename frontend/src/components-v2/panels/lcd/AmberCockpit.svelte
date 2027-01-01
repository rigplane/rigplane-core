<script lang="ts">
  import { controlTooltip } from '$lib/i18n/control-tooltip';
  import type { CanvasSurfaceFacts } from '$lib/canvas/canvas-surface.svelte';
  import { audioScopeFactsRevision, audioScopePassbandView, audioScopeProjection } from '$lib/runtime/adapters/scope-adapter';
  import { scopeSubscriptionSurface } from '$lib/runtime/scope-view';
  import { onDestroy } from 'svelte';
  import {
    bindVfoTunerContext, deriveAmberCockpitProps,
    getAmberCockpitHandlers, getVfoHandlers,
  } from '$lib/runtime/adapters/panel-adapters';
  import {
    toTxProps, toRitXitProps, toVfoOpsProps, toMeterProps,
    toDspProps, toFilterProps, formatPreLabel, memoryChannelTag,
  } from '$lib/runtime/props/panel-props';
  import { preampChoicesFor } from '$lib/radio/preamp-band-groups';
  import AmberFrequency from './AmberFrequency.svelte';
  import MemoryTag from '../../../primitives/memory-tag/MemoryTag.svelte';
  import { activeTuneReceiver } from '../../wiring/dual-receiver-strips';
  import AmberSmeter from './AmberSmeter.svelte';
  import AmberAfScope from './AmberAfScope.svelte';
  import AmberFilterGhost from './AmberFilterGhost.svelte';
  import AmberIndStrip from './AmberIndStrip.svelte';
  import AmberTelemetryStrip from './AmberTelemetryStrip.svelte';
  import AmberMemoryStrip from './AmberMemoryStrip.svelte';
  import type { IndToken } from './AmberIndStrip.svelte';
  import { presentationResources, runtime } from '$lib/runtime/frontend-runtime';
  import { getManagedAppTxController } from '$lib/runtime/tx-controller/managed-app-host';
  import { projectAgcReadback } from '$lib/runtime/adapters/radio-view-model-adapter';
  import { sMeterStop } from '$lib/radio/s-meter-stop';
  import { sMeterStopTitle } from '../../../semantic/s-meter-stop-text';
  import { isFieldAvailable } from '$lib/state/field-status';
  import { levelFormatsBelowMax } from '../../../semantic/format-level';
  import { RF_FRONT_END_LEVELS } from '../../../semantic/rf-front-end-instruments';
  import { txClaim } from '../../../semantic/rx-tx-surface';
  import { formatOffsetKHz } from '../rit-utils';
  import { finiteValue } from '../../../primitives/reading-text';

  const handlers = getAmberCockpitHandlers();
  const vfoHandlers = getVfoHandlers();
  const vfoContext = bindVfoTunerContext();

  // MOR-429: gate per-receiver indicators on fieldStatus availability so an
  // unobserved/default value is never presented as a confirmed reading (a stale
  // observed value stays available — owner ruling R29, 2026-09-07).
  // The cockpit's VFO A strip always renders MAIN, VFO B always SUB, so each
  // token gates on its own receiver path (e.g. `main.agc` / `sub.agc`).
  function rxAvailable(rxKey: 'main' | 'sub', field: string): boolean {
    return isFieldAvailable(radioState, `${rxKey}.${field}`);
  }

  // Band lookup by frequency (LCD-specific)
  const BANDS: [string, number, number][] = [
    ['160m', 1800000, 2000000],
    ['80m',  3500000, 4000000],
    ['60m',  5351500, 5366500],
    ['40m',  7000000, 7300000],
    ['30m',  10100000, 10150000],
    ['20m',  14000000, 14350000],
    ['17m',  18068000, 18168000],
    ['15m',  21000000, 21450000],
    ['12m',  24890000, 24990000],
    ['10m',  28000000, 29700000],
    ['6m',   50000000, 54000000],
    ['4m',   70000000, 70500000],
    ['2m',   144000000, 148000000],
    ['70cm', 420000000, 450000000],
    ['MW',   530000, 1710000],
    ['SW',   2300000, 30000000],
  ];
  function freqToBand(hz: number): string {
    for (const [name, lo, hi] of BANDS) {
      if (hz >= lo && hz <= hi) return name;
    }
    if (hz >= 88000000 && hz <= 108000000) return 'FM';
    if (hz >= 108000000 && hz <= 137000000) return 'AIR';
    return '';
  }

  let cockpitProps = $derived(deriveAmberCockpitProps());
  let radioState = $derived(cockpitProps.radioState);
  let caps = $derived(cockpitProps.caps);
  let hasCap = $derived(cockpitProps.hasCapability);

  // ── Adapter-derived state ──
  let tx = $derived(toTxProps(radioState, caps));
  let ritXit = $derived(toRitXitProps(radioState, caps));
  let vfoOps = $derived(toVfoOpsProps(radioState, caps));
  let meter = $derived(toMeterProps(radioState, caps));
  let dsp = $derived(toDspProps(radioState, caps));
  let filterProps = $derived(toFilterProps(radioState, caps));

  // MOR-2855. Safety invariant R9: the LCD's whole TX look takes its truth
  // from the App-owned managed TX controller — the SAME source as the
  // authoritative global lamp (MOR-1008/MOR-1059) and the meters dock
  // (MOR-1235) — and never from `state.ptt`, a command/readback echo that
  // reads RX while the key is still down and disappears while a release is
  // still owed. Predicate is RadioLayout's own, verbatim; fail closed.
  const txCtl = getManagedAppTxController();
  let txState = $state.raw(txCtl.snapshot());
  const stopWatchingTx = txCtl.subscribe((next) => { txState = next; });
  onDestroy(() => stopWatchingTx());
  let managedTxActive = $derived(
    txState.radioTx === 'on' || txState.txRisk === 'confirmed-on' || txState.txRisk === 'uncertain',
  );
  // MOR-5433 round 2: the TX INDICATOR follows the readback, not the
  // command (`txClaim`, the one shared rule) — `TX` only once the readback
  // says on. Meter relevance above stays on `managedTxActive`: while our
  // key is outstanding the transmitter may be live, so TX meters stay
  // relevant even before the readback confirms.
  let txLampClaim = $derived(txClaim(txState));
  let managedTxClaimed = $derived(
    txLampClaim === 'on-air' || txLampClaim === 'unconfirmed' || txLampClaim === 'owed' || txLampClaim === 'owed-on-air',
  );
  // MOR-5457: only a confirmed readback earns the red `TX` chip; an owed
  // or unconfirmed claim reads explicitly uncertain, never as confirmed.
  let txChipUncertain = $derived(txLampClaim === 'unconfirmed' || txLampClaim === 'owed');
  let txChipConfirmed = $derived(txLampClaim === 'on-air' || txLampClaim === 'owed-on-air');

  // MOR-1409 A14: `panel-props`' honesty-hardened projections default an
  // unobserved reading to `Number.NaN` instead of a plausible-looking
  // stand-in (`ritXit.ritOffset`, `meter.rfPower`/`swr`/`alc`/`comp`,
  // `filterProps.filterWidth` — plan §4.1/§4.2, correction `5247684776`).
  // Three choke-point guards below keep that honest `NaN` from ever
  // reaching a render path as a formatted "NaN" string or — worse, for the
  // meter pipeline — a silently plausible full-scale reading
  // (`meter-utils.ts`'s `piecewise()` clamp-and-fallthrough shape). Guards
  // live here, at the owner-file boundary, never inside the frozen
  // consumer components (`AmberSmeter`/`AmberFilterGhost`) or helpers
  // (`meter-utils.ts`/`rit-utils.ts`/`smeter-scale.ts`) — adding a guard
  // there would make a third/fourth production owner, contradicting
  // ruling `5247582313`'s exactly-two-owner scope (plan §4.3 option (a)).

  // Meter-format guard: fall back to the always-safe raw S-meter branch
  // (never routed through the NaN-honesty projection) rather than
  // re-fabricating the old `?? 0` default, which would silently defeat the
  // whole migration. Source and value are derived together so the
  // `<AmberSmeter source=…>` label never disagrees with what `value` holds.
  function meterSourceIsFinite(source: MeterSource): boolean {
    switch (source) {
      case 'PO': return Number.isFinite(meter.rfPower);
      case 'SWR': return Number.isFinite(meter.swr);
      case 'ALC': return Number.isFinite(meter.alc);
      case 'COMP': return Number.isFinite(meter.comp);
      default: return true; // 'S' — raw field read, outside this projection
    }
  }

  // RIT-offset guard: `formatOffsetKHz()` (rit-utils.ts, frozen) has no NaN
  // branch and renders the literal "−NaN kHz" on an unobserved offset.
  // MOR-2673: unread renders as an empty unlit segment, never a dash run.
  let ritOffsetLabel = $derived(
    Number.isFinite(ritXit.ritOffset) ? formatOffsetKHz(ritXit.ritOffset) : '',
  );

  // Filter-ratio guard: `AmberFilterGhost`/`AmberAfScope` (frozen) compute
  // `filterWidth / filterWidthMax` with no NaN handling. `0` is a
  // non-plausible, geometrically degenerate placeholder (collapses the
  // ratio to the floor) — not a re-fabrication of the old 2400 Hz stand-in.
  let safeFilterWidth = $derived(
    Number.isFinite(filterProps.filterWidth) ? filterProps.filterWidth : 0,
  );

  // ── LCD-specific derivations (no adapter equivalent) ──
  let rx = $derived(radioState?.active === 'SUB' ? radioState?.sub : radioState?.main);
  let subSValue = $derived(finiteValue(radioState?.sub?.sMeter));

  type MeterSource = 'S' | 'PO' | 'SWR' | 'ALC' | 'COMP';
  const METER_SOURCES: MeterSource[] = ['S', 'PO', 'SWR', 'ALC', 'COMP'];
  let userMeterSource = $state<MeterSource>('S');

  // Auto-switch to PO during TX if user hasn't selected a TX meter
  let activeMeterSource = $derived<MeterSource>(
    managedTxActive && userMeterSource === 'S' ? 'PO' : userMeterSource
  );

  // The source actually safe to display — falls back to 'S' when the
  // user-selected (or TX-auto-switched) source's field is unobserved.
  let effectiveMeterSource = $derived<MeterSource>(
    meterSourceIsFinite(activeMeterSource) ? activeMeterSource : 'S'
  );

  let meterValue = $derived.by(() => {
    switch (effectiveMeterSource) {
      case 'PO': return meter.rfPower;
      case 'SWR': return meter.swr;
      case 'ALC': return meter.alc;
      case 'COMP': return meter.comp;
      default: return finiteValue(rx?.sMeter);  // active receiver, not always main
    }
  });

  function cycleMeterSource() {
    const idx = METER_SOURCES.indexOf(userMeterSource);
    userMeterSource = METER_SOURCES[(idx + 1) % METER_SOURCES.length];
  }

  // LCD-specific derivations
  let notchActive = $derived(dsp.notchMode === 'manual');
  let lockActive = $derived(radioState?.dialLock ?? false);
  let contourLevel = $derived(rx?.contour ?? 0);
  let dataActive = $derived(!!rx?.dataMode);

  let fftGeometry = $state.raw<import('$lib/runtime/scope-frame').ScopeGeometry | null>(null);
  // MOR-5865: bound to the frame in hand — the facts as they were when its
  // bins arrived, never the latest control state (a retune does not relabel a
  // retained bin).
  let fftProjection = $state.raw<import('$lib/runtime/scope-frame').ScopeAudioProjection | null>(null);
  let fftBandwidth = $state<number | undefined>(undefined);
  let surfaceFacts = $state<CanvasSurfaceFacts | null>(null);
  let fftPush: ((data: Uint8Array | null) => void) | null = null;
  let showFft = $derived(cockpitProps.hasAudioFft);

  // ── Indicator token arrays ──
  // globalTokens: radio-wide status indicators for the top global strip
  let globalTokens = $derived<IndToken[]>([
    // MOR-2855: shown for a TX-capable radio (`hasTx`), never gated on the
    // ptt reading's availability — the chip must stay visible exactly while
    // the echo is stale or gone, when the managed snapshot is the only TX
    // truth left.
    ...(tx.hasTx ? [{
      id: 'tx' as const, label: txChipUncertain ? 'TX…' : 'TX', active: managedTxClaimed,
      variant: txChipConfirmed ? ('tx' as const) : undefined,
    }] : []),
    ...(hasCap('vox') && tx.voxAvailable
      ? [{ id: 'vox' as const, label: 'VOX', active: tx.voxActive }] : []),
    ...(hasCap('compressor') && tx.compAvailable ? [{
      id: 'proc' as const,
      // MOR-2683: a known compressor state with an unread level keeps the
      // bare key — the availability gate keeps a missing reading's level
      // off, and `Number.isFinite` guards toTxProps' NaN sentinel, so an
      // unreported level can never print "PROC 0" (or "PROC NaN"). The chip
      // reserves 8ch (`reserveSlot` → AmberIndStrip) — the widest text it
      // prints is `PROC 255` — so a level arriving never moves a neighbour.
      label: tx.compActive && tx.compLevelAvailable && Number.isFinite(tx.compLevel)
        ? `PROC ${tx.compLevel}` : 'PROC',
      active: tx.compActive,
      reserveSlot: 8,
    }] : []),
    ...(hasCap('tuner') && tx.atuAvailable ? [{
      id: 'atu' as const,
      label: tx.atuTuning ? 'TUNE' : 'ATU',
      active: tx.atuActive,
      variant: tx.atuTuning ? ('tuning' as const) : undefined,
    }] : []),
    ...(hasCap('split') && isFieldAvailable(radioState, 'split')
      ? [{ id: 'split' as const, label: 'SPLIT', active: vfoOps.splitActive }] : []),
    ...(hasCap('dial_lock') && isFieldAvailable(radioState, 'dialLock')
      ? [{ id: 'lock' as const, label: 'LOCK', active: lockActive }] : []),
    ...(dataActive ? [{ id: 'data' as const, label: 'DATA', active: true }] : []),
    ...(hasCap('ip_plus') && rxAvailable(radioState?.active === 'SUB' ? 'sub' : 'main', 'ipplus') ? [{
      // IP+ is a per-receiver setting on IC-7610 (codex P2 on PR #906).
      // Bind to the active RX so SUB's IP+ state is reflected when SUB is active.
      id: 'ipPlus' as const, label: 'IP+', active: rx?.ipplus ?? false,
    }] : []),
  ]);

  // MOR-2537: `projects FTX-1 read-back 5 to AGC AUTO on %s`, `renders no
  // numeric text for an unprojectable code on %s`, and `renders unread AGC as
  // a bare unlit chip on %s` pin this shared projection and unread convention.
  function agcLabelFor(agcMode: number | null | undefined): string {
    if (agcMode == null) return 'AGC';
    const value = projectAgcReadback(caps, agcMode).indicatorValue;
    return value === undefined ? 'AGC' : `AGC ${value}`;
  }

  // Owner ruling 2026-09-23 (MOR-2546, extends #3591 to the LCD faces): the
  // RFG annunciator lights only while RF gain is REDUCED, decided on the
  // displayed percentage — the same `levelFormatsBelowMax` rounding the VFO
  // deck applies, over the same 0..1 fraction domain (`RF_FRONT_END_LEVELS[0]`;
  // the snapshot path normalizes `rfGain` to [0, 1]). At a displayed 100%,
  // and while the value is null, the chip prints no text, keeps its
  // reserved slot (`reserveSlot` → AmberIndStrip), and is aria-hidden.
  function rfgLabelFor(rfGain: number | null | undefined): string {
    return rfGain != null
      && levelFormatsBelowMax(rfGain, RF_FRONT_END_LEVELS[0][2], RF_FRONT_END_LEVELS[0][3])
      ? 'RFG' : '';
  }

  // Per-receiver token builder — gates every indicator on fieldStatus
  // availability (MOR-429). Unavailable fields are suppressed entirely rather
  // than shown as confirmed defaults; AGC in particular no longer emits
  // `active: true` when `${rxKey}.agc` is missing.
  function vfoTokens(rxKey: 'main' | 'sub'): IndToken[] {
    const rxState = radioState?.[rxKey];
    const rfgLabel = rfgLabelFor(rxState?.rfGain);
    return [
      ...(hasCap('attenuator') && rxAvailable(rxKey, 'att') ? [{
        id: 'att' as const, label: 'ATT', active: (rxState?.att ?? 0) > 0,
      }] : []),
      ...(hasCap('preamp') && rxAvailable(rxKey, 'preamp') ? [{
        id: 'pre' as const,
        // MOR-1529: profile-declared `[preamp].labels` (e.g. FTX-1's
        // IPO/AMP1) instead of hardcoding that Yaesu vocabulary for every
        // radio — most Icom profiles declare no preamp labels at all, so
        // this falls back to `formatPreLabel`'s generic OFF/P{n}, matching
        // `toRfFrontEndProps`'s `preOptions` for the same radios. MOR-6247:
        // resolved for this receiver's tuned frequency, like `preOptions`.
        label: formatPreLabel(rxState?.preamp ?? 0, preampChoicesFor(caps, rxState?.freqHz).labels),
        active: true,
      }] : []),
      ...(hasCap('digisel') && rxAvailable(rxKey, 'digisel') ? [{
        id: 'digisel' as const, label: 'DIGI-SEL', active: rxState?.digisel ?? false,
      }] : []),
      ...(hasCap('nb') && rxAvailable(rxKey, 'nb') ? [{
        id: 'nb' as const,
        label: (rxState?.nb ?? false)
          ? `NB ${rxState?.nbLevel ?? 0}` : 'NB',
        active: (rxState?.nb ?? false),
      }] : []),
      ...(hasCap('nr') && rxAvailable(rxKey, 'nr') ? [{
        id: 'nr' as const,
        label: (rxState?.nr ?? false)
          ? `NR ${rxState?.nrLevel ?? 0}` : 'NR',
        active: (rxState?.nr ?? false),
      }] : []),
      ...(hasCap('contour') && rxAvailable(rxKey, 'contour') ? [{
        id: 'cont' as const, label: 'CONT',
        active: (rxState?.contour ?? 0) > 0,
      }] : []),
      ...(hasCap('notch') ? [
        ...(rxAvailable(rxKey, 'manualNotch')
          ? [{ id: 'notch' as const, label: 'NOTCH', active: rxState?.manualNotch ?? false }]
          : []),
        ...(rxAvailable(rxKey, 'autoNotch')
          ? [{ id: 'anf' as const, label: 'ANF', active: rxState?.autoNotch ?? false }]
          : []),
      ] : []),
      ...(rxAvailable(rxKey, 'agc')
        ? [{
          id: 'agc' as const,
          label: agcLabelFor(rxState?.agc),
          active: rxState?.agc != null,
        }]
        : []),
      ...(hasCap('rf_gain') && rxAvailable(rxKey, 'rfGain') ? [{
        id: 'rfg' as const,
        label: rfgLabel,
        active: rfgLabel !== '',
        reserveSlot: true,
      }] : []),
      ...(hasCap('squelch') && rxAvailable(rxKey, 'squelch') ? [{
        id: 'sql' as const, label: 'SQL', active: (rxState?.squelch ?? 0) > 0,
      }] : []),
    ];
  }

  // vfoATokens: per-receiver indicators for VFO A (main)
  let vfoATokens = $derived<IndToken[]>([
    ...vfoTokens('main'),
    ...(hasCap('rit') && ritXit.hasRit ? [{
      id: 'rit' as const, label: 'RIT', active: ritXit.ritActive,
    }] : []),
  ]);

  // vfoBTokens: per-receiver indicators for VFO B (sub)
  let vfoBTokens = $derived<IndToken[]>(vfoTokens('sub'));

  // Scope subscription — delegates lifecycle to ScopeController (ADR INV-2, INV-5)
  $effect(() => {
    if (!showFft) return;

    runtime.scope.registerPresentationDriver(presentationResources);
    const lease = presentationResources.acquire('audio-fft', 'AmberCockpit');
    // MOR-4270: one stream sink — pixels go straight to the canvas push,
    // the rarely-changing bandwidth is a geometry fact.
    const stream = runtime.scope.stream('audio_fft');
    let hasPixels = false;
    const clearPixels = () => { if (hasPixels) fftPush?.(null); hasPixels = false; };
    const stopGeometry = stream.geometry.subscribe((geometry) => {
      fftGeometry = geometry;
      if (geometry === null) { clearPixels(); fftProjection = null; }
      fftBandwidth = geometry && geometry.view.endHz > geometry.view.startHz
        ? geometry.view.endHz - geometry.view.startHz : undefined;
    });
    const unsubscribe = stream.subscribe((frame) => {
      hasPixels = frame.pixels !== null; fftPush?.(frame.pixels);
      fftProjection = audioScopeProjection(fftGeometry, runtime.state, runtime.caps, frame);
    });
    let released = false;
    return () => {
      if (released) return;
      released = true;
      clearPixels();
      unsubscribe();
      stopGeometry();
      presentationResources.release(lease);
    };
  });

  // Record active-receiver frequency changes into the local QSY history
  // ring buffer (#836). The handler delegates to `recordQsy()` in the
  // adapter, which preserves the store-internal debounce + Δ ≥ 500 Hz
  // filter so dial-hunting doesn't pollute the buffer.
  $effect(() => {
    const freq = rx?.freqHz ?? 0;
    const mode = rx?.mode ?? '';
    handlers.onTuningChange(freq, mode);
  });

  function handleQsyRecall(freqHz: number, mode: string): void {
    const view = vfoContext.read().view;
    const receiver = activeTuneReceiver(view);
    if (receiver === null || !Number.isSafeInteger(freqHz) || freqHz <= 0) return;
    if (mode !== '') {
      const modeFilter = view?.modeFilter;
      if (!modeFilter || !modeFilter.currentMode.availability.operational
        || !modeFilter.modeChoices.includes(mode)) return;
    }
    vfoHandlers.onFreqChange(freqHz, receiver);
    if (mode !== '') vfoHandlers.onModeChange(mode, receiver);
  }

  // ── Peer cockpit derivations ──
  // In the dual-cockpit peer layout, column A always = main VFO, column B always = sub VFO.
  // We derive main/sub data directly so each column has stable data regardless of active state.
  let mainFreqHz = $derived(radioState?.main?.freqHz ?? 0);
  let mainMode = $derived(radioState?.main?.mode ?? '');
  let mainFilter = $derived(radioState?.main?.filter ?? '');
  let mainBand = $derived(freqToBand(mainFreqHz));
  // MOR-5759: the main VFO's memory tag, from the one shared derivation.
  let memoryTag = $derived(memoryChannelTag(radioState));
  let mainSMeter = $derived(finiteValue(radioState?.main?.sMeter));

  let subVfoFreqHz = $derived(radioState?.sub?.freqHz ?? 0);
  let subVfoMode = $derived(radioState?.sub?.mode ?? '');
  let subVfoFilter = $derived(radioState?.sub?.filter ?? '');
  let subVfoBand = $derived(freqToBand(subVfoFreqHz));

  // MOR-2673 (review F1 + quick follow-up): the reserved mode-box width is
  // derived from the mounted profile's own catalogs (`caps.modes`,
  // `caps.filters`) — the widest text the box prints is the longest mode
  // label plus the optional ` ${filter}` suffix: one space plus the widest
  // filter index text (FTX-1 "DATA-FM-N" + " 1" = 11 glyphs, IC-7300
  // "RTTY-R 1" = 8 glyphs), never a hardcoded constant. Each glyph also
  // carries the rule's 1px letter-spacing, and `box-sizing: content-box`
  // keeps the padding/border out of the reservation, so the slot is
  // `calc(Nch + Npx)` for N glyphs — widest in every state. Fixed for the
  // session: it changes only when the capabilities load, never when a
  // reading arrives.
  let modeBoxMinWidth = $derived.by(() => {
    let longestMode = 0;
    for (const mode of caps?.modes ?? []) {
      if (mode.length > longestMode) longestMode = mode.length;
    }
    if (longestMode === 0) return undefined;
    const filterCount = caps?.filters?.length ?? 0;
    const filterDigits = Math.max(1, String(filterCount).length);
    const glyphs = longestMode + 1 + filterDigits;
    return `calc(${glyphs}ch + ${glyphs}px)`;
  });
  // MOR-5718: the mode is a READING, not a member of the mode catalog. A
  // provider that declares no catalog (an external rigctld publishes
  // `modes: []`) still reports the mode the radio is on, so the box is
  // drawn whenever the capabilities are known and a mode is read — without
  // a reservation, because there is no catalog to reserve from. Until the
  // capabilities are known nothing is drawn (MOR-2673, above).
  let modeCatalogKnown = $derived(caps !== null);

  // Active state per column: A active when main is the active receiver
  let vfoAActive = $derived(radioState?.active !== 'SUB');
  let vfoBActive = $derived(radioState?.active === 'SUB');

  // Meter for main VFO cockpit (always main, but source follows active-meter logic).
  // During TX, the meter shows radio-global TX telemetry (PO/SWR/ALC/COMP) — this
  // must win over the receiver-active check so the cockpit never loses TX feedback
  // when SUB is the active RX (VFO B's meter is suppressed during TX by design).
  let mainMeterValue = $derived.by(() => {
    if (managedTxActive) return meterValue;     // TX: radio-global telemetry
    if (vfoAActive) return meterValue;          // RX + A active: use adapter-derived meter
    return mainSMeter;                          // RX + B active: show A's own S-meter
  });
  let mainMeterSource = $derived<MeterSource>(
    managedTxActive || vfoAActive ? effectiveMeterSource : 'S',
  );
</script>

<!--
  Grid scaffold (issue #891 / plan §3.2 Variant B):
  - Dual-RX: two equal columns (vfo-a | vfo-b), full-width scope below, full-width aux below that.
  - Single-RX: single column (vfo-a), scope, aux.
  - VFO A = always MAIN receiver; VFO B = always SUB receiver.
  - Active receiver indicated by --lcd-alpha-active tokens; inactive by --lcd-alpha-inactive.
  - Font size identical for A and B — only ink alpha changes (no scaleY demotion).
  - Indicators (status tokens) placed in aux row, full-width in both modes.
-->
<div class="amber-lcd" class:tx-active={managedTxClaimed}>
  <div class="lcd-screen" class:dual={cockpitProps.hasDualReceiver}>
    <div class="lcd-scanlines"></div>

    <!-- ═══ Global indicator strip (TX/VOX/PROC/ATU/SPLIT/LOCK/DATA/IP+) ═══ -->
    <div style:grid-area="global">
      <AmberIndStrip zone="global" tokens={globalTokens} />
    </div>

    <!-- ═══ VFO A cockpit (main receiver — always left/full column) ═══ -->
    <div
      class="lcd-vfo-col lcd-vfo-a"
      class:inactive={!vfoAActive}
      style:grid-area="vfo-a"
    >
      <!-- VFO tag + freq + badges (subgrid row 1) -->
      <div class="lcd-vfo-row lcd-vfo-main">
        <span class="vfo-tag">
          [A]<span class="vfo-dot" class:active={vfoAActive}>●</span>
        </span>
        <div class="vfo-freq">
          <AmberFrequency freqHz={mainFreqHz} size="large" />
        </div>
        <div class="vfo-badges">
          <!-- MOR-2673: inline min-width derived from the profile's catalogs.
               The App mounts this skin before the capabilities fetch lands
               (App.svelte resolves the presentation without waiting for
               runtime.bootstrap), so the box is not drawn at all until the
               mode catalog is known — it appears once, with its reservation,
               and then never changes width when a reading arrives.
               MOR-5718: with no catalog to reserve from, it is drawn once
               the capabilities are known and a mode is read. -->
          {#if modeBoxMinWidth || (modeCatalogKnown && mainMode)}
            <span class="vfo-mode-box" style:min-width={modeBoxMinWidth}>{mainMode}{mainFilter ? ` ${mainFilter}` : ''}</span>
          {/if}
          {#if mainBand}
            <span class="vfo-band-box">{mainBand}</span>
          {/if}
          {#if memoryTag}
            <!-- MOR-5853: the one derivation's tag, drawn by the shared
                 `MemoryTag`, which takes what the badges line leaves. -->
            <span class="vfo-band-box vfo-mem-box"><MemoryTag tag={memoryTag} /></span>
          {/if}
        </div>
      </div>

      <!-- Meter A (main receiver) -->
      <div class="lcd-meter-row" title={mainMeterSource === 'S'
        ? sMeterStopTitle(sMeterStop(caps, vfoAActive ? rx : radioState?.main)) : undefined}>
        <AmberSmeter value={mainMeterValue} txActive={managedTxActive} source={mainMeterSource} />
        {#if vfoAActive}
          <!-- The row's AGC-off note belongs to the meter; this key has its own tooltip. -->
          <button class="lcd-meter-src-btn" title={controlTooltip('meterSource')} onclick={cycleMeterSource}>{mainMeterSource}</button>
        {/if}
      </div>

      <!-- RIT / XIT offset (inline within cockpit, collapses when inactive) -->
      {#if (ritXit.hasRit && ritXit.ritActive) || (ritXit.hasXit && ritXit.xitActive)}
        <div class="lcd-rit-row">
          <span class="rit-label">{ritXit.hasRit && ritXit.ritActive ? 'RIT' : 'XIT'}</span>
          <span class="rit-value">{ritOffsetLabel}</span>
        </div>
      {/if}

      <!-- Per-VFO indicator strip for VFO A (main receiver) -->
      <AmberIndStrip zone="perVfo" tokens={vfoATokens} />
    </div>

    <!-- ═══ VFO B cockpit (sub receiver — equal peer on dual-RX) ═══ -->
    {#if cockpitProps.hasDualReceiver}
      <div
        class="lcd-vfo-col lcd-vfo-b"
        class:inactive={!vfoBActive}
        style:grid-area="vfo-b"
      >
        <!-- VFO tag + freq + badges -->
        <div class="lcd-vfo-row lcd-vfo-main">
          <span class="vfo-tag">
            [B]<span class="vfo-dot" class:active={vfoBActive}>●</span>
          </span>
          <div class="vfo-freq">
            <AmberFrequency freqHz={subVfoFreqHz} size="large" />
          </div>
          <div class="vfo-badges">
            {#if subVfoMode && modeCatalogKnown}
              <span class="vfo-mode-box" style:min-width={modeBoxMinWidth}>{subVfoMode}{subVfoFilter ? ` ${subVfoFilter}` : ''}</span>
            {/if}
            {#if subVfoBand}
              <span class="vfo-band-box">{subVfoBand}</span>
            {/if}
          </div>
        </div>

        <!-- Meter B (sub receiver — full-size, same as A) -->
        <div class="lcd-meter-row" title={sMeterStopTitle(sMeterStop(caps, radioState?.sub))}>
          {#if !managedTxActive}
            <AmberSmeter value={subSValue} source="S" />
          {/if}
        </div>

        <!-- Per-VFO indicator strip for VFO B (sub receiver) -->
        <AmberIndStrip zone="perVfo" tokens={vfoBTokens} />
      </div>
    {/if}

    <!-- ═══ Scope / Filter-viz (full-width) ═══ -->
    <div class="lcd-filter-row" style:grid-area="scope">
      {#if showFft}
        <div class="lcd-scope-strip" use:scopeSubscriptionSurface={{
          stream: runtime.scope.stream('audio_fft'), receiver: null, facts: showFft ? surfaceFacts : null, view: audioScopePassbandView(radioState, caps),
          revision: audioScopeFactsRevision(radioState, caps),
        }}>
          <AmberAfScope
          onSurfaceChange={(facts) => { surfaceFacts = facts; }}
            projection={fftProjection}
              data={null}
              onRegisterPush={(fn) => { fftPush = fn; }}
            filterWidth={safeFilterWidth}
            filterWidthMax={filterProps.filterWidthMax}
            ifShift={filterProps.ifShift}
            contour={contourLevel}
            manualNotch={dsp.notchMode === 'manual'}
            notchFreq={dsp.notchFreq}
            notchFreqDomain={dsp.notchFreqDomain}
            autoNotch={notchActive}
            bandwidth={fftBandwidth}
            compact
            mode="fill"
          />
        </div>
      {:else}
        <!-- Ghost fallback (#919 — mirrors AmberScope #900 integration).
             Prevents the 1fr scope row from rendering as empty amber
             when the radio has no AF-FFT capability. -->
        <AmberFilterGhost
          filterWidth={safeFilterWidth}
          filterWidthMax={filterProps.filterWidthMax}
        />
      {/if}
    </div>

    <!-- ═══ Aux row — memory/QSY (#836) + telemetry (#837) ═══
         Two compact rows stacked in the reserved aux grid-area. Memory
         strip on top (user-initiated recalls), telemetry below (passive
         sparklines). Each row is ~18px tall; the combined aux block
         stays inside `auto` track without encroaching on scope. -->
    <div class="lcd-aux-row" style:grid-area="aux">
      <!-- MOR-7061: a recall tunes and sets the mode, which Core refuses
           on a receive-only radio — the strip is not drawn. Telemetry
           below is passive and stays. -->
      {#if caps?.receiveOnly !== true}
      <AmberMemoryStrip onQsy={handleQsyRecall} />
      {/if}
      <AmberTelemetryStrip />
    </div>

  </div>
</div>

<style>
  .amber-lcd {
    width: 100%;
    height: 100%;
    display: flex;
    align-items: stretch;
    padding: 4px;
    box-sizing: border-box;
    min-height: 0;
    /* Container for narrow-viewport collapse query (issue #894).
       inline-size tracks width only — avoids height-dependency loops. */
    container-type: inline-size;
  }

  .lcd-screen {
    /* Contrast tokens — see plan §2.4. Defaults match MID preset (today's
       visual). `applyLcdContrast()` overrides these inline on mount and
       on every preset change. */
    --lcd-alpha-active: 1;
    --lcd-alpha-inactive: 0.08;
    --lcd-alpha-ghost: 0.06;

    position: relative;
    width: 100%;
    background: #C8A030;
    border: 2px solid #8A7020;
    border-radius: 8px;
    padding: 12px 18px;
    overflow: hidden;
    box-shadow:
      inset 0 0 50px rgba(0, 0, 0, 0.06),
      0 0 8px rgba(0, 0, 0, 0.5);
    min-height: 0;

    /* ── Grid scaffold (issue #892 per-VFO zones) ──
       Single-RX: 1 column, 4 rows (global / vfo-a / scope / aux).
       Dual-RX: 2 equal columns, 4 rows (global / vfo-a vfo-b / scope scope / aux aux).
       Global indicators at top; per-VFO indicators inside each cockpit column. */
    display: grid;
    gap: 6px;
    align-content: start;
    grid-template-columns: minmax(0, 1fr);
    grid-template-rows:
      auto               /* global indicator strip */
      auto               /* vfo-a cockpit */
      minmax(0, 1fr)     /* scope — fills remaining height */
      auto;              /* aux (reserved) */
    grid-template-areas:
      "global"
      "vfo-a"
      "scope"
      "aux";
  }

  .lcd-screen.dual {
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
    grid-template-rows:
      auto               /* global indicator strip full-width */
      auto               /* vfo-a + vfo-b cockpits */
      minmax(0, 1fr)     /* scope full-width — fills remaining height */
      auto;              /* aux (reserved) full-width */
    grid-template-areas:
      "global global"
      "vfo-a  vfo-b"
      "scope  scope"
      "aux    aux";
  }

  .lcd-scanlines {
    position: absolute;
    inset: 0;
    pointer-events: none;
    z-index: 1;
    background: repeating-linear-gradient(
      to bottom,
      transparent 0px,
      transparent 3px,
      rgba(0, 0, 0, 0.03) 3px,
      rgba(0, 0, 0, 0.03) 6px
    );
  }

  /* ── VFO cockpit column ── */
  .lcd-vfo-col {
    display: flex;
    flex-direction: column;
    gap: 4px;
    position: relative;
    z-index: 2;
    min-height: 0;
  }

  /* Inactive column: override --lcd-alpha-active to inactive level.
     Using a CSS class (not inline style) so applyLcdContrast() can
     continue to write --lcd-alpha-active on .lcd-screen without being
     stomped by a more-specific inline style on the column div. */
  .lcd-vfo-col.inactive {
    --lcd-alpha-active: var(--lcd-alpha-inactive);
  }

  /* Separator between A and B cockpits */
  .lcd-screen.dual .lcd-vfo-b {
    border-left: 1px solid rgba(26, 16, 0, calc(var(--lcd-alpha-inactive) * 2));
    padding-left: 10px;
  }

  /* ── VFO rows (freq + badges) ── */
  .lcd-vfo-row {
    display: flex;
    align-items: center;
    gap: 10px;
    position: relative;
    z-index: 2;
  }

  .lcd-vfo-main {
    /* issue #860 pattern: 3-col grid so freq digits cannot overflow into badges.
       Applied to BOTH cockpit columns (A and B) — subgrid + overflow:hidden.
       MOR-5853: the middle column is never narrower than the digits, so the
       badges column takes what is left of the row and the row clips what
       exceeds it. Inside the badges box the memory tag alone gives way (the
       shared `MemoryTag` draws the longest of its forms that fits); the mode
       and band boxes keep their reservation. Nothing wraps. */
    display: grid;
    grid-template-columns: auto minmax(max-content, 1fr) minmax(0, auto);
    gap: 10px;
    flex: 1;
    min-height: 0;
    align-items: center;
    overflow: clip;
  }

  .vfo-badges {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-shrink: 0;
    min-width: 0;
  }

  .vfo-tag {
    font-family: 'JetBrains Mono', 'Courier New', monospace;
    font-size: 22px;
    font-weight: 700;
    color: rgba(26, 16, 0, var(--lcd-alpha-active));
    border: 2px solid rgba(26, 16, 0, calc(var(--lcd-alpha-active) * 0.4));
    border-radius: 4px;
    padding: 0 6px;
    line-height: 1.3;
    flex-shrink: 0;
    display: flex;
    align-items: center;
    gap: 2px;
  }

  .vfo-dot {
    font-size: 10px;
    color: rgba(26, 16, 0, var(--lcd-alpha-inactive));
    transition: color 0.1s;
  }

  .vfo-dot.active {
    color: rgba(26, 16, 0, var(--lcd-alpha-active));
  }

  .vfo-freq {
    flex: 0 1 auto;
    display: flex;
    align-items: center;
    min-width: 0;
    overflow: hidden;
  }

  .vfo-band-box {
    flex-shrink: 0;
    font-family: 'JetBrains Mono', 'Courier New', monospace;
    font-size: 18px;
    font-weight: 700;
    color: rgba(26, 16, 0, var(--lcd-alpha-active));
    letter-spacing: 1px;
    border: 2px solid rgba(26, 16, 0, calc(var(--lcd-alpha-active) * 0.4));
    border-radius: 4px;
    padding: 2px 8px;
    background: rgba(26, 16, 0, var(--lcd-alpha-ghost));
  }

  /* MOR-5853: the memory box keeps the mode and band boxes' look and is the
     badge that gives way: it alone may shrink (`flex: 0 1 auto`) and may
     shrink to nothing (`min-width: 0`); the shared `MemoryTag` inside draws
     the longest of its forms that fits what is left of the badges column. */
  .vfo-mem-box {
    flex: 0 1 auto;
    min-width: 0;
  }

  .vfo-mode-box {
    flex-shrink: 0;
    font-family: 'JetBrains Mono', 'Courier New', monospace;
    font-size: 18px;
    font-weight: 700;
    color: rgba(26, 16, 0, var(--lcd-alpha-active));
    letter-spacing: 1px;
    border: 2px solid rgba(26, 16, 0, calc(var(--lcd-alpha-active) * 0.4));
    border-radius: 4px;
    padding: 2px 8px;
    /* MOR-2673: reserved in EVERY state; the reserved width is the
       profile-derived inline `min-width` (see `modeBoxMinWidth`) — no
       radio-specific constant here. content-box keeps the padding and
       border out of the ch budget, so the slot covers the widest text
       in every state. */
    box-sizing: content-box;
  }

  /* ── S-Meter ── */
  .lcd-meter-row {
    position: relative;
    z-index: 2;
    display: flex;
    align-items: center;
    flex-shrink: 1;
    min-height: 0;
  }
  .lcd-meter-row :global(.lcd-smeter) {
    flex: 1;
  }
  .lcd-meter-src-btn {
    font-family: 'JetBrains Mono', monospace;
    font-size: 10px;
    font-weight: 700;
    color: rgba(26, 16, 0, var(--lcd-alpha-active));
    background: transparent;
    border: 1.5px solid rgba(26, 16, 0, calc(var(--lcd-alpha-active) * 0.3));
    border-radius: 3px;
    padding: 2px 6px;
    margin-right: 4px;
    cursor: pointer;
    min-width: 36px;
    text-align: center;
  }
  .lcd-meter-src-btn:hover {
    border-color: rgba(26, 16, 0, calc(var(--lcd-alpha-active) * 0.5));
  }

  /* ── RIT row (inline within cockpit) ── */
  .lcd-rit-row {
    display: flex;
    gap: 6px;
    align-items: baseline;
    position: relative;
    z-index: 2;
  }

  .rit-label {
    font-family: 'JetBrains Mono', 'Courier New', monospace;
    font-size: 12px;
    font-weight: 700;
    color: rgba(26, 16, 0, calc(var(--lcd-alpha-active) * 0.5));
  }

  .rit-value {
    font-family: 'DSEG7 Classic', monospace;
    font-weight: bold;
    font-size: 16px;
    color: rgba(26, 16, 0, calc(var(--lcd-alpha-active) * 0.6));
    /* MOR-2673: reserved for the widest "−9.99 kHz" reading, so an unread
       empty offset and the first reading keep one width. */
    min-width: 9ch;
  }

  /* ── Filter / AF Scope row (full-width grid cell) ── */
  .lcd-filter-row {
    position: relative;
    z-index: 2;
    min-height: 0;
    min-width: 0;
    overflow: hidden;
  }
  .lcd-scope-strip {
    position: relative;
    z-index: 2;
    width: 100%;
    height: 100%;
    min-height: 0;
  }

  /* ── Aux row (#836 memory / #837 telemetry, stacked) ── */
  .lcd-aux-row {
    display: flex;
    flex-direction: column;
    gap: 3px;
    min-width: 0;
    z-index: 2;
    position: relative;
  }

  /* ── TX glow ── */
  .tx-active .lcd-screen {
    border-color: #5A2000;
    box-shadow:
      inset 0 0 40px rgba(180, 30, 0, 0.08),
      0 0 10px rgba(180, 30, 0, 0.15);
  }

  /* ── Narrow-viewport collapse (issue #894) ──
     When the .amber-lcd container is ≤ 640px wide, collapse the dual-cockpit
     grid to a single column with VFO B stacked below VFO A.
     Desktop (> 640px) is completely unaffected — the rule never fires. */
  @container (max-width: 640px) {
    .lcd-screen.dual {
      grid-template-columns: minmax(0, 1fr);
      /* Explicit 5-track rows — adding vfo-b to the area list without updating
         rows would leave scope on the default auto track and hand the flexible
         minmax(0, 1fr) to vfo-b instead (codex P1 on PR #912). */
      grid-template-rows:
        auto               /* global indicator strip */
        auto               /* vfo-a cockpit */
        auto               /* vfo-b cockpit (stacked) */
        minmax(0, 1fr)     /* scope — keeps the flexible track */
        auto;              /* aux (reserved) */
      grid-template-areas:
        "global"
        "vfo-a"
        "vfo-b"
        "scope"
        "aux";
    }

    /* Remove the side-by-side column separator — it reads as an artifact
       when VFO B is stacked below VFO A instead of beside it. */
    .lcd-screen.dual .lcd-vfo-b {
      border-left: none;
      padding-left: 0;
    }
  }
</style>
