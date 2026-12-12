import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import ts from 'typescript';
import { fileURLToPath } from 'node:url';

const currentDirectory = path.dirname(fileURLToPath(import.meta.url));
const sourcePath = path.resolve(
  currentDirectory,
  '../../src/app/home/components/dynamic-form/DynamicFormSaveValues.ts',
);

function loadNormalizer() {
  const source = fs.readFileSync(sourcePath, 'utf8');
  const compiled = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS },
  }).outputText;
  const loadedModule = { exports: {} };
  new Function('require', 'module', 'exports', compiled)(
    () => {
      throw new Error('DynamicFormSaveValues must not have runtime imports');
    },
    loadedModule,
    loadedModule.exports,
  );
  return loadedModule.exports;
}

test('normalizes only single-line text fields in a dynamic form save snapshot', () => {
  const { normalizeDynamicFormValuesForSave } = loadNormalizer();
  const specs = [
    { name: 'single-line', type: 'string', default: '' },
    { name: 'multiline', type: 'text', default: '' },
    { name: 'string-list', type: 'array[string]', default: [] },
    { name: 'count', type: 'integer', default: 0 },
    {
      name: 'model',
      type: 'model-fallback-selector',
      default: { primary: '', fallbacks: [], reasoning: {} },
    },
  ];
  const values = {
    'single-line': '\t  hello  world \n',
    multiline: '  keep multiline whitespace  \n',
    'string-list': ['  first  ', ' second '],
    count: 3,
    model: {
      primary: 'primary-model',
      fallbacks: ['fallback-model'],
      reasoning: {
        'primary-model': 'high',
        'fallback-model': 'provider_default',
        'removed-model': 'medium',
      },
    },
  };

  assert.deepEqual(normalizeDynamicFormValuesForSave(specs, values), {
    'single-line': 'hello  world',
    multiline: '  keep multiline whitespace  \n',
    'string-list': ['  first  ', ' second '],
    count: 3,
    model: {
      primary: 'primary-model',
      fallbacks: ['fallback-model'],
      reasoning: {
        'primary-model': 'high',
        'fallback-model': 'provider_default',
      },
    },
  });
});

test('coerces manifest int/bool aliases and already-string values on save', () => {
  const { normalizeDynamicFormValuesForSave, normalizeDynamicFormFieldValue } =
    loadNormalizer();
  const specs = [
    { name: 'max_messages', type: 'int', default: 500 },
    { name: 'threshold', type: 'integer', default: 200 },
    { name: 'temperature', type: 'float', default: 0.2 },
    { name: 'ratio', type: 'number', default: 1 },
    { name: 'auto_summary_enabled', type: 'bool', default: false },
    { name: 'notify', type: 'boolean', default: false },
    { name: 'language', type: 'select', default: 'zh_Hans' },
  ];

  assert.deepEqual(
    normalizeDynamicFormValuesForSave(specs, {
      max_messages: '500',
      threshold: ' 200 ',
      temperature: '0.2',
      ratio: '1.5',
      auto_summary_enabled: 'false',
      notify: 'TRUE',
      language: 'zh_Hans',
    }),
    {
      max_messages: 500,
      threshold: 200,
      temperature: 0.2,
      ratio: 1.5,
      auto_summary_enabled: false,
      notify: true,
      language: 'zh_Hans',
    },
  );

  assert.equal(
    normalizeDynamicFormFieldValue(
      { name: 'max_messages', type: 'int', default: 500 },
      '500',
    ),
    500,
  );
  assert.equal(
    normalizeDynamicFormFieldValue(
      { name: 'auto_summary_enabled', type: 'bool', default: false },
      'false',
    ),
    false,
  );
  assert.equal(
    normalizeDynamicFormFieldValue(
      { name: 'auto_summary_enabled', type: 'bool', default: false },
      'true',
    ),
    true,
  );
  assert.equal(
    normalizeDynamicFormFieldValue(
      { name: 'enabled', type: 'boolean', default: undefined },
      'true',
    ),
    true,
  );
});

test('keeps non-finite, fractional, and non-scalar config values unchanged', () => {
  const { normalizeDynamicFormValuesForSave, normalizeDynamicFormFieldValue } =
    loadNormalizer();
  const specs = [
    { name: 'timeout_seconds', type: 'float', default: 1 },
    { name: 'max_messages', type: 'int', default: 500 },
    { name: 'auto_summary_enabled', type: 'bool', default: false },
    { name: 'whole', type: 'integer', default: 1 },
    { name: 'plus', type: 'int', default: 0 },
  ];

  assert.deepEqual(
    normalizeDynamicFormValuesForSave(specs, {
      timeout_seconds: 'NaN',
      max_messages: 0.5,
      auto_summary_enabled: ['false'],
      whole: '3.0',
      plus: '+1',
    }),
    {
      timeout_seconds: 'NaN',
      max_messages: 0.5,
      auto_summary_enabled: ['false'],
      whole: 3,
      plus: 1,
    },
  );

  const kept = normalizeDynamicFormValuesForSave(
    [
      { name: 'timeout_seconds', type: 'number', default: 1 },
      { name: 'max_messages', type: 'int', default: 500 },
      { name: 'also', type: 'integer', default: 1 },
      { name: 'enabled', type: 'boolean', default: false },
      { name: 'flag', type: 'bool', default: false },
    ],
    {
      timeout_seconds: '1e400',
      max_messages: '0.5',
      also: '1.5',
      enabled: 'yes',
      flag: '0',
    },
  );
  assert.equal(kept.timeout_seconds, '1e400');
  assert.equal(kept.max_messages, '0.5');
  assert.equal(kept.also, '1.5');
  assert.equal(kept.enabled, 'yes');
  assert.equal(kept.flag, '0');

  assert.equal(
    normalizeDynamicFormFieldValue(
      { name: 'max_messages', type: 'int', default: 500 },
      0.5,
    ),
    0.5,
  );
  assert.equal(
    normalizeDynamicFormFieldValue(
      { name: 'timeout_seconds', type: 'float', default: 1 },
      'inf',
    ),
    'inf',
  );
  assert.equal(
    normalizeDynamicFormFieldValue(
      { name: 'timeout_seconds', type: 'number', default: 1 },
      Number.NaN,
    ),
    Number.NaN,
  );
  assert.deepEqual(
    normalizeDynamicFormFieldValue(
      { name: 'auto_summary_enabled', type: 'bool', default: false },
      ['false'],
    ),
    ['false'],
  );
  assert.equal(
    normalizeDynamicFormFieldValue(
      { name: 'enabled', type: 'boolean', default: undefined },
      undefined,
    ),
    false,
  );
  assert.equal(
    normalizeDynamicFormValuesForSave(
      [{ name: 'limit', type: 'int', default: 1 }],
      { limit: '1_000' },
    ).limit,
    '1_000',
  );
});

test('normalizes missing dynamic form defaults into controlled values', () => {
  const { normalizeDynamicFormFieldValue } = loadNormalizer();

  assert.equal(
    normalizeDynamicFormFieldValue(
      { name: 'api-key', type: 'string', default: undefined },
      undefined,
    ),
    '',
  );
  assert.equal(
    normalizeDynamicFormFieldValue(
      { name: 'enabled', type: 'boolean', default: undefined },
      undefined,
    ),
    false,
  );
  assert.deepEqual(
    normalizeDynamicFormFieldValue(
      { name: 'items', type: 'array[string]', default: undefined },
      undefined,
    ),
    [],
  );
});
