import type { Capabilities } from '$lib/types/capabilities';
import type { LocalExtensionFloatingSize } from './dock-layout';
import type { ServerState } from '$lib/types/state';
import { getCapabilities } from '$lib/stores/capabilities.svelte';
import { getRadioState, subscribeRadioState } from '$lib/stores/radio.svelte';
import { dispatchRadioIntentWithResult, type RadioIntent } from '$lib/runtime/commands/radio-intents';
import { makeRxAudioHandlers } from '$lib/runtime/commands/panel-commands';
import { setLayoutMode } from '$lib/stores/layout.svelte';
import { controllerClient } from '$lib/transport/controller-client';
import { getAvailableThemes, setThemeUserChoice } from '../../components-v2/theme/theme-switcher';
import {
  getHostUi, getHostSnapshot, subscribeHostSnapshot, getLayoutOptions, isLayoutOffered,
  subscribeListening,
  type HostSnapshot, type ListeningSnapshot,
} from './host-ui';
import { readListeningSnapshot } from './host-listening';
import {
  capturePanoramaSnapshot, type PanoramaSnapshot, type PanoramaSnapshotOptions,
} from '../canvas/panorama-snapshot';
export type { PanoramaSnapshot, PanoramaSnapshotOptions } from '../canvas/panorama-snapshot';
export type { HostSnapshot, ListeningSnapshot, LocalExtensionHostDeclaration, RadioLinkNotice } from './host-ui';
import {
  resetLocalExtensionKeyboardScope,
  setLocalExtensionKeyboardScope,
} from './keyboard-scope';

export const LOCAL_EXTENSION_HOST_API_VERSION = 3;

export type RadioStateSubscriber = (state: ServerState | null) => void;

export interface LocalExtensionHostApiV2 {
  version: 2;
  getState(): ServerState | null;
  getCapabilities(): Capabilities | null;
  subscribeState(handler: RadioStateSubscriber): () => void;
  /** Returns the client transport result, not radio delivery, server admission or completion. */
  sendCommand(name: string, params?: Record<string, unknown>): boolean;
  /** Same acceptance result as sendCommand. */
  dispatchCommand(name: string, params?: Record<string, unknown>): boolean;
  setKeyboardScope(scope: string | null): void;
  register(extension: LocalExtensionRegistration): void;
}

/** v3 adds UI requests; v2 command booleans retain transport-only semantics. */
export interface LocalExtensionHostApiV3 extends Omit<LocalExtensionHostApiV2, 'version'> {
  version: 3;
  connect(): boolean;
  disconnect(): boolean;
  setRadioPower(on: boolean): boolean;
  /** Submit CW text once through the local supervisor using the page's controller session. */
  sendCwText?(text: string): Promise<Response>;
  openRadioControls(): boolean;
  getLayouts(): ReturnType<typeof getLayoutOptions>;
  setLayout(id: string): boolean;
  getThemes(): ReturnType<typeof getAvailableThemes>;
  setTheme(id: string): boolean;
  getHostSnapshot(): Readonly<HostSnapshot>;
  subscribeHostSnapshot(handler: (snapshot: Readonly<HostSnapshot>) => void): () => void;
  getListening(): Readonly<ListeningSnapshot>;
  setListeningMode(mode: ListeningSnapshot['mode']): boolean;
  setListeningLevel(level: number): boolean;
  subscribeListening(handler: (snapshot: Readonly<ListeningSnapshot>) => void): () => void;
  /**
   * A still picture of the visible panorama, spectrum above waterfall. Resolves
   * to null when no panorama is visible or the capture fails; never rejects.
   * Added within v3: feature-detect it before calling.
   *
   * An on-demand picture, not a stream: each capture repaints the WebGL panes
   * and encodes an image on the UI thread. Call it on a user action or a slow
   * timer, not per animation frame. Calls made while a capture with the same
   * options is in flight share it and resolve to the same result object.
   */
  getPanoramaSnapshot(options?: PanoramaSnapshotOptions): Promise<PanoramaSnapshot | null>;
}

export interface LocalExtensionHostDependencies {
  getListening?: () => Readonly<ListeningSnapshot>;
  getState: () => ServerState | null;
  getCapabilities: () => Capabilities | null;
  subscribeState: (handler: RadioStateSubscriber) => () => void;
  dispatchCommand: (name: string, params?: Record<string, unknown>) => boolean;
  setKeyboardScope: (scope: string | null) => void;
  register: (extension: LocalExtensionRegistration) => void;
}

export interface LocalExtensionRegistration {
  id: string;
  title?: string;
  mount?: string;
  /**
   * First-open floating size the panel asks for (MOR-5354). The host clamps it
   * to the available window and to the usable minimum; the user's own resize,
   * once stored, wins over it. No per-panel code in the host reads this.
   */
  preferredSize?: LocalExtensionFloatingSize;
  render(container: HTMLElement, api: LocalExtensionHostApiV3): void | (() => void);
}

export interface LocalExtensionHostWindow extends Window {
  rigplaneExtensionHost?: LocalExtensionHostApiV2 | LocalExtensionHostApiV3;
  /** @deprecated Naming alias for the same API; use rigplaneExtensionHost. */
  icomLanExtensionHost?: LocalExtensionHostApiV2 | LocalExtensionHostApiV3;
}

