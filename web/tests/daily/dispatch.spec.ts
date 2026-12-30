import { expect, test, type APIRequestContext, type Page } from './observed';
import { api, openApp, restartCore } from './stack';

const schedules = '/api/v1/schedules';
const workflows = '/api/v1/workflows';
const bot = process.env.LANGBOT_DISPATCH_BOT!;
const model = process.env.LANGBOT_DISPATCH_MODEL!;

async function seedSchedule(
  request: APIRequestContext,
  name: string,
  chat: string,
  text: string,
  botId = bot,
) {
  return api(request, 'POST', schedules, {
    name,
    schedule_type: 'interval',
    interval_seconds: 86400,
    action_spec: {
      type: 'bot_message',
      bot_uuid: botId,
      target: { target_type: 'group', target_id: chat },
      message_chain: [{ type: 'Plain', text }],
    },
  });
}

function row(page: Page, name: string) {
  return page.getByTestId('schedule-row').filter({ hasText: name });
}

async function menu(page: Page, item: string, action: string) {
  await row(page, item).getByRole('button', { name: 'More' }).click();
  await page.getByRole('menuitem', { name: action, exact: true }).click();
}

async function startRun(page: Page, id: string, name: string) {
  const path = `${schedules}/${id}`;
  const started = page.waitForResponse(
    (r) =>
      r.url().endsWith(path + '/trigger') && r.request().method() === 'POST',
  );
  await row(page, name).getByRole('button', { name: 'Run now' }).click();
  const result = await (await started).json();
  expect(result.code).toBe(0);
  const runId = result.data.uuid;
  expect(runId).toBeTruthy();
  return runId as string;
}

async function runNow(page: Page, id: string, name: string, failure = false) {
  const path = `${schedules}/${id}`;
  const runId = await startRun(page, id, name);
  await expect
    .poll(async () => (await api(page.request, 'GET', path + '/runs')).runs, {
      timeout: 15000,
    })
    .toMatchObject([
      {
        uuid: runId,
        task_uuid: id,
        trigger_source: 'manual',
        status: failure ? 'failed' : 'completed',
        finished_at: expect.any(String),
        ...(failure ? { status_reason: 'bot_not_found' } : {}),
      },
    ]);
  await menu(page, name, 'Runs');
  const run = page.getByTestId('schedule-run');
  await expect(run).toHaveCount(1);
  await expect(run).toContainText(failure ? 'Failed' : 'Succeeded');
}

test('pause a reminder, restart Core, then resume and deliver the edited text', async ({
  page,
  request,
}) => {
  const name = 'Field review';
  const { uuid } = await seedSchedule(request, name, 'field', 'Outdated notes');
  await openApp(page, '/home/schedules');
  const task = row(page, name);
  await task.getByRole('button', { name: 'Pause' }).click();
  await expect(task.getByText('Paused', { exact: true })).toBeVisible();
  await restartCore();
  await page.reload();
  await expect(task.getByText('Paused', { exact: true })).toBeVisible();
  const path = schedules + '/' + uuid;
  expect(await api(request, 'GET', path)).toMatchObject({
    status: 'paused',
    manual_paused: true,
    next_run_at: null,
  });
  expect((await api(request, 'GET', path + '/runs')).runs).toEqual([]);
  await menu(page, name, 'Edit');
  const dialog = page.getByRole('dialog', { name: 'Edit schedule' });
  await dialog.getByLabel('Message').fill('Revised notes');
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(dialog).toBeHidden();
  await task.getByRole('button', { name: 'Resume' }).click();
  await expect(task.getByText('Active', { exact: true })).toBeVisible();
  expect(await api(request, 'GET', path)).toMatchObject({
    status: 'active',
    manual_paused: false,
    next_run_at: expect.any(String),
    action_spec: { message_chain: [{ type: 'Plain', text: 'Revised notes' }] },
  });
  await runNow(page, uuid, name);
});

