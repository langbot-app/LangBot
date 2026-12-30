import { expect, test, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

const storage = {
  'langbot-assistant-open': 'false',
  langbot_sidebar_guide_v1: '',
  langbot_bot_detail_guide_v1: '',
};

const options = { authenticated: true, withAssistant: true, storage };

test('new bot opens the platform picker on mobile without setup detours', async ({
  page,
}) => {
  await installLangBotApiMocks(page, options);
  await page.setViewportSize({ width: 375, height: 780 });
  const setupRequests: string[] = [];
  page.on('request', (request) => {
    if (
      request.url().includes('/onboarding/') ||
      request.url().includes('/system/wizard/')
    )
      setupRequests.push(request.url());
  });
  await page.goto('/home');
  const start = page.getByTestId('start-bot');
  await expect(start).toBeVisible();
  await expect(page).toHaveURL('/home/bots');
  await expect(page.getByTestId('sidebar-guide')).toHaveCount(0);
  expect(
    await start.evaluate((node) => node.scrollWidth <= node.clientWidth),
  ).toBe(true);
  await start.getByRole('button', { name: 'Create Bot' }).click();
  await expect(page).toHaveURL('/home/bots?id=new');
  await page
    .getByTestId('adapter-gallery')
    .getByRole('button', { name: /Playwright Adapter/ })
    .click();
  await expect(page.getByTestId('draft-replies')).toBeVisible();
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(page).toHaveURL('/home/bots');
  expect(setupRequests).toEqual([]);
});

test('explicit new bot links work even before first onboarding', async ({
  page,
}) => {
  await installLangBotApiMocks(page, options);
  await page.route('**/api/v1/system/info', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          edition: 'community',
          version: 'frontend-smoke',
          wizard_status: 'none',
          wizard_progress: null,
        },
      },
    }),
  );
  const creates: string[] = [];
  page.on('request', (request) => {
    if (
      request.method() === 'POST' &&
      /\/(platform\/bots|agents|pipelines)$/.test(request.url())
    )
      creates.push(request.url());
  });
  await page.goto('/home/bots?id=new');
  await expect(page.getByTestId('adapter-gallery')).toBeVisible();
  await page.getByRole('button', { name: /Playwright Adapter/ }).click();
  await expect(
    page.getByRole('button', { name: 'Create draft' }),
  ).toBeEnabled();
  expect(creates).toEqual([]);
  await expect(page).toHaveURL('/home/bots?id=new');
});

test('planning adds an editable question once and preserves an existing draft', async ({
  page,
}) => {
  await installLangBotApiMocks(page, options);
  const sends: string[] = [];
  page.on('request', (req) => {
    if (
      req.method() === 'POST' &&
      req.url().includes('/assistant/conversations')
    )
      sends.push(req.url());
  });
  await page.goto('/home/bots');
  const plan = page.getByRole('button', { name: 'Build with the assistant' });
  const composer = page
    .getByRole('dialog', { name: 'Workspace assistant' })
    .getByRole('textbox');
  await plan.click();
  await expect(composer).toHaveValue(/Ask what the bot should do/);
  await expect(composer).toHaveValue(/disabled bot.*[\s\S]*approval/);
  await composer.fill('Help my club');
  await plan.click();
  await expect(composer).toHaveValue(/^Help my club\nAsk what/);
  const text = await composer.inputValue();
  await plan.click();
  await expect(composer).toHaveValue(text);
  expect(sends).toEqual([]);
});

test('a failed bot list can be retried and a separate extension outage does not block creation', async ({
  page,
}) => {
  await installLangBotApiMocks(page, options);
  let offline = true;
  await page.route('**/api/v1/platform/bots', (route) =>
    offline
      ? route.fulfill({ status: 503, json: { code: 503 } })
      : route.fallback(),
  );
  await page.route('**/api/v1/plugins', (route) =>
    route.fulfill({ status: 503, json: { code: 503 } }),
  );
  await page.goto('/home/bots');
  const retry = page.getByRole('main').getByRole('button', { name: 'Retry' });
  await expect(retry).toBeVisible();
  await expect(page.getByTestId('start-bot')).toHaveCount(0);
  offline = false;
  await retry.click();
  await expect(
    page.getByTestId('start-bot').getByRole('button', { name: 'Create Bot' }),
  ).toBeEnabled();
});

