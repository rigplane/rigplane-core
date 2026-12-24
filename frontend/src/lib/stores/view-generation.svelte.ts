// MOR-6363. Every reconnect attempt begins a new provider generation, also
// while the radio stays away. The view and the scope subscription are built
// for a radio, not for an attempt: `ws-client` keeps them through an attempt
// that changes nothing for the user, and drops them when the radio answers
// again or is described differently. This module remembers which generation
// the kept view was built for. Everything that fences commands or readings
// goes on using the generation of the state itself.

interface KeptView {
  /** The generation the view on screen was built for. */
  readonly builtFor: number;
  /** The newest generation proven to describe the same radio; null until its
   *  capabilities have arrived. */
  readonly proven: number | null;
}

let kept = $state.raw<KeptView | null>(null);

/** Keep the view of `shown` while the generation that replaces it is described. */
export function keepView(shown: number): void {
  kept = { builtFor: kept?.builtFor ?? shown, proven: null };
}

/** The kept view now shows the state of `generation`. */
export function proveKeptView(generation: number): void {
  if (kept !== null && kept.proven === null) kept = { ...kept, proven: generation };
}

/** The view is gone; the next one is built for its own generation. */
export function endKeptView(): void {
  kept = null;
}

export function isViewKept(): boolean {
  return kept !== null;
}

/** The view still shows a retired generation, so nothing may act on its behalf. */
export function isKeptViewUnproven(): boolean {
  return kept !== null && kept.proven === null;
}

/** The generation the view showing `generation` was built for. */
export function viewGeneration<T extends number | null | undefined>(generation: T): T | number {
  return typeof generation === 'number' && kept !== null ? kept.builtFor : generation;
}
