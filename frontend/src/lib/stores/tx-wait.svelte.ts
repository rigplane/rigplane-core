/**
 * What a transmit start of this page is waiting for (MOR-6408): permission to
 * use the microphone, or the transmit sound. `audio-manager.ts` sets it only
 * when the wait is long enough to need a word and clears it the moment the
 * wait ends; `Toast.svelte` shows it. Display only: no transmit decision may
 * read it.
 */
export type TxWait = 'permission' | 'sound';

/** The English fallback and the toast code (`core.toast.<code>`) of each wait. */
export const TX_WAIT_NOTICES: Readonly<Record<TxWait, { text: string; code: string }>> = {
  permission: {
    text: 'Waiting for permission to use the microphone. Allow it in the window that asks, then you can transmit.',
    code: 'txAudioWaitingPermission',
  },
  sound: { text: 'Waiting for the transmit sound to open…', code: 'txAudioWaitingSound' },
};

let txWait = $state<TxWait | null>(null);

export function getTxWait(): TxWait | null {
  return txWait;
}

export function setTxWait(next: TxWait | null): void {
  txWait = next;
}
