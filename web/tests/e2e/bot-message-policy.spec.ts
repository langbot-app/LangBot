import { expect, test, type Page } from '@playwright/test';
import { installLangBotApiMocks } from './fixtures/langbot-api';

test.describe.configure({ timeout: 90_000 });

const ruleStage = {
  name: 'group-respond-rules',
  label: { en_US: 'Group Respond Rule' },
  config: [
    {
      id: 'enabled',
      name: 'enabled',
      label: { en_US: 'Enable Group Respond Rules' },
      type: 'boolean',
      required: true,
      default: true,
    },
  ],
};
const replyStage = {
  name: 'misc',
  label: { en_US: 'Misc' },
  config: [
    {
      id: 'at-sender',
      name: 'at-sender',
      label: { en_US: 'At Sender' },
      type: 'boolean',
      required: true,
      default: true,
    },
  ],
};
const neutral = {
  trigger: { 'group-respond-rules': { enabled: false } },
  safety: {},
  output: { misc: { 'at-sender': false } },
};

function plugin(name: string, kind: string) {
  return {
    status: 'mounted',
    priority: 0,
    plugin_config: {},
    debug: false,
    enabled: true,
    install_source: 'local',
    install_info: {},
    manifest: {
      manifest: {
        apiVersion: 'v1',
        kind: 'Plugin',
        metadata: { name, author: 'qa', label: { en_US: `QA ${name}` } },
        spec: {},
      },
    },
    components: [
      {
        component_config: {},
        manifest: {
          manifest: {
            apiVersion: 'v1',
            kind,
            metadata: { name, label: { en_US: name } },
            spec: {},
          },
        },
      },
    ],
  };
}

const candidate = (
  bot: string,
  session: string,
  name: string | null,
  sender: string | null = null,
) => {
  const [type, id] = session.split('_') as ['person' | 'group', string];
  return {
    bot_uuid: bot,
    bot_name: bot === 'policy-bot' ? 'Policy bot' : 'Other bot',
    platform: null,
    session,
    type,
    id,
    display_name: name,
    last_sender_name: sender,
    last_active: new Date(Date.now() - 3_600_000).toISOString(),
    message_count: 3,
  };
};

async function setup(page: Page) {
  await installLangBotApiMocks(page, {
    authenticated: true,
    sessionCandidates: [
      candidate('policy-bot', 'person_7', 'Alice'),
      candidate('policy-bot', 'group_99', null, 'Bob'),
      candidate('other-bot', 'person_55', 'Zed'),
    ],
  });
  const bot = {
    uuid: 'policy-bot',
    name: 'Policy bot',
    description: '',
    adapter: 'playwright-adapter',
    adapter_config: {},
    enable: true,
    plugin_processors: [],
    command_settings: { enabled: true, prefixes: ['/'], processors: [] },
    message_policy: {
      ...neutral,
      plugins: { enable_all: true, plugins: [] },
    },
    event_bindings: [
      {
        id: 'r-chat',
        event_pattern: 'message.received',
        target_type: 'pipeline',
        target_uuid: 'chat-1',
        priority: 0,
        enabled: true,
        description: 'Group chat',
        filters: [],
        policy: {
          trigger: { 'group-respond-rules': { enabled: true } },
          output: { misc: { 'at-sender': true } },
        },
      },
      {
        id: 'r-agent',
        event_pattern: 'message.received',
        target_type: 'agent',
        target_uuid: 'agent-1',
        priority: 0,
        enabled: true,
        description: 'Private agent',
        filters: [],
      },
    ],
  };
  const saved: Record<string, unknown>[] = [];
  await page.route('**/api/v1/agents**', (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path !== '/api/v1/agents') return route.fallback();
    return route.fulfill({
      json: {
        code: 0,
        data: {
          agents: [
            { uuid: 'chat-1', name: 'Support chat', kind: 'pipeline' },
            {
              uuid: 'agent-1',
              name: 'Helper',
              kind: 'agent',
              supported_event_patterns: ['message.received'],
            },
          ],
        },
      },
    });
  });
  await page.route('**/api/v1/plugins', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          plugins: [
            plugin('listener', 'EventListener'),
            plugin('draw', 'Command'),
          ],
        },
      },
    }),
  );
  await page.route('**/api/v1/platform/bots/**', (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith('/_/message-policy/metadata'))
      return route.fulfill({
        json: {
          code: 0,
          data: {
            configs: [
              {
                name: 'trigger',
                label: { en_US: 'Entry' },
                stages: [ruleStage],
              },
              { name: 'safety', label: { en_US: 'Safety' }, stages: [] },
              {
                name: 'output',
                label: { en_US: 'Reply' },
                stages: [replyStage],
              },
            ],
            default: neutral,
            neutral,
          },
        },
      });
    if (url.pathname.endsWith('/policy-bot/plugin-registrations')) {
      expect(url.searchParams.get('include_disabled')).toBe('1');
      return route.fulfill({
        json: {
          code: 0,
          data: {
            plugins: {
              'qa/listener': {
                commands: [],
                events: [
                  'GroupMessageReceived',
                  'PromptPreProcessing',
                  'NormalMessageResponded',
                ],
                event_processors: {
                  GroupMessageReceived: ['messaging', 'agent', 'command'],
                  PromptPreProcessing: ['messaging'],
                  NormalMessageResponded: ['messaging', 'agent'],
                },
              },
              'qa/draw': {
                commands: ['draw'],
                events: [],
                event_processors: {},
              },
            },
          },
        },
      });
    }
    if (url.pathname.endsWith('/policy-bot')) {
      if (route.request().method() === 'PUT') {
        saved.push(route.request().postDataJSON());
        return route.fulfill({ json: { code: 0, data: {} } });
      }
      return route.fulfill({ json: { code: 0, data: { bot } } });
    }
    return route.fallback();
  });
  return saved;
}

