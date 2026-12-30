import { expect, test, type Page } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

const response = (data: unknown) => ({ json: { code: 0, data } });
const items = [
  { uuid: 'chat', name: 'Answer library', kind: 'pipeline' },
  { uuid: 'agent', name: 'On call', kind: 'agent' },
  { uuid: 'plugin', name: 'Greeter', kind: 'event_processor' },
  { uuid: 'legacy', name: 'Help command', kind: 'command_processor' },
];
const bot = {
  uuid: 'operations',
  name: 'Team desk',
  description: 'Routes store questions',
  adapter: 'playwright-adapter',
  enable: true,
  adapter_config: {},
  event_bindings: [
    {
      target_type: 'pipeline',
      target_uuid: 'chat',
      enabled: true,
      event_pattern: 'message.received',
      filters: [{ field: 'chat_id', operator: 'eq', value: 'store-123' }],
    },
    {
      target_type: 'pipeline',
      target_uuid: 'chat',
      enabled: false,
      event_pattern: 'message.*',
    },
    {
      target_type: 'discard',
      target_uuid: 'agent',
      enabled: false,
      event_pattern: '*',
    },
  ],
  plugin_processors: [
    { processor_uuid: 'plugin', enabled: false },
    { processor_uuid: 'flow', kind: 'workflow', enabled: true },
  ],
  command_settings: {
    processors: [{ processor_uuid: 'legacy', enabled: true }],
  },
};
async function setup(page: Page) {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
    storage: { 'langbot-assistant-open': 'false' },
    monitoringData: {
      messages: ['status report', 'directory lookup'].map(
        (message_content, i) => ({
          id: String(i + 1),
          role: 'user',
          message_content,
          status: i ? 'error' : 'success',
          bot_id: bot.uuid,
          bot_name: bot.name,
          pipeline_id: 'chat',
          pipeline_name: 'Answer library',
          timestamp: '2026-09-25T13:00:00Z',
        }),
      ),
      llmCalls: [],
      toolCalls: [],
      errors: [],
      sessions: [],
      embeddingCalls: [],
      totalCount: {
        messages: 2,
        llmCalls: 0,
        toolCalls: 0,
        errors: 0,
        sessions: 0,
        embeddingCalls: 0,
      },
      overview: { total_messages: 2, active_sessions: 1, llm_calls: 0 },
    },
  });
  await page.route('**/api/v1/platform/bots', (r) =>
    r.fulfill(
      response({
        bots: [
          bot,
          // Keep the list large enough to offer search.
          ...['Standby', 'Planning', 'Archive'].map((name) => ({
            ...bot,
            uuid: name.toLowerCase(),
            name,
            enable: false,
            event_bindings: [],
            plugin_processors: [],
            command_settings: {},
          })),
        ],
      }),
    ),
  );
  await page.route('**/api/v1/platform/bots/operations', (r) =>
    r.fulfill(response({ bot })),
  );
  await page.route('**/api/v1/agents', (r) =>
    r.fulfill(response({ agents: items })),
  );
  await page.route('**/api/v1/workflows', (r) =>
    r.fulfill(response({ workflows: [{ name: 'Dispatch', uuid: 'flow' }] })),
  );
}

test('processor cards include disabled bindings, commands and listeners without duplicate bots or discard routes', async ({
  page,
}) => {
  await setup(page);
  await page.goto('/home/agents');
  const list = page.locator('[data-resource-index=pipelines]');
  await expect(list.getByRole('listitem')).toHaveCount(5);
  await list.getByRole('searchbox').fill('team desk');
  await expect(list.getByRole('listitem')).toHaveCount(4);
  await expect(list.getByRole('link', { name: 'On call' })).toHaveCount(0);
  await expect(list.getByText('+1', { exact: true })).toHaveCount(0);
  await list
    .getByRole('button', { name: 'Plugin processor', exact: true })
    .click();
  await expect(list.getByRole('listitem')).toHaveCount(1);
  await expect(list.getByRole('link', { name: 'Run history' })).toHaveAttribute(
    'href',
    '/home/agents?id=plugin&tab=logs',
  );
  await list.getByRole('button', { name: 'All', exact: true }).click();
  await expect(
    list
      .getByRole('listitem')
      .filter({ hasText: 'Dispatch' })
      .getByRole('link', { name: 'Run history' }),
  ).toHaveAttribute('href', '/home/workflows?id=flow&tab=logs');
});

