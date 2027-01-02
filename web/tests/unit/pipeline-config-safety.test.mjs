import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';
import ts from 'typescript';

const source = readFileSync(
  'src/app/home/pipelines/pipeline-config-safety.ts',
  'utf8',
);
const context = { exports: {} };
vm.runInNewContext(
  ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS },
  }).outputText,
  context,
);
const { isCurrentPipelineConfig } = context.exports;
test('deprecation is limited to the three official coding Runner IDs', () => {
  const { isDeprecatedCodingRunner } = context.exports;
  for (const name of ['CodexAgent', 'ClaudeCodeAgent', 'ACPAgentRunner']) {
    assert.equal(
      isDeprecatedCodingRunner(`plugin:langbot-team/${name}/default`),
      true,
    );
  }
  for (const id of [
    'plugin:langbot-team/LocalAgent/default',
    'plugin:other/CodexAgent/default',
    'plugin:langbot-team/CodexAgent/custom',
    'runtime:desk/codex',
    'runtime:desk/claude-code',
    '',
  ]) {
    assert.equal(isDeprecatedCodingRunner(id), false);
  }
});

const plugin = 'plugin:langbot-team/LocalAgent/default';

test('canonical current empty runner remains editable', () => {
  const config = JSON.parse(
    readFileSync(
      '../src/langbot/templates/default-pipeline-config.json',
      'utf8',
    ),
  );
  assert.equal(isCurrentPipelineConfig(config), true);
});

test('configured current binding remains editable', () => {
  assert.equal(
    isCurrentPipelineConfig({
      ai: { runner: { id: plugin }, runner_config: {} },
    }),
    true,
  );
});

for (const [name, ai] of Object.entries({
  legacy: { runner: { runner: 'local-agent' } },
  mixedSelector: { runner: { id: plugin, runner: 'local-agent' } },
  mixedLegacySection: {
    runner: { id: plugin },
    runner_config: {},
    'local-agent': {},
  },
  emptyMixedLegacySection: {
    runner: { id: '' },
    runner_config: {},
    'dify-service-api': {},
  },
  emptyMissingContainer: { runner: { id: '' } },
  emptyMalformedContainer: { runner: { id: '' }, runner_config: [] },
  emptyAmbiguousContainer: {
    runner: { id: '' },
    runner_config: { orphan: {} },
  },
  emptyAmbiguousSelector: {
    runner: { id: '', legacy: 'local-agent' },
    runner_config: {},
  },
  missingId: { runner: {}, runner_config: {} },
  nonPlugin: { runner: { id: 'local-agent' }, runner_config: {} },
})) {
  test(`${name} does not hydrate current editor defaults`, () => {
    assert.equal(isCurrentPipelineConfig({ ai }), false);
  });
}

const runtimeId = 'runtime:developer.laptop-01/codex';
test('connected and offline runtime bindings keep their literal configuration key', () => {
  const config = {
    ai: {
      runner: { id: runtimeId, 'expire-time': 0, 'group-context': 'group' },
      runner_config: {
        [runtimeId]: { 'reuse-session': false, timeout: 90 },
        [plugin]: { 'enable-all-tools': false },
      },
    },
  };
  assert.equal(context.exports.isRuntimeRunnerId(runtimeId), true);
  assert.equal(isCurrentPipelineConfig(config), true);
  assert.equal(context.exports.isRuntimeRunnerId(plugin), false);
  for (const invalid of [
    'runtime:/codex',
    'runtime:node/',
    'runtime:node/codex/extra',
    'runtime:../codex',
    'runtime:node/-invalid',
    'runtime:node/codex ',
    'runtime:node/' + 'x'.repeat(64),
  ]) {
    assert.equal(
      isCurrentPipelineConfig({
        ai: { runner: { id: invalid }, runner_config: { [invalid]: {} } },
      }),
      false,
      invalid,
    );
  }
});

test('a runtime selection cannot hydrate a missing binding or launch fields in the selector', () => {
  for (const runner_config of [{}, { [runtimeId]: [] }, { [plugin]: {} }]) {
    assert.equal(
      isCurrentPipelineConfig({
        ai: { runner: { id: runtimeId }, runner_config },
      }),
      false,
    );
  }
  assert.equal(
    isCurrentPipelineConfig({
      ai: {
        runner: { id: runtimeId, command: 'other' },
        runner_config: { [runtimeId]: {} },
      },
    }),
    false,
  );
});

test('only plugins can be defaults even if a machine has the LocalAgent name', () => {
  const { defaultPluginRunner } = context.exports;
  const fake = { name: 'runtime:LocalAgent/codex' };
  const first = { name: 'runtime:laptop/opencode' };
  const other = { name: 'plugin:other/Dify/default' };
  assert.equal(defaultPluginRunner([first, fake]), '');
  assert.equal(defaultPluginRunner([first, fake, other]), other.name);
  assert.equal(defaultPluginRunner([fake, other, { name: plugin }]), plugin);
});