test('plugins tab shows lifecycle, hook applicability and bot-level enablement', async ({
  page,
}) => {
  const saved = await setup(page);
  await page.setViewportSize({ width: 1440, height: 1400 });
  await page.goto('/home/bots?id=policy-bot');
  await page.getByTestId('open-advanced').click();
  await page.getByRole('tab', { name: 'Plugins' }).click();

  const lifecycle = page.getByTestId('plugin-lifecycle');
  await expect(lifecycle).toBeVisible({ timeout: 15_000 });
  for (const step of [
    'Received',
    'Command',
    'Admission',
    'Before reply',
    'Process',
    'After reply',
    'Send',
  ])
    await expect(lifecycle).toContainText(step);
  await expect(
    lifecycle.locator('[data-step="received"] [data-lifecycle-plugin]'),
  ).toHaveCount(1);
  await expect(
    lifecycle.locator('[data-step="command"] [data-lifecycle-plugin]'),
  ).toHaveCount(1);

  const listener = page.locator('[data-plugin="qa/listener"]');
  const draw = page.locator('[data-plugin="qa/draw"]');
  await expect(draw).toContainText('/draw');
  await expect(
    listener.locator('[data-hook="PromptPreProcessing"]'),
  ).toHaveAttribute('data-active', 'true');
  await page.screenshot({
    path: 'test-results/bot-plugins-tab.png',
    fullPage: true,
  });

  // On the Agent route the prompt hook does not apply.
  await page.getByRole('combobox', { name: 'Applies to' }).click();
  await page.getByRole('option', { name: /Private agent/ }).click();
  await expect(
    listener.locator('[data-hook="PromptPreProcessing"]'),
  ).toHaveAttribute('data-active', 'false');
  await expect(listener).toContainText(
    'Routed to an Agent; prompt hooks do not apply',
  );
  await page.keyboard.press('Escape');
  await page.screenshot({
    path: 'test-results/bot-plugins-agent-route.png',
    fullPage: true,
  });

  // Back to the bot default: enable only the command plugin.
  await page.getByRole('combobox', { name: 'Applies to' }).click();
  await page.getByRole('option', { name: 'Bot default' }).click();
  await page.getByLabel('Enable All Plugins').click();
  await expect(draw).toHaveCount(0);
  await page.getByTestId('add-bot-plugin').click();
  const addDialog = page.getByTestId('add-bot-plugin-dialog');
  await addDialog.locator('[data-addable-plugin="qa/draw"]').click();
  await addDialog.getByRole('button', { name: 'Add 1 plugin(s)' }).click();
  await expect(draw).toBeVisible();
  await expect(listener).toHaveCount(0);
  await expect(
    lifecycle.locator('[data-step="received"] [data-lifecycle-plugin]'),
  ).toHaveCount(0);

  // Message policy: promote the Chat route's custom policy to the bot default.
  await page.getByRole('tab', { name: 'Message policy' }).click();
  const policy = page.getByTestId('bot-message-policy');
  await policy.getByRole('combobox', { name: 'Applies to' }).click();
  const chatRoute = page.getByRole('option', { name: /Group chat/ });
  await expect(chatRoute).toContainText('Custom');
  await chatRoute.click();
  await page.screenshot({
    path: 'test-results/bot-policy-route.png',
    fullPage: true,
  });
  await policy.getByRole('button', { name: 'Make bot default' }).click();
  await expect(page.getByText('1 route(s) now use the default')).toBeVisible();
  await expect(
    policy.getByRole('radio', { name: 'Use default' }),
  ).toHaveAttribute('aria-checked', 'true');

  await page.getByRole('button', { name: 'Save' }).click();
  await expect.poll(() => saved.length).toBe(1);
  const body = saved[0] as {
    enable: boolean;
    message_policy: Record<string, unknown>;
    event_bindings: { id: string; policy: unknown }[];
  };
  expect(body.enable).toBe(true);
  expect(body.message_policy.plugins).toEqual({
    enable_all: false,
    plugins: [{ author: 'qa', name: 'draw' }],
  });
  expect(body.message_policy.trigger).toMatchObject({
    'group-respond-rules': { enabled: true },
  });
  expect(body.event_bindings.map((b) => [b.id, b.policy])).toEqual([
    ['r-chat', null],
    ['r-agent', null],
  ]);
});

