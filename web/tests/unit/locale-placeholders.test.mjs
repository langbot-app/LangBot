import assert from 'node:assert/strict';
import test from 'node:test';
import { loadLocale, locales } from './load-ts.mjs';

const PLACEHOLDER = /\{\{\s*([\w]+)\s*\}\}/g;

/** The `{{name}}` placeholders of every leaf string, keyed by its path in the catalog. */
function placeholders(catalog, prefix = '', found = new Map()) {
  for (const [key, value] of Object.entries(catalog)) {
    const path = prefix ? `${prefix}.${key}` : key;
    if (value && typeof value === 'object') placeholders(value, path, found);
    else if (typeof value === 'string')
      found.set(path, new Set((value.match(PLACEHOLDER) || []).sort()));
  }
  return found;
}

function sameNames(own, english) {
  return (
    own.size === english.size && [...english].every((name) => own.has(name))
  );
}

test('every locale interpolates the same placeholders as en-US', () => {
  // A translation may repeat a placeholder, but dropping one leaves a value
  // out of the message: `@{slug}` next to `{{author}}` renders the literal
  // braces, because i18next only substitutes double braces.
  const english = placeholders(loadLocale('en-US'));
  const violations = [];
  for (const locale of locales) {
    const catalog = placeholders(loadLocale(locale));
    for (const [path, names] of english) {
      if (!catalog.has(path)) continue;
      const own = catalog.get(path);
      if (!sameNames(own, names))
        violations.push(
          `${locale} ${path}: [${[...own]}] (en-US: [${[...names]}])`,
        );
    }
  }
  assert.deepEqual(violations, []);
});
