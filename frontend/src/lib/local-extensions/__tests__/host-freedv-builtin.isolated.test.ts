import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import LocalExtensionsHost from '../LocalExtensionsHost.svelte';
import { LOCAL_SUPERVISOR_META_NAME } from '../manifest';
import { resetRadioState, radio } from '$lib/stores/radio.svelte';
import type { ServerState } from '$lib/types/state';

let app: ReturnType<typeof mount> | undefined;

function dvState(): ServerState {
  return {
    active: 'MAIN',
    main: { freqHz: 14_074_000, mode: 'USB' },
    sub: { freqHz: 7_100_000, mode: 'USB' },
    digitalVoice: {
      enabled: true, receiver: 0, sync: false, snr_db: null, tune_hint: 0, overloaded: false,
    },
  } as unknown as ServerState;
}

function container(): HTMLElement | null {
  return document.querySelector<HTMLElement>('[data-local-extension-container="freedv"]');
}

async function frames() {
  for (let frame = 0; frame < 3; frame += 1) await new Promise(requestAnimationFrame);
  flushSync();
}

beforeEach(() => {
  localStorage.clear();
  const meta = document.createElement('meta');
  meta.name = LOCAL_SUPERVISOR_META_NAME;
  document.head.append(meta);
  // A manifest with no FreeDV entry: the built-in panel must appear anyway.
  vi.stubGlobal('fetch', vi.fn(async () =>
    new Response(JSON.stringify({
      version: 1, host_api: '3.0', extensions: [],
    }), { status: 200, headers: { 'Content-Type': 'application/json' } })));
  resetRadioState();
});

afterEach(async () => {
  if (app) {
    await unmount(app);
    app = undefined;
  }
  document.body.replaceChildren();
  document.querySelector(`meta[name="${LOCAL_SUPERVISOR_META_NAME}"]`)?.remove();
  resetRadioState();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('LocalExtensionsHost built-in FreeDV panel (MOR-3139)', () => {
  it('opens the FREEDV panel while FreeDV is on with no manifest entry', async () => {
    radio.current = dvState();
    app = mount(LocalExtensionsHost, { target: document.body });
    await frames();
    expect(container()).not.toBeNull();
    const section = container()?.closest('section');
    expect(section?.querySelector('.local-extension-title')?.textContent).toBe('FreeDV');
    expect(section?.classList.contains('local-extension-panel--collapsed')).toBe(false);
    // The panel renders the FreeDV state, not an empty extension frame.
    expect(container()?.querySelector('[data-testid="freedv-panel"]')).not.toBeNull();
    // And it never fetched a script for the built-in entry.
    expect(document.querySelector('script[data-local-extension-id="freedv"]')).toBeNull();
  });

  it('is gone when FreeDV is off', async () => {
    radio.current = dvState();
    app = mount(LocalExtensionsHost, { target: document.body });
    await frames();
    expect(container()).not.toBeNull();
    radio.current = {
      ...dvState(),
      digitalVoice: { enabled: false, receiver: 0, sync: false, snr_db: null, tune_hint: 0, overloaded: false },
    } as unknown as ServerState;
    await frames();
    expect(container()).toBeNull();
    expect(document.querySelectorAll('.local-extension-panel')).toHaveLength(0);
  });

  it('renders no FreeDV frame when the decoder was never on', async () => {
    app = mount(LocalExtensionsHost, { target: document.body });
    await frames();
    expect(container()).toBeNull();
  });
});