test('a saved setup can be resumed even before the first bot is created', async ({
  page,
}) => {
  await installLangBotApiMocks(page, options);
  await page.route('**/api/v1/system/info', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          edition: 'community',
          version: 'frontend-smoke',
          wizard_status: 'skipped',
          wizard_progress: {
            flow: 'scenarios',
            step: 1,
            selected_scenario: 'team-assistant',
          },
        },
      },
    }),
  );
  await page.goto('/home/bots');
  const start = page.getByTestId('start-bot');
  await expect(
    start.getByRole('link', { name: 'Resume setup' }),
  ).toHaveAttribute('href', '/wizard');
  await expect(
    start.getByRole('button', { name: /Chat companion/ }),
  ).toHaveCount(0);
  await start.getByRole('button', { name: 'Create Bot' }).click();
  await expect(page).toHaveURL('/home/bots?id=new');
  await expect(page.getByTestId('adapter-gallery')).toBeVisible();
  await expect(start).toHaveCount(0);
});

test('viewers see the resource list without setup or creation controls', async ({
  page,
}) => {
  const viewer = makeWorkspaceEntry('view', 'Shared', 'local');
  viewer.membership.role = 'viewer';
  viewer.permissions = ['workspace.view', 'resource.view'];
  await installLangBotApiMocks(page, {
    authenticated: true,
    workspaces: [viewer],
  });
  await page.goto('/home/bots');
  const list = page.locator('[data-resource-index="bots"]');
  await expect(list.getByText('No bots yet')).toBeVisible();
  await expect(list.getByRole('button')).toHaveCount(0);
  await page.goto('/home/bots?id=new&manual=1');
  await expect(page).toHaveURL('/home/bots');
  await expect(page.locator('#bot-form')).toHaveCount(0);
  await expect(page.getByTestId('start-bot')).toHaveCount(0);
});

async function showBot(
  page: Page,
  enable: boolean,
  runner: string,
  targets = ['chat-1'],
) {
  await installLangBotApiMocks(page, options);
  const bot = {
    uuid: 'bot-1',
    name: 'Guide',
    enable,
    adapter: 'Playwright',
    adapter_config: {},
    event_bindings: targets.map((target_uuid) => ({
      target_uuid,
      event_pattern: 'message.received',
      target_type: 'pipeline',
      enabled: true,
    })),
  };
  const agent = {
    kind: 'pipeline',
    uuid: 'chat-1',
    name: 'Help desk',
    config: { ai: { runner: { id: runner }, runner_config: {} } },
  };
  await page.route('**/api/v1/platform/bots', (route) =>
    route.fulfill({ json: { code: 0, data: { bots: [bot] } } }),
  );
  await page.route('**/api/v1/platform/bots/bot-1', (route) =>
    route.fulfill({ json: { code: 0, data: { bot } } }),
  );
  await page.route('**/api/v1/agents/chat-1', (route) =>
    route.fulfill({ json: { code: 0, data: { agent } } }),
  );
  await page.goto('/home/bots');
  const next = page.getByTestId('bot-next-step');
  await expect(next.getByRole('heading')).toContainText('Guide');
  return next;
}

test('the next step for a draft is its own connection settings', async ({
  page,
}) => {
  const next = await showBot(page, false, '');
  await expect(
    next.getByRole('link', { name: 'Finish connecting' }),
  ).toHaveAttribute('href', '/home/bots?id=bot-1&tab=config');
  await expect(next.getByRole('button', { name: 'Try a chat' })).toHaveCount(0);
});

test('a missing runner links to the configuration of the exact bound Chat', async ({
  page,
}) => {
  const next = await showBot(page, true, '');
  await expect(
    next.getByRole('link', { name: 'Choose an AI engine' }),
  ).toHaveAttribute('href', '/home/bots?id=bot-1&tab=replies');
  await expect(next).toContainText('Help desk');
  await expect(next.getByRole('button', { name: 'Try a chat' })).toHaveCount(0);
});

test('trial and session history stay distinct when one Chat handles replies', async ({
  page,
}) => {
  const next = await showBot(
    page,
    true,
    'plugin:langbot-team/LocalAgent/default',
  );
  await expect(next.getByRole('button', { name: 'Try a chat' })).toBeEnabled();
  await expect(next.getByRole('link')).toHaveAttribute(
    'href',
    '/home/bots?id=bot-1&tab=sessions',
  );
  await next.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(next).toHaveCount(0);
  await page.reload();
  await expect(
    page
      .locator('[data-resource-index="bots"]')
      .getByRole('link', { name: /Guide/ }),
  ).toBeVisible();
  await expect(next).toHaveCount(0);
});