test('custom route plugin selection is saved as a route override', async ({
  page,
}) => {
  const saved = await setup(page);
  await page.goto('/home/bots?id=policy-bot&section=plugins');
  await page.getByRole('combobox', { name: 'Applies to' }).click();
  await page.getByRole('option', { name: /Private agent/ }).click();
  await expect(page.getByLabel('Enable All Plugins')).toBeDisabled();
  await page.getByRole('radio', { name: 'Custom' }).click();
  await page.getByLabel('Enable All Plugins').click();
  await page.getByTestId('add-bot-plugin').click();
  const addDialog = page.getByTestId('add-bot-plugin-dialog');
  await addDialog.locator('[data-addable-plugin="qa/listener"]').click();
  await addDialog.getByRole('button', { name: 'Add 1 plugin(s)' }).click();
  await expect(page.locator('[data-plugin="qa/listener"]')).toBeVisible();

  await page.getByRole('tab', { name: 'Message policy' }).click();
  await expect(page.getByText('Plugins: Custom')).toHaveCount(0); // route scope shows editor
  await page.getByRole('button', { name: 'Save' }).click();
  await expect.poll(() => saved.length).toBe(1);
  const body = saved[0] as {
    event_bindings: { id: string; policy: unknown }[];
  };
  expect(body.event_bindings[1]).toMatchObject({
    id: 'r-agent',
    policy: {
      plugins: {
        enable_all: false,
        plugins: [{ author: 'qa', name: 'listener' }],
      },
    },
  });
  // The Chat route keeps its section override; it has no plugin override.
  expect(body.event_bindings[0].policy).toMatchObject({ plugins: null });
});

