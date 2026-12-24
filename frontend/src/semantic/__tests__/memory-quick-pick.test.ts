import { afterEach, describe, expect, it } from 'vitest';
import {
  forRadio, loadQuickPick, MAX_RECENT, noteRecent, QUICK_PICK_STORAGE_KEY, saveQuickPick, toggleFavourite,
  type QuickPickItem,
} from '../memory-quick-pick';

const item = (channel: number, radio: string | null = 'IC-705'): QuickPickItem =>
  ({ radio, group: 0, channel, name: `CH${channel}`, frequencyHz: 145_000_000, mode: 'FM' });
const EMPTY = { favourites: [], recent: [] };

afterEach(() => localStorage.clear());

describe('the quick pick list', () => {
  it('survives a reload', () => {
    const picks = noteRecent(toggleFavourite(EMPTY, item(1)), item(2));
    expect(saveQuickPick(picks)).toBe(true);
    expect(loadQuickPick()).toEqual(picks);
  });

  it('a second star takes the favourite back', () => {
    expect(toggleFavourite(toggleFavourite(EMPTY, item(1)), item(1)).favourites).toEqual([]);
  });

  it('keeps the newest channels, each once', () => {
    let picks = EMPTY as ReturnType<typeof loadQuickPick>;
    for (let channel = 0; channel < MAX_RECENT + 3; channel += 1) picks = noteRecent(picks, item(channel));
    picks = noteRecent(picks, item(5));
    expect(picks.recent).toHaveLength(MAX_RECENT);
    expect(picks.recent.filter((entry) => entry.channel === 5)).toHaveLength(1);
    expect(picks.recent[0].channel).toBe(5);
  });

  it('never offers another radio its channels', () => {
    expect(forRadio([item(1), item(2, 'IC-9700'), item(3, null)], 'IC-9700').map(({ channel }) => channel))
      .toEqual([2, 3]);
  });

  it.each(['{', '[]', 'null', '{"favourites": 5}'])('starts empty from damaged data %s', (stored) => {
    localStorage.setItem(QUICK_PICK_STORAGE_KEY, stored);
    expect(loadQuickPick()).toEqual(EMPTY);
  });

  it('skips one damaged entry and keeps the rest', () => {
    localStorage.setItem(QUICK_PICK_STORAGE_KEY, JSON.stringify({
      favourites: [null, { ...item(1), frequencyHz: '145' }, item(2)], recent: [],
    }));
    expect(loadQuickPick().favourites).toEqual([item(2)]);
  });
});
