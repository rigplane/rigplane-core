/**
 * MOR-5192: the tuning accumulator's contract for a paced arrow-key burst,
 * as the producer defines it (tuning-accumulator.ts): a key that arrives
 * before the paced flush coalesces into the next write, so the number of
 * `set_freq` writes is not fixed — the steps are. Returns the violated
 * clauses; an empty list means the contract holds.
 *
 * `sentHz` are the `set_freq` frequencies in send order, `fromHz` the
 * frequency the burst started from (the radio's settled frequency after the
 * clicks that preceded it).
 */
export function tuningBurstProblems(
  sentHz: readonly number[], fromHz: number, presses = 12, stepHz = 1000,
): string[] {
  const problems: string[] = [];
  if (sentHz.length === 0) problems.push('no set_freq write for the burst');
  if (sentHz.length > presses) problems.push(`${sentHz.length} writes for ${presses} presses`);
  const deltas = sentHz.map((hz, index) => hz - (index === 0 ? fromHz : sentHz[index - 1]!));
  deltas.forEach((delta, index) => {
    if (delta <= 0 || delta % stepHz !== 0) {
      problems.push(`write ${index + 1} (${sentHz[index]} Hz) steps ${delta} Hz from the previous one: `
        + `not a positive multiple of the ${stepHz} Hz tuning step`);
    }
  });
  const total = deltas.reduce((sum, delta) => sum + delta, 0);
  if (total !== presses * stepHz) problems.push(`the steps sum to ${total} Hz, expected ${presses * stepHz} Hz`);
  if (sentHz.at(-1) !== fromHz + presses * stepHz) {
    problems.push(`the last write is ${sentHz.at(-1)} Hz, expected ${fromHz + presses * stepHz} Hz`);
  }
  return problems;
}
