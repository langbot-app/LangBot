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

test('a new workspace can pick a use case on mobile without a blocking tour', async ({
  page,
}) => {
  await installLangBotApiMocks(page, options);
  await page.setViewportSize({ width: 375, height: 780 });
  await page.goto('/home');
  const start = page.getByTestId('start-bot');
  await expect(start).toBeVisible();
  await expect(page).toHaveURL('/home/bots');
  await expect(page.getByTestId('sidebar-guide')).toHaveCount(0);
  await expect(
    start.getByRole('link', { name: 'Choose a platform manually' }),
  ).toHaveAttribute('href', '/home/bots?id=new&manual=1');
  const team = start.getByRole('button', { name: /Team assistant/ });
  await expect(team).toBeVisible();
  expect(
    await start.evaluate((node) => node.scrollWidth <= node.clientWidth),
  ).toBe(true);
  await team.click();
  await expect(page).toHaveURL('/wizard?scenario=team-assistant');
  await expect(
    page.getByTestId('wizard-scenario-team-assistant'),
  ).toHaveAttribute('aria-checked', 'true');
});

test('new bot offers a scenario and manual setup before creating resources', async ({
  page,
}) => {
  await installLangBotApiMocks(page, options);
  const creates: string[] = [];
  page.on('request', (request) => {
    if (
      request.method() === 'POST' &&
      /\/(platform\/bots|agents|pipelines)$/.test(request.url())
    )
      creates.push(request.url());
  });
  await page.goto('/home/bots?id=new');
  const start = page.getByTestId('start-bot');
  await expect(
    start.getByRole('link', { name: 'Choose a platform manually' }),
  ).toHaveAttribute('href', '/home/bots?id=new&manual=1');
  await expect(page.locator('#bot-form')).toHaveCount(0);
  await expect(
    start.getByRole('button', { name: /Team assistant/ }),
  ).toBeVisible();
  await start.getByRole('button', { name: /Team assistant/ }).click();
  await expect(page).toHaveURL('/wizard?scenario=team-assistant');
  await expect(
    page.getByTestId('wizard-scenario-team-assistant'),
  ).toHaveAttribute('aria-checked', 'true');
  await expect(page.getByTestId('wizard-scenario-highlights')).toBeVisible();
  expect(creates).toEqual([]);
});

test('manual setup stays available if scenario discovery fails', async ({
  page,
}) => {
  await installLangBotApiMocks(page, options);
  await page.route('**/api/v1/onboarding/scenarios', (route) =>
    route.fulfill({ status: 503, json: { code: 503 } }),
  );
  await page.goto('/home/bots?id=new');
  const start = page.getByTestId('start-bot');
  await expect(
    start.getByRole('button', { name: 'Start with a scenario' }),
  ).toBeEnabled();
  await start.getByRole('link', { name: 'Choose a platform manually' }).click();
  await expect(page.getByTestId('adapter-gallery')).toBeVisible();
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(page).toHaveURL('/home/bots');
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
  const plan = page.getByRole('button', { name: 'Plan with the assistant' });
  const composer = page
    .getByRole('dialog', { name: 'Workspace assistant' })
    .getByRole('textbox');
  await plan.click();
  await expect(composer).toHaveValue(/Ask who the bot is for/);
  await composer.fill('Help my club');
  await plan.click();
  await expect(composer).toHaveValue(/^Help my club\nAsk who/);
  const text = await composer.inputValue();
  await plan.click();
  await expect(composer).toHaveValue(text);
  expect(sends).toEqual([]);
});

test('a failed bot list can be retried and a separate extension outage does not block creation', async ({
  page,
}) => {
  await installLangBotApiMocks(page, options);
  await page.route(
    '**/api/v1/platform/bots',
    (route) => route.fulfill({ status: 503, json: { code: 503 } }),
    { times: 1 },
  );
  await page.route('**/api/v1/plugins', (route) =>
    route.fulfill({ status: 503, json: { code: 503 } }),
  );
  await page.goto('/home/bots');
  const retry = page.getByRole('main').getByRole('button', { name: 'Retry' });
  await expect(retry).toBeVisible();
  await expect(page.getByTestId('start-bot')).toHaveCount(0);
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
  await page.goto('/home/bots?id=new');
  await expect(
    start.getByRole('link', { name: 'Resume setup' }),
  ).toHaveAttribute('href', '/wizard');
  await expect(
    start.getByRole('link', { name: 'Choose a platform manually' }),
  ).toHaveAttribute('href', '/home/bots?id=new&manual=1');
  await expect(page.getByTestId('adapter-gallery')).toHaveCount(0);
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
  ).toHaveAttribute('href', '/home/bots?id=bot-1');
  await expect(next.getByRole('button', { name: 'Try a chat' })).toHaveCount(0);
});

test('a missing runner links to the configuration of the exact bound Chat', async ({
  page,
}) => {
  const next = await showBot(page, true, '');
  await expect(
    next.getByRole('link', { name: 'Choose a runner' }),
  ).toHaveAttribute('href', '/home/agents?id=chat-1&tab=config');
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
