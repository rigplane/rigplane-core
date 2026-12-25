import type { CanonicalLayoutMode, LayoutMode } from '../../presentation/layout-mode';
import type { Capabilities } from '$lib/types/capabilities';
import { LOCAL_SUPERVISOR_META_NAME } from './manifest';
import { runtime } from '$lib/runtime';
import { getRadioPowerOn } from '$lib/stores/connection.svelte';
import { hasCapability } from '$lib/stores/capabilities.svelte';
import { derivePresentationCapabilities } from '$lib/runtime/adapters/presentation-capabilities';
import { followFallbackChain, getLayout, TOPOLOGY_CLASSES, type TopologyClass } from '../../presentation/layouts/contract';
// Side-effect import, the same idiom `skins/registry.ts` uses for the same
// registry: it populates the layout manifests the receiver-aware filter
// below reads against. Imported here as well so the filter cannot silently
// become admit-everything wherever the composition root has not pulled the
// barrel in yet — an unregistered id is admitted, so without this the gate
// would disappear along with the manifests.
import '../../presentation/layouts/declarations';
import { t } from '$lib/i18n';

export function powerRequestAllowed(on: boolean, origin?: 'powered-off-overlay'): boolean {
  if (runtime.remoteController) return false;
  const power = getRadioPowerOn();
  if (origin === 'powered-off-overlay') {
    return on && runtime.caps?.powerOnCommand === true
      && runtime.radioHealth?.likelyCause !== 'radio_not_connected'
      && (power === false
        || runtime.radioHealth?.likelyCause === 'radio_powered_off_likely');
  }
  return hasCapability('power_control') && power !== null && power !== on;
}

/** Injected by the embedding host, never by an extension manifest. */
export interface LocalExtensionHostDeclaration {
  version: 1;
  report: boolean;
  language: boolean;
  /** The host supplies connection health and connect/disconnect controls. */
  health?: boolean;
}

export function parseHostDeclaration(value: unknown): LocalExtensionHostDeclaration {
  const declaration = value as Partial<LocalExtensionHostDeclaration> | null;
  const valid = declaration?.version === 1 && typeof declaration.report === 'boolean' && typeof declaration.language === 'boolean';
  return { version: 1, report: valid && declaration.report === true,
    language: valid && declaration.language === true,
    health: valid && declaration.health === true };
}

export function readHostDeclaration(doc: Document | undefined = globalThis.document): LocalExtensionHostDeclaration {
  try {
    return parseHostDeclaration(JSON.parse(doc?.querySelector<HTMLMetaElement>(
      `meta[name="${LOCAL_SUPERVISOR_META_NAME}"]`,
    )?.content ?? 'null'));
  } catch {
    return parseHostDeclaration(null);
  }
}

/**
 * What the page itself says about the radio link right now (MOR-5777):
 * `switched_off` the radio looks switched off, `powered_off` it reports that
 * it is off, `not_connected` its port did not open, `radio_busy` it is in use
 * and the page counts down to the next attempt, `operator_stop` the operator
 * stopped the attempts (also while "Try again" is under way). More values may follow:
 * a reader treats an unknown one as "the page shows a message".
 */
export type RadioLinkNotice =
  'switched_off' | 'powered_off' | 'not_connected' | 'radio_busy' | 'operator_stop';

export interface HostSnapshot {
  connected: boolean;
  power: boolean | null;
  powerSupported: boolean;
  layout: string;
  theme: string;
  /** null while the page shows no message of its own about the radio link. */
  radioLinkNotice: RadioLinkNotice | null;
}

export interface ListeningSnapshot {
  mode: 'local' | 'live' | 'mute';
  /** Normalized radio AF, or browser gain (which may exceed unity). */
  level: number | null;
  target: 'radio' | 'playback';
  enabled: boolean;
  maxLevel: number;
}

export interface HostUi {
  /** true means the UI accepted the request, not that an action completed. */
  connect(): boolean;
  disconnect(): boolean;
  /** Asks, then stops the server's radio connection; this page stays connected. */
  disconnectRadio(): boolean;
  setRadioPower(on: boolean, origin?: 'powered-off-overlay'): boolean;
  openRadioControls(): boolean;
}

