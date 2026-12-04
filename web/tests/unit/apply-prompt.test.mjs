import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import ts from 'typescript';
import { fileURLToPath } from 'node:url';

const currentDirectory = path.dirname(fileURLToPath(import.meta.url));
const sourcePath = path.resolve(
  currentDirectory,
  '../../src/app/home/components/space-share/apply-prompt.ts',
);

function load() {
  const compiled = ts.transpileModule(fs.readFileSync(sourcePath, 'utf8'), {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2020,
    },
  }).outputText;
  const mod = { exports: {} };
  new Function('require', 'module', 'exports', compiled)(
    (name) => {
      throw new Error(`Unexpected runtime import: ${name}`);
    },
    mod,
    mod.exports,
  );
  return mod.exports;
}

const { mergePromptMessages, parsePromptRef, promptFieldNames } = load();
const incoming = [
  { role: 'system', content: 'You are Whale.' },
  { role: 'user', content: 'hi' },
];

test('replace overwrites the current prompt', () => {
  assert.deepEqual(
    mergePromptMessages(
      [{ role: 'system', content: 'old' }],
      incoming,
      'replace',
    ),
    incoming,
  );
});

test('append extends the system prompt and adds few-shot turns', () => {
  const current = [
    { role: 'system', content: 'old' },
    { role: 'assistant', content: 'ok' },
  ];
  assert.deepEqual(mergePromptMessages(current, incoming, 'append'), [
    { role: 'system', content: 'old\n\nYou are Whale.' },
    { role: 'assistant', content: 'ok' },
    { role: 'user', content: 'hi' },
  ]);
});

test('append to an empty prompt replaces it', () => {
  assert.deepEqual(
    mergePromptMessages(
      [{ role: 'system', content: '  ' }],
      incoming,
      'append',
    ),
    incoming,
  );
  assert.deepEqual(
    mergePromptMessages(undefined, incoming, 'append'),
    incoming,
  );
});

test('parsePromptRef accepts author/name only', () => {
  assert.deepEqual(parsePromptRef('RockChinQ/whale-girl'), {
    author: 'RockChinQ',
    name: 'whale-girl',
  });
  assert.equal(parsePromptRef(null), null);
  assert.equal(parsePromptRef('only-one'), null);
  assert.equal(parsePromptRef('a/b/c'), null);
  assert.equal(parsePromptRef('../x/y'), null);
  assert.equal(parsePromptRef('a/<script>'), null);
});

test('promptFieldNames finds prompt-editor fields', () => {
  assert.deepEqual(
    promptFieldNames({
      name: 'r',
      label: {},
      config: [
        { name: 'model', type: 'model-fallback-selector' },
        { name: 'prompt', type: 'prompt-editor' },
      ],
    }),
    ['prompt'],
  );
  assert.deepEqual(promptFieldNames(null), []);
});
