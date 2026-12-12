import { validateCapabilities, type Capabilities } from '../types/capabilities';
import type { MemoryPageDto } from '../types/memory-list';
import type { InfoResponse } from '../types/protocol';
import { getAuthHeaders, getAuthToken } from '../auth';
import { apiFetch } from '../api/api-fetch';

export { getAuthHeaders, getAuthToken, apiFetch };

const BASE = '/api/v1';

async function fetchApiResponse(path: string, signal?: AbortSignal): Promise<Response> {
  signal?.throwIfAborted();
  const res = await apiFetch(path, { headers: getAuthHeaders(), signal, redirect: 'error' });
  signal?.throwIfAborted();
  return res;
}

export async function fetchCapabilities(): Promise<Capabilities> {
  const res = await fetchApiResponse(`${BASE}/capabilities`);
  if (!res.ok) throw new Error(`fetchCapabilities: ${res.status}`);
  return validateCapabilities(await res.json());
}

export async function fetchInfo(signal?: AbortSignal): Promise<InfoResponse> {
  const res = await fetchApiResponse(`${BASE}/info`, signal);
  if (!res.ok) throw new Error(`fetchInfo: ${res.status}`);
  return res.json() as Promise<InfoResponse>;
}

export interface MemoryPageRequest { group?: number; start?: number; count?: number }

/** One page of the radio's stored memory channels; omitted fields take the server's defaults. */
export async function fetchMemoryPage(request: MemoryPageRequest, signal?: AbortSignal): Promise<MemoryPageDto> {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(request)) if (value !== undefined) query.set(key, String(value));
  const res = await fetchApiResponse(`${BASE}/memories?${query}`, signal);
  if (!res.ok) throw new Error(`fetchMemoryPage: ${res.status}`);
  return res.json() as Promise<MemoryPageDto>;
}

export interface IqDeviceChoice {
  id: string;
  label: string;
  sampleRateHz: number | null;
  reason: string;
  busy: boolean;
}

export interface IqDeviceInventory {
  devices: IqDeviceChoice[];
  providers: Record<string, { availability: string; state: string; reason: string | null }>;
  message: string | null;
}

export async function fetchIqDevices(): Promise<IqDeviceInventory> {
  const res = await fetchApiResponse(`${BASE}/scope/iq-devices`);
  const result = await res.json() as IqDeviceInventory;
  if (!res.ok) throw new Error(result.message ?? 'Could not discover IQ devices.');
  return result;
}

export async function selectIqDevice(id: string): Promise<void> {
  const res = await apiFetch(`${BASE}/scope/iq-devices`, {
    method: 'POST',
    headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
    body: JSON.stringify({ id }),
  });
  if (!res.ok) {
    const error = await res.json() as { message?: string };
    throw new Error(error.message ?? 'Could not select the IQ device.');
  }
}
