import { expect, test, type Page } from '@playwright/test';
import {
  installLangBotApiMocks,
  makeWorkspaceEntry,
} from './fixtures/langbot-api';

const botId = 'bot-tool-timeline';
async function openMonitor(page: Page, canSend: boolean) {
  const workspace = makeWorkspaceEntry(
    'workspace-playwright',
    'Playwright Workspace',
    'local',
  );
  if (!canSend)
    workspace.permissions = workspace.permissions.filter(
      (p) => p !== 'runtime.operate',
    );
  const sessions = ['person_123', 'groupmember_3_456_123'].map(
    (session_id, i) => ({
      session_id,
      bot_id: botId,
      bot_name: 'Support',
      pipeline_name: 'Support',
      pipeline_id: 'pipeline-tool-timeline',
      start_time: new Date().toISOString(),
      user_name: i ? 'Jordan' : 'Alex',
      user_id: '123',
      message_count: 1,
      last_activity: new Date().toISOString(),
    }),
  );
  await installLangBotApiMocks(page, {
    authenticated: true,
    workspaces: [workspace],
    monitoringSessions: sessions,
  });
  await page.route('**/push-webhooks*', (route) =>
    route.fulfill({ json: { code: 0, data: { items: [] } } }),
  );
  await page.goto(`/home/bots?id=${botId}`);
  await page.getByRole('tab', { name: /Sessions/ }).click();
  await page.getByRole('button', { name: /Alex/ }).click();
}
test('viewers cannot compose messages', async ({ page }) => {
  await openMonitor(page, false);
  await expect(page.getByText('No messages in this session')).toBeVisible();
  await expect(
    page.getByRole('button', { name: 'Send', exact: true }),
  ).toHaveCount(0);
});

test('send text to the selected conversation and keep failed drafts', async ({
  page,
}) => {
  await openMonitor(page, true);
  const requests: unknown[] = [];
  await page.route('**/monitoring/sessions/send-message', async (route) => {
    requests.push(route.request().postDataJSON());
    if (requests.length === 1)
      return route.fulfill({
        status: 400,
        json: { code: 400, message: 'Failed' },
      });
    return route.fulfill({ json: { code: 0, data: { sent: true } } });
  });
  const input = page.getByLabel('Send to User 123');
  const send = page.getByRole('button', { name: 'Send', exact: true });
  await input.fill('   ');
  await expect(send).toBeDisabled();
  await input.fill('Hello');
  await input.dispatchEvent('keydown', { key: 'Enter', isComposing: true });
  await input.press('Shift+Enter');
  await expect(input).toHaveValue('Hello\n');
  await input.press('Enter');
  await expect(page.getByText('Could not send to User 123')).toBeVisible();
  await expect(input).toHaveValue('Hello\n');
  await page.getByRole('button', { name: /Jordan/ }).click();
  const group = page.getByLabel('Send to Group 456');
  await expect(group).toHaveValue('');
  await group.fill('Welcome to the group!');

  await send.click();
  await expect(group).toHaveValue('');
  expect(requests).toEqual([
    { bot_id: botId, session_id: 'person_123', text: 'Hello\n' },
    {
      bot_id: botId,
      session_id: 'groupmember_3_456_123',
      text: 'Welcome to the group!',
    },
  ]);
});
