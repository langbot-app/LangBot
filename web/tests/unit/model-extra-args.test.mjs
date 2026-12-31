import assert from 'node:assert/strict';
import test from 'node:test';
import { loadTs } from './load-ts.mjs';

const { convertExtraArgsToArray, convertExtraArgsToObject, parseJsonExtraArg } =
  loadTs(
    new URL(
      '../../src/app/home/components/models-dialog/extra-args.ts',
      import.meta.url,
    ),
  );

test('array parameters retain nested values and order when edited', () => {
  const tools = [{ search: {} }, { read: { options: [true, 2, null] } }];
  const params = convertExtraArgsToObject([
    { key: 'tools', type: 'array', value: JSON.stringify(tools) },
  ]);
  assert.deepEqual(params, { tools });
  const saved = {
    ...params,
    config: { options: ['one', 'two'] },
    enabled: false,
    limit: 0,
    text: '[1,2]',
  };
  const rows = convertExtraArgsToArray(saved);
  assert.deepEqual(
    rows.map((row) => row.type),
    ['array', 'object', 'boolean', 'number', 'string'],
  );
  assert.deepEqual(convertExtraArgsToObject(rows), saved);
});

test('empty JSON parameters default to their selected container', () => {
  assert.deepEqual(
    convertExtraArgsToObject([
      { key: 'tools', type: 'array', value: ' ' },
      { key: 'config', type: 'object', value: '' },
    ]),
    { tools: [], config: {} },
  );
});

for (const type of ['array', 'object']) {
  test(`${type} parameters reject malformed JSON, scalars and the other container`, () => {
    const other = type === 'array' ? '{}' : '[]';
    for (const value of [other, '[', 'null', 'false', '0', '"value"']) {
      assert.equal(parseJsonExtraArg(type, value), undefined);
      assert.throws(
        () => convertExtraArgsToObject([{ key: 'param', type, value }]),
        new RegExp(`param.*JSON ${type}`),
      );
    }
  });
}
