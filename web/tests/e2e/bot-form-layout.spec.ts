import { expect, test } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

for (const width of [1440, 390]) {
  test(`bot setup shows one step at a time and opens only the selected setting at ${width}px`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 1000 });
    await installLangBotApiMocks(page, { authenticated: true });
    await page.goto('/home/bots?id=new&manual=1');
    const layout = page.locator('#bot-form > fieldset');
    const basic = layout.locator('[data-guide="bot-basic"]');
    const adapter = page.getByTestId('adapter-gallery');
    await expect(adapter).toBeVisible();
    await expect(basic).toHaveCount(0);
    await expect(
      layout.getByRole('button', { name: 'Create draft' }),
    ).toHaveCount(0);
    await adapter.getByRole('button', { name: /Playwright Adapter/ }).click();
    await expect(basic).toBeVisible();
    await expect(adapter).toHaveCount(0);
    await expect(
      layout.getByRole('heading', { name: 'What will you call your bot?' }),
    ).toBeFocused();
    await page.locator('input[name="name"]').fill('Layout bot');
    await page.getByRole('button', { name: /^Create draft$/ }).click();
    await expect(page).toHaveURL(/\/home\/bots\?id=bot-1$/);
    const overview = page.getByTestId('bot-overview');
    await expect(overview).toBeVisible();
    await expect(layout).toHaveCount(0);
    await expect(page.getByRole('button', { name: /^Save/ })).toHaveCount(0);
    await page.getByTestId('open-platform').click();
    const platform = page.getByTestId('bot-platform');
    const routing = page.locator('[data-guide="bot-routing"]');
    await expect(platform).toBeVisible();
    await expect(routing).toHaveCount(0);
    await page.getByRole('tab', { name: 'Advanced settings' }).click();
    await expect(routing).toBeVisible();
    await expect(platform).toHaveCount(0);
    await page.getByRole('button', { name: 'Back to overview' }).click();
    await expect(overview).toBeVisible();
    await expect(routing).toBeHidden();
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    ).toBe(true);
  });

  test(`knowledge setup lays out basic information and engine cards at ${width}px`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 1000 });
    await installLangBotApiMocks(page, { authenticated: true });
    await page.goto('/home/knowledge?id=new');
    const form = page.locator('#kb-form');
    const basic = form.locator('[data-guide="knowledge-basic"]');
    const engines = form.locator('[data-guide="knowledge-engine"]');
    await expect(basic).toBeVisible();
    await expect(engines).toBeHidden();
    await form.getByRole('button', { name: 'Next' }).click();
    await expect(
      form.getByText('Knowledge base name cannot be empty'),
    ).toBeVisible();
    await form.locator('input[name="name"]').fill('Sales notes');
    await form.getByRole('button', { name: 'Next' }).click();
    await expect(basic).toBeHidden();
    await expect(engines.getByRole('radio', { checked: true })).toBeVisible();
    const box = (await engines.boundingBox())!;
    expect(box.x + box.width).toBeLessThanOrEqual(width);
    await form.getByRole('button', { name: 'Back' }).click();
    await expect(form.locator('input[name="name"]')).toHaveValue('Sales notes');
    expect(
      await form.evaluate((node) => node.scrollWidth <= node.clientWidth),
    ).toBe(true);
  });
}

