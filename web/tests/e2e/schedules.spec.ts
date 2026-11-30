import {
  expect,
  test,
  type Locator,
  type Page,
  type Request,
  type Route,
} from '@playwright/test';
import type { ScheduledTask } from '@/app/infra/entities/schedule';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

const api = '/api/v1/schedules';
const path = '/home/schedules';
const warning = 'DST transition skips a local occurrence.';
const pluginAction = {
  type: 'plugin_handler',
  installation_uuid: 'cleaner-installation',
  handler_key: 'cleanup',
  payload: { keep_days: 7 },
};
const schedules: ScheduledTask[] = [
  {
    uuid: 'summary',
    name: 'Morning summary',
    enabled: true,
    owner_type: 'user',
    status: 'active',
    schedule_type: 'cron',
    cron_expression: '0 9 * * 1-5',
    timezone: 'UTC',
    action_type: 'agent',
    action_spec: {
      type: 'agent',
      agent_uuid: 'writer',
      prompt_template: 'Summarize',
      conversation_mode: 'isolated',
    },
    recent_runs_json: [
      'completed',
      'failed',
      'running',
      'interrupted',
      'completed',
    ].map((status) => ({ status })),
  },
  {
    uuid: 'cleanup',
    name: 'Hourly cleanup',
    enabled: false,
    owner_type: 'plugin',
    owner_ref: 'cleaner-installation',
    status: 'paused',
    schedule_type: 'interval',
    interval_seconds: 3600,
    timezone: 'UTC',
    action_type: 'plugin_handler',
    action_spec: pluginAction,
    recent_runs_json: [{ status: 'completed' }],
  },
  {
    uuid: 'export',
    name: 'Annual export',
    enabled: true,
    owner_type: 'workflow',
    status: 'active',
    circuit_state: 'open',
    schedule_type: 'once',
    run_at: '2030-04-01T12:00:00Z',
    timezone: 'UTC',
    action_type: 'workflow',
    action_spec: {
      type: 'workflow',
      workflow_uuid: 'report',
      start_step_id: 'start',
    },
    recent_runs_json: [],
  },
];
const previewDates = {
  cron: [
    '2030-03-09T07:30:00Z',
    '2030-03-11T06:30:00Z',
    '2030-03-12T06:30:00Z',
  ],
  interval: [
    '2030-03-09T07:00:00Z',
    '2030-03-09T07:15:00Z',
    '2030-03-09T07:30:00Z',
  ],
  once: ['2030-04-01T12:00:00Z'],
};

function reply(route: Route, data: unknown) {
  return route.fulfill({
    json: { code: 0, message: 'ok', data, timestamp: Date.now() },
  });
}