let ui: HostUi | null = null;
let radioControls: (() => void) | undefined;
export function bindHostRadioControls(open: (() => void) | undefined): () => void {
  radioControls = open;
  return () => { if (radioControls === open) radioControls = undefined; };
}
export function openHostRadioControls(): boolean {
  if (!radioControls) return false;
  radioControls();
  return true;
}
export function bindHostUi(binding: HostUi): () => void {
  ui = binding;
  return () => { if (ui === binding) ui = null; };
}
export function getHostUi(): HostUi | null { return ui; }

function channel<T>(initial: T) {
  let current = Object.freeze(initial);
  const subscribers = new Set<(snapshot: Readonly<T>) => void>();
  return {
    get: () => current,
    publish(next: T) {
      if (JSON.stringify(next) === JSON.stringify(current)) return;
      current = Object.freeze({ ...next });
      for (const subscriber of subscribers) {
        try { subscriber(current); } catch (error) { console.warn('Extension subscriber failed', error); }
      }
    },
    subscribe(handler: (snapshot: Readonly<T>) => void) {
      subscribers.add(handler);
      try { handler(current); } catch (error) { subscribers.delete(handler); throw error; }
      return () => { subscribers.delete(handler); };
    },
  };
}

const host = channel<HostSnapshot>({ connected: false, power: null, powerSupported: false, layout: 'auto', theme: 'default', radioLinkNotice: null });
const listening = channel<ListeningSnapshot>({ mode: 'local', level: null, target: 'radio', enabled: false, maxLevel: 1 });
export const getHostSnapshot = host.get;
export const publishHostSnapshot = (next: Omit<HostSnapshot, 'radioLinkNotice'>): void =>
  host.publish({ ...next, radioLinkNotice: host.get().radioLinkNotice });
/** Written only by AppGlobalHost, which renders these messages. */
export const publishRadioLinkNotice = (radioLinkNotice: RadioLinkNotice | null): void =>
  host.publish({ ...host.get(), radioLinkNotice });
export const subscribeHostSnapshot = host.subscribe;
export const getListening = listening.get;
export const publishListening = listening.publish;
export const subscribeListening = listening.subscribe;

const skinOptions: Array<{ value: CanonicalLayoutMode; label: string; hintKey: string }> = [
  // MOR-6667: a single Standard entry — 'auto' and 'standard' open the same
  // desktop screen today (`resolveSkinId` in `skins/registry.ts`), and a
  // saved 'auto' keeps working: it is still an accepted id (the validator,
  // the workspace store and the extension `setLayout` all still take it)
  // and every selector shows it as Standard (`resolveLayoutSelection`
  // below). Stored values are never rewritten for this.
  { value: 'standard', label: 'Standard', hintKey: 'core.layout.hint.standard' },
  { value: 'lcd-cockpit', label: 'LCD Cockpit', hintKey: 'core.layout.hint.lcd-cockpit' },
  { value: 'lcd-scope', label: 'LCD Scope', hintKey: 'core.layout.hint.lcd-scope' },
  { value: 'peer-split', label: 'LCD Peer Split', hintKey: 'core.layout.hint.peer-split' },
  { value: 'unified-instrument', label: 'LCD Unified Instrument', hintKey: 'core.layout.hint.unified-instrument' },
  { value: 'panadapter-first', label: 'LCD Panadapter', hintKey: 'core.layout.hint.panadapter-first' },
  { value: 'sdr-test', label: 'SDR Screen (test)', hintKey: 'core.layout.hint.sdr-test' },
  { value: 'dual-sdr-face', label: 'Dual SDR Face', hintKey: 'core.layout.hint.dual-sdr-face' },
];

/**
 * MOR-6667 — the value a selector binds for a layout mode: a saved 'auto'
 * (and the legacy 'lcd' alias) has no entry of its own, so it shows as the
 * entry that opens the same screen. Display-only: the stored value, the
 * `getLayoutMode()` resolution and the extension `setLayout('auto')`
 * acceptance are untouched.
 */
export function resolveLayoutSelection(mode: LayoutMode): CanonicalLayoutMode {
  if (mode === 'auto') return 'standard';
  if (mode === 'lcd') return 'lcd-cockpit';
  return mode as CanonicalLayoutMode;
}