test('the dedicated connection selector hides its manifest controller and persists its value', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.route('**/api/v1/platform/adapters', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          adapters: [
            {
              name: 'connection-adapter',
              label: { en_US: 'Connection adapter' },
              description: { en_US: 'Both connection modes' },
              spec: {
                categories: ['testing'],
                config: [
                  {
                    name: 'transport',
                    label: { en_US: 'Raw transport controller' },
                    type: 'select',
                    required: true,
                    default: 'persistent',
                    options: [
                      { name: 'persistent', label: { en_US: 'Persistent' } },
                      {
                        name: 'webhook',
                        label: { en_US: 'Webhook transport' },
                      },
                    ],
                  },
                  {
                    name: 'webhook_url',
                    label: { en_US: 'Webhook address' },
                    type: 'webhook-url',
                    show_if: {
                      field: 'transport',
                      operator: 'eq',
                      value: 'webhook',
                    },
                  },
                  {
                    name: 'credential',
                    label: { en_US: 'Adapter credential' },
                    type: 'string',
                    required: true,
                    default: '',
                  },
                ],
              },
            },
          ],
        },
      },
    }),
  );
  await page.goto('/home/bots?id=new&manual=1');
  await page
    .getByTestId('adapter-gallery')
    .getByRole('button', { name: /Connection adapter/ })
    .click();
  await page.getByRole('button', { name: /^Create draft$/ }).click();
  await expect(page).toHaveURL(/\/home\/bots\?id=bot-1$/);
  await page.getByTestId('open-platform').click();
  await expect(page.getByTestId('bot-platform')).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Save', exact: true }),
  ).toBeDisabled();
  await page.getByRole('radio', { name: /^Webhook/ }).click();
  await expect(page.getByText(/^Raw transport controller/)).toHaveCount(0);
  await expect(
    page.getByText('Webhook address', { exact: true }),
  ).toBeVisible();
  await page.locator('input[name="credential"]').fill('persist-me');
  await page.getByRole('button', { name: 'Back to overview' }).click();
  await expect(page.getByTestId('bot-overview')).toBeVisible();
  await page.getByTestId('open-platform').click();
  await expect(page.locator('input[name="credential"]')).toHaveValue(
    'persist-me',
  );
  await page.getByRole('tab', { name: 'Advanced settings' }).click();
  await expect(
    page.getByRole('button', { name: 'Save', exact: true }),
  ).toBeDisabled();
  await page
    .locator('[data-guide="bot-routing"]')
    .getByRole('button', { name: /Reply to messages/ })
    .click();
  const saveRoutes = page.waitForRequest(
    (r) => r.method() === 'PUT' && r.url().endsWith('/platform/bots/bot-1'),
  );
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  const savedRouting = (await saveRoutes).postDataJSON();
  expect(savedRouting.enable).toBe(false);
  expect(savedRouting.event_bindings).toHaveLength(2);
  expect(savedRouting).not.toHaveProperty('adapter_config');
  await expect(
    page.getByRole('button', { name: 'Save', exact: true }),
  ).toBeDisabled();
  await page.getByRole('tab', { name: /Platform connection/ }).click();
  await expect(page.locator('input[name="credential"]')).toHaveValue(
    'persist-me',
  );
  const save = page.waitForRequest(
    (request) =>
      request.method() === 'PUT' &&
      request.url().endsWith('/api/v1/platform/bots/bot-1'),
  );
  await page.getByRole('button', { name: /^Save and enable$/ }).click();
  expect((await save).postDataJSON()).not.toHaveProperty('event_bindings');
  expect((await save).postDataJSON().adapter_config).toEqual({
    transport: 'webhook',
    credential: 'persist-me',
  });
});

test('manual creation reveals the next step and drafts setup and diagnostic requests without submitting', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
    storage: { 'langbot-assistant-open': 'false' },
  });
  const sent: string[] = [];
  page.on('request', (request) => {
    if (request.url().includes('/turn/stream')) sent.push(request.url());
  });
  await page.goto('/home/bots?id=new');
  await expect(page.getByTestId('adapter-gallery')).toBeVisible();
  const form = page.locator('#bot-form');
  await expect(
    form.getByRole('link', { name: 'Start with a scenario' }),
  ).toHaveCount(0);
  const name = form.locator('input[name="name"]');
  await expect(name).toHaveCount(0);
  await form.getByRole('button', { name: /Playwright Adapter/ }).click();
  await expect(name).toHaveValue('Playwright Adapter');
  await name.fill('Example Bot');
  await form.locator('input[name="description"]').fill('not-for-the-assistant');
  await form.getByRole('button', { name: 'Ask for setup help' }).click();
  const draft = page.locator('[data-assistant-panel] textarea');
  await expect(draft).toHaveValue(/connecting Playwright Adapter/);
  await expect(draft).not.toHaveValue(/not-for-the-assistant|Example Bot/);
  await form.getByRole('button', { name: 'Create draft' }).click();
  await expect(page).toHaveURL(/\/home\/bots\?id=bot-1$/);
  await expect(
    page
      .getByTestId('bot-overview')
      .getByText('Complete the platform settings, then enable the bot.'),
  ).toBeVisible();
  await page.locator('#bot-enable-switch').click();
  await expect(
    page
      .getByTestId('bot-overview')
      .getByText(/Send a test message on Playwright Adapter/),
  ).toBeVisible();
  await page
    .getByTestId('bot-overview')
    .getByRole('button', { name: /No reply/ })
    .click();
  await expect(draft).toHaveValue(
    /why this Playwright Adapter bot does not reply/,
  );
  await expect(page.getByTestId('assistant-page')).toContainText('Example Bot');
  expect(sent).toEqual([]);
});

