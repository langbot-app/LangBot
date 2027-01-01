import assert from 'node:assert/strict';
import test from 'node:test';
import { loadTs } from './load-ts.mjs';

const { buildInstalledIndex, resolveInstalledState } = loadTs(
  new URL(
    '../../src/app/home/plugins/components/plugin-market/marketplace-installed.ts',
    import.meta.url,
  ),
);

test('only cards of the same publisher and kind inherit installation and updates', () => {
  const index = buildInstalledIndex(
    [{ id: 'alice/review', hasUpdate: true }],
    [{ id: 'acme__search' }],
    [{ id: 'review' }],
  );
  const card = (author, pluginName, type) =>
    resolveInstalledState(index, { author, pluginName, type });

  const updated = { installed: true, hasUpdate: true };
  const absent = { installed: false, hasUpdate: false };
  assert.deepEqual(card('alice', 'review', 'plugin'), updated);
  assert.deepEqual(card('alice', 'review'), updated, 'default kind is plugin');
  assert.deepEqual(card('bob', 'review', 'plugin'), absent);
  assert.deepEqual(card('alice', 'review', 'mcp'), absent);
  assert.deepEqual(card('acme', 'search', 'mcp'), {
    installed: true,
    hasUpdate: false,
  });
  assert.deepEqual(card('other', 'search', 'mcp'), absent);

  // A bare skill name cannot identify which publisher's card to mark.
  for (const author of ['alice', 'bob']) {
    assert.deepEqual(card(author, 'review', 'skill'), absent);
  }
});