test('correct an incomplete schedule and send it to a recent group', async ({
  page,
  request,
}) => {
  const name = 'Design review';
  await openApp(page, '/home/schedules');
  await page.getByRole('button', { name: 'New schedule' }).click();
  const flow = page.locator('[data-create-flow]');
  await flow.getByLabel('Name').fill(name);
  await flow.getByRole('radio', { name: /Send a fixed message/ }).click();
  const next = flow.getByRole('button', { name: 'Next' });
  await next.click();
  await flow.getByText('Repeat', { exact: true }).click();
  await next.click();
  await next.click();
  await expect(flow.getByRole('status')).toContainText(
    'Choose the bot that sends it.',
  );
  expect((await api(request, 'GET', schedules)).schedules).not.toContainEqual(
    expect.objectContaining({ name }),
  );
  await flow.getByRole('combobox', { name: 'Bot' }).click();
  await page.getByRole('option', { name: /Delivery desk/ }).click();
  await flow.getByRole('combobox', { name: 'Target ID' }).click();
  await page
    .getByTestId('session-picker')
    .getByRole('option', { name: /design/ })
    .click();
  await flow.getByLabel('Message').fill('Review drawings');
  await next.click();
  await flow.getByRole('button', { name: 'Create', exact: true }).click();
  await expect(row(page, name)).toBeVisible();
  const tasks = (await api(request, 'GET', schedules)).schedules.filter(
    (t: { name: string }) => t.name === name,
  );
  expect(tasks).toMatchObject([
    {
      schedule_type: 'interval',
      action_spec: {
        bot_uuid: bot,
        target: { target_type: 'group', target_id: 'design' },
      },
    },
  ]);
  await runNow(page, tasks[0].uuid, name);
});

test('two tabs dispatch independent reminders to different recipients', async ({
  page,
  context,
  request,
}) => {
  const left = await seedSchedule(
    request,
    'East shift',
    'east',
    'Morning brief',
  );
  const right = await seedSchedule(
    request,
    'West shift',
    'west',
    'Evening brief',
  );
  const other = await context.newPage();
  await Promise.all([
    openApp(page, '/home/schedules'),
    openApp(other, '/home/schedules'),
  ]);
  await Promise.all([
    runNow(page, left.uuid, left.name),
    runNow(other, right.uuid, right.name),
  ]);
});

test('a missing bot is reported as failed and the archived task can be deleted', async ({
  page,
  request,
}) => {
  const name = 'Inactive route';
  const { uuid } = await seedSchedule(
    request,
    name,
    'old',
    'Never sent',
    '00000000-0000-4000-8000-000000000001',
  );
  await openApp(page, '/home/schedules');
  await runNow(page, uuid, name, true);
  await expect(page.getByTestId('schedule-run')).toContainText(
    'The bot no longer exists.',
  );
  await page.keyboard.press('Escape');
  for (const action of ['Archive', 'Delete']) {
    await menu(page, name, action);
    await page
      .getByRole('alertdialog')
      .getByRole('button', { name: action, exact: true })
      .click();
    await expect(row(page, name)).toHaveCount(0);
    if (action === 'Archive') {
      expect((await api(request, 'GET', schedules + '/' + uuid)).status).toBe(
        'archived',
      );
      await page.getByRole('tab', { name: /Archived/ }).click();
    }
  }
  expect(
    (await api(request, 'GET', schedules + '?include_archived=true')).schedules,
  ).not.toContainEqual(expect.objectContaining({ uuid }));
});

async function sendTurn(page: Page, text: string) {
  await page.getByLabel('Type a message…').fill(text);
  await page.getByRole('button', { name: 'Send', exact: true }).click();
}

test('import a workflow template and run it with the workspace model after reload', async ({
  page,
  request,
}) => {
  await openApp(page, '/home/use-workflow?workflow=desk/tracking');
  await expect(page.getByTestId('workflow-market-preview')).toContainText(
    'Parcel tracking',
  );
  await page.getByTestId('workflow-market-use').click();
  await expect(page).toHaveURL(/\/home\/workflows\?id=.+/);
  await expect(page.getByTestId('step-lookup')).toBeVisible();
  const id = new URL(page.url()).searchParams.get('id');
  const { workflow } = await api(request, 'GET', workflows + '/' + id);
  expect(workflow.name).toBe('Parcel tracking');
  expect(workflow.graph.nodes).toContainEqual(
    expect.objectContaining({
      id: 'lookup',
      type: 'llm',
      config: expect.objectContaining({ model_uuid: model }),
    }),
  );
  await page.reload();
  await page.getByRole('button', { name: 'Test run', exact: true }).click();
  await sendTurn(page, 'AX376');
  await expect(page.getByTestId('test-reply')).toHaveText(
    'AX376 is in transit.',
    { timeout: 25_000 },
  );
});

