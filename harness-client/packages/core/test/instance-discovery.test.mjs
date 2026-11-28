import assert from 'node:assert/strict';
import test from 'node:test';
import { discoverInstance } from '../dist/instance-discovery.js';

test('discovers only the requested HTTPS origin without credentials or redirects', async () => {
  const signal = new AbortController().signal;
  const data = { instance_uuid: 'instance', base_url: 'https://local.example:5300/', protocol: 'HTS1',
    capabilities: { direct_password_enrollment: true } };
  const result = await discoverInstance(data.base_url, signal, async (url, options) => {
    assert.equal(url, 'https://local.example:5300/api/v1/harness/instance');
    assert.equal(options.credentials, 'omit');
    assert.equal(options.redirect, 'error');
    assert.equal(options.signal, signal);
    return Response.json({ code: 0, data });
  });
  assert.deepEqual(result, { instanceId: 'instance', origin: 'https://local.example:5300', password: true, space: false });
  await assert.rejects(discoverInstance(data.base_url, signal,
    async () => Response.json({ code: 0, data: { ...data, base_url: 'https://wrong.example' } })), /instance_discovery_failed/);
  for (const invalid of ['http://local.example', 'https://u:p@local.example', 'https://local.example/register#token']) {
    await assert.rejects(discoverInstance(invalid, signal, () => assert.fail('invalid URL must not be contacted')),
      /invalid_instance_url/);
  }
});
