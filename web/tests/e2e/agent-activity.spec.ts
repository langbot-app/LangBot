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

test('standalone Agent ignores retired activity settings on edit and reload', async ({
  page,
}) => {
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
      activity: { 'activity-enabled': true },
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
  await page.goto('/home/agents?id=agent-activity&tab=config');
  await expect(page.getByTestId('agent-activity-settings')).toHaveCount(0);
  await expect(
    page.getByRole('switch', { name: 'Activity visualization', exact: true }),
  ).toHaveCount(0);
  const reminders = page.getByRole('switch', {
    name: 'Can set reminders',
    exact: true,
  });
  await expect(reminders).toBeVisible();
  const wasChecked = await reminders.isChecked();
  await reminders.click();
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect.poll(() => writes.length).toBe(1);
  expect(writes[0].config).not.toHaveProperty('activity');
  await page.reload();
  await expect(page.getByTestId('agent-activity-settings')).toHaveCount(0);
  await expect(reminders).toBeChecked({ checked: !wasChecked });
});
