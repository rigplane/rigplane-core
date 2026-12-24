import type { MemoryEntryDto } from '$lib/types/memory-list';

/**
 * MOR-5861 — the names of the radio's memory channels this page has read.
 *
 * A radio that cannot report its memory mode reports no channel name either:
 * the tag of a channel recalled through RigPlane takes the name from the
 * list the channel was picked from. One list, replaced as a whole with the
 * book it came from, so a name never outlives its radio.
 */
let names = $state.raw<ReadonlyMap<string, string>>(new Map());

export function publishMemoryNames(entries: readonly MemoryEntryDto[]): void {
  names = new Map(entries.flatMap((entry) => {
    const name = entry.name?.trim();
    return name ? [[`${entry.group}/${entry.channel}`, name] as const] : [];
  }));
}

export function knownMemoryName(group: number | null, channel: number | null): string | null {
  return group === null || channel === null ? null : names.get(`${group}/${channel}`) ?? null;
}