/**
 * MOR-6667 — the layout id a selector binds for a stored `mode`: the first
 * id down the stored id's declared `fallbackLayoutId` chain that the shared
 * option list offers. A saved two-receiver layout on a one-receiver radio
 * therefore shows LCD Cockpit (what `skins/registry.ts` mounts there)
 * instead of a blank select, and a saved hidden id still shows Standard
 * (via the `getLayoutMode` fallback to AUTO). Display-only: the stored
 * value is untouched, and an id the list cannot place keeps its selection.
 */
export function resolveLayoutDisplay(
  mode: LayoutMode,
  development = import.meta.env.DEV,
  capabilities: Capabilities | null = null,
): CanonicalLayoutMode {
  const selected = resolveLayoutSelection(mode);
  const listed = (id: string): boolean =>
    isLayoutOffered(id, development) && admitsLiveTopology(id, capabilities);
  const shown = followFallbackChain(selected, listed);
  return shown === null ? selected : (shown as CanonicalLayoutMode);
}

/**
 * MOR-6667 — whether the option `value` may open on the radio
 * `capabilities` describe: the same live-topology admission the fallback in
 * `skins/registry.ts` (`admitsLiveTopology`) already uses, applied here as
 * the one rule of the shared option list — never a per-model check, so any
 * future manifest that excludes one-receiver classes is filtered the same
 * way. An id with no registered manifest (Standard) cannot exclude a radio,
 * and while capabilities are not known yet (or not derivable) nothing is
 * dropped.
 */
function admitsLiveTopology(value: string, capabilities: Capabilities | null): boolean {
  const manifest = getLayout(value);
  if (manifest === undefined) return true;
  if (TOPOLOGY_CLASSES.every((topologyClass) => manifest.compatibleTopologies.includes(topologyClass))) return true;
  if (capabilities === null) return true;
  const topology = derivePresentationCapabilities(capabilities).topology;
  if (topology === null) return true;
  const live = `${topology.structuralCount}/${topology.scheme}` as TopologyClass;
  return manifest.compatibleTopologies.includes(live);
}

/**
 * MOR-6565 — layouts hidden from the shipped selector. The skin code, its
 * tests and its fixtures stay (the entries above are still declared); only
 * the menu, the settings panel and the extension API stop offering them.
 * Dual SDR Face joins sdr-test here: it is display-only (its controls are
 * disabled and it sends no command), so the owner ordered it hidden from
 * the menu with the SAME development filter — no second list, no second
 * hard-coded check elsewhere.
 * MOR-6575 — the three display-only segmentline layouts join the same set:
 * on a two-receiver radio they show no PTT button, no frequency entry and
 * no VFO choice, so a saved one falls back to its declared manifest
 * fallback (`lcd-cockpit`, in `getLayoutMode`) instead of opening AUTO.
 */
const HIDDEN_LAYOUT_VALUES: ReadonlySet<CanonicalLayoutMode> = new Set([
  'sdr-test', 'dual-sdr-face', 'peer-split', 'unified-instrument', 'panadapter-first',
]);

/**
 * MOR-6565 — the one explicit opt-in that re-offers hidden layouts in a
 * shipped (production) build. Set only by the e2e specs' `addInitScript`
 * (the specs run the production build, where `import.meta.env.DEV` is
 * false); nothing else in the product sets this key.
 */
export const HIDDEN_LAYOUT_OPT_IN_KEY = 'rigplane:show-hidden-layouts';

export function hasHiddenLayoutOptIn(): boolean {
  try {
    return typeof localStorage !== 'undefined' && localStorage.getItem(HIDDEN_LAYOUT_OPT_IN_KEY) === '1';
  } catch {
    return false;
  }
}

/** Catalogue membership and release visibility, before radio topology filtering. */
export function isLayoutOffered(value: unknown, development = import.meta.env.DEV): value is CanonicalLayoutMode {
  if (typeof value !== 'string') return false;
  if (!skinOptions.some(option => option.value === value)) return false;
  if (!development && !hasHiddenLayoutOptIn()
    && HIDDEN_LAYOUT_VALUES.has(value as CanonicalLayoutMode)) return false;
  return true;
}

export function getLayoutOptions(
  development = import.meta.env.DEV,
  capabilities: Capabilities | null = null,
) {
  return skinOptions
    .filter(option => isLayoutOffered(option.value, development) && admitsLiveTopology(option.value, capabilities))
    .map(option => ({ value: option.value, label: option.label, hint: t(option.hintKey) }));
}
