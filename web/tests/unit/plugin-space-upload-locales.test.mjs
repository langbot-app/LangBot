import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { loadLocale, locales } from './load-ts.mjs';

const source = readFileSync(
  new URL(
    '../../src/app/home/plugins/components/plugin-installed/PluginSpaceUploadDialog.tsx',
    import.meta.url,
  ),
  'utf8',
);

const read = (catalog, path) =>
  path.split('.').reduce((node, key) => node?.[key], catalog);

test('the plugin upload dialog has no hardcoded copy', () => {
  // Language names in the LOCALES table are shown in their own script.
  const body = source.replace(/const LOCALES[\s\S]*?\n\];/, '');
  assert.notEqual(body, source);
  assert.deepEqual(body.match(/.*\p{Script=Han}.*/gu) ?? [], []);
});

test('every locale translates every key of the plugin upload dialog', () => {
  const keys = new Set(
    [...source.matchAll(/\bt\(\s*'([\w.]+)'/g)].map((match) => match[1]),
  );
  // The error state picks its banner by type.
  const table = source.match(/UPLOAD_ERROR_BANNERS[^=]*= \{([\s\S]*?)\};/)[1];
  for (const [, banner] of table.matchAll(/: '(\w+)'/g))
    for (const part of ['title', 'description'])
      keys.add(`plugins.spaceUpload.banners.${banner}.${part}`);
  assert.ok(keys.size > 50);
  const missing = [];
  for (const locale of locales) {
    const catalog = loadLocale(locale);
    for (const key of keys)
      if (typeof read(catalog, key) !== 'string')
        missing.push(`${locale} ${key}`);
  }
  assert.deepEqual(missing, []);
});