test('plugin commands are configured from the plugin list', async ({
  page,
}) => {
  const saved = await setup(page);
  const created: Record<string, unknown>[] = [];
  // Registered after setup, so these take precedence.
  await page.route('**/api/v1/agents**', (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/v1/agents/_/metadata')
      return route.fulfill({
        json: {
          code: 0,
          data: {
            runners: [],
            event_processors: [],
            command_processors: [
              {
                id: 'plugin:qa/draw',
                plugin_id: 'qa/draw',
                commands: [
                  {
                    name: 'draw',
                    label: { en_US: 'Draw' },
                    config_schema: [
                      {
                        id: 'style',
                        name: 'style',
                        label: { en_US: 'Style' },
                        type: 'string',
                        required: false,
                        default: 'sketch',
                      },
                    ],
                  },
                ],
              },
            ],
          },
        },
      });
    if (path === '/api/v1/agents' && route.request().method() === 'POST') {
      created.push(route.request().postDataJSON());
      return route.fulfill({
        json: { code: 0, data: { uuid: 'cmd-1', kind: 'command_processor' } },
      });
    }
    return route.fallback();
  });
  // The listener also registers /draw; it is listed first, so it owns it.
  await page.route('**/policy-bot/plugin-registrations**', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          plugins: {
            'qa/listener': {
              commands: ['draw'],
              events: ['GroupMessageReceived'],
              event_processors: {
                GroupMessageReceived: ['messaging', 'agent', 'command'],
              },
            },
            'qa/draw': { commands: ['draw'], events: [], event_processors: {} },
          },
        },
      },
    }),
  );

  await page.setViewportSize({ width: 1440, height: 1400 });
  await page.goto('/home/bots?id=policy-bot&section=plugins');

  const settings = page.getByTestId('bot-command-settings');
  await expect(settings).toBeVisible({ timeout: 15_000 });
  await expect(settings).toContainText('Plugin commands');
  const commandLayer = page.getByRole('region', {
    name: 'Commands',
    exact: true,
  });
  const commandSwitch = commandLayer.locator('#bot-commands-enabled');
  await expect(page.getByTestId('command-prefix-button')).toContainText('/');
  // The separate command binding section is gone.
  await expect(page.getByText('Add Plugin', { exact: true })).toHaveCount(0);

  const draw = page.locator('[data-plugin="qa/draw"]');
  const listener = page.locator('[data-plugin="qa/listener"]');
  await expect(draw.locator('[data-command="draw"]')).toHaveAttribute(
    'data-overridden',
    'true',
  );
  await expect(listener.locator('[data-command="draw"]')).toHaveAttribute(
    'data-overridden',
    'false',
  );
  await expect(listener.getByTestId('command-config-button')).toHaveCount(0);

  await draw.getByTestId('command-config-button').click();
  const dialog = page.getByTestId('command-config-dialog');
  await expect(dialog).toContainText('/draw');
  await dialog.getByRole('textbox').fill('oil');
  await page.screenshot({
    path: 'test-results/bot-command-config.png',
    fullPage: true,
  });
  await dialog.getByRole('button', { name: 'Save' }).click();
  await expect(dialog).toHaveCount(0);
  await expect.poll(() => created.length).toBe(1);
  expect(created[0]).toMatchObject({
    kind: 'command_processor',
    component_ref: 'plugin:qa/draw',
    config: { command_config: { draw: { style: 'oil' } } },
  });
  await expect(draw.getByTestId('command-config-custom')).toBeVisible();
  // Binding the new settings is an unsaved bot change.
  await expect(page.getByRole('button', { name: 'Save' })).toBeEnabled();
  await page.screenshot({
    path: 'test-results/bot-plugins-commands.png',
    fullPage: true,
  });

  // Command settings are bot-wide: read-only while a route is selected.
  await page.getByRole('combobox', { name: 'Applies to' }).click();
  await page.getByRole('option', { name: /Private agent/ }).click();
  await expect(commandSwitch).toBeDisabled();
  await expect(commandLayer).toContainText('apply to the whole bot');
  await expect(draw.getByTestId('command-config-button')).toHaveCount(0);
  await page.getByRole('combobox', { name: 'Applies to' }).click();
  await page.getByRole('option', { name: 'Bot default' }).click();

  await commandSwitch.click();
  await expect(draw.getByTestId('command-config-button')).toHaveCount(0);
  // Turning commands off crosses out every command badge.
  for (const plugin of [draw, listener])
    await expect(plugin.locator('[data-command="draw"]')).toHaveClass(
      /line-through/,
    );
  await page.screenshot({
    path: 'test-results/bot-commands-off.png',
    fullPage: true,
  });
  await page.getByRole('button', { name: 'Save' }).click();
  await expect.poll(() => saved.length).toBe(1);
  const body = saved[0] as {
    command_settings: {
      enabled: boolean;
      prefixes: string[];
      processors: { processor_uuid: string; enabled: boolean }[];
    };
  };
  expect(body.command_settings).toMatchObject({
    enabled: false,
    prefixes: ['/'],
    processors: [{ processor_uuid: 'cmd-1', enabled: true }],
  });
});

