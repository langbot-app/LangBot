import assert from 'node:assert/strict';
import test from 'node:test';
import { loadTs } from './load-ts.mjs';

const { modelEfforts, changeModel, runtimeValues } = loadTs(
  new URL(
    '../../src/app/home/runtimes/runtimeModelOptions.ts',
    import.meta.url,
  ),
);

const catalog = {
  providers: ['local'],
  models: [
    { id: 'chat', efforts: [] },
    { id: 'reason', efforts: ['high'] },
    { id: 'dynamic' },
    { id: 'local/code', provider: 'local' },
  ],
  efforts: ['low', 'medium'],
};

test('explicit model efforts override program defaults, including an empty list', () => {
  assert.deepEqual(modelEfforts(catalog, 'chat'), []);
  assert.deepEqual(modelEfforts(catalog, 'reason'), ['high']);
  assert.deepEqual(modelEfforts(catalog, 'dynamic'), ['low', 'medium']);
  assert.deepEqual(modelEfforts(catalog, 'missing'), []);
  assert.deepEqual(modelEfforts(catalog), ['low', 'medium']);
});

test('a model switch never reuses an unsupported effort and OpenCode clears its provider with its model', () => {
  const saved = { provider: 'personal', model: 'other', effort: 'high' };
  assert.deepEqual(changeModel(catalog, saved, 'reason', false), {
    ...saved,
    model: 'reason',
  });
  assert.deepEqual(changeModel(catalog, saved, 'chat', false), {
    provider: 'personal',
    model: 'chat',
  });
  assert.deepEqual(changeModel(catalog, saved, '', false), {
    provider: 'personal',
  });
  assert.deepEqual(changeModel(catalog, saved, 'local/code', true), {
    provider: 'local',
    model: 'local/code',
  });
  assert.deepEqual(changeModel(catalog, saved, '', true), {});
});

test('runtime readings are per-field and never pin a selection or guess from choices', () => {
  const choice = {};
  const report = {
    ...catalog,
    current_model: 'resolved',
    current_effort: 'low',
  };
  assert.deepEqual(runtimeValues(choice, report), {
    model: 'resolved',
    effort: 'low',
  });
  assert.deepEqual(choice, {});
  assert.deepEqual(runtimeValues(choice, catalog), {
    model: undefined,
    effort: undefined,
  });
  assert.deepEqual(runtimeValues({ model: 'chat' }, report), {
    model: 'chat',
    effort: undefined,
  });
  assert.deepEqual(runtimeValues({ effort: 'high' }, report), {
    model: 'resolved',
    effort: 'high',
  });
  assert.deepEqual(
    runtimeValues({ model: '__kimi_env_model__', effort: 'default' }, report),
    { model: 'resolved', effort: 'low' },
  );
  assert.deepEqual(
    runtimeValues({ model: '__kimi_env_model__', effort: 'default' }),
    { model: undefined, effort: undefined },
  );
});
