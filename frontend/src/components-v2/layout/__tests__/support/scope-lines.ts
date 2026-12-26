import type { ScopeFrame } from '$lib/runtime/scope-frame';

let sinks: ((frame: ScopeFrame, slotKey: string) => void)[] = [];

/** Stand-in for the shared scope stream: SYNTHETIC flat lines, 100 kHz wide, with or without a carrier. */
export const scopeLines = {
  subscribe(sink: (frame: ScopeFrame, slotKey: string) => void): () => void {
    sinks.push(sink);
    return () => { sinks = sinks.filter((other) => other !== sink); };
  },
  send(centreHz: number, carrierHz: number | null): void {
    const viewStartHz = centreHz - 50_000, viewEndHz = centreHz + 50_000;
    const pixels = new Uint8Array(500).fill(5);
    if (carrierHz !== null) pixels.fill(40, (carrierHz - viewStartHz) / 200 - 1, (carrierHz - viewStartHz) / 200 + 1);
    const frame: ScopeFrame = {
      source: 'radio', sourceId: 'radio', receiver: 0, viewStartHz, viewEndHz,
      coverageStartHz: viewStartHz, coverageEndHz: viewEndHz, width: 500, pixels,
      outOfRange: false, epoch: 1, seq: 0, sentAtMs: null,
    };
    for (const sink of sinks) sink(frame, 'radio:0');
  },
};
