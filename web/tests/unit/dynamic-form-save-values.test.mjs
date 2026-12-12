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
