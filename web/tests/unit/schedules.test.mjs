import assert from 'node:assert/strict';
import test from 'node:test';
import { loadTs } from './load-ts.mjs';

const {
  buildSchedulePayload,
  previewForDisplay,
  recentRunsForDisplay,
  scheduleDescription,
  targetsForDisplay,
} = loadTs(new URL('../../src/app/home/schedules/helpers.ts', import.meta.url));

const draft = {
  name: 'renamed',
  description: 'updated description',
  schedule_type: 'cron',
  cron_expression: '0 8 * * 1-5',
  interval_seconds: '3600',
  run_at: '',
  timezone: 'Asia/Shanghai',
  action_type: 'agent',
  agent_uuid: 'new-agent',
  prompt_template: 'new prompt',
  conversation_mode: 'isolated',
  delivery_mode: 'none',
  delivery_condition: 'always',
  bot_uuid: '',
  target_type: 'group',
  target_id: '',
  message: '',
};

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

test('editing a plugin task preserves ownership and plugin action data', () => {
  const actionSpec = {
    type: 'plugin_handler',
    installation_uuid: 'installation',
    handler_key: 'daily-report',
    payload: { format: 'brief' },
  };
  const payload = buildSchedulePayload(draft, {
    owner_type: 'plugin',
    owner_ref: 'installation',
    owner_key: 'daily-report',
    owner_plugin_id: 'author/plugin',
    action_type: 'plugin_handler',
    action_spec: actionSpec,
  });

  assert.equal(payload.owner_type, undefined);
  assert.equal(payload.action_type, 'plugin_handler');
  assert.deepEqual(payload.action_spec, actionSpec);
  assert.equal(payload.cron_expression, draft.cron_expression);
});

test('editing a workflow task only sends non-definition fields', () => {
  const actionSpec = {
    type: 'workflow',
    workflow_uuid: 'workflow',
    start_step_id: 'start',
    targets: [{ type: 'group', id: 'target' }],
  };
  const payload = buildSchedulePayload(
    { ...draft, schedule_type: 'interval', interval_seconds: '120' },
    {
      owner_type: 'workflow',
      owner_ref: 'workflow',
      owner_key: 'start',
      owner_plugin_id: null,
      action_type: 'workflow',
      action_spec: actionSpec,
    },
  );

  assert.deepEqual(payload, {
    name: 'renamed',
    description: 'updated description',
  });
});