function cloneParams(params: Record<string, unknown> | undefined): Record<string, unknown> {
  return params ? { ...params } : {};
}

function dispatchVia(
  deps: LocalExtensionHostDependencies,
  name: string,
  params: Record<string, unknown> | undefined,
): boolean {
  if (typeof name !== 'string' || name.trim() === '') {
    return false;
  }
  return deps.dispatchCommand(name, cloneParams(params));
}

export function createLocalExtensionHostApi(
  deps: LocalExtensionHostDependencies,
): LocalExtensionHostApiV3 {
  const getListening = deps.getListening ?? readListeningSnapshot;
  return {
    version: LOCAL_EXTENSION_HOST_API_VERSION,
    connect: () => getHostUi()?.connect() ?? false,
    disconnect: () => getHostUi()?.disconnect() ?? false,
    setRadioPower: (on) => typeof on === 'boolean' && (getHostUi()?.setRadioPower(on) ?? false),
    sendCwText: (text) => controllerClient.request('/api/local/v1/cw/tx', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text }),
      redirect: 'error',
    }),
    openRadioControls: () => getHostUi()?.openRadioControls() ?? false,
    getLayouts: () => getLayoutOptions(undefined, deps.getCapabilities()),
    setLayout(id) {
      // MOR-6667: 'auto' has no entry of its own (the list shows Standard),
      // but it stays an accepted id — a saved 'auto' keeps working and the
      // public host API keeps accepting it. It stores literally: resolution
      // and display map it to Standard. The validation is the shipped offer
      // (the development gate), never the receiver-based visibility of the
      // list: a two-receiver id stays accepted on a one-receiver radio and
      // the screen shows its manifest fallback.
      // The retired layout id also stays accepted as a compatibility alias.
      if (id === 'auto' || id === 'unified-instrument') {
        setLayoutMode(id);
        return true;
      }
      if (!isLayoutOffered(id)) return false;
      setLayoutMode(id);
      return true;
    },
    getThemes: () => getAvailableThemes().map(theme => ({ ...theme, preview: [...theme.preview] })),
    setTheme(id) {
      if (!getAvailableThemes().some(theme => theme.id === id)) return false;
      setThemeUserChoice(id);
      return true;
    },
    getHostSnapshot,
    subscribeHostSnapshot,
    getListening,
    subscribeListening,
    getPanoramaSnapshot: (options) => capturePanoramaSnapshot(options),
    setListeningMode(mode) {
      const listening = getListening();
      if (!listening.enabled || !['local', 'live', 'mute'].includes(mode)) return false;
      if (mode === 'live' && !deps.getCapabilities()?.capabilities.includes('audio')) return false;
      makeRxAudioHandlers().onMonitorModeChange(mode);
      return true;
    },
    setListeningLevel(level) {
      const listening = getListening();
      if (!listening.enabled || listening.mode === 'mute' || !Number.isFinite(level) || level < 0 || level > listening.maxLevel
        || listening.level === null) return false;
      makeRxAudioHandlers().onAfLevelChange(level);
      return true;
    },
    getState: deps.getState,
    getCapabilities: deps.getCapabilities,
    subscribeState: deps.subscribeState,
    sendCommand(name, params) {
      return dispatchVia(deps, name, params);
    },
    dispatchCommand(name, params) {
      return dispatchVia(deps, name, params);
    },
    setKeyboardScope(scope) {
      deps.setKeyboardScope(scope);
    },
    register(extension) {
      deps.register(extension);
    },
  };
}

/**
 * Default extension dispatch (MOR-1409 A08): catalog-validated delegation to
 * the typed intent facade. Unknown names, PTT, and malformed params raise a
 * validation error inside the facade before any transport is reached — the
 * host API fails closed with `false`.
 */
function dispatchThroughIntentFacade(
  name: string,
  params?: Record<string, unknown>,
): boolean {
  if (typeof name !== 'string' || name.trim() === '') {
    return false;
  }
  try {
    return dispatchRadioIntentWithResult({ name, params: params ?? {} } as RadioIntent).transportAccepted;
  } catch {
    return false;
  }
}

export function createDefaultLocalExtensionHostApi(
  register: (extension: LocalExtensionRegistration) => void = () => {},
): LocalExtensionHostApiV3 {
  return createLocalExtensionHostApi({
    getState: getRadioState,
    getCapabilities,
    subscribeState: (handler) => subscribeRadioState(handler),
    dispatchCommand: dispatchThroughIntentFacade,
    setKeyboardScope: setLocalExtensionKeyboardScope,
    register,
  });
}

export function installLocalExtensionHostApi(
  targetWindow: LocalExtensionHostWindow = window as LocalExtensionHostWindow,
  api: LocalExtensionHostApiV2 | LocalExtensionHostApiV3 = createDefaultLocalExtensionHostApi(),
): () => void {
  targetWindow.rigplaneExtensionHost = api;
  targetWindow.icomLanExtensionHost = api;
  return () => {
    if (targetWindow.rigplaneExtensionHost === api) {
      delete targetWindow.rigplaneExtensionHost;
    }
    if (targetWindow.icomLanExtensionHost === api) {
      delete targetWindow.icomLanExtensionHost;
    }
    resetLocalExtensionKeyboardScope();
  };
}