async function openSchedules(page: Page, readOnly = false) {
  const workspace = makeWorkspaceEntry(
    'workspace-playwright',
    'Playwright Workspace',
    'local',
  );
  if (readOnly) {
    workspace.membership.role = 'viewer';
    workspace.permissions = ['workspace.view', 'resource.view'];
  }
  await installLangBotApiMocks(page, {
    authenticated: true,
    workspaces: [workspace],
  });
  await page.route('**/api/v1/agents', (route) =>
    reply(route, { agents: [{ uuid: 'writer', name: 'Summary writer' }] }),
  );

  let tasks = structuredClone(schedules);
  const requests: Request[] = [];
  await page.route(
    (url) => url.pathname === api || url.pathname.startsWith(api + '/'),
    (route) => {
      const request = route.request();
      requests.push(request);
      const { pathname, searchParams } = new URL(request.url());
      const [id, operation] = pathname.slice(api.length + 1).split('/');
      const method = request.method();
      if (!id && method === 'GET') {
        return reply(route, {
          schedules: tasks.filter(
            (task) =>
              (task.status !== 'archived' ||
                searchParams.get('include_archived') === 'true') &&
              (!searchParams.has('status') ||
                task.status === searchParams.get('status')) &&
              (!searchParams.has('owner_type') ||
                task.owner_type === searchParams.get('owner_type')),
          ),
        });
      }
      if (id === 'preview' && method === 'POST') {
        const draft = request.postDataJSON();
        const type: ScheduledTask['schedule_type'] = draft.schedule_type;
        const configured = {
          cron:
            draft.cron_expression === '30 2 * * *' &&
            draft.timezone === 'America/New_York',
          interval: draft.interval_seconds === 900,
          once: draft.run_at === '2030-04-01T12:00:00.000Z',
        };
        return reply(route, {
          next_runs: configured[type] ? previewDates[type] : [],
          warning: type === 'cron' && configured.cron ? warning : null,
        });
      }
      if (!id && method === 'POST') {
        const created = {
          ...request.postDataJSON(),
          uuid: 'created',
          enabled: true,
          status: 'active',
        };
        tasks.push(created);
        return reply(route, created);
      }
      const task = tasks.find((item) => item.uuid === id);
      if (task) {
        if (!operation && method === 'PUT') {
          Object.assign(task, request.postDataJSON());
          return reply(route, task);
        }
        if (!operation && method === 'DELETE') {
          tasks = tasks.filter((item) => item !== task);
          return reply(route, { deleted: true });
        }
        if (
          method === 'POST' &&
          ['pause', 'resume', 'archive'].includes(operation)
        ) {
          task.status =
            operation === 'pause'
              ? 'paused'
              : operation === 'resume'
                ? 'active'
                : 'archived';
          return reply(route, task);
        }
        if (method === 'POST' && operation === 'trigger') {
          return reply(route, {
            uuid: 'triggered',
            task_uuid: id,
            status: 'queued',
          });
        }
        if (method === 'GET' && operation === 'runs') {
          return reply(route, {
            runs: [
              {
                uuid: 'run-summary',
                task_uuid: id,
                status: 'completed',
                targets: [
                  {
                    target_index: 0,
                    target_type: 'group',
                    target_id: 'engineering',
                    status: 'sent',
                  },
                  {
                    target_index: 1,
                    target_type: 'user',
                    target_id: 'oncall',
                    status: 'failed',
                  },
                ],
              },
            ],
          });
        }
      }
      throw new Error(
        'Unexpected schedule request: ' + method + ' ' + pathname,
      );
    },
  );
  await page.goto(path);
  await expect(row(page, 'Morning summary')).toBeVisible();
  return requests;
}

function row(page: Page, name: string) {
  return page.getByRole('button', { name, exact: false }).locator('..');
}

// The labels are siblings of their inputs in the schedule editor and filters.
function field(scope: Page | Locator, label: string) {
  return scope
    .getByText(label, { exact: true })
    .and(scope.locator('label'))
    .locator('+ :is(input,select,textarea)');
}

function callsTo(requests: Request[], method: string, suffix: string) {
  return requests.filter(
    (request) =>
      request.method() === method &&
      new URL(request.url()).pathname === api + suffix,
  );
}

function runReads(requests: Request[]) {
  return requests.filter(
    (request) =>
      request.method() === 'GET' &&
      new URL(request.url()).pathname.endsWith('/runs'),
  );
}

test.use({ timezoneId: 'UTC', locale: 'en-US' });

test('list uses cached five-dot histories without fetching runs per row', async ({
  page,
}) => {
  const requests = await openSchedules(page);
  for (const [name, cadence, dots] of [
    [
      'Morning summary',
      '0 9 * * 1-5',
      ['completed', 'failed', 'running', 'interrupted', 'completed'],
    ],
    [
      'Hourly cleanup',
      'Every 1h',
      ['completed', 'empty', 'empty', 'empty', 'empty'],
    ],
    ['Annual export', 'Once ·', ['empty', 'empty', 'empty', 'empty', 'empty']],
  ] as const) {
    const item = row(page, name);
    await expect(item.getByText(cadence, { exact: false })).toBeVisible();
    const strip = item.getByLabel('Recent runs').locator('svg');
    await expect(strip).toHaveCount(5);
    expect(
      await strip.evaluateAll((nodes) =>
        nodes.map((node) => node.getAttribute('aria-label')),
      ),
    ).toEqual(dots);
  }
  await expect(
    row(page, 'Annual export').getByText('Circuit open'),
  ).toBeVisible();
  expect(runReads(requests)).toHaveLength(0);
});

