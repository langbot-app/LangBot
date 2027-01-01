import { expect, test } from '@playwright/test';
import {
  installLangBotApiMocks,
  pipelineMetadata,
} from './fixtures/langbot-api';

test('independent Runner guidance remains visible with extensions disabled', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  await page.route('**/api/v1/pipelines/*/extensions', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          enable_all_plugins: false,
          enable_all_mcp_servers: false,
          enable_all_skills: false,
          bound_plugins: [],
          available_plugins: [],
          bound_mcp_servers: [],
          available_mcp_servers: [],
          bound_skills: [],
          available_skills: [],
        },
      },
    }),
  );
  await page.goto('/home/pipelines?id=boundary');
  await page.locator('[data-guide="pipeline-section-ai"]').click();
  await expect(
    page.getByText(
      'Select the Runner independently here, regardless of extension plugin switches. Its plugin must still be installed and available.',
    ),
  ).toBeVisible();
  await page.getByTestId('chat-manage-tools').click();
  await expect(
    page.getByText(
      "Controls only which plugin tools the AI in this chat can call. Plugin commands and chat event hooks are added in the bot's Plugins tab.",
    ),
  ).toBeVisible();
});

for (const problem of ['missing', 'disabled', 'runtime'] as const) {
  test(`Runner ${problem} diagnosis keeps the draft and opens repair separately`, async ({
    page,
  }) => {
    await installLangBotApiMocks(page, { authenticated: true });
    const id = 'plugin:langbot-team/LocalAgent/default';
    const config = {
      ai: { runner: { id }, runner_config: { [id]: { hidden: null } } },
    };
    const writes: unknown[] = [];
    await page.route('**/api/v1/pipelines/diagnosis', async (route) => {
      if (route.request().method() === 'PUT')
        writes.push(route.request().postDataJSON());
      await route.fulfill({
        json: {
          code: 0,
          data: {
            pipeline: {
              uuid: 'diagnosis',
              name: 'Diagnosis',
              description: '',
              emoji: '⚙️',
              config,
            },
          },
        },
      });
    });
    await page.route('**/api/v1/system/status/plugin-system', (route) =>
      route.fulfill({
        json: {
          code: 0,
          data: {
            is_enable: true,
            is_connected: problem !== 'runtime',
            plugin_connector_error: '',
          },
        },
      }),
    );
    await page.route('**/api/v1/plugins', (route) =>
      route.fulfill({
        json: {
          code: 0,
          data: {
            plugins:
              problem === 'missing'
                ? []
                : [
                    {
                      enabled: problem !== 'disabled',
                      manifest: {
                        manifest: {
                          metadata: {
                            author: 'langbot-team',
                            name: 'LocalAgent',
                          },
                        },
                      },
                    },
                  ],
          },
        },
      }),
    );
    const originalMetadata = pipelineMetadata();
    const metadata = {
      configs: originalMetadata.configs.map((tab) => ({
        ...tab,
        stages: tab.stages.map((stage) => ({
          ...stage,
          config:
            stage.name === id
              ? [
                  {
                    name: 'draft',
                    type: 'string',
                    label: { en_US: 'Draft marker', zh_Hans: '草稿标记' },
                    required: false,
                    default: '',
                  },
                ]
              : stage.config.map((field) =>
                  problem === 'missing' && field.name === 'id'
                    ? { ...field, options: [] }
                    : field,
                ),
        })),
      })),
    };
    await page.route('**/api/v1/pipelines/_/metadata', (route) =>
      route.fulfill({ json: { code: 0, data: metadata } }),
    );
    await page.goto('/home/pipelines?id=diagnosis');
    await page.locator('[data-guide="pipeline-section-ai"]').click();
    const draft = page
      .getByRole('region', { name: 'Configuration', exact: true })
      .getByRole('textbox');
    await draft.fill('unsaved diagnosis draft');
    const alert = page
      .getByRole('alert')
      .filter({ hasText: 'Manage plugins and runtime' });
    await expect(alert).toContainText(
      {
        missing: 'The selected Runner or its plugin is missing.',
        disabled: 'The selected Runner plugin is disabled.',
        runtime: 'The Plugin Runtime is unavailable or disabled.',
      }[problem],
    );
    const repair = alert.getByRole('link', {
      name: 'Manage plugins and runtime',
    });
    await expect(repair).toHaveAttribute('target', '_blank');
    const popup = page.waitForEvent('popup');
    await repair.click();
    await (await popup).close();
    await expect(page).toHaveURL(/id=diagnosis/);
    await expect(draft).toHaveValue('unsaved diagnosis draft');
    await expect(
      page.getByRole('button', { name: 'Save', exact: true }),
    ).toBeEnabled();
    expect(writes).toEqual([]);
  });
}

