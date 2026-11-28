import assert from 'node:assert/strict';
import { test } from 'node:test';
import { webcrypto } from 'node:crypto';
import { verifyIndependentPin, verifyTransition } from '../dist/key-rotation.js';

globalThis.crypto ??= webcrypto;
const b64 = value => Buffer.from(value).toString('base64');
async function fixture() {
  const oldX = await crypto.subtle.generateKey('X25519', true, ['deriveBits']);
  const oldEd = await crypto.subtle.generateKey('Ed25519', true, ['sign', 'verify']);
  const newX = await crypto.subtle.generateKey('X25519', true, ['deriveBits']);
  const newEd = await crypto.subtle.generateKey('Ed25519', true, ['sign', 'verify']);
  const raw = async key => new Uint8Array(await crypto.subtle.exportKey('raw', key));
  const old = { instance_uuid: 'instance-1', base_url: 'https://langbot.example', kid: 'old-key',
    pub_x25519: b64(await raw(oldX.publicKey)), pub_ed25519: b64(await raw(oldEd.publicKey)) };
  const fields = { v: 1, rotation_id: 'rotation-1', instance_uuid: old.instance_uuid, base_url: old.base_url,
    old_kid: old.kid, new_kid: 'new-key', pub_x25519: b64(await raw(newX.publicKey)),
    pub_ed25519: b64(await raw(newEd.publicKey)), created_at: 1700000000 };
  const transcript = ['HTS1/KEY-ROTATION', ...Object.values(fields)].join('\n');
  const transition = { fields, sig_old: b64(await crypto.subtle.sign('Ed25519', oldEd.privateKey, new TextEncoder().encode(transcript))) };
  return { old, transition };
}

test('rotation client verifies transition signature and every transcript field before returning a candidate pin', async () => {
  const { old, transition } = await fixture();
  const checked = await verifyTransition(old, transition);
  assert.equal(checked.pin.kid, 'new-key');
  const forged = structuredClone(transition);
  forged.fields.pub_x25519 = transition.fields.pub_ed25519;
  await assert.rejects(verifyTransition(old, forged), /invalid_pin/);
  const badSignature = structuredClone(transition);
  badSignature.sig_old = b64(Buffer.alloc(64));
  await assert.rejects(verifyTransition(old, badSignature), /invalid_pin/);
});

test('old-key transition signature is not independent authorization; recovery requires exact trusted fingerprint', async () => {
  const { old, transition } = await fixture();
  const { pin, fingerprint } = await verifyTransition(old, transition);
  await assert.rejects(verifyIndependentPin(old, pin), /invalid_pin/);
  const trusted = { ...pin, fingerprint };
  assert.deepEqual(await verifyIndependentPin(old, trusted, pin), pin);
  await assert.rejects(verifyIndependentPin(old, { ...trusted, fingerprint: '0'.repeat(64) }, pin), /invalid_pin/);
});
