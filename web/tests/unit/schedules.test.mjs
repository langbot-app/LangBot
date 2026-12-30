import assert from 'node:assert/strict';
import test from 'node:test';
import { loadLocale, loadTs, locales } from './load-ts.mjs';

const {
  buildSchedulePayload,
  cadencePayload,
  cronShape,
  draftFromTask,
  draftProblem,
  emptyDraft,
  isSandboxEditLocked,
  isSandboxGroupLocked,
  keepsAction,
  previewForDisplay,
  recentRunsForDisplay,
  runReason,
  scheduleDescription,
  serverDate,
  sessionTarget,
  targetsForDisplay,
} = loadTs(
  new URL('../../src/app/home/schedules/helpers.ts', import.meta.url),
  {
    '@/i18n/locale': { uiLocale: () => 'en-US' },
  },
);

// A translator that shows the key and its options, enough to check wiring.
const t = (key, options) =>
  options ? `${key}${JSON.stringify(options)}` : key;

const draft = () => ({
  ...emptyDraft(),
  name: 'renamed',
  description: 'updated description',
  timezone: 'Asia/Shanghai',
  agent_uuid: 'new-agent',
  prompt_template: 'new prompt',
  bot_uuid: 'bot',
  target_id: 'team',
});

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

test('server timestamps without an offset are UTC', () => {
  assert.equal(
    serverDate('2026-12-01T09:00:00').toISOString(),
    '2026-12-01T09:00:00.000Z',
  );
  assert.equal(
    serverDate('2026-12-01T09:00:00+08:00').toISOString(),
    '2026-12-01T01:00:00.000Z',
  );
  assert.equal(serverDate(null), null);
  assert.equal(serverDate('nonsense'), null);
});

test('the builder recognizes daily and weekly cron expressions', () => {
  assert.deepEqual(cronShape('30 8 * * *'), {
    frequency: 'daily',
    time: '08:30',
    weekdays: [1, 2, 3, 4, 5, 6, 0],
  });
  assert.deepEqual(cronShape('0 9 * * 1-5'), {
    frequency: 'weekly',
    time: '09:00',
    weekdays: [1, 2, 3, 4, 5],
  });
  assert.deepEqual(cronShape('0 9 * * 0,6').weekdays, [6, 0]);
  assert.deepEqual(cronShape('0 9 * * 7').weekdays, [0]);
  assert.equal(cronShape('*/5 * * * *'), null);
  assert.equal(cronShape('0 10 28 * *'), null);
});

test('friendly cadences round-trip through cron', () => {
  const weekly = {
    ...draft(),
    frequency: 'weekly',
    time: '08:30',
    weekdays: [1, 3, 5],
  };
  assert.deepEqual(cadencePayload(weekly), {
    schedule_type: 'cron',
    cron_expression: '30 8 * * 1,3,5',
    timezone: 'Asia/Shanghai',
  });
  const workdays = { ...weekly, weekdays: [1, 2, 3, 4, 5] };
  assert.equal(cadencePayload(workdays).cron_expression, '30 8 * * 1-5');
  const interval = {
    ...draft(),
    frequency: 'interval',
    interval_value: '15',
    interval_unit: 'minutes',
  };
  assert.deepEqual(cadencePayload(interval), {
    schedule_type: 'interval',
    interval_seconds: 900,
    timezone: 'Asia/Shanghai',
  });
  const restored = draftFromTask({
    name: 'x',
    schedule_type: 'cron',
    cron_expression: '30 8 * * 1,3,5',
    timezone: 'UTC',
    action_type: 'agent',
    action_spec: {},
  });
  assert.equal(restored.frequency, 'weekly');
  assert.deepEqual(restored.weekdays, [1, 3, 5]);
  assert.equal(restored.time, '08:30');
});

