/**
 * Sends `memory_change` (MOR-6206) and waits for how it ended. The answer
 * carries the slot as read back, so it is taken from the command's own
 * response, like `commands/audio-retry.ts` does.
 */
import { onControlSessionTransition, onMessage, sendCommand } from '$lib/transport/ws-client';
import type { MemoryChangeDto, MemoryChangeRequest } from '$lib/types/memory-change';
import { makeCommandId } from '$lib/types/protocol';

/** Longer than the server's own worst case: three exchanges of 2 s, and a retry. */
const ANSWER_TIMEOUT_MS = 20_000;

const OUTCOMES: ReadonlySet<string> = new Set([
  'done', 'changed', 'unreadable', 'refused', 'uncertain', 'not_sent',
]);

function plain(outcome: 'uncertain' | 'not_sent', reason: string | null, detail: string | null = null): MemoryChangeDto {
  return { outcome, reason, detail, entry: null, revision: null, keptRevision: null };
}

/**
 * Never rejects. Once the command has left, silence or a lost connection is
 * `uncertain`: the radio may have been written. An outcome this client does
 * not know is `uncertain` as well, never a success.
 */
export function sendMemoryChange(request: MemoryChangeRequest): Promise<MemoryChangeDto> {
  const id = makeCommandId();
  return new Promise((resolve) => {
    const finish = (answer: MemoryChangeDto): void => {
      clearTimeout(timer);
      removeMessage();
      removeTransition();
      resolve(answer);
    };
    const timer = setTimeout(() => finish(plain('uncertain', 'no_answer')), ANSWER_TIMEOUT_MS);
    const removeMessage = onMessage((message) => {
      if ((message.type !== 'response' && message.type !== 'error') || message.id !== id) return;
      if (message.type === 'error' || !message.ok) {
        // The server refuses before it writes; a started write always answers
        // with an outcome.
        finish(plain('not_sent', null, message.message ?? null));
        return;
      }
      const answer = message.result as unknown as MemoryChangeDto | undefined;
      finish(answer !== undefined && OUTCOMES.has(answer.outcome) ? answer : plain('uncertain', 'no_answer'));
    });
    const removeTransition = onControlSessionTransition((transition) => {
      if (transition.state !== 'connected') finish(plain('uncertain', 'no_answer'));
    });
    if (!sendCommand('memory_change', { ...request }, id)) finish(plain('not_sent', 'no_connection'));
  });
}
