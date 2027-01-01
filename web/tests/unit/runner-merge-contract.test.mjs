import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const read = (path) => fs.readFileSync(new URL(path, import.meta.url), 'utf8');

test('pipeline defaults retain plugin runner containers, not retired Core runners', () => {
  const config = JSON.parse(
    read('../../../src/langbot/templates/default-pipeline-config.json'),
  );
  assert.deepEqual(config.ai, {
    runner: { id: '', 'expire-time': 0, 'group-context': 'member' },
    runner_config: {},
  });
  const metadata = read(
    '../../../src/langbot/templates/metadata/pipeline/ai.yaml',
  );
  assert.doesNotMatch(
    metadata,
    /^\s+- name: (?:local-agent|n8n-service-api|langflow-api)$/m,
  );
});
