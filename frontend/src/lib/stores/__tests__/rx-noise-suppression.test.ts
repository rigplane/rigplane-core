import { beforeEach, describe, expect, it } from 'vitest';
import {
  RX_NOISE_SUPPRESSION_KEY, getRxNoiseSuppressionRequested, reloadRxNoiseSuppressionForTests,
  setRxNoiseSuppressionRequested,
} from '../rx-noise-suppression.svelte';

describe('rx noise suppression preference (MOR-5469)', () => {
  beforeEach(() => { localStorage.clear(); reloadRxNoiseSuppressionForTests(); });

  it('defaults to off', () => {
    expect(getRxNoiseSuppressionRequested()).toBe(false);
  });

  it('persists per origin and survives a reload', () => {
    setRxNoiseSuppressionRequested(true);
    expect(localStorage.getItem(RX_NOISE_SUPPRESSION_KEY)).toBe('1');
    reloadRxNoiseSuppressionForTests();
    expect(getRxNoiseSuppressionRequested()).toBe(true);
    setRxNoiseSuppressionRequested(false);
    reloadRxNoiseSuppressionForTests();
    expect(getRxNoiseSuppressionRequested()).toBe(false);
  });

  it('reads anything but "1" as off', () => {
    localStorage.setItem(RX_NOISE_SUPPRESSION_KEY, 'true');
    reloadRxNoiseSuppressionForTests();
    expect(getRxNoiseSuppressionRequested()).toBe(false);
  });
});