test('resource managers without workspace or runtime rights keep only manual setup', async ({
  page,
}) => {
  const workspace = makeWorkspaceEntry('workspace-member', 'Member', 'local');
  workspace.permissions = [
    'workspace.view',
    'resource.manage',
    'resource.view',
  ];
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
    workspaces: [workspace],
  });
  await page.goto('/home/bots?id=new');
  const form = page.locator('#bot-form');
  await expect(form.getByTestId('adapter-gallery')).toBeVisible();
  await expect(
    form.getByRole('link', { name: 'Start with a scenario' }),
  ).toHaveCount(0);
  await form.getByRole('button', { name: /Playwright Adapter/ }).click();
  await expect(
    form.getByRole('button', { name: 'Create draft' }),
  ).toBeEnabled();
  await expect(
    form.getByRole('button', { name: 'Ask for setup help' }),
  ).toHaveCount(0);
});

test('a saved bot with a single unconfigured Chat opens reply settings inside the bot', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const agent = {
    uuid: 'empty-chat',
    kind: 'pipeline',
    name: 'Empty Chat',
    config: { ai: { runner: { id: '' }, runner_config: {} } },
  };
  const bot = {
    uuid: 'draft',
    name: 'Example',
    adapter: 'playwright-adapter',
    adapter_config: {},
    enable: false,
    event_bindings: [
      {
        enabled: true,
        target_type: 'pipeline',
        target_uuid: agent.uuid,
        event_pattern: 'message.received',
        priority: 0,
      },
    ],
  };
  await page.route('**/api/v1/platform/bots/draft', (route) =>
    route.fulfill({ json: { code: 0, data: { bot } } }),
  );
  await page.route('**/api/v1/agents/empty-chat', (route) =>
    route.fulfill({ json: { code: 0, data: { agent } } }),
  );
  await page.route('**/api/v1/agents', (route) =>
    route.fulfill({ json: { code: 0, data: { agents: [agent] } } }),
  );
  await page.goto('/home/bots?id=draft');
  await expect(page.getByTestId('bot-reply-overview')).toContainText(
    'Empty Chat',
  );
  await expect(page.getByText(/Choose an AI engine for/)).toBeVisible();
  await expect(page.locator('[data-testid^="event-route-"]')).toHaveCount(0);
  await page.getByRole('button', { name: /Advanced settings/ }).click();
  const rule = page.locator('[data-testid^="event-route-"]').first();
  await expect(rule.getByRole('combobox')).toContainText('Empty Chat');
  await expect(rule.getByTestId('route-note-input')).toHaveCount(0);
  await rule.getByTestId('route-summary').click();
  await expect(rule.getByTestId('route-note-input')).toBeVisible();
  await expect(rule.getByRole('combobox').first()).toContainText(
    'message.received',
  );
  await rule.getByTestId('route-summary').click();
  await expect(rule.getByRole('combobox')).toContainText('Empty Chat');
  await page.getByRole('button', { name: 'Back to overview' }).click();
  await page.getByRole('button', { name: 'Configure replies' }).click();
  await expect(page).toHaveURL('/home/bots?id=draft&tab=replies');
  await expect(page.getByTestId('bot-replies-full')).toHaveAttribute(
    'href',
    '/home/agents?id=empty-chat&tab=config',
  );
});