test('multiple destinations keep session history without suggesting the wrong trial', async ({
  page,
}) => {
  const queries: string[] = [];
  page.on('request', (req) => {
    if (req.url().includes('/api/v1/agents/chat-')) queries.push(req.url());
  });
  const next = await showBot(page, true, '', ['chat-1', 'chat-2']);
  await expect(next.getByRole('link')).toHaveAttribute(
    'href',
    '/home/bots?id=bot-1&tab=sessions',
  );
  await expect(next.getByRole('button', { name: 'Try a chat' })).toHaveCount(0);
  expect(queries).toEqual([]);
});

test('the category opens a list and its chevron toggles inline navigation independently', async ({
  page,
}) => {
  await installLangBotApiMocks(page, options);
  await page.goto('/home/bots');
  const sidebar = page.locator('[data-slot="sidebar-inner"]');
  const toggle = sidebar.getByRole('button', {
    name: 'Toggle Processors list',
  });
  await toggle.click();
  await expect(toggle).toHaveAttribute('aria-expanded', 'true');
  await expect(page).toHaveURL('/home/bots');
  await sidebar
    .getByRole('button', { name: 'Processors', exact: true })
    .click();
  await expect(page.locator('[data-resource-index="pipelines"]')).toBeVisible();
  await sidebar.getByRole('button', { name: 'Knowledge', exact: true }).click();
  await expect(
    page.locator('[data-resource-index="knowledgeBases"]'),
  ).toBeVisible();
});

test('asking about a bot opens the assistant without covering the editable question with another tour', async ({
  page,
}) => {
  const next = await showBot(
    page,
    true,
    'plugin:langbot-team/LocalAgent/default',
  );
  await next
    .getByRole('button', { name: 'No reply? Ask the assistant' })
    .click();
  await expect(page).toHaveURL('/home/bots?id=bot-1');
  await expect(
    page.getByRole('heading', { name: 'Guide', exact: true }),
  ).toBeVisible();
  await expect(
    page
      .getByRole('dialog', { name: 'Workspace assistant' })
      .getByRole('textbox'),
  ).toHaveValue(/Playwright/);
  await expect(page.getByTestId('bot-detail-guide')).toHaveCount(0);
});

test('reply settings survive a failed bot request and private onboarding chats stay private', async ({
  page,
}) => {
  await installLangBotApiMocks(page, options);
  const reused = { name: 'Public replies', uuid: 'existing', config: {} };
  const personal = {
    ...reused,
    name: 'Private replies',
    uuid: 'private',
    config: { onboarding: { owner_bot_uuid: 'owner' } },
  };
  let created = 0;
  await page.route('**/api/v1/pipelines', (route) => {
    if (route.request().method() === 'POST') {
      created++;
      return route.fulfill({ json: { code: 0, data: { uuid: 'retry-chat' } } });
    }
    return route.fulfill({
      json: { code: 0, data: { pipelines: [personal, reused] } },
    });
  });
  const targets: string[][] = [];
  await page.route('**/api/v1/platform/bots', (route) => {
    if (route.request().method() !== 'POST') return route.fallback();
    targets.push(
      route
        .request()
        .postDataJSON()
        .event_bindings.map((r: { target_uuid: string }) => r.target_uuid),
    );
    if (targets.length === 1)
      return route.fulfill({
        status: 503,
        json: { code: 503, msg: 'Temporarily unavailable' },
      });
    return route.fallback();
  });
  await page.goto('/home/bots?id=new');
  await page
    .getByTestId('adapter-gallery')
    .getByRole('button', { name: /Playwright Adapter/ })
    .click();
  await page.locator('input[name=name]').fill('Retry Bot');
  const area = page.getByTestId('draft-replies');
  await area.getByRole('combobox').click();
  await expect(
    page.getByRole('option', { name: /Public replies/ }),
  ).toBeVisible();
  await expect(
    page.getByRole('option', { name: /Private replies/ }),
  ).toHaveCount(0);
  await page.keyboard.press('Escape');
  const create = page.getByRole('button', { name: 'Create draft' });
  await create.click();
  await expect(area.getByRole('status')).toContainText('Retry Bot');
  await expect(area.getByRole('combobox')).toContainText('Retry Bot');
  await create.click();
  await expect(page.getByTestId('bot-overview')).toBeVisible();
  expect(created).toBe(1);
  expect(targets).toEqual([
    ['retry-chat', 'retry-chat'],
    ['retry-chat', 'retry-chat'],
  ]);
});