for (const surface of ['agents', 'pipelines'] as const) {
  test(
    surface +
      ' can select and reopen an lbctl Runner while plugins are offline',
    async ({ page }) => {
      await installLangBotApiMocks(page, { authenticated: true });
      const runtime = 'runtime:dev.laptop/opencode';
      const label = {
        en_US: 'OpenCode · dev.laptop (lbctl)',
        zh_Hans: 'OpenCode · dev.laptop (lbctl)',
      };
      const id = surface === 'agents' ? 'agent-lbctl' : 'chat-lbctl';
      let connected = true;
      await page.route('**/api/v1/system/status/plugin-system', (route) =>
        route.fulfill({
          json: {
            code: 0,
            data: {
              is_enable: false,
              is_connected: false,
              plugin_connector_error: '',
            },
          },
        }),
      );
      await page.route('**/api/v1/' + surface + '/_/metadata', (route) => {
        const tab = pipelineMetadata().configs[0];
        const [selector, local] = tab.stages;
        const runner = {
          ...tab,
          stages: connected
            ? [
                {
                  ...selector,
                  config: [
                    {
                      ...selector.config[0],
                      options: [
                        { name: local.name, label: local.label },
                        { name: runtime, label },
                      ],
                    },
                  ],
                },
                local,
                {
                  name: runtime,
                  label,
                  description: { en_US: 'Run on a connected lbctl machine' },
                  config: [
                    {
                      id: runtime + '.runtime-options',
                      type: 'runtime-options',
                      name: 'runtime-options',
                      label: { en_US: 'Runtime model' },
                      default: {},
                    },
                    {
                      id: runtime + '.mcp-servers-json',
                      name: 'mcp-servers-json',
                      label: {
                        en_US: 'Remote MCP servers',
                        zh_Hans: '远程 MCP 服务',
                      },
                      type: 'string',
                      default: '[]',
                    },
                  ],
                },
              ]
            : tab.stages,
        };
        const data =
          surface === 'agents'
            ? {
                runner_config: runner,
                platform_tools: [],
                host_tools: [],
                workspace_operation_grants: {
                  'langbot-team/LocalAgent': ['bot.update'],
                },
                workspace_operations: [
                  {
                    id: 'bot.list',
                    domain: 'bot',
                    label: { en_US: 'Read bots' },
                    risk: 'read',
                    permission: 'resource.view',
                    grantable: true,
                  },
                  {
                    id: 'bot.update',
                    domain: 'bot',
                    label: { en_US: 'Edit bots' },
                    risk: 'write',
                    permission: 'resource.manage',
                    grantable: false,
                  },
                ],
              }
            : { configs: [runner] };
        return route.fulfill({ json: { code: 0, data } });
      });
      await page.route('**/api/v1/runtimes/dev.laptop/options', (route) =>
        route.fulfill({
          json: {
            code: 0,
            data: {
              current_model: 'demo/chat',
              providers: ['demo'],
              models: [{ id: 'demo/chat', provider: 'demo' }],
              efforts: [],
            },
          },
        }),
      );
      await page.goto('/home/' + surface + '?id=' + id);
      const picker = page.getByRole('combobox', {
        name: 'Runner',
        exact: true,
      });
      await picker.click();
      await page.getByRole('option').filter({ hasText: label.en_US }).click();
      await expect(picker).toContainText(label.en_US);
      if (surface === 'agents')
        await expect(
          page.getByRole('status', { name: 'Runner ready' }),
        ).toBeVisible();
      const models = page.getByTestId('runtime-options');
      const section = page.getByTestId(
        surface === 'agents' ? 'agent-config' : 'chat-config',
      );
      await expect(section).not.toContainText('Messages, attachments');
      await expect(section).not.toContainText(
        'Run on a connected lbctl machine',
      );
      await expect(section.locator('a[href="/home/runtimes"]')).toHaveCount(0);
      await models
        .getByRole('button', {
          name: 'demo/chat · Unable to read reasoning level',
        })
        .click();
      await models.getByRole('combobox', { name: 'Model Name' }).click();
      await page.getByRole('option', { name: 'demo/chat' }).click();
      const mcp = page
        .getByRole('region', { name: 'Configuration', exact: true })
        .getByRole('textbox');
      const value =
        '[{"name":"tools","type":"http","url":"https://example.test/mcp"}]';
      await mcp.fill(value);
      if (surface === 'agents') {
        await page.getByTestId('agent-manage-tools').click();
        await page
          .getByRole('button', { name: /Workspace Operations/ })
          .click();
        await page.getByPlaceholder(/Search operation name/).fill('bot.');
        await expect(
          page.getByRole('checkbox', { name: /Edit bots/ }),
        ).toBeDisabled();
        await page.getByText('Edit bots', { exact: true }).hover();
        await expect(
          page
            .getByRole('tooltip')
            .getByText('Requires permission: resource.manage'),
        ).toBeVisible();
        await page.getByRole('checkbox', { name: /Read bots/ }).check();
        await page
          .getByRole('dialog')
          .getByRole('button', { name: 'Close', exact: true })
          .click();
      }
      const saving = page.waitForRequest(
        (request) =>
          request.method() === 'PUT' &&
          request.url().endsWith('/' + surface + '/' + id),
      );
      await page.getByRole('button', { name: 'Save', exact: true }).click();
      const request = await saving;
      const body = request.postDataJSON();
      const ai = surface === 'agents' ? body.config : body.config.ai;
      expect(ai.runner.id).toEqual(runtime);
      if (surface === 'agents')
        expect(ai.allowed_workspace_operations).toEqual(['bot.list']);
      expect(ai.runner_config[runtime]).toEqual({
        'mcp-servers-json': value,
        'runtime-options': { provider: 'demo', model: 'demo/chat' },
      });
      expect(
        ai.runner_config['plugin:langbot-team/LocalAgent/default'],
      ).toHaveProperty('model');
      await request.response();
      await page.reload();
      await expect(picker).toContainText(label.en_US);
      await expect(mcp).toHaveValue(value);
      await expect(models).toContainText('demo/chat');
      connected = false;
      await page.reload();
      await expect(picker).toContainText(runtime);
      await expect(
        page
          .getByRole('alert')
          .filter({ hasText: 'Selected runner is unavailable' }),
      ).toBeVisible();
      await expect(
        page.getByRole('link', { name: 'Manage plugins and runtime' }),
      ).toHaveCount(0);
    },
  );
}

