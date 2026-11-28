import assert from 'node:assert/strict';
import test from 'node:test';
import { discoverInstance } from '../dist/instance-discovery.js';

test('discovers only the requested HTTPS origin without credentials or redirects', async () => {
  const signal = new AbortController().signal;
  const data = { kind: 'self', instance_uuid: 'instance', base_url: 'https://local.example:5300/', protocol: 'HTS1',
    capabilities: { direct_password_enrollment: true } };
  const result = await discoverInstance(data.base_url, signal, async (url, options) => {
    assert.equal(url, 'https://local.example:5300/api/v1/harness/instance');
    assert.equal(options.credentials, 'omit');
    assert.equal(options.redirect, 'error');
    assert.equal(options.signal, signal);
    return Response.json({ code: 0, data });
  });
  assert.deepEqual(result, { instanceId: 'instance', origin: 'https://local.example:5300', kind: 'self', password: true, space: false });
  await assert.rejects(discoverInstance(data.base_url, signal,
    async () => Response.json({ code: 0, data: { ...data, base_url: 'https://wrong.example' } })), /instance_discovery_failed/);
  for (const invalid of ['http://local.example', 'https://u:p@local.example', 'https://local.example/register#token']) {
    await assert.rejects(discoverInstance(invalid, signal, () => assert.fail('invalid URL must not be contacted')),
      /invalid_instance_url/);
  }
});

test('a Cloud instance cannot enable password sign-in through metadata', async () => {
  const origin = 'https://cloud.example';
  const result = await discoverInstance(origin, new AbortController().signal, async () => Response.json({ code: 0, data: {
    kind: 'cloud', instance_uuid: 'cloud', base_url: origin, protocol: 'HTS1',
    capabilities: { direct_password_enrollment: true, space_authorization: true },
  } }));
  assert.equal(result.kind, 'cloud');
  assert.equal(result.password, false);
  assert.equal(result.space, true);
});