test('route notes are optional and routes are told apart by their conditions', async ({
  page,
}) => {
  const saved = await setup(page);
  await page.setViewportSize({ width: 1440, height: 1400 });
  await page.goto('/home/bots?id=policy-bot&section=routes');

  // Saved routes collapse to a summary: the note as title, then when and where.
  const firstRoute = page.locator('[data-testid^="event-route-"]').first();
  const summary = firstRoute.getByTestId('route-summary');
  await expect(summary).toContainText('Group chat', { timeout: 15_000 });
  await expect(summary).toContainText('Message received → Support chat');
  await expect(firstRoute.getByTestId('route-note-input')).toHaveCount(0);
  await page.screenshot({
    path: 'test-results/bot-routes-collapsed.png',
    fullPage: true,
  });
  await summary.click();
  const note = firstRoute.getByTestId('route-note-input');
  await expect(note).toHaveValue('Group chat');
  await note.fill('Support group');
  await page.screenshot({
    path: 'test-results/bot-route-note.png',
    fullPage: true,
  });

  // The scope picker shows the note plus where the route goes and when.
  await page.getByRole('tab', { name: 'Plugins' }).click();
  await page.getByRole('combobox', { name: 'Applies to' }).click();
  const option = page.getByRole('option', { name: /Support group/ });
  await expect(option).toContainText('Support chat · All messages');
  await page.waitForTimeout(300);
  await page.screenshot({
    path: 'test-results/bot-scope-picker.png',
    fullPage: true,
  });
  await page.keyboard.press('Escape');

  await page.getByRole('button', { name: 'Save' }).click();
  await expect.poll(() => saved.length).toBe(1);
  const body = saved[0] as { event_bindings: { description: string }[] };
  expect(body.event_bindings[0].description).toBe('Support group');
});

test('saved message routes show their last 24 hours of handling', async ({
  page,
}) => {
  await setup(page);
  await page.route(
    '**/api/v1/platform/bots/policy-bot/event-routes/status',
    (route) =>
      route.fulfill({
        json: {
          code: 0,
          data: {
            routes: [
              {
                binding_id: 'r-chat',
                counts_24h: { ai: 20, command: 4, plugin: 0, policy: 3 },
              },
              {
                binding_id: 'r-agent',
                counts_24h: { ai: 0, command: 0, plugin: 0, policy: 0 },
              },
            ],
            unmatched_events: [],
            stale_routes: [],
          },
        },
      }),
  );
  await page.goto('/home/bots?id=policy-bot&section=routes');
  const routes = page.locator('[data-testid^="event-route-"]');
  const chat = routes.first().getByTestId('route-counts-24h');
  await expect(chat).toContainText('Last 24h', { timeout: 15_000 });
  await expect(chat).toContainText('AI20');
  await expect(chat).toContainText('Commands4');
  await expect(chat).toContainText('Blocked3');
  await expect(chat).not.toContainText('Plugins');
  await expect(routes.nth(1).getByTestId('route-counts-24h')).toContainText(
    'no messages',
  );
});

test('message policy settings read as summaries and edit in place', async ({
  page,
}) => {
  const saved = await setup(page);
  await page.goto('/home/bots?id=policy-bot&section=policy');
  const policy = page.getByTestId('bot-message-policy');
  const groupRow = policy.locator(
    '[data-policy-setting="group-respond-rules"]',
  );
  await expect(groupRow.locator('[data-policy-summary]')).toHaveText(
    'Reply to every group message',
  );
  await groupRow.getByRole('button').first().click();
  await groupRow
    .getByRole('radio', { name: 'Only when conditions match' })
    .click();
  await expect(groupRow.locator('[data-policy-summary]')).toContainText(
    'No condition set',
  );
  await groupRow.getByText('When the bot is @-mentioned').click();
  const prefix = groupRow.getByPlaceholder(/Type a prefix/);
  await prefix.fill('ai');
  await prefix.press('Enter');
  await expect(groupRow.locator('[data-policy-summary]')).toHaveText(
    'Reply when @-mentioned, or starting with “ai”',
  );
  await page.screenshot({
    path: 'test-results/bot-policy-settings.png',
    fullPage: true,
  });

  await page.getByRole('button', { name: 'Save' }).click();
  await expect.poll(() => saved.length).toBe(1);
  const body = saved[0] as { message_policy: Record<string, unknown> };
  expect(body.message_policy.trigger).toMatchObject({
    'group-respond-rules': { enabled: true, at: true, prefix: ['ai'] },
  });
});

