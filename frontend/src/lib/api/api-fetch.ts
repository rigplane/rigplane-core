/**
 * REST seam (C4): every `/api/v1/...` call goes through `apiFetch`.
 *
 * The active bundle supplies either browser fetch or the K5 API channel.
 * Remote mutations carry the current controller credential unless supplied by the caller.
 *
 * Lives in `lib/api/` (a peer of `lib/transport/`) rather than in the
 * transport layer so presentation components outside the transport import
 * boundary (e.g. `components/spectrum/*`) can use it.
 */
import { currentBundle } from '../transport/transport-bundle';
import { controllerClient } from '../transport/controller-client';

const CONTROLLER_HEADER = 'x-rigplane-controller';

function hasControllerHeader(headers: HeadersInit | undefined): boolean {
  if (!headers) return false;
  if (headers instanceof Headers) return headers.has(CONTROLLER_HEADER);
  if (Array.isArray(headers)) return headers.some(([name]) => name.toLowerCase() === CONTROLLER_HEADER);
  return Object.keys(headers).some((name) => name.toLowerCase() === CONTROLLER_HEADER);
}

export function rawApiFetch(path: string, init?: RequestInit): Promise<Response> {
  const bundle = currentBundle();
  const send = (requestInit?: RequestInit) => bundle.kind === 'datachannel'
    ? bundle.apiFetch(path, requestInit) : fetch(path, requestInit);
  if (controllerClient.remote && path.startsWith('/api/v1/') && path !== '/api/v1/controller'
    && ['POST', 'PUT', 'PATCH', 'DELETE'].includes(init?.method?.toUpperCase() ?? 'GET')
    && !hasControllerHeader(init?.headers)) {
    const credential = controllerClient.headers();
    if (Object.keys(credential).length > 0) {
      const callerHeaders = init?.headers;
      if (callerHeaders && !(callerHeaders instanceof Headers) && !Array.isArray(callerHeaders)) {
        return send({ ...init, headers: { ...callerHeaders, ...credential } });
      }
      const headers = new Headers(callerHeaders);
      for (const [name, value] of Object.entries(credential)) headers.set(name, value);
      return send({ ...init, headers });
    }
  }
  return send(init);
}

export function apiFetch(path: string, init?: RequestInit): Promise<Response> {
  const route = path.split('?')[0];
  if (!path.startsWith('/api/v1/') || route === '/api/v1/controller' || route === '/api/v1/controller/mode') {
    return rawApiFetch(path, init);
  }
  return controllerClient.request(path, init);
}
