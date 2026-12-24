import Constants from 'expo-constants';
import { Platform } from 'react-native';
import { fetch } from 'expo/fetch';
import { addressConfirmed, checkServerKey, newSigningKey, seal, signedHeaders, type ServerKeyInfo } from './crypto';
import { getItem, setItem } from './storage';
import type { Bot, Server } from './types';
import { NEEDS_VERIFY, useVerify } from './verify';

export class ApiError extends Error {
  constructor(message: string, public status: number, public data?: any) {
    super(message);
  }
}

/** Hosts where plain http is acceptable, because the path is local to the user or already encrypted: loopback,
 * private LAN ranges, link-local, Tailscale (100.64.0.0/10 and *.ts.net) and .local names. `host` is a URL hostname. */
export function isLocalHost(host: string): boolean {
  const h = host.toLowerCase().replace(/\.$/, '');
  const v4 = h.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
  if (v4) {
    const [a, b] = [Number(v4[1]), Number(v4[2])];
    return a === 127 || a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168)
      || (a === 100 && b >= 64 && b <= 127) || (a === 169 && b === 254);
  }
  if (h.startsWith('[')) {
    const first = parseInt(h.slice(1).split(':')[0] || '0', 16);
    return h === '[::1]' || (first & 0xfe00) === 0xfc00 || (first & 0xffc0) === 0xfe80;
  }
  return h === 'localhost' || h.endsWith('.localhost') || h.endsWith('.local') || h.endsWith('.ts.net');
}

function hostOf(url: string): string {
  try { return new URL(url).hostname; } catch { return ''; }
}

/** What the user typed, as an address. Without a scheme it is https, unless the host is local or on Tailscale (see
 * `isLocalHost`), where http is kept. A typed scheme is left alone: `assertSecureAddress` judges it. */
