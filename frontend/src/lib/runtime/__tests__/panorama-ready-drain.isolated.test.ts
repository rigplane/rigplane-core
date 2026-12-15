import { describe, expect, it, vi } from 'vitest';
import { drainAfterFirstDraw, type GlDrainWindow } from '../../../../tests/e2e/journey/panorama-ready';

// Isolated pool only (MOR-4946): this file mocks '@playwright/test' and
// dynamically re-imports panorama-ready, so it must not share the fast
// pool's module cache (isolate: false) — a sibling file pinning the real
// '@playwright/test' in that cache made the real expect run here and
// 2 of 13 cases failed with "toBeVisible can be only used with Locator".
vi.mock('@playwright/test', () => ({
  expect: (control: { ready: (state: string, options: unknown) => Promise<void> }) => ({
    toBeVisible: (options: unknown) => control.ready('visible', options),
    toBeEnabled: (options: unknown) => control.ready('enabled', options),
  }),
}));

function drawnPage(events: string[], draws = 1) {
  const canvas = document.createElement('canvas');
  let bounds = { x: 10, y: 20, width: 100, height: 50 };
  canvas.getBoundingClientRect = () => bounds as DOMRect;
  const context = { canvas, finish: () => events.push('finish') };
  const win = {
    document: { querySelectorAll: () => [canvas] } as unknown as Document,
    __journeyGlContexts: [context],
    __journeyGlDraws: draws,
    __journeyGlDrawnContexts: new WeakSet(draws ? [context] : []),
  };
  return { win, canvas, context, resize: () => { bounds = { ...bounds, width: 200 }; } };
}

describe('panorama pipeline drain', () => {
  it.each([
    {},
    { __journeyGlContexts: [] },
    { __journeyGlDraws: 1 },
  ])('rejects a missing WebGL probe before waiting for an unobservable draw: %j', async (win) => {
    let frames = 0;
    await expect(drainAfterFirstDraw(win as GlDrainWindow, async () => {
      frames += 1;
      throw new Error('waited for an unobservable draw');
    })).rejects.toThrow('Panorama WebGL probe is not installed; navigate with openPanorama(page, url)');
    expect(frames).toBe(0);
  });

  it('drains an already-drawn idle page without requiring another draw', async () => {
    const events: string[] = [];
    const { win } = drawnPage(events);
    await drainAfterFirstDraw(win, async () => { events.push('frame'); });
    expect(events).toEqual(['frame', 'finish']);
    expect(win.__journeyGlDraws).toBe(1);
  });

  it('flushes the GPU once per drain, however many frames stability takes (MOR-5212)', async () => {
    // Under software WebGL on a loaded runner every `finish()` is a full
    // rasterizer stall, and the next frame's paint invalidates it anyway:
    // the drain must wait out slow layout on rAF alone and flush once.
    const events: string[] = [];
    const { win, resize } = drawnPage(events);
    let frames = 0;
    const bounds = await drainAfterFirstDraw(win, async () => {
      frames++;
      events.push(`frame${frames}`);
      if (frames === 1) resize();
      if (frames > 4) throw new Error('geometry never settled');
    });
    expect(frames).toBe(2);
    expect(bounds).toEqual({ x: 10, y: 20, width: 200, height: 50 });
    expect(events.filter((event) => event === 'finish')).toHaveLength(1);
    expect(events.indexOf('finish')).toBe(events.length - 1);
  });

  it('drains only after a draw was submitted, even when the first draw lands after several frames', async () => {
    const events: string[] = [];
    const { win, context } = drawnPage(events, 0);
    let frames = 0;
    // Visibility arrives late: the renderer's first draw is submitted only
    // after the helper's second callback.
    const nextFrame = async () => {
      frames += 1;
      events.push(`frame${frames}`);
      if (frames === 3) {
        win.__journeyGlDraws = 1;
        win.__journeyGlDrawnContexts.add(context);
        events.push('draw');
      }
    };
    await drainAfterFirstDraw(win, nextFrame);
    expect(events.indexOf('finish')).toBeGreaterThan(events.indexOf('draw'));
    expect(events.filter((event) => event === 'finish')).toHaveLength(1);
  });
  it('does not drain a page that never drew', async () => {
    const { win, context } = drawnPage([], 0);
    context.finish = () => { throw new Error('drained too early'); };
    let frames = 0;
    await expect(drainAfterFirstDraw(win, async () => { if (++frames > 50) throw new Error('gave up'); })).rejects.toThrow('gave up');
  });

  it('does not treat a spectrum or retired canvas draw as waterfall readiness', async () => {
    const events: string[] = [];
    const { win, context } = drawnPage(events, 0);
    const other = { canvas: document.createElement('canvas'), finish: () => events.push('other') };
    win.__journeyGlContexts.push(other);
    win.__journeyGlDrawnContexts.add(other);
    win.__journeyGlDraws = 1;
    let frames = 0;
    await drainAfterFirstDraw(win, async () => {
      if (++frames === 2) { events.push('waterfall draw'); win.__journeyGlDrawnContexts.add(context); }
      if (frames > 4) throw new Error('waterfall readiness never resolved');
    });
    expect(events.indexOf('finish')).toBeGreaterThan(events.indexOf('waterfall draw'));
    expect(events).not.toContain('other');
  });

  it('waits for a mounted, sized waterfall and returns its settled bounds after a resize', async () => {
    const events: string[] = [];
    const { win, canvas, resize } = drawnPage(events);
    const query = vi.spyOn(win.document, 'querySelectorAll');
    query.mockReturnValueOnce([] as unknown as NodeListOf<Element>);
    canvas.width = 0;
    let frames = 0;
    const bounds = await drainAfterFirstDraw(win, async () => {
      frames++;
      if (frames === 1) canvas.width = 100;
      if (frames === 2) resize();
      if (frames > 4) throw new Error('geometry never settled');
    });
    expect(frames).toBe(3);
    expect(bounds).toEqual({ x: 10, y: 20, width: 200, height: 50 });
  });
});