test('append a prompt template to an existing chat without changing its model', async ({
  page,
  request,
}) => {
  const runner = process.env.LANGBOT_DISPATCH_RUNNER!;
  const name = 'Parcel desk';
  const { uuid } = await api(request, 'POST', '/api/v1/agents', {
    kind: 'pipeline',
    name,
    runner_id: runner,
  });
  const path = '/api/v1/pipelines/' + uuid;
  const { pipeline } = await api(request, 'GET', path);
  const params = pipeline.config.ai.runner_config[runner];
  params.model = { primary: model, fallbacks: [] };
  params.prompt = [{ role: 'system', content: 'Answer in English.' }];
  await api(request, 'PUT', path, { config: pipeline.config });

  await openApp(page, '/home/use-prompt?prompt=desk/shipping');
  await expect(
    page.getByRole('heading', { name: 'Shipping instructions' }),
  ).toBeVisible();
  await page.getByRole('radio', { name }).click();
  await expect(
    page.getByText('Answer in English.', { exact: true }),
  ).toBeVisible();
  await page.getByText('Append', { exact: true }).click();
  await page.getByRole('button', { name: 'Apply', exact: true }).click();
  await expect(page).toHaveURL('/home/agents?id=' + uuid);
  const saved = (await api(request, 'GET', path)).pipeline.config.ai;
  expect(saved.runner.id).toBe(runner);
  expect(saved.runner_config[runner].model.primary).toBe(model);
  expect(saved.runner_config[runner].prompt).toEqual([
    {
      role: 'system',
      content: 'Answer in English.\n\nInclude the tracking number.',
    },
  ]);
});

test('create a keyword workflow, save it and execute the restored graph', async ({
  page,
  request,
}) => {
  await openApp(page, '/home/agents?id=new');
  await page.locator('[data-processor-kind="workflow"]').click();
  await page.locator('input[name="name"]').fill('Opening hours');
  await page.getByRole('button', { name: 'Submit', exact: true }).click();
  await expect(page.getByTestId('workflow-template-chooser')).toBeVisible();
  const id = new URL(page.url()).searchParams.get('id');
  expect(id).toBeTruthy();
  await page.getByTestId('workflow-preset-keyword').click();
  await expect(page.getByTestId('step-condition_1')).toBeVisible();
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect
    .poll(
      async () =>
        (await api(request, 'GET', workflows + '/' + id)).workflow.graph.nodes,
    )
    .toContainEqual(expect.objectContaining({ type: 'condition' }));
  await page.reload();
  await expect(page.getByTestId('step-reply_1')).toBeVisible();
  await page.getByRole('button', { name: 'Test run', exact: true }).click();
  await sendTurn(page, 'What are your hours?');
  await expect(page.getByTestId('test-reply')).toHaveText(
    'We are open 9:00–18:00 every day.',
  );
});

async function askFlow(request: APIRequestContext, name: string) {
  const { workflow } = await api(request, 'POST', workflows, {
    name,
    graph: {
      nodes: [
        {
          id: 'start',
          type: 'start',
          name: 'Start',
          config: { type: 'message' },
        },
        {
          id: 'pick',
          type: 'ask',
          name: 'Pick',
          config: {
            text: 'Which team?',
            options: [
              { id: 'east', label: 'East' },
              { id: 'west', label: 'West' },
            ],
          },
        },
        ...['east', 'west'].map((team) => ({
          id: team,
          type: 'reply',
          name: team,
          config: { text: 'Assigned ' + team },
        })),
      ],
      edges: [
        { from: 'start', to: 'pick' },
        ...['east', 'west'].map((team) => ({
          from: 'pick',
          to: team,
          branch: team,
        })),
      ],
    },
  });
  return workflow.uuid;
}

