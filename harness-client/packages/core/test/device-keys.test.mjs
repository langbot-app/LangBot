import assert from 'node:assert/strict';
import { test } from 'node:test';
import { generateDeviceKeys } from '../dist/device-keys.js';

const decode = (value) => Buffer.from(value, 'base64');

test('device key generation exports only matching 32-byte public keys', async () => {
  const keys = await generateDeviceKeys();
  assert.equal(decode(keys.publicKeys.x25519_pub).length, 32);
  assert.equal(decode(keys.publicKeys.ed25519_pub).length, 32);
  assert.equal(keys.clientStaticKey.type, 'private');
  assert.equal(keys.clientStaticKey.extractable, false);
  assert.equal(keys.clientSigningKey.type, 'private');
  assert.equal(keys.clientSigningKey.extractable, false);

  const signingPublic = await crypto.subtle.importKey('raw', decode(keys.publicKeys.ed25519_pub), 'Ed25519', false, ['verify']);
  const message = new TextEncoder().encode('binding confirmation');
  const signature = await crypto.subtle.sign('Ed25519', keys.clientSigningKey, message);
  assert.equal(await crypto.subtle.verify('Ed25519', signingPublic, signature, message), true);

  const agreementPublic = await crypto.subtle.importKey('raw', decode(keys.publicKeys.x25519_pub), 'X25519', false, []);
  const peer = await crypto.subtle.generateKey('X25519', false, ['deriveBits']);
  const left = new Uint8Array(await crypto.subtle.deriveBits({ name: 'X25519', public: peer.publicKey }, keys.clientStaticKey, 256));
  const right = new Uint8Array(await crypto.subtle.deriveBits({ name: 'X25519', public: agreementPublic }, peer.privateKey, 256));
  assert.deepEqual(left, right);
});