export function normalizeUrl(input: string): string {
  let url = input.trim();
  if (!url) return url;
  if (!/^https?:\/\//i.test(url)) url = `${isLocalHost(hostOf(`http://${url}`)) ? 'http' : 'https'}://${url}`;
  return url.replace(/\/+$/, '');
}

/** Refuse to send a pairing code or device token over plain http to a host that isn't local or on Tailscale: anyone
 * on the path could read it. Called before the first request to an address the user has just chosen; servers already
 * paired are not checked, so they keep working. */
export function assertSecureAddress(url: string): void {
  if (!/^http:\/\//i.test(url.trim()) || isLocalHost(hostOf(url.trim()))) return;
  throw new ApiError("That address isn't encrypted (http), so your pairing code and sign-in could be read on the way. " +
    'Use an https:// address, or one on your own network or Tailscale.', 0);
}

export function normalizeCode(code: string): string {
  return code.toUpperCase().replace(/[^A-Z0-9]/g, '');
}

/** Pull `{url, code, fp}` out of a pairing link like `https://box.ts.net/#pair=ABCD2345&fp=…`. The
 * fingerprint is the server key's: with it, the phone can tell it's really talking to that server. */
export function parsePairLink(text: string): { url: string; code: string; fp?: string } | null {
  try {
    const u = new URL(text.trim());
    if (!/^https?:$/.test(u.protocol) || u.username || u.password || u.search) return null;
    const match = u.hash.match(/^#pair=([A-Za-z0-9-]+)(?:&fp=([A-Za-z0-9_-]{16,64}))?$/);
    if (!match) return null;
    return { url: normalizeUrl(`${u.origin}${u.pathname}`), code: normalizeCode(match[1]), ...(match[2] ? { fp: match[2] } : {}) };
  } catch { return null; }
}

/** 502/503/504 means something in front of the gateway could not reach it. A plugin install restarts
 * the gateway, so the phone sees these for about half a minute: retry, do not fail. */
export function isTransientServerError(e: unknown): e is ApiError {
  return e instanceof ApiError && (e.status === 502 || e.status === 503 || e.status === 504);
}

type RequestOptions = RequestInit & { token?: string; timeoutMs?: number; retryOnRestart?: boolean };

async function requestOnce<T>(url: string, init: RequestOptions = {}): Promise<T> {
  const headers: Record<string, string> = { Accept: 'application/json' };
  // The server learns which app it is paired with, so its plugin can follow this app's version.
  const appVersion = Constants?.expoConfig?.version;
  if (appVersion) headers['X-Winglet-App'] = appVersion;
  if (init.body && !(typeof FormData !== 'undefined' && init.body instanceof FormData)) headers['Content-Type'] = 'application/json';
  if (init.token) headers.Authorization = `Bearer ${init.token}`;
  let resp: Response;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), init.timeoutMs ?? 10000);
  const abort = () => controller.abort();
  init.signal?.addEventListener('abort', abort, { once: true });
  if (init.signal?.aborted) controller.abort();
  try {
    resp = await fetch(url, { ...init, signal: controller.signal, redirect: 'error',
      headers: { ...headers, ...(init.headers as Record<string, string>) } });
  } catch {
    clearTimeout(timer);
    init.signal?.removeEventListener('abort', abort);
    throw new ApiError("Can't reach your Hermes server. Check that the gateway is running and the address is accessible from your phone. If you use Tailscale, connect it on this phone.", 0);
  }
  let data: any = null;
  try {
    data = await resp.json();
  } catch {
    // non-JSON body
  } finally { clearTimeout(timer); init.signal?.removeEventListener('abort', abort); }
  if (!resp.ok) throw new ApiError(data?.error || `Server returned ${resp.status}`, resp.status, data);
  return data as T;
}

/**
 * Reads are retried through a gateway restart. Writes are not: a job is created once and the
 * idempotency key is what makes a retry safe, so those are left to the caller that owns the key.
 */
export async function request<T>(url: string, init: RequestOptions = {}): Promise<T> {
  const method = (init.method ?? 'GET').toUpperCase();
  const attempts = method === 'GET' && init.retryOnRestart !== false ? 3 : 1;
  for (let attempt = 1; ; attempt++) {
    try {
      return await requestOnce<T>(url, init);
    } catch (e) {
      if (attempt >= attempts || init.signal?.aborted || !isTransientServerError(e)) throw e;
      await new Promise((resolve) => setTimeout(resolve, 1200 * attempt));
    }
  }
}

/** A path for this bot: another bot on the same server is picked with `bot=` (inside the signed path). */
export function botPath(server: Server, path: string): string {
  if (!server.profile) return path;
  return `${path}${path.includes('?') ? '&' : '?'}bot=${encodeURIComponent(server.profile)}`;
}

export function api<T>(server: Server, path: string, init: RequestInit & { timeoutMs?: number } = {}): Promise<T> {
  return request<T>(`${server.url}${botPath(server, path)}`, { ...init, token: server.token });
}

export async function fetchInfo(url: string): Promise<{ server_id: string; bot: Bot; version: string; features?: { device_linking?: boolean } }> {
  const info = await request<any>(`${url}/api/info`);
  if (info?.app !== 'winglet') throw new ApiError("That address answered, but it isn't a Winglet server.", 0);
  return info;
}

/** The server's public keys, checked against the pairing code's fingerprint (or the one pinned at
 * pairing). Null from a server too old to have keys, which is only acceptable without a fingerprint. */
export async function serverKey(base: string, fp?: string): Promise<ServerKeyInfo | null> {
  let info: ServerKeyInfo;
  try {
    info = await request<ServerKeyInfo>(`${base}/api/server-key`);
  } catch (e) {
    if (e instanceof ApiError && e.status === 404 && !fp) return null;
    if (e instanceof ApiError && e.status === 404) {
      throw new ApiError("This pairing code expects a newer Winglet on the server than the one that answered. Don't continue on this network; update the server and pair again.", 0);
    }
    throw e;
  }
  checkServerKey(info, fp);
  return info;
}

const signKeyName = (serverId: string) => `winglet.sign.${serverId}`;
/** A server's other bots sign with the server's key: it's one pairing. */
const keyOf = (server: Pick<Server, 'id' | 'parent'>) => signKeyName(server.parent ?? server.id);

export async function pair(url: string, code: string, deviceName: string, fp?: string): Promise<Server> {
  const base = normalizeUrl(url);
  assertSecureAddress(base);
  await fetchInfo(base);
  const key = await serverKey(base, fp);
  const details = { code: normalizeCode(code), device_name: deviceName, platform: Platform.OS };
  let body: object = details;
  let signing: { secret: string; public: string } | undefined;
  if (key) {
    // Sealed to the server's key, with this phone's signing key inside: nobody in between can swap it.
    signing = newSigningKey();
    body = { sealed: seal(key, 'pair', '', { ...details, sign_key: signing.public, pinned: !!fp }) };
  }
  const data = await request<any>(`${base}/api/pair`, { method: 'POST', body: JSON.stringify(body) });
  if (signing) await setItem(signKeyName(data.server_id), signing.secret);
  return { id: data.server_id, url: base, token: data.token, deviceId: data.device.id, bot: data.bot,
    addedAt: Date.now(), ...(key ? { wsAuth: true, ...(fp ? { fingerprint: key.fingerprint } : {}) } : {}),
    ...(Platform.OS === 'android' && data.recovery ? { recovery: data.recovery } : {}) };
}

/** Verify a phone that was paired without a fingerprint: it scans a fresh code from the server (or
 * another owner's phone) and registers a signing key. Returns the server with the pinned fingerprint. */
export async function verifyDevice(server: Server, code: string, fp: string): Promise<Server> {
  if (server.fingerprint && server.fingerprint !== fp) {
    throw new ApiError("This code is for a different server key than the one this phone paired with. Don't continue on this network; pair again from the server.", 0);
  }
  const key = await serverKey(server.url, fp);
  if (!key) throw new ApiError('Update Winglet on the server first.', 0);
  const signing = newSigningKey();
  const body = JSON.stringify({ sealed: seal(key, 'verify', server.deviceId, { code: normalizeCode(code), sign_key: signing.public, pinned: true }) });
  const current = await getItem(keyOf(server));
  const path = botPath(server, '/api/devices/verify');
  await request(`${server.url}${path}`, {
    method: 'POST', body, token: server.token,
    ...(current ? { headers: signedHeaders(current, server.deviceId, 'POST', path, body) } : {}),
  });
  await setItem(keyOf(server), signing.secret);
  return { ...server, fingerprint: key.fingerprint };
}

/**
 * Point this phone at another address of the same server. The token goes there only after the server's
 * pinned identity key has signed that this exact address is its own. Proving the server is reachable
 * through an address isn't enough: a relay can forward any question to the real server.
 */
export async function moveServer(server: Server, url: string): Promise<Server> {
  if (!server.fingerprint) {
    throw new ApiError("Verify this phone first: scan a new pairing code from your server or another owner's phone.", 0);
  }
  assertSecureAddress(url);
  const info = await fetchInfo(url);
  if (info.server_id !== server.id) throw new ApiError(`That address is a different Winglet server, not ${server.bot.title}.`, 0);
  const key = await serverKey(url, server.fingerprint);
  if (!key) throw new ApiError('Update Winglet on the server first.', 0);
  const answer = await request<{ statement?: string; sig?: string }>(`${url}/api/address-check?url=${encodeURIComponent(url)}`).catch(() => null);
  if (!answer || !addressConfirmed(key, answer, server.id, url)) {
    throw new ApiError(`${server.bot.title} doesn't list that address as its own. Set it on the server first ` +
      '(hermes winglet setup --public-url …, then restart), or use the automatic HTTPS address.', 0);
  }
  const moved = { ...server, url };
  const me = await api<{ server_id: string; device: { id: string } }>(moved, '/api/me');
  if (me.server_id !== server.id || me.device.id !== server.deviceId) throw new ApiError("That address didn't recognise this phone.", 0);
  return moved;
}

/** Whether this phone holds the key it signs owner actions with for this server. */
export async function hasSigningKey(server: Pick<Server, 'id' | 'parent'>): Promise<boolean> {
  return !!(await getItem(keyOf(server)).catch(() => null));
}

/** The phone can't sign for this server (never verified, or its key was lost): offer to verify it. */
function needsVerify(server: Server, status: number, data?: any): ApiError {
  useVerify.getState().ask(server.id);
  return new ApiError(NEEDS_VERIFY, status, { ...data, needs: 'verify' });
}

/** An owner action: signed with this phone's key, so a leaked token alone can't do it. */
export async function signedApi<T>(server: Server, method: 'GET' | 'POST' | 'PATCH' | 'PUT' | 'DELETE', path: string, data?: unknown): Promise<T> {
  const secret = await getItem(keyOf(server));
  if (!secret) throw needsVerify(server, 403);
  const body = data === undefined ? '' : JSON.stringify(data);
  const full = botPath(server, path);
  try {
    return await request<T>(`${server.url}${full}`, {
      method, ...(body ? { body } : {}), token: server.token,
      headers: signedHeaders(secret, server.deviceId, method, full, body),
    });
  } catch (e) {
    if (e instanceof ApiError && e.data?.needs === 'verify') throw needsVerify(server, e.status, e.data);
    throw e;
  }
}

/** The socket URL. Current servers take the token in the first frame instead, so it isn't in a URL. */
export function wsUrl(server: Server): string {
  const base = botPath(server, `${server.url.replace(/^http/, 'ws')}/api/ws`);
  return server.wsAuth ? base : `${base}${base.includes('?') ? '&' : '?'}token=${encodeURIComponent(server.token)}`;
}

/** Whether `path` is a path on the paired server and nothing else. It has to start with one '/', so it can't carry
 * its own authority: '@host/x', '%2f@host/x', '//host/x' and '/\\host/x' are all refused. Tab, newline and backslash
 * are refused outright because a URL parser strips or rewrites them, which can turn '/\t/host' into '//host'. */
function isServerPath(server: Server, path: string): boolean {
  if (!path.startsWith('/') || path.startsWith('//') || /[\\\u0000-\u001f\u007f]/.test(path)) return false;
  try { return new URL(path, server.url).origin === new URL(server.url).origin; } catch { return false; }
}

/** The address an image or file is loaded from. A path on this server gets the device token only when the link has no
 * signature (older servers). Anything else that isn't a full http(s) address is refused with '' (loads nothing), so
 * a crafted link can never move the token to another host. */
export function mediaUrl(server: Server, path: string): string {
  if (/^https?:\/\//.test(path)) return path;
  if (!isServerPath(server, path)) return '';
  // Current servers sign each media link; only older links need the device token.
  if (/[?&]sig=/.test(path)) return `${server.url}${path}`;
  const sep = path.includes('?') ? '&' : '?';
  return `${server.url}${path}${sep}token=${encodeURIComponent(server.token)}`;
}

export function defaultDeviceName(): string {
  if (Platform.OS === 'web') {
    const ua = globalThis.navigator?.userAgent ?? '';
    if (/iPhone/.test(ua)) return 'iPhone';
    if (/iPad/.test(ua)) return 'iPad';
    if (/Android/.test(ua)) return 'Android browser';
    if (/Mac/.test(ua)) return 'Mac';
    if (/Windows/.test(ua)) return 'Windows PC';
    return 'Browser';
  }
  return Platform.OS === 'android' ? 'Android phone' : 'iPhone';
}