async function begin(page: Page, id: string) {
  await openApp(page, '/home/workflows?id=' + id);
  await page.getByRole('button', { name: 'Test run', exact: true }).click();
  await sendTurn(page, 'assign');
  await expect(page.getByTestId('test-reply')).toHaveText('Which team?');
  await expect(page.getByTestId('test-question')).toContainText(
    'Waiting for your answer',
  );
}

test('two workflow conversations answer the same question on opposite branches', async ({
  page,
  context,
  request,
}) => {
  const id = await askFlow(request, 'Separate queues');
  const other = await context.newPage();
  await Promise.all([begin(page, id), begin(other, id)]);
  await Promise.all(
    ['East', 'West'].map(async (team, i) => {
      const tab = [page, other][i];
      await tab
        .getByTestId('test-question')
        .getByRole('button', { name: team })
        .click();
      await expect(tab.getByTestId('test-reply')).toHaveText([
        'Which team?',
        'Assigned ' + team.toLowerCase(),
      ]);
      await expect(tab.getByTestId('test-question')).toHaveCount(0);
    }),
  );
});

test('clearing a waiting workflow cancels it before the next conversation', async ({
  page,
  request,
}) => {
  const id = await askFlow(request, 'Cancel question');
  await begin(page, id);
  const cancelled = page.waitForResponse(
    (r) =>
      r.url().endsWith(workflows + '/' + id + '/test') &&
      r.request().method() === 'POST',
  );
  await page.getByRole('button', { name: 'Clear', exact: true }).click();
  expect(await (await cancelled).json()).toMatchObject({
    code: 0,
    data: { status: 'cancelled' },
  });
  await expect(page.getByTestId('test-question')).toHaveCount(0);
  await sendTurn(page, 'new request');
  await page
    .getByTestId('test-question')
    .getByRole('button', { name: 'West' })
    .click();
  await expect(page.getByTestId('test-reply')).toHaveText([
    'Which team?',
    'Assigned west',
  ]);
});

function replyWorkflow(name: string, text: string) {
  return {
    name,
    graph: {
      nodes: [
        {
          id: 'start',
          type: 'start',
          name: 'Start',
          config: { type: 'message' },
        },
        { id: 'answer', type: 'reply', name: 'Answer', config: { text } },
      ],
      edges: [{ from: 'start', to: 'answer' }],
    },
  };
}

async function workflowAction(page: Page, action: string) {
  await page
    .locator('header')
    .first()
    .getByRole('button', { name: 'More', exact: true })
    .click();
  await page.getByRole('menuitem', { name: action, exact: true }).click();
}

async function checkReply(page: Page, expected: string) {
  await page.getByRole('button', { name: 'Test run', exact: true }).click();
  await sendTurn(page, 'Where do I check in?');
  await expect(page.getByTestId('test-reply')).toHaveText(expected);
}

test('duplicate a workflow and keep its replies independent of the original', async ({
  page,
  request,
}) => {
  const original = replyWorkflow('Visitor desk', 'North entrance');
  const { workflow } = await api(request, 'POST', workflows, original);
  await openApp(page, '/home/workflows?id=' + workflow.uuid);
  await workflowAction(page, 'Duplicate');
  const name = 'Visitor desk (Copy)';
  await expect(page.locator('header').first()).toContainText(name);
  const copyId = new URL(page.url()).searchParams.get('id');
  expect(copyId).toBeTruthy();
  expect(copyId).not.toBe(workflow.uuid);

  const changed = replyWorkflow(original.name, 'South entrance');
  const path = workflows + '/' + workflow.uuid;
  await api(request, 'PUT', path, changed);
  expect((await api(request, 'GET', path)).workflow).toMatchObject(changed);
  const copy = await api(request, 'GET', workflows + '/' + copyId);
  expect(copy.workflow).toMatchObject({ name, graph: original.graph });
  await page.reload();
  await checkReply(page, 'North entrance');
});

