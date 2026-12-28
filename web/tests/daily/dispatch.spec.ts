import {
  expect,
  test,
  type APIRequestContext,
  type Page,
} from '@playwright/test';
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

async function runNow(page: Page, id: string, name: string, failure = false) {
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
  const dialog = page.getByRole('dialog', { name: 'New schedule' });
  await dialog.getByLabel('Name').fill(name);
  await dialog.getByRole('radio', { name: /Send a fixed message/ }).click();
  const save = dialog.getByRole('button', { name: 'Save' });
  await save.click();
  await expect(dialog.getByRole('status')).toContainText(
    'Choose the bot that sends it.',
  );
  expect((await api(request, 'GET', schedules)).schedules).not.toContainEqual(
    expect.objectContaining({ name }),
  );
  await dialog.getByText('Repeat', { exact: true }).click();
  await dialog.getByRole('combobox', { name: 'Bot' }).click();
  await page.getByRole('option', { name: /Delivery desk/ }).click();
  await dialog.getByRole('combobox', { name: 'Target ID' }).click();
  await page
    .getByTestId('session-picker')
    .getByRole('option', { name: /design/ })
    .click();
  await dialog.getByLabel('Message').fill('Review drawings');
  await save.click();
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
