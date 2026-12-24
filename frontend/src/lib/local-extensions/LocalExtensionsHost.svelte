<script lang="ts">
  import { TRANSMIT_CAPABILITIES, type TransmitCapability } from '$lib/transmit-capabilities';
  import { onMount, tick } from 'svelte';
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
  function requestPower(on: boolean, origin?: 'powered-off-overlay'): boolean {
    if (confirmOpen || !powerRequestAllowed(on, origin)) return false;
    requestConfirm({ capability: on ? TRANSMIT_CAPABILITIES.powerOn.id : undefined,
      message: t(on ? 'core.statusbar.power.confirmTurnOn' : 'core.statusbar.power.confirmTurnOff'),
      action: () => !powerRequestAllowed(on, origin) ? undefined : on ? runtime.system.powerOn() : runtime.system.powerOff(),
      formatError: err => t(on ? 'core.statusbar.power.failedTurnOn' : 'core.statusbar.power.failedTurnOff', { detail: String(err) }) });
    return true;
  }
  onMount(() => bindHostUi({ connect: () => requestConnection(true), disconnect: () => requestConnection(false),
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
    clampLocalExtensionPosition,
    clampLocalExtensionSize,
    defaultLocalExtensionSize,
    dockedPanelFreeRange,
    getLocalExtensionDockGeometry,
    getLocalExtensionDockMode,
    getLocalExtensionPosition,
    getLocalExtensionRestoreMode,
    getLocalExtensionSize,
    isLocalExtensionDockSide,
    layoutLocalExtensionPanels,
    loadLocalExtensionDockLayout,
    LOCAL_EXTENSION_LAYOUT_MARGIN,
    resizeDockedGeometry,
    resizeLocalExtensionRect,
    saveLocalExtensionDockLayout,
    setLocalExtensionDockGeometry,
    setLocalExtensionDockMode,
    setLocalExtensionPosition,
    setLocalExtensionSize,
    type LocalExtensionDockGeometry,
    type LocalExtensionDockSide,
    type LocalExtensionFloatingPosition,
    type LocalExtensionFloatingSize,
    type LocalExtensionDockMode,
    type LocalExtensionDockLayoutState,
    type LocalExtensionPanelRect,
    type LocalExtensionResizeEdge,
  } from './dock-layout';

  let extensions = $state<LocalExtensionDescriptor[]>([]);
  let renderedExtensions = $state<LocalExtensionDescriptor[]>([]);
  let dockLayout = $state<LocalExtensionDockLayoutState>(loadLocalExtensionDockLayout(null));
  let hostElement = $state<HTMLElement | undefined>();
  let viewport = $state({ width: 0, height: 0 });
  let dragPosition = $state<(LocalExtensionFloatingPosition & { id: string }) | null>(null);
  let dragRect = $state<(LocalExtensionPanelRect & { id: string }) | null>(null);
  let dragDockGeometry = $state<{
    id: string;
    mode: LocalExtensionDockSide;
    geometry: LocalExtensionDockGeometry;
  } | null>(null);
  let frontOrder = $state<string[]>([]);
  let dragSession: {
    id: string;
    pointerId: number;
    startX: number;
    startY: number;
    origin: LocalExtensionFloatingPosition;
  } | null = null;
  let dockDragSession: {
    id: string;
    pointerId: number;
    startX: number;
    startY: number;
    mode: LocalExtensionDockSide;
    origin: LocalExtensionDockGeometry;
    range: { start: number; end: number };
  } | null = null;
  let resizeSession: {
    id: string;
    pointerId: number;
    startX: number;
    startY: number;
    origin: LocalExtensionPanelRect;
    edge: LocalExtensionResizeEdge;
  } | null = null;
  let dockResizeSession: {
    id: string;
    pointerId: number;
    startX: number;
    startY: number;
    mode: LocalExtensionDockSide;
    origin: LocalExtensionDockGeometry;
    edge: LocalExtensionResizeEdge;
    range: { start: number; end: number };
  } | null = null;
  /** Below this width the host lays panels out as a full-width sheet; free placement is off. */
  const FREE_PLACEMENT_MIN_WIDTH = 761;
  const FLOATING_RESIZE_EDGES: readonly LocalExtensionResizeEdge[] =
    ['n', 's', 'e', 'w', 'ne', 'nw', 'se', 'sw'];
  /** A docked panel resizes by the free side's edge and both corners of that side. */
  const DOCK_RESIZE_EDGES: Record<LocalExtensionDockSide, readonly LocalExtensionResizeEdge[]> = {
    'dock-left': ['e', 'ne', 'se'],
    'dock-right': ['w', 'nw', 'sw'],
    'dock-bottom': ['n', 'nw', 'ne'],
  };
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
    const dispose = extension.render(container, keyboardGatedApi(() => modeFor(extension.id) !== 'collapsed'));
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

  function modeFor(id: string): LocalExtensionDockMode {
    return getLocalExtensionDockMode(dockLayout, id);
  }

  function layoutPanels() {
    return renderedExtensions.map((extension) => {
      const mode = modeFor(extension.id);
      const collapsed = mode === 'collapsed';
      const openMode = collapsed ? getLocalExtensionRestoreMode(dockLayout, extension.id) : mode;
      const rect = dragRect?.id === extension.id ? dragRect : null;
      return {
        id: extension.id,
        mode: openMode,
        collapsed,
        position: rect
          ? { x: rect.x, y: rect.y }
          : dragPosition?.id === extension.id ? dragPosition : getLocalExtensionPosition(dockLayout, extension.id),
        size: rect
          ? { width: rect.width, height: rect.height }
          : getLocalExtensionSize(dockLayout, extension.id),
        dockGeometry: dragDockGeometry?.id === extension.id
          ? dragDockGeometry.geometry
          : isLocalExtensionDockSide(openMode)
            ? getLocalExtensionDockGeometry(dockLayout, extension.id, openMode)
            : undefined,
        preferredSize: registrations.get(extension.id)?.preferredSize,
      };
    });
  }

  const panelRects = $derived(layoutLocalExtensionPanels(layoutPanels(), viewport));

  function measureViewport(): void {
    viewport = {
      width: window.innerWidth,
      height: hostElement?.clientHeight || window.innerHeight,
    };
  }

  // The host element appears only once a panel is registered, so the first
  // measurement in onMount sees the whole window. Measure again when the host
  // binds and whenever its bounds change (app chrome, window, zoom).
  $effect(() => {
    if (!hostElement) {
      return;
    }
    measureViewport();
    if (typeof ResizeObserver === 'undefined') {
      return;
    }
    const observer = new ResizeObserver(measureViewport);
    observer.observe(hostElement);
    return () => observer.disconnect();
  });

  /** Current floating size: stored size, else the window-based default. */
  function sizeFor(id: string): LocalExtensionFloatingSize | undefined {
    if (modeFor(id) !== 'floating' || viewport.width < FREE_PLACEMENT_MIN_WIDTH) {
      return undefined;
    }
    const stored = getLocalExtensionSize(dockLayout, id);
    if (stored) {
      return clampLocalExtensionSize(stored, viewport);
    }
    return defaultLocalExtensionSize(viewport, registrations.get(id)?.preferredSize);
  }

  /** Where a floating panel sits when the user has moved it; undefined = default stack. */
  function freePositionFor(id: string): LocalExtensionFloatingPosition | undefined {
    if (modeFor(id) !== 'floating' || viewport.width < FREE_PLACEMENT_MIN_WIDTH) {
      return undefined;
    }
    const panelWidth = sizeFor(id)?.width;
    if (dragPosition?.id === id) {
      return clampLocalExtensionPosition(dragPosition, viewport, panelWidth);
    }
    const stored = getLocalExtensionPosition(dockLayout, id);
    return stored ? clampLocalExtensionPosition(stored, viewport, panelWidth) : undefined;
  }

  /** Geometry of a docked panel as laid out right now, in stored-geometry terms. */
  function dockGeometryFromRect(
    mode: LocalExtensionDockSide,
    rect: LocalExtensionPanelRect,
  ): LocalExtensionDockGeometry {
    return mode === 'dock-bottom'
      ? { cross: rect.height, main: rect.width, offset: rect.x - LOCAL_EXTENSION_LAYOUT_MARGIN }
      : { cross: rect.width, main: rect.height, offset: rect.y - LOCAL_EXTENSION_LAYOUT_MARGIN };
  }

  /** The stored dock geometry, or the panel's current rect when nothing is stored. */
  function dockGeometryFor(id: string, mode: LocalExtensionDockSide): LocalExtensionDockGeometry {
    return getLocalExtensionDockGeometry(dockLayout, id, mode)
      ?? dockGeometryFromRect(mode, panelRects[id]);
  }

  /** A docked panel moves along its side only while neighbours leave it room. */
  function dockedMoveRange(id: string): { start: number; end: number } | null {
    const mode = modeFor(id);
    if (!isLocalExtensionDockSide(mode) || viewport.width < FREE_PLACEMENT_MIN_WIDTH) {
      return null;
    }
    const range = dockedPanelFreeRange(layoutPanels(), viewport, id);
    const rect = panelRects[id];
    if (!range || !rect) {
      return null;
    }
    const span = mode === 'dock-bottom' ? rect.width : rect.height;
    return range.end - range.start > span ? range : null;
  }

  /** Store a dock gesture's geometry and freeze the neighbours where they are. */
  function commitDockGeometry(
    id: string,
    mode: LocalExtensionDockSide,
    geometry: LocalExtensionDockGeometry,
  ): void {
    let next = setLocalExtensionDockGeometry(dockLayout, id, mode, geometry);
    for (const extension of renderedExtensions) {
      if (extension.id === id || modeFor(extension.id) !== mode) continue;
      next = setLocalExtensionDockGeometry(
        next, extension.id, mode, dockGeometryFromRect(mode, panelRects[extension.id]));
    }
    dockLayout = next;
    saveLocalExtensionDockLayout(dockLayout);
  }

  function resizeEdgesFor(mode: LocalExtensionDockMode): readonly LocalExtensionResizeEdge[] {
    if (mode === 'floating') {
      return FLOATING_RESIZE_EDGES;
    }
    return isLocalExtensionDockSide(mode) ? DOCK_RESIZE_EDGES[mode] : [];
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
    if (frontOrder[frontOrder.length - 1] !== id) {
      frontOrder = [...frontOrder.filter((candidate) => candidate !== id), id];
    }
  }

  function onHeaderPointerDown(event: PointerEvent, id: string): void {
    // One pointer owns a drag; a second pointer cannot take it over.
    if (dragSession || dockDragSession || event.button !== 0) {
      return;
    }
    if ((event.target as Element | null)?.closest('button')) {
      return;
    }
    const mode = modeFor(id);
    measureViewport();
    if (viewport.width < FREE_PLACEMENT_MIN_WIDTH) {
      return;
    }
    const header = event.currentTarget as HTMLElement;
    if (mode === 'floating') {
      let origin = freePositionFor(id);
      if (!origin) {
        const rect = header.closest('section')?.getBoundingClientRect();
        const hostTop = hostElement?.getBoundingClientRect().top ?? 0;
        origin = { x: rect?.left ?? 0, y: (rect?.top ?? 0) - hostTop };
      }
      dragSession = { id, pointerId: event.pointerId, startX: event.clientX, startY: event.clientY, origin };
    } else if (isLocalExtensionDockSide(mode)) {
      const range = dockedMoveRange(id);
      if (!range) {
        // The panel fills the room its neighbours leave: nothing to move along.
        return;
      }
      dockDragSession = {
        id, pointerId: event.pointerId, startX: event.clientX, startY: event.clientY,
        mode, origin: dockGeometryFor(id, mode), range,
      };
    } else {
      return;
    }
    header.setPointerCapture?.(event.pointerId);
    event.preventDefault();
  }

  function onHeaderPointerMove(event: PointerEvent): void {
    if (dragSession && event.pointerId === dragSession.pointerId) {
      const next = clampLocalExtensionPosition(
        {
          x: dragSession.origin.x + event.clientX - dragSession.startX,
          y: dragSession.origin.y + event.clientY - dragSession.startY,
        },
        viewport,
        sizeFor(dragSession.id)?.width,
      );
      dragPosition = { id: dragSession.id, ...next };
      return;
    }
    if (!dockDragSession || event.pointerId !== dockDragSession.pointerId) {
      return;
    }
    const session = dockDragSession;
    const delta = session.mode === 'dock-bottom'
      ? event.clientX - session.startX
      : event.clientY - session.startY;
    const offset = Math.round(Math.min(
      Math.max(session.origin.offset + delta, session.range.start),
      Math.max(session.range.start, session.range.end - session.origin.main),
    ));
    dragDockGeometry = {
      id: session.id,
      mode: session.mode,
      geometry: { ...session.origin, offset },
    };
  }

  /** Drop an unfinished drag without saving (lost capture, cancel, header removed). */
  function cancelHeaderDrag(event?: PointerEvent): void {
    if (dragSession && (!event || event.pointerId === dragSession.pointerId)) {
      dragSession = null;
      dragPosition = null;
    }
    if (dockDragSession && (!event || event.pointerId === dockDragSession.pointerId)) {
      dockDragSession = null;
      dragDockGeometry = null;
    }
  }

  /** Save only on the owning pointer's own release. */
  function endHeaderDrag(event: PointerEvent): void {
    if (dragSession && event.pointerId === dragSession.pointerId) {
      const id = dragSession.id;
      const position = dragPosition && clampLocalExtensionPosition(dragPosition, viewport, sizeFor(id)?.width);
      dragSession = null;
      dragPosition = null;
      (event.currentTarget as HTMLElement).releasePointerCapture?.(event.pointerId);
      if (position) {
        dockLayout = setLocalExtensionPosition(dockLayout, id, position);
        saveLocalExtensionDockLayout(dockLayout);
      }
      return;
    }
    if (!dockDragSession || event.pointerId !== dockDragSession.pointerId) {
      return;
    }
    const { id, mode } = dockDragSession;
    const geometry = dragDockGeometry?.id === id ? dragDockGeometry.geometry : null;
    dockDragSession = null;
    dragDockGeometry = null;
    (event.currentTarget as HTMLElement).releasePointerCapture?.(event.pointerId);
    if (geometry) {
      commitDockGeometry(id, mode, geometry);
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
        if (dockDragSession?.id === id) {
          dockDragSession = null;
          dragDockGeometry = null;
        }
      },
    };
  }

  function onResizePointerDown(event: PointerEvent, id: string, edge: LocalExtensionResizeEdge): void {
    // One pointer owns a resize; a second pointer cannot take it over.
    if (resizeSession || dockResizeSession || dragSession || dockDragSession || event.button !== 0) {
      return;
    }
    measureViewport();
    if (viewport.width < FREE_PLACEMENT_MIN_WIDTH) {
      return;
    }
    event.stopPropagation();
    const mode = modeFor(id);
    if (mode === 'floating') {
      // The current rect pins the panel, so the dragged edge follows the mouse
      // even from the default stack place.
      resizeSession = {
        id, pointerId: event.pointerId, startX: event.clientX, startY: event.clientY,
        origin: { ...panelRects[id] }, edge,
      };
    } else if (isLocalExtensionDockSide(mode)) {
      const range = dockedPanelFreeRange(layoutPanels(), viewport, id);
      if (!range) {
        return;
      }
      dockResizeSession = {
        id, pointerId: event.pointerId, startX: event.clientX, startY: event.clientY,
        mode, origin: dockGeometryFor(id, mode), edge, range,
      };
    } else {
      return;
    }
    (event.currentTarget as HTMLElement).setPointerCapture?.(event.pointerId);
    event.preventDefault();
  }

  function onResizePointerMove(event: PointerEvent): void {
    if (resizeSession && event.pointerId === resizeSession.pointerId) {
      dragRect = {
        id: resizeSession.id,
        ...resizeLocalExtensionRect(
          resizeSession.origin,
          resizeSession.edge,
          event.clientX - resizeSession.startX,
          event.clientY - resizeSession.startY,
          viewport,
        ),
      };
      return;
    }
    if (!dockResizeSession || event.pointerId !== dockResizeSession.pointerId) {
      return;
    }
    const session = dockResizeSession;
    dragDockGeometry = {
      id: session.id,
      mode: session.mode,
      geometry: resizeDockedGeometry(
        session.mode,
        session.origin,
        session.edge,
        event.clientX - session.startX,
        event.clientY - session.startY,
        session.range,
        viewport,
      ),
    };
  }

  /** Drop an unfinished resize without saving (lost capture, cancel, handle removed). */
  function cancelResizeDrag(event?: PointerEvent): void {
    if (resizeSession && (!event || event.pointerId === resizeSession.pointerId)) {
      resizeSession = null;
      dragRect = null;
    }
    if (dockResizeSession && (!event || event.pointerId === dockResizeSession.pointerId)) {
      dockResizeSession = null;
      dragDockGeometry = null;
    }
  }

  /** Save only on the owning pointer's own release. */
  function endResizeDrag(event: PointerEvent): void {
    if (resizeSession && event.pointerId === resizeSession.pointerId) {
      const id = resizeSession.id;
      const rect = dragRect?.id === id ? dragRect : null;
      resizeSession = null;
      dragRect = null;
      (event.currentTarget as HTMLElement).releasePointerCapture?.(event.pointerId);
      if (rect) {
        dockLayout = setLocalExtensionSize(dockLayout, id, { width: rect.width, height: rect.height });
        dockLayout = setLocalExtensionPosition(dockLayout, id, { x: rect.x, y: rect.y });
        saveLocalExtensionDockLayout(dockLayout);
      }
      return;
    }
    if (!dockResizeSession || event.pointerId !== dockResizeSession.pointerId) {
      return;
    }
    const { id, mode } = dockResizeSession;
    const geometry = dragDockGeometry?.id === id ? dragDockGeometry.geometry : null;
    dockResizeSession = null;
    dragDockGeometry = null;
    (event.currentTarget as HTMLElement).releasePointerCapture?.(event.pointerId);
    if (geometry) {
      commitDockGeometry(id, mode, geometry);
    }
  }

  /** Svelte action: a handle removed mid-resize (dock, collapse, unmount) ends it. */
  function trackResizeHandle(_node: HTMLElement, id: string) {
    return {
      destroy() {
        if (resizeSession?.id === id) {
          resizeSession = null;
          dragRect = null;
        }
        if (dockResizeSession?.id === id) {
          dockResizeSession = null;
          dragDockGeometry = null;
        }
      },
    };
  }

  /** Float brings a docked panel back to its stored floating place; pressed on
      a floating panel it returns it to the default place in the stack. */
  function floatPanel(id: string): void {
    if (modeFor(id) === 'floating') {
      dockLayout = setLocalExtensionPosition(dockLayout, id, null);
    }
    setDockMode(id, 'floating');
  }

  /** Focus left in a hidden field would swallow the radio's hotkeys. */
  function releaseFocus(id: string): void {
    const panel = document.querySelector(`[data-local-extension-container="${escapeCssIdentifier(id)}"]`)
      ?.closest('section');
    const focused = document.activeElement;
    if (focused instanceof HTMLElement && panel?.contains(focused)) {
      focused.blur();
    }
  }

  function setDockMode(id: string, mode: LocalExtensionDockMode): void {
    // Headers persist across mode changes, so end an active gesture here.
    if (dragSession?.id === id) {
      dragSession = null;
      dragPosition = null;
    }
    if (dockDragSession?.id === id) {
      dockDragSession = null;
      dragDockGeometry = null;
    }
    if (resizeSession?.id === id) {
      resizeSession = null;
      dragRect = null;
    }
    if (dockResizeSession?.id === id) {
      dockResizeSession = null;
      dragDockGeometry = null;
    }
    if (mode === 'collapsed') {
      releaseFocus(id);
    }
    dockLayout = setLocalExtensionDockMode(dockLayout, id, mode);
    saveLocalExtensionDockLayout(dockLayout);
    if (mode === 'collapsed') {
      api.setKeyboardScope(null);
      return;
    }
    const registration = registrations.get(id);
    if (registration) {
      void renderExtension(registration);
    }
  }

  const hostApi = createDefaultLocalExtensionHostApi(registerExtension);

  /** A hidden panel never takes the keyboard: the radio's keys must reach Core. */
  function keyboardGatedApi(isOpen: () => boolean): typeof hostApi {
    return {
      ...hostApi,
      setKeyboardScope: (scope) => {
        if (scope === null || isOpen()) hostApi.setKeyboardScope(scope);
      },
    };
  }

  // The window-wide handle cannot name its caller: refuse while nothing is open.
  const api = keyboardGatedApi(() => renderedExtensions.length === 0
    || renderedExtensions.some((extension) => modeFor(extension.id) !== 'collapsed'));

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
        style={panelStyle(extension.id)}
        onpointerdowncapture={() => bringToFront(extension.id)}
        onfocusin={() => bringToFront(extension.id)}
      >
        <!-- Pointer drag is a mouse/touch enhancement; keyboard users move panels with the dock buttons. -->
        <!-- svelte-ignore a11y_no_static_element_interactions -->
        <header
          class="local-extension-header"
          class:local-extension-header--draggable={currentMode === 'floating'
            || dockedMoveRange(extension.id) !== null}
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
        <div
          class="local-extension-content"
          data-local-extension-container={extension.id}
        ></div>
        {#if resizeEdgesFor(currentMode).length > 0}
          <!-- Mouse resize; keyboard and touch users keep the dock buttons, narrow sheets hide these. -->
          {#each resizeEdgesFor(currentMode) as edge (edge)}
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
    border: 1px solid var(--v2-border-panel, var(--panel-border));
    border-radius: 4px;
    background: var(--v2-bg-card, var(--panel));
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

  /* MOR-6379: the collapsed pills sit above the phone bottom bar (PTT)
     instead of over it; without a bar the offset is exactly as before. */
  :global(:root:has(.m-tuning-strip)) .local-extension-pills {
    bottom: calc(var(--rp-bottom-bar-height, 0px) + 12px);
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

  /* Handles sit inside the panel's overflow, so the full width stays grabbable. */
  .local-extension-resize--e,
  .local-extension-resize--w {
    top: 16px;
    width: 10px;
    height: calc(100% - 32px);
    cursor: ew-resize;
  }

  .local-extension-resize--e { right: 0; }
  .local-extension-resize--w { left: 0; }

  .local-extension-resize--s,
  .local-extension-resize--n {
    left: 16px;
    width: calc(100% - 32px);
    height: 10px;
    cursor: ns-resize;
  }

  .local-extension-resize--s { bottom: 0; }
  .local-extension-resize--n { top: 0; }

  .local-extension-resize--se,
  .local-extension-resize--nw,
  .local-extension-resize--ne,
  .local-extension-resize--sw {
    width: 16px;
    height: 16px;
  }

  .local-extension-resize--se,
  .local-extension-resize--nw {
    cursor: nwse-resize;
  }

  .local-extension-resize--ne,
  .local-extension-resize--sw {
    cursor: nesw-resize;
  }

  .local-extension-resize--se { right: 0; bottom: 0; }
  .local-extension-resize--nw { top: 0; left: 0; }
  .local-extension-resize--ne { top: 0; right: 0; }
  .local-extension-resize--sw { bottom: 0; left: 0; }

  /* The grip marks the draggable corner nearest the bottom right of the free side. */
  .local-extension-resize--se,
  .local-extension-panel[data-local-extension-dock-mode='dock-right'] .local-extension-resize--sw,
  .local-extension-panel[data-local-extension-dock-mode='dock-bottom'] .local-extension-resize--ne {
    background: linear-gradient(135deg,
      transparent 0 52%,
      var(--v2-border-control, var(--panel-border)) 52% 62%,
      transparent 62% 72%,
      var(--v2-border-control, var(--panel-border)) 72% 82%,
      transparent 82%);
  }

  .local-extension-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    border-bottom: 1px solid var(--v2-border-panel, var(--panel-border));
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
    color: var(--v2-text-secondary, var(--text-muted));
    font: 600 11px/1.2 var(--v2-font-mono, var(--font-mono));
    text-overflow: ellipsis;
    text-transform: uppercase;
    white-space: nowrap;
  }

  /* Above the resize handles so every button takes its own click; the 8px top
     and right margin stays the handles'. */
  .local-extension-tools {
    position: relative;
    z-index: 4;
    display: flex;
    flex: 0 0 auto;
    align-items: center;
    gap: 2px;
    margin: 8px 8px 4px 4px;
  }

  .local-extension-tools button,
  .local-extension-pill {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    border: 1px solid transparent;
    color: var(--v2-text-secondary, var(--text-muted));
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
    border-color: var(--v2-border-control, var(--panel-border));
    color: var(--v2-text-primary, var(--text));
    background: var(--v2-bg-control, rgba(255, 255, 255, 0.08));
  }

  .local-extension-pill {
    min-height: 32px;
    gap: 6px;
    padding: 0 10px;
    border-radius: 999px;
    border-color: var(--v2-border-panel, var(--panel-border));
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

    /* MOR-6379: same bar clearance as above, with the narrow 8px offset. */
    :global(:root:has(.m-tuning-strip)) .local-extension-pills {
      bottom: calc(var(--rp-bottom-bar-height, 0px) + 8px);
    }

    /* Touch and narrow layouts keep the sheet behavior: no mouse resize. */
    .local-extension-resize {
      display: none;
    }
  }
</style>
