import type { Page } from '@playwright/test';
import { fulfillControllerRoute, mockCapabilities, mockControllerHeartbeatAck, mockInfo, mockLocalControllerStatus, mockState } from './fixtures';
import type { Capabilities } from '../../../src/lib/types/capabilities';
import type { ServerState } from '../../../src/lib/types/state';
import type {
  LocalExtensionDescriptor,
  LocalExtensionManifest,
} from '../../../src/lib/local-extensions/manifest';
import type {
  LocalExtensionDockLayoutState,
  LocalExtensionDockMode,
} from '../../../src/lib/local-extensions/dock-layout';

const state = mockState satisfies ServerState;
const capabilities = mockCapabilities satisfies Capabilities;

const managedTransmit = {
  schemaVersion: 1, sampledAt: '2026-09-28T12:00:00.000Z',
  managedTransmit: { status: 'available', intent: { kind: 'rx' }, releaseRequired: false,
    lastError: null, lastActuation: null, abortErrors: [],
    tot: { configuredSeconds: 180, active: false, remainingMs: null, expiresAt: null } },
  txObservation: { observedPtt: 'off' },
};

export interface ExtensionPageOptions {
  extensions: LocalExtensionDescriptor[];
  /** Give each expanded fixture panel tall content for scroll and placement checks. */
  contentHeight?: number;
  onControl?: (send: (frame: unknown) => void) => void;
  /** A stored dock layout (v1 or v2); omitted means a fresh profile. */
  layout?: { version: 1; extensions: Record<string, { mode: LocalExtensionDockMode }> }
    | LocalExtensionDockLayoutState;
}

/** Serve the built app with stubbed Core routes and the given local extensions; returns radio writes. */
export async function prepareExtensionPage(page: Page, options: ExtensionPageOptions): Promise<string[]> {
  const { extensions, contentHeight, layout: storedLayout } = options;
  const manifest: LocalExtensionManifest = { version: 1, host_api: '3.0', extensions };
  const writes: string[] = [];
  if (storedLayout) {
    await page.addInitScript((layout) => {
      localStorage.setItem(`rigplane:local-extension-dock-layout:v${layout.version}`, JSON.stringify(layout));
    }, storedLayout);
  }
  // MOR-2242: without the supervisor advertisement the host never fetches the
  // manifest. The real supervisor injects the tag into the served page.
  await page.route((url) => url.pathname === '/', async (route) => {
    const response = await route.fetch();
    const html = await response.text();
    if (!html.includes('<head>')) throw new Error('served page has no <head> to inject into');
    await route.fulfill({
      response,
      body: html.replace('<head>', '<head><meta name="rigplane-local-supervisor">'),
    });
  });
  await page.route('**/api/**', async (route) => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    if (request.method() !== 'GET') {
      // Controller session admission (MOR-3534: one local session per
      // browser, docs/api/web.md) is transport, not a radio write.
      if (pathname === '/api/v1/controller') return fulfillControllerRoute(route);
      // The local tuning-step preference is not a radio command (as in mobile-ptt-clearance).
      if (pathname !== '/api/local/v1/rc28/tuning-step') writes.push(`${request.method()} ${pathname}`);
      await route.fulfill({ status: 404, body: '{}' });
      return;
    }
    if (pathname === '/api/local/v1/ui/manifest') {
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(manifest) });
      return;
    }
    const responses: Record<string, unknown> = {
      '/api/v1/state': state,
      '/api/v1/capabilities': capabilities,
      '/api/v1/managed-transmit': managedTransmit,
      '/api/v1/info': mockInfo,
      '/api/v1/controller': mockLocalControllerStatus,
    };
    await route.fulfill({ status: pathname.startsWith('/api/local/') ? 404 : 200,
      contentType: 'application/json', body: JSON.stringify(responses[pathname] ?? {}) });
  });
  await page.route('**/ext/*.js', async (route) => {
    const id = new URL(route.request().url()).pathname.split('/').pop()?.replace(/\.js$/, '') ?? 'unknown';
    const title = extensions.find((extension) => extension.id === id)?.title ?? id;
    await route.fulfill({ status: 200, contentType: 'text/javascript',
      body: `window.rigplaneExtensionHost.register({
        id: ${JSON.stringify(id)},
        title: ${JSON.stringify(title)},
        render: function (container) {
          const height = ${JSON.stringify(contentHeight ?? 0)};
          if (!height) return;
          const filler = document.createElement('div');
          filler.style.height = height + 'px';
          container.appendChild(filler);
        },
      });` });
  });
  await page.routeWebSocket(/.*/, (socket) => {
    socket.onMessage((message) => {
      const frame = JSON.parse(String(message));
      // Real Core acks session heartbeats (`controller_authority.py:
      // heartbeat`); they are keepalive, not a radio command.
      if (frame.type === 'controller_heartbeat') {
        socket.send(JSON.stringify(mockControllerHeartbeatAck));
        return;
      }
      if (frame.type !== 'subscribe') writes.push(String(message));
      else if (new URL(socket.url()).pathname === '/api/v1/ws') {
        options.onControl?.((event) => socket.send(JSON.stringify(event)));
      }
    });
    if (new URL(socket.url()).pathname === '/api/v1/ws') {
      socket.send(JSON.stringify({ type: 'state_update', data: {
        ...state, type: 'full', data: state,
      } }));
    }
  });
  return writes;
}