test('combines server status and owner filters with name search', async ({
  page,
}) => {
  await openSchedules(page);
  await field(page, 'Status').selectOption('active');
  await expect(row(page, 'Hourly cleanup')).toHaveCount(0);
  await expect(row(page, 'Morning summary')).toBeVisible();
  await expect(row(page, 'Annual export')).toBeVisible();
  await field(page, 'Owner').selectOption('workflow');
  await expect(row(page, 'Morning summary')).toHaveCount(0);
  await expect(row(page, 'Annual export')).toBeVisible();
  await field(page, 'Status').selectOption('paused');
  await expect(
    page.getByText('No schedules match these filters.'),
  ).toBeVisible();
  await field(page, 'Owner').selectOption('all');
  await expect(row(page, 'Hourly cleanup')).toBeVisible();
  await field(page, 'Status').selectOption('all');
  await expect(row(page, 'Morning summary')).toBeVisible();
  await page.getByPlaceholder('Search by name').fill('  CleAn  ');
  await expect(row(page, 'Hourly cleanup')).toBeVisible();
  await expect(row(page, 'Annual export')).toHaveCount(0);
  await expect(row(page, 'Morning summary')).toHaveCount(0);
});

for (const type of ['cron', 'interval', 'once'] as const) {
  test(`previews and creates a schedule with ${type} cadence`, async ({
    page,
  }) => {
    const requests = await openSchedules(page);
    await page.getByRole('button', { name: 'New schedule' }).click();
    const dialog = page.getByRole('dialog', { name: 'New schedule' });
    const name = 'Created ' + type;
    await field(dialog, 'Name').fill(name);
    await field(dialog, 'Agent').selectOption('writer');
    await field(dialog, 'Prompt').fill('Publish report');
    const timezone = type === 'cron' ? 'America/New_York' : 'UTC';
    await field(dialog, 'Time zone').fill(timezone);
    await field(dialog, 'Schedule type').selectOption(type);
    const cadence =
      type === 'cron'
        ? { cron_expression: '30 2 * * *' }
        : type === 'interval'
          ? { interval_seconds: 900 }
          : { run_at: '2030-04-01T12:00:00.000Z' };
    if (type === 'cron')
      await field(dialog, 'Cron expression').fill('30 2 * * *');
    if (type === 'interval')
      await field(dialog, 'Interval seconds').fill('900');
    if (type === 'once') await field(dialog, 'Run at').fill('2030-04-01T12:00');

    await expect
      .poll(() => callsTo(requests, 'POST', '/preview').at(-1)?.postDataJSON())
      .toMatchObject({
        schedule_type: type,
        timezone,
        count: 3,
        ...cadence,
      });
    const occurrences = previewDates[type].map((date) =>
      new Date(date).toLocaleString('en-US', { timeZone: 'UTC' }),
    );
    await expect(dialog.getByRole('listitem')).toHaveText(occurrences);
    if (type === 'cron') await expect(dialog.getByText(warning)).toBeVisible();
    await dialog.getByRole('button', { name: 'Save' }).click();
    await expect(row(page, name)).toBeVisible();
    const creates = callsTo(requests, 'POST', '');
    expect(creates).toHaveLength(1);
    expect(creates[0].postDataJSON()).toMatchObject({
      name,
      owner_type: 'user',
      schedule_type: type,
      timezone,
      ...cadence,
      action_spec: {
        type: 'agent',
        agent_uuid: 'writer',
        prompt_template: 'Publish report',
      },
    });
  });
}

