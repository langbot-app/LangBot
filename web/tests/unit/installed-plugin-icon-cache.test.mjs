import assert from 'node:assert/strict';
import { resolveObjectURL } from 'node:buffer';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { loadTs } from './load-ts.mjs';

function setup(t) {
  const requests = [];
  let cleanup, workspace;
  const { useInstalledPluginIcon } = loadTs(
    new URL(
      '../../src/app/infra/hooks/useInstalledPluginIcon.ts',
      import.meta.url,
    ),
    {
      react: {
        useState: (value) => [value, () => {}],
        useEffect: (effect) => {
          cleanup = effect();
        },
      },
      '@/app/infra/http': {
        useCurrentWorkspace: () => ({ workspace: { uuid: workspace } }),
        backendClient: {
          getAuthenticatedPluginIconURL(author, name, uuid) {
            const request = Promise.withResolvers();
            requests.push({ ...request, author, name, uuid });
            return request.promise;
          },
        },
      },
    },
  );
  const revoke = t.mock.method(URL, 'revokeObjectURL');
  function mount({ uuid = 'alpha', version = '1', marketplaceURL } = {}) {
    workspace = uuid;
    const url = useInstalledPluginIcon('acme', 'demo', marketplaceURL, version);
    return { url, unmount: cleanup };
  }
  async function complete(index) {
    const url = URL.createObjectURL(new Blob(['icon']));
    requests[index].resolve(url);
    await setImmediate();
    return url;
  }
  return { mount, requests, complete, revoke };
}

for (const pending of [true, false]) {
  test(`subscribers share a ${pending ? 'pending' : 'loaded'} icon until the last unmount`, async (t) => {
    const { mount, requests, complete, revoke } = setup(t);
    const first = mount();
    assert.equal(first.url, null);
    const url = pending ? null : await complete(0);
    const second = mount();
    assert.equal(second.url, url);
    assert.equal(requests.length, 1);
    const shared = url ?? (await complete(0));
    first.unmount();
    assert.ok(resolveObjectURL(shared));
    second.unmount();
    assert.ok(
      !resolveObjectURL(shared),
      'the last unmount should release the icon',
    );
    assert.equal(revoke.mock.callCount(), 1);

    const next = mount();
    assert.equal(next.url, null);
    assert.equal(requests.length, 2);
    await complete(1);
    next.unmount();
  });
}

test('a failed fetch does not prevent retry or revoke unrelated URLs', async (t) => {
  const { mount, requests, complete, revoke } = setup(t);
  const first = mount();
  requests[0].reject(new Error('not found'));
  await setImmediate();
  const retry = mount();
  assert.equal(retry.url, null);
  assert.equal(requests.length, 2);
  first.unmount();
  assert.equal(revoke.mock.callCount(), 0);
  const url = await complete(1);
  assert.ok(resolveObjectURL(url));
  retry.unmount();
  assert.ok(!resolveObjectURL(url), 'the retry should release its icon');
});

test('a marketplace URL needs no authenticated request', (t) => {
  const { mount, requests } = setup(t);
  const marketplaceURL = 'https://space.langbot.app/icon';
  assert.equal(mount({ marketplaceURL }).url, marketplaceURL);
  assert.equal(requests.length, 0);
});

test('workspace and version changes isolate icons and release abandoned requests', async (t) => {
  const { mount, requests, complete } = setup(t);
  mount().unmount();
  const current = mount({ version: '2' });
  const other = mount({ uuid: 'beta', version: '2' });
  assert.deepEqual(
    requests.map(({ author, name, uuid }) => [author, name, uuid]),
    [
      ['acme', 'demo', 'alpha'],
      ['acme', 'demo', 'alpha'],
      ['acme', 'demo', 'beta'],
    ],
  );
  const alpha = await complete(1);
  const beta = await complete(2);
  const abandoned = await complete(0);
  assert.ok(!resolveObjectURL(abandoned), 'a late response should be released');
  assert.ok(resolveObjectURL(alpha));
  current.unmount();
  assert.ok(!resolveObjectURL(alpha), 'alpha should release its icon');
  assert.ok(resolveObjectURL(beta));
  other.unmount();
  assert.ok(!resolveObjectURL(beta), 'beta should release its icon');
});
