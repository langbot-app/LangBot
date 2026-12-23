import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import ts from 'typescript';

function loadModule(url, dependencies = {}) {
  const compiled = ts.transpileModule(readFileSync(url, 'utf8'), {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
    },
  }).outputText;
  const loadedModule = { exports: {} };
  new Function('require', 'module', 'exports', compiled)(
    (name) => {
      if (Object.hasOwn(dependencies, name)) return dependencies[name];
      throw new Error(`Unexpected import ${name} from ${url}`);
    },
    loadedModule,
    loadedModule.exports,
  );
  return loadedModule.exports;
}

function loadParser() {
  const dynamicUrl = new URL(
    '../../src/app/infra/entities/form/dynamic.ts',
    import.meta.url,
  );
  const dynamic = loadModule(dynamicUrl, {
    '@/app/infra/entities/common': {},
  });
  const configUrl = new URL(
    '../../src/app/home/components/dynamic-form/DynamicFormItemConfig.ts',
    import.meta.url,
  );
  return loadModule(configUrl, {
    '@/app/infra/entities/form/dynamic': dynamic,
    '@/app/infra/entities/common': {},
  });
}

test('plugin manifest int/bool aliases render as integer/boolean controls', () => {
  const { parseDynamicFormItemType } = loadParser();

  assert.equal(parseDynamicFormItemType('int'), 'integer');
  assert.equal(parseDynamicFormItemType('integer'), 'integer');
  assert.equal(parseDynamicFormItemType('bool'), 'boolean');
  assert.equal(parseDynamicFormItemType('boolean'), 'boolean');
  assert.equal(parseDynamicFormItemType('float'), 'float');
  assert.equal(parseDynamicFormItemType('number'), 'float');
  assert.equal(
    parseDynamicFormItemType('select-llm-model'),
    'llm-model-selector',
  );
  assert.equal(parseDynamicFormItemType('not-a-type'), 'unknown');
});
