import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import ts from 'typescript';
import vm from 'node:vm';

function load(path, dependencies = {}) {
  const context = { exports: {}, require: (name) => dependencies[name] };
  vm.runInNewContext(
    ts.transpileModule(readFileSync('src/app/home/' + path, 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.CommonJS },
    }).outputText,
    context,
  );
  return context.exports;
}

const { singleChatId, hasMissingRunner } = load('bots/chat-readiness.ts', {
  '../pipelines/pipeline-config-safety': load(
    'pipelines/pipeline-config-safety.ts',
  ),
});
const route = {
  event_pattern: 'message.received',
  target_type: 'pipeline',
  target_uuid: 'shared',
  enabled: true,
};

test('only a unique message destination can be suggested for a test chat', () => {
  assert.equal(singleChatId(), undefined);
  assert.equal(singleChatId([route, route]), 'shared');
  assert.equal(singleChatId([{ ...route, enabled: false }]), undefined);
  for (const conflict of [
    { target_type: 'discard' },
    { target_type: 'workflow', event_pattern: 'message.*' },
    { target_type: 'agent', event_pattern: '*' },
    { target_uuid: 'another' },
    { target_uuid: '' },
  ]) {
    assert.equal(singleChatId([route, { ...route, ...conflict }]), undefined);
    assert.equal(
      singleChatId([route, { ...route, ...conflict, enabled: false }]),
      'shared',
    );
  }
  assert.equal(
    singleChatId([
      route,
      { ...route, event_pattern: 'member.joined', target_type: 'agent' },
    ]),
    'shared',
  );
});

test('only an explicit empty Chat runner is reported as missing', () => {
  const chat = {
    kind: 'pipeline',
    config: { ai: { runner: { id: '' }, runner_config: {} } },
  };
  assert.equal(hasMissingRunner(chat), true);
  assert.equal(hasMissingRunner({ ...chat, kind: 'agent' }), false);
  for (const config of [
    undefined,
    {},
    { ai: { runner: { id: '' } } },
    { ai: { runner: { id: '' }, runner_config: { legacy: {} } } },
    { ai: { runner: { id: 'plugin:demo/runner' }, runner_config: {} } },
  ])
    assert.equal(hasMissingRunner({ kind: 'pipeline', config }), false);
});