test('descriptions read like sentences', () => {
  assert.equal(
    scheduleDescription(
      { schedule_type: 'cron', cron_expression: '0 9 * * 1-5' },
      t,
    ),
    'schedules.when.at{"days":"schedules.when.weekdays","time":"09:00"}',
  );
  assert.equal(
    scheduleDescription(
      { schedule_type: 'interval', interval_seconds: 3600 },
      t,
    ),
    'schedules.when.everyHour',
  );
  assert.equal(
    scheduleDescription(
      { schedule_type: 'interval', interval_seconds: 900 },
      t,
    ),
    'schedules.when.everyMinutes{"count":15}',
  );
  assert.equal(
    scheduleDescription(
      { schedule_type: 'cron', cron_expression: '0 10 28 * *' },
      t,
    ),
    'schedules.when.monthly{"day":28,"time":"10:00"}',
  );
  assert.equal(
    scheduleDescription(
      { schedule_type: 'cron', cron_expression: '*/5 * * * *' },
      t,
    ),
    'schedules.when.cron{"expression":"*/5 * * * *"}',
  );
  // Without a translator the compact legacy text is kept.
  assert.equal(
    scheduleDescription({ schedule_type: 'interval', interval_seconds: 3600 }),
    'Every 1h',
  );
});

test('a chat task enters the conversation through the route or a chosen Agent', () => {
  const routed = buildSchedulePayload({
    ...draft(),
    action_type: 'conversation',
  });
  assert.equal(routed.owner_type, undefined);
  assert.deepEqual(routed.action_spec, {
    type: 'conversation',
    bot_uuid: 'bot',
    target: { target_type: 'group', target_id: 'team' },
    processor: { mode: 'route' },
    instruction: 'new prompt',
    allow_skip: true,
  });
  const chosen = buildSchedulePayload({
    ...draft(),
    action_type: 'conversation',
    processor_mode: 'agent',
    allow_skip: false,
  });
  assert.deepEqual(chosen.action_spec.processor, {
    mode: 'agent',
    agent_uuid: 'new-agent',
  });
  assert.equal(chosen.action_spec.allow_skip, false);
  assert.deepEqual(chosen.retry_policy, { max_attempts: 0 });
  assert.equal(chosen.misfire_policy, 'skip');
  assert.equal(chosen.timeout_seconds, 300);

  const background = buildSchedulePayload({ ...draft(), action_type: 'agent' });
  assert.deepEqual(background.action_spec, {
    type: 'agent',
    agent_uuid: 'new-agent',
    prompt_template: 'new prompt',
    conversation_mode: 'isolated',
    response_delivery: { mode: 'none', condition: 'always' },
  });
});

test('background schedules opt into a group by name and never send it to chat actions', () => {
  const value = {
    ...draft(),
    action_type: 'agent',
    sandbox_group: '  reports_1:team-A.v2  ',
  };
  assert.equal(draftProblem(value), null);
  assert.equal(
    buildSchedulePayload(value).action_spec.sandbox_group,
    'reports_1:team-A.v2',
  );
  for (const action_type of ['conversation', 'bot_message']) {
    const changed = { ...value, action_type, message: 'hello' };
    assert.equal(draftProblem(changed), null);
    assert.equal(
      'sandbox_group' in buildSchedulePayload(changed).action_spec,
      false,
    );
  }
  for (const group of ['a/b', 'two words', 'a'.repeat(129), '组']) {
    assert.equal(
      draftProblem({ ...value, sandbox_group: group }),
      'schedules.errors.sandboxGroup',
    );
  }
  assert.equal(
    draftProblem({ ...value, sandbox_group: 'a'.repeat(128) }),
    null,
  );
});

test('editing a member group preserves unrelated settings and supports leaving the group', () => {
  const task = {
    ...buildSchedulePayload({
      ...draft(),
      action_type: 'agent',
      sandbox_group: 'daily',
    }),
    owner_type: 'user',
    can_edit_sandbox_group: true,
  };
  task.action_spec.requested_tools = ['read'];
  task.action_spec.artifact_ids = ['report'];
  const editable = draftFromTask(task);
  assert.equal(editable.sandbox_group, 'daily');
  assert.equal(buildSchedulePayload(editable, task).action_spec, undefined);
  assert.equal(
    buildSchedulePayload({ ...editable, prompt_template: 'new' }, task)
      .action_spec.sandbox_group,
    'daily',
  );
  const cleared = buildSchedulePayload(
    { ...editable, sandbox_group: '  ' },
    task,
  );
  assert.equal('sandbox_group' in cleared.action_spec, false);
  assert.deepEqual(cleared.action_spec.requested_tools, ['read']);
  assert.deepEqual(cleared.action_spec.artifact_ids, ['report']);
});