test('a bot delegates reply setup with removable page context, without submitting or exposing credentials', async ({
  page,
}) => {
  const next = await showBot(page, true, '');
  const writes: string[] = [];
  page.on('request', (req) => {
    if (
      req.method() !== 'GET' &&
      /\/assistant\/conversations|\/platform\/bots|\/pipelines/.test(req.url())
    )
      writes.push(req.url());
  });
  await next.getByRole('heading').waitFor();
  await page.route('**/api/v1/platform/bots/bot-1', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          bot: {
            uuid: 'bot-1',
            name: 'Guide',
            enable: true,
            adapter: 'playwright-adapter',
            adapter_config: { key: 'private-placeholder' },
            event_bindings: [
              {
                target_uuid: 'chat-1',
                target_type: 'pipeline',
                event_pattern: 'message.received',
                enabled: true,
              },
            ],
          },
        },
      },
    }),
  );
  await page.goto('/home/bots?id=bot-1');
  await page.getByTestId('assistant-replies').click();
  const draft = page.locator('[data-assistant-panel] textarea');
  await expect(draft).toHaveValue(/which other bots would be affected/);
  await expect(draft).not.toHaveValue(/private-placeholder/);
  const chip = page.getByTestId('assistant-page');
  await expect(chip).toContainText('Guide');
  await chip.getByRole('button').click();
  await expect(chip).toHaveCount(0);
  expect(writes).toEqual([]);
});

test('a returning user can inspect live bot failures without inheriting unrelated dashboard filters', async ({
  page,
}) => {
  const workspace = makeWorkspaceEntry('qa-overview', 'QA', 'local');
  const key = 'monitoring.filters.v1:' + workspace.workspace.uuid;
  const saved = JSON.stringify({
    selectedPipelines: ['unrelated'],
    mode: 'debug',
    timeRange: 'last7Days',
  });
  await installLangBotApiMocks(page, {
    ...options,
    workspaces: [workspace],
    storage: { ...storage, [key]: saved },
    monitoringData: {
      overview: { active_sessions: 1 },
      messages: [
        {
          id: 'failed-turn',
          role: 'user',
          status: 'error',
          bot_id: 'qa-overview-bot',
          message_content: 'private question',
          timestamp: new Date().toISOString(),
        },
      ],
      llmCalls: [],
      toolCalls: [],
      embeddingCalls: [],
      errors: [],
      sessions: [],
      totalCount: {
        messages: 1,
        llmCalls: 0,
        toolCalls: 0,
        embeddingCalls: 0,
        errors: 0,
        sessions: 0,
      },
    },
  });
  await page.route('**/api/v1/platform/bots/qa-overview-bot', (r) =>
    r.fulfill({
      json: {
        code: 0,
        data: {
          bot: {
            uuid: 'qa-overview-bot',
            name: 'QA',
            enable: true,
            adapter: 'playwright-adapter',
            adapter_config: {},
          },
        },
      },
    }),
  );
  await page.goto('/home/bots?id=qa-overview-bot');
  const runs = page.getByTestId('bot-recent-runs');
  await expect(runs).toContainText('Last 24 hours');
  await expect(runs.getByTestId('assistant-diagnose')).toBeVisible();
  const request = page.waitForRequest(
    (r) =>
      r.url().includes('/monitoring/executions?') &&
      new URL(r.url()).searchParams.get('status') === 'failed',
  );
  await runs.getByRole('link').last().click();
  const query = new URL((await request).url()).searchParams;
  expect(query.get('botId')).toBe('qa-overview-bot');
  expect(query.has('pipelineId')).toBe(false);
  expect(query.get('mode')).toBe('real');
  await expect(page).toHaveURL(/view=records/);
  await expect(page.getByTestId('dashboard-records')).toBeVisible();
  await expect(page.getByTestId('dashboard-metrics')).toHaveCount(0);
  expect(await page.evaluate((key) => localStorage.getItem(key), key)).toBe(
    saved,
  );
});

test('manual bot creation remains prominent without a tool-capable assistant model', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true, storage });
  await page.route('**/api/v1/provider/models/llm', (r) =>
    r.fulfill({ json: { code: 0, data: { models: [] } } }),
  );
  await page.goto('/home/bots');
  await expect(page.getByTestId('start-bot')).toBeVisible();
  await expect(page.getByTestId('assistant-build')).toHaveCount(0);
  await page
    .getByTestId('start-bot')
    .getByRole('button', { name: 'Create Bot' })
    .click();
  await expect(page.getByTestId('adapter-gallery')).toBeVisible();
  await expect(page.getByTestId('assistant-build')).toHaveCount(0);
});
