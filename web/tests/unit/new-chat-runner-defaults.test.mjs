import assert from 'node:assert/strict';
import test from 'node:test';
import { loadTs } from './load-ts.mjs';

const { withNewChatRunnerDefaults } = loadTs(
  new URL(
    '../../src/app/home/pipelines/new-chat-runner-defaults.ts',
    import.meta.url,
  ),
);

test('a Runner with remove-think starts with thinking hidden (LANG-898)', () => {
  const schema = [{ name: 'api-key' }, { name: 'remove-think' }];
  assert.deepEqual(
    withNewChatRunnerDefaults({ 'api-key': '', 'remove-think': false }, schema),
    { 'api-key': '', 'remove-think': true },
  );
});

test('a Runner without remove-think keeps its schema defaults', () => {
  const defaults = { model: 'x' };
  assert.equal(
    withNewChatRunnerDefaults(defaults, [{ name: 'model' }]),
    defaults,
  );
});
