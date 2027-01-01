import assert from 'node:assert/strict';
import test from 'node:test';
import { loadMarketplace } from './marketplace-client.mjs';

const modulePath =
  'knowledge/components/kb-form/knowledge-engine-marketplace.ts';
const plugin = {
  author: 'qa',
  name: 'engine',
  label: { en_US: 'QA Engine' },
  components: { KnowledgeEngine: 1 },
  latest_version: '2.0.0',
};
const engine = { plugin_id: 'qa/engine', name: 'Registered QA Engine' };
const scope = 'kb:new';

test('catalog filters all pages by component and ranks engines alongside installed IDs', async (t) => {
  const pages = [
    { ...plugin, install_count: 5 },
    {
      ...plugin,
      name: 'runner',
      components: { Runner: 1 },
      install_count: 999,
    },
    { ...plugin, name: 'popular', install_count: 20 },
  ];
  const searches = [];
  const { api } = loadMarketplace(t, modulePath, (route, body) => {
    if (route === 'GET /api/v1/plugins') {
      return {
        plugins: [
          {
            manifest: {
              manifest: { metadata: { author: 'qa', name: 'existing' } },
            },
          },
        ],
      };
    }
    assert.equal(route, 'POST /api/v1/marketplace/extensions/search');
    searches.push(body);
    return { total: 201, extensions: [pages[body.page - 1]] };
  });
  const result = await api.loadKnowledgeEngineCatalog();
  assert.deepEqual(searches.map(({ page }) => page).sort(), [1, 2, 3]);
  for (const search of searches) {
    assert.equal(search.type_filter, 'plugin');
    assert.equal(search.component_filter, 'KnowledgeEngine');
  }
  assert.deepEqual(
    result.marketplaceEngines.map((value) => value.name),
    ['popular', 'engine'],
  );
  assert.deepEqual(result.installedPluginIds, ['qa/existing']);
});

function storage() {
  const values = new Map();
  return {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  };
}

function setup(t) {
  for (const [name, value] of Object.entries({
    window: new EventTarget(),
    localStorage: storage(),
    sessionStorage: storage(),
  })) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { configurable: true, value });
    t.after(() => {
      if (previous) Object.defineProperty(globalThis, name, previous);
      else delete globalThis[name];
    });
  }

  let now = 0;
  t.mock.method(Date, 'now', () => now);
  t.mock.method(globalThis, 'setTimeout', (callback, ms) => {
    now += ms;
    queueMicrotask(callback);
  });

  const state = {
    getRuntime: () => ({ done: true }),
    polls: 0,
    getEngines: () => [engine],
    installs: [],
    registrations: 0,
  };
  const { api, setWorkspace } = loadMarketplace(
    t,
    modulePath,
    (route, body) => {
      switch (route) {
        case 'POST /api/v1/plugins/install/marketplace':
          state.installs.push(body);
          return { task_id: 42 };
        case 'GET /api/v1/system/tasks/42':
          state.polls++;
          return { runtime: state.getRuntime() };
        case 'GET /api/v1/knowledge/engines':
          state.registrations++;
          return { engines: state.getEngines() };
        default:
          throw new Error(route);
      }
    },
  );
  setWorkspace('alpha');
  return { api, state, setWorkspace };
}

test('an install persists before polling and waits for the requested engine to register', async (t) => {
  const { api, state } = setup(t);
  state.getRuntime = () => ({ done: state.polls > 1 });
  state.getEngines = () => {
    assert.ok(
      state.getRuntime().done,
      'only check registration after installation',
    );
    return state.registrations === 1 ? [{ plugin_id: 'qa/other' }] : [engine];
  };
  let created;
  const installed = await api.installMarketplaceKnowledgeEngine(plugin, {
    scope,
    onTaskCreated(id) {
      created = id;
      assert.equal(state.polls, 0);
      assert.equal(api.readPendingKnowledgeEngineInstall(scope).taskId, id);
    },
  });
  assert.equal(created, 42);
  assert.deepEqual(installed, engine);
  assert.deepEqual(state.installs, [
    {
      plugin_author: 'qa',
      plugin_name: 'engine',
      plugin_version: '2.0.0',
      auto_confirm_permissions: true,
    },
  ]);
  assert.equal(api.readPendingKnowledgeEngineInstall(scope), null);
});

test('a timed-out install resumes only in the original workspace and form without reinstalling', async (t) => {
  const { api, state, setWorkspace } = setup(t);
  state.getRuntime = () => ({ done: false });
  await assert.rejects(
    api.installMarketplaceKnowledgeEngine(plugin, { scope }),
    (error) => error.code === 'install-timeout',
  );
  assert.equal(state.registrations, 0);
  assert.equal(api.readPendingKnowledgeEngineInstall(scope).taskId, 42);
  state.getRuntime = () => ({ done: true });
  const polls = state.polls;
  setWorkspace('beta');
  assert.equal(await api.resumePendingKnowledgeEngineInstall(scope), null);
  setWorkspace('alpha');
  assert.equal(await api.resumePendingKnowledgeEngineInstall('kb:other'), null);
  assert.equal(state.polls, polls, 'a different scope must not query the task');
  assert.deepEqual(
    await api.resumePendingKnowledgeEngineInstall(scope),
    engine,
  );
  assert.equal(state.installs.length, 1);
  assert.equal(api.readPendingKnowledgeEngineInstall(scope), null);
});

test('failed tasks clear their intent and never query component registration', async (t) => {
  const { api, state } = setup(t);
  state.getRuntime = () => ({ done: true, exception: 'Package invalid' });
  await assert.rejects(
    api.installMarketplaceKnowledgeEngine(plugin, { scope }),
    /Package invalid/,
  );
  assert.equal(state.registrations, 0);
  assert.equal(api.readPendingKnowledgeEngineInstall(scope), null);
});

test('missing registration clears the completed install', async (t) => {
  const { api, state } = setup(t);
  state.getEngines = () => [];
  await assert.rejects(
    api.installMarketplaceKnowledgeEngine(plugin, { scope }),
    (error) => error.code === 'registration-timeout',
  );
  assert.equal(api.readPendingKnowledgeEngineInstall(scope), null);
});

test('a plugin without a version never starts an install task', async (t) => {
  const { api, state } = setup(t);
  await assert.rejects(
    api.installMarketplaceKnowledgeEngine(
      { ...plugin, latest_version: '' },
      { scope },
    ),
    (error) => error.code === 'version-unavailable',
  );
  assert.deepEqual(state.installs, []);
});