test('access list notes are saved separately and removed with their entry', async ({
  page,
}) => {
  const saved = await setup(page);
  await page.goto('/home/bots?id=policy-bot&section=policy');
  const row = page.locator('[data-policy-setting="access-control"]');
  await row.getByRole('button').first().click();
  await row.getByRole('radio', { name: 'Only some chats' }).click();
  const add = row.getByRole('button', { name: 'Add chat' });
  const picker = page.getByTestId('session-picker');
  const search = picker.getByPlaceholder('Search by ID or name…');
  await add.click();
  // Only this bot's chats are offered, plus the access-list wildcards.
  await expect(picker.getByRole('option', { name: /Alice/ })).toBeVisible();
  await expect(picker.getByRole('option', { name: /Group 99/ })).toContainText(
    'last: Bob',
  );
  await expect(
    picker.getByRole('option', { name: /All groups/ }),
  ).toBeVisible();
  await expect(picker.getByText('Zed')).toHaveCount(0);
  await search.fill('ali');
  await expect(picker.getByRole('option')).toHaveCount(1);
  await picker.getByRole('option', { name: /Alice/ }).click();
  await expect(picker).toBeHidden();
  await expect(row.getByTestId('session-list')).toContainText('Alice');
  await row.getByLabel('Note (optional): person_7').fill('Work account');
  // A chat nobody has messaged yet is typed by hand; bad formats are refused.
  await add.click();
  await search.fill('8');
  await expect(picker.getByRole('alert')).toHaveText(
    'Use person_<ID> or group_<ID>.',
  );
  await search.press('Enter');
  await expect(row.getByTestId('session-list')).not.toContainText('8');
  await search.fill('group_8');
  await search.press('Enter');
  await row.getByLabel('Note (optional): group_8').fill('Team');
  await page.screenshot({
    path: 'test-results/bot-policy-session-picker.png',
    fullPage: true,
  });
  await row.getByRole('button', { name: 'Remove group_8' }).click();
  await page.getByRole('button', { name: 'Save' }).click();
  await expect.poll(() => saved.length).toBe(1);
  const body = saved[0] as {
    message_policy: { trigger: Record<string, unknown> };
  };
  expect(body.message_policy.trigger['access-control']).toMatchObject({
    mode: 'whitelist',
    whitelist: ['person_7'],
    'whitelist-notes': [{ entry: 'person_7', note: 'Work account' }],
  });
});

test('an empty block list can be selected and given a note', async ({
  page,
}) => {
  const saved = await setup(page);
  await page.goto('/home/bots?id=policy-bot&section=policy');
  const row = page.locator('[data-policy-setting="access-control"]');
  await row.getByRole('button').first().click();
  await row.getByRole('radio', { name: 'Block some chats' }).click();
  await row.getByRole('button', { name: 'Add chat' }).click();
  const search = page
    .getByTestId('session-picker')
    .getByPlaceholder('Search by ID or name…');
  await search.fill('group_123');
  await search.press('Enter');
  await row.getByLabel('Note (optional): group_123').fill('Test group');
  await page.getByRole('button', { name: 'Save' }).click();
  await expect.poll(() => saved.length).toBe(1);
  const body = saved[0] as {
    message_policy: { trigger: Record<string, unknown> };
  };
  expect(body.message_policy.trigger['access-control']).toMatchObject({
    mode: 'blacklist',
    blacklist: ['group_123'],
    'blacklist-notes': [{ entry: 'group_123', note: 'Test group' }],
  });
});

