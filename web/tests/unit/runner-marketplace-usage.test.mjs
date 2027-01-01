import assert from 'node:assert/strict';
import test from 'node:test';
import { loadMarketplace } from './marketplace-client.mjs';

const runner = (name, runner_usages) => ({
  name,
  author: 'test',
  components: { Runner: 1 },
  runner_usages,
  install_count: 0,
  latest_version: '1',
});
const agent = runner('agent', ['agent']);
const event = runner('event', ['event']);
const both = runner('both', ['agent', 'event']);
const unknown = runner('unknown', undefined);
const unrelated = { ...both, name: 'other', components: { Tool: 1 } };
const modulePath = 'agents/runner-marketplace.ts';

test('paging and recommendations only show eligible agent runners', async (t) => {
  const searches = [];
  const { api } = loadMarketplace(t, modulePath, (route, body) => {
    switch (route) {
      case 'GET /api/v1/plugins':
        return { plugins: [] };
      case 'GET /api/v1/marketplace/recommendation-lists':
        return { lists: [{ plugins: [event, both, unrelated] }] };
      case 'POST /api/v1/marketplace/extensions/search':
        searches.push(body);
        return {
          extensions:
            body.page === 1 ? [agent, event] : [both, unknown, unrelated],
          total: 101,
        };
      default:
        throw new Error(route);
    }
  });
  const { marketplaceRunners } = await api.loadRunnerCatalog('agent');
  assert.deepEqual(
    marketplaceRunners.map((p) => p.name),
    ['both', 'agent'],
  );
  assert.deepEqual(searches.map((s) => s.page).sort(), [1, 2]);
  for (const search of searches) {
    assert.equal(search.runner_usage, 'agent');
    assert.equal(search.component_filter, 'Runner');
  }
});

test('legacy search retains event usage and rejects incomplete runner metadata', async (t) => {
  let fallback;
  const { cloud } = loadMarketplace(t, modulePath, (route, body) => {
    if (route === 'POST /api/v1/marketplace/extensions/search') {
      throw new Error('Legacy Space');
    }
    assert.equal(route, 'POST /api/v1/marketplace/plugins/search');
    fallback = body;
    const plugins = [agent, event, both, unknown, unrelated];
    return { plugins, total: plugins.length };
  });
  const { plugins } = await cloud.searchMarketplaceExtensions({
    page: 1,
    page_size: 100,
    type_filter: 'plugin',
    component_filter: 'Runner',
    runner_usage: 'event',
  });
  assert.equal(fallback.runner_usage, 'event');
  assert.deepEqual(
    plugins.map((p) => p.name),
    ['event', 'both'],
  );
});
