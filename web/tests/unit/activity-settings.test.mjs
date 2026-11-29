import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import ts from 'typescript';
const source = fs.readFileSync(
  new URL(
    '../../src/app/home/pipelines/components/pipeline-form/activity-settings.ts',
    import.meta.url,
  ),
  'utf8',
);
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS },
}).outputText;
const module = { exports: {} };
new Function('module', 'exports', compiled)(module, module.exports);
const { activitySettings, toggleActivity } = module.exports;

test('opening old Chat config does not persist defaults', () => {
  const original = {
    'track-function-calls': true,
    'tool-call-hint': 'Literal {tools}',
  };
  assert.equal(activitySettings(original)['activity-enabled'], false);
  assert.deepEqual(original, {
    'track-function-calls': true,
    'tool-call-hint': 'Literal {tools}',
  });
});
test('master switch enables both categories and preserves custom settings', () => {
  const original = {
    'activity-show-source': true,
    'remove-think': true,
    'tool-call-hint': 'Use {tools}',
    unknown: 'keep',
  };
  const enabled = toggleActivity(original, 'activity-enabled', true);
  assert.equal(enabled['activity-knowledge'], true);
  assert.equal(enabled['activity-tool'], true);
  const disabled = toggleActivity(enabled, 'activity-enabled', false);
  assert.equal(disabled['activity-enabled'], false);
  assert.equal(disabled['activity-knowledge'], false);
  assert.equal(disabled['activity-tool'], false);
  for (const key of Object.keys(original))
    assert.equal(disabled[key], original[key]);
});
test('last disabled category closes the master; re-enabling restores both', () => {
  let values = toggleActivity({}, 'activity-enabled', true);
  values = toggleActivity(values, 'activity-knowledge', false);
  assert.equal(values['activity-enabled'], true);
  values = toggleActivity(values, 'activity-tool', false);
  assert.equal(values['activity-enabled'], false);
  values = toggleActivity(values, 'activity-enabled', true);
  assert.equal(values['activity-knowledge'], true);
  assert.equal(values['activity-tool'], true);
});