test('system commands are configured from a small entry in the command bar', async ({
  page,
}) => {
  const saved = await setup(page);
  const describe = (text: string) => ({ en_US: text, zh_Hans: text });
  await page.route('**/api/v1/platform/bots/_/builtin-commands', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          commands: [
            ['help', 'session', true, 'everyone', []],
            ['new', 'session', true, 'everyone', ['reset']],
            ['status', 'info', true, 'admins', []],
            ['model', 'admin', false, 'admins', []],
          ].map(([name, group, enabled, permission, aliases]) => ({
            name,
            group,
            default_enabled: enabled,
            default_permission: permission,
            aliases,
            label: describe(`/${name}`),
            description: describe(`${name} description`),
          })),
        },
      },
    }),
  );
  const admins: { id: number; launcher_type: string; launcher_id: string }[] =
    [];
  await page.route('**/api/v1/platform/bots/policy-bot/admins', (route) =>
    route.fulfill({ json: { code: 0, data: { admins } } }),
  );
  await page.goto('/home/bots?id=policy-bot&section=plugins');
  const commandsSection = page.getByTestId('bot-command-settings');
  await expect(commandsSection).toContainText('e.g. /help.');
  const entry = page.getByTestId('system-commands-button');
  await expect(entry).toContainText('3/4', { timeout: 15_000 });
  // Shared by system and plugin commands: on the section, not in a sheet.
  await expect(commandsSection).toContainText('No admins set yet.');
  await expect(
    commandsSection.getByRole('link', { name: /Open session monitor/ }),
  ).toHaveAttribute('href', '/home/bots?id=policy-bot&tab=sessions');
  await commandsSection
    .getByRole('radio', { name: 'Reply with a notice' })
    .click();

  const viewport = page.viewportSize()!;
  await page.setViewportSize({ width: 320, height: 780 });
  const title = page.getByRole('heading', { name: 'Policy bot', exact: true });
  await expect(title).toBeInViewport();
  expect(await title.evaluate((el) => el.clientWidth)).toBeGreaterThan(60);
  const denied = commandsSection.getByText('Without permission', {
    exact: true,
  });
  const notice = commandsSection.getByRole('radio', {
    name: 'Reply with a notice',
  });
  const description = await denied.locator('..').boundingBox();
  expect((await notice.boundingBox())!.y).toBeGreaterThanOrEqual(
    description!.y + description!.height - 1,
  );
  expect(
    await commandsSection.evaluate((el) => el.scrollWidth - el.clientWidth),
  ).toBeLessThanOrEqual(1);
  // System commands sheet lists only built-in commands.
  await entry.click();
  const sheet = page.getByTestId('system-commands-sheet');
  await expect(sheet).not.toContainText('/draw');
  await sheet.getByRole('switch', { name: 'Enable /model' }).click();
  await sheet.getByRole('combobox', { name: 'Who may use /new' }).click();
  await page.getByRole('option', { name: 'Admins only' }).click();
  expect(
    await sheet.evaluate((el) => el.scrollWidth - el.clientWidth),
  ).toBeLessThanOrEqual(1);
  await expect(
    sheet.getByRole('switch', { name: 'Enable /model' }),
  ).toBeInViewport({ ratio: 1 });
  await sheet.getByRole('button', { name: 'Close' }).click();
  await expect(sheet).toHaveCount(0);
  await expect(entry).toContainText('4/4');
  await expect(
    commandsSection.getByTestId('command-admins-warning'),
  ).toBeVisible();

  // Plugin command access has its own sheet on the plugin commands row.
  await commandsSection.getByTestId('plugin-commands-button').click();
  const pluginSheet = page.getByTestId('plugin-commands-sheet');
  await expect(pluginSheet).not.toContainText('/help');
  await pluginSheet
    .getByRole('combobox', { name: 'Who may use /draw' })
    .click();
  await page.getByRole('option', { name: 'Admins only' }).click();
  expect(
    await pluginSheet.evaluate((el) => el.scrollWidth - el.clientWidth),
  ).toBeLessThanOrEqual(1);
  await pluginSheet.getByRole('button', { name: 'Close' }).click();
  await page.setViewportSize(viewport);
  await expect(
    commandsSection.getByTestId('plugin-commands-button'),
  ).toContainText('1 admins-only');
  await page.getByRole('button', { name: 'Save' }).click();
  await expect.poll(() => saved.length).toBe(1);
  const body = saved[0] as { command_settings: Record<string, unknown> };
  expect(body.command_settings).not.toHaveProperty('admins');
  expect(body.command_settings).toMatchObject({
    denied_reply: 'notice',
    builtin: {
      model: { enabled: true, permission: 'admins' },
      new: { enabled: true, permission: 'admins' },
    },
    plugin_permissions: { 'qa/draw/draw': 'admins' },
  });
});

