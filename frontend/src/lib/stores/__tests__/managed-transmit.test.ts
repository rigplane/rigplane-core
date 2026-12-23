import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ManagedTransmitDocument } from '$lib/types/managed-transmit';

const document = (configuredSeconds: number | null, sampledAt = '2026-09-04T00:00:00Z'): ManagedTransmitDocument => ({
  schemaVersion: 1,
  sampledAt,
  managedTransmit: {
    status: 'available', intent: { kind: 'rx' }, releaseRequired: true,
    lastError: null, txReadback: 'supported', lastActuation: null, abortErrors: [],
    tot: { configuredSeconds, active: true, remainingMs: 100, expiresAt: 'x' },
  },
  txObservation: { observedPtt: 'off' },
});

describe('managed transmit store', () => {
  beforeEach(() => vi.resetModules());

  it('marks cached countdown stale and never changes server debt', async () => {
    const store = await import('../managed-transmit.svelte');
    store.receiveManagedTransmitSnapshot(document(180), 10);
    expect(store.managedTransmitRemainingMs(20)).toBe(90);
    store.receiveManagedTransmitSnapshot({
      schemaVersion: 1, sampledAt: '2026-09-03T00:00:00Z',
      managedTransmit: { status: 'unavailable', reason: 'authority_not_composed', txReadback: 'supported' },
      txObservation: { observedPtt: 'unknown' },
    });
    expect(store.managedTransmitSnapshot()?.managedTransmit.status).toBe('available');
    store.invalidateManagedTransmit();
    expect(store.managedTransmitRemainingMs(20)).toBeNull();
    const snapshot = store.managedTransmitSnapshot();
    expect(snapshot?.managedTransmit.status).toBe('available');
    if (snapshot?.managedTransmit.status === 'available') {
      expect(snapshot.managedTransmit.releaseRequired).toBe(true);
    }
  });

  it('accepts the canonical setTot response through the freshness guard', async () => {
    const store = await import('../managed-transmit.svelte');
    store.receiveManagedTransmitSnapshot(document(180));
    const client = { setTot: vi.fn(async () => document(240)) };

    await store.setManagedTransmitTot(240, client);

    expect(client.setTot).toHaveBeenCalledExactlyOnceWith(240);
    const snapshot = store.managedTransmitSnapshot();
    expect(snapshot?.managedTransmit.status).toBe('available');
    if (snapshot?.managedTransmit.status === 'available') {
      expect(snapshot.managedTransmit.tot.configuredSeconds).toBe(240);
    }
  });

  it('does not let a stale setTot response overwrite a newer received snapshot', async () => {
    const store = await import('../managed-transmit.svelte');
    store.receiveManagedTransmitSnapshot(document(180));
    let resolvePut!: (value: ManagedTransmitDocument) => void;
    const client = { setTot: vi.fn(() => new Promise<ManagedTransmitDocument>((resolve) => { resolvePut = resolve; })) };

    const pending = store.setManagedTransmitTot(240, client);
    store.receiveManagedTransmitSnapshot(document(300, '2026-09-04T00:00:01Z'));
    resolvePut(document(240));
    await pending;

    const snapshot = store.managedTransmitSnapshot();
    expect(snapshot?.managedTransmit.status).toBe('available');
    if (snapshot?.managedTransmit.status === 'available') {
      expect(snapshot.managedTransmit.tot.configuredSeconds).toBe(300);
    }
  });

  it('makes a failed write stale without changing cached server truth', async () => {
    const store = await import('../managed-transmit.svelte');
    store.receiveManagedTransmitSnapshot(document(180));
    const client = { setTot: vi.fn(async () => { throw new Error('write failed'); }) };

    await expect(store.setManagedTransmitTot(null, client)).rejects.toThrow('write failed');

    expect(store.managedTransmitIsStale()).toBe(true);
    const snapshot = store.managedTransmitSnapshot();
    expect(snapshot?.managedTransmit.status).toBe('available');
    if (snapshot?.managedTransmit.status === 'available') {
      expect(snapshot.managedTransmit.tot.configuredSeconds).toBe(180);
    }
  });

  it('ignores a late setTot success after a new context snapshot is accepted', async () => {
    const store = await import('../managed-transmit.svelte');
    store.receiveManagedTransmitSnapshot(document(180));
    let resolvePut!: (value: ManagedTransmitDocument) => void;
    const client = { setTot: vi.fn(() => new Promise<ManagedTransmitDocument>((resolve) => { resolvePut = resolve; })) };

    const pending = store.setManagedTransmitTot(240, client);
    store.invalidateManagedTransmit();
    store.receiveManagedTransmitSnapshot(document(300, '2026-09-04T00:00:01Z'));
    resolvePut(document(240, '2026-09-04T00:00:02Z'));
    await pending;

    expect(store.managedTransmitIsStale()).toBe(false);
    const snapshot = store.managedTransmitSnapshot();
    expect(snapshot?.sampledAt).toBe('2026-09-04T00:00:01Z');
    if (snapshot?.managedTransmit.status === 'available') {
      expect(snapshot.managedTransmit.tot.configuredSeconds).toBe(300);
    }
  });

  it('ignores a late setTot rejection after a new context snapshot is accepted', async () => {
    const store = await import('../managed-transmit.svelte');
    store.receiveManagedTransmitSnapshot(document(180));
    let rejectPut!: (error: Error) => void;
    const client = { setTot: vi.fn(() => new Promise<ManagedTransmitDocument>((_resolve, reject) => { rejectPut = reject; })) };

    const pending = store.setManagedTransmitTot(240, client);
    store.invalidateManagedTransmit();
    store.receiveManagedTransmitSnapshot(document(300, '2026-09-04T00:00:01Z'));
    rejectPut(new Error('old context failed'));
    await expect(pending).resolves.toBeUndefined();

    expect(store.managedTransmitIsStale()).toBe(false);
    expect(store.managedTransmitSnapshot()?.sampledAt).toBe('2026-09-04T00:00:01Z');
  });

  it('keeps an available projection fresh while a background refresh is pending', async () => {
    const store = await import('../managed-transmit.svelte');
    store.receiveManagedTransmitSnapshot(document(180));
    let resolveRead!: (value: ManagedTransmitDocument) => void;
    const client = { snapshot: vi.fn(() => new Promise<ManagedTransmitDocument>((resolve) => { resolveRead = resolve; })) };

    const pending = store.refreshManagedTransmit(client);

    expect(store.managedTransmitIsStale()).toBe(false);
    expect(store.managedTransmitSnapshot()?.txObservation.observedPtt).toBe('off');
    expect(client.snapshot).toHaveBeenCalledTimes(1);
    resolveRead(document(180, '2026-09-04T00:00:01Z'));
    await pending;
    expect(store.managedTransmitIsStale()).toBe(false);
  });

  it('fences a late refresh after hard invalidation', async () => {
    const store = await import('../managed-transmit.svelte');
    store.receiveManagedTransmitSnapshot(document(180));
    let resolveRead!: (value: ManagedTransmitDocument) => void;
    const client = { snapshot: vi.fn(() => new Promise<ManagedTransmitDocument>((resolve) => { resolveRead = resolve; })) };

    const pending = store.refreshManagedTransmit(client);
    store.invalidateManagedTransmit();
    resolveRead(document(240, '2026-09-04T00:00:01Z'));
    await pending;

    expect(store.managedTransmitIsStale()).toBe(true);
    expect(store.managedTransmitSnapshot()?.managedTransmit.status).toBe('available');
    expect(store.managedTransmitSnapshot()?.sampledAt).toBe('2026-09-04T00:00:00Z');
  });

  it.each([
    ['HTTP failure', async () => { throw new Error('read failed'); }],
    ['unavailable document', async (): Promise<ManagedTransmitDocument> => ({
      schemaVersion: 1 as const, sampledAt: '2026-09-04T00:00:01Z',
      managedTransmit: { status: 'unavailable' as const, reason: 'authority_not_composed' },
      txObservation: { observedPtt: 'unknown' as const },
    })],
  ])('%s retires the cached available projection', async (_label, snapshot) => {
    const store = await import('../managed-transmit.svelte');
    store.receiveManagedTransmitSnapshot(document(180));
    const pending = store.refreshManagedTransmit({ snapshot });
    await pending;
    expect(store.managedTransmitIsStale()).toBe(true);
  });

  it('advances the applied revision only when a snapshot is applied', async () => {
    const store = await import('../managed-transmit.svelte');
    expect(store.managedTransmitAppliedRevision()).toBe(0);
    store.receiveManagedTransmitSnapshot(document(180));
    expect(store.managedTransmitAppliedRevision()).toBe(1);
    store.receiveManagedTransmitSnapshot(document(240, '2026-09-03T00:00:00Z'));
    expect(store.managedTransmitAppliedRevision()).toBe(1);
    store.invalidateManagedTransmit();
    expect(store.managedTransmitAppliedRevision()).toBe(1);
  });

  it('does not advance the applied revision for a superseded refresh', async () => {
    const store = await import('../managed-transmit.svelte');
    store.receiveManagedTransmitSnapshot(document(180));
    let resolveFirst!: (value: ManagedTransmitDocument) => void;
    let resolveSecond!: (value: ManagedTransmitDocument) => void;
    const client = {
      snapshot: vi.fn()
        .mockImplementationOnce(() => new Promise<ManagedTransmitDocument>((resolve) => { resolveFirst = resolve; }))
        .mockImplementationOnce(() => new Promise<ManagedTransmitDocument>((resolve) => { resolveSecond = resolve; })),
    };

    const first = store.refreshManagedTransmit(client);
    const second = store.refreshManagedTransmit(client);
    resolveSecond(document(240, '2026-09-04T00:00:02Z'));
    await second;
    const applied = store.managedTransmitAppliedRevision();
    resolveFirst(document(300, '2026-09-04T00:00:03Z'));
    await first;

    expect(store.managedTransmitAppliedRevision()).toBe(applied);
    expect(store.managedTransmitSnapshot()?.sampledAt).toBe('2026-09-04T00:00:02Z');
  });

  it('does not advance the applied revision for an invalidated refresh context', async () => {
    const store = await import('../managed-transmit.svelte');
    store.receiveManagedTransmitSnapshot(document(180));
    let resolveRead!: (value: ManagedTransmitDocument) => void;
    const client = { snapshot: vi.fn(() => new Promise<ManagedTransmitDocument>((resolve) => { resolveRead = resolve; })) };

    const pending = store.refreshManagedTransmit(client);
    store.invalidateManagedTransmit();
    resolveRead(document(240, '2026-09-04T00:00:01Z'));
    await pending;

    expect(store.managedTransmitAppliedRevision()).toBe(1);
    expect(store.managedTransmitSnapshot()?.sampledAt).toBe('2026-09-04T00:00:00Z');
  });

  it("resolves submitManagedTransmit('transmit_on') while the refresh read is still pending", async () => {
    const store = await import('../managed-transmit.svelte');
    let resolveRead!: (value: ManagedTransmitDocument) => void;
    const client = {
      command: vi.fn(async () => 'accepted' as const),
      snapshot: vi.fn(() => new Promise<ManagedTransmitDocument>((resolve) => { resolveRead = resolve; })),
    } as unknown as import('$lib/transport/managed-transmit-client').ManagedTransmitClient;

    const outcome = await store.submitManagedTransmit('transmit_on', client);

    expect(outcome).toBe('accepted');
    expect(client.command).toHaveBeenCalledExactlyOnceWith('transmit_on');
    expect(client.snapshot).toHaveBeenCalledTimes(1);
    resolveRead(document(180, '2026-09-04T00:00:01Z'));
    await Promise.resolve();
    expect(store.managedTransmitIsStale()).toBe(false);
  });
});