test('bot cards count distinct processors and search all bindings except discard routes', async ({
  page,
}) => {
  await setup(page);
  await page.goto('/home/bots');
  const list = page.locator('[data-resource-index=bots]');
  const cards = list.getByRole('listitem');
  await expect(cards).toHaveCount(4);
  const desk = cards.filter({ hasText: bot.name });
  await expect(
    desk.getByText('4 linked processors', { exact: true }),
  ).toBeVisible();
  await expect(desk).not.toContainText('Answer library');
  await expect(desk).toContainText('Routes store questions');

  const search = list.getByRole('searchbox');
  for (const name of [
    'store-123',
    'Answer library',
    'Greeter',
    'Dispatch',
    'Help command',
  ]) {
    await search.fill(name);
    await expect(cards).toHaveCount(1);
    await expect(desk).toBeVisible();
  }
  await search.fill('On call');
  await expect(cards).toHaveCount(0);
});

test('bot history opens just the selected bot and the narrow list preserves legible timestamps and statuses', async ({
  page,
}) => {
  await setup(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/home/bots');
  const list = page.locator('[data-resource-index=bots]');
  await list.getByRole('button', { name: 'Enabled', exact: true }).click();
  await expect(list.getByRole('listitem')).toHaveCount(1);
  const request = page.waitForRequest((url) =>
    url.url().includes('/monitoring/executions?'),
  );
  await list.getByRole('link', { name: 'Run history' }).click();
  const params = new URL((await request).url()).searchParams;
  expect(params.getAll('botId')).toEqual(['operations']);
  expect(params.get('mode')).toBe('real');
  const records = page.getByTestId('dashboard-records');
  const rows = records.getByTestId('run-list').getByRole('button');
  await expect(rows).toHaveCount(2);
  for (const width of [390, 350, 768, 1360]) {
    await page.setViewportSize({ width, height: 870 });
    const tabs = records.getByRole('tablist', { name: 'Run history' });
    await expect(tabs.getByRole('tab')).toHaveCount(5);
    expect(
      await tabs.evaluate((bar) => bar.scrollWidth - bar.clientWidth),
    ).toBeLessThanOrEqual(1);
    const geometry = await rows.first().evaluate((row) => {
      const rect = (className: string) =>
        row.querySelector(className)!.getBoundingClientRect();
      return {
        rule: getComputedStyle(row).borderBottomWidth,
        time: rect('.run-time').height,
        status: rect('.run-status').height,
        width: row.getBoundingClientRect().width,
        overflow: row.scrollWidth - row.clientWidth,
      };
    });
    expect(geometry.rule).toBe('0px');
    expect(geometry.time).toBeLessThan(80);
    expect(geometry.status).toBeLessThan(80);
    expect(geometry.width).toBeLessThanOrEqual(width);
    expect(geometry.overflow).toBeLessThanOrEqual(1);
  }
  const field = records.getByRole('searchbox');
  await field.fill('lookup');
  await expect(rows).toHaveCount(1);
  await expect(rows).toContainText('directory lookup');
  await field.fill('unavailable');
  await expect(records.getByText('No matching records')).toBeVisible();
  await records.getByRole('button', { name: 'Clear', exact: true }).click();
  await expect(rows).toHaveCount(2);
  await records.getByRole('button', { name: 'Dashboard', exact: true }).click();
  await expect(page.getByTestId('dashboard-metrics')).toBeVisible();
});

test('a log failure has its own editable timestamp reference, pagination and refresh keep raw messages private', async ({
  page,
}) => {
  await setup(page);
  const log = {
    images: [],
    level: 'error',
    text: 'Private payload',
    message_session_id: 'private-session-id',
    seq_id: 4,
    timestamp: 1779999000,
  };
  await page.route('**/api/v1/platform/bots/operations/logs', (route) => {
    const { from_index } = route.request().postDataJSON();
    return route.fulfill(
      response({
        logs:
          from_index === -1
            ? [log]
            : [{ ...log, seq_id: 3, level: 'info', text: 'Earlier entry' }],
        total_count: 2,
      }),
    );
  });
  await page.goto('/home/bots?id=operations&tab=logs');
  await expect(page.getByText(log.text)).toBeVisible();
  await page.getByRole('button', { name: 'Load more', exact: true }).click();
  await expect(page.getByText('Earlier entry')).toBeVisible();
  const field = page.getByRole('searchbox', {
    name: 'Search logs or session ID',
  });
  await field.fill('Earlier');
  await expect(page.getByTestId('assistant-diagnose')).toHaveCount(0);
  await field.fill('payload');
  await page.getByTestId('assistant-diagnose').click();
  const draft = page.locator('[data-assistant-panel] textarea');
  await expect(draft).toHaveValue(/Bot log .*ERROR/);
  await expect(draft).not.toHaveValue(/private/i);
  await expect(field).toHaveValue('payload');
});

test('a Space workflow fits after resizing and can be copied without voice models', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const graph = {
    nodes: [
      {
        id: 'start',
        type: 'start',
        config: { type: 'message' },
        name: '',
        position: { x: 0, y: 0 },
      },
      {
        id: 'reply',
        type: 'reply',
        config: { text: 'Hello' },
        name: '',
        position: { x: 0, y: 205 },
      },
    ],
    edges: [{ from: 'start', to: 'reply' }],
  };
  const workflow = {
    name: 'support',
    author: 'qa',
    label: { en_US: 'Support' },
    description: { en_US: 'Welcome new users' },
    graph,
    version: 1,
    summary: {
      triggers: ['message'],
      steps: ['reply'],
      step_count: 2,
      requirements: [],
      settings: [],
    },
  };
  await page.route('**/api/v1/space-share/workflows/library/qa/support', (r) =>
    r.fulfill(response({ workflow })),
  );
  await page.route('**/api/v1/provider/models/{asr,tts}', (r) =>
    r.fulfill(response({})),
  );
  await page.route('**/api/v1/workflows', (r) =>
    r.request().method() === 'POST'
      ? r.fulfill(response({ workflow: { ...workflow, uuid: 'imported' } }))
      : r.fallback(),
  );
  await page.route('**/api/v1/workflows/imported', (r) =>
    r.fulfill(
      response({
        workflow: { ...workflow, uuid: 'imported', timezone: 'UTC' },
      }),
    ),
  );
  const errors: Error[] = [];
  page.on('pageerror', (error) => errors.push(error));
  await page.goto('/home/use-workflow?workflow=qa/support');
  const canvas = page.getByTestId('workflow-readonly-canvas');
  const content = canvas.locator('.react-flow__node');
  await expect(content).toHaveCount(2);
  for (const width of [1280, 390]) {
    await page.setViewportSize({ width, height: 820 });
    await expect
      .poll(() =>
        canvas.evaluate((el) => {
          const frame = el.getBoundingClientRect();
          return [...el.querySelectorAll('.react-flow__node')].every((node) => {
            const box = node.getBoundingClientRect();
            return (
              box.width > 0 &&
              box.left >= frame.left &&
              box.right <= frame.right &&
              box.top >= frame.top &&
              box.bottom <= frame.bottom
            );
          });
        }),
      )
      .toBe(true);
  }
  await page.getByTestId('workflow-market-use').click();
  await expect(page).toHaveURL(/\/home\/workflows\?id=imported$/);
  await expect(page.getByTestId('workflow-canvas')).toBeVisible();
  expect(errors).toEqual([]);
});

test('an empty Space prompt response offers an error instead of endless loading', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.route('**/api/v1/space-share/prompts/library/qa/missing', (r) =>
    r.fulfill(response({})),
  );
  await page.goto('/home/use-prompt?prompt=qa/missing');
  await expect(page.locator('main').getByRole('alert')).toBeVisible();
});

test('the workflow entry selects workflows and opens the workflow creator directly', async ({
  page,
}) => {
  await setup(page);
  await page.goto('/home/workflows');
  const list = page.locator('[data-resource-index=pipelines]');
  await expect(list.getByRole('listitem')).toHaveCount(1);
  await expect(list.getByRole('link', { name: 'Dispatch' })).toBeVisible();
  await list.getByRole('button', { name: 'All', exact: true }).click();
  await expect(list.getByRole('listitem')).toHaveCount(5);
  await list.getByRole('button', { name: 'Workflow', exact: true }).click();
  await list
    .getByRole('button', { name: 'Create workflow', exact: true })
    .click();
  await expect(page).toHaveURL(/\/home\/workflows\?id=new$/);
});
