import { generateDeviceKeys, type DeviceKeys } from './device-keys.js';
import { instanceOrigin } from './instance-discovery.js';

export type FirstAuthorizedWorkspace = { uuid: string; name: string; role: string };
export type PasswordEnrollment = {
  binding: { harness_id: string; instance_uuid: string; base_url: string; label: string; kind: 'self' | 'cloud'; kid: string;
    pub_x25519: string; pub_ed25519: string; preferred_auth: 'local' | 'space' };
  deviceId: string; deviceKid: string; deviceKeys: DeviceKeys; expiresAt: number;
  workspaces: readonly FirstAuthorizedWorkspace[];
  signedDeviceReceipt?: true;
};

function decodePublicKey(value: unknown): boolean {
  if (typeof value !== 'string' || !/^[A-Za-z0-9+/]{43}=$/.test(value)) return false;
  try { return atob(value).length === 32; } catch { return false; }
}

/** Authenticate against the exact, verified instance origin; no credentials or tokens are persisted here. */
export async function beginPasswordEnrollment(input: {
  origin: string; instanceId: string; email: string; password: string; totpCode?: string;
  signal: AbortSignal; request?: typeof fetch;
}): Promise<PasswordEnrollment> {
  const origin = instanceOrigin(input.origin);
  const deviceKeys = await generateDeviceKeys();
  input.signal.throwIfAborted();
  const deviceKid = crypto.randomUUID();
  const response = await (input.request ?? fetch)(`${origin}/api/v1/harness/instance/password-enrollment`, {
    method: 'POST', credentials: 'omit', redirect: 'error', cache: 'no-store', referrerPolicy: 'no-referrer',
    signal: input.signal, headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ instance_uuid: input.instanceId, email: input.email.trim(), password: input.password,
      device_kid: deviceKid, ...deviceKeys.publicKeys, ...(input.totpCode ? { totp_code: input.totpCode } : {}) }),
  });
  const body = await response.json().catch(() => undefined);
  if (body?.code === 'totp_required') throw new Error('totp_required');
  if (!response.ok || body?.code !== 0 || !body.data || typeof body.data !== 'object') {
    throw new Error(body?.code === 'totp_invalid_code' ? 'totp_invalid_code'
      : body?.code === 'invalid_instance' ? 'invalid_instance' : 'invalid_grant');
  }
  return readEnrollment(body.data, { ...input, origin, deviceKid, deviceKeys }, 'local');
}

export function readEnrollment(data: any, input: { origin: string; instanceId: string; deviceKid: string; deviceKeys: DeviceKeys; kind?: 'self' | 'cloud' },
  method: 'local' | 'space'): PasswordEnrollment {
  const { origin, deviceKid, deviceKeys } = input;
  if (Array.isArray(data?.workspaces) && data.workspaces.length === 0) throw new Error('no_workspaces');
  if (!data || typeof data !== 'object') throw new Error('invalid_enrollment_response');
  const base = typeof data.base_url === 'string' ? instanceOrigin(data.base_url) : '';
  if (base !== origin || data.instance_uuid !== input.instanceId || typeof data.harness_id !== 'string'
    || !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(data.harness_id)
    || typeof data.device_id !== 'string' || !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(data.device_id)
    || data.device_kid !== deviceKid || typeof data.kid !== 'string'
    || !decodePublicKey(data.pub_x25519) || !decodePublicKey(data.pub_ed25519)
    || !Number.isSafeInteger(data.expires_at) || data.expires_at <= Date.now() / 1000
    || !Array.isArray(data.workspaces) || !data.workspaces.length
    || (data.device_enroll !== undefined && data.device_enroll !== 1)
    || (input.kind === 'cloud' && (method !== 'space' || data.workspaces.length !== 1))
    || !data.workspaces.every((item: any) => item && typeof item.uuid === 'string'
      && /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(item.uuid)
      && typeof item.name === 'string' && typeof item.role === 'string')) throw new Error('invalid_enrollment_response');
  return {
    binding: { harness_id: data.harness_id, instance_uuid: data.instance_uuid, base_url: `${origin}/`,
      label: origin, kind: input.kind ?? 'self', kid: data.kid, pub_x25519: data.pub_x25519,
      pub_ed25519: data.pub_ed25519, preferred_auth: method },
    deviceId: data.device_id, deviceKid, deviceKeys, expiresAt: data.expires_at,
    workspaces: data.workspaces,
    ...(data.device_enroll === 1 ? { signedDeviceReceipt: true } : {}),
  };
}

export async function beginSpaceEnrollment(input: { origin: string; instanceId: string; kind?: 'self' | 'cloud'; signal: AbortSignal }) {
  const origin = instanceOrigin(input.origin);
  const deviceKeys = await generateDeviceKeys();
  const deviceKid = crypto.randomUUID();
  async function post(path: 'start' | 'poll', data: object, signal: AbortSignal) {
    const response = await fetch(`${origin}/api/v1/harness/space/${path}`, {
      method: 'POST', credentials: 'omit', redirect: 'error', cache: 'no-store', referrerPolicy: 'no-referrer',
      signal: AbortSignal.any([signal, AbortSignal.timeout(15_000)]), headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    });
    const body = await response.json();
    if (!response.ok || body?.code !== 0 || !body.data) throw new Error('space_exchange_failed');
    return body.data;
  }
  const start = await post('start', { instance_uuid: input.instanceId, device_kid: deviceKid, ...deviceKeys.publicKeys }, input.signal);
  const url = new URL(start.browser_url);
  if (url.origin !== origin || url.username || url.password || url.hash || url.pathname !== '/api/v1/harness/space/authorize'
    || !/^[\w-]{43}$/.test(url.searchParams.get('launch') ?? '') || [...url.searchParams].length !== 1
    || !/^[0-9a-f-]{36}$/.test(start.attempt_id) || !/^[\w-]{43}$/.test(start.poll_token)
    || !Number.isSafeInteger(start.expires_at) || start.expires_at <= Date.now() / 1000
    || start.expires_at > Date.now() / 1000 + 660) throw new Error('space_exchange_failed');
  return { url: url.href, expiresAt: start.expires_at * 1000 as number, async poll(signal: AbortSignal) {
    const data = await post('poll', { attempt_id: start.attempt_id, poll_token: start.poll_token }, signal);
    if (data.status === 'pending') return undefined;
    if (data.status === 'failed' && data.error === 'space_account_not_linked') throw new Error(data.error);
    if (data.status !== 'approved') throw new Error('space_exchange_failed');
    return readEnrollment(data, { ...input, origin, deviceKid, deviceKeys }, 'space');
  } };
}
