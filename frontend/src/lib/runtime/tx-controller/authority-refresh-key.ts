import type { Capabilities } from '$lib/types/capabilities';
import type { ServerState } from '$lib/types/state';

// MOR-2607: the inputs of the managed-transmit authority refresh. The
// managed-transmit document changes only through the authority state (whose
// mutations the server already announces with `managed_transmit_changed`)
// and through `txObservation.observedPtt`. `observedPtt` is projected from
// the separate `global.tx_state.observed_ptt` store path — not from anything
// in this key — and its changes arrive through the same server
// `managed_transmit_changed` event, so the page refetches exactly then.
// `refreshAuthority` also invalidates across provider generations, and the
// page's TX controller behaviour additionally follows the listed capability
// fields.
export interface ManagedTxAuthorityInputs {
  readonly providerGeneration: number | null | undefined;
  readonly caps: Pick<
    Capabilities,
    'tx' | 'audioTx' | 'audioTxRequiredModInputSource' | 'capabilities' | 'vfoScheme' | 'txBands'
  > | null | undefined;
}

/** Project the refresh-relevant TX inputs out of the live radio state. */
export function managedTxAuthorityInputs(
  state: ServerState | null | undefined,
  caps: Capabilities | null | undefined,
): ManagedTxAuthorityInputs {
  return {
    providerGeneration: state?.providerGeneration,
    caps: caps == null
      ? caps ?? null
      : {
        tx: caps.tx,
        audioTx: caps.audioTx,
        audioTxRequiredModInputSource: caps.audioTxRequiredModInputSource,
        capabilities: caps.capabilities,
        vfoScheme: caps.vfoScheme,
        txBands: caps.txBands,
      },
  };
}

/**
 * Serialize the TX inputs so a refresh gate can tell a TX-relevant change
 * from an observation-only frame. Observation counters (`stateRevision`,
 * `freshnessRevision`, `observationSeq`) and unrelated state/caps fields are
 * excluded: an idle page must not refetch on every radio observation
 * (MOR-2607).
 */
export function managedTxAuthorityKey(
  state: ServerState | null | undefined,
  caps: Capabilities | null | undefined,
): string {
  return JSON.stringify(managedTxAuthorityInputs(state, caps));
}

/**
 * Remembers the last refresh key and reports only genuine TX-input changes.
 * The App.svelte effect re-runs on every radio-state replacement (the store
 * swaps the whole state object per frame), so it must compare keys instead
 * of refreshing unconditionally. Plain non-reactive state: the effect holds
 * one instance in a plain `let` and refreshes only when this returns true.
 */
export class ManagedTxAuthorityRefreshGate {
  #lastKey: string | null = null;
  shouldRefresh(nextKey: string): boolean {
    if (nextKey === this.#lastKey) return false;
    this.#lastKey = nextKey;
    return true;
  }
}

export interface ManagedTxAuthorityHost {
  refreshAuthority(providerGeneration: number | null): void;
}

/**
 * The exact call App.svelte's authority effect makes: gate the live radio
 * state and capabilities, then hand the host the current provider
 * generation — `null` when the radio state is gone (a disconnect cleared
 * it), which the host must treat as "generation unknown", not "new radio".
 * Extracted verbatim from the effect so tests drive the same function App
 * drives; the effect still reads `runtime.state`/`runtime.caps` at the
 * call site, so its tracking is unchanged.
 */
export function refreshManagedTxAuthority(
  host: ManagedTxAuthorityHost,
  gate: ManagedTxAuthorityRefreshGate,
  ready: boolean,
  state: ServerState | null | undefined,
  caps: Capabilities | null | undefined,
): void {
  const key = managedTxAuthorityKey(state, caps);
  if (ready && gate.shouldRefresh(key)) {
    host.refreshAuthority(state?.providerGeneration ?? null);
  }
}
