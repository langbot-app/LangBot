import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import ts from 'typescript';

const source = fs.readFileSync(
  new URL('../../src/lib/format-bytes.ts', import.meta.url),
  'utf8',
);
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS },
}).outputText;
const module = { exports: {} };
new Function('module', 'exports', compiled)(module, module.exports);
const { formatBytes } = module.exports;

test('keeps the unit when the value stays below 1024', () => {
  assert.equal(formatBytes(0), '0 B');
  assert.equal(formatBytes(1023), '1023 B');
  assert.equal(formatBytes(1536), '1.5 KB');
  assert.equal(formatBytes(1048524), '1023.9 KB');
});

test('moves to the next unit when the value rounds up to 1024', () => {
  assert.equal(formatBytes(1048575), '1.0 MB');
  assert.equal(formatBytes(1073741823), '1.0 GB');
  assert.equal(formatBytes(1048575, { minUnit: 1, maxUnit: 2 }), '1.0 MB');
  assert.equal(formatBytes(1073741823, { minUnit: 2, maxUnit: 3 }), '1.0 GB');
});

test('uses the decimals the caller asks for when picking the unit', () => {
  const digits = (value) => (value >= 10 ? 1 : 2);
  assert.equal(formatBytes(10234, { digits }), '9.99 KB');
  assert.equal(formatBytes(1048575, { digits }), '1.00 MB');
  assert.equal(formatBytes(1048524, { digits }), '1023.9 KB');
});

test('stays in the largest unit', () => {
  assert.equal(formatBytes(1024 ** 3 * 2048, { maxUnit: 2 }), '2097152.0 MB');
  assert.equal(formatBytes(1024 ** 5, {}), '1024.0 TB');
});
