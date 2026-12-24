/**
 * Carries out an address plan one channel at a time (MOR-6207).
 *
 * Move writes the destination, waits until the server has read it back, and
 * only then clears the source, so an interruption leaves a duplicate and
 * never a loss. The run stops at the first step that did not end cleanly:
 * what follows is untouched, and nothing is repeated on its own.
 */
import {
  EMPTY_REVISION,
  type MemoryChangeDto,
  type SendMemoryChange,
} from '../lib/types/memory-change';
import type { PlanStep } from './memory-address-plan';

export type TransferKind = 'move' | 'copy' | 'clear';

/**
 * `done`: finished and read back. `failed`: refused or changed meanwhile, the
 * radio holds what it held. `uncertain`: a write went out and its effect is
 * not known. `copied`: the destination is written and verified, but the
 * source could not be cleared — the channel is in both places. `untouched`:
 * not started.
 */
export type StepState = 'waiting' | 'working' | 'done' | 'copied' | 'failed' | 'uncertain' | 'untouched';

export interface StepReport {
  step: PlanStep;
  state: StepState;
  /** The answer that ended the step badly; null otherwise. */
  answer: MemoryChangeDto | null;
}

export interface TransferSummary {
  done: number;
  copied: number;
  failed: number;
  uncertain: number;
  untouched: number;
}

export function waitingReports(steps: readonly PlanStep[]): StepReport[] {
  return steps.map((step) => ({ step, state: 'waiting', answer: null }));
}

async function runStep(
  kind: TransferKind,
  { source, target }: PlanStep,
  send: SendMemoryChange,
  onChanged: (answer: MemoryChangeDto) => void,
): Promise<Pick<StepReport, 'state' | 'answer'>> {
  const ended = (answer: MemoryChangeDto): Pick<StepReport, 'state' | 'answer'> => ({
    state: answer.outcome === 'uncertain' ? 'uncertain' : 'failed',
    answer,
  });
  if (kind !== 'clear') {
    if (target === null) throw new Error('a move or copy step needs a destination');
    const written = await send({
      ...target,
      expected: EMPTY_REVISION,
      action: 'copy',
      source: { group: source.group, channel: source.channel, revision: source.revision },
    });
    onChanged(written);
    // `done` alone means the destination was read back and holds the record.
    if (written.outcome !== 'done') return ended(written);
    if (kind === 'copy') return { state: 'done', answer: null };
  }
  const cleared = await send({
    group: source.group,
    channel: source.channel,
    expected: source.revision,
    action: 'clear',
  });
  onChanged(cleared);
  if (cleared.outcome === 'done') return { state: 'done', answer: null };
  if (kind === 'move' && cleared.outcome !== 'uncertain') return { state: 'copied', answer: cleared };
  return ended(cleared);
}

/**
 * Runs the steps in order. `onReport` gets the whole table after every state
 * change, `onChanged` every slot the server read back, `stopped` is asked
 * before each step (a closed window or a lost connection).
 */
export async function runTransfer(
  kind: TransferKind,
  steps: readonly PlanStep[],
  send: SendMemoryChange,
  hooks: {
    onReport: (reports: StepReport[]) => void;
    onChanged: (answer: MemoryChangeDto) => void;
    stopped: () => boolean;
  },
): Promise<StepReport[]> {
  let reports = waitingReports(steps);
  const set = (index: number, patch: Partial<StepReport>): void => {
    reports = reports.map((report, i) => (i === index ? { ...report, ...patch } : report));
    hooks.onReport(reports);
  };
  for (const [index, step] of steps.entries()) {
    if (hooks.stopped()) break;
    set(index, { state: 'working' });
    const result = await runStep(kind, step, send, hooks.onChanged);
    set(index, result);
    if (result.state !== 'done') break;
  }
  reports = reports.map((report) => (report.state === 'waiting' ? { ...report, state: 'untouched' } : report));
  hooks.onReport(reports);
  return reports;
}

export function summarize(reports: readonly StepReport[]): TransferSummary {
  const count = (state: StepState): number => reports.filter((report) => report.state === state).length;
  return {
    done: count('done'),
    copied: count('copied'),
    failed: count('failed'),
    uncertain: count('uncertain'),
    untouched: count('untouched'),
  };
}
