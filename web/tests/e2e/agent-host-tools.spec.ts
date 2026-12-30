import { expect, test } from '@playwright/test';
import {
  installLangBotApiMocks,
  pipelineMetadata,
} from './fixtures/langbot-api';

test('ordinary Agent follows new tools after unrelated saves and remembers exclusions', async ({
  page,
}) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withRunnerToolSelector: true,
  });
  const runner = 'plugin:langbot-team/LocalAgent/default';
  const agent = {
    uuid: 'agent-host-tools',
    name: 'Tool policy',
    kind: 'agent',
    supported_event_patterns: ['*'],
    config: {
      runner: { id: runner },
      runner_config: {
        [runner]: { model: { primary: 'llm-valid', fallbacks: [] } },
      },
    } as Record<string, unknown>,
  };
  let saves = 0;
  const tools = ['powercontext_recall', 'powercontext_remember'];
  await page.route('**/api/v1/agents/agent-host-tools', async (route) => {
    if (route.request().method() === 'PUT') {
      Object.assign(agent, route.request().postDataJSON());
      saves++;
    }
    await route.fulfill({ json: { code: 0, data: { agent } } });
  });
  await page.route('**/api/v1/agents/_/metadata', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          runner_config: pipelineMetadata(true).configs[0],
          platform_tools: [],
          workspace_operations: [],
          host_tools: tools.map((name) => ({
            name,
            source: 'plugin',
            source_id: 'langbot-team/PowerContext',
            source_name: 'PowerContext',
            parameters: {},
          })),
        },
      },
    }),
  );
  const automatic = page.getByRole('switch', {
    name: 'Automatically enable new tools',
  });
  const tool = (name: string) =>
    page.getByRole('checkbox', { name, exact: true });
  async function save() {
    const next = saves + 1;
    await page.getByRole('button', { name: 'Save', exact: true }).click();
    await expect.poll(() => saves).toBe(next);
  }
  async function reopen() {
    await page.reload();
    await page.getByTestId('agent-manage-tools').click();
    await page.getByRole('button', { name: /^Plugins/ }).click();
    await page.getByPlaceholder('Search tools…').fill('powercontext');
  }
  await page.goto('/home/agents?id=agent-host-tools&tab=config');
  await page
    .getByRole('switch', { name: 'Can set reminders', exact: true })
    .click();
  await save();
  expect(agent.config).not.toHaveProperty('allowed_tools');
  expect(agent.config).not.toHaveProperty('excluded_tools');

  await reopen();
  await expect(automatic).toBeChecked();
  await tool('powercontext_remember').uncheck();
  await page.keyboard.press('Escape');
  await save();
  expect(agent.config.excluded_tools).toEqual(['powercontext_remember']);
  expect(agent.config).not.toHaveProperty('allowed_tools');

  tools.push('powercontext_new');
  await reopen();
  await expect(tool('powercontext_remember')).not.toBeChecked();
  await expect(tool('powercontext_new')).toBeChecked();
  await automatic.click();
  await expect(tool('powercontext_new')).not.toBeChecked();
  await tool('powercontext_recall').check();
  await page.keyboard.press('Escape');
  await save();
  expect(agent.config.allowed_tools).toEqual(['powercontext_recall']);
  expect(agent.config).not.toHaveProperty('excluded_tools');

  tools.push('powercontext_later');
  await reopen();
  await expect(automatic).not.toBeChecked();
  await expect(tool('powercontext_recall')).toBeChecked();
  await expect(tool('powercontext_later')).not.toBeChecked();
});
