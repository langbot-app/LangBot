import assert from 'node:assert/strict';
import test from 'node:test';
import { loadTs } from './load-ts.mjs';

const {
  previewForDisplay,
  recentRunsForDisplay,
  scheduleDescription,
  targetsForDisplay,
} = loadTs(new URL('../../src/app/home/schedules/helpers.ts', import.meta.url));

test('schedule list uses the embedded five-run summary without fetching runs', () => {
  const task = {
    schedule_type: 'cron',
    cron_expression: '0 9 * * 1-5',
    recent_runs_json: [
      { status: 'failed' },
      { status: 'completed' },
      { status: 'running' },
      { status: 'skipped' },
      { status: 'completed' },
      { status: 'failed' },
    ],
  };

  assert.deepEqual(recentRunsForDisplay(task), task.recent_runs_json.slice(1));
});

test('schedule descriptions cover fixed intervals and cron expressions', () => {
  assert.equal(
    scheduleDescription({
      schedule_type: 'interval',
      interval_seconds: 3600,
      timezone: 'UTC',
    }),
    'Every 1h',
  );
  assert.equal(
    scheduleDescription({
      schedule_type: 'cron',
      cron_expression: '0 9 * * 1-5',
      timezone: 'Asia/Shanghai',
    }),
    '0 9 * * 1-5',
  );
});

test('preview keeps future occurrences and DST warnings for the wizard', () => {
  assert.deepEqual(
    previewForDisplay({
      next_runs: ['2026-03-29T01:00:00+00:00'],
      warning: 'DST shifts this occurrence',
    }),
    {
      nextRuns: ['2026-03-29T01:00:00+00:00'],
      warning: 'DST shifts this occurrence',
    },
  );
});

test('run details expose target subrows when a workflow fans out', () => {
  const target = {
    target_index: 0,
    target_type: 'group',
    target_id: 'one',
    status: 'completed',
  };
  assert.deepEqual(targetsForDisplay({ targets: [target] }), [target]);
  assert.deepEqual(targetsForDisplay({}), []);
});
