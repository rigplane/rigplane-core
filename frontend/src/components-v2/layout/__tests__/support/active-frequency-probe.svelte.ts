/**
 * Stand-in for `getActiveFrequencyHz()` and `getActiveMode()` in StatusBar
 * tests: reactive reads, like the real ones (they read `runtime.state`), whose
 * `deliver()` simulates a state delivery.
 */
let deliveries = $state(0);

export const activeFrequencyProbe = {
  frequencyHz: 14_074_000 as number | null,
  mode: 'AM' as string | null,
  read(): number | null {
    void deliveries;
    return activeFrequencyProbe.frequencyHz;
  },
  readMode(): string | null {
    void deliveries;
    return activeFrequencyProbe.mode;
  },
  deliver(): void {
    deliveries += 1;
  },
};
