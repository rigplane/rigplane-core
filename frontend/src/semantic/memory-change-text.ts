/** The words for a memory change that did not end well (MOR-6206, MOR-6207). */
import { t } from '$lib/i18n';
import type { MemoryChangeDto } from '../lib/types/memory-change';

const REASON_KEYS: Readonly<Record<string, string>> = {
  not_proven: 'core.memory.change.notProven',
  no_connection: 'core.memory.change.noConnection',
  control_lost: 'core.memory.change.controlLost',
  interrupted: 'core.memory.change.interrupted',
  cannot_read: 'core.memory.change.cannotRead',
  cannot_keep_old: 'core.memory.change.cannotKeepOld',
  slot_changed: 'core.memory.change.slotChanged',
  unreadable: 'core.memory.change.unreadable',
  not_storable: 'core.memory.change.notStorable',
  name_required: 'core.memory.change.nameRequired',
  not_saved: 'core.memory.change.notSaved',
  radio_refused: 'core.memory.change.radioRefused',
};

/** Null for `done`; otherwise what happened and what is in the radio now. */
export function changeMessage(answer: MemoryChangeDto): string | null {
  if (answer.outcome === 'done') return null;
  // Whatever the reason, the point is the same: the result is not known.
  if (answer.outcome === 'uncertain') return t('core.memory.change.uncertain');
  const key = answer.reason === null ? undefined : REASON_KEYS[answer.reason];
  return t(key ?? 'core.memory.window.writeFailed');
}
