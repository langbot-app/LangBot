import type { ProcessorSelection } from './conversations.js';
import { importInstancePin, type RegistrationLink } from './registration.js';
import { createWebSocketSecureSocketFactory, ReconnectingHarnessTransport } from './transport.js';

type InstanceBinding = Pick<RegistrationLink, 'instance_uuid' | 'base_url' | 'kid' | 'pub_x25519' | 'pub_ed25519'>
  & { harness_id: string };

export interface EnrolledChatDevice {
  instanceUuid: string;
  harnessId: string;
  deviceKid: string;
  clientStaticKey: CryptoKey;
  clientSigningKey: CryptoKey;
}

/** Opens chat against a saved registration pin using an already enrolled device. */
export async function createBoundChatTransport(binding: InstanceBinding, device: EnrolledChatDevice,
  selection: ProcessorSelection, accessToken: () => Promise<string>,
  relayOrigin?: string, authKind: 'user_token' | 'oauth' = 'oauth'): Promise<ReconnectingHarnessTransport> {
  if (binding.instance_uuid !== selection.instanceId || !binding.harness_id.trim()
    || binding.instance_uuid !== device.instanceUuid || binding.harness_id !== device.harnessId
    || !device.deviceKid.trim()) throw new Error('chat_binding_mismatch');
  const base = new URL(binding.base_url);
  if (base.protocol !== 'https:' || base.username || base.password || base.search || base.hash) {
    throw new Error('chat_requires_secure_transport');
  }
  const relay = relayOrigin === undefined ? undefined : new URL(relayOrigin);
  if (relay && (relay.protocol !== 'https:' || relay.href !== `${relay.origin}/`)) {
    throw new Error('invalid_relay_origin');
  }
  const url = new URL('/api/v1/harness/ws', relay ?? base);
  url.protocol = 'wss:';
  url.searchParams.set('harness_id', binding.harness_id);
  url.searchParams.set('device_kid', device.deviceKid);
  url.searchParams.set('pinned_kid', binding.kid);
  const pin = await importInstancePin(binding);
  return new ReconnectingHarnessTransport(selection, createWebSocketSecureSocketFactory(url.href, {
    ...pin, clientStaticKey: device.clientStaticKey, clientSigningKey: device.clientSigningKey,
  }), accessToken, 15_000, authKind);
}
