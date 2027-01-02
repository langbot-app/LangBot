import assert from 'node:assert/strict';
import test from 'node:test';
import { loadTs } from './load-ts.mjs';

const { operationsForRunner } = loadTs(
  new URL(
    '../../src/app/home/components/workspace-operations/runner-operation-grants.ts',
    import.meta.url,
  ),
  {
    '@/app/home/pipelines/pipeline-config-safety': loadTs(
      new URL(
        '../../src/app/home/pipelines/pipeline-config-safety.ts',
        import.meta.url,
      ),
    ),
  },
);
const operations = [
  { id: 'stats.basic', grantable: false },
  { id: 'stats.private', grantable: true },
];

test('runner operation selection follows installation grants, not member permissions', () => {
  const selected = operationsForRunner(operations, 'plugin:qa/runner/default', {
    'qa/runner': ['stats.basic'],
  });
  assert.deepEqual(selected, [
    { id: 'stats.basic', grantable: true },
    { id: 'stats.private', grantable: false },
  ]);
  assert.equal(operations[0].grantable, false);
});

test('switching to a different plugin does not inherit its predecessor grants', () => {
  assert.ok(
    operationsForRunner(operations, 'plugin:qa/other/default', {
      'qa/runner': ['stats.basic'],
    }).every((item) => !item.grantable),
  );
});

test('missing grants and non-plugin runners expose no selectable workspace operations', () => {
  for (const runner of [
    undefined,
    'local',
    'plugin:qa/runner/default',
    'runtime:invalid',
  ]) {
    assert.ok(
      operationsForRunner(operations, runner, {}).every(
        (item) => !item.grantable,
      ),
    );
  }
});

test('an lbctl runtime cannot inherit matching plugin installation permissions', () => {
  const selected = operationsForRunner(operations, 'runtime:qa/runner', {
    'qa/runner': ['stats.basic', 'stats.private'],
  });
  assert.deepEqual(
    selected.map(({ grantable }) => grantable),
    [false, true],
  );
  assert.deepEqual(
    operationsForRunner(operations, 'runtime:dev.laptop/opencode', {}),
    operations,
  );
});