// These entry points must drain before actionability and after the UI changes.
describe('panorama action entry points', () => {
  it('drains around a click without increasing the existing action timeout', async () => {
    const events: string[] = [];
    const page = { evaluate: async () => { events.push('drain'); } };
    const control = {
      ready: async (state: string, options: unknown) => { events.push(`${state}:${JSON.stringify(options)}`); },
      click: async (options: unknown) => { events.push(`click:${JSON.stringify(options)}`); },
    };
    const { clickPanorama } = await import('../../../../tests/e2e/journey/panorama-ready');
    await clickPanorama(page as never, control as never);
    expect(events).toEqual(['drain', 'visible:{"timeout":10000}', 'enabled:{"timeout":10000}', 'click:{"timeout":10000}', 'drain']);
  });

  it('reloads to commit before draining the new document instead of waiting for load', async () => {
    const events: string[] = [];
    const page = {
      evaluate: async () => { events.push('drain'); },
      waitForLoadState: async (state: string) => { events.push(`document:${state}`); },
      reload: async (options: unknown) => { events.push(`reload:${JSON.stringify(options)}`); },
    };
    const { reloadPanorama } = await import('../../../../tests/e2e/journey/panorama-ready');
    await reloadPanorama(page as never);
    expect(events).toEqual(['drain', 'reload:{"waitUntil":"commit","timeout":10000}', 'document:domcontentloaded', 'drain']);
  });

  it('does not dispatch a click when the pre-action pipeline drain fails', async () => {
    const page = { evaluate: async () => { throw new Error('renderer failed'); } };
    let clicked = false;
    const control = { click: async () => { clicked = true; } };
    const { clickPanorama } = await import('../../../../tests/e2e/journey/panorama-ready');
    await expect(clickPanorama(page as never, control as never)).rejects.toThrow('renderer failed');
    expect(clicked).toBe(false);
  });

  it('does not click a zoom control whose enabled readiness fails', async () => {
    const events: string[] = [];
    const page = { evaluate: async () => { events.push('drain'); } };
    const control = {
      ready: async (state: string) => { if (state === 'enabled') throw new Error('zoom is disabled'); },
      click: async () => { events.push('click'); },
    };
    const { clickPanorama } = await import('../../../../tests/e2e/journey/panorama-ready');
    await expect(clickPanorama(page as never, control as never)).rejects.toThrow('zoom is disabled');
    expect(events).toEqual(['drain']);
  });
});

describe('panorama frequency readiness', () => {
  it('drains before waiting for the rendered VFO and retains the original 10 s condition budget', async () => {
    const events: string[] = [];
    const page = {
      evaluate: async () => { events.push('drain'); },
      waitForFunction: async (_predicate: unknown, hz: number, options: unknown) => {
        events.push(`frequency:${hz}:${JSON.stringify(options)}`);
      },
    };
    const { expectPanoramaFrequency } = await import('../../../../tests/e2e/journey/panorama-ready');
    await expectPanoramaFrequency(page as never, 14_290_000);
    expect(events).toEqual(['drain', 'frequency:14290000:{"timeout":10000}', 'drain']);
  });
});
