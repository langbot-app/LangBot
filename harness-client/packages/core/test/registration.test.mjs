import assert from 'node:assert/strict';
import { test } from 'node:test';
import { parseRegistrationLink, registerDeviceDirect } from '../dist/registration.js';

const instanceUuid = 'instance-1';
const bindingId = '7a2aabf8-7ac0-4c35-ad84-0c4769d294d9';
const deviceId = '174fc2d7-97b5-493c-97b2-23769c355054';

test('redeems a link and consumes its enrollment token only in device registration', async () => {
  const x25519 = await crypto.subtle.generateKey('X25519', true, ['deriveBits']);
  const ed25519 = await crypto.subtle.generateKey('Ed25519', true, ['sign', 'verify']);
  const enc = (value) => Buffer.from(value).toString('base64');
  const now = Math.floor(Date.now() / 1000);
  const linkPayload = { v: 1, instance_uuid: instanceUuid, base_url: 'https://instance.example', label: 'Test', kind: 'self',
    kid: 'server-key', pub_x25519: enc(await crypto.subtle.exportKey('raw', x25519.publicKey)),
    pub_ed25519: enc(await crypto.subtle.exportKey('raw', ed25519.publicKey)), token: 'one-time-registration',
    preferred_auth: 'local', exp: now + 60 };
  const url = `https://harness.example/register#${Buffer.from(JSON.stringify(linkPayload)).toString('base64url')}`;
  const requests = [];
  const realFetch = globalThis.fetch;
  globalThis.fetch = async (input, init) => {
    requests.push({ url: String(input), init, body: JSON.parse(init.body) });
    if (requests.length === 1) return Response.json({ harness_id: bindingId, instance_uuid: instanceUuid,
      enrollment_token: 'temporary-enrollment-secret' });
    return Response.json({ code: 0, msg: 'ok', data: { device_id: deviceId, device_kid: requests[1].body.device_kid } });
  };
  let persisted;
  try {
    const link = parseRegistrationLink(url);
    const enrolled = await registerDeviceDirect(link, {
      async save(binding, deviceKid, id, keys) { persisted = { binding, deviceKid, id, keys }; },
    });
    assert.equal(requests.length, 2);
    assert.match(requests[0].url, /\/api\/v1\/harness\/register$/);
    assert.deepEqual(requests[0].body, { token: linkPayload.token });
    assert.match(requests[1].url, new RegExp(`/api/v1/harness/bindings/${bindingId}/devices$`));
    assert.equal(requests[1].body.enrollment_token, 'temporary-enrollment-secret');
    assert.equal(requests[1].body.x25519_pub.length > 0, true);
    assert.equal(requests[1].body.ed25519_pub.length > 0, true);
    assert.deepEqual(enrolled, { harness_id: bindingId, instance_uuid: instanceUuid, base_url: link.base_url,
      label: 'Test', kind: 'self', kid: 'server-key', pub_ed25519: linkPayload.pub_ed25519,
      pub_x25519: linkPayload.pub_x25519, preferred_auth: 'local', deviceKid: requests[1].body.device_kid, deviceId });
    assert.equal(persisted.deviceKid, enrolled.deviceKid);
    assert.equal(persisted.id, deviceId);
    assert.equal(persisted.keys.clientStaticKey.extractable, false);
    assert.equal(persisted.keys.clientSigningKey.extractable, false);
    assert.equal(JSON.stringify(enrolled).includes('temporary-enrollment-secret'), false);
    globalThis.fetch = async (input) => String(input).endsWith('/register')
      ? Response.json({ harness_id: bindingId, instance_uuid: instanceUuid, enrollment_token: 'temporary-enrollment-secret' })
      : Response.json({ code: 0, data: { device_id: deviceId, device_kid: 'wrong-device' } });
    await assert.rejects(registerDeviceDirect(link, { save: () => assert.fail('saved mismatched device') }),
      /invalid_device_enrollment_response/);
  } finally { globalThis.fetch = realFetch; }
});