test('an installed Codex plugin keeps its ID and a non-blocking deprecation notice', async ({
  page,
}) => {
  await installLangBotApiMocks(page, { authenticated: true });
  const plugin = 'plugin:langbot-team/CodexAgent/default';
  const metadata = pipelineMetadata();
  const [selector, local] = metadata.configs[0].stages;
  const label = { en_US: 'Codex', zh_Hans: 'Codex' };
  const writes: string[] = [];
  await page.route('**/api/v1/pipelines/_/metadata', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          configs: [
            {
              ...metadata.configs[0],
              stages: [
                {
                  ...selector,
                  config: [
                    {
                      ...selector.config[0],
                      options: [
                        { name: local.name, label: local.label },
                        { name: plugin, label },
                        {
                          name: 'runtime:desk/codex',
                          label: { en_US: 'Codex · desk (lbctl)' },
                        },
                      ],
                    },
                  ],
                },
                local,
                { name: plugin, label, config: [] },
              ],
            },
          ],
        },
      },
    }),
  );
  await page.route('**/api/v1/pipelines/saved-codex', (route) => {
    if (route.request().method() !== 'GET')
      writes.push(route.request().method());
    return route.fulfill({
      json: {
        code: 0,
        data: {
          pipeline: {
            uuid: 'saved-codex',
            name: 'Existing Codex',
            emoji: '⚙️',
            config: {
              ai: {
                runner: { id: plugin },
                runner_config: { [plugin]: { location: 'local' } },
              },
            },
          },
        },
      },
    });
  });
  await page.goto('/home/pipelines?id=saved-codex');
  await page.locator('[data-guide="pipeline-section-ai"]').click();
  const picker = page.getByRole('combobox', { name: 'Runner', exact: true });
  await expect(picker).toHaveText('Codex');
  await expect(picker).toBeEnabled();
  const notice = page.getByText(/This coding plugin is deprecated/);
  await expect(notice).toBeVisible();
  await picker.click();
  await page.getByRole('option').filter({ hasText: local.label.en_US }).click();
  await expect(notice).toHaveCount(0);
  expect(writes).toEqual([]);
});
