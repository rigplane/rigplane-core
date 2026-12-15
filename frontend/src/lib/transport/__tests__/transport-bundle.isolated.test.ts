import { afterEach, describe, expect, it, vi } from 'vitest';
import { FakeDataChannel, goldenDocs, goldenFrame } from './support/fake-datachannel';
import { dataChannelBundle, webSocketBundle } from '../transport-bundle';

function link() {
  const api = new FakeDataChannel('api');
  const channels = new Map<string, FakeDataChannel>();
  return { api, channels, createChannel(label: string) {
    const channel = new FakeDataChannel(label);
    channels.set(label, channel);
    return channel;
  } };
}

afterEach(() => vi.restoreAllMocks());

describe('negotiated transport lifecycle', () => {
  it('uses the attached API channel for a successful request without HTTP fallback', async () => {
    const peer = link();
    const fallback = vi.spyOn(globalThis, 'fetch');
    const bundle = dataChannelBundle(peer, vi.fn());
    const pending = bundle.apiFetch('/api/v1/band-plan/layers');
    expect(peer.api.sent).toHaveLength(0);
    peer.api.simulateOpen();
    await vi.waitFor(() => expect(peer.api.sent).toHaveLength(3));
    expect(peer.api.textFrames().map((frame) => JSON.parse(frame))).toEqual([goldenDocs.attach_api.decoded]);
    const request = peer.api.sent[1] as ArrayBuffer;
    const id = new DataView(request).getUint32(2);
    for (const frame of goldenDocs.api_ok.reply ?? []) peer.api.simulateMessage(goldenFrame(frame.hex, id));
    const response = await pending;
    expect(response.status).toBe(200);
    expect((await response.arrayBuffer()).byteLength).toBe(16);
    expect(fallback).not.toHaveBeenCalled();
    bundle.shutdown();
  });

  it('rejects a request waiting for attach on shutdown without HTTP fallback', async () => {
    const peer = link();
    const fallback = vi.spyOn(globalThis, 'fetch');
    const lost = vi.fn();
    const bundle = dataChannelBundle(peer, lost);
    const pending = bundle.apiFetch('/api/v1/state');
    const rejected = expect(pending).rejects.toThrow();
    bundle.shutdown();
    await rejected;
    expect(fallback).not.toHaveBeenCalled();
    expect(lost).not.toHaveBeenCalled();
    expect(peer.api.readyState).toBe('closed');
  });

  it('rejects requests when the API channel was already closed', async () => {
    const peer = link();
    peer.api.close();
    const lost = vi.fn();
    const bundle = dataChannelBundle(peer, lost);
    await expect(bundle.apiFetch('/api/v1/state')).rejects.toThrow();
    expect(lost).toHaveBeenCalledExactlyOnceWith('channel_closed');
    bundle.shutdown();
  });

  it('rejects an in-flight request after attach and reports loss once', async () => {
    const peer = link();
    const lost = vi.fn();
    const fallback = vi.spyOn(globalThis, 'fetch');
    const bundle = dataChannelBundle(peer, lost);
    peer.api.simulateOpen();
    const pending = bundle.apiFetch('/api/v1/state');
    await vi.waitFor(() => expect(peer.api.sent.length).toBeGreaterThan(1));
    const rejected = expect(pending).rejects.toThrow();
    peer.api.close();
    await rejected;
    expect(lost).toHaveBeenCalledExactlyOnceWith('channel_closed');
    bundle.shutdown();
    expect(lost).toHaveBeenCalledTimes(1);
    expect(fallback).not.toHaveBeenCalled();
  });

  it('rejects an in-flight request on owner shutdown without notifying link loss', async () => {
    const peer = link();
    const lost = vi.fn();
    const bundle = dataChannelBundle(peer, lost);
    peer.api.simulateOpen();
    const pending = bundle.apiFetch('/api/v1/state');
    await vi.waitFor(() => expect(peer.api.sent.length).toBeGreaterThan(1));
    const rejected = expect(pending).rejects.toThrow();
    bundle.shutdown();
    await rejected;
    expect(lost).not.toHaveBeenCalled();
  });

  it('closes paired channels on shutdown and does not notify link loss', () => {
    const peer = link();
    const lost = vi.fn();
    const bundle = dataChannelBundle(peer, lost);
    const scope = bundle.openChannel('scope');
    scope.open('rigplane://scope', { protocols: ['rigplane-controller-v1.key'], role: 'primary' });
    bundle.shutdown();
    bundle.shutdown();
    expect(peer.channels.get('scope')?.readyState).toBe('closed');
    expect(peer.channels.get('scope-text')?.readyState).toBe('closed');
    expect(lost).not.toHaveBeenCalled();
  });

  it('closes all channels and reports control loss exactly once', () => {
    const peer = link();
    const lost = vi.fn();
    const bundle = dataChannelBundle(peer, lost);
    const control = bundle.openChannel('control');
    control.open('rigplane://control', { protocols: ['rigplane-controller-v1.key'], role: 'primary' });
    const scope = bundle.openChannel('scope');
    scope.open('rigplane://scope', { protocols: ['rigplane-controller-v1.key'], role: 'primary' });
    peer.channels.get('control')!.close();
    expect(lost).toHaveBeenCalledExactlyOnceWith('channel_closed');
    expect(peer.api.readyState).toBe('closed');
    expect(peer.channels.get('scope')?.readyState).toBe('closed');
    expect(peer.channels.get('scope-text')?.readyState).toBe('closed');
    bundle.shutdown();
    expect(lost).toHaveBeenCalledTimes(1);
  });

  it('retains the WebSocket factory contract', () => {
    const bundle = webSocketBundle();
    expect(bundle.kind).toBe('websocket');
    const channel = bundle.openChannel('control');
    expect(channel.state).toBe('closed');
    channel.close();
  });
});
