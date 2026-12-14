import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import ts from 'typescript';

const source = fs.readFileSync(
  new URL('../../src/app/home/plugin-pages/page-view.ts', import.meta.url),
  'utf8',
);
const module = {};
new Function(
  'exports',
  ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS },
  }).outputText,
)(module);
const { updatePluginPageView } = module;

test('bookmark only updates the view and preserves plugin selection', () => {
  const current = new URLSearchParams('id=author/plugin/page&lang=zh');
  const next = updatePluginPageView(current, 'card-302-step-1');
  assert.equal(next.get('id'), 'author/plugin/page');
  assert.equal(next.get('lang'), 'zh');
  assert.equal(next.get('view'), 'card-302-step-1');
  assert.equal(current.has('view'), false);
  assert.equal(updatePluginPageView(next, 'card-302-step-1'), null);
  assert.equal(updatePluginPageView(next, '').toString(), current.toString());
});

test('rejects URLs, extra parameters and invalid view values', () => {
  for (const value of [
    'https://example.com',
    '?id=another',
    '../page',
    'foo&admin=1',
    'x'.repeat(91),
    null,
    1,
    {},
  ]) {
    assert.equal(updatePluginPageView(new URLSearchParams(), value), null);
  }
});

const { pluginResourcePath, rememberPluginPage, pluginPageReturn } = module;
test('only open a named resource using native WebUI destinations', () => {
  const uuid = '27c73efb-17f7-470b-a62b-4e2b73ed2e4f';
  assert.equal(pluginResourcePath('agent', uuid), '/home/agents?id=' + uuid);
  assert.equal(
    pluginResourcePath('workflow', uuid),
    '/home/workflows?id=' + uuid,
  );
  assert.equal(pluginResourcePath('schedules'), '/home/schedules');
  assert.equal(
    pluginResourcePath('schedules', uuid),
    '/home/schedules?task=' + uuid,
  );
  for (const value of [
    'new',
    '../foo',
    'https://invalid.example',
    uuid + '&action=delete',
    uuid + '#fragment',
    {},
    123,
    null,
    [],
  ]) {
    for (const kind of ['agent', 'workflow', 'schedules'])
      assert.equal(pluginResourcePath(kind, value), null);
  }
  for (const kind of [
    '__proto__',
    'admin',
    'https://invalid.example',
    'schedule',
    '',
    {},
    null,
  ])
    assert.equal(pluginResourcePath(kind, uuid), null);
  assert.equal(pluginResourcePath('agent'), null);
});
test('return state is bounded and isolated by workspace, plugin Page and history entry', () => {
  const original = 'workspace-1/author/plugin/board/start';
  rememberPluginPage(original, 'filter');
  assert.equal(pluginPageReturn(original), 'filter');
  assert.equal(pluginPageReturn(original + '2'), undefined);
  rememberPluginPage(original, 'a'.repeat(2049));
  assert.equal(pluginPageReturn(original), undefined);
  rememberPluginPage(original, { text: 'wrong' });
  assert.equal(pluginPageReturn(original), undefined);
  for (let i = 0; i <= 32; i++) rememberPluginPage('entry' + i, 'state');
  assert.equal(pluginPageReturn('entry0'), undefined);
  assert.equal(pluginPageReturn('entry32'), 'state');
});