test('restore an earlier workflow reply and retain the replaced version', async ({
  page,
  request,
}) => {
  const original = replyWorkflow('Main reception', 'Lobby');
  const updated = replyWorkflow('Temporary reception', 'Annex');
  const { workflow } = await api(request, 'POST', workflows, original);
  const path = workflows + '/' + workflow.uuid;
  await api(request, 'PUT', path, updated);
  await openApp(page, '/home/workflows?id=' + workflow.uuid);
  const header = page.locator('header').first();
  await expect(header).toContainText(updated.name);
  await workflowAction(page, 'Version history');
  const history = page.getByRole('dialog', { name: 'Version history' });
  await history
    .getByRole('listitem')
    .filter({ hasText: original.name })
    .getByRole('button', { name: 'Restore' })
    .click();
  await page
    .getByRole('alertdialog', { name: 'Restore v1?' })
    .getByRole('button', { name: 'Restore' })
    .click();
  await expect(header).toContainText(original.name);
  expect((await api(request, 'GET', path)).workflow).toMatchObject(original);
  const versions = path + '/versions';
  expect((await api(request, 'GET', versions)).versions).toMatchObject([
    { version: 3, note: 'restore:1' },
    { version: 2, name: updated.name },
    { version: 1, name: original.name },
  ]);
  expect((await api(request, 'GET', versions + '/2')).version).toMatchObject(
    updated,
  );
  await checkReply(page, 'Lobby');
});

test('cancel workflow deletion before removing only the selected workflow', async ({
  page,
  request,
}) => {
  const target = await askFlow(request, 'Retired queue');
  const retained = await askFlow(request, 'Current queue');
  await openApp(page, '/home/workflows?id=' + target);
  await workflowAction(page, 'Delete');
  const dialog = page.getByRole('alertdialog');
  await expect(dialog).toContainText('Retired queue');
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toBeHidden();
  const saved = await api(request, 'GET', workflows + '/' + target);
  expect(saved.workflow).toMatchObject({ uuid: target, name: 'Retired queue' });

  await workflowAction(page, 'Delete');
  await dialog.getByRole('button', { name: 'Delete', exact: true }).click();
  await expect(page).toHaveURL('/home/agents');
  const list = (await api(request, 'GET', workflows)).workflows;
  expect(list).not.toContainEqual(expect.objectContaining({ uuid: target }));
  expect(list).toContainEqual(
    expect.objectContaining({ uuid: retained, name: 'Current queue' }),
  );
});

const tables = workflows + '/_/tables';

async function openTables(
  page: Page,
  request: APIRequestContext,
  name: string,
) {
  const id = await askFlow(request, name);
  await openApp(page, '/home/workflows?id=' + id);
  await workflowAction(page, 'Data tables');
  return page.getByRole('dialog', { name: 'Data tables' });
}

async function seedTable(
  request: APIRequestContext,
  name: string,
  teams: string[],
) {
  const { table } = await api(request, 'POST', tables, {
    name,
    columns: [
      { key: 'team', label: 'Team', type: 'text' },
      { key: 'seats', label: 'Seats', type: 'number' },
    ],
  });
  const path = tables + '/' + table.uuid + '/rows';
  const ids: string[] = [];
  for (const team of teams) {
    const { row } = await api(request, 'POST', path + '/add', {
      values: { team, seats: 5 },
    });
    ids.push(row.id);
  }
  return {
    uuid: table.uuid,
    ids,
    read: () => api(request, 'POST', path + '/query', { order_by: 'team' }),
  };
}

