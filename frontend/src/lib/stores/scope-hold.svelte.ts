import type { Capabilities } from '../types/capabilities';

// MOR-5983. A main-thread stall longer than the controller lease drops the
// control socket; the page re-claims the lease silently a moment later. While
// the capabilities are gone, the scope surfaces must neither unmount nor lose
// their page-local view state (waterfall REF offset, open MORE panel). So the
// scope facts of the snapshot that the drop cleared are held here and the
// scope presence gates in `capabilities.svelte` answer from them until the
// state that follows the reconnect is committed. The capabilities themselves
// stay null, so every capability and health gate remains fail-closed.

export type ScopeFacts = Pick<
  Capabilities, 'scope' | 'scopeSources' | 'scopeDefaultSourceId' | 'scopeSource'
>;

let heldScope = $state.raw<ScopeFacts | null>(null);
// Plain mirrors of the held state for code that runs while components are torn
// down: a reactive read there can still see the value of an older batch.
let holding = false;
let heldIdentity = '';
let heldMoreOpen = false;
// Changes when the scope surfaces must start from scratch (`{#key}` it).
let scopeViewEpoch = $state(0);

/** Which radio session a snapshot belongs to. */
function identityOf(caps: Capabilities): string {
  return `${caps.model}|${caps.receivers}|${caps.providerGeneration}`;
}

// The capabilities store says where the current snapshot is read from; this
// module cannot import it (the store imports this one).
let currentSnapshot: () => Capabilities | null = () => null;

export function setSnapshotSource(source: () => Capabilities | null): void {
  currentSnapshot = source;
}

/**
 * Hold the scope facts of the current snapshot through a socket drop. Call it
 * before the state teardown, which unmounts the surfaces that read the gates.
 * A call while no snapshot is accepted leaves the held facts alone.
 */
export function holdScope(): void {
  const caps = currentSnapshot();
  if (caps === null) return;
  const { scope, scopeSources, scopeDefaultSourceId, scopeSource } = caps;
  heldScope = { scope, scopeSources, scopeDefaultSourceId, scopeSource };
  heldIdentity = identityOf(caps);
  holding = true;
}

export function heldScopeFacts(): ScopeFacts | null {
  return heldScope;
}

/**
 * A snapshot of another radio session than the held one (another model,
 * receiver count or provider session) ends the hold and rebuilds the scope
 * surfaces, so a view setting made for one radio never lands on the next.
 */
export function noteAcceptedSnapshot(caps: Capabilities): void {
  if (!holding || identityOf(caps) === heldIdentity) return;
  releaseHeldScope();
  scopeViewEpoch += 1;
}

export function isScopeHeld(): boolean {
  return holding;
}

/** Ends the hold; call it once the state that follows the reconnect is committed. */
export function releaseHeldScope(): void {
  heldScope = null;
  holding = false;
  heldMoreOpen = false;
}

export function getScopeViewEpoch(): number {
  return scopeViewEpoch;
}

/** A scope surface that unmounts with its MORE panel open during a hold. */
export function keepMoreOpenThroughHold(): void {
  if (holding) heldMoreOpen = true;
}

/** True once for the first scope surface that mounts after a hold that kept MORE open. */
export function takeHeldMoreOpen(): boolean {
  const open = heldMoreOpen;
  heldMoreOpen = false;
  return open;
}
