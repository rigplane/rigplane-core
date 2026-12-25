<script lang="ts">
  import { TRANSMIT_CAPABILITIES, TRANSMIT_KEY_CONTROLS_SELECTOR, type TransmitCapability } from '$lib/transmit-capabilities';
  import { flushSync, onMount, tick, untrack } from 'svelte';
  import { hasCapability } from '$lib/stores/capabilities.svelte';
  import { getConnectionStatus, getRadioPowerOn } from '$lib/stores/connection.svelte';
  import { getLayoutMode } from '$lib/stores/layout.svelte';
  import { getTheme } from '../../components-v2/theme/theme-switcher';
  import { runtime } from '$lib/runtime';
  import { bindHostUi, openHostRadioControls, powerRequestAllowed, publishHostSnapshot, publishListening } from './host-ui';
  import { readListeningSnapshot } from './host-listening';
  import { t } from '$lib/i18n';
  import ConfirmDialog from '../../components-v2/dialogs/ConfirmDialog.svelte';
  import BottomSheet from '../../components-v2/controls/BottomSheet.svelte';
  import AgcPanel from '../../components-v2/panels/AgcPanel.svelte';
  import RitXitPanel from '../../components-v2/panels/RitXitPanel.svelte';
  import AntennaPanel from '../../components-v2/panels/AntennaPanel.svelte';
  import CwPanel from '../../components-v2/panels/CwPanel.svelte';

  type PendingConfirm = { message: string; action: () => void | Promise<void>; formatError?: (err: unknown) => string; capability?: TransmitCapability };
  let confirmOpen = $state(false), confirmMessage = $state(''), confirmError = $state<string | null>(null);
  let confirmBusy = $state(false), controlsOpen = $state(false);
  let pendingConfirm: PendingConfirm | null = null;
  let confirmCapability = $state<TransmitCapability | undefined>();
  function requestConfirm(request: PendingConfirm) {
    confirmCapability = request.capability;
    pendingConfirm = request; confirmMessage = request.message; confirmError = null; confirmOpen = true;
  }
  function handleConfirmCancel() { confirmOpen = false; confirmError = null; pendingConfirm = null; }
  async function handleConfirmOk() {
    const request = pendingConfirm;
    if (!request || confirmBusy) return;
    confirmBusy = true;
    try {
      await request.action();
      if (pendingConfirm === request) { confirmOpen = false; pendingConfirm = null; }
    } catch (err) {
      if (pendingConfirm === request) confirmError = request.formatError ? request.formatError(err) : String(err);
    } finally { confirmBusy = false; }
  }
  function requestConnection(connect: boolean): boolean {
    if ((getConnectionStatus() === 'connected') === connect) return false;
    requestConfirm({ message: t(connect ? 'core.statusbar.connection.confirmConnect' : 'core.statusbar.connection.confirmDisconnect'),
      action: () => connect ? runtime.system.connect() : runtime.system.disconnect() });
    return true;
  }
  function requestRadioDisconnect(): boolean {
    requestConfirm({ message: t('core.statusbar.connection.confirmDisconnect'),
      action: () => runtime.system.disconnectRadio() });
    return true;
  }
  function requestPower(on: boolean, origin?: 'powered-off-overlay'): boolean {
    if (confirmOpen || !powerRequestAllowed(on, origin)) return false;
    requestConfirm({ capability: on ? TRANSMIT_CAPABILITIES.powerOn.id : undefined,
      message: t(on ? 'core.statusbar.power.confirmTurnOn' : 'core.statusbar.power.confirmTurnOff'),
      action: () => !powerRequestAllowed(on, origin) ? undefined : on ? runtime.system.powerOn() : runtime.system.powerOff(),
      formatError: err => t(on ? 'core.statusbar.power.failedTurnOn' : 'core.statusbar.power.failedTurnOff', { detail: String(err) }) });
    return true;
  }
  onMount(() => bindHostUi({ connect: () => requestConnection(true), disconnect: () => requestConnection(false),
    disconnectRadio: requestRadioDisconnect,
    setRadioPower: requestPower, openRadioControls: () => {
      if (runtime.remoteController) return false;
      if (!openHostRadioControls()) controlsOpen = true;
      return true;
    } }));

  // Reactive reads observe UI-originated changes as well as extension requests.
  $effect(() => {
    publishHostSnapshot({ connected: getConnectionStatus() === 'connected',
      power: getRadioPowerOn(), powerSupported: hasCapability('power_control') && !runtime.remoteController,
      layout: getLayoutMode(), theme: getTheme() });
    publishListening(readListeningSnapshot());
  });
  import {
    Minimize2,
    Move,
    PanelBottom,
    PanelLeft,
    PanelRight,
  } from 'lucide-svelte';
  import {
    loadLocalExtensionManifest,
    type LocalExtensionDescriptor,
  } from './manifest';
  import {
    createDefaultLocalExtensionHostApi,
    installLocalExtensionHostApi,
    type LocalExtensionRegistration,
  } from './host-api';
  import {
    DEFAULT_LOCAL_EXTENSION_DOCK_MODE,
    clampLocalExtensionPosition,
    clampLocalExtensionSize,
    defaultLocalExtensionSize,
    getLocalExtensionDockMode,
    getLocalExtensionPosition,
    getLocalExtensionSize,
    loadLocalExtensionDockLayout,
    localExtensionRectsOverlap,
    placeLocalExtensionClear,
    saveLocalExtensionDockLayout,
    setLocalExtensionDockMode,
    setLocalExtensionPosition,
    setLocalExtensionSize,
    type LocalExtensionFloatingPosition,
    type LocalExtensionFloatingSize,
    type LocalExtensionDockMode,
    type LocalExtensionDockLayoutState,
    type LocalExtensionRect,
  } from './dock-layout';

  let extensions = $state<LocalExtensionDescriptor[]>([]);
  let renderedExtensions = $state<LocalExtensionDescriptor[]>([]);
  let dockLayout = $state<LocalExtensionDockLayoutState>(loadLocalExtensionDockLayout(null));
  let hostElement = $state<HTMLElement | undefined>();
  let viewport = $state({ width: 0, height: 0 });
  let dragPosition = $state<(LocalExtensionFloatingPosition & { id: string }) | null>(null);
  let dragSize = $state<(LocalExtensionFloatingSize & { id: string }) | null>(null);
  let frontOrder = $state<string[]>([]);
  /** Where the host itself put a panel with no saved place, to keep PTT and UNKEY visible. Never stored. */
  let firstOpen = $state<Record<string, LocalExtensionFloatingPosition | 'collapsed'>>({});
  /** Panels the user has used since they opened: the host no longer moves them. */
  let touched = $state<string[]>([]);
  /** Panels the user opened in this session: they are never collapsed for them. */
  const openedByUser = new Set<string>();
  let dragSession: {
    id: string;
    pointerId: number;
    startX: number;
    startY: number;
    origin: LocalExtensionFloatingPosition;
  } | null = null;
  let resizeSession: {
    id: string;
    pointerId: number;
    startX: number;
    startY: number;
    origin: LocalExtensionFloatingSize;
    edge: 'e' | 's' | 'se';
  } | null = null;
  /** Below this width the host lays panels out as a full-width sheet; free placement is off. */
  const FREE_PLACEMENT_MIN_WIDTH = 761;
  const disposers = new Map<string, () => void>();
  const registrations = new Map<string, LocalExtensionRegistration>();
  const dockModes: LocalExtensionDockMode[] = [
    'floating',
    'dock-right',
    'dock-left',
    'dock-bottom',
    'collapsed',
  ];

  function escapeCssIdentifier(value: string): string {
    if (typeof CSS !== 'undefined' && typeof CSS.escape === 'function') {
      return CSS.escape(value);
    }
    return value.replace(/["\\]/g, '\\$&');
  }

  function disposeExtension(id: string): void {
    const dispose = disposers.get(id);
    if (dispose) {
      dispose();
      disposers.delete(id);
    }
  }

  function describeRegisteredExtensions(): LocalExtensionDescriptor[] {
    return extensions
      .filter((extension) => registrations.has(extension.id))
      .map((extension) => {
        const registration = registrations.get(extension.id);
        return {
          ...extension,
          title: registration?.title ?? extension.title,
        };
      });
  }

  async function renderExtension(extension: LocalExtensionRegistration): Promise<void> {
    await tick();
    if (modeFor(extension.id) === 'collapsed') {
      disposeExtension(extension.id);
      return;
    }

    const container = document.querySelector<HTMLElement>(
      `[data-local-extension-container="${escapeCssIdentifier(extension.id)}"]`,
    );
    if (!container) {
      return;
    }

    disposeExtension(extension.id);
    container.replaceChildren();
    const dispose = extension.render(container, api);
    if (typeof dispose === 'function') {
      disposers.set(extension.id, dispose);
    }
  }

  function registerExtension(extension: LocalExtensionRegistration): void {
    if (typeof extension.id !== 'string' || extension.id.trim() === '') {
      return;
    }

    if (typeof extension.render !== 'function') {
      return;
    }

    if (!extensions.some((candidate) => candidate.id === extension.id)) {
      return;
    }

    registrations.set(extension.id, extension);
    renderedExtensions = describeRegisteredExtensions();
    void renderExtension(extension);
  }

  function modeFor(id: string): LocalExtensionDockMode {
    return firstOpen[id] === 'collapsed' ? 'collapsed' : getLocalExtensionDockMode(dockLayout, id);
  }

  function extensionsForMode(mode: LocalExtensionDockMode): LocalExtensionDescriptor[] {
    return renderedExtensions.filter((extension) => modeFor(extension.id) === mode);
  }

  function measureViewport(): void {
    const width = window.innerWidth;
    const height = hostElement?.clientHeight || window.innerHeight;
    if (width === viewport.width && height === viewport.height) {
      return;
    }
    viewport = { width, height };
    // Untouched panels are placed anew for the new size.
    for (const id of Object.keys(firstOpen)) {
      if (firstOpen[id] !== 'collapsed' && !touched.includes(id)) {
        delete firstOpen[id];
      }
    }
  }

  function awaitsFirstOpenPlace(id: string): boolean {
    return modeFor(id) === 'floating' && !touched.includes(id) && !getLocalExtensionPosition(dockLayout, id);
  }

  function touch(id: string): void {
    if (!touched.includes(id)) {
      touched = [...touched, id];
    }
  }

  function forgetFirstOpen(id: string): void {
    delete firstOpen[id];
    touched = touched.filter((candidate) => candidate !== id);
  }

  /** Bounds inside the host area, cut to `clip`; null when nothing of the element is there. */
  function visibleRect(element: Element, clip: DOMRect): LocalExtensionRect | null {
    const host = hostElement!.getBoundingClientRect();
    const rect = element.getBoundingClientRect();
    const x = Math.max(rect.left, clip.left);
    const y = Math.max(rect.top, clip.top);
    const width = Math.min(rect.right, clip.right) - x;
    const height = Math.min(rect.bottom, clip.bottom) - y;
    return width > 0 && height > 0 ? { x: x - host.left, y: y - host.top, width, height } : null;
  }

  function panelSection(id: string): HTMLElement | null {
    return hostElement?.querySelector(`[data-local-extension-container="${escapeCssIdentifier(id)}"]`)
      ?.closest('section') ?? null;
  }

  /** What a panel hides on screen; the default stack scrolls, so it clips its panels. */
  function panelRect(id: string): LocalExtensionRect | null {
    const section = panelSection(id);
    const clip = freePositionFor(id) ? hostElement : section?.parentElement;
    return section && clip ? visibleRect(section, clip.getBoundingClientRect()) : null;
  }

  /**
   * Keep every panel without a saved place off the PTT and UNKEY buttons
   * (MOR-6412): move it to a clear place or collapse it on narrow screens
   * or where there is no clear place, unless the user opened it in this session.
   */
  function keepTransmitButtonsVisible(): void {
    // Moving one panel shifts the rest of the default stack, so look again.
    for (let pass = 0; pass < renderedExtensions.length; pass += 1) {
      for (const { id } of renderedExtensions) {
        const host = hostElement;
        const section = awaitsFirstOpenPlace(id) ? panelSection(id) : null;
        const covers = section && panelRect(id);
        if (!host || !section || !covers) {
          continue;
        }
        const buttons = [...document.querySelectorAll(TRANSMIT_KEY_CONTROLS_SELECTOR)]
          .filter((button) => !host.contains(button))
          .map((button) => visibleRect(button, host.getBoundingClientRect()))
          .filter((rect) => rect !== null);
        if (!buttons.length || ((viewport.width >= FREE_PLACEMENT_MIN_WIDTH || openedByUser.has(id))
          && !buttons.some((button) => localExtensionRectsOverlap(covers, button)))) {
          continue;
        }
        const others = renderedExtensions
          .filter((other) => other.id !== id && modeFor(other.id) !== 'collapsed')
          .map((other) => panelRect(other.id))
          .filter((rect) => rect !== null);
        const { width, height } = section.getBoundingClientRect();
        const place = viewport.width < FREE_PLACEMENT_MIN_WIDTH
          ? null : placeLocalExtensionClear({ width, height }, viewport, buttons, others);
        if (place) {
          firstOpen[id] = place;
        } else if (!openedByUser.has(id)) {
          if (section.contains(document.activeElement)) {
            api.setKeyboardScope(null);
          }
          firstOpen[id] = 'collapsed';
          disposeExtension(id);
        } else {
          touch(id);
        }
        flushSync();
      }
    }
  }

  // Place panels when they open and when the window size changes. If the
  // buttons are not on the page yet, wait for them, place once more and stop.
  const awaitingFirstOpen = $derived(renderedExtensions.some(({ id }) => awaitsFirstOpenPlace(id)));
  $effect(() => {
    if (!hostElement || !awaitingFirstOpen) {
      return;
    }
    void [viewport, renderedExtensions, dockLayout];
    let check = requestAnimationFrame(keepTransmitButtonsVisible);
    const observer = new MutationObserver((changes) => {
      const appeared = changes.some(({ addedNodes }) => [...addedNodes].some((node) => node instanceof Element
        && (node.matches(TRANSMIT_KEY_CONTROLS_SELECTOR) || node.querySelector(TRANSMIT_KEY_CONTROLS_SELECTOR))));
      if (appeared) {
        observer.disconnect();
        cancelAnimationFrame(check);
        check = requestAnimationFrame(keepTransmitButtonsVisible);
      }
    });
    if (!document.querySelector(TRANSMIT_KEY_CONTROLS_SELECTOR)) {
      observer.observe(document.body, { childList: true, subtree: true });
    }
    return () => {
      observer.disconnect();
      cancelAnimationFrame(check);
    };
  });

  // The host element appears only once a panel is registered, so the first
  // measurement in onMount sees the whole window. Measure again when the host
  // binds and whenever its bounds change (app chrome, window, zoom).
  $effect(() => {
    if (!hostElement) {
      return;
    }
    untrack(measureViewport);
    if (typeof ResizeObserver === 'undefined') {
      return;
    }
    const observer = new ResizeObserver(measureViewport);
    observer.observe(hostElement);
    return () => observer.disconnect();
  });

  /** Current floating size: live resize, stored size, else the window-based default. */
  function sizeFor(id: string): LocalExtensionFloatingSize | undefined {
    if (modeFor(id) !== 'floating' || viewport.width < FREE_PLACEMENT_MIN_WIDTH) {
      return undefined;
    }
    if (dragSize?.id === id) {
      return clampLocalExtensionSize(dragSize, viewport);
    }
    const stored = getLocalExtensionSize(dockLayout, id);
    if (stored) {
      return clampLocalExtensionSize(stored, viewport);
    }
    return defaultLocalExtensionSize(viewport, registrations.get(id)?.preferredSize);
  }

  /** Where a floating panel sits when the user or the first-open check moved it; undefined = default stack. */
  function freePositionFor(id: string): LocalExtensionFloatingPosition | undefined {
    if (modeFor(id) !== 'floating' || viewport.width < FREE_PLACEMENT_MIN_WIDTH) {
      return undefined;
    }
    const panelWidth = sizeFor(id)?.width;
    if (dragPosition?.id === id) {
      return clampLocalExtensionPosition(dragPosition, viewport, panelWidth);
    }
    const automatic = firstOpen[id];
    const stored = getLocalExtensionPosition(dockLayout, id)
      ?? (automatic === 'collapsed' ? undefined : automatic);
    return stored ? clampLocalExtensionPosition(stored, viewport, panelWidth) : undefined;
  }

  function panelStyle(id: string): string | undefined {
    const position = freePositionFor(id);
    const size = sizeFor(id);
    if (!position && !size) {
      return undefined;
    }
    let style = '';
    if (position) {
      style += `--lx-x:${position.x}px;--lx-y:${position.y}px;z-index:${frontOrder.indexOf(id) + 2};`;
    }
    if (size) {
      style += `--lx-w:${size.width}px;--lx-h:${size.height}px;`;
    }
    return style;
  }

  function bringToFront(id: string): void {
    if (frontOrder[frontOrder.length - 1] !== id) {
      frontOrder = [...frontOrder.filter((candidate) => candidate !== id), id];
    }
  }

  function onHeaderPointerDown(event: PointerEvent, id: string): void {
    // One pointer owns a drag; a second pointer cannot take it over.
    if (dragSession || event.button !== 0 || modeFor(id) !== 'floating') {
      return;
    }
    if ((event.target as Element | null)?.closest('button')) {
      return;
    }
    measureViewport();
    if (viewport.width < FREE_PLACEMENT_MIN_WIDTH) {
      return;
    }
    const header = event.currentTarget as HTMLElement;
    let origin = freePositionFor(id);
    if (!origin) {
      const rect = header.closest('section')?.getBoundingClientRect();
      const hostTop = hostElement?.getBoundingClientRect().top ?? 0;
      origin = { x: rect?.left ?? 0, y: (rect?.top ?? 0) - hostTop };
    }
    dragSession = { id, pointerId: event.pointerId, startX: event.clientX, startY: event.clientY, origin };
    header.setPointerCapture?.(event.pointerId);
    event.preventDefault();
  }

  function onHeaderPointerMove(event: PointerEvent): void {
    if (!dragSession || event.pointerId !== dragSession.pointerId) {
      return;
    }
    const next = clampLocalExtensionPosition(
      {
        x: dragSession.origin.x + event.clientX - dragSession.startX,
        y: dragSession.origin.y + event.clientY - dragSession.startY,
      },
      viewport,
      sizeFor(dragSession.id)?.width,
    );
    dragPosition = { id: dragSession.id, ...next };
  }

  /** Drop an unfinished drag without saving (lost capture, cancel, header removed). */
  function cancelHeaderDrag(event?: PointerEvent): void {
    if (!dragSession || (event && event.pointerId !== dragSession.pointerId)) {
      return;
    }
    dragSession = null;
    dragPosition = null;
  }

  /** Save only on the owning pointer's own release. */
  function endHeaderDrag(event: PointerEvent): void {
    if (!dragSession || event.pointerId !== dragSession.pointerId) {
      return;
    }
    const id = dragSession.id;
    const position = dragPosition && clampLocalExtensionPosition(dragPosition, viewport, sizeFor(id)?.width);
    dragSession = null;
    dragPosition = null;
    (event.currentTarget as HTMLElement).releasePointerCapture?.(event.pointerId);
    if (position) {
      dockLayout = setLocalExtensionPosition(dockLayout, id, position);
      saveLocalExtensionDockLayout(dockLayout);
    }
  }

  /** Svelte action: a header removed mid-drag (dock, collapse, unmount) ends its drag. */
  function trackDragHandle(_node: HTMLElement, id: string) {
    return {
      destroy() {
        if (dragSession?.id === id) {
          dragSession = null;
          dragPosition = null;
        }
      },
    };
  }

  function onResizePointerDown(event: PointerEvent, id: string, edge: 'e' | 's' | 'se'): void {
    // One pointer owns a resize; a second pointer cannot take it over.
    if (resizeSession || dragSession || event.button !== 0 || modeFor(id) !== 'floating') {
      return;
    }
    measureViewport();
    if (viewport.width < FREE_PLACEMENT_MIN_WIDTH) {
      return;
    }
    event.stopPropagation();
    const origin = sizeFor(id) ?? defaultLocalExtensionSize(viewport, registrations.get(id)?.preferredSize);
    resizeSession = { id, pointerId: event.pointerId, startX: event.clientX, startY: event.clientY, origin, edge };
    (event.currentTarget as HTMLElement).setPointerCapture?.(event.pointerId);
    event.preventDefault();
  }

  function onResizePointerMove(event: PointerEvent): void {
    if (!resizeSession || event.pointerId !== resizeSession.pointerId) {
      return;
    }
    const dx = event.clientX - resizeSession.startX;
    const dy = event.clientY - resizeSession.startY;
    dragSize = {
      id: resizeSession.id,
      ...clampLocalExtensionSize(
        {
          width: resizeSession.origin.width + (resizeSession.edge === 's' ? 0 : dx),
          height: resizeSession.origin.height + (resizeSession.edge === 'e' ? 0 : dy),
        },
        viewport,
      ),
    };
  }

  /** Drop an unfinished resize without saving (lost capture, cancel, handle removed). */
  function cancelResizeDrag(event?: PointerEvent): void {
    if (!resizeSession || (event && event.pointerId !== resizeSession.pointerId)) {
      return;
    }
    resizeSession = null;
    dragSize = null;
  }

  /** Save only on the owning pointer's own release. */
  function endResizeDrag(event: PointerEvent): void {
    if (!resizeSession || event.pointerId !== resizeSession.pointerId) {
      return;
    }
    const size = dragSize && clampLocalExtensionSize(dragSize, viewport);
    const id = resizeSession.id;
    resizeSession = null;
    dragSize = null;
    (event.currentTarget as HTMLElement).releasePointerCapture?.(event.pointerId);
    if (size) {
      dockLayout = setLocalExtensionSize(dockLayout, id, size);
      saveLocalExtensionDockLayout(dockLayout);
    }
  }

  /** Svelte action: a handle removed mid-resize (dock, collapse, unmount) ends it. */
  function trackResizeHandle(_node: HTMLElement, id: string) {
    return {
      destroy() {
        if (resizeSession?.id === id) {
          resizeSession = null;
          dragSize = null;
        }
      },
    };
  }

  /** The Float button returns a moved panel to its default place in the stack. */
  function floatPanel(id: string): void {
    dockLayout = setLocalExtensionPosition(dockLayout, id, null);
    setDockMode(id, 'floating');
  }

  function setDockMode(id: string, mode: LocalExtensionDockMode): void {
    forgetFirstOpen(id);
    openedByUser.add(id);
    dockLayout = setLocalExtensionDockMode(dockLayout, id, mode);
    saveLocalExtensionDockLayout(dockLayout);
    if (mode === 'collapsed') {
      api.setKeyboardScope(null);
    }
    const registration = registrations.get(id);
    if (registration) {
      void renderExtension(registration);
    }
  }

  const api = createDefaultLocalExtensionHostApi(registerExtension);

  async function loadExtensionAssets(list: LocalExtensionDescriptor[]): Promise<void> {
    await tick();
    for (const extension of list) {
      if (extension.style) {
        const link = document.createElement('link');
        link.rel = 'stylesheet';
        link.href = extension.style;
        link.dataset.localExtensionId = extension.id;
        document.head.appendChild(link);
      }

      const script = document.createElement('script');
      script.src = extension.entry;
      script.async = true;
      script.dataset.localExtensionId = extension.id;
      document.body.appendChild(script);
    }
  }

  function unloadExtensionAssets(): void {
    for (const extension of extensions) {
      disposeExtension(extension.id);
    }
    document
      .querySelectorAll('[data-local-extension-id]')
      .forEach((node) => node.parentNode?.removeChild(node));
  }

  onMount(() => {
    let disposed = false;
    const uninstallApi = installLocalExtensionHostApi(window, api);
    dockLayout = loadLocalExtensionDockLayout();
    measureViewport();
    window.addEventListener('resize', measureViewport);

    // Public host boundary: this component only mounts generic same-origin
    // extension URLs from the local manifest. Extension implementations stay
    // behind the local endpoint and are never imported into the open frontend.
    void loadLocalExtensionManifest().then((manifest) => {
      if (!disposed) {
        extensions = manifest?.extensions ?? [];
        void loadExtensionAssets(extensions);
      }
    });

    return () => {
      disposed = true;
      unloadExtensionAssets();
      extensions = [];
      renderedExtensions = [];
      registrations.clear();
      uninstallApi();
      window.removeEventListener('resize', measureViewport);
    };
  });
</script>

<ConfirmDialog open={confirmOpen} message={confirmMessage} error={confirmError} busy={confirmBusy}
  capability={confirmCapability}
  confirmLabel={t('common.action.ok')} cancelLabel={t('common.action.cancel')}
  onConfirm={handleConfirmOk} onCancel={handleConfirmCancel} />
<BottomSheet bind:open={controlsOpen} title={t('core.settings.dialogLabel')}>
  <AgcPanel /><RitXitPanel /><AntennaPanel /><CwPanel />
</BottomSheet>

{#if renderedExtensions.length > 0}
  <aside class="local-extension-host" aria-label="Local extensions" bind:this={hostElement}>
    {#each dockModes as dockMode}
      {@const dockedExtensions = extensionsForMode(dockMode)}
      {#if dockedExtensions.length > 0}
        <div class={`local-extension-stack local-extension-stack--${dockMode}`}>
          {#each dockedExtensions as extension (extension.id)}
            {@const currentMode = modeFor(extension.id)}
            {@const title = extension.title ?? 'Local extension'}
            <section
              class="local-extension-panel"
              class:local-extension-panel--collapsed={currentMode === 'collapsed'}
              class:local-extension-panel--free={freePositionFor(extension.id) !== undefined}
              class:local-extension-panel--sized={sizeFor(extension.id) !== undefined}
              data-local-extension-mount={extension.mount}
              data-local-extension-dock-mode={currentMode}
              style={panelStyle(extension.id)}
              onpointerdowncapture={() => { bringToFront(extension.id); touch(extension.id); }}
              onkeydowncapture={() => touch(extension.id)}
              onfocusin={() => bringToFront(extension.id)}
            >
              {#if currentMode === 'collapsed'}
                <button
                  class="local-extension-pill"
                  type="button"
                  aria-label={`Restore ${title}`}
                  title={`Restore ${title}`}
                  onclick={() => setDockMode(extension.id, DEFAULT_LOCAL_EXTENSION_DOCK_MODE)}
                >
                  <Move size={14} aria-hidden="true" />
                  <span>{title}</span>
                </button>
              {:else}
                <!-- Pointer drag is a mouse/touch enhancement; keyboard users move panels with the dock buttons. -->
                <!-- svelte-ignore a11y_no_static_element_interactions -->
                <header
                  class="local-extension-header"
                  class:local-extension-header--draggable={currentMode === 'floating'}
                  data-local-extension-drag-handle
                  onpointerdown={(event) => onHeaderPointerDown(event, extension.id)}
                  onpointermove={onHeaderPointerMove}
                  onpointerup={endHeaderDrag}
                  onpointercancel={cancelHeaderDrag}
                  onlostpointercapture={cancelHeaderDrag}
                  use:trackDragHandle={extension.id}
                >
                  <div class="local-extension-title">{title}</div>
                  <div class="local-extension-tools" aria-label={`${title} dock placement`}>
                    <button
                      type="button"
                      aria-label={`Float ${title}`}
                      aria-pressed={currentMode === 'floating'}
                      title="Float"
                      onclick={() => floatPanel(extension.id)}
                    >
                      <Move size={14} aria-hidden="true" />
                    </button>
                    <button
                      type="button"
                      aria-label={`Dock ${title} left`}
                      aria-pressed={currentMode === 'dock-left'}
                      title="Dock left"
                      onclick={() => setDockMode(extension.id, 'dock-left')}
                    >
                      <PanelLeft size={14} aria-hidden="true" />
                    </button>
                    <button
                      type="button"
                      aria-label={`Dock ${title} right`}
                      aria-pressed={currentMode === 'dock-right'}
                      title="Dock right"
                      onclick={() => setDockMode(extension.id, 'dock-right')}
                    >
                      <PanelRight size={14} aria-hidden="true" />
                    </button>
                    <button
                      type="button"
                      aria-label={`Dock ${title} bottom`}
                      aria-pressed={currentMode === 'dock-bottom'}
                      title="Dock bottom"
                      onclick={() => setDockMode(extension.id, 'dock-bottom')}
                    >
                      <PanelBottom size={14} aria-hidden="true" />
                    </button>
                    <button
                      type="button"
                      aria-label={`Collapse ${title}`}
                      title="Collapse"
                      onclick={() => setDockMode(extension.id, 'collapsed')}
                    >
                      <Minimize2 size={14} aria-hidden="true" />
                    </button>
                  </div>
                </header>
              {/if}
              <div
                class="local-extension-content"
                class:local-extension-content--collapsed={currentMode === 'collapsed'}
                data-local-extension-container={extension.id}
              ></div>
              {#if currentMode === 'floating'}
                <!-- Mouse resize; keyboard and touch users keep the dock buttons, narrow sheets hide these. -->
                <!-- svelte-ignore a11y_no_static_element_interactions -->
                <div
                  class="local-extension-resize local-extension-resize--e"
                  data-local-extension-resize="e"
                  aria-hidden="true"
                  onpointerdown={(event) => onResizePointerDown(event, extension.id, 'e')}
                  onpointermove={onResizePointerMove}
                  onpointerup={endResizeDrag}
                  onpointercancel={cancelResizeDrag}
                  onlostpointercapture={cancelResizeDrag}
                  use:trackResizeHandle={extension.id}
                ></div>
                <!-- svelte-ignore a11y_no_static_element_interactions -->
                <div
                  class="local-extension-resize local-extension-resize--s"
                  data-local-extension-resize="s"
                  aria-hidden="true"
                  onpointerdown={(event) => onResizePointerDown(event, extension.id, 's')}
                  onpointermove={onResizePointerMove}
                  onpointerup={endResizeDrag}
                  onpointercancel={cancelResizeDrag}
                  onlostpointercapture={cancelResizeDrag}
                  use:trackResizeHandle={extension.id}
                ></div>
                <!-- svelte-ignore a11y_no_static_element_interactions -->
                <div
                  class="local-extension-resize local-extension-resize--se"
                  data-local-extension-resize="se"
                  aria-hidden="true"
                  onpointerdown={(event) => onResizePointerDown(event, extension.id, 'se')}
                  onpointermove={onResizePointerMove}
                  onpointerup={endResizeDrag}
                  onpointercancel={cancelResizeDrag}
                  onlostpointercapture={cancelResizeDrag}
                  use:trackResizeHandle={extension.id}
                ></div>
              {/if}
            </section>
          {/each}
        </div>
      {/if}
    {/each}
  </aside>
{/if}

<style>
  .local-extension-host {
    position: fixed;
    inset: 0;
    top: var(--rp-chrome-top, 0px); /* MOR-3845 */
    z-index: 1250;
    pointer-events: none;
  }

  .local-extension-stack {
    position: fixed;
    display: flex;
    gap: 8px;
    pointer-events: none;
  }

  .local-extension-stack--floating {
    right: 12px;
    bottom: 12px;
    flex-direction: column;
    width: auto;
    max-width: calc(100vw - 24px);
    max-height: calc(100dvh - var(--rp-chrome-top, 0px) - 24px);
    overflow-y: auto;
    pointer-events: auto;
  }

  .local-extension-stack--floating .local-extension-panel {
    width: min(420px, calc(100vw - 24px));
  }

  .local-extension-stack--dock-right,
  .local-extension-stack--dock-left {
    top: calc(var(--rp-chrome-top, 0px) + 12px);
    bottom: 12px;
    flex-direction: column;
    width: min(440px, 34vw, calc(100vw - 24px));
  }

  .local-extension-stack--dock-right {
    right: 12px;
  }

  .local-extension-stack--dock-left {
    left: 12px;
  }

  .local-extension-stack--dock-bottom {
    right: 12px;
    bottom: 12px;
    left: 12px;
    flex-direction: row;
    align-items: flex-end;
    max-height: min(360px, 45dvh, calc(100dvh - var(--rp-chrome-top, 0px) - 24px));
  }

  .local-extension-stack--collapsed {
    right: 12px;
    bottom: 12px;
    flex-flow: row-reverse wrap;
    max-width: calc(100vw - 24px);
  }

  /* MOR-6379: the collapsed pills sit above the phone bottom bar (PTT)
     instead of over it; without a bar the offset is exactly as before.
     MOR-6531: and above the notice that can stand on that bar. */
  :global(:root:has(.m-tuning-strip)) .local-extension-stack--collapsed {
    bottom: calc(var(--rp-bottom-bar-height, 0px) + var(--m-mod-notice-height, 0px) + 12px);
  }

  /* MOR-6379: while a modal bottom sheet (TX settings) is open the
     collapsed pills hide so they cannot cover the sheet's controls. */
  :global(:root:has(.m-sheet-backdrop)) .local-extension-stack--collapsed {
    visibility: hidden;
  }

  .local-extension-panel {
    position: relative;
    display: flex;
    min-height: min(220px, calc(100dvh - var(--rp-chrome-top, 0px) - 24px));
    max-height: min(560px, calc(100dvh - var(--rp-chrome-top, 0px) - 24px));
    flex: 1 1 auto;
    flex-direction: column;
    overflow: hidden;
    border: 1px solid var(--v2-border-panel);
    border-radius: 4px;
    background: var(--v2-bg-card);
    box-shadow: var(--v2-shadow-md, 0 12px 30px rgba(0, 0, 0, 0.35));
    pointer-events: auto;
  }

  /* A floating panel with a host size (first-open default, preference or user resize). */
  .local-extension-stack--floating .local-extension-panel--sized {
    width: var(--lx-w);
    max-width: calc(100vw - 24px);
    height: var(--lx-h);
    max-height: calc(100dvh - var(--rp-chrome-top, 0px) - 24px);
    flex: none;
  }

  .local-extension-resize {
    position: absolute;
    z-index: 3;
    touch-action: none;
  }

  .local-extension-resize--e {
    top: 0;
    right: -4px;
    width: 8px;
    height: 100%;
    cursor: ew-resize;
  }

  .local-extension-resize--s {
    bottom: -4px;
    left: 0;
    width: 100%;
    height: 8px;
    cursor: ns-resize;
  }

  .local-extension-resize--se {
    right: -5px;
    bottom: -5px;
    width: 14px;
    height: 14px;
    cursor: nwse-resize;
  }

  .local-extension-stack--dock-right .local-extension-panel,
  .local-extension-stack--dock-left .local-extension-panel {
    min-height: 0;
    max-height: none;
  }

  .local-extension-stack--dock-bottom .local-extension-panel {
    min-width: min(360px, calc(100vw - 24px));
    min-height: min(180px, 45dvh, calc(100dvh - var(--rp-chrome-top, 0px) - 24px));
    max-height: min(360px, 45dvh, calc(100dvh - var(--rp-chrome-top, 0px) - 24px));
  }

  .local-extension-panel--collapsed {
    min-height: 0;
    border-radius: 999px;
    background: var(--v2-bg-card);
  }

  .local-extension-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    border-bottom: 1px solid var(--v2-border-panel);
  }

  .local-extension-header--draggable {
    cursor: grab;
    touch-action: none;
    user-select: none;
  }

  .local-extension-header--draggable:active {
    cursor: grabbing;
  }

  .local-extension-title {
    min-width: 0;
    padding: 6px 8px;
    overflow: hidden;
    color: var(--v2-text-secondary);
    font: 600 11px/1.2 var(--v2-font-mono, var(--font-mono));
    text-overflow: ellipsis;
    text-transform: uppercase;
    white-space: nowrap;
  }

  .local-extension-tools {
    display: flex;
    flex: 0 0 auto;
    align-items: center;
    gap: 2px;
    padding: 4px;
  }

  .local-extension-tools button,
  .local-extension-pill {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    border: 1px solid transparent;
    color: var(--v2-text-secondary);
    background: transparent;
    cursor: pointer;
  }

  .local-extension-tools button {
    width: 28px;
    height: 28px;
    border-radius: 4px;
  }

  .local-extension-tools button:hover,
  .local-extension-tools button[aria-pressed='true'] {
    border-color: var(--v2-border);
    color: var(--v2-text-primary);
    background: var(--v2-bg-input);
  }

  .local-extension-pill {
    min-height: 32px;
    gap: 6px;
    padding: 0 10px;
    border-radius: 999px;
    border-color: var(--v2-border-panel);
    box-shadow: var(--v2-shadow-sm, 0 8px 18px rgba(0, 0, 0, 0.28));
    font: 600 11px/1.2 var(--v2-font-mono, var(--font-mono));
    text-transform: uppercase;
  }

  .local-extension-pill span {
    max-width: min(220px, calc(100vw - 96px));
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .local-extension-content {
    display: block;
    width: 100%;
    min-height: 0;
    flex: 1 1 auto;
    overflow: auto;
    background: transparent;
  }

  .local-extension-content--collapsed {
    display: none;
  }

  @media (min-width: 761px) {
    /* Moved by the user (MOR-5015): placed inside the host area, below the app chrome. */
    .local-extension-stack--floating .local-extension-panel--free {
      position: fixed;
      top: calc(var(--rp-chrome-top, 0px) + var(--lx-y, 0px));
      left: var(--lx-x, 0px);
      width: var(--lx-w, min(420px, calc(100vw - 24px)));
      max-width: calc(100vw - 24px);
      flex: none;
    }
  }

  @media (max-width: 760px) {
    .local-extension-stack--floating,
    .local-extension-stack--dock-right,
    .local-extension-stack--dock-left,
    .local-extension-stack--dock-bottom {
      right: 8px;
      bottom: 8px;
      left: 8px;
      top: auto;
      width: auto;
      max-height: min(52dvh, 420px, calc(100dvh - var(--rp-chrome-top, 0px) - 16px));
      flex-direction: column;
    }

    .local-extension-stack--collapsed {
      right: 8px;
      bottom: 8px;
      left: 8px;
      justify-content: flex-end;
    }

    /* MOR-6379: same bar clearance as above, with the narrow 8px offset. */
    :global(:root:has(.m-tuning-strip)) .local-extension-stack--collapsed {
      bottom: calc(var(--rp-bottom-bar-height, 0px) + var(--m-mod-notice-height, 0px) + 8px);
    }

    .local-extension-panel,
    .local-extension-stack--dock-bottom .local-extension-panel {
      min-width: 0;
      min-height: min(180px, 52dvh, calc(100dvh - var(--rp-chrome-top, 0px) - 16px));
      max-height: min(52dvh, 420px, calc(100dvh - var(--rp-chrome-top, 0px) - 16px));
    }

    /* MOR-6379: this later rule wins over the collapsed min-height above
       on equal specificity, stretching pills to 180px over the PTT bar —
       the double class keeps collapsed panels at min-height 0 here. */
    .local-extension-panel.local-extension-panel--collapsed {
      min-height: 0;
    }

    .local-extension-stack--floating .local-extension-panel {
      width: auto;
    }

    /* Touch and narrow layouts keep the sheet behavior: no mouse resize. */
    .local-extension-resize {
      display: none;
    }
  }

  /* MOR-6398: keep expanded panels between the phone's bars. Portrait
     also reserves the MOD-input notice above the tuning strip. */
  :global(:root:has(.m-tuning-strip)) .local-extension-host {
    --lx-top-edge: var(--rp-chrome-top, 0px);
    --lx-bottom-edge: calc(var(--rp-bottom-bar-height, 0px) + var(--m-mod-notice-height, 0px));
  }

  :global(:root:has(.m-landscape)) .local-extension-host {
    --lx-top-edge: var(--m-ls-overlay-bottom, calc(var(--rp-chrome-top, 0px) + 56px));
    --lx-bottom-edge: 0px;
  }

  :global(:root:has(.m-tuning-strip, .m-landscape)) .local-extension-host {
    --lx-available-height: max(0px, calc(100dvh - var(--lx-top-edge) - var(--lx-bottom-edge) - 18px));
  }

  :global(:root:has(.m-tuning-strip)) .local-extension-stack:not(.local-extension-stack--collapsed) {
    bottom: calc(var(--lx-bottom-edge) + 8px);
  }

  /* Leave gaps in the landscape floating stack tappable on the scope. */
  :global(:root:has(.m-landscape)) .local-extension-stack--floating {
    pointer-events: none;
  }

  @media (max-width: 760px) {
    :global(:root:has(.m-tuning-strip, .m-landscape)) .local-extension-stack:not(.local-extension-stack--collapsed),
    :global(:root:has(.m-tuning-strip, .m-landscape)) .local-extension-panel:not(.local-extension-panel--collapsed) {
      min-height: 0;
      max-height: min(52dvh, 420px, var(--lx-available-height));
    }
  }

  @media (min-width: 761px) {
    :global(:root:has(.m-tuning-strip, .m-landscape)) .local-extension-stack--dock-right,
    :global(:root:has(.m-tuning-strip, .m-landscape)) .local-extension-stack--dock-left {
      top: calc(var(--lx-top-edge) + 6px);
    }

    :global(:root:has(.m-tuning-strip, .m-landscape)) .local-extension-stack--floating,
    :global(:root:has(.m-tuning-strip, .m-landscape)) .local-extension-stack--floating .local-extension-panel {
      min-height: 0;
      max-height: var(--lx-available-height);
    }

    :global(:root:has(.m-tuning-strip, .m-landscape)) .local-extension-stack--dock-bottom,
    :global(:root:has(.m-tuning-strip, .m-landscape)) .local-extension-stack--dock-bottom .local-extension-panel {
      min-height: min(180px, 45dvh, var(--lx-available-height));
      max-height: min(360px, 45dvh, var(--lx-available-height));
    }

    /* A panel the user moved keeps its place between the same two edges. */
    :global(:root:has(.m-tuning-strip, .m-landscape)) .local-extension-stack--floating .local-extension-panel--free {
      top: clamp(
        var(--lx-top-edge) + 6px,
        var(--rp-chrome-top, 0px) + var(--lx-y, 0px),
        100dvh - var(--lx-bottom-edge) - 12px - min(var(--lx-h, 0px), var(--lx-available-height))
      );
    }
  }
</style>