test('bot admins are picked from the bot’s private chats or typed as an ID', async ({
  page,
}) => {
  await setup(page);
  const admins: { id: number; launcher_type: string; launcher_id: string }[] =
    [];
  await page.route('**/api/v1/platform/bots/policy-bot/admins', (route) => {
    if (route.request().method() === 'POST') {
      const body = route.request().postDataJSON();
      admins.push({ id: admins.length + 1, ...body });
      return route.fulfill({ json: { code: 0, data: { id: admins.length } } });
    }
    return route.fulfill({ json: { code: 0, data: { admins } } });
  });
  await page.goto('/home/bots?id=policy-bot&tab=sessions');
  await page.getByRole('button', { name: /Manage Admins/ }).click();
  const dialog = page.getByRole('dialog', { name: 'Admins' });
  await dialog.getByRole('button', { name: 'Add Admin' }).click();
  const picker = page.getByTestId('session-picker');
  // Admins are people: groups and the other bot's chats are not offered.
  await expect(picker.getByRole('option')).toHaveCount(1);
  await picker.getByRole('option', { name: /Alice/ }).click();
  await expect(dialog.getByRole('table')).toContainText('Alice');
  await dialog.getByRole('button', { name: 'Add Admin' }).click();
  const search = picker.getByPlaceholder('Search users by ID or name…');
  await search.fill('group_1');
  await expect(picker.getByRole('alert')).toHaveText(
    'Only private chats can be chosen here.',
  );
  await search.fill('31337');
  await search.press('Enter');
  await expect(dialog.getByRole('table')).toContainText('person_31337');
  await page.setViewportSize({ width: 320, height: 720 });
  await expect
    .poll(async () => (await dialog.boundingBox())?.width)
    .toBeLessThanOrEqual(288);
  await dialog.getByRole('button', { name: 'Add Admin' }).click();
  await expect(picker).toBeVisible();
  await expect
    .poll(async () => {
      const rect = await picker.boundingBox();
      return rect && rect.x >= 15 && rect.x + rect.width <= 305;
    })
    .toBe(true);
  await page.keyboard.press('Escape');
  await expect(picker).toBeHidden();
  await expect(
    dialog.getByRole('button', { name: /Remove admin.*31337/ }),
  ).toBeInViewport();
  expect(
    await dialog.evaluate((el) => el.scrollWidth - el.clientWidth),
  ).toBeLessThanOrEqual(1);
  expect(
    admins.map((admin) => [admin.launcher_type, admin.launcher_id]),
  ).toEqual([
    ['person', '7'],
    ['person', '31337'],
  ]);
});

test('narrow policy summaries and tabs fit the available content width', async ({
  page,
}) => {
  await setup(page);
  await page.setViewportSize({ width: 360, height: 800 });
  await page.goto('/home/bots?id=policy-bot&section=policy');
  const policy = page.getByTestId('bot-message-policy');
  await expect(policy.locator('[data-policy-summary]').first()).toHaveText(
    'Reply to every group message',
  );
  const panel = policy.locator('xpath=ancestor::*[@role="tabpanel"][1]');
  const tabs = page.getByRole('tab', { name: 'Message policy' }).locator('..');
  await expect(tabs).toBeVisible();
  for (const region of [panel, tabs]) {
    expect(
      await region.evaluate((el) => el.scrollWidth - el.clientWidth),
    ).toBeLessThanOrEqual(1);
  }
  for (const row of await policy.locator('[data-policy-setting]').all()) {
    await row.getByRole('button').first().click();
    expect(
      await row.evaluate((el) => el.scrollWidth - el.clientWidth),
      (await row.getAttribute('data-policy-setting')) ?? '',
    ).toBeLessThanOrEqual(1);
  }
});
