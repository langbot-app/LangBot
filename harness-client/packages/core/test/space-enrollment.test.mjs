import assert from 'node:assert/strict';
import test from 'node:test';
import { readEnrollment } from '../dist/password-enrollment.js';

test('Cloud enrollment retains exactly the workspace returned by the Space flow', () => {
  const origin = 'https://cloud.example';
  const input = { origin, instanceId: 'cloud', deviceKid: 'device', kind: 'cloud', deviceKeys: {} };
  const key = Buffer.alloc(32).toString('base64');
  const team = { uuid: crypto.randomUUID(), name: 'Team workspace', role: 'member' };
  const data = { base_url: origin, instance_uuid: input.instanceId, device_kid: input.deviceKid,
    harness_id: crypto.randomUUID(), device_id: crypto.randomUUID(), kid: 'key', pub_x25519: key, pub_ed25519: key,
    expires_at: Math.floor(Date.now() / 1000) + 300, workspaces: [team] };
  const enrollment = readEnrollment(data, input, 'space');
  assert.equal(enrollment.binding.kind, 'cloud');
  assert.deepEqual(enrollment.workspaces, [team]);
  assert.throws(() => readEnrollment({ ...data, workspaces: [team, { ...team, uuid: crypto.randomUUID() }] }, input, 'space'),
    /invalid_enrollment_response/);
  assert.throws(() => readEnrollment(data, input, 'local'), /invalid_enrollment_response/);
});
