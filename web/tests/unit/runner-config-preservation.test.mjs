import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import ts from 'typescript';
function load(relative) {
  const source = fs.readFileSync(new URL(relative, import.meta.url), 'utf8');
  const compiled = ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
    },
  }).outputText;
  const module = { exports: {} };
  new Function('module', 'exports', compiled)(module, module.exports);
  return module.exports;
}
const helper =
  '../../src/app/home/pipelines/components/pipeline-form/RunnerConfigPreservation.ts';
test('mount emission is not a persisted edit', () => {
  const { preserveRunnerConfig } = load(helper);
  const raw = {
    'api-key': '  secret  ',
    'agent-id': null,
    'enable-all-tools': false,
  };
  assert.deepEqual(
    preserveRunnerConfig(raw, undefined, {
      'api-key': 'secret',
      'agent-id': '',
      mode: 'chat',
    }),
    raw,
  );
});
test('unrelated edits preserve hidden Host policy, absent/null and credentials', () => {
  const { preserveRunnerConfig } = load(helper);
  const raw = {
    'api-key': '  secret  ',
    'agent-id': null,
    'enable-all-tools': false,
    tools: ['one'],
    'knowledge-bases': ['kb'],
    'mcp-resources': [{ uri: 'private' }],
    'mcp-resource-agent-read-enabled': false,
  };
  const first = {
    'api-key': 'secret',
    'agent-id': '',
    mode: 'chat',
    absent: 'default',
  };
  assert.deepEqual(
    preserveRunnerConfig(raw, first, { ...first, mode: 'agent' }),
    { ...raw, mode: 'agent' },
  );
});
test('intentional edits, removals and nested edits win without normalizing untouched siblings', () => {
  const { preserveRunnerConfig } = load(helper);
  const raw = {
    'api-key': '  secret  ',
    model: {
      primary: 'one',
      fallbacks: ['two'],
      reasoning: { one: 'provider_default', two: 'high' },
    },
  };
  const first = { 'api-key': 'secret', model: raw.model };
  assert.deepEqual(
    preserveRunnerConfig(raw, first, {
      'api-key': 'new',
      model: {
        primary: 'one',
        fallbacks: [],
        reasoning: { one: 'provider_default' },
      },
    }),
    {
      'api-key': 'new',
      model: {
        primary: 'one',
        fallbacks: [],
        reasoning: { one: 'provider_default' },
      },
    },
  );
});
test('save normalization preserves explicit selected per-model provider_default', () => {
  const { normalizeDynamicFormValuesForSave } = load(
    '../../src/app/home/components/dynamic-form/DynamicFormSaveValues.ts',
  );
  const value = {
    primary: 'one',
    fallbacks: ['two'],
    reasoning: { one: 'provider_default', two: 'high', removed: 'high' },
  };
  assert.deepEqual(
    normalizeDynamicFormValuesForSave(
      [{ name: 'model', type: 'model-fallback-selector' }],
      { model: value },
    ).model.reasoning,
    { one: 'provider_default', two: 'high' },
  );
});

test('successive form edits preserve prior saves and hidden nested values', () => {
  const { preserveRunnerConfig } = load(helper);
  const persisted = {
    model: { primary: 'one', hiddenOption: 'keep' },
    retries: null,
  };
  const first = { model: { primary: 'one' }, retries: 0 };
  const second = { ...first, model: { primary: 'two' } };
  const third = { ...second, retries: 2 };

  const afterModelEdit = preserveRunnerConfig(persisted, first, second);
  assert.deepEqual(afterModelEdit, {
    model: { primary: 'two', hiddenOption: 'keep' },
    retries: null,
  });
  assert.deepEqual(preserveRunnerConfig(afterModelEdit, second, third), {
    model: { primary: 'two', hiddenOption: 'keep' },
    retries: 2,
  });
  assert.deepEqual(persisted, {
    model: { primary: 'one', hiddenOption: 'keep' },
    retries: null,
  });
});

test('runtime parameters round-trip by Runner ID and metadata alone', () => {
  const { preserveRunnerConfig } = load(helper);
  const { normalizeDynamicFormValuesForSave } = load(
    '../../src/app/home/components/dynamic-form/DynamicFormSaveValues.ts',
  );
  const { withNewChatRunnerDefaults } = load(
    '../../src/app/home/pipelines/new-chat-runner-defaults.ts',
  );
  const runtime = 'runtime:dev.mac/opencode';
  const plugin = 'plugin:team/Runner/default';
  const schema = [
    { name: 'session-prompt', type: 'prompt-editor', default: [] },
    {
      name: 'knowledge-bases',
      type: 'knowledge-base-multi-selector',
      default: [],
    },
    { name: 'timeout', type: 'integer', default: 600 },
    { name: 'reuse-session', type: 'boolean', default: true },
    { name: 'mcp-servers-json', type: 'string', default: '[]' },
  ];
  const initial = withNewChatRunnerDefaults(
    normalizeDynamicFormValuesForSave(schema, {}),
    schema,
  );
  const edits = {
    'session-prompt': [{ role: 'system', content: 'Keep the context' }],
    'knowledge-bases': ['docs'],
    'reuse-session': 'false',
    timeout: '90',
    'mcp-servers-json':
      '[{"name":"docs","type":"http","url":"https://example.test/mcp"}]',
  };
  const saved = normalizeDynamicFormValuesForSave(schema, {
    ...edits,
    command: 'ignored',
    args: ['ignored'],
  });
  const configs = {
    [plugin]: { 'enable-all-tools': false },
    [runtime]: preserveRunnerConfig(initial, initial, saved),
  };
  const restored = JSON.parse(JSON.stringify(configs));
  assert.deepEqual(restored[runtime], {
    ...edits,
    'reuse-session': false,
    timeout: 90,
  });
  assert.deepEqual(restored[plugin], { 'enable-all-tools': false });
  assert.equal(Object.hasOwn(restored[runtime], 'remove-think'), false);
  assert.deepEqual(
    preserveRunnerConfig(restored[runtime], undefined, initial),
    restored[runtime],
  );
});