test('create a workflow table and preserve its first row after renaming a column', async ({
  page,
  request,
}) => {
  const name = 'Check-in roster';
  const dialog = await openTables(page, request, 'Visitor registration');
  await dialog.getByRole('button', { name: 'New table' }).click();
  const editor = page.getByRole('dialog', { name: 'New table' });
  await editor.locator('#table-name').fill(name);
  await editor.getByLabel('Column ID').fill('guest');
  await editor.locator('input[aria-label="Name"]').fill('Visitor');
  const created = page.waitForResponse(
    (r) => r.url().endsWith(tables) && r.request().method() === 'POST',
  );
  await editor.getByRole('button', { name: 'Save' }).click();
  const { uuid } = (await (await created).json()).data.table;
  await expect(dialog.getByRole('heading', { name })).toBeVisible();
  await dialog.getByRole('button', { name: 'Add row' }).click();
  const add = page.getByRole('dialog', { name: 'Add row' });
  await add.getByLabel('Visitor').fill('Mira');
  await add.getByRole('button', { name: 'Save' }).click();
  const guest = dialog.getByRole('cell', { name: 'Mira' });
  await expect(guest).toBeVisible();

  await dialog.getByRole('button', { name: 'Columns' }).click();
  const edit = page.getByRole('dialog', { name: 'Edit table' });
  await edit.locator('input[aria-label="Name"]').fill('Attendee');
  await edit.getByRole('button', { name: 'Save' }).click();
  const column = dialog.getByRole('columnheader', { name: 'Attendee' });
  await expect(column).toBeVisible();
  await page.reload();
  await workflowAction(page, 'Data tables');
  await dialog.getByRole('button', { name }).click();
  await expect(column).toBeVisible();
  await expect(guest).toBeVisible();
  expect((await api(request, 'GET', tables + '/' + uuid)).table).toMatchObject({
    name,
    row_count: 1,
    columns: [{ key: 'guest', type: 'text', label: 'Attendee' }],
  });
});

test('edit one workflow table row and delete another without changing its neighbor', async ({
  page,
  request,
}) => {
  const name = 'Seating plan';
  const table = await seedTable(request, name, ['East', 'North', 'West']);
  const dialog = await openTables(page, request, 'Team seating');
  await dialog.getByRole('button', { name }).click();
  const east = dialog.getByRole('row').filter({ hasText: 'East' });
  const north = dialog.getByRole('row').filter({ hasText: 'North' });
  await east.getByRole('button', { name: 'Edit' }).click();
  const edit = page.getByRole('dialog', { name: 'Edit row' });
  await expect(edit.getByLabel('Seats')).toHaveValue('5');
  await edit.getByLabel('Seats').fill('0');
  await edit.getByRole('button', { name: 'Save' }).click();
  await expect(
    east.getByRole('cell', { name: '0', exact: true }),
  ).toBeVisible();
  await north.getByRole('button', { name: 'Delete' }).click();
  await expect(north).toHaveCount(0);
  expect(await table.read()).toMatchObject({
    total: 2,
    rows: [
      { id: table.ids[0], values: { team: 'East', seats: 0 } },
      { id: table.ids[2], values: { team: 'West', seats: 5 } },
    ],
  });
});

test('cancel table deletion before removing only the selected table', async ({
  page,
  request,
}) => {
  const name = 'Former teams';
  const target = await seedTable(request, name, ['Summer']);
  const kept = await seedTable(request, 'Active teams', ['Winter']);
  const dialog = await openTables(page, request, 'Team records');
  const item = dialog.getByRole('button', { name });
  await item.click();
  await expect(dialog.getByRole('cell', { name: 'Summer' })).toBeVisible();
  const remove = dialog
    .locator('section > div')
    .filter({ has: page.getByRole('heading', { name }) })
    .getByRole('button', { name: 'Delete' });
  const confirm = page.getByRole('alertdialog', {
    name: 'Delete table "Former teams"?',
  });
  await remove.click();
  await confirm.getByRole('button', { name: 'Cancel' }).click();
  await expect(confirm).toBeHidden();
  expect((await target.read()).rows).toMatchObject([
    { id: target.ids[0], values: { team: 'Summer', seats: 5 } },
  ]);
  await remove.click();
  await confirm.getByRole('button', { name: 'Delete' }).click();
  await expect(confirm).toBeHidden();
  await expect(dialog).toBeVisible();
  await expect(item).toHaveCount(0);
  await dialog.getByRole('button', { name: 'Active teams' }).click();
  await expect(dialog.getByRole('cell', { name: 'Winter' })).toBeVisible();
  const list = (await api(request, 'GET', tables)).tables;
  expect(list).not.toContainEqual(
    expect.objectContaining({ uuid: target.uuid }),
  );
  expect((await kept.read()).rows).toMatchObject([
    { id: kept.ids[0], values: { team: 'Winter', seats: 5 } },
  ]);
});