test('editing a plugin schedule preserves its owner and complete handler spec', async ({
  page,
}) => {
  const requests = await openSchedules(page);
  await row(page, 'Hourly cleanup').getByTitle('Edit', { exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Edit schedule' });
  await field(dialog, 'Name').fill('Weekly cleanup');
  await field(dialog, 'Interval seconds').fill('604800');
  await dialog.getByRole('button', { name: 'Save' }).click();
  const updated = row(page, 'Weekly cleanup');
  await expect(updated).toBeVisible();
  const puts = callsTo(requests, 'PUT', '/cleanup');
  expect(puts).toHaveLength(1);
  expect(puts[0].postDataJSON()).toEqual({
    name: 'Weekly cleanup',
    description: '',
    schedule_type: 'interval',
    interval_seconds: 604800,
    timezone: 'UTC',
    action_type: 'plugin_handler',
    action_spec: pluginAction,
  });
  await updated.getByRole('button', { name: /Weekly cleanup/ }).click();
  await expect(page.getByText('plugin · cleaner-installation')).toBeVisible();
});

test('pause, resume, trigger, archive and delete operate on the selected schedule', async ({
  page,
}) => {
  const requests = await openSchedules(page);
  const item = row(page, 'Morning summary');
  await item.getByTitle('Pause').click();
  await expect(item.getByText('Paused', { exact: true })).toBeVisible();
  await item.getByTitle('Resume').click();
  await expect(item.getByText('Active', { exact: true })).toBeVisible();
  await item.getByTitle('Run now').click();
  await expect(page.getByText('Schedule triggered.')).toBeVisible();
  await item.getByTitle('Archive').click();
  await expect(item).toHaveCount(0);
  await page.getByRole('checkbox', { name: 'Include archived' }).check();
  await expect(item.getByText('Archived', { exact: true })).toBeVisible();
  page.once('dialog', (dialog) => dialog.accept());
  await item.getByTitle('Delete').click();
  await expect(item).toHaveCount(0);
  await expect(row(page, 'Hourly cleanup')).toBeVisible();
  expect(
    requests
      .filter((request) => request.method() !== 'GET')
      .map((request) => [
        request.method(),
        new URL(request.url()).pathname,
        request.postDataJSON(),
      ]),
  ).toEqual([
    ['POST', api + '/summary/pause', {}],
    ['POST', api + '/summary/resume', {}],
    ['POST', api + '/summary/trigger', {}],
    ['POST', api + '/summary/archive', {}],
    ['DELETE', api + '/summary', null],
  ]);
});

test('Runs drawer fetches only the selected history and pairs each target with its delivery status', async ({
  page,
}) => {
  const requests = await openSchedules(page);
  expect(runReads(requests)).toHaveLength(0);
  await row(page, 'Morning summary').getByTitle('Runs').click();
  const drawer = page.getByRole('dialog', { name: 'Morning summary · Runs' });
  for (const [target, status] of [
    ['group:engineering', 'sent'],
    ['user:oncall', 'failed'],
  ]) {
    await expect(
      drawer.getByText(target).locator('..').getByText(status, { exact: true }),
    ).toBeVisible();
  }
  expect(
    runReads(requests).map((request) => new URL(request.url()).pathname),
  ).toEqual([api + '/summary/runs']);
});

test('viewer can inspect schedules and has no management controls', async ({
  page,
}) => {
  await openSchedules(page, true);
  await expect(page.getByRole('button', { name: 'New schedule' })).toHaveCount(
    0,
  );
  for (const title of [
    'Edit',
    'Pause',
    'Resume',
    'Run now',
    'Archive',
    'Delete',
  ]) {
    await expect(page.getByTitle(title, { exact: true })).toHaveCount(0);
  }
  await expect(row(page, 'Hourly cleanup').getByTitle('Runs')).toBeVisible();
});