test('bot detail opens only the assigned test chat and never saves the bot on send', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withAssistant: true,
    storage: { 'langbot-assistant-open': 'false' },
  });
  const agent = {
    uuid: 'support-chat',
    kind: 'pipeline',
    name: 'Support chat',
    config: { ai: { runner: { id: 'plugin:demo/runner' }, runner_config: {} } },
  };
  const bot = {
    uuid: 'connected',
    name: 'Example',
    adapter: 'playwright-adapter',
    adapter_config: { secret: 'not-for-the-assistant' },
    enable: true,
    event_bindings: [
      {
        enabled: true,
        target_type: 'pipeline',
        target_uuid: agent.uuid,
        event_pattern: 'message.received',
        priority: 0,
      },
    ],
  };
  const updates: string[] = [];
  await page.route('**/api/v1/platform/bots/connected', (route) => {
    if (route.request().method() === 'PUT')
      updates.push(route.request().method());
    return route.fulfill({ json: { code: 0, data: { bot } } });
  });
  await page.route('**/api/v1/agents/support-chat', (route) =>
    route.fulfill({ json: { code: 0, data: { agent } } }),
  );
  await page.route('**/api/v1/agents', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          agents: [
            agent,
            { ...agent, name: 'Backup chat', uuid: 'backup-chat' },
          ],
        },
      },
    }),
  );
  const sent: string[] = [];
  await page.route('**/ws/messages/person*', (route) =>
    route.fulfill({ json: { code: 0, data: { messages: [] } } }),
  );
  await page.routeWebSocket(
    '**/api/v1/pipelines/support-chat/ws/connect**',
    (ws) => {
      ws.onMessage((raw) => {
        const frame = JSON.parse(String(raw));
        if (frame.type === 'authenticate')
          ws.send(
            JSON.stringify({ type: 'connected', session_type: 'person' }),
          );
        if (frame.type === 'message') sent.push(String(raw));
      });
    },
  );
  await page.goto('/home/bots?id=connected');
  await page.getByRole('button', { name: 'Try a chat' }).click();
  const trial = page.getByRole('dialog', { name: /Try a chat/ });
  const input = trial.getByRole('textbox');
  await expect(input).toBeEnabled();
  expect(sent).toEqual([]);
  await input.fill('Trial message');
  await trial.getByRole('button', { name: 'Send', exact: true }).click();
  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0]).toContain('Trial message');
  await trial.getByTestId('wizard-diagnose').click();
  const draft = page.locator('[data-assistant-panel] textarea');
  await expect(draft).toHaveValue(
    /why this Playwright Adapter bot does not reply/,
  );
  await expect(draft).not.toHaveValue(/not-for-the-assistant|Trial message/);
  await page.getByRole('button', { name: /Advanced settings/ }).click();
  const rule = page.locator('[data-testid^="event-route-"]').first();
  const destination = rule.getByRole('combobox', { name: 'Send to' });
  await expect(destination).toContainText('Support chat');
  await destination.click();
  await page.getByRole('option', { name: 'Backup chat' }).click();
  await expect(destination).toContainText('Backup chat');
  await expect(rule.getByTestId('route-note-input')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Try a chat' })).toHaveCount(0);
  expect(updates).toEqual([]);
});

test('a bot with no routes can start from reply rules without submitting changes', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.goto('/home/bots?id=empty');
  await page.getByTestId('open-advanced').click();
  const routes = page.locator('[data-guide="bot-routing"]');
  await routes.getByRole('button', { name: /Reply to messages/ }).click();
  await expect(routes.locator('[data-testid^="event-route-"]')).toHaveCount(2);
  await expect(
    page.getByRole('button', { name: 'Save', exact: true }),
  ).toBeEnabled();
});

test('a group route link opens an editable draft with the full condition on mobile', async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await installLangBotApiMocks(page, { authenticated: true });
  await page.goto('/home/bots?id=empty&routeChat=group:725');
  const rule = page.locator('[data-testid^="event-route-"]');
  await expect(rule.getByTestId('route-note-input')).toBeVisible();
  await expect(page).toHaveURL(/\/home\/bots\?id=empty&section=routes$/);
  const id = rule.locator('input[value="725"]');
  await expect(id).toBeVisible();
  const inputBox = (await id.boundingBox())!;
  const ruleBox = (await rule.boundingBox())!;
  expect(inputBox.x + inputBox.width).toBeLessThanOrEqual(
    ruleBox.x + ruleBox.width,
  );
  await expect(
    page.getByRole('button', { name: 'Save', exact: true }),
  ).toBeEnabled();
});

test('direct manual creation respects the workspace bot limit before saving a draft', async ({
  page,
}) => {
  const workspace = {
    ...makeWorkspaceEntry('workspace-limited', 'Limited'),
    limitation: { max_bots: 0 },
  };
  await installLangBotApiMocks(page, {
    authenticated: true,
    workspaces: [workspace],
  });
  const creates: string[] = [];
  page.on('request', (request) => {
    if (request.method() === 'POST' && request.url().endsWith('/platform/bots'))
      creates.push(request.url());
  });
  await page.goto('/home/bots?id=new&manual=1');
  const form = page.locator('#bot-form');
  await form.getByRole('button', { name: /Playwright Adapter/ }).click();
  const submit = form.getByRole('button', { name: 'Create draft' });
  await expect(submit).toBeDisabled();
  await submit.locator('..').hover();
  await expect(page.getByText(/The Bots limit \(0\)/)).toBeVisible();
  await form.locator('input[name="name"]').press('Enter');
  await expect(page).toHaveURL(/\/home\/bots\?id=new&manual=1$/);
  expect(creates).toEqual([]);
});
