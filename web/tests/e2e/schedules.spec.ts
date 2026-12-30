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
    owner_ref: 'report',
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
  daily: [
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

async function openSchedules(
  page: Page,
  readOnly = false,
  extraRoutes?: () => Promise<void>,
) {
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
    reply(route, {
      agents: [{ uuid: 'writer', name: 'Summary writer', kind: 'agent' }],
    }),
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
              task.status !== 'archived' ||
              searchParams.get('include_archived') === 'true',
          ),
        });
      }
      if (id === 'preview' && method === 'POST') {
        const draft = request.postDataJSON();
        const configured = {
          daily:
            draft.schedule_type === 'cron' &&
            draft.cron_expression === '30 2 * * *' &&
            draft.timezone === 'America/New_York',
          interval:
            draft.schedule_type === 'interval' &&
            draft.interval_seconds === 900,
          once:
            draft.schedule_type === 'once' &&
            draft.run_at === '2030-04-01T12:00:00.000Z',
        };
        const kind = (
          Object.keys(configured) as Array<keyof typeof configured>
        ).find((key) => configured[key]);
        return reply(route, {
          next_runs: kind ? previewDates[kind] : [],
          warning: kind === 'daily' ? warning : null,
        });
      }
      if (!id && method === 'POST') {
        const created = {
          ...request.postDataJSON(),
          uuid: 'created',
          can_edit_sandbox_group: true,
          owner_type: 'user',
          enabled: true,
          status: 'active',
        };
        tasks.push(created);
        return reply(route, created);
      }
      const task = tasks.find((item) => item.uuid === id);
      if (task) {
        if (!operation && method === 'GET') return reply(route, task);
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
            status: 'running',
          });
        }
        if (method === 'GET' && operation === 'runs') {
          return reply(route, {
            runs: [
              {
                uuid: 'run-summary',
                task_uuid: id,
                status: 'completed',
                trigger_source: 'schedule',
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
  await extraRoutes?.();
  await page.goto(path);
  await expect(row(page, 'Morning summary')).toBeVisible();
  return requests;
}

function row(page: Page, name: string) {
  return page.getByTestId('schedule-row').filter({ hasText: name });
}

async function menu(page: Page, item: Locator, action: string) {
  await item.getByRole('button', { name: 'More' }).click();
  await page.getByRole('menuitem', { name: action }).click();
}

async function choose(
  scope: Locator,
  page: Page,
  label: string,
  option: string,
) {
  await scope.getByRole('combobox', { name: label }).click();
  await page.getByRole('option', { name: option }).click();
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

// Preview times are shown in the schedule's own time zone.
const shown = (date: string, timeZone = 'UTC') =>
  new Date(date).toLocaleString('en-US', {
    timeZone,
    year: 'numeric',
    month: 'numeric',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });

test.use({ timezoneId: 'UTC', locale: 'en-US' });

test('phone task filters remain visible without scrolling beyond the list', async ({
  page,
}) => {
  await page.setViewportSize({ width: 350, height: 850 });
  await openSchedules(page);
  const tabs = page
    .getByRole('tablist')
    .filter({ has: page.getByRole('tab', { name: /Archived/i }) });
  await expect(tabs.getByRole('tab')).toHaveCount(6);
  expect(
    await tabs.evaluate((el) => el.scrollWidth - el.clientWidth),
  ).toBeLessThanOrEqual(1);
  await expect(tabs.getByRole('tab', { name: /Archived/i })).toBeInViewport();
  await expect(row(page, 'Morning summary')).toHaveCSS(
    'border-bottom-width',
    '0px',
  );
});

test('list reads cadences and five-dot histories without fetching runs per row', async ({
  page,
}) => {
  const requests = await openSchedules(page);
  for (const [name, cadence, dots] of [
    [
      'Morning summary',
      'Weekdays at 09:00',
      ['completed', 'failed', 'running', 'interrupted', 'completed'],
    ],
    [
      'Hourly cleanup',
      'Every hour',
      ['empty', 'empty', 'empty', 'empty', 'completed'],
    ],
    ['Annual export', 'Once at', ['empty', 'empty', 'empty', 'empty', 'empty']],
  ] as const) {
    const item = row(page, name);
    await expect(item.getByText(cadence, { exact: false })).toBeVisible();
    const strip = item.getByLabel('Recent runs').getByRole('listitem');
    await expect(strip).toHaveCount(5);
    expect(
      await strip.evaluateAll((nodes) =>
        nodes.map((node) => node.getAttribute('aria-label')),
      ),
    ).toEqual(dots);
  }
  await expect(
    row(page, 'Annual export').getByText('Cooling down'),
  ).toBeVisible();
  await expect(
    row(page, 'Annual export').getByText('Workflow', { exact: true }),
  ).toBeVisible();
  expect(runReads(requests)).toHaveLength(0);
});

test('views, source filter and search narrow the list', async ({ page }) => {
  await openSchedules(page);
  await page.getByRole('tab', { name: /Paused/ }).click();
  await expect(row(page, 'Hourly cleanup')).toBeVisible();
  await expect(row(page, 'Morning summary')).toHaveCount(0);
  await page.getByRole('tab', { name: /Needs attention/ }).click();
  await expect(row(page, 'Annual export')).toBeVisible();
  await expect(row(page, 'Hourly cleanup')).toHaveCount(0);
  await page.getByRole('tab', { name: /All/ }).click();
  await choose(page.locator('body'), page, 'Source', 'Plugin');
  await expect(row(page, 'Hourly cleanup')).toBeVisible();
  await expect(row(page, 'Morning summary')).toHaveCount(0);
  await choose(page.locator('body'), page, 'Source', 'Workflow');
  await page.getByPlaceholder('Search schedules').fill('  CleAn  ');
  await expect(
    page.getByText('No schedules match these filters.'),
  ).toBeVisible();
  await choose(page.locator('body'), page, 'Source', 'All sources');
  await expect(row(page, 'Hourly cleanup')).toBeVisible();
  await expect(row(page, 'Annual export')).toHaveCount(0);
  await expect(row(page, 'Morning summary')).toHaveCount(0);
});

for (const kind of ['daily', 'interval', 'once'] as const) {
  test(`previews and creates a ${kind} Agent schedule`, async ({ page }) => {
    const requests = await openSchedules(page);
    await page.getByRole('button', { name: 'New schedule' }).click();
    const flow = page.locator('[data-create-flow]');
    const next = flow.getByRole('button', { name: 'Next', exact: true });
    const name = 'Created ' + kind;
    await flow.getByLabel('Name').fill(name);
    await flow.getByRole('radio', { name: /Run in the background/ }).click();
    await next.click();
    const timezone = kind === 'daily' ? 'America/New_York' : 'UTC';
    await flow.getByRole('combobox', { name: 'Time zone' }).click();
    await page.getByPlaceholder('Search time zones').fill(timezone);
    await page.getByRole('option', { name: timezone, exact: true }).click();
    const cadence =
      kind === 'daily'
        ? { schedule_type: 'cron', cron_expression: '30 2 * * *' }
        : kind === 'interval'
          ? { schedule_type: 'interval', interval_seconds: 900 }
          : { schedule_type: 'once', run_at: '2030-04-01T12:00:00.000Z' };
    if (kind === 'daily') {
      await flow.getByLabel('At', { exact: true }).fill('02:30');
    } else if (kind === 'interval') {
      await flow.getByRole('radio', { name: 'Repeat' }).click();
      await flow.getByLabel('Every', { exact: true }).fill('15');
      await choose(flow, page, 'Unit', 'minutes');
    } else {
      await flow.getByRole('radio', { name: 'Once' }).click();
      await flow.getByLabel('Run at').fill('2030-04-01T12:00');
    }

    await expect
      .poll(() => callsTo(requests, 'POST', '/preview').at(-1)?.postDataJSON())
      .toMatchObject({ timezone, count: 3, ...cadence });
    await expect(
      flow.getByTestId('schedule-preview').getByRole('listitem'),
    ).toHaveText(previewDates[kind].map((date) => shown(date, timezone)));
    if (kind === 'daily') await expect(flow.getByText(warning)).toBeVisible();
    await next.click();
    await choose(flow, page, 'Agent', 'Summary writer');
    await flow.getByLabel('Task', { exact: true }).fill('Publish report');
    await next.click();
    await expect(flow.getByText(timezone, { exact: true })).toBeVisible();
    await expect(flow.getByText('Publish report')).toBeVisible();
    expect(callsTo(requests, 'POST', '')).toHaveLength(0);
    await flow.getByRole('button', { name: 'Create', exact: true }).click();
    await expect(row(page, name)).toBeVisible();
    const creates = callsTo(requests, 'POST', '');
    expect(creates).toHaveLength(1);
    const body = creates[0].postDataJSON();
    expect(body.owner_type).toBeUndefined();
    expect(body).toMatchObject({
      name,
      timezone,
      ...cadence,
      action_spec: {
        type: 'agent',
        agent_uuid: 'writer',
        prompt_template: 'Publish report',
        conversation_mode: 'isolated',
        response_delivery: { mode: 'none' },
      },
    });
  });
}

test('background Agent schedules validate, save and clear a sandbox group', async ({
  page,
}) => {
  const requests = await openSchedules(page);
  await page.getByRole('button', { name: 'New schedule' }).click();
  const flow = page.locator('[data-create-flow]');
  const next = flow.getByRole('button', { name: 'Next', exact: true });
  await flow.getByLabel('Name').fill('Shared reports');
  const group = flow.getByLabel('Shared sandbox group (optional)');
  await expect(group).toHaveCount(0);
  await flow.getByRole('radio', { name: /Run in the background/ }).click();
  await next.click();
  await next.click();
  await choose(flow, page, 'Agent', 'Summary writer');
  await flow.getByLabel('Task', { exact: true }).fill('Publish report');
  await group.fill('daily/bad');
  await next.click();
  await expect(flow.getByRole('status')).toContainText('1–128');
  await expect(group).toBeFocused();
  await expect(group).toHaveAttribute('aria-invalid', 'true');
  await expect(group).toHaveAccessibleDescription(/1–128/);
  expect(callsTo(requests, 'POST', '')).toHaveLength(0);
  await group.fill(' reports.daily ');
  await next.click();
  await flow.getByRole('button', { name: 'Create', exact: true }).click();
  await expect(row(page, 'Shared reports')).toBeVisible();
  expect(
    callsTo(requests, 'POST', '')[0].postDataJSON().action_spec.sandbox_group,
  ).toBe('reports.daily');
  await menu(page, row(page, 'Shared reports'), 'Edit');
  const edit = page.getByRole('dialog', { name: 'Edit schedule' });
  await expect(edit.getByRole('tab', { name: 'When' })).toHaveAttribute(
    'data-state',
    'active',
  );
  await edit.getByRole('tab', { name: 'What to do' }).click();
  const savedGroup = edit.getByLabel('Shared sandbox group (optional)');
  await expect(savedGroup).toHaveValue('reports.daily');
  await savedGroup.fill('');
  await edit.getByRole('button', { name: 'Save' }).click();
  await expect(edit).toBeHidden();
  expect(
    callsTo(requests, 'PUT', '/created')[0].postDataJSON().action_spec,
  ).not.toHaveProperty('sandbox_group');
});

test('another member cannot edit, resume or run a shared sandbox schedule', async ({
  page,
}) => {
  const task = {
    ...schedules[0],
    status: 'paused',
    enabled: false,
    can_edit_sandbox_group: false,
    action_spec: { ...schedules[0].action_spec, sandbox_group: 'reports' },
  };
  await openSchedules(page, false, async () => {
    await page.route(
      (url) => url.pathname === api,
      (route) => reply(route, { schedules: [task] }),
    );
  });
  const item = row(page, task.name);
  const sheet = page.getByRole('dialog', { name: task.name });
  for (const name of ['Run now', 'Resume']) {
    await expect(item.getByRole('button', { name })).toBeDisabled();
  }
  await item.getByRole('button', { name: 'More' }).click();
  await expect(page.getByRole('menuitem', { name: 'Edit' })).toBeDisabled();
  await page.keyboard.press('Escape');
  await item.click();
  for (const name of ['Run now', 'Resume', 'Edit']) {
    await expect(sheet.getByRole('button', { name })).toBeDisabled();
  }
  await expect(sheet.getByText('reports')).toHaveCount(0);
});

test('saving explains what is missing instead of sending an incomplete task', async ({
  page,
}) => {
  const requests = await openSchedules(page);
  await page.getByRole('button', { name: 'New schedule' }).click();
  const flow = page.locator('[data-create-flow]');
  const next = flow.getByRole('button', { name: 'Next', exact: true });
  await next.click();
  await expect(flow.getByRole('status')).toHaveText(
    'Give the schedule a name.',
  );
  await flow.getByLabel('Name').fill('Reminder');
  await flow.getByRole('radio', { name: /Send a fixed message/ }).click();
  await next.click();
  await next.click();
  await expect(flow.getByRole('status')).toHaveText(
    'Create a bot first to send messages.',
  );
  await expect(flow.getByRole('link', { name: 'Create Bot' })).toHaveAttribute(
    'href',
    '/home/bots?id=new',
  );
  await expect(next).toBeDisabled();
  await expect(flow.getByRole('combobox', { name: 'Target ID' })).toHaveCount(
    0,
  );
  await page.route('**/api/v1/platform/bots', (route) =>
    reply(route, { bots: [{ uuid: 'bot', name: 'New bot', adapter: 'x' }] }),
  );
  await flow.getByRole('button', { name: 'Refresh' }).click();
  await expect(next).toBeEnabled();
  await next.click();
  await expect(flow.getByRole('status')).toHaveText(
    'Choose the bot that sends it.',
  );
  await expect(flow.getByRole('combobox', { name: 'Bot' })).toBeFocused();
  await expect(
    flow.getByRole('combobox', { name: 'Target ID' }),
  ).toBeDisabled();
  await choose(flow, page, 'Bot', 'New bot');
  await expect(flow.getByRole('combobox', { name: 'Target ID' })).toBeEnabled();
  await flow.getByRole('button', { name: 'Back' }).click();
  await flow.getByRole('button', { name: 'Back' }).click();
  await expect(flow.getByLabel('Name')).toHaveValue('Reminder');
  expect(callsTo(requests, 'POST', '')).toHaveLength(0);
});

test('editing a plugin schedule sends only the changed interval and metadata', async ({
  page,
}) => {
  const requests = await openSchedules(page);
  await menu(page, row(page, 'Hourly cleanup'), 'Edit');
  const dialog = page.getByRole('dialog', { name: 'Edit schedule' });
  await expect(dialog.getByText('cleanup', { exact: true })).toBeVisible();
  await dialog.getByLabel('Name').fill('Weekly cleanup');
  await dialog.getByLabel('Every', { exact: true }).fill('168');
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(row(page, 'Weekly cleanup')).toBeVisible();
  const puts = callsTo(requests, 'PUT', '/cleanup');
  expect(puts).toHaveLength(1);
  expect(puts[0].postDataJSON()).toEqual({
    name: 'Weekly cleanup',
    description: '',
    interval_seconds: 604800,
  });
  await row(page, 'Weekly cleanup').click();
  await expect(
    page.getByRole('dialog').getByText('Plugin · cleaner-installation'),
  ).toBeVisible();
});

test('pause, resume, run now, archive and delete operate on the chosen schedule', async ({
  page,
}) => {
  const requests = await openSchedules(page);
  const item = row(page, 'Morning summary');
  await item.getByRole('button', { name: 'Pause' }).click();
  await expect(item.getByText('Paused', { exact: true })).toBeVisible();
  await item.getByRole('button', { name: 'Resume' }).click();
  await expect(item.getByText('Active', { exact: true })).toBeVisible();
  await item.getByRole('button', { name: 'Run now' }).click();
  await expect(page.getByText('Started. Follow it under Runs.')).toBeVisible();
  await menu(page, item, 'Archive');
  await page
    .getByRole('alertdialog')
    .getByRole('button', { name: 'Archive' })
    .click();
  await expect(item).toHaveCount(0);
  await page.getByRole('tab', { name: /Archived/ }).click();
  await expect(item.getByText('Archived', { exact: true })).toBeVisible();
  await menu(page, item, 'Delete');
  await page
    .getByRole('alertdialog')
    .getByRole('button', { name: 'Delete' })
    .click();
  await expect(item).toHaveCount(0);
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

test('schedule tabs stay in place and keyboard focus follows the last run shortcut', async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 568 });
  await openSchedules(page);
  await row(page, 'Annual export')
    .getByRole('button', { name: 'Annual export' })
    .click();
  const sheet = page.getByRole('dialog', { name: /Annual export/ });
  await expect(sheet.getByRole('button', { name: 'More' })).toHaveCount(0);
  const runs = sheet.getByRole('tab', { name: 'Runs' });
  const before = (await runs.boundingBox())!;
  await sheet.getByRole('button', { name: /Last run/ }).press('Enter');
  await expect(runs).toBeFocused();
  await expect(runs).toHaveAttribute('aria-selected', 'true');
  expect((await runs.boundingBox())!.y).toBeCloseTo(before.y, 0);
  await runs.press('ArrowLeft');
  await expect(sheet.getByRole('tab', { name: 'Overview' })).toBeFocused();
  await expect(sheet.getByRole('button', { name: 'Edit' })).toBeVisible();
});

test('the runs tab fetches only the chosen history and pairs targets with their status', async ({
  page,
}) => {
  const requests = await openSchedules(page);
  expect(runReads(requests)).toHaveLength(0);
  await menu(page, row(page, 'Morning summary'), 'Runs');
  const sheet = page.getByRole('dialog', { name: /Morning summary/ });
  await expect(sheet.getByRole('tab', { name: 'Runs' })).toHaveAttribute(
    'data-state',
    'active',
  );
  for (const [target, status] of [
    ['group:engineering', 'Sent'],
    ['user:oncall', 'Failed'],
  ]) {
    await expect(
      sheet.getByText(target).locator('..').getByText(status, { exact: true }),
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
  for (const name of ['Pause', 'Resume', 'Run now', 'More']) {
    await expect(page.getByRole('button', { name, exact: true })).toHaveCount(
      0,
    );
  }
  await row(page, 'Hourly cleanup')
    .getByRole('button', { name: 'Runs' })
    .click();
  await expect(
    page.getByRole('dialog', { name: /Hourly cleanup/ }),
  ).toBeVisible();
});

test('the chat to message is picked from the bot’s recent chats', async ({
  page,
}) => {
  const routes = async () => {
    await page.route('**/api/v1/platform/bots', (route) =>
      reply(route, {
        bots: [{ uuid: 'support', name: 'Support bot', adapter: 'x' }],
      }),
    );
    await page.route('**/api/v1/monitoring/session-candidates**', (route) => {
      const url = new URL(route.request().url());
      expect(url.searchParams.getAll('botId')).toEqual(['support']);
      return reply(route, {
        candidates: [
          {
            bot_uuid: 'support',
            bot_name: 'Support bot',
            platform: null,
            session: 'group_engineering',
            type: 'group',
            id: 'engineering',
            display_name: null,
            last_sender_name: 'Ana',
            last_active: '2030-03-09T07:00:00Z',
            message_count: 4,
          },
        ],
        total: 1,
        limit: 200,
        offset: 0,
      });
    });
  };
  const requests = await openSchedules(page, false, routes);
  await page.getByRole('button', { name: 'New schedule' }).click();
  const flow = page.locator('[data-create-flow]');
  const next = flow.getByRole('button', { name: 'Next', exact: true });
  await flow.getByLabel('Name').fill('Standup');
  await flow.getByRole('radio', { name: /Send a fixed message/ }).click();
  await next.click();
  await next.click();
  await choose(flow, page, 'Bot', 'Support bot');
  await flow.getByRole('combobox', { name: 'Target ID' }).click();
  const picker = page.getByTestId('session-picker');
  await expect(picker.getByRole('option')).toContainText('last: Ana');
  await picker.getByRole('option', { name: /Group engineering/ }).click();
  await expect(flow.getByRole('combobox', { name: 'Target ID' })).toContainText(
    'group_engineering',
  );
  await flow.getByLabel('Message').fill('Standup in 10 minutes');
  await next.click();
  await flow.getByRole('button', { name: 'Create', exact: true }).click();
  await expect(row(page, 'Standup')).toBeVisible();
  expect(callsTo(requests, 'POST', '')[0].postDataJSON()).toMatchObject({
    action_spec: {
      bot_uuid: 'support',
      target: { target_type: 'group', target_id: 'engineering' },
    },
  });
});

test('a mobile shortcut keeps entries when stepping back and cancels without creating', async ({
  page,
}) => {
  const requests = await openSchedules(page);
  await page.setViewportSize({ width: 375, height: 780 });
  await page.goto(path + '?action=create');
  const flow = page.locator('[data-create-flow]');
  const next = flow.getByRole('button', { name: 'Next', exact: true });
  const back = flow.getByRole('button', { name: 'Back', exact: true });
  await flow.getByLabel('Name').fill('Weekly report');
  await flow.getByRole('radio', { name: /Run in the background/ }).click();
  await next.click();
  await flow.getByLabel('At', { exact: true }).fill('');
  await next.click();
  await expect(flow.getByRole('status')).toHaveText(
    'These time settings are not valid.',
  );
  await flow.getByLabel('At', { exact: true }).fill('11:45');
  await next.click();
  await choose(flow, page, 'Agent', 'Summary writer');
  await flow.getByLabel('Task', { exact: true }).fill('Weekly progress');
  await next.click();
  await expect(flow.getByText(/Every day at 11:45/)).toBeVisible();
  await flow.getByRole('button', { name: 'Advanced' }).click();
  await flow.getByLabel('Timeout (minutes)').fill('9');
  await back.click();
  await expect(flow.getByLabel('Task', { exact: true })).toHaveValue(
    'Weekly progress',
  );
  await next.click();
  await expect(flow.getByText('9', { exact: true })).toBeVisible();
  expect(
    await flow.evaluate((node) => node.scrollWidth <= node.clientWidth),
  ).toBe(true);
  await flow.getByRole('button', { name: 'Cancel' }).click();
  await expect(flow).toHaveCount(0);
  expect(callsTo(requests, 'POST', '')).toHaveLength(0);
});

test('read-only users cannot open the schedule creation shortcut', async ({
  page,
}) => {
  await openSchedules(page, true);
  await page.goto(path + '?action=create');
  await expect(page).toHaveURL(path);
  await expect(row(page, 'Morning summary')).toBeVisible();
  await expect(page.locator('[data-create-flow]')).toHaveCount(0);
});

test('a new cadence clears old preview dates before requesting the next preview', async ({
  page,
}) => {
  await openSchedules(page);
  await page.route('**/api/v1/schedules/preview', (route) =>
    reply(route, { next_runs: previewDates.daily }),
  );
  await page.getByRole('button', { name: 'New schedule' }).click();
  const flow = page.locator('[data-create-flow]');
  await flow.getByLabel('Name').fill('Check the preview');
  await flow.getByRole('button', { name: 'Next', exact: true }).click();
  const runs = flow.getByTestId('schedule-preview').getByRole('listitem');
  await expect(runs).toHaveCount(3);
  await page.route('**/api/v1/schedules/preview', (route) =>
    reply(route, { next_runs: previewDates.once }),
  );
  await flow.getByLabel('At', { exact: true }).fill('15:12');
  expect(await runs.count()).toBe(0);
  await expect(runs).toHaveCount(1);
});

test('a workflow run shows the reply and retains its raw summary on demand', async ({
  page,
}) => {
  const result = JSON.stringify({
    workflow_uuid: 'report',
    execution_uuid: 'execution-1',
    replies: ['42 units available'],
    steps: [],
  });
  await openSchedules(page, false, async () => {
    await page.route('**/api/v1/schedules/export/runs**', (route) =>
      reply(route, {
        runs: [
          {
            uuid: 'output',
            task_uuid: 'export',
            status: 'completed',
            result_summary: result,
            targets: [{ target_index: 0, status: 'completed' }],
          },
          {
            uuid: 'legacy',
            task_uuid: 'export',
            status: 'completed',
            result_summary: 'Legacy output',
          },
        ],
      }),
    );
  });
  await menu(page, row(page, 'Annual export'), 'Runs');
  const sheet = page.getByRole('dialog', { name: /Annual export/ });
  await expect(
    sheet.getByText('42 units available', { exact: true }),
  ).toBeVisible();
  await expect(sheet.getByText('Legacy output', { exact: true })).toBeVisible();
  await expect(sheet.getByText(':', { exact: true })).toHaveCount(0);
  await expect(sheet.getByText(result, { exact: true })).toBeHidden();
  await sheet.getByText('Raw data', { exact: true }).click();
  await expect(sheet.getByText(result, { exact: true })).toBeVisible();
});
