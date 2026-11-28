import { generateDeviceKeys, type BrowserDeviceKeys } from './device-keys.js';

export interface RegistrationLink {
  v: 1;
  instance_uuid: string;
  base_url: string;
  label: string;
  kind: 'self' | 'cloud';
  kid: string;
  pub_x25519: string;
  pub_ed25519: string;
  token: string;
  preferred_auth: 'space' | 'local' | null;
  exp: number;
}

function decode(value: string, urlSafe = false): Uint8Array<ArrayBuffer> {
  const pattern = urlSafe ? /^[a-zA-Z0-9_-]+={0,2}$/ : /^[a-zA-Z0-9+/]+={0,2}$/;
  if (!pattern.test(value)) throw new Error('invalid_registration_encoding');
  return Uint8Array.from(atob(value.replace(/-/g, '+').replace(/_/g, '/')), (char) => char.charCodeAt(0));
}

/** Parses a pasted URL or a location hash without contacting the instance. */
export function parseRegistrationLink(input: string, now = Math.floor(Date.now() / 1000)): RegistrationLink {
  const value = input.trim();
  const hash = value.startsWith('#') ? value.slice(1) : new URL(value).hash.slice(1);
  if (hash.length > 8192) throw new Error('invalid_registration_link');
  const data = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(decode(hash, true)));
  if (!data || data.v !== 1 || !Number.isSafeInteger(data.exp)
    || !['self', 'cloud'].includes(data.kind) || !['space', 'local', null].includes(data.preferred_auth)) {
    throw new Error('invalid_registration_link');
  }
  for (const key of ['instance_uuid', 'base_url', 'label', 'kid', 'pub_x25519', 'pub_ed25519', 'token']) {
    if (typeof data[key] !== 'string' || !data[key].trim()) throw new Error('invalid_registration_link');
  }
  if (data.exp <= now) throw new Error('registration_link_expired');
  const base = new URL(data.base_url);
  if (!['http:', 'https:'].includes(base.protocol) || base.username || base.password || base.search || base.hash
    || (data.kind === 'cloud' && base.protocol !== 'https:')) throw new Error('invalid_instance_url');
  if ([data.pub_x25519, data.pub_ed25519].some((key) => decode(key).length !== 32)) {
    throw new Error('invalid_instance_key');
  }
  const { v, instance_uuid, label, kind, kid, pub_x25519, pub_ed25519, token, preferred_auth, exp } = data;
  return { v, instance_uuid, base_url: base.href, label, kind, kid, pub_x25519, pub_ed25519, token, preferred_auth, exp };
}

export async function importInstancePin(pin: Pick<RegistrationLink, 'kid' | 'pub_x25519' | 'pub_ed25519'>) {
  const signing = decode(pin.pub_ed25519);
  const agreement = decode(pin.pub_x25519);
  const pair = new Uint8Array(64);
  pair.set(agreement);
  pair.set(signing, 32);
  const [serverSigningKey, serverStaticKey, digest] = await Promise.all([
    crypto.subtle.importKey('raw', signing, 'Ed25519', false, ['verify']),
    crypto.subtle.importKey('raw', agreement, 'X25519', false, []),
    crypto.subtle.digest('SHA-256', pair),
  ]);
  const fingerprint = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('');
  return { expectedKid: pin.kid, serverSigningKey, serverStaticKey, fingerprint };
}

/** Redeem a direct HTTPS link. Persist the returned binding, never the link token. */
export async function registerDirect(link: RegistrationLink, signal?: AbortSignal) {
  const { binding } = await redeemDirect(link, signal);
  return binding;
}

async function redeemDirect(link: RegistrationLink, signal?: AbortSignal) {
  const url = new URL('/api/v1/harness/register', link.base_url);
  if (url.protocol !== 'https:' || url.username || url.password) throw new Error('registration_requires_secure_transport');
  if (link.exp <= Math.floor(Date.now() / 1000)) throw new Error('registration_link_expired');
  await importInstancePin(link);
  const response = await fetch(url, {
    method: 'POST', credentials: 'omit', redirect: 'error', cache: 'no-store', signal,
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token: link.token }),
  });
  if (!response.ok) throw new Error(`registration_failed_${response.status}`);
  const payload = await response.json();
  if (typeof payload?.harness_id !== 'string' || !payload.harness_id.trim()
    || (payload.instance_uuid !== undefined && payload.instance_uuid !== link.instance_uuid)) {
    throw new Error('invalid_registration_response');
  }
  const { instance_uuid, base_url, label, kind, kid, pub_ed25519, pub_x25519, preferred_auth } = link;
  return { binding: { harness_id: payload.harness_id as string, instance_uuid, base_url, label, kind, kid,
    pub_ed25519, pub_x25519, preferred_auth }, enrollmentToken: payload.enrollment_token as unknown };
}

/** Redeem a link and enroll its browser device with LangBot's HTTPS registration API. */
export async function registerDeviceDirect(link: RegistrationLink, store: Pick<BrowserDeviceKeys, 'save'>, signal?: AbortSignal) {
  // Generate before consuming the link, so unsupported WebViews fail locally.
  const keys = await generateDeviceKeys();
  const deviceKid = crypto.randomUUID();
  const { binding, enrollmentToken } = await redeemDirect(link, signal);
  if (typeof enrollmentToken !== 'string' || !enrollmentToken.trim() || enrollmentToken.length > 256) {
    throw new Error('device_enrollment_unavailable');
  }
  if (!/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(binding.harness_id)) {
    throw new Error('invalid_registration_response');
  }
  const url = new URL(`/api/v1/harness/bindings/${binding.harness_id}/devices`, binding.base_url);
  const response = await fetch(url, {
    method: 'POST', credentials: 'omit', redirect: 'error', cache: 'no-store', signal,
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enrollment_token: enrollmentToken,
      device_kid: deviceKid, ...keys.publicKeys, platform: 'web' }),
  });
  if (!response.ok) throw new Error(`device_enrollment_failed_${response.status}`);
  const result = await response.json();
  const deviceId = result?.data?.device_id;
  if (result?.code !== 0 || result?.data?.device_kid !== deviceKid || typeof deviceId !== 'string' || !deviceId.trim()) {
    throw new Error('invalid_device_enrollment_response');
  }
  await store.save(binding, deviceKid, deviceId, keys);
  return { ...binding, deviceKid, deviceId };
}
