import { importInstancePin, type RegistrationLink } from './registration.js';

export type Pin = Pick<RegistrationLink, 'instance_uuid' | 'base_url' | 'kid' | 'pub_x25519' | 'pub_ed25519'>;
const fields = ['v', 'rotation_id', 'instance_uuid', 'base_url', 'old_kid', 'new_kid', 'pub_x25519', 'pub_ed25519', 'created_at'] as const;
const selector = /^[A-Za-z0-9_-]{1,128}$/;
function object(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('invalid_pin');
  return value as Record<string, unknown>;
}
function b64(value: unknown, length: number): Uint8Array<ArrayBuffer> {
  if (typeof value !== 'string' || value.length !== Math.ceil(length / 3) * 4) throw new Error('invalid_pin');
  const raw = atob(value);
  if (raw.length !== length || btoa(raw) !== value) throw new Error('invalid_pin');
  return Uint8Array.from(raw, c => c.charCodeAt(0));
}
function origin(value: string): string {
  const url = new URL(value);
  if (url.protocol !== 'https:' || (value !== url.origin && value !== `${url.origin}/`)) throw new Error('invalid_pin');
  return url.origin;
}
function candidate(old: Pin, input: Record<string, unknown>): Pin {
  if (input.instance_uuid !== old.instance_uuid || input.base_url !== origin(old.base_url)
    || typeof input.kid !== 'string' || !selector.test(input.kid) || input.kid === old.kid
    || typeof input.pub_x25519 !== 'string' || typeof input.pub_ed25519 !== 'string') throw new Error('invalid_pin');
  b64(input.pub_x25519, 32);
  b64(input.pub_ed25519, 32);
  return { instance_uuid: old.instance_uuid, base_url: old.base_url, kid: input.kid,
    pub_x25519: input.pub_x25519, pub_ed25519: input.pub_ed25519 };
}

export async function verifyTransition(old: Pin, value: unknown) {
  const envelope = object(value);
  const f = object(envelope.fields);
  if (Object.keys(f).length !== fields.length || f.v !== 1 || f.old_kid !== old.kid
    || typeof f.rotation_id !== 'string' || !selector.test(f.rotation_id)
    || typeof f.created_at !== 'number' || !Number.isSafeInteger(f.created_at) || f.created_at < 1) throw new Error('invalid_pin');
  const pin = candidate(old, { ...f, kid: f.new_kid });
  const { serverSigningKey } = await importInstancePin(old);
  const transcript = new TextEncoder().encode(['HTS1/KEY-ROTATION', ...fields.map(name => f[name])].join('\n'));
  if (!await crypto.subtle.verify('Ed25519', serverSigningKey, b64(envelope.sig_old, 64), transcript)) throw new Error('invalid_pin');
  return { pin, rotationId: f.rotation_id, fingerprint: (await importInstancePin(pin)).fingerprint };
}

export async function verifyIndependentPin(old: Pin, value: unknown, planned?: Pin): Promise<Pin> {
  const trusted = object(value);
  // The caller gets this record from the operator through a separately trusted channel.
  // It is never populated by an RPC result or a rejected handshake.
  if (trusted.instance_uuid !== old.instance_uuid || trusted.base_url !== origin(old.base_url)
    || typeof trusted.fingerprint !== 'string' || !/^[0-9a-fA-F]{64}$/.test(trusted.fingerprint)) throw new Error('invalid_pin');
  const pin = planned ?? candidate(old, trusted);
  if (pin.kid !== trusted.kid || (await importInstancePin(pin)).fingerprint !== trusted.fingerprint.toLowerCase()) {
    throw new Error('invalid_pin');
  }
  return pin;
}
