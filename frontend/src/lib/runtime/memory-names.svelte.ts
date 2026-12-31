import type { MemoryEntryDto } from '$lib/types/memory-list';

/**
 * MOR-5861 — the names of the radio's memory channels this page has read.
 *
 * A radio that cannot report its memory mode reports no channel name either:
 * the tag of a channel recalled through RigPlane takes the name from the
 * list the channel was picked from. One list, replaced as a whole with the
 * book it came from, so a name never outlives its radio.
 *
 * The list is scoped to the (control session, provider generation) pair the
 * memory book itself is keyed on: a read-only host (Dual SDR Face) never
 * publishes, so without the pair the previous session's names would still
 * answer a reconnected server's recall of the same group and channel — the
 * generation counter restarts from zero in every `StateStore` instance, so
 * the generation alone cannot tell the two stations apart. A scope-less
 * publish and a scope-less lookup still match — the pre-scope behaviour for
 * servers that omit the generation — but any two known pairs must be equal
 * to match.
 */
let names = $state.raw<ReadonlyMap<string, string>>(new Map());
let namesGeneration = $state.raw<number | null>(null);
let namesSessionEpoch = $state.raw<number | null>(null);

export function publishMemoryNames(
  entries: readonly MemoryEntryDto[],
  providerGeneration: number | null,
  sessionEpoch: number | null,
): void {
  names = new Map(entries.flatMap((entry) => {
    const name = entry.name?.trim();
    return name ? [[`${entry.group}/${entry.channel}`, name] as const] : [];
  }));
  namesGeneration = providerGeneration;
  namesSessionEpoch = sessionEpoch;
}

export function knownMemoryName(
  group: number | null,
  channel: number | null,
  providerGeneration: number | null,
  sessionEpoch: number | null,
): string | null {
  if (group === null || channel === null) return null;
  if (namesGeneration !== providerGeneration) return null;
  if (namesSessionEpoch !== sessionEpoch) return null;
  return names.get(`${group}/${channel}`) ?? null;
}