async function scheduleWorkflow(
  request: APIRequestContext,
  name: string,
  workflowId: string,
) {
  return api(request, 'POST', schedules, {
    name,
    schedule_type: 'interval',
    interval_seconds: 86400,
    action_spec: {
      type: 'workflow',
      workflow_uuid: workflowId,
      input_text: name,
    },
  });
}

test('stop a running schedule and verify that its workflow also stops', async ({
  page,
  request,
}) => {
  const name = 'Deferred invoice';
  const { workflow } = await api(request, 'POST', workflows, {
    name: 'Invoice processing',
    graph: {
      nodes: [
        {
          id: 'start',
          type: 'start',
          name: 'Start',
          config: { type: 'message' },
        },
        {
          id: 'hold',
          type: 'delay',
          name: 'Await review',
          config: { amount: 120, unit: 'seconds' },
        },
        {
          id: 'answer',
          type: 'reply',
          name: 'Answer',
          config: { text: 'Invoice released' },
        },
      ],
      edges: [
        { from: 'start', to: 'hold' },
        { from: 'hold', to: 'answer' },
      ],
    },
  });
  const task = await scheduleWorkflow(request, name, workflow.uuid);
  await openApp(page, '/home/schedules');
  const runId = await startRun(page, task.uuid, name);
  // A run can already exist while the worker is still queued. Stop it
  // only once the workflow itself has reached its real delay step.
  const history = workflows + '/' + workflow.uuid + '/executions';
  const executions = async () =>
    (await api(request, 'GET', history)).executions;
  await expect.poll(executions, { timeout: 15_000 }).toMatchObject([
    {
      status: 'running',
      trigger: 'schedule',
      input_text: name,
      last_wait_at: expect.any(String),
    },
  ]);
  await menu(page, name, 'Runs');
  const run = page.getByTestId('schedule-run');
  await run.getByRole('button', { name: 'Stop' }).click();
  await expect(run).toContainText('Stopped by a member.');
  await expect(run.getByRole('button', { name: 'Stop' })).toHaveCount(0);
  await expect.poll(executions, { timeout: 15_000 }).toMatchObject([
    {
      status: 'failed',
      error: 'Workflow cancelled',
      finished_at: expect.any(String),
    },
  ]);
  const path = schedules + '/' + task.uuid;
  expect((await api(request, 'GET', path + '/runs')).runs).toMatchObject([
    {
      uuid: runId,
      status: 'cancelled',
      status_reason: 'user_cancelled',
      finished_at: expect.any(String),
    },
  ]);
  expect(await api(request, 'GET', path)).toMatchObject({
    status: 'active',
    next_run_at: expect.any(String),
  });
});

async function recordRun(
  request: APIRequestContext,
  id: string,
  text: string,
  reply: string,
) {
  const run = await api(request, 'POST', workflows + '/' + id + '/test', {
    text,
  });
  expect(run).toMatchObject({ status: 'completed', replies: [reply] });
  return run.execution_uuid as string;
}

test('switch workflow runs and inspect the reply saved before an edit', async ({
  page,
  request,
}) => {
  const name = 'Parcel pickup';
  const { workflow } = await api(
    request,
    'POST',
    workflows,
    replyWorkflow(name, 'Desk 42'),
  );
  const id = workflow.uuid;
  const first = await recordRun(request, id, 'Order A', 'Desk 42');
  await api(
    request,
    'PUT',
    workflows + '/' + id,
    replyWorkflow(name, 'Desk 83'),
  );
  const last = await recordRun(request, id, 'Order B', 'Desk 83');
  expect(last).not.toBe(first);
  await openApp(page, '/home/workflows?id=' + id);
  await page.getByRole('tab', { name: 'Runs', exact: true }).click();
  const rows = page.getByTestId('workflow-execution-row');
  await expect(rows).toHaveCount(2);
  const detail = page.getByTestId('workflow-execution-detail');
  await expect(detail).toContainText('Order B');
  const answer = detail.getByRole('button', { name: /Answer/ });
  await answer.click();
  await expect(detail).toContainText('Desk 83');
  await answer.click();
  const older = rows.filter({ hasText: 'Order A' });
  await older.click();
  await expect(older).toHaveAttribute('aria-pressed', 'true');
  await expect(detail).toContainText('Order A');
  await answer.click();
  await expect(detail).toContainText('Desk 42');
  await expect(detail).not.toContainText('Desk 83');
});

