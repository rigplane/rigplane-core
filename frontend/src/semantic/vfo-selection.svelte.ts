/**
 * MOR-7235 — choosing VFO A or VFO B, one behaviour behind every drawing of
 * it: the Standard key pair, the tile and text buttons, and the pair a layout
 * places itself. Which VFO is in use, which receiver is active and which one
 * transmits are three separate facts; this module knows only the first.
 */
import type { RadioViewModel, ReceiverId } from './radio-view-model';

export const VFO_LETTERS = ['A', 'B'] as const;
export type VfoLetter = (typeof VFO_LETTERS)[number];

/** How long a press waits for a radio that never names the selected VFO. */
const CONFIRMATION_WAIT_MS = 2500;

/** The VFO a view names as the one in use on `receiver`, or null. */
export function selectedVfoLetter(
  view: RadioViewModel | null, receiver: ReceiverId,
): VfoLetter | null {
  const slot = view?.vfos.find((vfo) => vfo.receiver === receiver && vfo.slot.kind === 'slotted'
    && (vfo.isActiveSlot || vfo.isSelectedSlot === true))?.slot;
  return slot?.kind === 'slotted' ? slot.id : null;
}

export interface VfoSelectionWait {
  /** The VFO in use on this receiver, or null while the radio has not named
   *  it. It is what the page last heard, not proof: the letter stays
   *  choosable, or an outdated one could not be corrected. */
  selected(receiver: ReceiverId): VfoLetter | null;
  /** A selection on this receiver was sent and is not confirmed yet. */
  waiting(receiver: ReceiverId): boolean;
  /** Runs `send` unless a selection on this receiver is still waiting. */
  request(receiver: ReceiverId, letter: VfoLetter, send: () => void): void;
}

interface PendingSelection {
  readonly letter: VfoLetter;
  /** `readAt` at the press. */
  readonly readAt: number | null;
  readonly session: string | null;
  readonly timer: ReturnType<typeof setTimeout>;
}

/**
 * One wait for every copy of the keys on a page. It ends when a reading newer
 * than the press names the requested VFO, after the time above, or when
 * `session` changes (another connection or another radio). `readAt` says when
 * the letter was last read from the radio; without it only the time and the
 * session end the wait. Call it while a component initialises.
 */
export function createVfoSelectionWait(
  selected: (receiver: ReceiverId) => VfoLetter | null, session: () => string | null = () => null,
  readAt: (receiver: ReceiverId) => number | null = () => null,
): VfoSelectionWait {
  let pending = $state.raw<Partial<Record<ReceiverId, PendingSelection>>>({});

  function end(receiver: ReceiverId): void {
    clearTimeout(pending[receiver]?.timer);
    pending = { ...pending, [receiver]: undefined };
  }

  function confirmed(receiver: ReceiverId, wait: PendingSelection): boolean {
    if (wait.letter !== selected(receiver)) return false;
    const now = readAt(receiver);
    return now !== null && now !== wait.readAt;
  }

  $effect(() => {
    for (const receiver of ['MAIN', 'SUB'] as const) {
      const wait = pending[receiver];
      if (wait && (wait.session !== session() || confirmed(receiver, wait))) end(receiver);
    }
  });
  $effect(() => () => { end('MAIN'); end('SUB'); });

  return {
    selected,
    waiting: (receiver) => pending[receiver] !== undefined,
    request(receiver, letter, send) {
      if (pending[receiver]) return;
      pending = {
        ...pending,
        [receiver]: {
          letter, readAt: readAt(receiver), session: session(),
          timer: setTimeout(() => end(receiver), CONFIRMATION_WAIT_MS),
        },
      };
      send();
    },
  };
}
