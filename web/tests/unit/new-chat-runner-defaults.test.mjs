import assert from 'node:assert/strict';
import test from 'node:test';
import { loadTs } from './load-ts.mjs';

const { withNewChatRunnerDefaults } = loadTs(
  new URL(
    '../../src/app/home/pipelines/new-chat-runner-defaults.ts',
    import.meta.url,
  ),
);

const { retrievalPolicyForRunner, hasBoundKnowledgeBases } = loadTs(
  new URL(
    '../../src/app/home/components/runner-layout/knowledge-policy.ts',
    import.meta.url,
  ),
);

test('only a newly configured capable Runner receives a retrieval default', () => {
  const key = 'knowledge-retrieval-mode';
  assert.deepEqual(retrievalPolicyForRunner('pipeline', true), {
    [key]: 'automatic',
  });
  assert.deepEqual(retrievalPolicyForRunner('agent', true), {
    [key]: 'agentic',
  });
  for (const kind of ['agent', 'pipeline']) {
    assert.deepEqual(retrievalPolicyForRunner(kind, false), {});
    assert.deepEqual(retrievalPolicyForRunner(kind, undefined), {});
    assert.deepEqual(retrievalPolicyForRunner(kind, true, {}), {});
    for (const mode of ['automatic', 'agentic']) {
      assert.deepEqual(
        retrievalPolicyForRunner(kind, true, { [key]: mode, model: 'm' }),
        {
          [key]: mode,
        },
      );
    }
  }
});

test('the retrieval setting needs a real knowledge base selection', () => {
  assert.equal(
    hasBoundKnowledgeBases([null, ' ', '__none__', '__none']),
    false,
  );
  assert.equal(hasBoundKnowledgeBases(['__none__', 'manual']), true);
});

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