test('open a bookmarked workflow run outside the first page and page back', async ({
  page,
  request,
}) => {
  const { workflow } = await api(
    request,
    'POST',
    workflows,
    replyWorkflow('Parcel archive', 'Filed'),
  );
  const id = workflow.uuid;
  const oldest = await recordRun(request, id, 'First parcel', 'Filed');
  // The list holds twenty entries. A bookmarked run can be absent from it.
  for (let index = 1; index <= 20; index++) {
    await recordRun(request, id, 'Box ' + index, 'Filed');
  }
  await openApp(page, '/home/workflows?id=' + id + '&tab=logs&run=' + oldest);
  const history = page.getByRole('region', { name: 'Runs' });
  const rows = history.getByTestId('workflow-execution-row');
  await expect(rows).toHaveCount(20);
  await expect(rows.filter({ hasText: 'First parcel' })).toHaveCount(0);
  const detail = history.getByTestId('workflow-execution-detail');
  await expect(detail).toContainText('First parcel');
  const next = history.getByRole('button', { name: 'Next' });
  const previous = history.getByRole('button', { name: 'Previous' });
  await expect(previous).toBeDisabled();
  await next.click();
  await expect(rows).toHaveCount(1);
  await expect(rows).toContainText('First parcel');
  await expect(rows).toHaveAttribute('aria-pressed', 'true');
  await expect(next).toBeDisabled();
  await previous.click();
  await expect(rows).toHaveCount(20);
  await expect(rows.first()).toContainText('Box 20');
  await expect(previous).toBeDisabled();
  await expect(detail).toContainText('First parcel');
});

test('refresh workflow history after a schedule finishes and match its receipt', async ({
  page,
  request,
}) => {
  const { workflow } = await api(
    request,
    'POST',
    workflows,
    replyWorkflow('Delivery labels', 'Label {{ start.text }}'),
  );
  const id = workflow.uuid;
  await recordRun(request, id, 'Sample', 'Label Sample');
  await openApp(page, '/home/workflows?id=' + id + '&tab=logs');
  const history = page.getByRole('region', { name: 'Runs' });
  const rows = history.getByTestId('workflow-execution-row');
  await expect(rows).toHaveCount(1);
  await expect(rows).toContainText('Test run');
  const task = await scheduleWorkflow(request, 'Parcel Q53', id);
  const path = schedules + '/' + task.uuid;
  const { uuid } = await api(request, 'POST', path + '/trigger');
  const runs = async () => (await api(request, 'GET', path + '/runs')).runs;
  await expect
    .poll(runs, { timeout: 15_000 })
    .toMatchObject([{ uuid, status: 'completed' }]);
  const receipt = JSON.parse((await runs())[0].result_summary);
  expect(receipt).toMatchObject({
    workflow_uuid: id,
    output: 'Label Parcel Q53',
    step_count: 2,
  });
  await history.getByRole('button', { name: 'Refresh' }).click();
  await expect(rows).toHaveCount(2);
  await expect(rows.first()).toContainText('Schedule');
  const detail = history.getByTestId('workflow-execution-detail');
  await expect(detail).toContainText('Parcel Q53');
  await expect(detail).toContainText('Steps (2)');
  await detail.getByRole('button', { name: /Answer/ }).click();
  await expect(detail).toContainText(receipt.output);
  const { execution } = await api(
    request,
    'GET',
    workflows + '/' + id + '/executions/' + receipt.execution_uuid,
  );
  expect(execution).toMatchObject({
    trigger: 'schedule',
    status: 'completed',
    input_text: task.name,
    steps: [
      { node_id: 'start' },
      { node_id: 'answer', inputs: { text: receipt.output } },
    ],
  });
});
