<script lang="ts">
  import { TRANSMIT_CAPABILITIES, TRANSMIT_KEY_CONTROLS_SELECTOR, type TransmitCapability } from '$lib/transmit-capabilities';
  import { flushSync, getContext, mount, onMount, tick, unmount, untrack } from 'svelte';
  import FreedvPanel from '../../components-v2/panels/FreedvPanel.svelte';
  import { isDigitalVoiceOn } from '$lib/radio/digital-voice';
  import { hasCapability } from '$lib/stores/capabilities.svelte';
  import { getConnectionStatus, getRadioPowerOn } from '$lib/stores/connection.svelte';
  import { getLayoutMode } from '$lib/stores/layout.svelte';
  import { getTheme } from '../../components-v2/theme/theme-switcher';
  import { runtime } from '$lib/runtime';
  import { bindHostUi, openHostRadioControls, powerRequestAllowed, publishHostSnapshot, publishListening, resolveLayoutDisplay } from './host-ui';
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
      layout: resolveLayoutDisplay(getLayoutMode(), undefined, runtime.caps), theme: getTheme() });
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
    clampLocalExtensionPosition,
    clampLocalExtensionSize,
    defaultLocalExtensionSize,
    EXTENSION_LAYOUT,
    type ExtensionLayout,
    getLocalExtensionDockMode,
    getLocalExtensionPosition,
    getLocalExtensionRestoreMode,
    getLocalExtensionSize,
    layoutLocalExtensionPanels,
    loadLocalExtensionDockLayout,
    LOCAL_EXTENSION_SHEET_MAX_WIDTH,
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

  const layout = getContext<ExtensionLayout | undefined>(EXTENSION_LAYOUT);
  const phone = $derived(layout?.phone);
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
  const RESIZE_EDGES = ['e', 's', 'se'] as const;
  const disposers = new Map<string, () => void>();
  const registrations = new Map<string, LocalExtensionRegistration>();
  /**
   * Extensions whose render ran or is pending; render is once per registration,
   * dispose only on unload. The value names the latest registration's render.
   */
  const renders = new Map<string, symbol>();

  function escapeCssIdentifier(value: string): string {
    if (typeof CSS !== 'undefined' && typeof CSS.escape === 'function') {
      return CSS.escape(value);
    }
    return value.replace(/["\\]/g, '\\$&');
  }

  function disposeExtension(id: string): void {
    releaseKeyboardScope(id);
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
    // Render once per extension, the first time its panel is open.
    if (renders.has(extension.id) || modeFor(extension.id) === 'collapsed') {
      return;
    }
    const token = Symbol(extension.id);
    renders.set(extension.id, token);
    await tick();
    // Registered again meanwhile: that call renders, or two disposers would race.
    if (renders.get(extension.id) !== token) {
      return;
    }
    const container = document.querySelector<HTMLElement>(
      `[data-local-extension-container="${escapeCssIdentifier(extension.id)}"]`,
    );
    if (!container) {
      renders.delete(extension.id);
      return;
    }

    container.replaceChildren();
    const dispose = extension.render(container, keyboardGatedApi(extension.id));
    if (typeof dispose !== 'function') {
      return;
    }
    // Registered again from inside render: nobody else would ever call this one.
    if (renders.get(extension.id) !== token) {
      dispose();
      return;
    }
    disposers.set(extension.id, dispose);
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

    if (renders.has(extension.id)) {
      // A re-registered extension is disposed and rendered fresh.
      disposeExtension(extension.id);
      renders.delete(extension.id);
    }
    registrations.set(extension.id, extension);
    renderedExtensions = describeRegisteredExtensions();
    void renderExtension(extension);
  }

  // A phone choice lasts for this session only. Use manifest order, not
  // asynchronous script arrival order, for the initial saved open panel.
  let phoneChoice = $state<string | null | undefined>();
  const phonePanel = $derived(phoneChoice !== undefined ? phoneChoice : renderedExtensions.find(({ id }) => {
    const saved = dockLayout.extensions[id];
    return saved && saved.mode !== 'collapsed' && (saved.mode !== 'floating' || saved.position);
  })?.id);

  function modeFor(id: string): LocalExtensionDockMode {
    if (phone) return phonePanel === id ? 'floating' : 'collapsed';
    return firstOpen[id] === 'collapsed' ? 'collapsed' : getLocalExtensionDockMode(dockLayout, id);
  }

  function floatingPosition(id: string): LocalExtensionFloatingPosition | undefined {
    if (dragPosition?.id === id) {
      return dragPosition;
    }
    const automatic = firstOpen[id];
    return getLocalExtensionPosition(dockLayout, id)
      ?? (automatic === 'collapsed' ? undefined : automatic);
  }

  function layoutPanels() {
    return renderedExtensions.map((extension) => {
      const mode = modeFor(extension.id);
      const collapsed = mode === 'collapsed';
      return {
        id: extension.id,
        mode: collapsed ? getLocalExtensionRestoreMode(dockLayout, extension.id) : mode,
        collapsed,
        position: floatingPosition(extension.id),
        size: dragSize?.id === extension.id ? dragSize : getLocalExtensionSize(dockLayout, extension.id),
        preferredSize: registrations.get(extension.id)?.preferredSize,
      };
    });
  }

  const panelRects = $derived(layoutLocalExtensionPanels(layoutPanels(), viewport));

  function measureViewport(): void {
    if (phone) return;
    const width = window.innerWidth;
    const height = hostElement?.clientHeight || window.innerHeight;
    if (width === viewport.width && height === viewport.height) {
      return;
    }
    viewport = { width, height };
    // Untouched panels are placed anew for the new size.
    for (const id of Object.keys(firstOpen)) {
      if (modeFor(id) === 'floating' && !touched.includes(id)) {
        delete firstOpen[id];
      }
    }
  }

  function awaitsFirstOpenPlace(id: string): boolean {
    return modeFor(id) === 'floating' && !touched.includes(id) && !getLocalExtensionPosition(dockLayout, id);
  }

  function touch(id: string): void {
    if (phone) return;
    if (!touched.includes(id)) {
      touched = [...touched, id];
    }
  }

  /** The visible part of an element in host coordinates. */
  function visibleRect(element: Element, host: DOMRect): LocalExtensionRect | null {
    const rect = element.getBoundingClientRect();
    const x = Math.max(rect.left, host.left);
    const y = Math.max(rect.top, host.top);
    const width = Math.min(rect.right, host.right) - x;
    const height = Math.min(rect.bottom, host.bottom) - y;
    return width > 0 && height > 0 ? { x: x - host.left, y: y - host.top, width, height } : null;
  }

  function panelSection(id: string): HTMLElement | null {
    return hostElement?.querySelector(`[data-local-extension-container="${escapeCssIdentifier(id)}"]`)
      ?.closest('section') ?? null;
  }

  /**
   * Keep every panel without a saved place off the PTT and UNKEY buttons
   * (MOR-6412): move it to a clear place or, where there is none, collapse it
   * unless the user opened it in this session.
   */
  function keepTransmitButtonsVisible(): void {
    const host = hostElement;
    if (!host) {
      return;
    }
    const hostRect = host.getBoundingClientRect();
    const buttons = [...document.querySelectorAll(TRANSMIT_KEY_CONTROLS_SELECTOR)]
      .filter((button) => !host.contains(button))
      .map((button) => visibleRect(button, hostRect))
      .filter((rect) => rect !== null);

    // A move or collapse can shift the other panels in the layout.
    for (let pass = 0; pass < renderedExtensions.length; pass += 1) {
      let layoutChanged = false;
      for (const { id } of renderedExtensions) {
        const section = awaitsFirstOpenPlace(id) ? panelSection(id) : null;
        const covers = section && visibleRect(section, hostRect);
        if (!covers || !buttons.some((button) => localExtensionRectsOverlap(covers, button))) {
          continue;
        }
        const others = renderedExtensions
          .filter((other) => other.id !== id && modeFor(other.id) !== 'collapsed')
          .map((other) => panelSection(other.id))
          .map((panel) => panel && visibleRect(panel, hostRect))
          .filter((rect) => rect !== null);
        const { width, height } = panelRects[id];
        const place = viewport.width <= LOCAL_EXTENSION_SHEET_MAX_WIDTH
          ? null : placeLocalExtensionClear({ width, height }, viewport, buttons, others);
        if (place) {
          firstOpen[id] = place;
        } else if (!openedByUser.has(id)) {
          firstOpen[id] = 'collapsed';
          releasePanelKeyboard(id);
        } else {
          touch(id);
          continue;
        }
        layoutChanged = true;
        flushSync();
      }
      if (!layoutChanged) {
        break;
      }
    }
  }

  // Place panels when they open and when the window size changes. If the
  // buttons are not on the page yet, wait for them, place once more and stop.
  const awaitingFirstOpen = $derived(renderedExtensions.some(({ id }) => awaitsFirstOpenPlace(id)));
  $effect(() => {
    if (phone || !hostElement || !awaitingFirstOpen) {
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
    if (phone || !hostElement) {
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
    if (phone || modeFor(id) !== 'floating' || viewport.width <= LOCAL_EXTENSION_SHEET_MAX_WIDTH) {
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

  /** Where a floating panel sits when the user or the first-open check moved it. */
  function freePositionFor(id: string): LocalExtensionFloatingPosition | undefined {
    if (phone || modeFor(id) !== 'floating' || viewport.width <= LOCAL_EXTENSION_SHEET_MAX_WIDTH) {
      return undefined;
    }
    if (floatingPosition(id)) {
      const { x, y } = panelRects[id];
      return { x, y };
    }
    return undefined;
  }

  function panelStyle(id: string): string {
    const rect = panelRects[id];
    let style = `--lx-x:${rect.x}px;--lx-y:${rect.y}px;--lx-w:${rect.width}px;--lx-h:${rect.height}px;`;
    // The panel used last is on top; docked panels stay below floating ones.
    if (modeFor(id) === 'floating' && (frontOrder.includes(id) || freePositionFor(id) !== undefined)) {
      style += `z-index:${frontOrder.indexOf(id) + 4};`;
    }
    return style;
  }

  function bringToFront(id: string): void {
    if (phone) return;
    if (frontOrder[frontOrder.length - 1] !== id) {
      frontOrder = [...frontOrder.filter((candidate) => candidate !== id), id];
    }
  }

  function onHeaderPointerDown(event: PointerEvent, id: string): void {
    // One pointer owns a drag; a second pointer cannot take it over.
    if (phone || dragSession || event.button !== 0 || modeFor(id) !== 'floating') {
      return;
    }
    if ((event.target as Element | null)?.closest('button')) {
      return;
    }
    measureViewport();
    if (viewport.width <= LOCAL_EXTENSION_SHEET_MAX_WIDTH) {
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
    if (viewport.width <= LOCAL_EXTENSION_SHEET_MAX_WIDTH) {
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

  const openPanels = $derived(renderedExtensions
    .filter(({ id }) => modeFor(id) !== 'collapsed').map(({ id }) => id));
  let keyboardScopeOwner: string | null = null;

  function releaseKeyboardScope(id: string | null): void {
    if (id === null || keyboardScopeOwner === id || keyboardScopeOwner === null) {
      keyboardScopeOwner = null;
      hostApi.setKeyboardScope(null);
    }
  }

  /** Focus left in a hidden field would swallow the radio's hotkeys. */
  function releasePanelKeyboard(id: string): void {
    const focused = document.activeElement;
    if (focused instanceof HTMLElement && panelSection(id)?.contains(focused)) {
      focused.blur();
    }
    releaseKeyboardScope(id);
  }

  // A layout switch and a Restore both change which panels are visible.
  // Release a hidden panel's keyboard claim even if focus was elsewhere.
  let previousOpen: string[] = [];
  let wasPhone = false;
  $effect.pre(() => {
    const open = openPanels;
    if (renderedExtensions.length && !open.length) releaseKeyboardScope(null);
    if (layout) layout.panels = !renderedExtensions.length ? 'none' : open.length ? 'open' : 'collapsed';
    if (phone || wasPhone) {
      untrack(() => {
        cancelHeaderDrag();
        cancelResizeDrag();
        for (const id of previousOpen) {
          if (!open.includes(id)) releasePanelKeyboard(id);
        }
        for (const id of open) {
          const registration = registrations.get(id);
          if (registration) void renderExtension(registration);
        }
      });
    }
    previousOpen = open;
    wasPhone = !!phone;
  });

  function setDockMode(id: string, mode: LocalExtensionDockMode): void {
    if (phone) {
      phoneChoice = mode === 'collapsed' ? null : id;
      return;
    }
    // Headers persist across mode changes, so end an active gesture here.
    if (dragSession?.id === id) {
      cancelHeaderDrag();
    }
    if (resizeSession?.id === id) {
      cancelResizeDrag();
    }
    if (mode !== 'collapsed') {
      // Keep an automatically chosen position across a manual collapse and Restore.
      if (modeFor(id) !== 'collapsed' || firstOpen[id] === 'collapsed') {
        delete firstOpen[id];
      }
      touched = touched.filter((candidate) => candidate !== id);
    }
    openedByUser.add(id);
    dockLayout = setLocalExtensionDockMode(dockLayout, id, mode);
    saveLocalExtensionDockLayout(dockLayout);
    if (mode === 'collapsed') {
      releasePanelKeyboard(id);
      return;
    }
    const registration = registrations.get(id);
    if (registration) {
      void renderExtension(registration);
    }
  }

  const hostApi = createDefaultLocalExtensionHostApi(registerExtension);

  // MOR-3139: the built-in FreeDV receive panel. It rides the same host
  // mechanism as external local extensions (same floating chrome, docking
  // and round launcher pills) — no second floating-window mechanism. The
  // title stays mixed-case: the host header uppercases it to FREEDV.
  const FREEDV_EXTENSION_ID = 'freedv';
  const freedvDescriptor: LocalExtensionDescriptor = {
    id: FREEDV_EXTENSION_ID, entry: 'builtin:freedv', mount: 'floating-overlay', title: 'FreeDV',
  };
  function renderFreedvPanel(container: HTMLElement): () => void {
    const component = mount(FreedvPanel, { target: container });
    return () => unmount(component);
  }
  // It opens when FreeDV is switched on and is gone when FreeDV is off —
  // driven by published state, not by the persisted dock layout.
  let dvWasOn = false;
  $effect(() => {
    const on = isDigitalVoiceOn(runtime.state);
    if (on && !extensions.some((candidate) => candidate.id === FREEDV_EXTENSION_ID)) {
      extensions = [...extensions, freedvDescriptor];
      registerExtension({
        id: FREEDV_EXTENSION_ID,
        title: 'FreeDV',
        preferredSize: { width: 300, height: 280 },
        render: renderFreedvPanel,
      });
    }
    if (on && !dvWasOn) {
      setDockMode(FREEDV_EXTENSION_ID, getLocalExtensionRestoreMode(dockLayout, FREEDV_EXTENSION_ID));
    }
    if (!on && dvWasOn) {
      disposeExtension(FREEDV_EXTENSION_ID);
      extensions = extensions.filter((candidate) => candidate.id !== FREEDV_EXTENSION_ID);
      renderedExtensions = renderedExtensions.filter((candidate) => candidate.id !== FREEDV_EXTENSION_ID);
    }
    dvWasOn = on;
  });

  /** A hidden panel never takes the keyboard: the radio's keys must reach Core. */
  function keyboardGatedApi(id: string | null): typeof hostApi {
    return {
      ...hostApi,
      setKeyboardScope: (scope) => {
        if (typeof scope !== 'string' || !scope.trim()) {
          releaseKeyboardScope(id);
        } else if (id === null ? !renderedExtensions.length || openPanels.length > 0 : openPanels.includes(id)) {
          keyboardScopeOwner = id;
          hostApi.setKeyboardScope(scope);
        }
      },
    };
  }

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
    const uninstallApi = installLocalExtensionHostApi(window, keyboardGatedApi(null));
    dockLayout = loadLocalExtensionDockLayout();
    measureViewport();
    window.addEventListener('resize', measureViewport);

    // Public host boundary: this component only mounts generic same-origin
    // extension URLs from the local manifest. Extension implementations stay
    // behind the local endpoint and are never imported into the open frontend.
    void loadLocalExtensionManifest().then((manifest) => {
      if (!disposed) {
        // MOR-3139: the built-in FreeDV panel is not a manifest asset — it
        // survives the manifest load and never gets a script tag.
        extensions = [
          ...(manifest?.extensions ?? []),
          ...extensions.filter(({ id }) => id === FREEDV_EXTENSION_ID),
        ];
        void loadExtensionAssets(extensions.filter(({ id }) => id !== FREEDV_EXTENSION_ID));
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
  <aside
    class="local-extension-host"
    class:phone={!!phone}
    style:bottom={phone ? `${phone.bottom}px` : undefined}
    style:height={phone ? `${phone.height}px` : undefined}
    style:max-height={phone ? `calc(100dvh - ${phone.headerBottom + phone.bottom}px)` : undefined}
    aria-label="Local extensions"
    bind:this={hostElement}
  >
    <!-- One keyed list: a panel's DOM node is never removed, recreated or re-parented. -->
    {#each renderedExtensions as extension (extension.id)}
      {@const currentMode = modeFor(extension.id)}
      {@const title = extension.title ?? 'Local extension'}
      <section
        class="local-extension-panel"
        class:local-extension-panel--collapsed={currentMode === 'collapsed'}
        class:local-extension-panel--free={freePositionFor(extension.id) !== undefined}
        class:local-extension-panel--sized={sizeFor(extension.id) !== undefined}
        inert={currentMode === 'collapsed'}
        data-local-extension-mount={extension.mount}
        data-local-extension-dock-mode={currentMode}
        style={phone ? undefined : panelStyle(extension.id)}
        onpointerdowncapture={() => {
          bringToFront(extension.id);
          touch(extension.id);
        }}
        onkeydowncapture={() => touch(extension.id)}
        onfocusin={() => bringToFront(extension.id)}
      >
        <!-- Pointer drag is a mouse/touch enhancement; keyboard users move panels with the dock buttons. -->
        <!-- svelte-ignore a11y_no_static_element_interactions -->
        <header
          class="local-extension-header"
          class:local-extension-header--draggable={!phone && currentMode === 'floating'}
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
            {#if !phone}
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
            {/if}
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
        <div
          class="local-extension-content"
          data-local-extension-container={extension.id}
        ></div>
        {#if !phone && currentMode === 'floating'}
          <!-- Mouse resize; keyboard and touch users keep the dock buttons, narrow sheets hide these. -->
          {#each RESIZE_EDGES as edge (edge)}
            <!-- svelte-ignore a11y_no_static_element_interactions -->
            <div
              class={`local-extension-resize local-extension-resize--${edge}`}
              data-local-extension-resize={edge}
              aria-hidden="true"
              onpointerdown={(event) => onResizePointerDown(event, extension.id, edge)}
              onpointermove={onResizePointerMove}
              onpointerup={endResizeDrag}
              onpointercancel={cancelResizeDrag}
              onlostpointercapture={cancelResizeDrag}
              use:trackResizeHandle={extension.id}
            ></div>
          {/each}
        {/if}
      </section>
    {/each}
    {#if renderedExtensions.some((extension) => modeFor(extension.id) === 'collapsed')}
      <div class="local-extension-pills">
        {#each renderedExtensions.filter((extension) => modeFor(extension.id) === 'collapsed') as extension (extension.id)}
          {@const title = extension.title ?? 'Local extension'}
          <button
            class="local-extension-pill"
            type="button"
            aria-label={`Restore ${title}`}
            title={`Restore ${title}`}
            onclick={() => setDockMode(extension.id, getLocalExtensionRestoreMode(dockLayout, extension.id))}
          >
            <Move size={14} aria-hidden="true" />
            <span>{title}</span>
          </button>
        {/each}
      </div>
    {/if}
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

  .local-extension-panel {
    position: absolute;
    top: var(--lx-y, auto);
    left: var(--lx-x, auto);
    display: flex;
    width: var(--lx-w, auto);
    height: var(--lx-h, auto);
    flex-direction: column;
    overflow: hidden;
    border: 1px solid var(--v2-border-panel);
    border-radius: 4px;
    background: var(--v2-bg-card);
    box-shadow: var(--v2-shadow-md, 0 12px 30px rgba(0, 0, 0, 0.35));
    pointer-events: auto;
  }

  /* Side docks below the bottom dock. A floating panel nobody has moved or used
     stays below both, so it never hides a dock's buttons; used or moved it gets
     an inline z-index above them. */
  .local-extension-panel[data-local-extension-dock-mode='dock-left'],
  .local-extension-panel[data-local-extension-dock-mode='dock-right'] {
    z-index: 1;
  }

  .local-extension-panel[data-local-extension-dock-mode='dock-bottom'] {
    z-index: 2;
  }

  .local-extension-panel[data-local-extension-dock-mode='floating'] {
    z-index: 0;
  }

  /* Collapsed panels stay laid out so their content, scroll and tools survive. */
  .local-extension-panel--collapsed {
    visibility: hidden;
    pointer-events: none;
  }

  .local-extension-pills {
    position: absolute;
    z-index: 1000;
    right: 12px;
    bottom: 12px;
    display: flex;
    flex-flow: row-reverse wrap;
    gap: 8px;
    max-width: calc(100vw - 24px);
    pointer-events: auto;
  }

  /* The phone layout reserves this space outside the radio scroller.
     Stay below the tuning strip (100), pickers and modal sheets. */
  .local-extension-host.phone {
    top: auto;
    z-index: 80;
    display: flex;
    flex-direction: column;
    overflow: clip;
    contain: paint;
    margin-inline: 8px;
  }

  .phone .local-extension-panel {
    inset: 0;
    min-height: 0;
    flex: 1;
  }

  .phone .local-extension-panel:not(.local-extension-panel--collapsed) {
    position: relative;
  }

  .phone .local-extension-pills {
    position: static;
    flex: none;
    flex-wrap: nowrap;
    justify-content: flex-start;
    overflow-x: auto;
    max-width: 100%;
    padding-block: 8px;
    scrollbar-width: none;
  }

  .phone .local-extension-pill {
    flex: none;
  }

  /* MOR-6379: while a modal bottom sheet (TX settings) is open the
     collapsed pills hide so they cannot cover the sheet's controls. */
  :global(:root:has(.m-sheet-backdrop)) .local-extension-pills {
    visibility: hidden;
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
    background: var(--v2-bg-card);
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

  @media (max-width: 760px) {
    .local-extension-pills {
      right: 8px;
      bottom: 8px;
      left: 8px;
      justify-content: flex-end;
    }

    /* Touch and narrow layouts keep the sheet behavior: no mouse resize. */
    .local-extension-resize {
      display: none;
    }
  }
</style>