test('the editor preserves other members’ grouped actions and plugin scopes', () => {
  const base = {
    ...buildSchedulePayload({ ...draft(), action_type: 'agent' }),
    owner_type: 'user',
  };
  for (const action_spec of [
    { ...base.action_spec, sandbox_scope: 'task:123' },
    { ...base.action_spec, sandbox_group: 'private' },
  ]) {
    const task = { ...base, action_spec, can_edit_sandbox_group: false };
    assert.ok(keepsAction(task));
    assert.ok(isSandboxEditLocked(task));
    assert.equal(isSandboxGroupLocked(task), !!action_spec.sandbox_group);
    const original = draftFromTask(task);
    assert.equal(original.sandbox_group, '');
    assert.equal(
      buildSchedulePayload({ ...original, prompt_template: 'new' }, task)
        .action_spec,
      undefined,
    );
  }
  assert.equal(keepsAction(base), false);
  assert.equal(isSandboxEditLocked(base), false);
  assert.equal(
    runReason({ status_reason: 'sandbox_scope_denied' }, t),
    'schedules.reasons.sandbox_scope_denied',
  );
});

test('older Agent tasks that delivered to a chat edit as "this Agent in that chat"', () => {
  const restored = draftFromTask({
    name: 'legacy',
    schedule_type: 'cron',
    cron_expression: '0 9 * * *',
    timezone: 'UTC',
    action_type: 'agent',
    action_spec: {
      type: 'agent',
      agent_uuid: 'writer',
      prompt_template: 'Summarize',
      response_delivery: {
        mode: 'bot_target',
        condition: 'on_non_empty',
        bot_uuid: 'bot',
        target: { target_type: 'group', target_id: 'g1' },
      },
    },
  });
  assert.deepEqual(
    [
      restored.action_type,
      restored.processor_mode,
      restored.agent_uuid,
      restored.bot_uuid,
      restored.target_id,
      restored.prompt_template,
      restored.allow_skip,
    ],
    ['conversation', 'agent', 'writer', 'bot', 'g1', 'Summarize', true],
  );
});

test('monitoring sessions map back to the chat to schedule in', () => {
  assert.deepEqual(sessionTarget('group_123'), {
    target_type: 'group',
    target_id: '123',
  });
  assert.deepEqual(sessionTarget('person_u_1'), {
    target_type: 'person',
    target_id: 'u_1',
  });
  assert.deepEqual(sessionTarget('groupmember_5_g_1_2_user_9'), {
    target_type: 'group',
    target_id: 'g_1_2',
  });
  assert.equal(sessionTarget('webui_x'), null);
});

test('a message task sends a platform text component', () => {
  const payload = buildSchedulePayload({
    ...draft(),
    action_type: 'bot_message',
    message: 'hello',
  });
  assert.deepEqual(payload.action_spec.message_chain, [
    { type: 'Plain', text: 'hello' },
  ]);
  assert.equal(
    draftFromTask({
      ...payload,
      schedule_type: 'cron',
      action_type: 'bot_message',
    }).message,
    'hello',
  );
});

