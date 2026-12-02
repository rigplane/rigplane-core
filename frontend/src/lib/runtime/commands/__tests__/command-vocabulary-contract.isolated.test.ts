/**
 * Command vocabulary contract: the web UI's radio intents against
 * `contracts/command-vocabulary.json`, which
 * `.github/scripts/gen-command-vocabulary.py` dumps from the server's
 * `ControlHandler._COMMANDS` (freshness: `tests/test_command_vocabulary_contract.py`).
 *
 * 1. Name coverage: every `RADIO_INTENT_NAMES` entry is a key of the
 *    fixture's `commands`.
 * 2. Response-key characterization: for an intent whose fixture entry is not
 *    `null`, its `RADIO_INTENT_PARAM_SPECS` key set equals the entry's
 *    `result_keys`, the keys `CommandDescriptor.result` puts in the server's
 *    response. Those are response keys, not the parameters the server's
 *    bind function accepts, so drift in accepted parameter names is not
 *    covered here.
 * 3. Param kinds: every intent's parameters agree with the fixture's
 *    `metadata` entry (machine-readable command metadata for clients, from
 *    `src/rigplane/web/handlers/command_metadata.py`): same kind and the same
 *    required flag for each shared parameter, and no parameter the server
 *    requires that the intent does not send.
 */
import { describe, expect, it, vi } from 'vitest';
import vocabulary from '../../../../../../contracts/command-vocabulary.json';

vi.mock('$lib/transport/ws-client', () => ({
  getControlSession: vi.fn(() => ({ state: 'connected', epoch: 1 })),
  onCommandDelivery: vi.fn(() => () => {}),
  onCommandLifecycleDelivery: vi.fn(() => () => {}),
  onControlSessionTransition: vi.fn(() => () => {}),
  sendCommand: vi.fn(() => true),
}));

type VocabularyEntry = { readonly descriptor: string; readonly result_keys: readonly string[] } | null;
type MetadataParam = { readonly name: string; readonly kind: string; readonly required: boolean };
type MetadataEntry = { readonly params: readonly MetadataParam[] | null };
const commands = (vocabulary as { commands: Record<string, VocabularyEntry> }).commands;
const metadata = (vocabulary as unknown as { metadata: Record<string, MetadataEntry> }).metadata;

describe('command vocabulary contract (radio intents vs ControlHandler._COMMANDS)', () => {
  it('every intent name is a server command', async () => {
    const { RADIO_INTENT_NAMES } = await import('../radio-intents');
    expect(RADIO_INTENT_NAMES.length).toBeGreaterThan(0);
    const missing = RADIO_INTENT_NAMES.filter((name) => !Object.prototype.hasOwnProperty.call(commands, name));
    expect(missing).toEqual([]);
  });

  it('intent param names equal descriptor response keys (accepted-param drift not covered)', async () => {
    const { RADIO_INTENT_NAMES, RADIO_INTENT_PARAM_SPECS } = await import('../radio-intents');
    const mismatches: string[] = [];
    let compared = 0;
    for (const name of RADIO_INTENT_NAMES) {
      const entry = commands[name];
      if (entry === null || entry === undefined) continue;
      compared += 1;
      const intentKeys = Object.keys(RADIO_INTENT_PARAM_SPECS[name]).sort().join(',');
      const responseKeys = [...entry.result_keys].sort().join(',');
      if (intentKeys !== responseKeys) mismatches.push(`${name}: [${intentKeys}] != result_keys [${responseKeys}]`);
    }
    expect(compared).toBeGreaterThan(0);
    expect(mismatches).toEqual([]);
  });

  it('intent param kinds agree with the published command metadata', async () => {
    const { RADIO_INTENT_NAMES, RADIO_INTENT_PARAM_SPECS } = await import('../radio-intents');
    const mismatches: string[] = [];
    for (const name of RADIO_INTENT_NAMES) {
      const published = metadata[name]?.params;
      if (published === null || published === undefined) {
        mismatches.push(`${name}: no published params`);
        continue;
      }
      const spec: Record<string, string> = { ...RADIO_INTENT_PARAM_SPECS[name] };
      // dispatchRadioIntent tags a normalized level with `level_unit` on the wire.
      if (spec.level === 'normalized' && !('level_unit' in spec)) spec.level_unit = 'normalized-unit?';
      const byName = new Map(published.map((param) => [param.name, param]));
      for (const [param, field] of Object.entries(spec)) {
        const optional = field.endsWith('?');
        const kind = optional ? field.slice(0, -1) : field;
        const entry = byName.get(param);
        if (entry === undefined) mismatches.push(`${name}.${param}: not published`);
        else if (entry.kind !== kind || entry.required === optional) {
          mismatches.push(`${name}.${param}: intent ${field} != published ${entry.kind}${entry.required ? '' : '?'}`);
        }
      }
      for (const entry of published) {
        if (entry.required && !(entry.name in spec)) mismatches.push(`${name}.${entry.name}: required, not sent`);
      }
    }
    expect(mismatches).toEqual([]);
  });
});
