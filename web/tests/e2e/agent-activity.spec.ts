import { expect, test } from '@playwright/test';
import { readFileSync } from 'node:fs';
import {
  installLangBotApiMocks,
  pipelineMetadata,
} from './fixtures/langbot-api';

const contract = JSON.parse(
  readFileSync('tests/e2e/fixtures/runner-migration-contract.json', 'utf8'),
);
const fields = contract.output_schema.stages
  .find((stage: { name: string }) => stage.name === 'misc')
  .config.filter((field: { name: string }) =>
    field.name.startsWith('activity-'),
  );

test('standalone Agent activity defaults off and survives saving and reload', async ({
  page,
}, testInfo) => {
  await installLangBotApiMocks(page, {
    authenticated: true,
    withRunnerToolSelector: true,
  });
  const runnerId = 'plugin:langbot-team/LocalAgent/default';
  const agent = {
    uuid: 'agent-activity',
    name: 'Activity Agent',
    kind: 'agent',
    emoji: '🤖',
    supported_event_patterns: ['*'],
    config: {
      runner: { id: runnerId, 'expire-time': 0 },
      runner_config: {
        [runnerId]: { model: { primary: 'llm-valid', fallbacks: [] } },
      },
    } as Record<string, any>,
  };
  const writes: any[] = [];
  await page.route('**/api/v1/agents/agent-activity', async (route) => {
    if (route.request().method() === 'PUT') {
      const body = route.request().postDataJSON();
      writes.push(body);
      Object.assign(agent, body);
      await route.fulfill({ json: { code: 0, data: {} } });
    } else {
      await route.fulfill({ json: { code: 0, data: { agent } } });
    }
  });
  await page.route('**/api/v1/agents/_/metadata', (route) =>
    route.fulfill({
      json: {
        code: 0,
        data: {
          runner_config: pipelineMetadata(true).configs[0],
          activity: fields,
          platform_tools: [],
          host_tools: [],
          workspace_operations: [],
        },
      },
    }),
  );
  await page.goto('/home/agents?id=agent-activity');
  const settings = page.getByTestId('agent-activity-settings');
  const toggle = (name: string) =>
    settings.getByRole('switch', { name, exact: true });
  await expect(settings).toBeVisible();
  const master = toggle('Activity visualization');
  const save = page.getByRole('button', { name: 'Save', exact: true });
  await expect(master).not.toBeChecked();
  await expect(save).toBeDisabled();
  await expect(toggle('Tool invocation notices')).toHaveCount(0);
  await master.click();
  await toggle('Knowledge retrieval notices').click();
  await toggle('Show invocation source').click();
  await save.click();
  await expect.poll(() => writes.length).toBe(1);
  expect(writes[0].config.activity).toEqual({
    'activity-enabled': true,
    'activity-knowledge': false,
    'activity-tool': true,
    'activity-show-source': true,
  });
  expect(writes[0].config.runner_config[runnerId]).not.toHaveProperty(
    'activity',
  );
  await page.reload();
  await expect(master).toBeChecked();
  await expect(toggle('Knowledge retrieval notices')).not.toBeChecked();
  await expect(toggle('Show invocation source')).toBeChecked();
  await expect(save).toBeDisabled();
  await settings.scrollIntoViewIfNeeded();
  await page.screenshot({
    path: testInfo.outputPath('agent-activity.png'),
    fullPage: true,
  });
  await toggle('Tool invocation notices').click();
  await expect(master).not.toBeChecked();
  await save.click();
  await expect.poll(() => writes.length).toBe(2);
  expect(writes[1].config.activity['activity-enabled']).toBe(false);
  await page.reload();
  await expect(master).not.toBeChecked();
  await master.click();
  await expect(toggle('Tool invocation notices')).toBeChecked();
  await expect(toggle('Knowledge retrieval notices')).toBeChecked();
  await expect(toggle('Show invocation source')).toBeChecked();
});