test('draft problems name the first missing piece', () => {
  const chat = { ...draft(), action_type: 'conversation' };
  assert.equal(draftProblem({ ...chat, name: ' ' }), 'schedules.errors.name');
  assert.equal(draftProblem({ ...chat, bot_uuid: '' }), 'schedules.errors.bot');
  assert.equal(
    draftProblem({ ...chat, target_id: '' }),
    'schedules.errors.target',
  );
  assert.equal(
    draftProblem({ ...chat, prompt_template: '' }),
    'schedules.errors.prompt',
  );
  // The route decides, so no Agent is needed unless one is chosen.
  assert.equal(draftProblem({ ...chat, agent_uuid: '' }), null);
  assert.equal(
    draftProblem({ ...chat, agent_uuid: '', processor_mode: 'agent' }),
    'schedules.errors.agent',
  );
  const background = {
    ...draft(),
    action_type: 'agent',
    bot_uuid: '',
    target_id: '',
  };
  assert.equal(draftProblem(background), null);
  assert.equal(
    draftProblem({ ...background, agent_uuid: '' }),
    'schedules.errors.agent',
  );
  assert.equal(
    draftProblem({ ...chat, frequency: 'weekly', weekdays: [] }),
    'schedules.errors.weekdays',
  );
  assert.equal(
    draftProblem({ ...chat, frequency: 'once', run_at: '2001-01-01T00:00' }),
    'schedules.errors.runAt',
  );
  assert.equal(draftProblem(chat), null);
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

test('known run reasons are explained and unknown ones shown as-is', () => {
  assert.equal(
    runReason({ status_reason: 'bot_not_found' }, t),
    'schedules.reasons.bot_not_found',
  );
  assert.equal(
    runReason({ status_reason: 'custom_reason' }, t),
    'custom_reason',
  );
  assert.equal(runReason({ error_message: 'boom' }, t), 'boom');
  assert.equal(runReason({}, t), null);
});

test('run history distinguishes runner cancellation from a member stopping a run', () => {
  assert.equal(
    runReason({ status_reason: 'runner_cancelled' }, t),
    'schedules.reasons.runner_cancelled',
  );
  for (const locale of locales) {
    const { reasons } = loadLocale(locale).schedules;
    assert.ok(reasons.runner_cancelled?.trim(), locale);
    assert.notEqual(reasons.runner_cancelled, reasons.user_cancelled, locale);
  }
});

test('editing a plugin task preserves ownership and plugin action data', () => {
  const actionSpec = {
    type: 'plugin_handler',
    installation_uuid: 'installation',
    handler_key: 'daily-report',
    payload: { format: 'brief' },
  };
  const task = {
    name: 'Original',
    owner_type: 'plugin',
    owner_ref: 'installation',
    owner_key: 'daily-report',
    owner_plugin_id: 'author/plugin',
    action_type: 'plugin_handler',
    action_spec: actionSpec,
    schedule_type: 'cron',
    cron_expression: '0 8 * * *',
    timezone: 'UTC',
  };
  assert.deepEqual(
    buildSchedulePayload({ ...draftFromTask(task), time: '09:00' }, task),
    { name: 'Original', description: '', cron_expression: '0 9 * * *' },
  );
});

test('editing an interval task preserves the original cadence until changed', () => {
  const task = {
    name: 'Original',
    owner_type: 'user',
    schedule_type: 'interval',
    interval_seconds: 90,
    timezone: 'UTC',
    action_type: 'bot_message',
    action_spec: {
      type: 'bot_message',
      bot_uuid: 'bot',
      target: { target_type: 'group', target_id: 'team' },
      message_chain: [{ type: 'Plain', text: 'Hello' }],
    },
  };
  const renamed = { ...draftFromTask(task), name: 'Renamed' };
  const metadata = { name: 'Renamed', description: '' };
  assert.deepEqual(buildSchedulePayload(renamed, task), metadata);
  assert.deepEqual(
    buildSchedulePayload({ ...renamed, timezone: 'Asia/Shanghai' }, task),
    { ...metadata, timezone: 'Asia/Shanghai' },
  );
  assert.deepEqual(
    buildSchedulePayload({ ...renamed, interval_value: '3' }, task),
    { ...metadata, interval_seconds: 180 },
  );
});

test('renaming a finished one-time task needs no new run time', () => {
  const task = {
    name: 'Original',
    owner_type: 'user',
    schedule_type: 'once',
    run_at: '2001-01-01T00:00:15',
    timezone: 'UTC',
    action_type: 'bot_message',
    action_spec: {
      type: 'bot_message',
      message_chain: [{ type: 'Image', url: 'https://example.com/image.png' }],
    },
  };
  const renamed = { ...draftFromTask(task), name: 'Renamed' };
  assert.equal(draftProblem(renamed, task), null);
  assert.equal(
    draftProblem({ ...renamed, run_at: '2001-01-01T01:00' }, task),
    'schedules.errors.runAt',
  );
});

test('editing a workflow task only sends non-definition fields', () => {
  const payload = buildSchedulePayload(
    { ...draft(), frequency: 'interval', interval_value: '2' },
    {
      owner_type: 'workflow',
      owner_ref: 'workflow',
      owner_key: 'start',
      owner_plugin_id: null,
      action_type: 'workflow',
      action_spec: {
        type: 'workflow',
        workflow_uuid: 'workflow',
        start_step_id: 'start',
      },
    },
  );
  assert.deepEqual(payload, {
    name: 'renamed',
    description: 'updated description',
  });
});

const helpers = loadTs(
  new URL('../../src/app/home/schedules/helpers.ts', import.meta.url),
  { '@/i18n/locale': { uiLocale: () => 'en-US' } },
);

test('one-time schedules use the wall clock of their own time zone', () => {
  assert.equal(
    helpers.wallTimeToIso('2030-04-01T09:30', 'Asia/Shanghai'),
    '2030-04-01T01:30:00.000Z',
  );
  assert.equal(
    helpers.wallTimeToIso('2030-07-01T09:30', 'America/New_York'),
    '2030-07-01T13:30:00.000Z',
  );
  assert.equal(
    helpers.zonedWallTime('2030-04-01T01:30:00', 'Asia/Shanghai'),
    '2030-04-01T09:30',
  );
  assert.deepEqual(
    helpers.cadencePayload({
      ...helpers.emptyDraft(),
      frequency: 'once',
      run_at: '2030-04-01T09:30',
      timezone: 'Asia/Shanghai',
    }),
    {
      schedule_type: 'once',
      timezone: 'Asia/Shanghai',
      run_at: '2030-04-01T01:30:00.000Z',
    },
  );
});

const workflowSchedule = loadTs(
  new URL('../../src/app/home/workflows/lib/schedule.ts', import.meta.url),
  { '@/app/home/schedules/helpers': helpers },
);

test('workflow schedule starts round-trip through the shared cadence editor', () => {
  const { triggerCadence, cadenceTrigger, triggerPreview, everyAsCron } =
    workflowSchedule;
  const weekly = triggerCadence({ cron: '30 8 * * 1,3,5' }, 'Asia/Shanghai');
  assert.equal(weekly.frequency, 'weekly');
  assert.deepEqual(weekly.weekdays, [1, 3, 5]);
  assert.deepEqual(cadenceTrigger(weekly), {
    cron: '30 8 * * 1,3,5',
    every: undefined,
    run_at: undefined,
  });
  const hourly = triggerCadence({ every: 120 }, 'UTC');
  assert.deepEqual(
    [hourly.frequency, hourly.interval_value, hourly.interval_unit],
    ['interval', '2', 'hours'],
  );
  assert.equal(cadenceTrigger({ ...hourly, interval_value: '30' }).every, 1440);
  const once = triggerCadence({ run_at: '2030-04-01T09:30' }, 'Asia/Shanghai');
  assert.equal(once.frequency, 'once');
  assert.deepEqual(cadenceTrigger(once), {
    run_at: '2030-04-01T09:30',
    every: undefined,
    cron: undefined,
  });
  assert.equal(
    triggerCadence({ cron: '*/5 * * * *' }, 'UTC').frequency,
    'cron',
  );
  // Intervals preview through their cron; ones with no cron form skip it.
  assert.equal(everyAsCron(15), '*/15 * * * *');
  assert.equal(everyAsCron(180), '0 */3 * * *');
  assert.equal(everyAsCron(45), null);
  assert.equal(
    triggerPreview({
      ...hourly,
      interval_value: '45',
      interval_unit: 'minutes',
    }),
    null,
  );
});
